"""End-to-end Friction-to-PR immune loop runner and CLI."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
)
from fractalpus.immune.challenger_synthesizer import synthesize_challenger_packet
from fractalpus.immune.friction_harvester import harvest_verified_friction
from fractalpus.rsi._io import atomic_write_json, utc_now_iso
from fractalpus.rsi.causal_memory import BiTemporalCausalGraph
from fractalpus.rsi.events import emit_event
from fractalpus.rsi.immutable_rails import ImmutableRailViolation

IMMUNE_REPORT_SCHEMA_VERSION = "1.0"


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
) -> dict[str, Any]:
    """Run one complete harvest -> synthesize -> persist -> emit immune cycle."""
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

    receipts_path = resolved_ops / "jev_receipts.jsonl"
    packets: list[dict[str, Any]] = []
    skipped_immutable = list(harvest.skipped_immutable_rail)
    live_jev_calls = 0
    deterministic_fallback_count = 0

    for friction in harvest.active_frictions:
        try:
            packet = synthesize_challenger_packet(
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
        "harvest": harvest.to_dict(),
        "skipped_immutable_rail": skipped_immutable,
        "compaction_report": compaction_report,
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
            "skipped_superseded_count": len(harvest.skipped_superseded),
            "skipped_negative_ledger_count": len(harvest.skipped_negative_ledger),
            "skipped_unverified_count": len(harvest.skipped_unverified),
            "skipped_immutable_rail_count": len(skipped_immutable),
            "live_jev_requested": bool(live_jev),
            "live_jev_calls": live_jev_calls,
            "deterministic_fallback_count": deterministic_fallback_count,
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
    )
    print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
