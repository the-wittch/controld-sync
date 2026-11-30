#!/usr/bin/env python3
"""Validate the repository configuration without contacting Control D."""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path
from urllib.parse import urlparse

try:
    import controld_sync  # noqa: F401
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from controld_sync.config import mapping_problems, settings_problems
from controld_sync.sources import load_folder_source
from controld_sync.sync import find_folder_overlaps

SHA = re.compile(r"^[0-9a-f]{40}$")


def validate(path: Path) -> list[str]:
    errors: list[str] = []
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        return [f"cannot parse {path}: {exc}"]
    for section in ("settings", "profiles", "folders", "profile_folders"):
        if not isinstance(data.get(section), dict):
            errors.append(f"missing [{section}] table")
    if errors:
        return errors
    settings = data["settings"]
    if settings.get("api_token", "") != "":
        errors.append("settings.api_token must be empty; use CONTROLD_API_TOKEN")
    errors.extend(settings_problems(settings))
    folders = data["folders"]
    for name, source in folders.items():
        if not isinstance(source, str):
            errors.append(f"{name}: source must be a string")
            continue
        parsed = urlparse(source)
        if parsed.scheme:
            if parsed.scheme != "https":
                errors.append(f"{name}: source must use HTTPS")
            if parsed.hostname == "raw.githubusercontent.com":
                parts = parsed.path.strip("/").split("/")
                if len(parts) < 3 or not SHA.fullmatch(parts[2]):
                    errors.append(f"{name}: GitHub source must contain a 40-character commit SHA")
    errors.extend(mapping_problems(data))
    if errors:
        return errors

    config_dir = path.resolve().parent
    mappings = data["profile_folders"]
    for profile in data["profiles"]["names"]:
        loaded = {}
        for folder in mappings[profile]:
            source = folders[folder]
            resolved = (
                source
                if source.startswith(("http://", "https://"))
                else str((config_dir / source).resolve())
            )
            try:
                loaded[folder] = load_folder_source(resolved, folder)
            except (OSError, ValueError, RuntimeError) as exc:
                errors.append(
                    f"profile {profile!r} folder {folder!r}: could not load source: {exc}"
                )
        for message in find_folder_overlaps(loaded):
            errors.append(
                f"profile {profile!r}: {message} (Control D custom rules are unique per profile)"
            )
    return errors


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("config.toml")
    problems = validate(target)
    if problems:
        for problem in problems:
            print(f"::error::{problem}", file=sys.stderr)
        raise SystemExit(1)
    print(f"{target}: valid")
