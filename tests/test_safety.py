import contextlib
import fcntl
import io
import json
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any
from unittest.mock import patch

from controld_sync import ApiError, RecoveryError, SyncError, content_hash, load_folder_source
from controld_sync.api import ControlDClient, _retry_delay
from controld_sync.cli import main
from controld_sync.config import _validate_api_base, mapping_problems, settings_problems
from controld_sync.sources import parse_folder_rules
from controld_sync.sync import sync_profile

API = "https://api.controld.test"
PREFIX = "/profiles/profile-1"
BLOCK = (0, 1)
ALLOW = (1, 1)


class Response:
    def __init__(self, payload: Any):
        self.payload = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.payload


def http_error(status: int, payload: Any, headers: Message | None = None):
    return urllib.error.HTTPError(
        API, status, "error", headers or Message(), io.BytesIO(json.dumps(payload).encode())
    )


def rule_exists(hostname: str):
    return http_error(
        400,
        {
            "body": [],
            "success": False,
            "error": {"message": f"Custom Rule already exists: {hostname}", "code": 40003},
        },
    )


class FakeControlD:
    """Keeps groups and rules in memory and enforces one rule per hostname per profile."""

    def __init__(self, folders: dict[str, dict[str, tuple[int, int]]] | None = None):
        self.groups: dict[str, dict[str, Any]] = {}
        self.loose: set[str] = set()
        self.requests: list[tuple[str, str, Any]] = []
        self.hooks: list[Any] = []
        self._next = 0
        for name, rules in (folders or {}).items():
            self.add_group(name, rules)

    def add_group(self, name: str, rules: dict[str, tuple[int, int]] | None = None) -> str:
        self._next += 1
        group_id = f"group-{self._next}"
        self.groups[group_id] = {"name": name, "rules": dict(rules or {})}
        return group_id

    def folder(self, name: str) -> dict[str, tuple[int, int]] | None:
        found = [group["rules"] for group in self.groups.values() if group["name"] == name]
        return found[0] if found else None

    def writes(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _ in self.requests if method != "GET"]

    def client(self) -> ControlDClient:
        return ControlDClient("secret", base_url=API, sleep=lambda _: None)

    def patch(self):
        return patch("controld_sync.api._open", self.opener)

    def opener(self, request, timeout):
        path = request.full_url.removeprefix(API).removeprefix("https://api.controld.com")
        method = request.method
        body = json.loads(request.data) if request.data else {}
        self.requests.append((method, path, body))
        for hook in self.hooks:
            hook(method, path, body)
        if method == "GET" and path == "/profiles":
            return Response({"body": {"profiles": [{"name": "Kids", "PK": "profile-1"}]}})
        if method == "GET" and path == PREFIX + "/groups":
            groups = [{"PK": gid, "group": group["name"]} for gid, group in self.groups.items()]
            return Response({"body": {"groups": groups}, "success": True})
        if method == "GET" and path.startswith(PREFIX + "/rules/"):
            rules = self.groups[path.rsplit("/", 1)[1]]["rules"]
            listing = [
                {"PK": key, "action": {"do": do, "status": status}}
                for key, (do, status) in sorted(rules.items())
            ]
            return Response({"body": {"rules": listing}, "success": True})
        if method == "POST" and path == PREFIX + "/groups":
            return Response({"body": {"groups": [{"PK": self.add_group(body["name"])}]}})
        if method == "DELETE" and path.startswith(PREFIX + "/groups/"):
            del self.groups[path.rsplit("/", 1)[1]]
            return Response({"success": True})
        if method == "POST" and path == PREFIX + "/rules":
            taken = self.loose.union(*(group["rules"] for group in self.groups.values()))
            for hostname in body["hostnames"]:
                if hostname in taken:
                    raise rule_exists(hostname)
            target = self.groups[body["group"]]["rules"]
            target.update(dict.fromkeys(body["hostnames"], (body["do"], body["status"])))
            return Response({"success": True})
        if method == "DELETE" and path.startswith(PREFIX + "/rules/"):
            key = path.rsplit("/", 1)[1]
            for group in self.groups.values():
                group["rules"].pop(key, None)
            return Response({"success": True})
        raise AssertionError(f"unexpected Control D request: {method} {path}")


def on(method: str, path: str, exc: BaseException, times: int = 1):
    remaining = {"count": times}

    def hook(m, p, body):
        if m == method and p == path and remaining["count"]:
            remaining["count"] -= 1
            raise exc

    return hook


def rules(*keys: str, action: tuple[int, int] = BLOCK) -> dict[str, tuple[int, int]]:
    return dict.fromkeys(keys, action)


def many(count: int, prefix: str = "r") -> dict[str, tuple[int, int]]:
    return rules(*(f"{prefix}{index}.example" for index in range(count)))


@contextlib.contextmanager
def quiet():
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        yield


class ReplaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.recovery = Path(self.tmp.name) / "recovery"

    def tearDown(self):
        self.tmp.cleanup()

    def sync(self, fake: FakeControlD, desired, **kwargs):
        kwargs.setdefault("apply", True)
        kwargs.setdefault("recovery_dir", self.recovery)
        with fake.patch(), quiet():
            return sync_profile(fake.client(), "profile-1", "Ads", desired, **kwargs)

    def snapshots(self) -> list[Path]:
        return sorted(self.recovery.glob("*.json")) if self.recovery.exists() else []

    def test_successful_replace_is_verified_and_leaves_no_snapshot(self):
        fake = FakeControlD({"Ads": rules("old.example", "keep.example")})
        snapshot_seen = []
        fake.hooks.append(
            lambda m, p, b: (
                snapshot_seen.append(bool(self.snapshots()))
                if m == "DELETE" and "/groups/" in p
                else None
            )
        )
        result = self.sync(fake, rules("keep.example", "new.example"))
        self.assertEqual(fake.folder("Ads"), rules("keep.example", "new.example"))
        self.assertEqual((result.mode, result.verified), ("replace", True))
        self.assertEqual((result.additions, result.removals, result.unchanged), (1, 1, 1))
        self.assertEqual(snapshot_seen, [True])
        self.assertEqual(self.snapshots(), [])

    def test_failed_rebuild_restores_and_verifies_previous_rules(self):
        fake = FakeControlD({"Ads": rules("old.example", action=ALLOW)})
        fake.hooks.append(on("POST", PREFIX + "/rules", http_error(500, {"error": {}})))
        with self.assertRaisesRegex(SyncError, "restored and verified"):
            self.sync(fake, rules("new.example"))
        self.assertEqual(fake.folder("Ads"), rules("old.example", action=ALLOW))
        self.assertEqual(self.snapshots(), [])

    def test_interrupt_during_rebuild_restores_and_reraises(self):
        fake = FakeControlD({"Ads": rules("old.example")})
        fake.hooks.append(on("POST", PREFIX + "/rules", KeyboardInterrupt()))
        with self.assertRaises(KeyboardInterrupt):
            self.sync(fake, rules("new.example"))
        self.assertEqual(fake.folder("Ads"), rules("old.example"))

    def test_failed_restore_keeps_a_snapshot_usable_as_a_source(self):
        original = {"old.example": ALLOW, "other.example": BLOCK}
        fake = FakeControlD({"Ads": original})
        fake.hooks.append(on("POST", PREFIX + "/rules", http_error(500, {}), times=5))
        with self.assertRaises(RecoveryError) as caught:
            self.sync(fake, rules("new.example"))
        [snapshot] = self.snapshots()
        self.assertIn(str(snapshot), str(caught.exception))
        self.assertEqual(load_folder_source(str(snapshot), "Ads"), original)

    def test_folder_changed_after_snapshot_is_left_alone(self):
        fake = FakeControlD({"Ads": rules("old.example")})
        reads = {"count": 0}

        def edit_on_third_read(method, path, body):
            if method == "GET" and path == PREFIX + "/rules/group-1":
                reads["count"] += 1
                if reads["count"] == 3:
                    fake.groups["group-1"]["rules"]["manual.example"] = BLOCK

        fake.hooks.append(edit_on_third_read)
        with self.assertRaisesRegex(SyncError, "changed while this run was reading it"):
            self.sync(fake, rules("new.example"))
        self.assertEqual(fake.writes(), [])
        self.assertEqual(self.snapshots(), [])

    def test_snapshot_that_cannot_be_written_stops_before_any_delete(self):
        fake = FakeControlD({"Ads": rules("old.example")})
        self.recovery.parent.mkdir(exist_ok=True)
        self.recovery.write_text("not a directory")
        with self.assertRaisesRegex(SyncError, "could not snapshot"):
            self.sync(fake, rules("new.example"))
        self.assertEqual(fake.writes(), [])

    def test_redirect_rules_are_not_replaced(self):
        fake = FakeControlD({"Ads": {"old.example": (2, 1)}})
        with self.assertRaisesRegex(SyncError, "could not snapshot"):
            self.sync(fake, rules("new.example"))
        self.assertEqual(fake.writes(), [])

    def test_rule_held_by_another_folder_is_skipped_and_reported(self):
        fake = FakeControlD({"Ads": many(3), "Manual": rules("taken.example")})
        result = self.sync(fake, {**many(3), "taken.example": BLOCK, "new.example": BLOCK})
        self.assertEqual(result.skipped, ["taken.example"])
        self.assertEqual(result.additions, 1)
        self.assertEqual(fake.folder("Ads"), {**many(3), "new.example": BLOCK})
        self.assertEqual(fake.folder("Manual"), rules("taken.example"))

    def test_old_rule_still_live_after_delete_is_not_silently_dropped(self):
        fake = FakeControlD({"Ads": rules("old.example", "gone.example")})

        def ghost(method, path, body):
            # Control D still holding the deleted folder's rule
            if method == "DELETE" and path == PREFIX + "/groups/group-1":
                fake.loose.add("old.example")

        fake.hooks.append(ghost)
        with self.assertRaisesRegex(RecoveryError, "still exist after it was deleted"):
            self.sync(fake, rules("old.example", "new.example"))

    def test_large_removal_is_refused_in_dry_run_and_apply(self):
        for apply in (False, True):
            fake = FakeControlD({"Ads": many(100)})
            with self.assertRaisesRegex(SyncError, "refusing to remove 90 of 100"):
                self.sync(fake, many(10), apply=apply)
            self.assertEqual(fake.writes(), [])

    def test_large_removal_goes_through_when_allowed(self):
        fake = FakeControlD({"Ads": many(100)})
        self.sync(fake, many(10), max_removed_ratio=1.0)
        self.assertEqual(fake.folder("Ads"), many(10))

    def test_small_folders_skip_the_removal_check(self):
        fake = FakeControlD({"Ads": many(10)})
        self.sync(fake, rules("only.example"))
        self.assertEqual(fake.folder("Ads"), rules("only.example"))

    def test_duplicate_folder_names_are_refused(self):
        fake = FakeControlD({"Ads": rules("a.example")})
        fake.add_group("Ads", rules("b.example"))
        with self.assertRaisesRegex(SyncError, "2 folders are named 'Ads'"):
            self.sync(fake, rules("new.example"))
        self.assertEqual(fake.writes(), [])

    def test_unreadable_remote_rule_stops_before_any_write(self):
        fake = FakeControlD({"Ads": {"bad entry": BLOCK}})
        with self.assertRaisesRegex(SyncError, "can't read"):
            self.sync(fake, rules("new.example"))
        self.assertEqual(fake.writes(), [])

    def test_unexpected_listing_shape_stops_before_any_write(self):
        fake = FakeControlD({"Ads": rules("old.example")})

        def opener(request, timeout):
            if request.full_url.endswith("/rules/group-1"):
                return Response({"body": {"items": []}})
            return fake.opener(request, timeout)

        with patch("controld_sync.api._open", opener), quiet():
            with self.assertRaisesRegex(SyncError, "unexpected rules listing"):
                sync_profile(fake.client(), "profile-1", "Ads", rules("new.example"), apply=True)
        self.assertEqual(fake.writes(), [])

    def test_no_changes_makes_no_writes(self):
        fake = FakeControlD({"Ads": rules("a.example")})
        result = self.sync(fake, rules("a.example"))
        self.assertEqual((result.mode, result.verified), ("unchanged", True))
        self.assertEqual(fake.writes(), [])

    def test_validate_fails_when_folder_is_missing(self):
        fake = FakeControlD()
        with self.assertRaisesRegex(SyncError, "is missing"):
            self.sync(fake, rules("a.example"), apply=False, validate_only=True)

    def test_new_folder_is_created_and_verified(self):
        fake = FakeControlD()
        result = self.sync(fake, rules("a.example", action=ALLOW))
        self.assertEqual((result.mode, result.verified), ("create", True))
        self.assertEqual(fake.folder("Ads"), rules("a.example", action=ALLOW))

    def test_incremental_update_changes_actions_and_verifies(self):
        fake = FakeControlD({"Ads": rules("a.example", "b.example")})
        result = self.sync(fake, {"a.example": ALLOW, "c.example": BLOCK}, atomic=False)
        self.assertEqual(fake.folder("Ads"), {"a.example": ALLOW, "c.example": BLOCK})
        self.assertEqual(
            (result.mode, result.action_changes, result.verified), ("incremental", 1, True)
        )

    def test_incremental_update_fails_when_remote_does_not_match(self):
        fake = FakeControlD({"Ads": rules("a.example")})

        def opener(request, timeout):
            # accept the write but never store it
            if request.method == "POST" and request.full_url.endswith("/rules"):
                return Response({"success": True})
            return fake.opener(request, timeout)

        with patch("controld_sync.api._open", opener), quiet():
            with self.assertRaisesRegex(SyncError, "verification failed.*1 missing"):
                sync_profile(
                    fake.client(), "profile-1", "Ads", rules("a.example", "b.example"),
                    apply=True, atomic=False,
                )  # fmt: skip


class ApiTests(unittest.TestCase):
    def client(self, **kwargs) -> ControlDClient:
        return ControlDClient("secret", base_url=API, sleep=lambda _: None, **kwargs)

    def test_success_false_in_a_200_response_is_an_error(self):
        payload = {"success": False, "error": {"message": "nope", "code": 40001}}
        with patch("controld_sync.api._open", lambda request, timeout: Response(payload)):
            with self.assertRaisesRegex(ApiError, "reported failure: nope") as caught:
                self.client().request("/profiles")
        self.assertEqual(caught.exception.code, 40001)

    def test_read_timeout_is_retried(self):
        calls = []

        def opener(request, timeout):
            calls.append(request.method)
            if len(calls) == 1:
                raise TimeoutError("timed out")
            return Response({"body": {"profiles": []}})

        with patch("controld_sync.api._open", opener):
            self.client().request("/profiles")
        self.assertEqual(calls, ["GET", "GET"])

    def test_write_timeout_is_not_replayed_and_says_the_outcome_is_unknown(self):
        calls = []

        def opener(request, timeout):
            calls.append(request.method)
            raise TimeoutError("timed out")

        with patch("controld_sync.api._open", opener):
            with self.assertRaisesRegex(ApiError, "may or may not have been applied"):
                self.client().request("/profiles/p/rules", "POST", {})
        self.assertEqual(calls, ["POST"])

    def test_rate_limited_write_is_retried(self):
        calls = []

        def opener(request, timeout):
            calls.append(request.method)
            if len(calls) == 1:
                raise http_error(429, {})
            return Response({"success": True})

        with patch("controld_sync.api._open", opener):
            self.client().request("/profiles/p/rules", "POST", {})
        self.assertEqual(calls, ["POST", "POST"])

    def test_retries_stop_after_the_limit(self):
        calls = []

        def opener(request, timeout):
            calls.append(request.method)
            raise http_error(503, {})

        with patch("controld_sync.api._open", opener):
            with self.assertRaisesRegex(ApiError, r"\(503\)"):
                self.client(max_retries=2).request("/profiles")
        self.assertEqual(len(calls), 3)

    def test_auth_failure_is_not_retried_and_names_the_token(self):
        calls = []

        def opener(request, timeout):
            calls.append(request.method)
            raise http_error(401, {"error": {"message": "Invalid session"}})

        with patch("controld_sync.api._open", opener):
            with self.assertRaisesRegex(ApiError, "CONTROLD_API_TOKEN"):
                self.client().request("/profiles")
        self.assertEqual(calls, ["GET"])

    def test_token_is_redacted_from_errors(self):
        def opener(request, timeout):
            raise http_error(400, {"echo": "Bearer secret"})

        with patch("controld_sync.api._open", opener):
            with self.assertRaises(ApiError) as caught:
                self.client().request("/profiles")
        self.assertNotIn("secret", str(caught.exception))

    def test_retry_after_is_capped(self):
        self.assertEqual(_retry_delay("99999", 1.0), 120.0)
        self.assertEqual(_retry_delay("3", 1.0), 3.0)
        self.assertEqual(_retry_delay("garbage", 1.5), 1.5)

    def test_api_base_rejects_other_hosts_and_credentials(self):
        for value in (
            "https://api.controld.com.evil.example",
            "https://user@api.controld.com",
            "http://api.controld.com",
        ):
            with self.assertRaises(SyncError):
                _validate_api_base(value)
        self.assertEqual(
            _validate_api_base("https://api.controld.com/"), "https://api.controld.com"
        )


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name: str, data: Any) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data) if not isinstance(data, str) else data)
        return path

    def test_directory_source_keeps_allow_actions(self):
        self.write(
            "lists/allow.json",
            {"group": {"group": "A", "action": {"do": 1}}, "rules": [{"PK": "ok.example"}]},
        )
        self.write("lists/plain.json", ["ads.example"])
        result = load_folder_source(str(self.root / "lists"), "Lists")
        self.assertEqual(result, {"ok.example": ALLOW, "ads.example": BLOCK})

    def test_directory_with_conflicting_actions_is_refused(self):
        self.write("lists/a.json", {"group": {"group": "A"}, "rules": [{"PK": "x.example"}]})
        self.write(
            "lists/b.json",
            {"group": {"group": "B"}, "rules": [{"PK": "x.example", "action": {"do": 1}}]},
        )
        with self.assertRaisesRegex(SyncError, "different action"):
            load_folder_source(str(self.root / "lists"), "Lists")

    def test_generic_json_with_actions_is_refused(self):
        with self.assertRaisesRegex(SyncError, "only read from Control D folder exports"):
            parse_folder_rules([{"PK": "x.example", "action": {"do": 1}}], "List")

    def test_redirect_actions_are_refused(self):
        data = {"group": {"group": "A"}, "rules": [{"PK": "x.example", "action": {"do": 2}}]}
        with self.assertRaisesRegex(SyncError, "redirect rules are not supported"):
            parse_folder_rules(data, "A")

    def test_mostly_invalid_source_is_refused(self):
        with self.assertRaisesRegex(SyncError, "check the source format"):
            parse_folder_rules(["0.0.0.0 a.example", "0.0.0.0 b.example", "ok.example"], "Hosts")

    def test_a_few_invalid_entries_are_dropped_with_a_warning(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = parse_folder_rules(["a.example", "b.example", "not valid"], "List")
        self.assertEqual(set(result), {"a.example", "b.example"})
        self.assertIn("ignored 1 invalid", stderr.getvalue())

    def test_comments_do_not_count_as_invalid(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            parse_folder_rules(["# list", "a.example"], "List")
        self.assertEqual(stderr.getvalue(), "")

    def test_overlong_labels_are_invalid(self):
        with self.assertRaises(SyncError):
            parse_folder_rules(["a" * 64 + ".example"], "List")

    def test_deeply_nested_json_is_an_error_not_a_crash(self):
        path = self.write("deep.json", "[" * 100000 + "]" * 100000)
        with self.assertRaisesRegex(SyncError, "nested too deeply"):
            load_folder_source(str(path), "Deep")

    def test_invalid_utf8_is_an_error(self):
        path = self.root / "bad.json"
        path.write_bytes(b'["\xff\xfe"]')
        with self.assertRaises(SyncError):
            load_folder_source(str(path), "Bad")

    def test_missing_file_is_an_error(self):
        with self.assertRaisesRegex(SyncError, "Could not read"):
            load_folder_source(str(self.root / "missing.json"), "Missing")

    def test_oversized_local_file_is_refused(self):
        path = self.write("big.json", "[]")
        with patch("controld_sync.sources.MAX_SOURCE_BYTES", 1):
            with self.assertRaisesRegex(SyncError, "larger than"):
                load_folder_source(str(path), "Big")

    def test_cache_hash_covers_actions(self):
        self.assertNotEqual(content_hash({"a.example": BLOCK}), content_hash({"a.example": ALLOW}))


class ConfigTests(unittest.TestCase):
    def config(self, **mappings) -> dict[str, Any]:
        return {
            "settings": {},
            "profiles": {"names": list(mappings)},
            "folders": {"Ads": "ads.json", "Allow": "allow.json"},
            "profile_folders": mappings,
        }

    def test_valid_mapping(self):
        self.assertEqual(mapping_problems(self.config(Kids=["Ads", "Allow"])), [])

    def test_unknown_duplicate_and_missing_mappings(self):
        problems = mapping_problems(self.config(Kids=["Ads", "Ads", "Nope"]))
        self.assertTrue(any("more than once" in item for item in problems))
        self.assertTrue(any("unknown folder 'Nope'" in item for item in problems))
        config = self.config(Kids=["Ads"])
        config["profiles"]["names"].append("Adults")
        self.assertTrue(any("'Adults' has no folders" in p for p in mapping_problems(config)))

    def test_setting_types(self):
        self.assertTrue(settings_problems({"dry_run": "false"}))
        self.assertTrue(settings_problems({"max_removed_ratio": 0}))
        self.assertTrue(settings_problems({"max_removed_ratio": 1.5}))
        self.assertEqual(settings_problems({"dry_run": False, "max_removed_ratio": 0.25}), [])


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.summary = self.root / "summary.json"
        self.write_source("ads.json", "Ads", rules("new.example"))
        self.write_source("allow.json", "Allow", rules("ok.example", action=ALLOW))
        self.write_config()

    def tearDown(self):
        self.tmp.cleanup()

    def write_source(self, name: str, group: str, entries: dict[str, tuple[int, int]]):
        (self.root / name).write_text(
            json.dumps(
                {
                    "group": {"group": group},
                    "rules": [
                        {"PK": key, "action": {"do": do, "status": status}}
                        for key, (do, status) in entries.items()
                    ],
                }
            )
        )

    def write_config(self, settings: str = "", mapping: str = '["Ads", "Allow"]'):
        (self.root / "config.toml").write_text(
            f'[settings]\napi_token = ""\ndry_run = true\n{settings}\n'
            '[profiles]\nnames = ["Kids"]\n'
            '[folders]\n"Ads" = "ads.json"\n"Allow" = "allow.json"\n'
            f"[profile_folders]\nKids = {mapping}\n"
        )

    def run_cli(self, fake: FakeControlD, *args: str) -> tuple[int, dict[str, Any]]:
        argv = ["--config", str(self.root / "config.toml"), "--summary-file", str(self.summary)]
        with (
            fake.patch(),
            patch.dict("os.environ", {"CONTROLD_API_TOKEN": "secret"}),
            quiet(),
        ):
            code = main([*argv, *args])
        return code, json.loads(self.summary.read_text())

    def test_dry_run_is_the_default_and_writes_nothing(self):
        fake = FakeControlD({"Ads": rules("old.example")})
        code, summary = self.run_cli(fake)
        self.assertEqual((code, summary["result"], summary["mode"]), (0, "success", "dry-run"))
        self.assertEqual(fake.writes(), [])
        self.assertFalse((self.root / ".controld-sync-cache.json").exists())

    def test_apply_writes_verifies_and_updates_the_cache(self):
        fake = FakeControlD({"Ads": rules("old.example")})
        code, summary = self.run_cli(fake, "--apply")
        self.assertEqual((code, summary["result"], summary["cache_updated"]), (0, "success", True))
        self.assertEqual(fake.folder("Ads"), rules("new.example"))
        self.assertEqual(fake.folder("Allow"), rules("ok.example", action=ALLOW))
        self.assertTrue(all(entry["verified"] for entry in summary["folders"]))
        cache = json.loads((self.root / ".controld-sync-cache.json").read_text())
        self.assertEqual(len(cache), 2)

    def test_one_failed_folder_is_a_partial_result_and_skips_its_cache_entry(self):
        fake = FakeControlD({"Ads": rules("old.example")})
        fake.hooks.append(on("POST", PREFIX + "/groups", http_error(400, {}), times=1))
        code, summary = self.run_cli(fake, "--apply")
        self.assertEqual((code, summary["result"]), (1, "partial"))
        self.assertEqual([item["folder"] for item in summary["failures"]], ["Ads"])
        cache = json.loads((self.root / ".controld-sync-cache.json").read_text())
        self.assertEqual(list(cache), ["profile-1:Allow"])

    def test_unrecovered_failure_stops_the_rest_of_the_profile(self):
        fake = FakeControlD({"Ads": rules("old.example")})
        fake.hooks.append(on("POST", PREFIX + "/rules", http_error(500, {}), times=5))
        code, summary = self.run_cli(fake, "--apply")
        self.assertEqual(code, 1)
        self.assertIn("not attempted", summary["failures"][1]["error"])
        self.assertIsNone(fake.folder("Allow"))

    def test_mapping_errors_stop_before_any_request(self):
        self.write_config(mapping='["Ads", "Missing"]')
        fake = FakeControlD()
        code, summary = self.run_cli(fake, "--apply")
        self.assertEqual((code, summary["result"]), (1, "failed"))
        self.assertEqual(fake.requests, [])
        self.assertIn("unknown folder 'Missing'", summary["failures"][0]["error"])

    def test_corrupt_cache_is_ignored(self):
        (self.root / ".controld-sync-cache.json").write_text("{not json")
        fake = FakeControlD()
        code, _ = self.run_cli(fake, "--apply")
        self.assertEqual(code, 0)

    def test_second_apply_is_refused_while_one_is_running(self):
        lock_path = self.root / ".controld-sync-cache.json.lock"
        with lock_path.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            code, summary = self.run_cli(FakeControlD(), "--apply")
        self.assertEqual(code, 1)
        self.assertIn("another controld-sync apply is running", summary["failures"][0]["error"])

    def test_large_removal_needs_the_override(self):
        fake = FakeControlD({"Ads": many(100)})
        code, summary = self.run_cli(fake, "--apply")
        self.assertEqual(code, 1)
        self.assertIn("--allow-large-removals", summary["failures"][0]["error"])
        self.assertEqual(fake.folder("Ads"), many(100))
        code, _ = self.run_cli(fake, "--apply", "--allow-large-removals")
        self.assertEqual((code, fake.folder("Ads")), (0, rules("new.example")))

    def test_validate_reports_drift_without_writing(self):
        fake = FakeControlD({"Ads": rules("old.example"), "Allow": rules("ok.example")})
        code, summary = self.run_cli(fake, "--validate")
        self.assertEqual(code, 1)
        self.assertEqual(fake.writes(), [])
        self.assertEqual({item["folder"] for item in summary["failures"]}, {"Ads", "Allow"})

    def test_conflicting_flags(self):
        code, summary = self.run_cli(FakeControlD(), "--apply", "--dry-run")
        self.assertEqual(code, 1)
        self.assertIn("cannot be used together", summary["failures"][0]["error"])

    def test_missing_token(self):
        argv = ["--config", str(self.root / "config.toml")]
        with patch.dict("os.environ", {"CONTROLD_API_TOKEN": ""}), quiet():
            self.assertEqual(main(argv), 1)


if __name__ == "__main__":
    unittest.main()
