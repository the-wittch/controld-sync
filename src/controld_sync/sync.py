from __future__ import annotations

import contextlib
import hashlib
import json
import re
import sys
import urllib.parse
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .api import ControlDClient, _id, _list
from .config import DEFAULT_MAX_REMOVED_RATIO
from .errors import ApiError, RecoveryError, SyncError
from .sources import DEFAULT_ACTION, RuleAction, _rule_key, load_folder_source

RULE_EXISTS = 40003
BATCH_SIZE = 500
# more conflicts than this in one folder point to something systemic, not a stray rule
MAX_SKIPPED = 25
# small folders churn by large fractions legitimately
MIN_RULES_FOR_REMOVAL_CHECK = 50


@dataclass
class SyncResult:
    mode: str
    additions: int = 0
    removals: int = 0
    action_changes: int = 0
    unchanged: int = 0
    skipped: list[str] = field(default_factory=list)
    verified: bool = False


def sync_profile(
    client: ControlDClient,
    profile_id: str,
    folder_name: str,
    desired: dict[str, RuleAction],
    apply: bool,
    atomic: bool = True,
    validate_only: bool = False,
    max_removed_ratio: float = DEFAULT_MAX_REMOVED_RATIO,
    recovery_dir: Path | None = None,
) -> SyncResult:
    if not desired:
        raise SyncError(f"[{profile_id}] refusing to sync {folder_name!r} to an empty rule set")
    prefix = f"/profiles/{urllib.parse.quote(profile_id, safe='')}"
    folder = _find_group(client, prefix, folder_name, profile_id)
    if folder is None:
        print(f"[{profile_id}] folder {folder_name!r} does not exist")
        if validate_only:
            raise SyncError(f"[{profile_id}] validation failed: folder {folder_name!r} is missing")
        if not apply:
            return SyncResult("dry-run", additions=len(desired))
        group_id = _create_group(client, prefix, folder_name, desired, profile_id)
        skipped = _write_group_rules(client, prefix, group_id, desired, profile_id)
        missing = _verify(client, prefix, group_id, desired, skipped, profile_id, folder_name)
        return SyncResult(
            "create", additions=len(desired) - len(missing), skipped=missing, verified=True
        )

    folder_id = _group_id(folder, profile_id)
    existing = _read_group_rules(client, prefix, folder_id)
    additions = sorted(set(desired) - set(existing))
    removals = sorted(set(existing) - set(desired))
    action_changes = sorted(
        key for key in set(desired) & set(existing) if desired[key] != existing[key]
    )
    result = SyncResult(
        "dry-run",
        additions=len(additions),
        removals=len(removals),
        action_changes=len(action_changes),
        unchanged=len(desired) - len(additions) - len(action_changes),
    )
    print(
        f"[{profile_id}] add {len(additions)}, "
        f"remove {len(removals) + len(action_changes)}, total {len(desired)}"
    )
    if validate_only:
        if additions or removals or action_changes:
            raise SyncError(
                f"[{profile_id}] validation failed for folder {folder_name!r}: remote differs"
            )
        result.mode, result.verified = "validate", True
        return result
    _check_removals(existing, removals, max_removed_ratio, profile_id, folder_name)
    if not apply:
        return result
    if not (additions or removals or action_changes):
        result.mode, result.verified = "unchanged", True
        return result
    if atomic and (additions or removals):
        return _replace_group(
            client,
            prefix,
            folder_id,
            folder_name,
            desired,
            existing,
            profile_id,
            recovery_dir,
            result,
        )

    # incremental: rules are unique per profile, so an action change is a delete and re-add
    result.mode = "incremental"
    for domain in action_changes:
        client.request(prefix + "/rules/" + urllib.parse.quote(domain, safe=""), "DELETE")
    changes = {key: desired[key] for key in additions + action_changes}
    skipped = _write_group_rules(client, prefix, folder_id, changes, profile_id)
    for domain in removals:
        client.request(prefix + "/rules/" + urllib.parse.quote(domain, safe=""), "DELETE")
    result.skipped = _verify(client, prefix, folder_id, desired, skipped, profile_id, folder_name)
    result.additions -= len(set(result.skipped) & set(additions))
    result.verified = True
    return result


def _check_removals(
    existing: dict[str, RuleAction],
    removals: list[str],
    max_ratio: float,
    profile_id: str,
    folder_name: str,
) -> None:
    if max_ratio >= 1 or len(existing) < MIN_RULES_FOR_REMOVAL_CHECK:
        return
    if len(removals) > max_ratio * len(existing):
        raise SyncError(
            f"[{profile_id}] refusing to remove {len(removals)} of {len(existing)} rules from "
            f"{folder_name!r} (limit {max_ratio:.0%}). Check the source; if the change is "
            "intended, rerun with --allow-large-removals or raise settings.max_removed_ratio"
        )


def _group_name(item: dict[str, Any]) -> str:
    return str(item.get("name", item.get("group", "")))


def _group_id(item: dict[str, Any], profile_id: str) -> str:
    group_id = _id(item)
    if not group_id:
        raise SyncError(f"[{profile_id}] folder {_group_name(item)!r} has no id")
    return group_id


def _find_group(
    client: ControlDClient, prefix: str, folder_name: str, profile_id: str
) -> dict[str, Any] | None:
    groups = _list(client.request(prefix + "/groups"), "groups")
    matches = [item for item in groups if _group_name(item) == folder_name]
    if len(matches) > 1:
        raise SyncError(
            f"[{profile_id}] {len(matches)} folders are named {folder_name!r}; "
            "rename or delete the extras in Control D"
        )
    return matches[0] if matches else None


def _read_group_rules(client: ControlDClient, prefix: str, folder_id: str) -> dict[str, RuleAction]:
    path = prefix + "/rules/" + urllib.parse.quote(folder_id, safe="")
    previous: dict[str, RuleAction] | None = None
    # writes take a moment to show up, so wait for two identical reads
    for _ in range(4):
        current: dict[str, RuleAction] = {}
        for item in _list(client.request(path), "rules"):
            raw = item.get("PK") or item.get("hostname") or item.get("host") or item.get("domain")
            rule = _rule_key(raw)
            if not rule:
                # an incomplete read would become an incomplete snapshot
                raise SyncError(f"group {folder_id!r} has a rule this tool can't read: {raw!r}")
            action = item.get("action")
            try:
                current[rule] = (
                    (
                        int(action.get("do", DEFAULT_ACTION[0])),
                        int(action.get("status", DEFAULT_ACTION[1])),
                    )
                    if isinstance(action, dict)
                    else DEFAULT_ACTION
                )
            except (TypeError, ValueError) as exc:
                raise SyncError(f"group {folder_id!r} rule {rule} has an invalid action") from exc
        if previous is not None and current == previous:
            return current
        previous = current
        client.sleep(0.05)
    raise SyncError(f"rules for group {folder_id!r} did not settle")


def _existing_rule(exc: ApiError) -> str | None:
    if exc.code != RULE_EXISTS or ":" not in exc.message:
        return None
    return _rule_key(exc.message.rsplit(":", 1)[1].strip())


def _write_group_rules(
    client: ControlDClient,
    prefix: str,
    group_id: str,
    rules: dict[str, RuleAction],
    profile_id: str,
) -> set[str]:
    # a hostname can only exist once per profile; one already held by another folder or
    # a manual rule rejects the whole batch, so drop it and send the rest again
    skipped: set[str] = set()
    for (do, status), values in _group_by_action(rules):
        for start in range(0, len(values), BATCH_SIZE):
            batch = values[start : start + BATCH_SIZE]
            while batch:
                try:
                    client.request(
                        prefix + "/rules",
                        "POST",
                        {"hostnames": batch, "do": do, "status": status, "group": group_id},
                    )
                    break
                except ApiError as exc:
                    hostname = _existing_rule(exc)
                    if hostname not in batch:
                        raise
                    if len(skipped) >= MAX_SKIPPED:
                        raise SyncError(
                            f"[{profile_id}] more than {MAX_SKIPPED} rules already exist "
                            "elsewhere in the profile; stopping"
                        ) from exc
                    print(
                        f"warning: [{profile_id}] {hostname} already exists elsewhere "
                        "in the profile; skipped"
                    )
                    batch = [value for value in batch if value != hostname]
                    skipped.add(hostname)
    return skipped


def _verify(
    client: ControlDClient,
    prefix: str,
    group_id: str,
    desired: dict[str, RuleAction],
    skipped: set[str],
    profile_id: str,
    folder_name: str,
) -> list[str]:
    actual = _read_group_rules(client, prefix, group_id)
    missing = skipped - set(actual)
    expected = _without(desired, missing)
    if actual != expected:
        absent = len(set(expected) - set(actual))
        extra = len(set(actual) - set(expected))
        wrong = sum(1 for key in set(actual) & set(expected) if actual[key] != expected[key])
        raise SyncError(
            f"[{profile_id}] verification failed for {folder_name!r}: {absent} missing, "
            f"{extra} unexpected and {wrong} with the wrong action"
        )
    return sorted(missing)


def _create_group(
    client: ControlDClient,
    prefix: str,
    folder_name: str,
    rules: dict[str, RuleAction],
    profile_id: str,
) -> str:
    do, status = _folder_action(rules)
    response = client.request(
        prefix + "/groups",
        "POST",
        {"name": folder_name, "do": do, "status": status},
    )
    group_id = _id(response)
    if not group_id:
        raise SyncError(f"[{profile_id}] group creation returned no id for {folder_name!r}")
    return group_id


def _snapshot_path(recovery_dir: Path, profile_id: str, folder_name: str) -> Path:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", folder_name).strip("-.") or "folder"
    digest = hashlib.sha256(folder_name.encode()).hexdigest()[:8]
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    profile = re.sub(r"[^A-Za-z0-9_-]+", "-", profile_id)
    return recovery_dir / f"{profile}-{slug}-{digest}-{stamp}.json"


def _save_snapshot(
    recovery_dir: Path | None,
    profile_id: str,
    folder_name: str,
    rules: dict[str, RuleAction],
) -> Path | None:
    """Write the folder in Control D export format so it can be used as a source to restore."""
    if recovery_dir is None or not rules:
        return None
    path = _snapshot_path(recovery_dir, profile_id, folder_name)
    group_do, group_status = _folder_action(rules)
    document = {
        "group": {"group": folder_name, "action": {"do": group_do, "status": group_status}},
        "rules": [
            {"PK": key, "action": {"do": do, "status": status}}
            for key, (do, status) in sorted(rules.items())
        ],
        "controld_sync": {"profile_id": profile_id, "saved_at": datetime.now(UTC).isoformat()},
    }
    temporary = path.with_name(path.name + ".new")
    try:
        recovery_dir.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)
        saved = load_folder_source(str(path), folder_name)
    except (OSError, SyncError) as exc:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise SyncError(
            f"[{profile_id}] could not snapshot {folder_name!r} to {path}, so it was left "
            f"unchanged: {exc}"
        ) from exc
    if saved != rules:
        raise SyncError(
            f"[{profile_id}] the snapshot of {folder_name!r} at {path} did not read back "
            "correctly, so the folder was left unchanged"
        )
    return path


def _replace_group(
    client: ControlDClient,
    prefix: str,
    folder_id: str,
    folder_name: str,
    desired: dict[str, RuleAction],
    original: dict[str, RuleAction],
    profile_id: str,
    recovery_dir: Path | None,
    result: SyncResult,
) -> SyncResult:
    # Control D has no transaction or rename, and a rule can only be in one group per
    # profile, so the old rules can't sit in a backup group while the new one is built.
    # Between the delete and a verified rebuild, the snapshot file is the only copy.
    snapshot = _save_snapshot(recovery_dir, profile_id, folder_name, original)
    try:
        current = _read_group_rules(client, prefix, folder_id)
    except BaseException:
        _discard(snapshot)
        raise
    if current != original:
        _discard(snapshot)
        raise SyncError(
            f"[{profile_id}] {folder_name!r} changed while this run was reading it; "
            "nothing was modified"
        )
    created_id: str | None = None
    try:
        client.request(prefix + "/groups/" + urllib.parse.quote(folder_id, safe=""), "DELETE")
        created_id = _create_group(client, prefix, folder_name, desired, profile_id)
        skipped = _write_group_rules(client, prefix, created_id, desired, profile_id)
        result.skipped = _verify(
            client, prefix, created_id, desired, skipped, profile_id, folder_name
        )
        lost = sorted(set(result.skipped) & set(original))
        if lost:
            raise SyncError(
                f"[{profile_id}] {len(lost)} rules from the old {folder_name!r} (e.g. {lost[0]}) "
                "still exist after it was deleted"
            )
    except BaseException as exc:
        # BaseException so Ctrl-C and a cancelled Actions run still put the folder back
        _restore(client, prefix, folder_name, original, created_id, profile_id, snapshot, exc)
        _discard(snapshot)
        if isinstance(exc, SyncError):
            raise SyncError(
                f"{exc}; the previous {len(original)} rules were restored and verified"
            ) from exc
        print(
            f"[{profile_id}] interrupted while replacing {folder_name!r}; the previous "
            f"{len(original)} rules were restored and verified",
            file=sys.stderr,
        )
        raise
    _discard(snapshot)
    result.mode, result.verified = "replace", True
    result.additions -= len(result.skipped)
    return result


def _restore(
    client: ControlDClient,
    prefix: str,
    folder_name: str,
    original: dict[str, RuleAction],
    created_id: str | None,
    profile_id: str,
    snapshot: Path | None,
    cause: BaseException,
) -> None:
    kept = f"; the snapshot is at {snapshot}" if snapshot else ""
    try:
        current = _find_group(client, prefix, folder_name, profile_id)
        if current is not None:
            current_id = _group_id(current, profile_id)
            if created_id is None and _read_group_rules(client, prefix, current_id) == original:
                return
            if created_id is not None and current_id != created_id:
                raise SyncError(f"another folder named {folder_name!r} appeared during the run")
            client.request(prefix + "/groups/" + urllib.parse.quote(current_id, safe=""), "DELETE")
        group_id = _create_group(client, prefix, folder_name, original, profile_id)
        skipped = _write_group_rules(client, prefix, group_id, original, profile_id)
        missing = _verify(client, prefix, group_id, original, skipped, profile_id, folder_name)
        if missing:
            raise SyncError(f"{len(missing)} rules could not be put back (e.g. {missing[0]})")
    except Exception as restore_exc:
        reason = str(cause) or type(cause).__name__
        raise RecoveryError(
            f"[{profile_id}] replacing {folder_name!r} failed ({reason}) "
            f"and restoring the previous {len(original)} rules also failed ({restore_exc}); "
            f"the folder may be missing or incomplete in Control D{kept}"
        ) from cause


def _discard(snapshot: Path | None) -> None:
    if snapshot is not None:
        snapshot.unlink(missing_ok=True)


def _without(rules: dict[str, RuleAction], keys: set[str]) -> dict[str, RuleAction]:
    return {key: value for key, value in rules.items() if key not in keys}


def _group_by_action(rules: dict[str, RuleAction]) -> list[tuple[RuleAction, list[str]]]:
    grouped: dict[RuleAction, list[str]] = {}
    for rule, action in rules.items():
        grouped.setdefault(action, []).append(rule)
    return [(action, sorted(values)) for action, values in sorted(grouped.items())]


def _folder_action(rules: dict[str, RuleAction]) -> RuleAction:
    return rules[sorted(rules)[0]] if rules else DEFAULT_ACTION


def find_folder_overlaps(
    folder_rules: dict[str, dict[str, RuleAction]],
) -> list[str]:
    names = sorted(folder_rules)
    messages: list[str] = []
    for index, left in enumerate(names):
        left_keys = set(folder_rules[left])
        for right in names[index + 1 :]:
            overlap = left_keys & set(folder_rules[right])
            if not overlap:
                continue
            sample = ", ".join(sorted(overlap)[:3])
            messages.append(f"{left!r} and {right!r} share {len(overlap)} rule(s) (e.g. {sample})")
    return messages


def select_non_overlapping_folders(
    folder_rules: dict[str, dict[str, RuleAction]],
) -> tuple[list[str], list[str]]:
    selected: list[str] = []
    selected_keys: set[str] = set()
    skipped: list[str] = []
    for name in sorted(folder_rules, key=lambda item: (len(folder_rules[item]), item)):
        keys = set(folder_rules[name])
        if keys & selected_keys:
            skipped.append(name)
            continue
        selected.append(name)
        selected_keys |= keys
    return sorted(selected), sorted(skipped)


def resolve_profiles(client: ControlDClient, names: list[str]) -> dict[str, str]:
    available = _list(client.request("/profiles"), "profiles")
    resolved = {}
    for name in names:
        matches = [item for item in available if str(item.get("name", "")) == name]
        if not matches:
            raise SyncError(f"Control D profile {name!r} was not found")
        if len(matches) > 1:
            raise SyncError(f"{len(matches)} Control D profiles are named {name!r}")
        profile_id = _id(matches[0])
        if not profile_id:
            raise SyncError(f"Control D profile {name!r} has no id")
        resolved[name] = profile_id
    return resolved


__all__ = [
    "SyncResult",
    "find_folder_overlaps",
    "resolve_profiles",
    "select_non_overlapping_folders",
    "sync_profile",
]
