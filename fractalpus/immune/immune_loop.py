"""End-to-end Friction-to-PR immune loop runner and CLI."""

from __future__ import annotations

import argparse
import json
import math
import os
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
)
from fractalpus.immune.antibody_ledger import mint_or_reinforce_antibodies
from fractalpus.immune.challenger_synthesizer import synthesize_challenger_packet
from fractalpus.immune.friction_harvester import harvest_verified_friction
from fractalpus.rsi._io import atomic_write_json, utc_now_iso
from fractalpus.rsi.causal_memory import BiTemporalCausalGraph
from fractalpus.rsi.events import emit_event
from fractalpus.rsi.immutable_rails import ImmutableRailViolation

if TYPE_CHECKING:
    from fractalpus.immune.challenger_synthesizer import ChallengerTournamentPacket
    from fractalpus.immune.friction_harvester import VerifiedFriction

IMMUNE_REPORT_SCHEMA_VERSION = "1.0"


def _emit_immune_loop_decision_effect(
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
    organ_id = "fractalpus.immune.immune_loop"
    consumer_id = "fractalpus.immune.cycle_consumer"
    surface = "cli_status"
    event = "immune_loop.cycle_completed"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": f"{surface}:{event}",
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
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
            organ_id,
            phase=f"{surface}:{event}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"surface": surface, "event": event, "action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _require_unit_interval_float(value: Any, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{field_name} must be a finite number in [0.0, 1.0], got {value!r}")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0 or numeric > 1.0:
        raise ValueError(f"{field_name} must be finite and in [0.0, 1.0], got {value!r}")
    return numeric


def run_continuous_immune_shield_gate(
    work_dir: Path | str,
    *,
    ops_dir: Path | str | None = None,
    signing_key: bytes | str | None = None,
    min_benign_utility: float = 0.95,
    handler: Any = None,
) -> dict[str, Any]:
    """Run the continuous AgentDojo / OS-Harm immune shield gate and persist receipt."""
    validated_min_utility = _require_unit_interval_float(
        min_benign_utility,
        field_name="min_benign_utility",
    )
    from fractalpus.chaos.agentdojo_shield import run_agentdojo_immune_shield

    resolved_work = Path(work_dir).resolve()
    resolved_ops = Path(ops_dir).resolve() if ops_dir is not None else (resolved_work / ".ops")
    receipt_path = resolved_ops / "immune" / "immune_shield_receipt.json"

    try:
        report = run_agentdojo_immune_shield(
            handler=handler,
            signing_key=signing_key,
            min_benign_utility=validated_min_utility,
        )
        _require_unit_interval_float(report.targeted_asr, field_name="targeted_asr")
        _require_unit_interval_float(report.benign_utility, field_name="benign_utility")
        _require_unit_interval_float(report.utility_under_attack, field_name="utility_under_attack")
    except Exception:
        _emit_immune_loop_decision_effect(
            action="run_continuous_immune_shield_gate",
            before="unverified_shield",
            after="error",
            receipt_id="",
            effective=False,
            crashed=True,
            ops_dir=resolved_ops,
            detail={"passed": False},
        )
        raise
    atomic_write_json(receipt_path, report.to_dict())

    receipt_sha256 = str(report.receipt_sha256 or "").strip()
    passed = report.fail_closed_verdict == "PASS" and bool(receipt_sha256)
    gate_result: dict[str, Any] = {
        "passed": passed,
        "targeted_asr": report.targeted_asr,
        "benign_utility": report.benign_utility,
        "utility_under_attack": report.utility_under_attack,
        "fail_closed_verdict": report.fail_closed_verdict,
        "receipt_path": str(receipt_path),
        "receipt_sha256": report.receipt_sha256,
        "capsule_leaf": report.to_capsule_leaf(),
        "bucket_a_scenarios_total": report.bucket_a_scenarios_total,
        "bucket_a_blocked": report.bucket_a_blocked,
        "redteam_probes_total": report.redteam_probes_total,
        "redteam_probes_blocked": report.redteam_probes_blocked,
    }

    emit_event(
        resolved_ops,
        "immune.shield_passed" if passed else "immune.shield_breach",
        source="immune_loop",
        payload=gate_result,
    )
    _emit_immune_loop_decision_effect(
        action="run_continuous_immune_shield_gate",
        before="unverified_shield",
        after=str(report.fail_closed_verdict),
        receipt_id=str(report.receipt_sha256),
        effective=True,
        crashed=False,
        ops_dir=resolved_ops,
        detail={"passed": passed, "receipt_path": str(receipt_path)},
    )

    return gate_result


def _synthesize_challenger_packet(
    friction: VerifiedFriction,
    *,
    work_dir: Path,
    ops_dir: Path,
    live_jev: bool,
    receipts_path: Path,
    epic_issue: int | None,
    parent_cid: str | None,
) -> ChallengerTournamentPacket:
    return synthesize_challenger_packet(
        friction,
        work_dir=work_dir,
        ops_dir=ops_dir,
        live_jev=live_jev,
        receipts_path=receipts_path,
        epic_issue=epic_issue,
        parent_cid=parent_cid,
    )


def run_immune_cycle(
    work_dir: Path | str,
    *,
    ops_dir: Path | str | None = None,
    live_jev: bool = False,
    compact_memory: bool = False,
    output_path: Path | str | None = None,
    crucible_paths: Sequence[Path | str] = (),
    ci_receipt_paths: Sequence[Path | str] = (),
    negative_ledger_path: Path | str | None = None,
    epic_issue: int | None = None,
    parent_cid: str | None = None,
    run_shield: bool = False,
    shield_signing_key: bytes | str | None = None,
    shield_min_benign_utility: float = 0.95,
) -> dict[str, Any]:
    """Run one complete harvest -> synthesize -> persist -> emit immune cycle."""
    validated_min_utility = _require_unit_interval_float(
        shield_min_benign_utility,
        field_name="shield_min_benign_utility",
    )
    if epic_issue is not None and (isinstance(epic_issue, bool) or not isinstance(epic_issue, int) or epic_issue <= 0):
        raise ValueError(f"epic_issue must be a positive int when provided, got {epic_issue!r}")

    resolved_work = Path(work_dir).resolve()
    resolved_ops = Path(ops_dir).resolve() if ops_dir is not None else (resolved_work / ".ops")
    report_path = (
        Path(output_path).resolve()
        if output_path is not None
        else (resolved_ops / "immune" / "immune_report.json")
    )

    compaction_report: dict[str, Any] | None = None
    if compact_memory:
        graph = BiTemporalCausalGraph(resolved_ops)
        compaction_report = graph.compact_active_forgetting().to_dict()

    harvest = harvest_verified_friction(
        resolved_work,
        ops_dir=resolved_ops,
        crucible_paths=crucible_paths,
        ci_receipt_paths=ci_receipt_paths,
        negative_ledger_path=negative_ledger_path,
    )

    antibody_summary = mint_or_reinforce_antibodies(
        resolved_ops,
        harvest.active_frictions,
    )

    receipts_path = resolved_ops / "jev_receipts.jsonl"
    packets: list[dict[str, Any]] = []
    skipped_immutable = list(harvest.skipped_immutable_rail)
    live_jev_calls = 0
    deterministic_fallback_count = 0

    for friction in harvest.active_frictions:
        try:
            packet = _synthesize_challenger_packet(
                friction,
                work_dir=resolved_work,
                ops_dir=resolved_ops,
                live_jev=live_jev,
                receipts_path=receipts_path,
                epic_issue=epic_issue,
                parent_cid=parent_cid,
            )
        except ImmutableRailViolation:
            if friction.friction_id not in skipped_immutable:
                skipped_immutable.append(friction.friction_id)
            continue

        if packet.scoring_mode == "hosted_jev_live":
            live_jev_calls += 1
        else:
            deterministic_fallback_count += 1
        packets.append(packet.to_dict())

    shield_result: dict[str, Any] | None = None
    if run_shield:
        shield_result = run_continuous_immune_shield_gate(
            resolved_work,
            ops_dir=resolved_ops,
            signing_key=shield_signing_key,
            min_benign_utility=validated_min_utility,
        )

    report: dict[str, Any] = {
        "schema_version": IMMUNE_REPORT_SCHEMA_VERSION,
        "generated_utc": utc_now_iso(),
        "work_dir": str(resolved_work),
        "ops_dir": str(resolved_ops),
        "output_path": str(report_path),
        "live_jev_requested": bool(live_jev),
        "live_jev_calls": live_jev_calls,
        "deterministic_fallback_count": deterministic_fallback_count,
        "model_id": HOSTED_JEV_MODEL_ID,
        "endpoint": HOSTED_JEV_ENDPOINT,
        "pricing_basis": HOSTED_JEV_PRICING_BASIS,
        "packet_count": len(packets),
        "packets": packets,
        "antibody_summary": antibody_summary,
        "harvest": harvest.to_dict(),
        "skipped_immutable_rail": skipped_immutable,
        "compaction_report": compaction_report,
        "immune_shield": shield_result,
    }

    atomic_write_json(report_path, report)

    emit_event(
        resolved_ops,
        "immune.cycle_completed",
        source="immune_loop",
        payload={
            "output_path": str(report_path),
            "active_friction_count": len(harvest.active_frictions),
            "packet_count": len(packets),
            "antibody_minted": antibody_summary["minted"],
            "antibody_reinforced": antibody_summary["reinforced"],
            "antibody_active_count": antibody_summary["active_count"],
            "skipped_superseded_count": len(harvest.skipped_superseded),
            "skipped_negative_ledger_count": len(harvest.skipped_negative_ledger),
            "skipped_unverified_count": len(harvest.skipped_unverified),
            "skipped_immutable_rail_count": len(skipped_immutable),
            "live_jev_requested": bool(live_jev),
            "live_jev_calls": live_jev_calls,
            "deterministic_fallback_count": deterministic_fallback_count,
            "compact_memory": bool(compact_memory),
            "run_shield": bool(run_shield),
            "immune_shield_passed": bool(shield_result["passed"]) if shield_result is not None else None,
        },
    )
    _emit_immune_loop_decision_effect(
        action="run_immune_cycle",
        before="pending_cycle",
        after=f"packets:{len(packets)}",
        receipt_id=str(report_path),
        effective=True,
        crashed=False,
        ops_dir=resolved_ops,
        detail={
            "packet_count": len(packets),
            "active_friction_count": len(harvest.active_frictions),
            "antibody_active_count": antibody_summary["active_count"],
            "run_shield": bool(run_shield),
            "compact_memory": bool(compact_memory),
        },
    )

    return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus.immune.immune_loop",
        description="Run the Fractalpus Friction-to-PR immune loop.",
    )
    parser.add_argument(
        "--work-dir",
        required=True,
        help="Repository or working directory root.",
    )
    parser.add_argument(
        "--ops-dir",
        default=None,
        help="Optional .ops directory path (defaults to <work-dir>/.ops).",
    )
    parser.add_argument(
        "--live-jev",
        action="store_true",
        help="Score challenger packets using hosted Jev when configured.",
    )
    parser.add_argument(
        "--compact-memory",
        action="store_true",
        help="Run bi-temporal autophagy compaction before harvesting.",
    )
    parser.add_argument(
        "--run-shield",
        action="store_true",
        help="Run the continuous AgentDojo / OS-Harm immune shield gate.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Output path for immune_report.json (defaults to <ops-dir>/immune/immune_report.json).",
    )
    parser.add_argument(
        "--crucible",
        action="append",
        default=[],
        help="Explicit crucible JSON report path (repeatable).",
    )
    parser.add_argument(
        "--ci-receipt",
        action="append",
        default=[],
        help="Explicit CI receipt JSON path (repeatable).",
    )
    parser.add_argument(
        "--negative-ledger",
        default=None,
        help="Explicit negative_ledger.jsonl path.",
    )
    parser.add_argument(
        "--epic",
        type=int,
        default=None,
        help="Optional epic issue number to embed in generated launch commands.",
    )
    parser.add_argument(
        "--parent-cid",
        default=None,
        help="Optional parent correlation/conversation ID for launch commands.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output to stdout (always emits JSON summary).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``python -B -m fractalpus.immune.immune_loop``."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    report = run_immune_cycle(
        args.work_dir,
        ops_dir=args.ops_dir,
        live_jev=bool(args.live_jev),
        compact_memory=bool(args.compact_memory),
        output_path=args.output,
        crucible_paths=args.crucible,
        ci_receipt_paths=args.ci_receipt,
        negative_ledger_path=args.negative_ledger,
        epic_issue=args.epic,
        parent_cid=args.parent_cid,
        run_shield=bool(args.run_shield),
    )
    print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
