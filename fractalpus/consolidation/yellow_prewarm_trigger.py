"""Live 75% Yellow detached handoff pre-warm trigger with (cid, step_index) idempotency.

Provides a fast (<10ms) non-blocking hook entrypoint that checks context
utilization against ``yellow_context_pct`` (default ``0.75``), claims an atomic
``O_CREAT | O_EXCL`` idempotency marker under ``<repo_root>/.ops/shifts/`` keyed
by ``(cid, step_index)``, and dispatches ``handoff_prewarm.trigger_prewarm_detached``
without running handoff synthesis synchronously.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.consolidation.handoff_prewarm import (
    _sanitize_cid,
    prewarm_receipt_path,
    trigger_prewarm_detached,
)

YELLOW_CONTEXT_PCT_RATIO_DEFAULT = 0.75


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_ratio(value: float) -> float:
    val = float(value)
    return val / 100.0 if val > 1.0 else val


def yellow_marker_path(repo_root: Path, cid: str, step_index: int) -> Path:
    """Return ``<repo_root>/.ops/shifts/yellow_prewarm_<sanitized_cid>_s<step>.marker``."""
    return (
        Path(repo_root)
        / ".ops"
        / "shifts"
        / f"yellow_prewarm_{_sanitize_cid(cid)}_s{int(step_index)}.marker"
    )


def _try_claim_marker(marker_path: Path, payload: dict[str, Any]) -> bool:
    """Atomically create an exclusive idempotency marker file."""
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(marker_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    except Exception:
        try:
            marker_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return True


@dataclass(frozen=True)
class YellowPrewarmResult:
    """Structured result returned by :func:`maybe_trigger_yellow_prewarm`."""

    triggered: bool
    already_triggered: bool
    reason: str
    cid: str
    step_index: int
    context_pct: float
    threshold_pct: float
    marker_path: str | None
    receipt_path: str
    pid: int | None
    dispatch_ms: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def maybe_trigger_yellow_prewarm(
    cid: str,
    step_index: int,
    context_pct: float,
    repo_root: Path | str,
    *,
    yellow_context_pct: float = YELLOW_CONTEXT_PCT_RATIO_DEFAULT,
    spawner: Callable[..., dict[str, Any]] | None = None,
) -> YellowPrewarmResult:
    """Conditionally dispatch a detached Yellow handoff pre-warm job.

    Idempotent per ``(cid, step_index)`` via an exclusive marker file under
    ``<repo_root>/.ops/shifts/``.
    """
    t0 = time.perf_counter()
    ws = Path(repo_root).resolve()
    clean_cid = str(cid or "").strip()
    step = int(step_index)
    pct_ratio = _normalize_ratio(context_pct)
    threshold_ratio = _normalize_ratio(yellow_context_pct)
    receipt = prewarm_receipt_path(ws, clean_cid or "unknown", step)

    if not clean_cid:
        return YellowPrewarmResult(
            triggered=False,
            already_triggered=False,
            reason="missing_cid",
            cid=clean_cid,
            step_index=step,
            context_pct=pct_ratio,
            threshold_pct=threshold_ratio,
            marker_path=None,
            receipt_path=str(receipt),
            pid=None,
            dispatch_ms=round((time.perf_counter() - t0) * 1000.0, 3),
        )

    if pct_ratio < threshold_ratio:
        return YellowPrewarmResult(
            triggered=False,
            already_triggered=False,
            reason="below_yellow_threshold",
            cid=clean_cid,
            step_index=step,
            context_pct=pct_ratio,
            threshold_pct=threshold_ratio,
            marker_path=None,
            receipt_path=str(receipt),
            pid=None,
            dispatch_ms=round((time.perf_counter() - t0) * 1000.0, 3),
        )

    marker = yellow_marker_path(ws, clean_cid, step)
    claimed = _try_claim_marker(
        marker,
        {
            "schema_version": "yellow_prewarm_marker/v1",
            "conversation_id": clean_cid,
            "step_index": step,
            "context_pct": pct_ratio,
            "threshold_pct": threshold_ratio,
            "claimed_utc": _utc_now(),
        },
    )
    if not claimed:
        return YellowPrewarmResult(
            triggered=False,
            already_triggered=True,
            reason="already_triggered",
            cid=clean_cid,
            step_index=step,
            context_pct=pct_ratio,
            threshold_pct=threshold_ratio,
            marker_path=str(marker),
            receipt_path=str(receipt),
            pid=None,
            dispatch_ms=round((time.perf_counter() - t0) * 1000.0, 3),
        )

    dispatch = spawner if spawner is not None else trigger_prewarm_detached
    try:
        spawn_result = dispatch(
            ws,
            clean_cid,
            context_pct=pct_ratio * 100.0,
            step_index=step,
        )
    except Exception as exc:  # noqa: BLE001
        try:
            marker.unlink(missing_ok=True)
        except OSError:
            pass
        return YellowPrewarmResult(
            triggered=False,
            already_triggered=False,
            reason=f"spawn_error:{type(exc).__name__}",
            cid=clean_cid,
            step_index=step,
            context_pct=pct_ratio,
            threshold_pct=threshold_ratio,
            marker_path=None,
            receipt_path=str(receipt),
            pid=None,
            dispatch_ms=round((time.perf_counter() - t0) * 1000.0, 3),
        )

    raw_pid = spawn_result.get("pid") if isinstance(spawn_result, dict) else None
    pid = int(raw_pid) if isinstance(raw_pid, int) else None
    return YellowPrewarmResult(
        triggered=True,
        already_triggered=False,
        reason="dispatched",
        cid=clean_cid,
        step_index=step,
        context_pct=pct_ratio,
        threshold_pct=threshold_ratio,
        marker_path=str(marker),
        receipt_path=str(receipt),
        pid=pid,
        dispatch_ms=round((time.perf_counter() - t0) * 1000.0, 3),
    )
