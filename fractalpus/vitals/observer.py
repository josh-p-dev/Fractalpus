"""Observer traffic accounting, witness reconciliation, and done-audit deduplication."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.vitals.common import (
    OBSERVER_RECOVERY_CONSECUTIVE_WITNESSED,
    TERMINAL_WITNESS_STAGES,
    _ATTEMPT_WITNESS_STAGES,
    _FAILURE_WITNESS_STAGES,
    _OBSERVER_EXPECTED_FILENAME,
    _OBSERVER_WITNESSED_FILENAME,
    _read_jsonl_objects,
)

def _normalize_traffic_bucket(source: Any) -> str:
    """Map an event source label into one of ``synthetic_canary``, ``cache_hit``, ``organic``."""
    raw = str(source or "organic").strip().lower()
    if raw in {"synthetic_canary", "canary", "synthetic"}:
        return "synthetic_canary"
    if raw in {"cache_hit", "cache"}:
        return "cache_hit"
    return "organic"


def _empty_causal_chain() -> dict[str, int]:
    return {
        "eligible": 0,
        "attempt_or_valid_cache_hit": 0,
        "valid_response": 0,
        "consumer_decision": 0,
        "independently_witnessed_effect": 0,
    }


def _empty_traffic_counts() -> dict[str, int]:
    return {
        "synthetic_canary": 0,
        "cache_hit": 0,
        "organic": 0,
    }


def _observer_key(record: Mapping[str, Any]) -> tuple[str, int, str]:
    """Return canonical ``(event_id, revision, deadline)`` tuple key."""
    event_id = str(record.get("event_id", ""))
    rev_raw = record.get("revision", 1)
    if isinstance(rev_raw, bool) or not isinstance(rev_raw, (int, float)):
        revision = 1
    else:
        revision = int(rev_raw)
    deadline_raw = record.get("deadline")
    if deadline_raw is None:
        deadline_raw = record.get("deadline_ts")
    if deadline_raw is None:
        deadline_raw = record.get("deadline_s")
    if isinstance(deadline_raw, (int, float)) and not isinstance(deadline_raw, bool):
        deadline = f"{float(deadline_raw):.6f}"
    else:
        deadline = str(deadline_raw or "")
    return (event_id, revision, deadline)


def record_eligible_event(
    event_id: str,
    *,
    revision: int = 1,
    deadline_s: float = 60.0,
    ops_dir: Path | str | None = None,
    source: str = "organic",
    now_ts: float | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Record an eligible upstream event in ``.ops/observer_expected.jsonl``."""
    target_ops = Path(ops_dir).expanduser() if ops_dir is not None else (Path.cwd() / ".ops")
    ts = float(now_ts) if now_ts is not None else time.time()
    deadline_val = float(deadline_s)
    deadline_ts = ts + deadline_val
    bucket = _normalize_traffic_bucket(source)

    entry: dict[str, Any] = {
        "event_id": str(event_id),
        "revision": int(revision),
        "deadline_s": deadline_val,
        "deadline": round(deadline_ts, 6),
        "recorded_at": ts,
        "observer_heartbeat_ts": ts,
        "source": bucket,
    }
    if metadata is not None:
        entry["metadata"] = dict(metadata)

    target_ops.mkdir(parents=True, exist_ok=True)
    expected_path = target_ops / _OBSERVER_EXPECTED_FILENAME
    with expected_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
    return entry


def record_witnessed_event(
    event_id: str,
    *,
    revision: int = 1,
    stage: str = "independently_witnessed_effect",
    deadline: float | str | None = None,
    ops_dir: Path | str | None = None,
    source: str = "organic",
    now_ts: float | None = None,
    effect_witnessed: bool | None = None,
    valid_response: bool | None = None,
    consumer_decision: bool | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Record a witnessed observer event in ``.ops/observer_witnessed.jsonl`` (fail-open)."""
    target_ops = Path(ops_dir).expanduser() if ops_dir is not None else (Path.cwd() / ".ops")
    ts = float(now_ts) if now_ts is not None else time.time()
    bucket = _normalize_traffic_bucket(source)

    entry: dict[str, Any] = {
        "event_id": str(event_id),
        "revision": int(revision),
        "stage": str(stage),
        "recorded_at": ts,
        "source": bucket,
    }
    if deadline is not None:
        entry["deadline"] = round(float(deadline), 6) if isinstance(deadline, (int, float)) and not isinstance(deadline, bool) else deadline
    if effect_witnessed is not None:
        entry["effect_witnessed"] = bool(effect_witnessed)
    if valid_response is not None:
        entry["valid_response"] = bool(valid_response)
    if consumer_decision is not None:
        entry["consumer_decision"] = bool(consumer_decision)
    if metadata is not None:
        entry["metadata"] = dict(metadata)

    try:
        target_ops.mkdir(parents=True, exist_ok=True)
        witnessed_path = target_ops / _OBSERVER_WITNESSED_FILENAME
        with witnessed_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
    except OSError:
        pass
    return entry


def _emit_observer_telemetry(
    *,
    target_ops: Path,
    health_state: str,
    expected_count: int,
    witnessed_count: int,
    missed_count: int,
) -> None:
    """Emit default-ON DecisionContractV1 + DecisionEffectV1 telemetry (fail-open)."""
    if not (target_ops.is_dir() or os.environ.get("FRACTALPUS_OPS_DIR")):
        return
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        organ_id = "fractalpus.vitals.observer"
        effective = health_state in {"healthy", "degraded"}
        eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else target_ops
        record_organ_activation(
            organ_id,
            phase="post_tool_use",
            invoked=True,
            effective=effective,
            provenance="live_execution",
            decision_contract={
                "schema_version": "DecisionContractV1",
                "producer_id": organ_id,
                "identified_consumer": "fractalpus.vitals.runner",
                "activation_mechanism": "post_tool_use:reconcile_observer_events",
                "default_on": True,
            },
            decision_effect={
                "schema_version": "DecisionEffectV1",
                "producer_id": organ_id,
                "claimed_state": "EFFECTIVE" if effective else "INVOKED",
                "provenance": "live_execution",
                "crash_count": 0,
                "behavioral_delta": {
                    "changed": effective,
                    "before": "unreconciled",
                    "after": (
                        f"health_state={health_state}:expected={expected_count}"
                        f":witnessed={witnessed_count}:missed={missed_count}"
                    ),
                    "receipt_id": (
                        f"observer:{health_state}:{expected_count}"
                        f":{witnessed_count}:{missed_count}"
                    ),
                },
            },
            detail={
                "surface": "post_tool_use",
                "event": "observer.traffic_accounted",
                "health_state": health_state,
                "expected_count": expected_count,
                "witnessed_count": witnessed_count,
                "missed_count": missed_count,
            },
            ops_dir=eff_ops,
        )
    except Exception:
        return


def reconcile_observer_events(
    *,
    ops_dir: Path | str | None = None,
    now_ts: float | None = None,
    observer_heartbeat_ts: float | None = None,
    max_observer_staleness_s: float = 300.0,
    recovery_window: int = OBSERVER_RECOVERY_CONSECUTIVE_WITNESSED,
) -> dict[str, Any]:
    """Reconcile expected vs witnessed observer events and classify health state."""
    target_ops = Path(ops_dir).expanduser() if ops_dir is not None else (Path.cwd() / ".ops")
    now = float(now_ts) if now_ts is not None else time.time()
    max_staleness = float(max_observer_staleness_s)

    expected_path = target_ops / _OBSERVER_EXPECTED_FILENAME
    witnessed_path = target_ops / _OBSERVER_WITNESSED_FILENAME

    expected_records = _read_jsonl_objects(expected_path)
    witnessed_records = _read_jsonl_objects(witnessed_path)

    causal_chain = _empty_causal_chain()
    traffic_counts = _empty_traffic_counts()

    # Check explicit heartbeat staleness first.
    explicit_hb_stale = (
        observer_heartbeat_ts is not None
        and (now - float(observer_heartbeat_ts)) > max_staleness
    )

    if not expected_records:
        if explicit_hb_stale:
            _emit_observer_telemetry(
                target_ops=target_ops,
                health_state="telemetry_unknown",
                expected_count=0,
                witnessed_count=0,
                missed_count=0,
            )
            return {
                "health_state": "telemetry_unknown",
                "observer_stale": True,
                "expected_count": 0,
                "witnessed_count": 0,
                "missed_count": 0,
                "pending_count": 0,
                "missed_events": [],
                "trailing_consecutive_witnessed": 0,
                "historical_missed_count": 0,
                "recovered_from_missed": False,
                "causal_chain": causal_chain,
                "traffic_counts": traffic_counts,
            }
        _emit_observer_telemetry(
            target_ops=target_ops,
            health_state="no_opportunity",
            expected_count=0,
            witnessed_count=0,
            missed_count=0,
        )
        return {
            "health_state": "no_opportunity",
            "observer_stale": False,
            "expected_count": 0,
            "witnessed_count": 0,
            "missed_count": 0,
            "pending_count": 0,
            "missed_events": [],
            "trailing_consecutive_witnessed": 0,
            "historical_missed_count": 0,
            "recovered_from_missed": False,
            "causal_chain": causal_chain,
            "traffic_counts": traffic_counts,
        }

    # Deduplicate expected events by (event_id, revision, deadline).
    expected_by_key: dict[tuple[str, int, str], dict[str, Any]] = {}
    missing_observer_meta = False
    latest_meta_ts: float | None = None

    for rec in expected_records:
        key = _observer_key(rec)
        expected_by_key[key] = rec
        rec_ts = rec.get("observer_heartbeat_ts", rec.get("recorded_at"))
        if isinstance(rec_ts, bool) or not isinstance(rec_ts, (int, float)):
            missing_observer_meta = True
        else:
            val = float(rec_ts)
            if latest_meta_ts is None or val > latest_meta_ts:
                latest_meta_ts = val

    # Index ALL witnessed records by exact key and fallback (event_id, revision)
    # so a later non-terminal attempt/failure never shadows a terminal witness.
    witnessed_by_key: dict[tuple[str, int, str], list[dict[str, Any]]] = {}
    witnessed_by_pair: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for rec in witnessed_records:
        key = _observer_key(rec)
        if rec.get("deadline") is not None or rec.get("deadline_ts") is not None:
            witnessed_by_key.setdefault(key, []).append(rec)
        else:
            witnessed_by_pair.setdefault((key[0], key[1]), []).append(rec)

    matched_count = 0
    missed_events: list[dict[str, Any]] = []
    pending_count = 0
    resolved_outcomes: list[tuple[float, int, bool]] = []

    for seq_idx, (key, exp) in enumerate(expected_by_key.items()):
        bucket = _normalize_traffic_bucket(exp.get("source"))
        traffic_counts[bucket] += 1

        rec_ts_raw = exp.get("recorded_at")
        deadline_raw = exp.get("deadline", exp.get("deadline_ts"))
        if isinstance(rec_ts_raw, (int, float)) and not isinstance(rec_ts_raw, bool):
            sort_ts = float(rec_ts_raw)
        elif isinstance(deadline_raw, (int, float)) and not isinstance(deadline_raw, bool):
            sort_ts = float(deadline_raw)
        else:
            sort_ts = 0.0

        matched_wits = list(witnessed_by_key.get(key, ())) + list(
            witnessed_by_pair.get((key[0], key[1]), ())
        )

        if matched_wits:
            has_terminal = False
            has_attempt = False
            has_valid_resp = False
            has_consumer_dec = False

            for wit in matched_wits:
                raw_stage = wit.get("stage")
                stage = str(raw_stage).strip().lower() if raw_stage is not None else ""
                is_terminal = (wit.get("effect_witnessed") is not False) and (
                    stage in TERMINAL_WITNESS_STAGES or wit.get("effect_witnessed") is True
                )
                if is_terminal:
                    has_terminal = True
                    has_attempt = True
                    has_valid_resp = True
                    has_consumer_dec = True
                    continue

                if (
                    stage in (_ATTEMPT_WITNESS_STAGES | {"valid_response", "consumer_decision"})
                    or wit.get("attempted") is True
                    or wit.get("cache_hit") is True
                    or wit.get("valid_response") is True
                    or wit.get("consumer_decision") is True
                ):
                    has_attempt = True
                if stage not in _FAILURE_WITNESS_STAGES:
                    if stage in {"valid_response", "consumer_decision"} or wit.get("valid_response") is True:
                        has_valid_resp = True
                    if stage == "consumer_decision" or wit.get("consumer_decision") is True:
                        has_consumer_dec = True

            if has_attempt:
                causal_chain["attempt_or_valid_cache_hit"] += 1
            if has_valid_resp:
                causal_chain["valid_response"] += 1
            if has_consumer_dec:
                causal_chain["consumer_decision"] += 1
            if has_terminal:
                matched_count += 1
                causal_chain["independently_witnessed_effect"] += 1
                resolved_outcomes.append((sort_ts, seq_idx, True))
                continue

        if isinstance(deadline_raw, (int, float)) and not isinstance(deadline_raw, bool):
            deadline_ts = float(deadline_raw)
        else:
            rec_ts = exp.get("recorded_at")
            ds_raw = exp.get("deadline_s", 60.0)
            base_ts = float(rec_ts) if isinstance(rec_ts, (int, float)) and not isinstance(rec_ts, bool) else now
            ds = float(ds_raw) if isinstance(ds_raw, (int, float)) and not isinstance(ds_raw, bool) else 60.0
            deadline_ts = base_ts + ds

        if now > deadline_ts:
            resolved_outcomes.append((sort_ts, seq_idx, False))
            missed_events.append(
                {
                    "event_id": key[0],
                    "revision": key[1],
                    "deadline": deadline_ts,
                    "source": bucket,
                }
            )
        else:
            pending_count += 1

    resolved_outcomes.sort(key=lambda item: (item[0], item[1]))
    trailing_consecutive_witnessed = 0
    for _, _, was_witnessed in reversed(resolved_outcomes):
        if was_witnessed:
            trailing_consecutive_witnessed += 1
        else:
            break
    effective_recovery_window = max(1, int(recovery_window))
    if missed_events and trailing_consecutive_witnessed >= effective_recovery_window:
        historical_missed_count = len(missed_events)
        missed_events = []
        recovered_from_missed = True
    else:
        historical_missed_count = 0
        recovered_from_missed = False

    causal_chain["eligible"] = len(expected_by_key)

    # Determine whether the observer itself is stale / unknown.
    if observer_heartbeat_ts is not None:
        observer_stale = (now - float(observer_heartbeat_ts)) > max_staleness
    elif missing_observer_meta or latest_meta_ts is None:
        observer_stale = True
    else:
        observer_stale = (now - latest_meta_ts) > max_staleness

    if observer_stale:
        health_state = "telemetry_unknown"
    elif missed_events:
        health_state = "degraded"
    elif matched_count > 0 and pending_count == 0:
        health_state = "healthy"
    else:
        health_state = "no_opportunity"

    _emit_observer_telemetry(
        target_ops=target_ops,
        health_state=health_state,
        expected_count=len(expected_by_key),
        witnessed_count=matched_count,
        missed_count=len(missed_events),
    )

    return {
        "health_state": health_state,
        "observer_stale": observer_stale,
        "expected_count": len(expected_by_key),
        "witnessed_count": matched_count,
        "missed_count": len(missed_events),
        "pending_count": pending_count,
        "missed_events": missed_events,
        "trailing_consecutive_witnessed": trailing_consecutive_witnessed,
        "historical_missed_count": historical_missed_count,
        "recovered_from_missed": recovered_from_missed,
        "causal_chain": causal_chain,
        "traffic_counts": traffic_counts,
    }


def dedup_done_audit_receipts(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate done-audit receipts by ``(logical_completion, scope, rubric)``."""
    seen: set[tuple[str, str, str]] = set()
    result: list[dict[str, Any]] = []
    for rec in records:
        if not isinstance(rec, Mapping):
            continue
        logical_completion = str(
            rec.get("logical_completion")
            or rec.get("issue")
            or rec.get("slot")
            or rec.get("event_id")
            or ""
        )
        scope = str(rec.get("scope") or rec.get("level") or "default")
        rubric = str(rec.get("rubric") or rec.get("rubric_version") or "default")
        key = (logical_completion, scope, rubric)
        if key in seen:
            continue
        seen.add(key)
        result.append(dict(rec))
    return result
