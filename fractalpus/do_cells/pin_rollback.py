"""Atomic pin versioning and auto-rollback circuit breaker for DO router."""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

CELL_META: dict[str, Any] = {
    "name": "pin_rollback",
    "phase": "post_route",
    "priority": 10,
}

DEFAULT_PIN_REL = Path("smartscripts") / "active_do.pin.json"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, str(path))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _default_pin() -> dict[str, Any]:
    return {
        "active_sha256": "",
        "previous_sha256": "",
        "consecutive_failures": 0,
        "circuit_open": False,
        "stage_fallback": None,
        "history": [],
        "updated_utc": _utc_now(),
    }


class PinRollbackManager:
    """Manages active_do.pin.json with atomic writes and 2-strike rollback."""

    def __init__(self, pin_path: Path | None = None) -> None:
        self.pin_path = Path(pin_path) if pin_path is not None else Path(".ops") / DEFAULT_PIN_REL

    def load_pin(self) -> dict[str, Any]:
        """Load pin state, returning safe defaults if missing or corrupt."""
        if not self.pin_path.exists():
            return _default_pin()
        try:
            raw = json.loads(self.pin_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return _default_pin()
        if not isinstance(raw, dict):
            return _default_pin()

        base = _default_pin()
        base.update(
            {
                "active_sha256": str(raw.get("active_sha256", "") or ""),
                "previous_sha256": str(raw.get("previous_sha256", "") or ""),
                "consecutive_failures": int(raw.get("consecutive_failures", 0) or 0),
                "circuit_open": bool(raw.get("circuit_open", False)),
                "stage_fallback": raw.get("stage_fallback", None),
                "history": list(raw.get("history", []))
                if isinstance(raw.get("history"), list)
                else [],
                "updated_utc": str(raw.get("updated_utc", base["updated_utc"])),
            }
        )
        return base

    def pin_version(self, sha256: str) -> dict[str, Any]:
        """Pin a new active sha256, rotating the previous one."""
        pin = self.load_pin()
        current = pin["active_sha256"]
        if current and current != sha256:
            pin["previous_sha256"] = current
        now = _utc_now()
        pin["active_sha256"] = sha256
        pin["consecutive_failures"] = 0
        pin["circuit_open"] = False
        pin["stage_fallback"] = None
        pin["updated_utc"] = now
        pin["history"].append(
            {
                "event": "pin_version",
                "sha256": sha256,
                "previous_sha256": pin["previous_sha256"],
                "timestamp_utc": now,
            }
        )
        _atomic_write_json(self.pin_path, pin)
        return pin

    def record_success(self, active_sha256: str | None = None) -> dict[str, Any]:
        """Reset consecutive failures and optionally initialize active_sha256."""
        pin = self.load_pin()
        pin["consecutive_failures"] = 0
        if active_sha256 and not pin["active_sha256"]:
            pin["active_sha256"] = active_sha256
        pin["updated_utc"] = _utc_now()
        _atomic_write_json(self.pin_path, pin)
        return pin

    def record_failure(self, error: str) -> dict[str, Any]:
        """Increment failures and auto-rollback on 2 consecutive failures."""
        pin = self.load_pin()
        now = _utc_now()
        pin["consecutive_failures"] = int(pin.get("consecutive_failures", 0)) + 1
        pin["updated_utc"] = now

        if pin["consecutive_failures"] >= 2:
            reverted_from = pin["active_sha256"]
            reverted_to = pin["previous_sha256"]
            pin["circuit_open"] = True
            pin["stage_fallback"] = 1
            if reverted_to:
                pin["active_sha256"] = reverted_to
            pin["history"].append(
                {
                    "event": "auto_rollback",
                    "error": error,
                    "reverted_from": reverted_from,
                    "reverted_to": reverted_to,
                    "timestamp_utc": now,
                }
            )
            msg = (
                f"DO_ROUTER AUTO-ROLLBACK: circuit_open=True stage_fallback=1 "
                f"reverted_from={reverted_from!r} reverted_to={reverted_to!r} "
                f"error={error!r}"
            )
            logger.error(msg)
            sys.stderr.write(msg + "\n")
            _atomic_write_json(self.pin_path, pin)
            result = dict(pin)
            result["rolled_back"] = True
            return result

        _atomic_write_json(self.pin_path, pin)
        result = dict(pin)
        result["rolled_back"] = False
        return result


def handle(ctx: dict[str, Any]) -> dict[str, Any]:
    """DO cell entry point for post-route pin rollback checks."""
    pin_manager = ctx.get("pin_manager")
    if pin_manager is not None and ctx.get("route_outcome") is not None:
        pin = pin_manager.load_pin()
        return {
            "pin_checked": True,
            "circuit_open": bool(pin.get("circuit_open", False)),
        }
    return {"pin_checked": False}


__all__ = [
    "CELL_META",
    "DEFAULT_PIN_REL",
    "PinRollbackManager",
    "handle",
]
