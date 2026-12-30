"""Human-readable formatter and CLI entrypoint for portal_composer."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from fractalpus.portal_composer_cells.combos import propose_portal_combos
from fractalpus.portal_composer_cells.constants import (
    DEFAULT_REFLEX_CAPSULE_MAX_CHARS,
    DEFAULT_STALE_HOURS,
    SCHEMA_VERSION,
    _facade_attr,
    _normalize_limit,
)
from fractalpus.portal_composer_cells.discovery import discover_live_organs
from fractalpus.portal_composer_cells.dormancy import detect_dormant_portals
from fractalpus.portal_composer_cells.io_utils import _sanitize_path_text
from fractalpus.portal_composer_cells.jev_evaluator import build_hosted_jev_evaluator
from fractalpus.portal_composer_cells.models import (
    AutonomicReflexCapsule,
    DormancyFinding,
    OrganGraph,
    PortalCombo,
)
from fractalpus.portal_composer_cells.reflexes import select_autonomic_skill_reflexes


def format_portals_report(
    organ_graph: OrganGraph,
    findings: Sequence[DormancyFinding],
    combos: Sequence[PortalCombo],
    reflex: AutonomicReflexCapsule | None = None,
) -> str:
    """Format a compact, leak-free human-readable report."""
    s = organ_graph.summary
    lines: list[str] = [
        f"=== Think With Portals :: {organ_graph.repo_name} ({organ_graph.schema_version}) ===",
        (
            f"Organs: {s.get('total_organs', 0)} total | "
            f"{s.get('actuated_count', 0)} actuated | "
            f"{s.get('available_unexercised_count', 0)} available_unexercised | "
            f"{s.get('telemetry_only_count', 0)} telemetry_only | "
            f"{s.get('dormant_count', 0)} dormant | "
            f"{s.get('unavailable_count', 0)} unavailable "
            f"({s.get('discovery_ms', 0.0)} ms)"
        ),
        "",
        "Organs:",
    ]
    for oid, node in organ_graph.organs.items():
        age = f"{node.receipt_age_hours:.1f}h" if node.receipt_age_hours is not None else "-"
        cost = f"${node.cost_usd_est:.4f}" if node.cost_usd_est is not None else "-"
        lines.append(
            f"  - {oid:<26} {node.status:<22} receipts={node.receipt_count:<4} age={age:<7} cost={cost}"
        )

    lines.append("")
    lines.append(f"Dormancy Findings ({len(findings)}):")
    if findings:
        for f in findings:
            lines.append(f"  [{f.severity}] {f.code} ({f.organ_id}): {f.title}")
            lines.append(f"       -> {f.activation_command}")
    else:
        lines.append("  (none)")

    lines.append("")
    lines.append(f"Portal Combos ({len(combos)}):")
    for c in combos:
        lines.append(
            f"  - {c.combo_id} [{c.readiness} | score={c.synergy_score:.2f} | {c.source}]: {c.title}"
        )
        lines.append(f"       organs={', '.join(c.organs)} | next: {c.first_action_command}")

    if reflex is not None:
        lines.append("")
        lines.append(
            f"Autonomic Reflex ({reflex.evaluator_used}, {reflex.latency_ms:.2f} ms):"
        )
        lines.append(reflex.hook_injection_text)

    return _sanitize_path_text("\n".join(lines))


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.portal_composer",
        description="Think With Portals: live organ graph, dormancy detector, combo synthesizer & skill reflex engine.",
    )
    parser.add_argument("--repo", default=".", help="Repository root path (default: .)")
    parser.add_argument("--ops-dir", default=None, help="Explicit .ops directory path")
    parser.add_argument("--goal", default="", help="Goal context for portal combo synthesis")
    parser.add_argument("--task", default="", help="Task context for autonomic skill reflex selection")
    parser.add_argument("--reflex", action="store_true", help="Emit autonomic skill reflex capsule")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON")
    parser.add_argument("--max-combos", type=int, default=None, help="Maximum combos to return (default: unbounded)")
    parser.add_argument("--stale-hours", type=float, default=DEFAULT_STALE_HOURS, help="Staleness threshold in hours")
    parser.add_argument("--max-chars", type=int, default=DEFAULT_REFLEX_CAPSULE_MAX_CHARS, help="Max chars for hook_injection_text")
    parser.add_argument("--use-jev", action="store_true", help="Opt into hosted jev-1.16.0 semantic ranking if configured")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    evaluator = _facade_attr("build_hosted_jev_evaluator", build_hosted_jev_evaluator)() if args.use_jev else None
    graph = _facade_attr("discover_live_organs", discover_live_organs)(
        args.repo,
        args.ops_dir,
        stale_hours=args.stale_hours,
    )
    findings = _facade_attr("detect_dormant_portals", detect_dormant_portals)(graph)
    goal_or_task = args.goal or args.task

    if args.reflex:
        reflex = _facade_attr("select_autonomic_skill_reflexes", select_autonomic_skill_reflexes)(
            args.repo,
            args.task or args.goal,
            organ_graph=graph,
            evaluator=evaluator,
            ops_dir=args.ops_dir,
            max_combos=_normalize_limit(args.max_combos),
            max_chars=args.max_chars,
        )
        if args.as_json:
            capsule_dict = reflex.to_dict()
            payload = {
                "schema_version": SCHEMA_VERSION,
                "reflex_capsule": capsule_dict,
                "organ_graph_summary": dict(graph.summary),
                "active_skills": capsule_dict["active_skills"],
                "portal_combos": capsule_dict["portal_combos"],
                "dormancy_alerts": capsule_dict["dormancy_alerts"],
                "recommended_squad": capsule_dict["recommended_squad"],
                "hook_injection_text": capsule_dict["hook_injection_text"],
                "latency_ms": capsule_dict["latency_ms"],
                "evaluator_used": capsule_dict["evaluator_used"],
            }
            sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        else:
            sys.stdout.write(_facade_attr("format_portals_report", format_portals_report)(graph, findings, list(reflex.portal_combos), reflex=reflex) + "\n")
        return 0

    combos = _facade_attr("propose_portal_combos", propose_portal_combos)(
        graph,
        goal_or_task,
        evaluator=evaluator,
        max_combos=args.max_combos,
    )
    if args.as_json:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "organ_graph": graph.to_dict(),
            "dormancy_findings": [f.to_dict() for f in findings],
            "portal_combos": [c.to_dict() for c in combos],
        }
        sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    else:
        sys.stdout.write(_facade_attr("format_portals_report", format_portals_report)(graph, findings, combos) + "\n")
    return 0
