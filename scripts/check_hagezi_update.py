#!/usr/bin/env python3
"""Report or safely prepare a pinned HaGeZi update; never edits by default."""

from __future__ import annotations

import argparse
import json
import re
import tomllib
import urllib.request
from pathlib import Path
from typing import Any

from validate_config import validate

from controld_sync.config import DEFAULT_MAX_REMOVED_RATIO
from controld_sync.errors import SyncError
from controld_sync.sources import load_folder_source
from controld_sync.sync import MIN_RULES_FOR_REMOVAL_CHECK

API = "https://api.github.com/repos/hagezi/dns-blocklists/commits/main"
COMPARE = "https://github.com/hagezi/dns-blocklists/compare/{old}...{new}"
URL = re.compile(r"(https://raw\.githubusercontent\.com/hagezi/dns-blocklists/)([0-9a-f]{40})(/)")


def latest_sha() -> str:
    request = urllib.request.Request(
        API, headers={"Accept": "application/vnd.github+json", "User-Agent": "controld-sync"}
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        value = json.loads(response.read())
    sha = value.get("sha") if isinstance(value, dict) else None
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise RuntimeError("GitHub returned no immutable HaGeZi commit SHA")
    return sha


def _resolve(source: str, config_dir: Path) -> str:
    return source if "://" in source else str((config_dir / source).resolve())


def folder_changes(old_text: str, new_text: str, config_dir: Path) -> list[dict[str, Any]]:
    old, new = tomllib.loads(old_text), tomllib.loads(new_text)
    ratio = new["settings"].get("max_removed_ratio", DEFAULT_MAX_REMOVED_RATIO)
    profiles: dict[str, list[str]] = {}
    for profile, selected in new["profile_folders"].items():
        for folder in selected:
            profiles.setdefault(folder, []).append(profile)
    changes = []
    for name, source in new["folders"].items():
        previous = old["folders"].get(name)
        if previous == source:
            continue
        row: dict[str, Any] = {"folder": name, "profiles": profiles.get(name, [])}
        try:
            before = load_folder_source(_resolve(previous, config_dir), name) if previous else {}
            after = load_folder_source(_resolve(source, config_dir), name)
        except SyncError as exc:
            row["error"] = str(exc)
            changes.append(row)
            continue
        removed = len(set(before) - set(after))
        row.update(
            before=len(before),
            after=len(after),
            added=len(set(after) - set(before)),
            removed=removed,
            actions=sum(1 for key in set(before) & set(after) if before[key] != after[key]),
            # same test the sync applies, so the PR shows which folders will need the override
            over_limit=len(before) >= MIN_RULES_FOR_REMOVAL_CHECK and removed > ratio * len(before),
        )
        changes.append(row)
    return changes


def render_report(changes: list[dict[str, Any]], current: set[str], newest: str) -> str:
    olds = ", ".join(f"`{sha[:7]}`" for sha in sorted(current))
    lines = [f"Updates the HaGeZi pins from {olds} to `{newest[:7]}`."]
    if len(current) == 1:
        lines[0] += f" [Upstream diff]({COMPARE.format(old=next(iter(current)), new=newest)})."
    changed = [row for row in changes if "error" in row or row["added"] or row["removed"]]
    changed += [row for row in changes if row not in changed and row.get("actions")]
    # mapped folders first; those are what the next sync applies
    changed.sort(key=lambda row: (not row["profiles"], row["folder"].lower()))
    lines.append("")
    if changed:
        lines += [
            "| Folder | Mapped to | Before | After | Added | Removed | Action changes |",
            "|---|---|--:|--:|--:|--:|--:|",
        ]
        for row in changed:
            mapped = ", ".join(row["profiles"]) or "not mapped"
            if "error" in row:
                lines.append(f"| {row['folder']} | {mapped} | could not load: {row['error']} |")
                continue
            flag = " ⚠️" if row["over_limit"] and row["profiles"] else ""
            lines.append(
                f"| {row['folder']}{flag} | {mapped} | {row['before']} | {row['after']} "
                f"| +{row['added']} | −{row['removed']} | {row['actions']} |"
            )
    else:
        lines.append("No folder gains or loses rules.")
    unchanged = len(changes) - len(changed)
    if unchanged:
        lines += ["", f"{unchanged} other pinned folders have identical rules."]
    if any(row.get("over_limit") and row["profiles"] for row in changed):
        lines += [
            "",
            "⚠️ These folders lose more rules than `max_removed_ratio` allows. The scheduled "
            "sync will refuse them; check the upstream change, then run the sync workflow "
            "manually with `allow_large_removals`.",
        ]
    lines += ["", "Nothing is applied until this is merged. CI must pass first."]
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument(
        "--update", action="store_true", help="write only safe HaGeZi pin replacements"
    )
    parser.add_argument(
        "--report",
        type=Path,
        metavar="PATH",
        help="write per-folder rule-count changes as Markdown to PATH",
    )
    args = parser.parse_args()
    problems = validate(args.config)
    if problems:
        print("Configuration is not safe to update:")
        print("\n".join(f"- {item}" for item in problems))
        return 1
    text = args.config.read_text(encoding="utf-8")
    current = {match.group(2) for match in URL.finditer(text)}
    if not current:
        print("No pinned HaGeZi sources found; nothing to update.")
        return 0
    try:
        newest = latest_sha()
    except (OSError, ValueError, json.JSONDecodeError, RuntimeError) as exc:
        print(f"HaGeZi update check unavailable: {exc}")
        return 2
    if current == {newest}:
        print(f"HaGeZi is up to date ({newest}).")
        return 0
    print(f"HaGeZi update available: {', '.join(sorted(current))} -> {newest}")
    updated = URL.sub(lambda match: match.group(1) + newest + match.group(3), text)
    if args.report:
        changes = folder_changes(text, updated, args.config.resolve().parent)
        report = render_report(changes, current, newest)
        args.report.write_text(report, encoding="utf-8")
        print(report, end="")
    if args.update:
        args.config.write_text(updated, encoding="utf-8")
        print(f"Updated {args.config}; review this change in a pull request.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
