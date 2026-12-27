"""Box-A / Box-Z challenger tournament packet synthesizer with live Jev scoring.

Enforces:
- SSOT Pricing Law: imports hosted Jev model ID, endpoint, pricing basis, rates,
  and cost estimator exclusively from ``fractalpus.budget.ledger``.
- Immutable Rails Law: fail-closed enforcement via
  ``fractalpus.rsi.immutable_rails`` before emitting any challenger packet.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Any

from fractalpus import jev_adapter, jev_receipts
from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.immune.friction_harvester import VerifiedFriction
from fractalpus.immune.pipeline_core import normalize_posix_path
from fractalpus.immune.rail_gate import validate_targets_immutable_rails
from fractalpus.rsi._io import sha256_canonical_json
from fractalpus.rsi.immutable_rails import ImmutableRailViolation

_DEFAULT_SNIPER_MAX_FILES = 10
_CALLER_SCOPE = "fractalpus.immune.challenger_synthesizer"
_ORGAN_ID = "fractalpus.immune.challenger_synthesizer"
_CONSUMER_ID = "fractalpus.immune.tournament_consumer"
_TELEMETRY_SURFACE = "immune_synth"
_TELEMETRY_EVENT = "immune.challenger_synthesizer.packet_synthesized"

_SEVERITY_SCORE: dict[str, float] = {
    "critical": 0.95,
    "high": 0.80,
    "medium": 0.60,
    "low": 0.40,
}

__all__ = [
    "ChallengerBrief",
    "ChallengerTournamentPacket",
    "synthesize_challenger_packet",
    "validate_challenger_rails",
]


@dataclass(frozen=True)
class ChallengerBrief:
    """Actionable Box-A or Box-Z challenger proposal brief."""

    strategy: str
    title: str
    summary: str
    target_files: tuple[str, ...]
    repro_fixture_spec: dict[str, Any]
    blast_radius: str
    leverage_score: float
    launch_mode: str
    launch_command: tuple[str, ...]
    immutable_rail_safe: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "title": self.title,
            "summary": self.summary,
            "target_files": list(self.target_files),
            "repro_fixture_spec": dict(self.repro_fixture_spec),
            "blast_radius": self.blast_radius,
            "leverage_score": round(float(self.leverage_score), 4),
            "launch_mode": self.launch_mode,
            "launch_command": list(self.launch_command),
            "immutable_rail_safe": bool(self.immutable_rail_safe),
        }


@dataclass(frozen=True)
class ChallengerTournamentPacket:
    """Paired Box-A vs Box-Z challenger tournament packet for a verified friction."""

    packet_id: str
    friction_id: str
    box_a: ChallengerBrief
    box_z: ChallengerBrief
    recommended_strategy: str
    ranking_rationale: str
    scoring_mode: str
    jev_receipt: dict[str, Any] | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "packet_id": self.packet_id,
            "friction_id": self.friction_id,
            "box_a": self.box_a.to_dict(),
            "box_z": self.box_z.to_dict(),
            "recommended_strategy": self.recommended_strategy,
            "ranking_rationale": self.ranking_rationale,
            "scoring_mode": self.scoring_mode,
            "jev_receipt": dict(self.jev_receipt) if self.jev_receipt is not None else None,
        }


def validate_challenger_rails(
    target_files: Sequence[str],
    diff_text: str = "",
    *,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
) -> tuple[bool, list[str]]:
    """Fail-closed immutable rail check for challenger target files and optional diff."""
    return validate_targets_immutable_rails(
        target_files,
        diff_text=diff_text,
        repo_root=repo_root,
        ops_dir=ops_dir,
    )


def _derive_test_path(target_file: str) -> str:
    cleaned = normalize_posix_path(target_file)
    stem = Path(cleaned).stem or "regression"
    return f"tests/test_{stem}_regression.py"


def _resolve_sniper_max_files(
    work_dir: Path | None = None,
    ops_dir: Path | None = None,
) -> int:
    candidates: list[Path] = []
    if ops_dir is not None:
        candidates.append(Path(ops_dir) / "fractalpus.json")
    if work_dir is not None:
        candidates.append(Path(work_dir) / ".ops" / "fractalpus.json")
        candidates.append(Path(work_dir) / "fractalpus.config.json")
    else:
        candidates.append(Path(__file__).resolve().parents[2] / "fractalpus.config.json")
    for cfg_path in candidates:
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, Mapping):
            continue
        topology = data.get("topology")
        if not isinstance(topology, Mapping):
            continue
        value = topology.get("sniper_max_files")
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return _DEFAULT_SNIPER_MAX_FILES


def _emit_immune_synth_decision_effect(
    *,
    action: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    phase = f"{_TELEMETRY_SURFACE}:{_TELEMETRY_EVENT}"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _ORGAN_ID,
        "identified_consumer": _CONSUMER_ID,
        "activation_mechanism": phase,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _ORGAN_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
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
            _ORGAN_ID,
            phase=phase,
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"surface": _TELEMETRY_SURFACE, "event": _TELEMETRY_EVENT, "action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _build_launch_command(
    *,
    title: str,
    target_files: Sequence[str],
    epic_issue: int | None = None,
    parent_cid: str | None = None,
    sniper_max_files: int | None = None,
) -> tuple[str, tuple[str, ...]]:
    threshold = (
        sniper_max_files
        if isinstance(sniper_max_files, int) and not isinstance(sniper_max_files, bool) and sniper_max_files > 0
        else _resolve_sniper_max_files()
    )
    if len(target_files) <= threshold:
        mode = "launch-sniper"
        cmd: list[str] = ["fractalpus", "bus", "launch-sniper", "--title", title]
    else:
        mode = "launch-one"
        cmd = ["fractalpus", "bus", "launch-one", "--level", "L2", "--title", title]

    if epic_issue is not None:
        cmd.extend(["--epic", str(int(epic_issue))])
    if parent_cid:
        cmd.extend(["--parent-cid", str(parent_cid)])
    if target_files:
        file_flag = "--sniper-file" if mode == "launch-sniper" else "--owned-glob"
        for target_file in target_files:
            cmd.extend([file_flag, target_file])

    return mode, tuple(cmd)


def _extract_choice_from_value(value: Any, allowed: frozenset[str]) -> str | None:
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in allowed:
            return lowered
        for option in allowed:
            if option in lowered:
                return option
        return None
    if isinstance(value, Mapping):
        for key in ("choice", "answer", "value", "winner", "recommendation"):
            if key in value:
                found = _extract_choice_from_value(value[key], allowed)
                if found is not None:
                    return found
        probs = value.get("probabilities")
        if isinstance(probs, Mapping) and probs:
            best_label = max(
                probs.items(),
                key=lambda kv: kv[1] if isinstance(kv[1], (int, float)) else -1.0,
            )[0]
            return _extract_choice_from_value(str(best_label), allowed)
    return None


def _extract_choice_answer(
    answer: Any,
    question_id: str,
    allowed: frozenset[str],
) -> str | None:
    if not isinstance(answer, Mapping):
        return _extract_choice_from_value(answer, allowed)
    nested_answers = answer.get("answers")
    if isinstance(nested_answers, Mapping) and question_id in nested_answers:
        found = _extract_choice_from_value(nested_answers[question_id], allowed)
        if found is not None:
            return found
    if question_id in answer:
        found = _extract_choice_from_value(answer[question_id], allowed)
        if found is not None:
            return found
    return None


def _extract_recommended_strategy(answer: Any) -> str | None:
    allowed = frozenset({"box_a_tactical", "box_z_structural"})
    found = _extract_choice_answer(answer, "preferred_strategy", allowed)
    if found is not None:
        return found
    if isinstance(answer, str):
        lowered = answer.strip().lower()
        if "box_z" in lowered or "structural" in lowered:
            return "box_z_structural"
        if "box_a" in lowered or "tactical" in lowered:
            return "box_a_tactical"
        return None
    if isinstance(answer, Mapping):
        for key in (
            "strategy",
            "winner",
            "choice",
            "value",
            "recommendation",
        ):
            if key in answer:
                found = _extract_recommended_strategy(answer[key])
                if found is not None:
                    return found
    return None


def _extract_blast_radius(answer: Any) -> str | None:
    return _extract_choice_answer(
        answer,
        "blast_radius",
        frozenset({"low", "medium", "high"}),
    )


def _verify_receipt_chain_bool(ledger_path: Path) -> bool:
    if not ledger_path.is_file():
        return False
    try:
        result = jev_receipts.verify_receipt_chain(ledger_path)
        return bool(result.get("ok"))
    except Exception:
        return False


def _deterministic_rank(
    friction: VerifiedFriction,
    box_a: ChallengerBrief,
    box_z: ChallengerBrief,
) -> tuple[str, str]:
    if (
        friction.recurrence_count >= 2
        or friction.severity in {"critical", "high"}
        or len(friction.file_scope) >= 2
    ):
        return (
            "box_z_structural",
            (
                f"Deterministic fallback selected box_z_structural "
                f"(severity={friction.severity}, recurrence={friction.recurrence_count}, "
                f"scope_count={len(friction.file_scope)}, "
                f"leverage={box_z.leverage_score:.2f} vs {box_a.leverage_score:.2f})."
            ),
        )
    return (
        "box_a_tactical",
        (
            f"Deterministic fallback selected box_a_tactical "
            f"(severity={friction.severity}, recurrence={friction.recurrence_count}, "
            f"scope_count={len(friction.file_scope)}, "
            f"leverage={box_a.leverage_score:.2f} vs {box_z.leverage_score:.2f})."
        ),
    )


def _score_with_live_jev(
    friction: VerifiedFriction,
    box_a: ChallengerBrief,
    box_z: ChallengerBrief,
    *,
    receipts_path: Path,
) -> tuple[str, str, str, dict[str, Any]] | None:
    if not jev_adapter.is_configured():
        return None

    state = {
        "task": "immune_challenger_tournament_ranking",
        "friction": {
            "friction_id": friction.friction_id,
            "source": friction.source,
            "title": friction.title,
            "symptom": friction.symptom,
            "severity": friction.severity,
            "recurrence_count": friction.recurrence_count,
            "file_scope": list(friction.file_scope),
        },
        "candidates": {
            "box_a_tactical": {
                "title": box_a.title,
                "blast_radius": box_a.blast_radius,
                "target_files": list(box_a.target_files),
                "leverage_score": box_a.leverage_score,
            },
            "box_z_structural": {
                "title": box_z.title,
                "blast_radius": box_z.blast_radius,
                "target_files": list(box_z.target_files),
                "leverage_score": box_z.leverage_score,
            },
        },
    }
    questions = [
        {
            "id": "preferred_strategy",
            "type": "choice",
            "criteria": {
                "box_a_tactical": (
                    "Minimal localized surgical fix for a low-recurrence isolated defect "
                    "with low blast radius."
                ),
                "box_z_structural": (
                    "Structural root-cause family gate, generator, or dynamic discovery cure "
                    "preventing the entire recurring defect family."
                ),
            },
        },
        {
            "id": "blast_radius",
            "type": "choice",
            "criteria": {
                "low": "Localized single-file or narrowly scoped fix.",
                "medium": "Cross-module fix or family invariant gate within one subsystem.",
                "high": "Repo-wide or multi-subsystem architectural change.",
            },
        },
    ]

    try:
        decision = jev_adapter.ask_pack(
            state,
            questions,
            model=HOSTED_JEV_MODEL_ID,
            caller_scope=_CALLER_SCOPE,
            receipt_ledger_path=receipts_path,
            emit_receipt=True,
        )
    except Exception:
        return None

    if decision.status != "ok" or not decision.call_id:
        return None

    receipt_verified = _verify_receipt_chain_bool(receipts_path)
    cost_usd = estimate_hosted_jev_cost_usd(
        decision.input_tokens,
        decision.output_tokens,
        cache_hit=bool(decision.cache_hit),
    )
    model_used = decision.answered_model or decision.requested_model or HOSTED_JEV_MODEL_ID
    recommended = _extract_recommended_strategy(decision.answer)
    if recommended is None:
        recommended, _ = _deterministic_rank(friction, box_a, box_z)
    blast_radius = _extract_blast_radius(decision.answer)

    receipt_payload: dict[str, Any] = {
        "call_id": decision.call_id,
        "input_tokens": decision.input_tokens,
        "output_tokens": decision.output_tokens,
        "cost_usd_est": cost_usd,
        "pricing_basis": HOSTED_JEV_PRICING_BASIS,
        "input_usd_per_1m": TYPESAFE_STD_2027_INPUT_USD_PER_1M,
        "output_usd_per_1m": TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
        "latency_ms": int(decision.latency_ms),
        "receipt_verified": receipt_verified,
        "receipt_path": str(receipts_path),
        "endpoint": HOSTED_JEV_ENDPOINT,
        "model": model_used,
        "cache_hit": bool(decision.cache_hit),
        "status": decision.status,
    }
    if blast_radius is not None:
        receipt_payload["blast_radius"] = blast_radius

    blast_clause = f", blast_radius={blast_radius}" if blast_radius is not None else ""
    rationale = (
        f"Hosted Jev ({model_used}, call_id={decision.call_id}) selected {recommended} "
        f"(receipt_verified={receipt_verified}, latency_ms={int(decision.latency_ms)}{blast_clause})."
    )
    return recommended, rationale, "hosted_jev_live", receipt_payload


def synthesize_challenger_packet(
    friction: VerifiedFriction,
    *,
    work_dir: Path | str,
    ops_dir: Path | str | None = None,
    live_jev: bool = False,
    receipts_path: Path | str | None = None,
    epic_issue: int | None = None,
    parent_cid: str | None = None,
) -> ChallengerTournamentPacket:
    """Synthesize a rail-verified Box-A vs Box-Z challenger tournament packet."""
    resolved_work = Path(work_dir).resolve()
    resolved_ops = Path(ops_dir).resolve() if ops_dir is not None else (resolved_work / ".ops")

    # 1. Construct Box-A (tactical minimal fix + repro spec)
    base_scope = tuple(friction.file_scope)
    box_a_targets_list = list(base_scope)
    if base_scope:
        test_file = _derive_test_path(base_scope[0])
        if test_file not in box_a_targets_list:
            box_a_targets_list.append(test_file)
    box_a_targets = tuple(box_a_targets_list)

    # 2. Construct Box-Z (structural root-cause family gate/generator + repro spec)
    box_z_targets_list = list(base_scope)
    structural_test = f"tests/test_{friction.source}_structural_gate.py"
    if structural_test not in box_z_targets_list:
        box_z_targets_list.append(structural_test)
    if base_scope:
        primary_parent = Path(normalize_posix_path(base_scope[0])).parent.as_posix()
        if primary_parent and primary_parent != ".":
            gate_candidate = f"{primary_parent}/invariants.py"
            if gate_candidate not in box_z_targets_list:
                box_z_targets_list.append(gate_candidate)
    box_z_targets = tuple(box_z_targets_list)

    # 3. Fail-closed immutable rail enforcement on both Box-A and Box-Z
    box_a_safe, box_a_violations = validate_challenger_rails(
        box_a_targets,
        repo_root=resolved_work,
        ops_dir=resolved_ops,
    )
    if not box_a_safe:
        raise ImmutableRailViolation(
            "NC-RAIL-IMMUNE",
            friction.friction_id,
            f"Box-A challenger violates immutable rails: {'; '.join(box_a_violations)}",
            details={"strategy": "box_a_tactical", "violations": box_a_violations},
        )

    box_z_safe, box_z_violations = validate_challenger_rails(
        box_z_targets,
        repo_root=resolved_work,
        ops_dir=resolved_ops,
    )
    if not box_z_safe:
        raise ImmutableRailViolation(
            "NC-RAIL-IMMUNE",
            friction.friction_id,
            f"Box-Z challenger violates immutable rails: {'; '.join(box_z_violations)}",
            details={"strategy": "box_z_structural", "violations": box_z_violations},
        )

    base_sev = _SEVERITY_SCORE.get(friction.severity, 0.60)
    recurrence_bonus = min(0.15, 0.05 * max(0, friction.recurrence_count - 1))
    box_a_leverage = round(min(1.0, base_sev * 0.85), 4)
    box_z_leverage = round(min(1.0, base_sev * 0.92 + recurrence_bonus), 4)

    box_a_title = f"[Box-A Tactical] Fix {friction.title}"
    box_z_title = f"[Box-Z Structural] Eliminate root-cause family for {friction.title}"

    sniper_max_files = _resolve_sniper_max_files(work_dir=resolved_work, ops_dir=resolved_ops)

    box_a_mode, box_a_cmd = _build_launch_command(
        title=box_a_title,
        target_files=box_a_targets,
        epic_issue=epic_issue,
        parent_cid=parent_cid,
        sniper_max_files=sniper_max_files,
    )
    box_z_mode, box_z_cmd = _build_launch_command(
        title=box_z_title,
        target_files=box_z_targets,
        epic_issue=epic_issue,
        parent_cid=parent_cid,
        sniper_max_files=sniper_max_files,
    )

    repro_base = {
        "friction_id": friction.friction_id,
        "source": friction.source,
        "evidence_path": friction.evidence_path,
        "receipt_sha256": friction.receipt_sha256,
        "symptom": friction.symptom,
        "target_scope": list(base_scope),
    }

    box_a = ChallengerBrief(
        strategy="box_a_tactical",
        title=box_a_title,
        summary=(
            f"Minimal localized fix addressing {friction.friction_id} "
            f"with a targeted regression test reproducing: {friction.symptom}"
        ),
        target_files=box_a_targets,
        repro_fixture_spec={**repro_base, "fixture_kind": "minimal_unit_repro"},
        blast_radius="low",
        leverage_score=box_a_leverage,
        launch_mode=box_a_mode,
        launch_command=box_a_cmd,
        immutable_rail_safe=True,
    )

    box_z = ChallengerBrief(
        strategy="box_z_structural",
        title=box_z_title,
        summary=(
            f"Structural invariant/gate eliminating the root-cause class behind "
            f"{friction.friction_id} (recurrence={friction.recurrence_count}): {friction.symptom}"
        ),
        target_files=box_z_targets,
        repro_fixture_spec={**repro_base, "fixture_kind": "family_invariant_gate"},
        blast_radius="high" if len(box_z_targets) > sniper_max_files else "medium",
        leverage_score=box_z_leverage,
        launch_mode=box_z_mode,
        launch_command=box_z_cmd,
        immutable_rail_safe=True,
    )

    # 4. Score via live hosted Jev when requested & configured, else deterministic fallback
    scoring_result: tuple[str, str, str, dict[str, Any]] | None = None
    if live_jev:
        ledger_path = (
            Path(receipts_path).resolve()
            if receipts_path is not None
            else (resolved_ops / "jev_receipts.jsonl")
        )
        scoring_result = _score_with_live_jev(
            friction,
            box_a,
            box_z,
            receipts_path=ledger_path,
        )

    if scoring_result is not None:
        recommended, rationale, scoring_mode, jev_receipt = scoring_result
    else:
        recommended, rationale = _deterministic_rank(friction, box_a, box_z)
        scoring_mode = "deterministic_fallback"
        jev_receipt = None

    packet_id = "pkt-" + sha256_canonical_json(
        {
            "friction_id": friction.friction_id,
            "receipt_sha256": friction.receipt_sha256,
            "box_a_targets": list(box_a.target_files),
            "box_z_targets": list(box_z.target_files),
        }
    )[:12]

    _emit_immune_synth_decision_effect(
        action="packet_synthesized",
        before="verified_friction",
        after=f"packet:{recommended}:{scoring_mode}",
        receipt_id=packet_id,
        effective=True,
        ops_dir=resolved_ops if resolved_ops.is_dir() else None,
        detail={
            "scoring_mode": scoring_mode,
            "recommended_strategy": recommended,
            "sniper_max_files": sniper_max_files,
        },
    )

    return ChallengerTournamentPacket(
        packet_id=packet_id,
        friction_id=friction.friction_id,
        box_a=box_a,
        box_z=box_z,
        recommended_strategy=recommended,
        ranking_rationale=rationale,
        scoring_mode=scoring_mode,
        jev_receipt=jev_receipt,
    )
