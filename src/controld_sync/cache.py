from __future__ import annotations

import contextlib
import hashlib
import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from .errors import SyncError


def content_hash(rules: Mapping[str, tuple[int, int]] | Iterable[str]) -> str:
    if isinstance(rules, Mapping):
        lines = sorted(f"{key}\t{do}\t{status}" for key, (do, status) in rules.items())
    else:
        lines = sorted(set(rules))
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def load_cache(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SyncError(f"Could not read cache file {path}: {exc}") from exc
    if not isinstance(value, dict) or not all(
        isinstance(k, str)
        and (isinstance(v, str) or (isinstance(v, dict) and isinstance(v.get("hash"), str)))
        for k, v in value.items()
    ):
        raise SyncError(f"Cache file {path} must contain a JSON object of hashes")
    return value


def save_cache(path: Path, cache: dict[str, Any]) -> None:
    temporary = path.with_name(path.name + ".new")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps(cache, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        temporary.replace(path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise SyncError(f"Could not write cache file {path}: {exc}") from exc


__all__ = ["content_hash", "load_cache", "save_cache"]
