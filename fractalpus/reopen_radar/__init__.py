"""Fractalpus Reopen Radar — Autonomic Graveyard-of-Impractical-Ideas Trigger Engine.

Exports the exact MCP entrypoints expected by ``fractalpus.mcp_server.octopus_unified_tools``
(``run_mcp_action``, ``run_report``, ``analyze``, ``status``) as well as programmatic
helpers for ``list``, ``challenges``, ``evaluate``, ``register``, and ``reopen``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fractalpus.reopen_radar.models import (
    DEFAULT_STORE_REL,
    VALID_MATCH_MODES,
    VALID_OPERATORS,
    VALID_STATUSES,
    EvaluationReport,
    RadarHypothesis,
    TriggerCondition,
    TriggerReceipt,
    WavePlanningAlert,
    utc_now_iso,
)
from fractalpus.reopen_radar.registry import ReopenRadarRegistry
from fractalpus.reopen_radar.telemetry import collect_telemetry_snapshot
from fractalpus.reopen_radar.trigger_evaluator import (
    ReopenUnlockReceipt,
    TriggerEvaluator,
    WaveTelemetryEvaluation,
    collect_wave_telemetry,
    evaluate_wave_telemetry,
    normalize_wave_telemetry,
)

try:
    from fractalpus.epistemic.reopen_triggers import ReopenTriggerRegistry
except ImportError:  # pragma: no cover - optional bridge
    ReopenTriggerRegistry = None  # type: ignore[assignment,misc]


def _registry(repo_root: Path, store_path: str | Path | None = None) -> ReopenRadarRegistry:
    return ReopenRadarRegistry(store_path=store_path, repo_root=Path(repo_root).resolve())


def status(
    repo_root: Path,
    *,
    store_path: str | Path | None = None,
) -> dict[str, Any]:
    """Return Reopen Radar status summary."""
    reg = _registry(repo_root, store_path=store_path)
    summary = reg.status_summary()
    summary.update(
        {
            "ok": True,
            "available": True,
            "organ": "reopen_radar",
            "action": "status",
            "effective": 1 if summary["reopened_count"] > 0 else 0,
            "repo_root": str(Path(repo_root).resolve()),
        }
    )
    return summary


def list_hypotheses(
    repo_root: Path,
    *,
    store_path: str | Path | None = None,
    status_filter: str | None = None,
) -> dict[str, Any]:
    """List registered hypotheses (all or filtered by status)."""
    reg = _registry(repo_root, store_path=store_path)
    items = reg.list_all(status=status_filter)
    dormant = reg.list_dormant()
    reopened = reg.list_reopened()
    return {
        "ok": True,
        "available": True,
        "organ": "reopen_radar",
        "action": "list",
        "effective": 1 if reopened else 0,
        "store_path": str(reg.store_path),
        "total_count": len(items),
        "open_count": len(dormant),
        "reopened_count": len(reopened),
        "hypotheses": [h.to_dict() for h in items],
        "triggers": [h.to_dict() for h in items],
        "repo_root": str(Path(repo_root).resolve()),
    }


def challenges(
    repo_root: Path,
    *,
    store_path: str | Path | None = None,
) -> dict[str, Any]:
    """Return structured wave-planning challenges for reopened hypotheses."""
    reg = _registry(repo_root, store_path=store_path)
    chals = reg.list_challenges()
    return {
        "ok": True,
        "available": True,
        "organ": "reopen_radar",
        "action": "challenges",
        "effective": 1 if chals else 0,
        "store_path": str(reg.store_path),
        "challenge_count": len(chals),
        "challenges": chals,
        "alerts": [a.to_dict() for a in reg.list_alerts()],
        "repo_root": str(Path(repo_root).resolve()),
    }


def evaluate(
    repo_root: Path,
    *,
    store_path: str | Path | None = None,
    metrics: dict[str, Any] | None = None,
    wave_telemetry: dict[str, Any] | None = None,
    telemetry_path: str | Path | None = None,
    wave_id: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Autonomously evaluate dormant hypotheses against live repo & wave telemetry."""
    result = evaluate_wave_telemetry(
        repo_root,
        store_path=store_path,
        wave_telemetry=wave_telemetry,
        telemetry_path=telemetry_path,
        overrides=metrics,
        wave_id=wave_id,
        dry_run=dry_run,
    )
    out = result.to_dict()
    out.update(
        {
            "ok": True,
            "available": True,
            "organ": "reopen_radar",
            "action": "evaluate",
            "effective": 1 if (result.reopened_count > 0 and not dry_run) else 0,
            "repo_root": str(Path(repo_root).resolve()),
        }
    )
    return out


def register(
    repo_root: Path,
    *,
    store_path: str | Path | None = None,
    hypothesis_id: str,
    title: str | None = None,
    description: str = "",
    conditions: list[dict[str, Any]] | tuple[TriggerCondition | dict[str, Any], ...] = (),
    match_mode: str = "all",
    tags: list[str] | tuple[str, ...] = (),
    affected_globs: list[str] | tuple[str, ...] = (),
    reason_deferred: str = "",
    proposed_wave_action: str = "",
    expiry_utc: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Register a deferred hypothesis with quantitative reopen triggers."""
    reg = _registry(repo_root, store_path=store_path)
    hyp = reg.register(
        hypothesis_id=hypothesis_id,
        title=title or hypothesis_id,
        description=description,
        conditions=conditions,
        match_mode=match_mode,
        tags=tags,
        affected_globs=affected_globs,
        reason_deferred=reason_deferred,
        proposed_wave_action=proposed_wave_action,
        expiry_utc=expiry_utc,
        metadata=metadata,
    )
    return {
        "ok": True,
        "available": True,
        "organ": "reopen_radar",
        "action": "register",
        "effective": 1,
        "store_path": str(reg.store_path),
        "hypothesis": hyp.to_dict(),
        "repo_root": str(Path(repo_root).resolve()),
    }


def reopen(
    repo_root: Path,
    *,
    store_path: str | Path | None = None,
    hypothesis_id: str,
    reason: str = "",
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Explicitly reopen a hypothesis for trial with a receipt."""
    reg = _registry(repo_root, store_path=store_path)
    hyp, receipt = reg.reopen(hypothesis_id, reason=reason, evidence=evidence)
    return {
        "ok": True,
        "available": True,
        "organ": "reopen_radar",
        "action": "reopen",
        "effective": 1,
        "store_path": str(reg.store_path),
        "hypothesis": hyp.to_dict(),
        "receipt": receipt.to_dict(),
        "repo_root": str(Path(repo_root).resolve()),
    }


def run_mcp_action(
    repo_root: Path,
    action: str = "status",
    **params: Any,
) -> dict[str, Any]:
    """Unified MCP dispatcher invoked by ``octopus_unified_tools._try_optional_organ``."""
    act = str(action or "status").strip().lower()
    store_path = params.get("store_path")

    if act == "status":
        return status(repo_root, store_path=store_path)
    if act == "list":
        return list_hypotheses(
            repo_root,
            store_path=store_path,
            status_filter=params.get("status") or params.get("status_filter"),
        )
    if act == "challenges":
        return challenges(repo_root, store_path=store_path)
    if act == "evaluate":
        return evaluate(
            repo_root,
            store_path=store_path,
            metrics=params.get("metrics"),
            dry_run=bool(params.get("dry_run", False)),
        )
    if act == "register":
        hid = params.get("hypothesis_id") or params.get("decision_id")
        if not hid:
            raise ValueError("register requires 'hypothesis_id'.")
        return register(
            repo_root,
            store_path=store_path,
            hypothesis_id=str(hid),
            title=params.get("title"),
            description=str(params.get("description", "")),
            conditions=params.get("conditions") or (),
            match_mode=str(params.get("match_mode", "all")),
            tags=params.get("tags") or (),
            affected_globs=params.get("affected_globs") or (),
            reason_deferred=str(params.get("reason_deferred", "")),
            proposed_wave_action=str(params.get("proposed_wave_action", "")),
            expiry_utc=params.get("expiry_utc"),
            metadata=params.get("metadata"),
        )
    if act == "reopen":
        hid = params.get("hypothesis_id") or params.get("decision_id")
        if not hid:
            raise ValueError("reopen requires 'hypothesis_id'.")
        return reopen(
            repo_root,
            store_path=store_path,
            hypothesis_id=str(hid),
            reason=str(params.get("reason", "")),
            evidence=params.get("evidence"),
        )
    raise ValueError(
        f"Invalid reopen_radar action: {act!r}. "
        "Use status, list, challenges, evaluate, register, or reopen."
    )


def run_report(repo_root: Path, **params: Any) -> dict[str, Any]:
    """Alias for ``run_mcp_action`` supporting report-style optional organ lookup."""
    return run_mcp_action(repo_root, **params)


def analyze(repo_root: Path, **params: Any) -> dict[str, Any]:
    """Alias running an autonomic evaluation pass."""
    return evaluate(
        repo_root,
        store_path=params.get("store_path"),
        metrics=params.get("metrics"),
        dry_run=bool(params.get("dry_run", True)),
    )


__all__ = [
    "DEFAULT_STORE_REL",
    "VALID_MATCH_MODES",
    "VALID_OPERATORS",
    "VALID_STATUSES",
    "EvaluationReport",
    "RadarHypothesis",
    "ReopenRadarRegistry",
    "ReopenTriggerRegistry",
    "ReopenUnlockReceipt",
    "TriggerCondition",
    "TriggerEvaluator",
    "TriggerReceipt",
    "WavePlanningAlert",
    "WaveTelemetryEvaluation",
    "analyze",
    "challenges",
    "collect_telemetry_snapshot",
    "collect_wave_telemetry",
    "evaluate",
    "evaluate_wave_telemetry",
    "list_hypotheses",
    "normalize_wave_telemetry",
    "register",
    "reopen",
    "run_mcp_action",
    "run_report",
    "status",
    "utc_now_iso",
]
