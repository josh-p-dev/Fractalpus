"""Drop-in autopilot subsystem for ETag/304 incremental Living Issue mirror sync.

Discovered automatically via ``SUBSYSTEM_SPEC`` with zero edits to
``daemon_supervisor.py``.

Rate-limit & concurrency invariants (BV-1 #8256, Epic #8254):
- Single-writer coalesced fetch via a non-blocking process lock.
- Conditional requests using ``If-None-Match: <etag>``; HTTP ``304 Not Modified``
  preserves existing cached payloads and refreshes ``fetched_at_utc``.
- Automatic exponential TTL backoff when ``X-RateLimit-Remaining < 500`` or
  ``Retry-After`` is present; serves stale cache honestly tagged ``stale=True``.
- Zero invented concurrency caps.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SUBSYSTEM_NAME = "github_living_sync"
DEFAULT_CADENCE_SEC = 180.0
DEFAULT_TIMEOUT_SEC = 30.0
LOW_RATELIMIT_THRESHOLD = 500
BASE_BACKOFF_SEC = 60.0
MAX_BACKOFF_SEC = 3600.0

_SINGLE_FLIGHT_LOCK = threading.Lock()


def _resolve_living_issue_cache_path(repo_root: Path) -> Path:
    """Resolve ``living_issue_cache.py`` from the installed package/plugin root first."""
    candidates: list[Path] = []
    try:
        from fractalpus._paths import get_plugin_root

        plugin_root = Path(get_plugin_root())
        candidates.append(plugin_root / "scripts" / "living_issue_cache.py")
    except (ImportError, OSError, RuntimeError, ValueError):
        candidates = []
    pkg_parent = Path(__file__).resolve().parents[3]
    candidates.append(pkg_parent / "scripts" / "living_issue_cache.py")
    candidates.append(Path(repo_root) / "scripts" / "living_issue_cache.py")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        f"living_issue_cache.py not found in installed package/plugin root or {repo_root}"
    )


def _load_cache_module(repo_root: Path) -> Any:
    script_path = _resolve_living_issue_cache_path(repo_root)
    mod_name = "_fractalpus_living_issue_cache"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, script_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load {script_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: datetime | None = None) -> str:
    return (dt or _utc_now()).isoformat().replace("+00:00", "Z")


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _header_get(headers: Mapping[str, Any], key: str) -> str:
    target = key.lower()
    for k, v in headers.items():
        if str(k).lower() == target:
            return str(v)
    return ""


def _default_http_get(
    url: str,
    headers: Mapping[str, str],
    timeout_s: float = DEFAULT_TIMEOUT_SEC,
) -> tuple[int, dict[str, str], str]:
    req = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            resp_headers = {str(k): str(v) for k, v in resp.headers.items()}
            body = resp.read().decode("utf-8", errors="replace")
            return int(resp.status), resp_headers, body
    except urllib.error.HTTPError as exc:
        resp_headers = {str(k): str(v) for k, v in (exc.headers.items() if exc.headers else [])}
        return int(exc.code), resp_headers, ""


def _compute_backoff_seconds(
    remaining: int | None,
    retry_after_raw: str,
    prev_backoff_s: float,
) -> float:
    if retry_after_raw.strip():
        try:
            ra = float(retry_after_raw.strip())
            if ra > 0:
                return min(ra, MAX_BACKOFF_SEC)
        except ValueError:
            pass
    if remaining is not None and remaining < LOW_RATELIMIT_THRESHOLD:
        next_s = BASE_BACKOFF_SEC if prev_backoff_s <= 0 else prev_backoff_s * 2.0
        return min(next_s, MAX_BACKOFF_SEC)
    return 0.0


def run_github_living_sync(
    repo_root: Path,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run one coalesced incremental ETag/304 sync tick into the shared mirror cache."""
    ctx = context or {}
    root = Path(repo_root)
    cache = _load_cache_module(root)

    if not _SINGLE_FLIGHT_LOCK.acquire(blocking=False):
        return {"status": "coalesced_skip", "stale": False}

    try:
        manifest = cache.read_manifest(root)
        now = _utc_now()

        backoff_until = _parse_iso(manifest.get("backoff_until_utc"))
        if backoff_until is not None and now < backoff_until:
            return {
                "status": "backoff_active",
                "stale": True,
                "backoff_until_utc": manifest.get("backoff_until_utc", ""),
                "rate_limit_remaining": manifest.get("rate_limit_remaining"),
            }

        repo_slug = str(ctx.get("repo") or "").strip()
        if not repo_slug:
            return {"status": "skipped_no_repo", "stale": False}

        http_get: Callable[..., tuple[int, dict[str, str], str]] = ctx.get(
            "http_get", _default_http_get
        )
        issue_number = ctx.get("issue_number")
        url = (
            f"https://api.github.com/repos/{repo_slug}/issues/{int(issue_number)}"
            if issue_number is not None
            else f"https://api.github.com/repos/{repo_slug}/issues?state=open&per_page=30"
        )

        req_headers = {"Accept": "application/vnd.github+json"}
        etag = str(manifest.get("etag") or "").strip()
        if etag:
            req_headers["If-None-Match"] = etag

        status_code, resp_headers, body_text = http_get(url, req_headers)

        remaining_raw = _header_get(resp_headers, "X-RateLimit-Remaining")
        remaining: int | None = None
        if remaining_raw.strip():
            try:
                remaining = int(remaining_raw.strip())
            except ValueError:
                remaining = None

        retry_after_raw = _header_get(resp_headers, "Retry-After")
        prev_backoff_s = float(manifest.get("backoff_seconds") or 0.0)
        backoff_s = _compute_backoff_seconds(remaining, retry_after_raw, prev_backoff_s)
        backoff_until_iso = (
            _utc_iso(now + timedelta(seconds=backoff_s)) if backoff_s > 0 else ""
        )
        new_etag = _header_get(resp_headers, "ETag") or etag
        now_iso = _utc_iso(now)

        if status_code == 304:
            updated_manifest = dict(manifest)
            updated_manifest.update(
                {
                    "etag": new_etag,
                    "rate_limit_remaining": remaining,
                    "fetched_at_utc": now_iso,
                    "backoff_seconds": backoff_s,
                    "backoff_until_utc": backoff_until_iso,
                }
            )
            cache.write_manifest(root, updated_manifest)
            return {
                "status": "not_modified",
                "http_status": 304,
                "stale": bool(backoff_s > 0),
                "fetched_at_utc": now_iso,
                "etag": new_etag,
                "rate_limit_remaining": remaining,
                "backoff_seconds": backoff_s,
            }

        if status_code == 200 and body_text:
            parsed = json.loads(body_text)
            items = [parsed] if isinstance(parsed, dict) else (
                parsed if isinstance(parsed, list) else []
            )
            written = 0
            for item in items:
                if not isinstance(item, dict) or "number" not in item:
                    continue
                cache.write_cached_issue(
                    root,
                    int(item["number"]),
                    {
                        "title": item.get("title") or "",
                        "body": item.get("body") or "",
                        "comments": item.get("comments_list") or [],
                        "fetched_at_utc": now_iso,
                        "stale": bool(backoff_s > 0),
                        "state": item.get("state") or "open",
                        "updated_at": item.get("updated_at") or "",
                    },
                )
                written += 1
            updated_manifest = dict(manifest)
            updated_manifest.update(
                {
                    "etag": new_etag,
                    "rate_limit_remaining": remaining,
                    "fetched_at_utc": now_iso,
                    "backoff_seconds": backoff_s,
                    "backoff_until_utc": backoff_until_iso,
                }
            )
            cache.write_manifest(root, updated_manifest)
            return {
                "status": "synced",
                "http_status": 200,
                "written": written,
                "stale": bool(backoff_s > 0),
                "fetched_at_utc": now_iso,
                "etag": new_etag,
                "rate_limit_remaining": remaining,
                "backoff_seconds": backoff_s,
            }

        # Error or rate-limit response: preserve existing cache and record backoff.
        updated_manifest = dict(manifest)
        updated_manifest.update(
            {
                "rate_limit_remaining": remaining,
                "backoff_seconds": backoff_s or BASE_BACKOFF_SEC,
                "backoff_until_utc": backoff_until_iso or _utc_iso(now + timedelta(seconds=BASE_BACKOFF_SEC)),
            }
        )
        cache.write_manifest(root, updated_manifest)
        return {
            "status": "stale_fallback",
            "http_status": status_code,
            "stale": True,
            "rate_limit_remaining": remaining,
            "backoff_until_utc": updated_manifest["backoff_until_utc"],
        }
    finally:
        _SINGLE_FLIGHT_LOCK.release()


SUBSYSTEM_SPEC: dict[str, Any] = {
    "name": SUBSYSTEM_NAME,
    "cadence_sec": DEFAULT_CADENCE_SEC,
    "timeout_sec": DEFAULT_TIMEOUT_SEC,
    "run": run_github_living_sync,
}

__all__ = ["SUBSYSTEM_SPEC", "run_github_living_sync"]
