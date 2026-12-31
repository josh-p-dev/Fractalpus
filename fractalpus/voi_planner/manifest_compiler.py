"""Compile VoI scout allocations into ``fractalpus bus launch --manifest`` payloads."""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any, Sequence

from fractalpus.voi_planner.token_accounting import get_voi_telemetry_provenance


def _emit_manifest_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    provenance: str | None = None,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.voi_planner.manifest_compiler"
    resolved_provenance = provenance or get_voi_telemetry_provenance()
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": resolved_provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"voi_planner:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=resolved_provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _require_finite_float(value: Any, name: str, *, allow_negative: bool = True) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite float, got bool")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite float, got {value!r}") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if not allow_negative and parsed < 0.0:
        raise ValueError(f"{name} must be non-negative, got {parsed!r}")
    return parsed


def _require_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be a non-negative int, got {value!r}")
    if value < 0:
        raise ValueError(f"{name} must be non-negative, got {value!r}")
    return value


def _validate_repo_root(repo_root: str | Path) -> None:
    if not isinstance(repo_root, (str, Path)):
        raise ValueError(f"repo_root must be str or Path, got {type(repo_root).__name__}")
    if isinstance(repo_root, str) and not repo_root.strip():
        raise ValueError("repo_root must not be empty")
    if not str(repo_root).strip():
        raise ValueError("repo_root must not be empty")


def _validate_budget_tokens(budget_tokens: int | None) -> None:
    if budget_tokens is not None:
        _require_non_negative_int(budget_tokens, "budget_tokens")


def _validate_valuation(val: Any, *, require_expected_voi: bool = False) -> None:
    target_id = getattr(val, "target_id", None)
    if not isinstance(target_id, str) or not target_id.strip():
        raise ValueError(f"valuation.target_id must be a non-empty str, got {target_id!r}")
    _require_finite_float(getattr(val, "voi_per_token", None), "valuation.voi_per_token")
    _require_finite_float(getattr(val, "net_voi", None), "valuation.net_voi")
    if require_expected_voi:
        _require_finite_float(getattr(val, "expected_voi", None), "valuation.expected_voi")
    _require_non_negative_int(getattr(val, "estimated_tokens", None), "valuation.estimated_tokens")


def _normalize_epic_issue(epic_issue: int | str | None) -> int | str | None:
    """Normalize an epic issue identifier from int, '#123'-style str, or None."""
    if epic_issue is None:
        return None
    if isinstance(epic_issue, bool):
        raise ValueError(f"epic_issue must not be bool: {epic_issue!r}")
    if isinstance(epic_issue, int):
        return epic_issue
    if isinstance(epic_issue, str):
        stripped = epic_issue.strip()
        if not stripped:
            return None
        candidate = stripped.lstrip("#")
        if candidate.isdigit():
            return int(candidate)
        return stripped
    raise ValueError(f"epic_issue must be None, int, or str, got {type(epic_issue).__name__}")


def _build_conversation_entries(
    valuations: Sequence[Any],
    *,
    parent_cid: str = "",
    epic_issue: int | str | None = None,
    ticket_issue: int | None = None,
) -> list[dict[str, Any]]:
    """Build ``bus launch --manifest`` conversation entries from ordered valuations."""
    conversations: list[dict[str, Any]] = []
    for idx, val in enumerate(valuations, start=1):
        _validate_valuation(val)
        entry: dict[str, Any] = {
            "slot": f"voi-scout-{idx}",
            "title": f"VoI Scout: {val.target_id}",
            "level": "L3",
            "role": "researcher",
            "read_only": True,
            "owned_globs": [val.target_id],
            "target_id": val.target_id,
            "voi_per_token": round(val.voi_per_token, 8),
            "net_voi": round(val.net_voi, 6),
            "estimated_tokens": val.estimated_tokens,
        }
        if parent_cid:
            entry["parent_conversation_id"] = parent_cid
        if epic_issue is not None:
            entry["epic_issue"] = epic_issue
        if ticket_issue is not None:
            entry["ticket_issue"] = ticket_issue
        conversations.append(entry)
    return conversations


def compile_voi_scout_manifest(
    repo_root: str | Path,
    *,
    paths: Sequence[str | Path] | None = None,
    parent_cid: str = "",
    epic_issue: int | None = None,
    ticket_issue: int | None = None,
    budget_tokens: int | None = None,
    use_jev: bool = False,
) -> dict[str, Any]:
    """Scan ``repo_root``, run VoI allocation, and emit a bus launch manifest dict.

    Emits ``"parallelism_mode": "unlimited"`` with zero invented slot caps: every
    positive-net-VoI target fitting the optional caller ``budget_tokens`` receives
    a read-only L3 researcher conversation entry ranked by VoI-per-cost.
    """
    from .allocator import VoIScoutAllocator, scan_repo_targets

    _validate_repo_root(repo_root)
    _validate_budget_tokens(budget_tokens)

    targets = scan_repo_targets(repo_root, paths=paths)
    allocator = VoIScoutAllocator(targets, use_jev=use_jev)
    decision = allocator.select_next_batch(budget_tokens=budget_tokens)

    for val in decision.selected:
        _validate_valuation(val)
    for val in decision.skipped:
        _validate_valuation(val)

    conversations = _build_conversation_entries(
        decision.selected,
        parent_cid=parent_cid,
        epic_issue=epic_issue,
        ticket_issue=ticket_issue,
    )

    summary = decision.to_dict()
    summary["selected_count"] = len(decision.selected)
    summary["skipped_count"] = len(decision.skipped)

    is_effective = bool(conversations) and decision.stop_reason != "no_candidates"
    _emit_manifest_decision_effect(
        action="compile_voi_scout_manifest",
        consumer_id="org_bus.manifest_launch_consumer",
        activation_mechanism="fractalpus.voi_planner.manifest_compiler:compile_voi_scout_manifest",
        before=f"candidate_targets:{len(targets)}",
        after=(
            f"manifest_compiled:selected={len(decision.selected)}"
            f":skipped={len(decision.skipped)}:mode=unlimited"
        ),
        receipt_id=(
            f"voi_manifest:selected={len(decision.selected)}"
            f":skipped={len(decision.skipped)}:stop={decision.stop_reason}"
        ),
        effective=is_effective,
        detail={
            "selected_count": len(decision.selected),
            "skipped_count": len(decision.skipped),
            "candidate_count": len(targets),
            "stop_reason": decision.stop_reason,
            "parallelism_mode": "unlimited",
            "calibration_mode": decision.calibration_mode,
        },
    )

    return {
        "conversations": conversations,
        "allocator_summary": summary,
        "calibration_mode": decision.calibration_mode,
        "parallelism_mode": "unlimited",
    }


def run_stage1_voi_scouting(
    repo_root: str | Path,
    *,
    target_files: Sequence[str | Path] | None = None,
    epic_description: str = "",
    budget_tokens: int | None = None,
    cost_per_1k_tokens: float = 0.05,
    use_jev: bool = False,
    parent_cid: str = "",
    epic_issue: int | str | None = None,
    ticket_issue: int | None = None,
) -> dict[str, Any]:
    """Run Stage-1 VoI scouting over a repository with zero artificial slot caps.

    Scans ``repo_root`` (optionally scoped to ``target_files`` and boosted by
    ``epic_description``), evaluates every candidate target under the calibrated
    marginal VoI stopping threshold ``2.0 * max(0.0, cost_per_1k_tokens)``
    (2,000 tokens of fixed L3 scout framing overhead scaled proportionally with
    ``cost_per_1k_tokens``), and returns the pinned Stage-1 Wave Compiler schema
    together with a ``bus launch --manifest``-ready ``scout_manifest``.
    """
    from .allocator import VoIScoutAllocator, scan_repo_targets

    _validate_repo_root(repo_root)
    _validate_budget_tokens(budget_tokens)
    cost_per_1k = _require_finite_float(
        cost_per_1k_tokens,
        "cost_per_1k_tokens",
        allow_negative=False,
    )

    targets = scan_repo_targets(
        repo_root,
        paths=target_files,
        epic_description=epic_description,
    )
    allocator = VoIScoutAllocator(
        targets,
        cost_per_1k_tokens=cost_per_1k,
        cost_per_second=0.015,
        use_jev=use_jev,
    )
    marginal_voi_threshold = round(2.0 * cost_per_1k, 6)
    decision = allocator.select_next_batch(
        budget_tokens=budget_tokens,
        min_net_voi=marginal_voi_threshold,
    )

    for val in decision.selected:
        _validate_valuation(val, require_expected_voi=True)
    for val in decision.skipped:
        _validate_valuation(val, require_expected_voi=True)

    def _rank_key(v: Any) -> tuple[float, float, str]:
        return (-v.voi_per_token, -v.net_voi, v.target_id)

    selected_sorted = sorted(decision.selected, key=_rank_key)
    skipped_sorted = sorted(decision.skipped, key=_rank_key)
    all_valuations = selected_sorted + skipped_sorted

    total_candidate_count = len(targets)
    selected_count = len(selected_sorted)
    skipped_count = len(skipped_sorted)

    total_repo_tokens = sum(t.estimated_tokens for t in targets)
    selected_tokens = sum(v.estimated_tokens for v in selected_sorted)
    if total_repo_tokens == 0:
        token_reduction_pct = 0.0
    else:
        raw_reduction = 100.0 * (1.0 - selected_tokens / max(1, total_repo_tokens))
        token_reduction_pct = max(0.0, min(100.0, round(raw_reduction, 2)))

    if total_candidate_count == 0:
        stop_reason = "no_candidates"
    elif decision.stop_reason == "budget_exhausted" or any(
        v.net_voi > marginal_voi_threshold for v in skipped_sorted
    ):
        stop_reason = "budget_exhausted"
    elif decision.stop_reason == "marginal_voi_below_cost" or any(
        v.net_voi <= marginal_voi_threshold for v in skipped_sorted
    ):
        stop_reason = "marginal_voi_below_cost"
    else:
        stop_reason = "all_targets_selected"

    should_stop = stop_reason in {
        "marginal_voi_below_cost",
        "budget_exhausted",
        "no_candidates",
    }
    halted_by_marginal_voi = bool(
        total_candidate_count > 0 and (decision.should_stop or skipped_count > 0)
    )
    max_remaining_net_voi = (
        round(max(v.net_voi for v in skipped_sorted), 6) if skipped_sorted else 0.0
    )

    stopping_receipt: dict[str, Any] = {
        "should_stop": should_stop,
        "stop_reason": stop_reason,
        "marginal_voi_threshold": marginal_voi_threshold,
        "max_remaining_net_voi": max_remaining_net_voi,
        "calibration_mode": decision.calibration_mode,
    }

    max_expected_voi = max(
        (max(0.0, float(v.expected_voi)) for v in all_valuations),
        default=0.0,
    )
    priority_risk_map: dict[str, float] = {}
    for val in sorted(all_valuations, key=lambda v: v.target_id.replace("\\", "/")):
        posix_key = val.target_id.replace("\\", "/")
        if max_expected_voi <= 0.0:
            score = 0.0
        else:
            score = max(0.0, min(1.0, round(max(0.0, float(val.expected_voi)) / max_expected_voi, 6)))
        priority_risk_map[posix_key] = score

    normalized_epic_issue = _normalize_epic_issue(epic_issue)
    conversations = _build_conversation_entries(
        selected_sorted,
        parent_cid=parent_cid,
        epic_issue=normalized_epic_issue,
        ticket_issue=ticket_issue,
    )

    selected_dicts = [v.to_dict() for v in selected_sorted]
    skipped_dicts = [v.to_dict() for v in skipped_sorted]

    summary = decision.to_dict()
    summary["selected"] = selected_dicts
    summary["skipped"] = skipped_dicts
    summary["selected_count"] = selected_count
    summary["skipped_count"] = skipped_count

    scout_manifest: dict[str, Any] = {
        "conversations": conversations,
        "parallelism_mode": "unlimited",
        "allocator_summary": summary,
        "calibration_mode": decision.calibration_mode,
    }

    is_effective = bool(conversations) and stop_reason != "no_candidates"
    _emit_manifest_decision_effect(
        action="run_stage1_voi_scouting",
        consumer_id="wave_compiler.stage1_scouting_consumer",
        activation_mechanism="fractalpus.voi_planner.manifest_compiler:run_stage1_voi_scouting",
        before=f"unscouted_candidates:{total_candidate_count}",
        after=(
            f"stage1_scouted:selected={selected_count}:skipped={skipped_count}"
            f":stop={stop_reason}:reduction_pct={token_reduction_pct:.2f}"
        ),
        receipt_id=(
            f"stage1_voi:selected={selected_count}"
            f":skipped={skipped_count}:stop={stop_reason}"
        ),
        effective=is_effective,
        detail={
            "selected_count": selected_count,
            "skipped_count": skipped_count,
            "candidate_count": total_candidate_count,
            "stop_reason": stop_reason,
            "parallelism_mode": "unlimited",
            "reduction_pct": token_reduction_pct,
            "calibration_mode": decision.calibration_mode,
        },
    )

    return {
        "schema_version": "1.0",
        "parallelism_mode": "unlimited",
        "total_candidate_count": total_candidate_count,
        "selected_count": selected_count,
        "skipped_count": skipped_count,
        "total_repo_tokens": total_repo_tokens,
        "selected_tokens": selected_tokens,
        "token_reduction_pct": token_reduction_pct,
        "halted_by_marginal_voi": halted_by_marginal_voi,
        "stopping_receipt": stopping_receipt,
        "selected_targets": selected_dicts,
        "skipped_targets": skipped_dicts,
        "priority_risk_map": priority_risk_map,
        "scout_manifest": scout_manifest,
    }


__all__ = ["compile_voi_scout_manifest", "run_stage1_voi_scouting"]
