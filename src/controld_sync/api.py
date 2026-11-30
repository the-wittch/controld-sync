from __future__ import annotations

import http.client
import json
import random
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from .config import API_BASE
from .errors import ApiError, SyncError

MAX_RETRY_DELAY = 120.0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# a redirect would carry the bearer token to wherever it points
_open = urllib.request.build_opener(_NoRedirect).open


def _safe_error(text: str, token: str) -> str:
    return text.replace(token, "[REDACTED]") if token else text


def _retry_delay(retry_after: str | None, fallback: float) -> float:
    if not retry_after:
        return fallback
    try:
        return min(MAX_RETRY_DELAY, max(0.0, float(retry_after)))
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(retry_after)
    except (TypeError, ValueError):
        return fallback
    if target.tzinfo is None:
        target = target.replace(tzinfo=UTC)
    return min(MAX_RETRY_DELAY, max(0.0, (target - datetime.now(UTC)).total_seconds()))


def _error_fields(detail: Any) -> tuple[int | None, str]:
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except ValueError:
            return None, ""
    error = detail.get("error") if isinstance(detail, dict) else None
    if not isinstance(error, dict):
        return None, ""
    code = error.get("code")
    return (code if isinstance(code, int) else None), str(error.get("message", ""))


def _items(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if isinstance(value, dict):
        for key in ("body", "data", "profiles", "groups", "folders", "rules", "items"):
            if key in value:
                return _items(value[key])
    return []


def _list(value: Any, key: str) -> list[dict[str, Any]]:
    """Return ``body.<key>`` from a listing response, refusing anything else.

    A listing that is quietly read as empty would turn into an empty snapshot
    right before a folder is deleted, so unexpected shapes are errors.
    """
    container = value.get("body", value) if isinstance(value, dict) else None
    # Control D sends "body": [] in some responses (seen on errors), so allow it here
    if container == []:
        return []
    items = container.get(key) if isinstance(container, dict) else None
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise SyncError(f"Control D returned an unexpected {key} listing")
    return items


def _id(item: dict[str, Any]) -> str | None:
    body = item.get("body")
    if isinstance(body, dict):
        nested_items = _items(body)
        if nested_items:
            item = nested_items[0]
    nested = item.get("data")
    if isinstance(nested, dict):
        item = nested
    for key in ("id", "pk", "PK", "profile_id", "folder", "group", "hostname", "host"):
        if item.get(key) is not None:
            return str(item[key])
    return None


@dataclass
class ControlDClient:
    token: str
    base_url: str = API_BASE
    timeout: int = 60
    max_retries: int = 3
    backoff: float = 1.0
    sleep: Any = time.sleep

    def request(self, path: str, method: str = "GET", body: Any = None) -> Any:
        method = method.upper()
        url = self.base_url + "/" + path.lstrip("/")
        headers = {"Authorization": "Bearer " + self.token, "Accept": "application/json"}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=payload, headers=headers, method=method)
        raw = b""
        for attempt in range(self.max_retries + 1):
            last = attempt == self.max_retries
            delay = self.backoff * (2**attempt) * random.uniform(1.0, 1.25)
            try:
                with _open(request, timeout=self.timeout) as response:
                    raw = response.read()
                break
            except urllib.error.HTTPError as exc:
                # a 429 is refused before it's processed, so it's safe to resend even a write;
                # a 5xx on a write may have been applied, so only reads retry those
                retryable = exc.code == 429 or (method == "GET" and 500 <= exc.code < 600)
                if retryable and not last:
                    self.sleep(_retry_delay(exc.headers.get("Retry-After"), delay))
                    continue
                detail = _safe_error(exc.read().decode(errors="replace")[:500], self.token)
                code, message = _error_fields(detail)
                hint = ""
                if exc.code in (401, 403):
                    hint = " (check CONTROLD_API_TOKEN and its permissions)"
                raise ApiError(
                    f"Control D API {method} {path} failed ({exc.code}){hint}: {detail}",
                    exc.code,
                    code,
                    message,
                ) from exc
            except (OSError, http.client.HTTPException) as exc:
                # timeouts, resets, DNS and TLS failures; URLError is an OSError too
                if method == "GET" and not last:
                    self.sleep(delay)
                    continue
                reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
                unknown = "" if method == "GET" else "; the change may or may not have been applied"
                raise ApiError(
                    f"Control D API {method} {path} failed: "
                    f"{_safe_error(str(reason) or type(exc).__name__, self.token)}{unknown}",
                    None,
                ) from exc
        if not raw:
            return {}
        try:
            value = json.loads(raw)
        except ValueError as exc:
            raise SyncError(f"Control D returned invalid JSON for {method} {path}") from exc
        if isinstance(value, dict) and value.get("success") is False:
            code, message = _error_fields(value)
            raise ApiError(
                f"Control D API {method} {path} reported failure: "
                f"{_safe_error(message or json.dumps(value)[:500], self.token)}",
                200,
                code,
                message,
            )
        return value


def list_profiles(client: ControlDClient) -> list[dict[str, Any]]:
    return _list(client.request("/profiles"), "profiles")


__all__ = ["ControlDClient", "list_profiles"]
