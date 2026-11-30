from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import __version__
from .api import ControlDClient, _id, list_profiles
from .cache import content_hash, load_cache, save_cache
from .config import (
    API_BASE,
    DEFAULT_MAX_REMOVED_RATIO,
    _validate_api_base,
    load_config,
    mapping_problems,
)
from .errors import RecoveryError, SyncError
from .hagezi import generate_hagezi_config
from .sources import RuleAction, load_folder_source
from .sync import find_folder_overlaps, resolve_profiles, sync_profile


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync JSON domain lists into Control D custom-rule folders."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--config", type=Path, default=Path("config.toml"), help="(default: config.toml)"
    )
    parser.add_argument("--apply", action="store_true", help="Override config and perform writes")
    parser.add_argument(
        "--dry-run", action="store_true", help="Override config and never perform writes"
    )
    parser.add_argument(
        "--check-drift",
        action="store_true",
        help="Fail when a remote folder differs from its source",
    )
    parser.add_argument(
        "--validate", action="store_true", help="Validate remote folders without changing them"
    )
    parser.add_argument(
        "--check-updates",
        action="store_true",
        help="Check source freshness without advancing cache",
    )
    parser.add_argument(
        "--no-cache", action="store_true", help="Disable reading and writing the source cache"
    )
    parser.add_argument(
        "--allow-large-removals",
        action="store_true",
        help="Apply even when a folder would lose more than settings.max_removed_ratio",
    )
    parser.add_argument(
        "--summary-file",
        type=Path,
        metavar="PATH",
        help="Write the run summary as JSON to PATH",
    )
    parser.add_argument(
        "--list-profiles",
        action="store_true",
        help="List Control D profile names and IDs, then exit",
    )
    parser.add_argument(
        "--api-base",
        default=os.environ.get("CONTROLD_API_BASE_URL", API_BASE),
        help="Control D API URL; only api.controld.com or a loopback test server",
    )
    parser.add_argument(
        "--generate-hagezi-config",
        type=Path,
        metavar="PATH",
        help="Generate a token-free config containing all HaGeZi Control D folders",
    )
    parser.add_argument(
        "--init-profile-name",
        default="Init",
        help="Profile name assigned all generated HaGeZi folders (default: Init)",
    )
    parser.add_argument(
        "--hagezi-ref",
        default="main",
        help="HaGeZi repository ref used by --generate-hagezi-config (default: main)",
    )
    return parser


def _interrupt(signum: int, frame: Any) -> None:
    raise KeyboardInterrupt


@contextlib.contextmanager
def _apply_lock(path: Path) -> Iterator[None]:
    # flock is released by the OS when the process exits, so a crash can't leave it stuck
    try:
        import fcntl
    except ImportError:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SyncError(
                f"another controld-sync apply is running (lock {path}); wait for it to finish"
            ) from None
        yield


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    # Actions cancels with SIGINT then SIGTERM; both need to reach the rollback code
    previous = signal.signal(signal.SIGTERM, _interrupt)
    summary: dict[str, Any] = {"result": "failed", "folders": [], "failures": []}
    try:
        return _run(args, summary)
    except KeyboardInterrupt:
        summary["result"] = "interrupted"
        print("error: interrupted", file=sys.stderr)
        return 130
    except (SyncError, OSError) as exc:
        summary["failures"].append({"profile": None, "folder": None, "error": str(exc)})
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        signal.signal(signal.SIGTERM, previous)
        if args.summary_file:
            try:
                args.summary_file.write_text(
                    json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
                )
            except OSError as exc:
                print(f"error: could not write {args.summary_file}: {exc}", file=sys.stderr)


def _run(args: argparse.Namespace, summary: dict[str, Any]) -> int:
    if args.generate_hagezi_config:
        count = generate_hagezi_config(
            args.generate_hagezi_config, args.init_profile_name, args.hagezi_ref
        )
        print(
            f"Generated {args.generate_hagezi_config} with {count} HaGeZi folders "
            f"assigned to profile {args.init_profile_name!r}"
        )
        summary["result"] = "success"
        return 0
    if args.apply and args.dry_run:
        raise SyncError("--apply and --dry-run cannot be used together")
    config = load_config(args.config)
    settings = config["settings"]
    token = os.environ.get("CONTROLD_API_TOKEN") or settings.get("api_token", "").strip()
    if not token:
        raise SyncError("Set CONTROLD_API_TOKEN (or settings.api_token in config.toml)")
    client = ControlDClient(token, _validate_api_base(args.api_base))
    if args.list_profiles:
        for profile in list_profiles(client):
            profile_id = _id(profile) or "(no ID returned)"
            print(f"{profile.get('name', '(unnamed)')}\t{profile_id}")
        summary["result"] = "success"
        return 0
    problems = mapping_problems(config)
    if problems:
        raise SyncError("Invalid configuration: " + "; ".join(problems))

    apply = args.apply or (not args.dry_run and not settings.get("dry_run", True))
    writes = apply and not args.validate and not args.check_updates
    mode = (
        "check-updates"
        if args.check_updates
        else "validate"
        if args.validate
        else "apply"
        if apply
        else "dry-run"
    )
    config_dir = args.config.resolve().parent
    cache_path = (config_dir / settings.get("cache_file", ".controld-sync-cache.json")).resolve()
    recovery_dir = (config_dir / settings.get("recovery_dir", ".controld-sync-recovery")).resolve()
    lock = _apply_lock(cache_path.with_name(cache_path.name + ".lock"))
    with lock if writes else contextlib.nullcontext():
        return _sync_all(
            args, config, client, summary, mode, writes, cache_path, recovery_dir, config_dir
        )


def _sync_all(
    args: argparse.Namespace,
    config: dict[str, Any],
    client: ControlDClient,
    summary: dict[str, Any],
    mode: str,
    writes: bool,
    cache_path: Path,
    recovery_dir: Path,
    config_dir: Path,
) -> int:
    settings = config["settings"]
    folder_sources, mappings = config["folders"], config["profile_folders"]
    cache: dict[str, Any] = {}
    if not args.no_cache:
        try:
            cache = load_cache(cache_path)
        except SyncError as exc:
            # the cache only feeds the source_changed report, so a bad one isn't fatal
            print(f"warning: ignoring cache: {exc}", file=sys.stderr)
    checked_at = datetime.now(UTC).isoformat()
    summary.update(mode=mode, checked_at=checked_at, cache_updated=False)
    failures: list[dict[str, Any]] = summary["failures"]
    summaries: list[dict[str, Any]] = summary["folders"]

    def fail(profile: str, folder: str, error: str) -> None:
        failures.append({"profile": profile, "folder": folder, "error": error})
        print(f"error: [{profile}] {folder}: {error}", file=sys.stderr)

    mapped = {folder for selected in mappings.values() for folder in selected}
    folders: dict[str, dict[str, RuleAction]] = {}
    for name, source in folder_sources.items():
        if name not in mapped:
            continue
        try:
            folders[name] = load_folder_source(
                source
                if source.startswith(("http://", "https://"))
                else str((config_dir / source).resolve()),
                name,
            )
        except (SyncError, OSError, ValueError) as exc:
            fail("(source)", name, str(exc))
    profile_ids = resolve_profiles(client, list(config["profiles"]["names"]))
    max_ratio = (
        1.0
        if args.allow_large_removals
        else float(settings.get("max_removed_ratio", DEFAULT_MAX_REMOVED_RATIO))
    )
    atomic = settings.get("atomic_replace", True)
    fail_on_drift = args.check_drift or settings.get("fail_on_drift", False)
    for profile_name, profile_id in profile_ids.items():
        selected: list[str] = mappings[profile_name]
        overlaps = find_folder_overlaps(
            {name: folders[name] for name in selected if name in folders}
        )
        for message in overlaps:
            fail(profile_name, "(overlap)", message)
        if overlaps:
            continue
        for position, folder_name in enumerate(selected):
            if folder_name not in folders:
                fail(profile_name, folder_name, "source failed to load; folder left unchanged")
                continue
            desired = folders[folder_name]
            digest = content_hash(desired)
            cache_key = f"{profile_id}:{folder_name}"
            cached = cache.get(cache_key)
            cached_hash = cached.get("hash") if isinstance(cached, dict) else cached
            source_changed = cached_hash != digest
            if not source_changed:
                print(f"[{profile_name}] {folder_name!r} source unchanged")
            elif args.check_updates:
                print(f"[{profile_name}] {folder_name!r} source changed since last apply")
            entry: dict[str, Any] = {
                "profile": profile_name,
                "profile_id": profile_id,
                "folder": folder_name,
                "mode": mode,
                "desired": len(desired),
                "additions": 0,
                "removals": 0,
                "action_changes": 0,
                "unchanged": 0,
                "skipped": [],
                "verified": False,
                "checked_at": checked_at,
                "source_hash": digest,
                "source_changed": source_changed,
                "previous_source_hash": cached_hash,
            }
            if not args.check_updates:
                try:
                    result = sync_profile(
                        client,
                        profile_id,
                        folder_name,
                        desired,
                        writes,
                        atomic=atomic,
                        validate_only=args.validate,
                        max_removed_ratio=max_ratio,
                        recovery_dir=recovery_dir,
                    )
                except RecoveryError as exc:
                    cache.pop(cache_key, None)
                    fail(profile_name, folder_name, str(exc))
                    for skipped in selected[position + 1 :]:
                        fail(profile_name, skipped, "not attempted after an unrecovered failure")
                    break
                except SyncError as exc:
                    cache.pop(cache_key, None)
                    fail(profile_name, folder_name, str(exc))
                    continue
                entry.update(
                    mode=result.mode,
                    additions=result.additions,
                    removals=result.removals,
                    action_changes=result.action_changes,
                    unchanged=result.unchanged,
                    skipped=result.skipped,
                    verified=result.verified,
                )
                drift = result.additions or result.removals or result.action_changes
                if fail_on_drift and drift:
                    fail(profile_name, folder_name, "drift detected")
                    continue
                if writes and not args.no_cache:
                    cache[cache_key] = {"hash": digest, "updated_at": checked_at}
            summaries.append(entry)
    if summaries:
        print(json.dumps({"folders": summaries}, sort_keys=True))
    if failures:
        print(json.dumps({"failures": failures}, sort_keys=True))
    should_save = (writes or settings.get("write_cache", False)) and mode not in (
        "check-updates",
        "validate",
    )
    if not args.no_cache and should_save:
        save_cache(cache_path, cache)
        summary["cache_updated"] = writes
    summary["result"] = "success" if not failures else "partial" if summaries else "failed"
    return 1 if failures else 0


__all__ = ["main"]
