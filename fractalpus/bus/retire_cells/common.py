"""Tier-0 shared low-level helpers and budget finalization for bus retire cells."""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import pathlib
import sqlite3
import sys
from datetime import datetime, timezone
from typing import Any

from fractalpus.budget.ledger_cells.models import BudgetLedgerError
from fractalpus.fs_atomic import atomic_write_json as _fs_atomic_write_json

_logger = logging.getLogger(__name__)

_SPECIATION_AMORTIZE_INTERVAL_S = 300.0
_SPECIATION_AMORTIZE_EVERY_N = 5
_RSI_AMORTIZE_INTERVAL_S = 300.0
_RSI_AMORTIZE_EVERY_N = 5


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log_degraded_hook(
    organ: str,
    exc: BaseException,
    *,
    ops_dir: pathlib.Path | None = None,
) -> None:
    """Record degraded optional hook via record_degraded_organ (lazy) or stderr fallback."""
    detail = f"{type(exc).__name__}: {exc}"
    try:
        from fractalpus.bus_cells import _deps as _bus_deps

        recorder = getattr(_bus_deps, "record_degraded_organ", None)
        if callable(recorder):
            try:
                recorder(organ, exc, ops_dir=ops_dir)
                return
            except TypeError:
                try:
                    recorder(organ, detail)
                    return
                except (OSError, ValueError, TypeError, RuntimeError) as rec_exc:
                    _logger.debug("record_degraded_organ(%s) failed: %s", organ, rec_exc)
    except (ImportError, OSError, ValueError, TypeError, RuntimeError) as imp_exc:
        _logger.debug("fractalpus.bus_cells._deps unavailable for %s: %s", organ, imp_exc)
    print(f"[retire-hook] degraded organ={organ}: {detail}", file=sys.stderr, flush=True)


def _atomic_write_json_local(path: pathlib.Path, payload: Any) -> None:
    _fs_atomic_write_json(path, payload)


def _read_json_dict_safe(path: pathlib.Path) -> dict[str, Any]:
    try:
        if not path.is_file():
            return {}
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError) as exc:
        _logger.debug("Failed reading JSON dict %s: %s", path, exc)
        return {}


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _extract_latency_s(card: dict[str, Any], ctx: dict[str, Any]) -> float | None:
    for src in (card, ctx):
        for key in ("wall_seconds", "latency_s", "duration_s"):
            raw = src.get(key)
            if raw is None or isinstance(raw, bool):
                continue
            try:
                val = float(raw)
                if math.isfinite(val) and val >= 0.0:
                    return val
            except (TypeError, ValueError):
                continue
    end_dt: datetime | None = None
    for src in (card, ctx):
        for end_key in ("retired_utc", "completed_utc", "ended_utc"):
            end_dt = _parse_iso_utc(src.get(end_key))
            if end_dt is not None:
                break
        if end_dt is not None:
            break
    if end_dt is None:
        end_dt = datetime.now(timezone.utc)
    for src in (card, ctx):
        for key in ("launch_utc", "created_utc"):
            start_dt = _parse_iso_utc(src.get(key))
            if start_dt is None:
                continue
            elapsed = (end_dt - start_dt).total_seconds()
            if math.isfinite(elapsed) and elapsed >= 0.0:
                return round(elapsed, 3)
    return None


def _should_skip_auto_reap(args: argparse.Namespace) -> bool:
    if getattr(args, "reap_orphans", True) is False:
        return True
    raw_env = os.environ.get("FRACTALPUS_SKIP_AUTO_REAP", "").strip().lower()
    return raw_env in ("1", "true", "yes", "on")


def _is_expired_reservation_error(exc: BaseException) -> bool:
    """Return True when a reservation finalize error is solely due to EXPIRED state."""
    msg = str(exc)
    if "in state 'EXPIRED'" in msg or 'in state "EXPIRED"' in msg:
        return True
    return type(exc).__name__ == "ReservationStateError" and "EXPIRED" in msg


def _get_reservation_state_safe(budget_ledger: Any, res_id: str) -> str | None:
    """Best-effort read of a BudgetLedger reservation state without mutating or logging."""
    run_read = getattr(budget_ledger, "_run_read", None)
    if not callable(run_read):
        return None
    try:
        row = run_read(
            lambda conn: conn.execute(
                "SELECT state FROM reservations WHERE reservation_id = ?",
                (res_id,),
            ).fetchone()
        )
        if row is None:
            return None
        raw_state = row["state"] if isinstance(row, dict) or hasattr(row, "keys") else row[0]
        return str(raw_state or "").strip().upper() or None
    except (BudgetLedgerError, OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError, RuntimeError) as exc:
        _logger.debug("Failed reading reservation state for %s: %s", res_id, exc)
        return None


def _finalize_budget_reservation_on_retire(
    ob: Any,
    budget_ledger: Any,
    res_id: str,
    *,
    passed_flag: bool,
    actual_usd: float | None,
    rollback_flag: bool,
    target_ops: pathlib.Path,
) -> bool:
    """Finalize a launch budget reservation on retire, treating EXPIRED as a clean no-op."""
    if _get_reservation_state_safe(budget_ledger, res_id) == "EXPIRED":
        return True
    try:
        ob.budget_finalize_launch(
            budget_ledger,
            res_id,
            ok=passed_flag,
            actual_usd=actual_usd,
            reason="retired" if rollback_flag else "",
        )
        return True
    except (BudgetLedgerError, OSError, sqlite3.Error, ValueError, TypeError, KeyError, RuntimeError) as exc:
        if _is_expired_reservation_error(exc):
            return True
        _log_degraded_hook("budget_finalize_launch", exc, ops_dir=target_ops)
        return False
