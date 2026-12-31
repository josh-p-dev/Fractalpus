"""SS-31 intervention-aware trust & routing prior updater.

Consumes :class:`fractalpus.eval.intervention_telemetry.InterventionRecord`
events classified by :func:`fractalpus.eval.consequential_perturbation.score_intervention_outcome`:

- ``warning_issued=True, plan_delta_detected=True, outcome="pass"``
  (``prevented_failure_positive_intervention``) -> strictly increases scar trust
  weight, risk priority, and positive routing prior credit.
- ``warning_issued=True, plan_delta_detected=False, outcome="fail"``
  (``true_positive_unheeded_warning``) -> preserves high risk priority and logs
  an ignored-warning escalation.
- ``warning_issued=True, plan_delta_detected=False, outcome="pass"``
  (``false_positive_no_intervention``) -> gently decays noisy-alarm weight ONLY
  after repeated harmless ignores and NEVER decays warnings that previously
  prevented a disaster (altered a plan and succeeded).

Also exposes zero-ceremony autonomic bridge functions ready to plug into
``thompson_bandit.py``, ``memory_cone_injector.py``, and ``bus/retire.py``.

Thin re-export facade over :mod:`fractalpus.routing.credit_cells`.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from fractalpus.routing.credit_cells import (  # noqa: F401
    _IO_LOCK,
    _MAX_ESCALATION_HISTORY,
    DEFAULT_MAX_RISK_PRIORITY,
    DEFAULT_MAX_TRUST_WEIGHT,
    DEFAULT_NOISY_ALARM_DECAY_FACTOR,
    DEFAULT_NOISY_ALARM_MIN_STREAK,
    DEFAULT_NOISY_ALARM_MIN_TRUST,
    DEFAULT_PREVENTED_ALPHA_CREDIT,
    DEFAULT_PREVENTED_PRIORITY_BOOST,
    DEFAULT_PREVENTED_TRUST_BOOST,
    DEFAULT_UNHEEDED_BETA_PENALTY,
    DEFAULT_UNHEEDED_PRIORITY_BOOST,
    DEFAULT_UNHEEDED_PRIORITY_FLOOR,
    ESCALATIONS_REL_PATH,
    TRUST_STATE_REL_PATH,
    InterventionCreditResult,
    WarningTrustState,
    _atomic_append_jsonl,
    _atomic_write_json,
    _coerce_record,
    _default_ops_dir,
    _utc_now_iso,
    apply_intervention_credit_to_bandit,
    on_lane_retire_record_intervention_credit,
    rerank_cone_scars_with_intervention_trust,
    resolve_escalations_path,
    resolve_trust_state_path,
    update_scar_and_routing_trust,
    update_scar_and_routing_trust_batch,
)
from fractalpus.routing.credit_cells import load_trust_store as _raw_load_trust_store
from fractalpus.routing.credit_cells import save_trust_store as _raw_save_trust_store

_CACHE_LOCK = threading.Lock()
_TRUST_STORE_CACHE: dict[str, tuple[int, int, int, dict[str, WarningTrustState]]] = {}
_ESCALATION_CURSOR_CACHE: dict[str, dict[str, Any]] = {}


def load_trust_store(
    *,
    ops_dir: str | Path | None = None,
    state_path: str | Path | None = None,
) -> dict[str, WarningTrustState]:
    """Load trust store with O(1) ``(inode, size, mtime_ns)`` stat-keyed caching."""
    target = (
        Path(state_path)
        if state_path is not None
        else resolve_trust_state_path(ops_dir=ops_dir)
    )
    cache_key = str(target.resolve(strict=False))
    if not target.is_file():
        with _CACHE_LOCK:
            _TRUST_STORE_CACHE.pop(cache_key, None)
        return _raw_load_trust_store(ops_dir=ops_dir, state_path=state_path)
    st = target.stat()
    sig = (int(getattr(st, "st_ino", 0)), int(st.st_size), int(st.st_mtime_ns))
    with _CACHE_LOCK:
        cached = _TRUST_STORE_CACHE.get(cache_key)
        if cached is not None and cached[:3] == sig:
            return dict(cached[3])
    loaded = _raw_load_trust_store(ops_dir=ops_dir, state_path=state_path)
    with _CACHE_LOCK:
        _TRUST_STORE_CACHE[cache_key] = (sig[0], sig[1], sig[2], dict(loaded))
    return dict(loaded)


def save_trust_store(
    store: dict[str, WarningTrustState],
    *,
    ops_dir: str | Path | None = None,
    state_path: str | Path | None = None,
) -> Path:
    """Persist trust store and invalidate its stat cache entry."""
    result = _raw_save_trust_store(store, ops_dir=ops_dir, state_path=state_path)
    cache_key = str(Path(result).resolve(strict=False))
    with _CACHE_LOCK:
        _TRUST_STORE_CACHE.pop(cache_key, None)
    return result


def load_escalations_incremental(
    path: Path | str | None = None,
    *,
    ops_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Incrementally read append-only escalation JSONL records in O(1) when unchanged.

    Handles truncation and rotation by resetting the cursor when the file inode
    changes or the file shrinks below the last read byte offset.
    """
    target = Path(path) if path is not None else resolve_escalations_path(ops_dir=ops_dir)
    cache_key = str(target.resolve(strict=False))
    with _CACHE_LOCK:
        if not target.is_file():
            _ESCALATION_CURSOR_CACHE.pop(cache_key, None)
            return []
        st = target.stat()
        inode = int(getattr(st, "st_ino", 0))
        size = int(st.st_size)
        mtime_ns = int(st.st_mtime_ns)
        entry = _ESCALATION_CURSOR_CACHE.get(cache_key)
        if (
            entry is not None
            and entry["inode"] == inode
            and entry["size"] == size
            and entry["mtime_ns"] == mtime_ns
        ):
            return list(entry["records"])

        if entry is None or entry["inode"] != inode or size < entry["offset"] or size < entry["size"]:
            entry = {"inode": inode, "size": size, "mtime_ns": mtime_ns, "offset": 0, "records": []}
            _ESCALATION_CURSOR_CACHE[cache_key] = entry

        with target.open("rb") as fh:
            fh.seek(entry["offset"])
            chunk = fh.read()
        if chunk:
            consumed = 0
            for raw_bytes in chunk.splitlines(keepends=True):
                if not raw_bytes.endswith((b"\n", b"\r")):
                    continue
                consumed += len(raw_bytes)
                stripped = raw_bytes.decode("utf-8", errors="replace").strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except ValueError:
                    continue
                if isinstance(parsed, dict):
                    entry["records"].append(parsed)
            entry["offset"] += consumed
        entry["inode"] = inode
        entry["size"] = size
        entry["mtime_ns"] = mtime_ns
        return list(entry["records"])


def reset_intervention_credit_caches() -> None:
    """Clear in-memory trust store and escalation cursor caches."""
    with _CACHE_LOCK:
        _TRUST_STORE_CACHE.clear()
        _ESCALATION_CURSOR_CACHE.clear()


__all__ = [
    "ESCALATIONS_REL_PATH",
    "TRUST_STATE_REL_PATH",
    "InterventionCreditResult",
    "WarningTrustState",
    "apply_intervention_credit_to_bandit",
    "load_escalations_incremental",
    "load_trust_store",
    "on_lane_retire_record_intervention_credit",
    "rerank_cone_scars_with_intervention_trust",
    "reset_intervention_credit_caches",
    "resolve_escalations_path",
    "resolve_trust_state_path",
    "save_trust_store",
    "update_scar_and_routing_trust",
    "update_scar_and_routing_trust_batch",
]
