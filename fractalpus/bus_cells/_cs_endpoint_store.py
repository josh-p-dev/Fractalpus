"""Private local runtime endpoint store for Antigravity ConversationService reconnects.

Pure Python stdlib (no network egress). Persists the active loopback address and
CSRF header value to gitignored `.ops/.cs_endpoint.json` (mode 0o600 on POSIX) so
long-running background daemons (`heartbeat_supervisor`, `autopilot`) automatically
refresh after an Antigravity host restart.
"""

from __future__ import annotations

import threading

from ._shared import (
    _atomic_write_json,
    _manifest_file_lock,
    datetime,
    json,
    os,
    pathlib,
    time,
    timezone,
)

_PUBLISH_CACHE_TTL_S = 30.0
_PUBLISHED_CACHE_LOCK = threading.Lock()
_PUBLISHED_ENDPOINT_CACHE: dict[str, tuple[str, str, float]] = {}


def clear_published_endpoint_cache() -> None:
    """Clear the in-process published endpoint memoization cache (used by tests)."""
    with _PUBLISHED_CACHE_LOCK:
        _PUBLISHED_ENDPOINT_CACHE.clear()


def _ep_cache_key(ep_path: pathlib.Path) -> str:
    return os.path.normcase(os.path.abspath(str(ep_path)))


def _endpoint_matches_on_disk(ep_path: pathlib.Path, addr: str, csrf: str) -> bool:
    if not ep_path.is_file():
        return False
    existing = json.loads(ep_path.read_text(encoding="utf-8-sig"))
    return (
        isinstance(existing, dict)
        and str(existing.get("address") or "").strip() == addr
        and str(existing.get("token") or "").strip() == csrf
    )


def _cs_endpoint_path(ops_dir: pathlib.Path | str | None = None) -> pathlib.Path:
    override = os.environ.get("FRACTALPUS_CS_ENDPOINT_FILE", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    if ops_dir is not None:
        return pathlib.Path(ops_dir) / ".cs_endpoint.json"
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        return pathlib.Path(env_ops).expanduser() / ".cs_endpoint.json"
    return pathlib.Path(".ops") / ".cs_endpoint.json"


def publish_cs_endpoint(
    address: str,
    csrf_token: str,
    *,
    ops_dir: pathlib.Path | str | None = None,
) -> bool:
    """Publish live ConversationService address+CSRF to private `.ops/.cs_endpoint.json` when changed."""
    addr = str(address or "").strip()
    csrf = str(csrf_token or "").strip()
    if not addr or not csrf:
        return False
    if os.environ.get("PYTEST_CURRENT_TEST") and ops_dir is None and not os.environ.get("FRACTALPUS_CS_ENDPOINT_FILE"):
        return False
    ep_path = _cs_endpoint_path(ops_dir)
    cache_key = _ep_cache_key(ep_path)
    now_mono = time.monotonic()
    with _PUBLISHED_CACHE_LOCK:
        cached = _PUBLISHED_ENDPOINT_CACHE.get(cache_key)
        if cached is not None and cached[0] == addr and cached[1] == csrf and (now_mono - cached[2]) < _PUBLISH_CACHE_TTL_S:
            return False
    if ops_dir is None and not os.environ.get("FRACTALPUS_CS_ENDPOINT_FILE") and not ep_path.parent.is_dir():
        return False
    try:
        if _endpoint_matches_on_disk(ep_path, addr, csrf):
            with _PUBLISHED_CACHE_LOCK:
                _PUBLISHED_ENDPOINT_CACHE[cache_key] = (addr, csrf, time.monotonic())
            return False
        ep_path.parent.mkdir(parents=True, exist_ok=True)
        with _manifest_file_lock(ep_path.with_suffix(".lock")):
            check_mono = time.monotonic()
            with _PUBLISHED_CACHE_LOCK:
                cached = _PUBLISHED_ENDPOINT_CACHE.get(cache_key)
                if cached is not None and cached[0] == addr and cached[1] == csrf and (check_mono - cached[2]) < _PUBLISH_CACHE_TTL_S:
                    return False
            if _endpoint_matches_on_disk(ep_path, addr, csrf):
                with _PUBLISHED_CACHE_LOCK:
                    _PUBLISHED_ENDPOINT_CACHE[cache_key] = (addr, csrf, time.monotonic())
                return False
            payload = {
                "address": addr,
                "token": csrf,
                "updated_epoch": time.time(),
                "updated_utc": datetime.now(timezone.utc).isoformat(),
            }
            _atomic_write_json(ep_path, payload)
        if os.name != "nt":
            try:
                os.chmod(ep_path, 0o600)
            except OSError:
                pass
        with _PUBLISHED_CACHE_LOCK:
            _PUBLISHED_ENDPOINT_CACHE[cache_key] = (addr, csrf, time.monotonic())
        return True
    except Exception:
        return False


def load_fresh_cs_endpoint(
    *,
    ops_dir: pathlib.Path | str | None = None,
) -> tuple[str, str]:
    """Load refreshed ConversationService `(address, csrf_token)` from `.ops/.cs_endpoint.json`."""
    ep_path = _cs_endpoint_path(ops_dir)
    if not ep_path.is_file():
        return "", ""
    try:
        data = json.loads(ep_path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            return "", ""
        addr = str(data.get("address") or "").strip()
        csrf = str(data.get("token") or "").strip()
        if addr and csrf:
            return addr, csrf
    except Exception:
        pass
    return "", ""


def resolve_cs_credentials(
    *,
    ops_dir: pathlib.Path | str | None = None,
) -> tuple[str, str]:
    """Resolve active `(address, csrf_token)` from environment or `.ops/.cs_endpoint.json`."""
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not csrf:
        fresh_addr, fresh_csrf = load_fresh_cs_endpoint(ops_dir=ops_dir)
        if fresh_addr and fresh_csrf:
            addr, csrf = fresh_addr, fresh_csrf
            os.environ["ANTIGRAVITY_LS_ADDRESS"] = addr
            os.environ["ANTIGRAVITY_CSRF_TOKEN"] = csrf
    return addr, csrf


def refresh_cs_credentials(
    failed_addr: str,
    failed_csrf: str,
    *,
    ops_dir: pathlib.Path | str | None = None,
) -> tuple[str, str]:
    """Return a strictly fresher `(addr, csrf)` if Antigravity restarted and published a new endpoint."""
    fresh_addr, fresh_csrf = load_fresh_cs_endpoint(ops_dir=ops_dir)
    if fresh_addr and fresh_csrf and (fresh_addr != failed_addr or fresh_csrf != failed_csrf):
        os.environ["ANTIGRAVITY_LS_ADDRESS"] = fresh_addr
        os.environ["ANTIGRAVITY_CSRF_TOKEN"] = fresh_csrf
        return fresh_addr, fresh_csrf
    return "", ""
