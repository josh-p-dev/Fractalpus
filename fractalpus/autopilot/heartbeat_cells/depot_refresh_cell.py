"""Autonomic heartbeat cell for read-only inbound Smartscript-Depot auto-refresh."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.depot.inbound_auto_refresh import (
    DEFAULT_STATE_FILENAME,
    InboundRefreshConfig,
    refresh_inbound_depot,
)

DEFAULT_DEPOT_REFRESH_INTERVAL_SEC: float = 3600.0


def _read_last_refresh_ts(cache_dir: Path) -> float | None:
    state_path = cache_dir / DEFAULT_STATE_FILENAME
    if not state_path.is_file():
        return None
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    ts_str = raw.get("last_checked_at") or raw.get("last_refresh_at")
    if not isinstance(ts_str, str) or not ts_str.strip():
        return None
    try:
        parsed = datetime.fromisoformat(ts_str)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return None


def run_depot_refresh_tick(
    *,
    manifest_url: str | None = None,
    cache_dir: str | Path | None = None,
    interval_sec: float = DEFAULT_DEPOT_REFRESH_INTERVAL_SEC,
    timeout_sec: float = 10.0,
    now_ts: float | None = None,
    last_run_ts: float | None = None,
    fetcher: Any = None,
    require_signature: bool = False,
    trusted_keys: dict[str, bytes | str] | None = None,
    signature_secret: bytes | str | None = None,
) -> dict[str, Any]:
    """Run one non-blocking, cadence-gated inbound Smartscript-Depot refresh tick.

    Fails open on network errors so Autopilot never stalls.
    """
    if not manifest_url:
        return {"ok": True, "skipped": True, "reason": "no_manifest_url"}
    if cache_dir is None:
        return {"ok": True, "skipped": True, "reason": "no_cache_dir"}

    resolved_cache = Path(cache_dir).expanduser()
    current_ts = float(now_ts) if now_ts is not None else time.time()
    effective_last = last_run_ts if last_run_ts is not None else _read_last_refresh_ts(resolved_cache)

    if effective_last is not None and (current_ts - effective_last) < float(interval_sec):
        return {
            "ok": True,
            "skipped": True,
            "reason": "interval_not_elapsed",
            "elapsed_sec": round(current_ts - effective_last, 3),
            "interval_sec": float(interval_sec),
        }

    config = InboundRefreshConfig(
        manifest_url=manifest_url,
        cache_dir=resolved_cache,
        timeout_sec=timeout_sec,
        require_signature=require_signature,
        trusted_keys=trusted_keys,
        signature_secret=signature_secret,
    )
    try:
        result = refresh_inbound_depot(config, fetcher=fetcher)
    except Exception as exc:  # noqa: BLE001 - fail-open heartbeat cell
        return {
            "ok": True,
            "skipped": False,
            "degraded": True,
            "reason": "refresh_error",
            "error": str(exc),
        }

    payload = result.to_dict()
    if not result.ok:
        # Fail-open for Autopilot liveness while surfacing degraded status.
        payload["degraded"] = True
        payload["ok"] = True
    return payload


__all__ = [
    "DEFAULT_DEPOT_REFRESH_INTERVAL_SEC",
    "run_depot_refresh_tick",
]
