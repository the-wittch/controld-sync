from __future__ import annotations

import tomllib
import urllib.parse
from pathlib import Path
from typing import Any

from .errors import SyncError

API_BASE = "https://api.controld.com"
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
API_HOSTS = {"api.controld.com"}

DEFAULT_MAX_REMOVED_RATIO = 0.5
_BOOL_SETTINGS = ("dry_run", "atomic_replace", "fail_on_drift", "write_cache")
_STR_SETTINGS = ("api_token", "cache_file", "recovery_dir")


def _validate_api_base(value: str) -> str:
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme != "https" and parsed.hostname not in LOOPBACK_HOSTS:
        raise SyncError("API base URL must use HTTPS, except for loopback test servers")
    if parsed.hostname not in API_HOSTS and parsed.hostname not in LOOPBACK_HOSTS:
        raise SyncError("API base URL must be api.controld.com, except for loopback test servers")
    if parsed.query or parsed.fragment or not parsed.netloc or parsed.username:
        raise SyncError(
            "API base URL must be an absolute URL without credentials, a query or a fragment"
        )
    return value.rstrip("/")


def settings_problems(settings: dict[str, Any]) -> list[str]:
    problems = []
    for key in _BOOL_SETTINGS:
        if key in settings and not isinstance(settings[key], bool):
            problems.append(f"settings.{key} must be true or false")
    for key in _STR_SETTINGS:
        if key in settings and not isinstance(settings[key], str):
            problems.append(f"settings.{key} must be a string")
    ratio = settings.get("max_removed_ratio", DEFAULT_MAX_REMOVED_RATIO)
    if isinstance(ratio, bool) or not isinstance(ratio, int | float) or not 0 < ratio <= 1:
        problems.append("settings.max_removed_ratio must be a number above 0 and at most 1")
    return problems


def mapping_problems(config: dict[str, Any]) -> list[str]:
    problems = []
    names = config.get("profiles", {}).get("names")
    if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
        return ["[profiles] names must be a non-empty array of strings"]
    if len(set(names)) != len(names):
        problems.append("[profiles] names lists a profile more than once")
    folders = config.get("folders", {})
    mappings = config.get("profile_folders", {})
    if not folders:
        problems.append("[folders] must not be empty")
    for profile in names:
        selected = mappings.get(profile)
        if not isinstance(selected, list) or not selected:
            problems.append(f"profile {profile!r} has no folders in [profile_folders]")
            continue
        if not all(isinstance(folder, str) for folder in selected):
            problems.append(f"profile {profile!r} folder names must be strings")
            continue
        if len(set(selected)) != len(selected):
            problems.append(f"profile {profile!r} lists a folder more than once")
        problems.extend(
            f"profile {profile!r} references unknown folder {folder!r}"
            for folder in selected
            if folder not in folders
        )
    return problems


def load_config(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as handle:
            config = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise SyncError(f"Could not read config file {path}: {exc}") from exc
    for section in ("settings", "profiles", "folders", "profile_folders"):
        if section not in config or not isinstance(config[section], dict):
            raise SyncError(f"Config must contain a [{section}] table")
    if any(
        not isinstance(name, str) or not isinstance(source, str)
        for name, source in config["folders"].items()
    ):
        raise SyncError("[folders] names and sources must be strings")
    problems = settings_problems(config["settings"])
    if problems:
        raise SyncError(f"Invalid configuration in {path}: " + "; ".join(problems))
    return config


__all__ = [
    "API_BASE",
    "API_HOSTS",
    "DEFAULT_MAX_REMOVED_RATIO",
    "LOOPBACK_HOSTS",
    "_validate_api_base",
    "load_config",
    "mapping_problems",
    "settings_problems",
]
