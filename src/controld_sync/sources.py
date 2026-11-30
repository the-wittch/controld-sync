from __future__ import annotations

import http.client
import json
import re
import sys
import urllib.request
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .errors import SchemaError, SyncError

RuleAction = tuple[int, int]
DEFAULT_ACTION: RuleAction = (0, 1)
MAX_SOURCE_BYTES = 16 * 1024 * 1024
# block and allow; redirect rules need a target this tool doesn't carry
SUPPORTED_DO = (0, 1)
SUPPORTED_STATUS = (0, 1)


def _parse_json(raw: bytes | str, source: str) -> Any:
    try:
        return json.loads(raw)
    except RecursionError as exc:
        raise SyncError(f"{source} is nested too deeply to parse") from exc
    except ValueError as exc:
        raise SyncError(f"{source} is not valid JSON: {exc}") from exc


def fetch_json(url: str, headers: dict[str, str] | None = None) -> Any:
    if not url.startswith("https://"):
        raise SyncError(f"Refusing to download {url}: sources must use HTTPS")
    request = urllib.request.Request(
        url, headers={"User-Agent": "controld-sync", **(headers or {})}
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            if not response.geturl().startswith("https://"):
                raise SyncError(f"{url} redirected to a non-HTTPS location")
            raw = response.read(MAX_SOURCE_BYTES + 1)
    except (OSError, http.client.HTTPException) as exc:
        raise SyncError(f"Could not download {url}: {exc}") from exc
    if len(raw) > MAX_SOURCE_BYTES:
        raise SyncError(f"{url} is larger than {MAX_SOURCE_BYTES // (1024 * 1024)} MiB")
    return _parse_json(raw, url)


def _domain(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip().lower().rstrip(".")
    if not value or value.startswith("#") or "://" in value or "/" in value:
        return None
    if value.startswith("*."):
        value = value[2:]
    if value.startswith("||"):
        value = value[2:].split("^", 1)[0]
    if len(value) > 253:
        return None
    labels = value.split(".")
    if any(
        not label
        or len(label) > 63
        or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-_*" for c in label)
        for label in labels
    ):
        return None
    if len(labels) == 1 and not re.fullmatch(r"[a-z0-9][a-z0-9_*-]*", labels[0]):
        return None
    return value


def _rule_key(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    upper = stripped.upper()
    if re.fullmatch(r"@[A-Z0-9_-]+", upper):
        return upper
    # _domain drops a leading "*.", but Control D wildcard PKs like *.ACTOR must keep it
    if upper.startswith("*."):
        rest = _domain(stripped[2:].lower())
        if not rest:
            return None
        if "." not in rest:
            return "*." + rest.upper()
        return "*." + rest
    return _domain(stripped.lower())


_DOMAIN_KEYS = ("domain", "hostname", "host", "PK", "pk", "domains", "hosts", "entries", "rules")


def _walk_domains(value: Any, rejected: list[str] | None = None) -> Iterable[str]:
    if isinstance(value, str):
        rule = _rule_key(value)
        if rule:
            yield rule
        elif rejected is not None and value.strip() and not value.lstrip().startswith("#"):
            rejected.append(value.strip())
    elif isinstance(value, list):
        for item in value:
            yield from _walk_domains(item, rejected)
    elif isinstance(value, dict):
        if "action" in value:
            # without this, an allow list in a format we don't recognise would be imported
            # with the default block action
            raise SchemaError(
                "rule actions are only read from Control D folder exports "
                '({"group": {...}, "rules": [{"PK": ..., "action": ...}]})'
            )
        for key in _DOMAIN_KEYS:
            if key in value:
                yield from _walk_domains(value[key], rejected)


def _load_json(file: Path) -> Any:
    try:
        if file.stat().st_size > MAX_SOURCE_BYTES:
            raise SyncError(f"{file} is larger than {MAX_SOURCE_BYTES // (1024 * 1024)} MiB")
        raw = file.read_bytes()
    except OSError as exc:
        raise SyncError(f"Could not read JSON file {file}: {exc}") from exc
    return _parse_json(raw, str(file))


def validate_folder_schema(data: Any, source: str = "folder") -> tuple[str | None, list[Any]]:
    if not isinstance(data, dict) or ("group" not in data and "rules" not in data):
        return None, []
    group = data.get("group")
    if (
        not isinstance(group, dict)
        or not isinstance(group.get("group"), str)
        or not group["group"].strip()
    ):
        raise SchemaError(f"Invalid Control D folder schema in {source}: group.group is required")
    rules = data.get("rules")
    if not isinstance(rules, list):
        raise SchemaError(f"Invalid Control D folder schema in {source}: rules must be an array")
    for index, rule in enumerate(rules):
        if not isinstance(rule, dict) or not isinstance(rule.get("PK"), str):
            raise SchemaError(
                f"Invalid Control D folder schema in {source}: rules[{index}].PK is required"
            )
        if _rule_key(rule["PK"]) is None:
            raise SchemaError(
                f"Invalid Control D folder schema in {source}: invalid rules[{index}].PK"
            )
    return group["group"].strip(), rules


def _action(value: Any, default: RuleAction = DEFAULT_ACTION) -> RuleAction:
    if not isinstance(value, dict):
        return default
    do = value.get("do", default[0])
    status = value.get("status", default[1])
    if isinstance(do, bool) or not isinstance(do, int) or do not in SUPPORTED_DO:
        raise SchemaError(
            f"Control D action.do must be 0 (block) or 1 (allow), got {do!r}; "
            "redirect rules are not supported"
        )
    if isinstance(status, bool) or not isinstance(status, int) or status not in SUPPORTED_STATUS:
        raise SchemaError(f"Control D action.status must be 0 or 1, got {status!r}")
    return do, status


def _parse_rules(data: Any, source: str) -> dict[str, RuleAction]:
    group_name, rules = validate_folder_schema(data, source)
    if group_name is not None:
        group = data["group"]
        try:
            group_action = _action(group.get("action"))
            result = {
                str(_rule_key(rule["PK"])): _action(rule.get("action"), group_action)
                for rule in rules
            }
        except SchemaError as exc:
            raise SchemaError(f"{source}: {exc}") from exc
        if not result:
            raise SyncError(f"No valid domains found in {source}")
        return result
    rejected: list[str] = []
    values = data.get("rules", data) if isinstance(data, dict) else data
    try:
        keys = list(_walk_domains(values, rejected))
    except RecursionError as exc:
        raise SyncError(f"{source} is nested too deeply to parse") from exc
    except SchemaError as exc:
        raise SchemaError(f"{source}: {exc}") from exc
    result = dict.fromkeys(keys, DEFAULT_ACTION)
    if not result:
        raise SyncError(f"No valid domains found in {source}")
    if rejected:
        sample = ", ".join(repr(item[:60]) for item in rejected[:3])
        # mostly-invalid input usually means the wrong format, such as a hosts file
        if len(rejected) > len(result):
            raise SyncError(
                f"{source}: {len(rejected)} entries are not valid domains and only "
                f"{len(result)} are (e.g. {sample}); check the source format"
            )
        print(
            f"warning: {source}: ignored {len(rejected)} invalid entries (e.g. {sample})",
            file=sys.stderr,
        )
    return result


def parse_folder_rules(data: Any, fallback_name: str) -> dict[str, RuleAction]:
    return _parse_rules(data, repr(fallback_name))


def _merge(target: dict[str, RuleAction], rules: dict[str, RuleAction], source: Path) -> None:
    for key, action in rules.items():
        if target.setdefault(key, action) != action:
            raise SyncError(f"{source} gives {key} a different action than another file")


def _directory_files(source: Path) -> list[Path]:
    files = [source] if source.is_file() else sorted(source.glob("*.json"))
    if not files:
        raise SyncError(f"No JSON files found in {source}")
    return files


def load_folders(source: Path) -> dict[str, set[str]]:
    folders: dict[str, set[str]] = {}
    for file in _directory_files(source):
        data = _load_json(file)
        name, _ = validate_folder_schema(data, str(file))
        folder_name = name or file.stem
        folders.setdefault(folder_name, set()).update(_parse_rules(data, str(file)))
    return folders


def parse_folder_data(data: Any, fallback_name: str) -> set[str]:
    return set(parse_folder_rules(data, fallback_name))


def load_folder_source(source: str, fallback_name: str) -> dict[str, RuleAction]:
    if source.startswith(("https://", "http://")):
        return _parse_rules(fetch_json(source), source)
    path = Path(source)
    if path.is_dir():
        merged: dict[str, RuleAction] = {}
        for file in _directory_files(path):
            _merge(merged, _parse_rules(_load_json(file), str(file)), file)
        return merged
    return _parse_rules(_load_json(path), str(path))


def load_domains(source: Path) -> list[str]:
    folders = load_folders(source)
    return sorted(set().union(*folders.values()))


__all__ = [
    "fetch_json",
    "load_domains",
    "load_folder_source",
    "load_folders",
    "parse_folder_data",
    "parse_folder_rules",
    "validate_folder_schema",
    "RuleAction",
]
