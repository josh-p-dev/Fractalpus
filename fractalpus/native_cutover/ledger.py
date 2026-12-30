from __future__ import annotations

from datetime import datetime, timezone
import importlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
import uuid

SCHEMA_VERSION = "1.0"
PROVENANCE_LIVE = "live_execution"

_LEDGER_ORGAN_ID = "fractalpus.native_cutover.ledger"
_LEDGER_SURFACE = "session_start"
_LEDGER_EVENT = "native_cutover_ledger_summarized"
_LEDGER_CONSUMER_ID = "native_cutover.manager_status_consumer"
_LEDGER_ACTIVATION_MECHANISM = (
    "fractalpus/native_cutover/manager.py:NativeCutoverManager.status"
)

DEFAULT_PYTHON_BASELINE_MS: dict[str, float] = {
    "hooks": 60.0,
    "bus_comms": 85.0,
    "autopilot": 90.0,
}

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def capability_id_for(target: str) -> str:
    """Return the canonical native-blood capability ID for a target name."""
    norm = _NON_ALNUM_RE.sub("_", str(target).strip().lower()).strip("_")
    if not norm:
        raise ValueError(f"Invalid target for capability_id_for: {target!r}")
    return f"native_blood_{norm}"


def _resolve_ledger_path(
    repo_root: Path | str,
    ledger_path: Path | str | None = None,
) -> Path:
    if ledger_path is not None:
        return Path(ledger_path).expanduser().resolve()
    return Path(repo_root).expanduser().resolve() / ".ops" / "capability_ledger.jsonl"


def _invalidate_ledger_cache(
    resolved_ledger_path: Path,
    raw_ledger_path: Path | str | None = None,
) -> None:
    mod = sys.modules.get("fractalpus.capability_discovery")
    if mod is None:
        try:
            mod = importlib.import_module("fractalpus.capability_discovery")
        except ImportError:
            return
    cache = getattr(mod, "_LEDGER_CACHE", None)
    if not isinstance(cache, dict):
        return
    cache.pop(str(resolved_ledger_path), None)
    if raw_ledger_path is not None:
        cache.pop(str(Path(raw_ledger_path)), None)


def record_native_invocation(
    repo_root: Path | str,
    *,
    target: str,
    phase: str = "runtime",
    used_native: bool,
    elapsed_ms: float,
    python_baseline_ms: float | None = None,
    binary_sha256: str = "",
    fallback_reason: str = "",
    execution_id: str | None = None,
    ledger_path: Path | str | None = None,
) -> dict[str, Any]:
    """Append canonical invoked + effective/degraded JSONL events for a native cutover call."""
    resolved_ledger_path = _resolve_ledger_path(repo_root, ledger_path)
    resolved_ledger_path.parent.mkdir(parents=True, exist_ok=True)

    baseline_ms = (
        float(python_baseline_ms)
        if python_baseline_ms is not None
        else float(DEFAULT_PYTHON_BASELINE_MS.get(target.strip().lower(), 60.0))
    )
    is_native = bool(used_native)
    exec_mode = "native" if is_native else "python_fallback"
    fallback_used = not is_native
    reason_str = "" if is_native else str(fallback_reason or "fallback_to_python")
    elapsed_val = float(elapsed_ms)
    saved_ms = round(max(0.0, baseline_ms - elapsed_val), 3) if is_native else 0.0

    exec_id = execution_id or uuid.uuid4().hex
    cap_id = capability_id_for(target)
    sha_str = str(binary_sha256)

    detail1: dict[str, Any] = {
        "target": target,
        "phase": phase,
        "used_native": is_native,
        "execution_mode": exec_mode,
        "fallback_used": fallback_used,
        "fallback_reason": reason_str,
        "binary_sha256": sha_str,
    }
    evt1: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "event_id": f"evt_{uuid.uuid4().hex[:16]}",
        "execution_id": exec_id,
        "parent_event_id": None,
        "capability_id": cap_id,
        "stage": "invoked",
        "state": "invoked",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "detail": detail1,
        "metadata": dict(detail1),
        "used_native": is_native,
        "execution_mode": exec_mode,
        "fallback_used": fallback_used,
        "fallback_reason": reason_str,
        "provenance": PROVENANCE_LIVE,
    }

    if is_native:
        outcome = "effective"
        detail2: dict[str, Any] = {
            "target": target,
            "phase": phase,
            "used_native": is_native,
            "execution_mode": exec_mode,
            "fallback_used": False,
            "fallback_reason": "",
            "native_ms": round(elapsed_val, 3),
            "python_baseline_ms": round(baseline_ms, 3),
            "saved_ms": saved_ms,
            "binary_sha256": sha_str,
        }
    else:
        outcome = "degraded"
        detail2 = {
            "target": target,
            "phase": phase,
            "used_native": is_native,
            "execution_mode": exec_mode,
            "fallback_used": True,
            "elapsed_ms": round(elapsed_val, 3),
            "python_baseline_ms": round(baseline_ms, 3),
            "saved_ms": 0.0,
            "fallback_reason": reason_str,
            "binary_sha256": sha_str,
        }

    evt2: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "event_id": f"evt_{uuid.uuid4().hex[:16]}",
        "execution_id": exec_id,
        "parent_event_id": evt1["event_id"],
        "capability_id": cap_id,
        "stage": outcome,
        "state": outcome,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "detail": detail2,
        "metadata": dict(detail2),
        "used_native": is_native,
        "execution_mode": exec_mode,
        "fallback_used": fallback_used,
        "fallback_reason": reason_str,
        "provenance": PROVENANCE_LIVE,
    }

    payload_bytes = (
        json.dumps(evt1, sort_keys=True)
        + "\n"
        + json.dumps(evt2, sort_keys=True)
        + "\n"
    ).encode("utf-8")

    fd = os.open(
        str(resolved_ledger_path),
        os.O_APPEND | os.O_CREAT | os.O_WRONLY,
        0o644,
    )
    try:
        os.write(fd, payload_bytes)
    finally:
        os.close(fd)

    _invalidate_ledger_cache(resolved_ledger_path, ledger_path)

    return {
        "execution_id": exec_id,
        "capability_id": cap_id,
        "used_native": is_native,
        "execution_mode": exec_mode,
        "fallback_used": fallback_used,
        "fallback_reason": reason_str,
        "ledger_path": str(resolved_ledger_path),
        "events": [evt1, evt2],
    }


def _emit_ledger_decision_effect(
    *,
    resolved_ledger_path: Path,
    action: str,
    effective: bool,
    before: str,
    after: str,
    receipt_id: str,
    records_parsed: int = 0,
    invoked_count: int = 0,
    effective_count: int = 0,
    degraded_count: int = 0,
    crashed: bool = False,
) -> dict[str, Any] | None:
    """Emit fail-open DecisionContractV1/DecisionEffectV1 telemetry without 'target' in detail."""
    if not os.environ.get("FRACTALPUS_OPS_DIR"):
        return None
    eff_ops: Path | None = None

    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _LEDGER_ORGAN_ID,
        "identified_consumer": _LEDGER_CONSUMER_ID,
        "activation_mechanism": _LEDGER_ACTIVATION_MECHANISM,
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _LEDGER_ORGAN_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": PROVENANCE_LIVE,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    detail: dict[str, Any] = {
        "surface": _LEDGER_SURFACE,
        "event": _LEDGER_EVENT,
        "action": action,
        "records_parsed": records_parsed,
        "invoked_count": invoked_count,
        "effective_count": effective_count,
        "degraded_count": degraded_count,
    }
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        return record_organ_activation(
            _LEDGER_ORGAN_ID,
            phase="session_start",
            invoked=True,
            effective=bool(effective),
            detail=detail,
            ops_dir=eff_ops,
            provenance=PROVENANCE_LIVE,
            decision_contract=decision_contract,
            decision_effect=decision_effect,
        )
    except Exception:
        return None


def summarize_native_ledger(
    repo_root: Path | str,
    *,
    ledger_path: Path | str | None = None,
) -> dict[str, Any]:
    """Summarize native-blood invocation events from the capability ledger."""
    resolved_ledger_path = _resolve_ledger_path(repo_root, ledger_path)

    invoked = 0
    effective = 0
    degraded = 0
    total_saved_ms = 0.0
    by_target: dict[str, dict[str, Any]] = {}
    records_parsed = 0

    if not resolved_ledger_path.is_file():
        _emit_ledger_decision_effect(
            resolved_ledger_path=resolved_ledger_path,
            action="summarize_native_ledger",
            effective=False,
            before="ledger_unsummarized",
            after="ledger_missing",
            receipt_id="ledger_summary:missing",
        )
        return {
            "invoked": 0,
            "effective": 0,
            "degraded": 0,
            "native_count": 0,
            "python_fallback_count": 0,
            "fallback_reasons": {},
            "total_saved_ms": 0.0,
            "by_target": {},
            "records_parsed": 0,
        }

    try:
        raw_text = resolved_ledger_path.read_text(encoding="utf-8")
    except OSError:
        _emit_ledger_decision_effect(
            resolved_ledger_path=resolved_ledger_path,
            action="summarize_native_ledger",
            effective=False,
            before="ledger_unsummarized",
            after="ledger_read_error",
            receipt_id="ledger_summary:read_error",
            crashed=True,
        )
        return {
            "invoked": 0,
            "effective": 0,
            "degraded": 0,
            "native_count": 0,
            "python_fallback_count": 0,
            "fallback_reasons": {},
            "total_saved_ms": 0.0,
            "by_target": {},
            "records_parsed": 0,
        }

    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue

        cap_id = str(record.get("capability_id") or "")
        detail = record.get("detail") if isinstance(record.get("detail"), dict) else {}
        metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
        legacy_provenance = (
            record.get("provenance") if isinstance(record.get("provenance"), dict) else {}
        )

        is_native_blood = (
            cap_id.startswith("native_blood_")
            or "target" in detail
            or "target" in metadata
            or "target" in legacy_provenance
        )
        if not is_native_blood:
            continue

        records_parsed += 1

        target_name = (
            detail.get("target")
            or metadata.get("target")
            or legacy_provenance.get("target")
        )
        if not target_name and cap_id.startswith("native_blood_"):
            target_name = cap_id[len("native_blood_") :]
        target_key = str(target_name or "unknown")

        bucket = by_target.setdefault(
            target_key,
            {
                "invoked": 0,
                "effective": 0,
                "degraded": 0,
                "saved_ms": 0.0,
                "fallback_reasons": {},
            },
        )

        state = str(record.get("state") or record.get("stage") or "").strip().lower()
        if state == "invoked":
            invoked += 1
            bucket["invoked"] += 1
        elif state == "effective":
            effective += 1
            bucket["effective"] += 1
            try:
                saved = float(
                    detail.get(
                        "saved_ms",
                        metadata.get("saved_ms", legacy_provenance.get("saved_ms", 0.0)),
                    )
                )
            except (TypeError, ValueError):
                saved = 0.0
            total_saved_ms += saved
            bucket["saved_ms"] += saved
        elif state == "degraded":
            degraded += 1
            bucket["degraded"] += 1
            reason = str(
                detail.get("fallback_reason")
                or metadata.get("fallback_reason")
                or legacy_provenance.get("fallback_reason")
                or "fallback_to_python"
            )
            reasons: dict[str, int] = bucket["fallback_reasons"]
            reasons[reason] = reasons.get(reason, 0) + 1

    fallback_reasons_all: dict[str, int] = {}
    for bucket in by_target.values():
        bucket["saved_ms"] = round(bucket["saved_ms"], 3)
        for reason_key, count in bucket.get("fallback_reasons", {}).items():
            fallback_reasons_all[reason_key] = fallback_reasons_all.get(reason_key, 0) + count

    _emit_ledger_decision_effect(
        resolved_ledger_path=resolved_ledger_path,
        action="summarize_native_ledger",
        effective=True,
        before="ledger_unsummarized",
        after=f"summarized:records={records_parsed}:invoked={invoked}:effective={effective}",
        receipt_id=f"ledger_summary:{records_parsed}:{invoked}:{effective}",
        records_parsed=records_parsed,
        invoked_count=invoked,
        effective_count=effective,
        degraded_count=degraded,
    )

    return {
        "invoked": invoked,
        "effective": effective,
        "degraded": degraded,
        "native_count": effective,
        "python_fallback_count": degraded,
        "fallback_reasons": fallback_reasons_all,
        "total_saved_ms": round(total_saved_ms, 3),
        "by_target": by_target,
        "records_parsed": records_parsed,
    }
