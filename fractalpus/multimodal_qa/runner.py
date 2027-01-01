"""Execution runner and canonical capability ledger wiring for multimodal QA gates.

Pure Python 3.10+ stdlib (``python -I`` safe). Emits canonical
``capability_ledger.jsonl`` events with literal provenance strings via
``fractalpus.capability_discovery.record_capability_event`` and enforces
fail-closed aggregation plus privacy-safe path scrubbing.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.capability_discovery import record_capability_event
from fractalpus.multimodal_qa.audio_gate import evaluate_audio_qa
from fractalpus.multimodal_qa.live_pixel_audio_harness import (
    SeatCaptureInput,
    run_live_pixel_audio_harness,
)
from fractalpus.multimodal_qa.types import (
    LEDGER_PROVENANCES,
    AudioQAResult,
    MultimodalQAReceipt,
    QADecision,
    QAStatus,
    VisualQAResult,
    assert_privacy_safe_path,
    scrub_local_path,
    scrub_value,
    validate_capture_provenance,
)
from fractalpus.multimodal_qa.visual_gate import (
    evaluate_visual_qa,
    grade_visual_frame_pair,
)

_DECISION_RANK: dict[str, int] = {
    "act": 1,
    "escalate": 2,
    "hold": 3,
}

_STATUS_RANK: dict[str, int] = {
    "PASS": 1,
    "ESCALATE": 2,
    "HOLD": 3,
    "FAIL": 4,
}


def _new_execution_id() -> str:
    return f"mmqa_{uuid.uuid4().hex[:16]}"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_ledger_provenance(ledger_provenance: str) -> str:
    if not isinstance(ledger_provenance, str) or ledger_provenance not in LEDGER_PROVENANCES:
        raise ValueError(
            f"Invalid ledger_provenance {ledger_provenance!r}; "
            f"must be one of {sorted(LEDGER_PROVENANCES)}"
        )
    return ledger_provenance


def _emit_capability_event(
    repo_root: str | Path | None,
    *,
    stage: str,
    capability_id: str,
    execution_id: str,
    ledger_provenance: str,
    parent_event_id: str | None = None,
    detail: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Emit a single canonical capability ledger event with literal provenance."""
    norm_prov = _validate_ledger_provenance(ledger_provenance)
    target_root = Path(repo_root) if repo_root is not None else Path.cwd()
    safe_detail = scrub_value(dict(detail or {}))
    try:
        # Explicit literal provenance branches satisfy check_organ_wiring RULE 4.
        if norm_prov == "live_execution":
            raw = record_capability_event(
                target_root,
                stage=stage,
                capability_id=capability_id,
                execution_id=execution_id,
                parent_event_id=parent_event_id,
                provenance="live_execution",
                detail=safe_detail,
            )
        elif norm_prov == "dry_run":
            raw = record_capability_event(
                target_root,
                stage=stage,
                capability_id=capability_id,
                execution_id=execution_id,
                parent_event_id=parent_event_id,
                provenance="dry_run",
                detail=safe_detail,
            )
        else:
            raw = record_capability_event(
                target_root,
                stage=stage,
                capability_id=capability_id,
                execution_id=execution_id,
                parent_event_id=parent_event_id,
                provenance="synthetic_test",
                detail=safe_detail,
            )
        return scrub_value(dict(raw)) if isinstance(raw, Mapping) else {
            "emitted": True,
            "capability_id": capability_id,
            "stage": stage,
            "execution_id": execution_id,
            "provenance": norm_prov,
        }
    except OSError as exc:
        return {
            "emitted": False,
            "capability_id": capability_id,
            "stage": stage,
            "execution_id": execution_id,
            "provenance": norm_prov,
            "error": scrub_local_path(str(exc)),
        }


def _combine_decisions(*decisions: QADecision) -> QADecision:
    best: QADecision = "act"
    for decision in decisions:
        if _DECISION_RANK.get(decision, 3) > _DECISION_RANK.get(best, 1):
            best = decision
    return best


def _combine_statuses(*statuses: QAStatus) -> QAStatus:
    best: QAStatus = "PASS"
    for status in statuses:
        if _STATUS_RANK.get(status, 3) > _STATUS_RANK.get(best, 1):
            best = status
    return best


def _run_visual_with_events(
    path: str | Path,
    *,
    provenance: str = "synthetic_render",
    enable_jev: bool = False,
    jev_caller: Callable[..., Any] | None = None,
    jev_confidence_threshold: float = 0.70,
    repo_root: str | Path | None = None,
    execution_id: str | None = None,
    ledger_provenance: str = "live_execution",
    emit_ledger: bool = True,
    **kwargs: Any,
) -> tuple[VisualQAResult, list[dict[str, Any]]]:
    clean_prov = validate_capture_provenance(provenance)
    norm_ledger_prov = _validate_ledger_provenance(ledger_provenance)
    assert_privacy_safe_path(path)

    exec_id = execution_id or _new_execution_id()
    events: list[dict[str, Any]] = []
    parent_event_id: str | None = None
    asset_ref = scrub_local_path(str(path))

    if emit_ledger:
        invoked_evt = _emit_capability_event(
            repo_root,
            stage="invoked",
            capability_id="multimodal_qa.visual",
            execution_id=exec_id,
            ledger_provenance=norm_ledger_prov,
            detail={
                "asset_ref": asset_ref,
                "capture_provenance": clean_prov,
                "enable_jev": bool(enable_jev),
            },
        )
        events.append(invoked_evt)
        raw_parent = invoked_evt.get("event_id")
        if isinstance(raw_parent, str) and raw_parent:
            parent_event_id = raw_parent

    result = evaluate_visual_qa(
        path,
        provenance=clean_prov,
        enable_jev=enable_jev,
        jev_caller=jev_caller,
        jev_confidence_threshold=jev_confidence_threshold,
        **kwargs,
    )

    if emit_ledger:
        eff_evt = _emit_capability_event(
            repo_root,
            stage="effective",
            capability_id="multimodal_qa.visual",
            execution_id=exec_id,
            ledger_provenance=norm_ledger_prov,
            parent_event_id=parent_event_id,
            detail={
                "status": result.status,
                "decision": result.decision,
                "asset_type": result.asset_type,
                "jev_used": bool(result.jev_used),
                "jev_provenance": result.jev_provenance,
            },
        )
        events.append(eff_evt)

    return result, events


def _run_audio_with_events(
    path: str | Path,
    *,
    repo_root: str | Path | None = None,
    execution_id: str | None = None,
    ledger_provenance: str = "live_execution",
    emit_ledger: bool = True,
    **kwargs: Any,
) -> tuple[AudioQAResult, list[dict[str, Any]]]:
    norm_ledger_prov = _validate_ledger_provenance(ledger_provenance)
    assert_privacy_safe_path(path)

    exec_id = execution_id or _new_execution_id()
    events: list[dict[str, Any]] = []
    parent_event_id: str | None = None
    asset_ref = scrub_local_path(str(path))

    if emit_ledger:
        invoked_evt = _emit_capability_event(
            repo_root,
            stage="invoked",
            capability_id="multimodal_qa.audio",
            execution_id=exec_id,
            ledger_provenance=norm_ledger_prov,
            detail={
                "asset_ref": asset_ref,
            },
        )
        events.append(invoked_evt)
        raw_parent = invoked_evt.get("event_id")
        if isinstance(raw_parent, str) and raw_parent:
            parent_event_id = raw_parent

    result = evaluate_audio_qa(path, **kwargs)

    if emit_ledger:
        eff_evt = _emit_capability_event(
            repo_root,
            stage="effective",
            capability_id="multimodal_qa.audio",
            execution_id=exec_id,
            ledger_provenance=norm_ledger_prov,
            parent_event_id=parent_event_id,
            detail={
                "status": result.status,
                "decision": result.decision,
                "format": result.format,
                "backend": result.backend,
                "blood_verified": bool(result.blood_verified),
            },
        )
        events.append(eff_evt)

    return result, events


def run_visual_qa_gate(
    path: str | Path,
    *,
    provenance: str = "synthetic_render",
    enable_jev: bool = False,
    jev_caller: Callable[..., Any] | None = None,
    jev_confidence_threshold: float = 0.70,
    repo_root: str | Path | None = None,
    execution_id: str | None = None,
    ledger_provenance: str = "live_execution",
    emit_ledger: bool = True,
    **kwargs: Any,
) -> VisualQAResult:
    """Run the visual QA gate and emit canonical capability ledger events."""
    result, _events = _run_visual_with_events(
        path,
        provenance=provenance,
        enable_jev=enable_jev,
        jev_caller=jev_caller,
        jev_confidence_threshold=jev_confidence_threshold,
        repo_root=repo_root,
        execution_id=execution_id,
        ledger_provenance=ledger_provenance,
        emit_ledger=emit_ledger,
        **kwargs,
    )
    return result


def run_audio_qa_gate(
    path: str | Path,
    *,
    repo_root: str | Path | None = None,
    execution_id: str | None = None,
    ledger_provenance: str = "live_execution",
    emit_ledger: bool = True,
    **kwargs: Any,
) -> AudioQAResult:
    """Run the audio QA gate and emit canonical capability ledger events."""
    result, _events = _run_audio_with_events(
        path,
        repo_root=repo_root,
        execution_id=execution_id,
        ledger_provenance=ledger_provenance,
        emit_ledger=emit_ledger,
        **kwargs,
    )
    return result


def run_multimodal_qa_gate(
    *,
    visual_path: str | Path | None = None,
    audio_path: str | Path | None = None,
    provenance: str = "synthetic_render",
    enable_jev: bool = False,
    jev_caller: Callable[..., Any] | None = None,
    jev_confidence_threshold: float = 0.70,
    repo_root: str | Path | None = None,
    execution_id: str | None = None,
    ledger_provenance: str = "live_execution",
    emit_ledger: bool = True,
    visual_kwargs: Mapping[str, Any] | None = None,
    audio_kwargs: Mapping[str, Any] | None = None,
) -> MultimodalQAReceipt:
    """Run visual and/or audio QA gates and combine results fail-closed."""
    clean_prov = validate_capture_provenance(provenance)
    norm_ledger_prov = _validate_ledger_provenance(ledger_provenance)
    exec_id = execution_id or _new_execution_id()

    if visual_path is None and audio_path is None:
        return MultimodalQAReceipt(
            status="HOLD",
            decision="hold",
            execution_id=exec_id,
            provenance=clean_prov,
            visual=None,
            audio=None,
            capability_events=(),
            summary="No visual_path or audio_path provided; fail-closed hold.",
            timestamp_utc=_utc_now_iso(),
        )

    # Validate privacy rails across all supplied paths before executing either gate.
    if visual_path is not None:
        assert_privacy_safe_path(visual_path)
    if audio_path is not None:
        assert_privacy_safe_path(audio_path)

    visual_result: VisualQAResult | None = None
    audio_result: AudioQAResult | None = None
    all_events: list[dict[str, Any]] = []
    statuses: list[QAStatus] = []
    decisions: list[QADecision] = []
    summary_parts: list[str] = []

    if visual_path is not None:
        v_opts = {
            k: v
            for k, v in dict(visual_kwargs or {}).items()
            if k not in {
                "provenance",
                "enable_jev",
                "jev_caller",
                "jev_confidence_threshold",
                "repo_root",
                "execution_id",
                "ledger_provenance",
                "emit_ledger",
            }
        }
        visual_result, v_events = _run_visual_with_events(
            visual_path,
            provenance=clean_prov,
            enable_jev=enable_jev,
            jev_caller=jev_caller,
            jev_confidence_threshold=jev_confidence_threshold,
            repo_root=repo_root,
            execution_id=f"{exec_id}:visual",
            ledger_provenance=norm_ledger_prov,
            emit_ledger=emit_ledger,
            **v_opts,
        )
        all_events.extend(v_events)
        statuses.append(visual_result.status)
        decisions.append(visual_result.decision)
        summary_parts.append(f"visual={visual_result.status} ({visual_result.summary})")

    if audio_path is not None:
        a_opts = {
            k: v
            for k, v in dict(audio_kwargs or {}).items()
            if k not in {
                "repo_root",
                "execution_id",
                "ledger_provenance",
                "emit_ledger",
            }
        }
        audio_result, a_events = _run_audio_with_events(
            audio_path,
            repo_root=repo_root,
            execution_id=f"{exec_id}:audio",
            ledger_provenance=norm_ledger_prov,
            emit_ledger=emit_ledger,
            **a_opts,
        )
        all_events.extend(a_events)
        statuses.append(audio_result.status)
        decisions.append(audio_result.decision)
        summary_parts.append(f"audio={audio_result.status} ({audio_result.summary})")

    combined_status = _combine_statuses(*statuses)
    combined_decision = _combine_decisions(*decisions)
    summary = scrub_local_path("; ".join(summary_parts))

    return MultimodalQAReceipt(
        status=combined_status,
        decision=combined_decision,
        execution_id=exec_id,
        provenance=clean_prov,
        visual=visual_result,
        audio=audio_result,
        capability_events=tuple(scrub_value(evt) for evt in all_events),
        summary=summary,
        timestamp_utc=_utc_now_iso(),
    )


def run_smartscript_qa_gate(
    *,
    visual_path: str | Path | None = None,
    audio_path: str | Path | None = None,
    provenance: str = "synthetic_render",
    enable_jev: bool = False,
    jev_caller: Callable[..., Any] | None = None,
    jev_confidence_threshold: float = 0.70,
    repo_root: str | Path | None = None,
    execution_id: str | None = None,
    ledger_provenance: str = "live_execution",
    emit_ledger: bool = True,
    **kwargs: Any,
) -> dict[str, Any]:
    """SmartScript-friendly wrapper returning a JSON-serializable QA gate envelope."""
    receipt = run_multimodal_qa_gate(
        visual_path=visual_path,
        audio_path=audio_path,
        provenance=provenance,
        enable_jev=enable_jev,
        jev_caller=jev_caller,
        jev_confidence_threshold=jev_confidence_threshold,
        repo_root=repo_root,
        execution_id=execution_id,
        ledger_provenance=ledger_provenance,
        emit_ledger=emit_ledger,
        **kwargs,
    )
    return {
        "ok": receipt.status == "PASS",
        "status": receipt.status,
        "decision": receipt.decision,
        "execution_id": receipt.execution_id,
        "provenance": receipt.provenance,
        "summary": receipt.summary,
        "receipt": receipt.to_dict(),
    }


def run_frame_diff_qa_gate(
    before_path: str | Path,
    after_path: str | Path,
    *,
    provenance: str = "synthetic_render",
    repo_root: str | Path | None = None,
    execution_id: str | None = None,
    ledger_provenance: str = "live_execution",
    emit_ledger: bool = True,
    **kwargs: Any,
) -> dict[str, Any]:
    """Run the visual frame-diff QA gate and emit canonical capability ledger events."""
    clean_prov = validate_capture_provenance(provenance)
    norm_ledger_prov = _validate_ledger_provenance(ledger_provenance)
    assert_privacy_safe_path(before_path)
    assert_privacy_safe_path(after_path)

    exec_id = execution_id or _new_execution_id()
    parent_event_id: str | None = None
    if emit_ledger:
        invoked_evt = _emit_capability_event(
            repo_root,
            stage="invoked",
            capability_id="multimodal_qa.frame_diff",
            execution_id=exec_id,
            ledger_provenance=norm_ledger_prov,
            detail={
                "before_ref": scrub_local_path(str(before_path)),
                "after_ref": scrub_local_path(str(after_path)),
                "capture_provenance": clean_prov,
            },
        )
        raw_parent = invoked_evt.get("event_id")
        if isinstance(raw_parent, str) and raw_parent:
            parent_event_id = raw_parent

    result = grade_visual_frame_pair(
        before_path,
        after_path,
        provenance=clean_prov,
        **kwargs,
    )

    if emit_ledger:
        _emit_capability_event(
            repo_root,
            stage="effective",
            capability_id="multimodal_qa.frame_diff",
            execution_id=exec_id,
            ledger_provenance=norm_ledger_prov,
            parent_event_id=parent_event_id,
            detail={
                "ok": bool(result.get("ok")),
                "status": result.get("status"),
                "decision": result.get("decision"),
            },
        )
    return scrub_value(result)


def run_live_pixel_audio_harness_gate(
    seats: list[SeatCaptureInput] | tuple[SeatCaptureInput, ...],
    *,
    require_live: bool = True,
    repo_root: str | Path | None = None,
    execution_id: str | None = None,
    ledger_provenance: str = "live_execution",
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Run the live pixel + WASAPI audio verification harness gate and emit ledger events."""
    norm_ledger_prov = _validate_ledger_provenance(ledger_provenance)
    exec_id = execution_id or _new_execution_id()
    parent_event_id: str | None = None

    if emit_ledger:
        invoked_evt = _emit_capability_event(
            repo_root,
            stage="invoked",
            capability_id="multimodal_qa.live_pixel_audio_harness",
            execution_id=exec_id,
            ledger_provenance=norm_ledger_prov,
            detail={
                "seat_count": len(seats),
                "require_live": bool(require_live),
            },
        )
        raw_parent = invoked_evt.get("event_id")
        if isinstance(raw_parent, str) and raw_parent:
            parent_event_id = raw_parent

    result = run_live_pixel_audio_harness(seats, require_live=require_live)

    if emit_ledger:
        _emit_capability_event(
            repo_root,
            stage="effective",
            capability_id="multimodal_qa.live_pixel_audio_harness",
            execution_id=exec_id,
            ledger_provenance=norm_ledger_prov,
            parent_event_id=parent_event_id,
            detail={
                "ok": bool(result.get("ok")),
                "status": result.get("status"),
                "decision": result.get("decision"),
                "seat_count": result.get("seat_count"),
            },
        )
    return scrub_value(result)


__all__ = [
    "run_audio_qa_gate",
    "run_frame_diff_qa_gate",
    "run_live_pixel_audio_harness_gate",
    "run_multimodal_qa_gate",
    "run_smartscript_qa_gate",
    "run_visual_qa_gate",
]
