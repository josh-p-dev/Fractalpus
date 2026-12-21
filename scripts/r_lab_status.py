#!/usr/bin/env python3
"""Deterministic, zero-network graduation tracker for Mega-Epic #1227 (R1..R10)."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Iterable, Sequence

EPIC_NUMBER = 1227
ISSUE_NUMBER = 1271


@dataclass(frozen=True)
class RLabItem:
    """Canonical specification for a single R-Lab track item."""

    id: str
    title: str
    scripts: tuple[str, ...]


R_LAB_ITEMS: tuple[RLabItem, ...] = (
    RLabItem(
        id="R1",
        title="Jev-Routed Live Web RAG for /research-plan",
        scripts=(
            "scripts/cul_web_rag.py",
            "scripts/cul_research_scout.py",
            "scripts/cul_scout_cache.py",
            "scripts/evidence_capsule.py",
        ),
    ),
    RLabItem(
        id="R2",
        title="Cross-Shift Semantic Memory / Zero-Re-Read Cache",
        scripts=(
            "scripts/shift_brief_cache.py",
            "scripts/memory_rollup.py",
        ),
    ),
    RLabItem(
        id="R3",
        title="Speculative Parallel Branch Races",
        scripts=("scripts/speculative_race.py",),
    ),
    RLabItem(
        id="R4",
        title="Autonomous Failure-to-Regression-Test Synthesizer",
        scripts=("scripts/ci_failure_repro_draft.py",),
    ),
    RLabItem(
        id="R5",
        title="Self-Healing CI / Fast Gate Runtime Optimizer",
        scripts=(
            "scripts/run_fast_gate_local.py",
            "scripts/ci_router.py",
        ),
    ),
    RLabItem(
        id="R6",
        title="Multi-Desktop Parallel Browser Farms",
        scripts=(
            "scripts/cul_cdp_multitab_bench.py",
            "scripts/cul_hwnd_scaling_bench.py",
        ),
    ),
    RLabItem(
        id="R7",
        title="Swarm Cockpit Visual Diff & Latency Oracle",
        scripts=(
            "scripts/north_star_cul_demo.py",
            "scripts/live_activation_verify.py",
        ),
    ),
    RLabItem(
        id="R8",
        title="Adaptive Gear-Shifting from Real Velocity Telemetry",
        scripts=(
            "scripts/gear_shifting.py",
            "scripts/velocity_telemetry.py",
        ),
    ),
    RLabItem(
        id="R9",
        title="Prior-Art Pyramid + Graveyard Auto-Consult",
        scripts=(
            "scripts/prior_art_consult.py",
            "scripts/graveyard_graph.py",
        ),
    ),
    RLabItem(
        id="R10",
        title="Superhuman Foom Lab Graduation Tracker",
        scripts=("scripts/r_lab_status.py",),
    ),
)


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _classify_status(present_count: int, total_count: int) -> str:
    if present_count == 0:
        return "pending"
    if present_count >= total_count:
        return "graduated"
    return "partial"


def _matching_tests(repo_root: Path, script_paths: Iterable[str]) -> list[str]:
    found: list[str] = []
    for rel_script in script_paths:
        stem = Path(rel_script).stem
        candidate = f"tests/test_{stem}.py"
        if (repo_root / candidate).is_file() and candidate not in found:
            found.append(candidate)
    return found


def evaluate_r_lab_status(repo_root: Path | None = None) -> dict:
    """Evaluate R1..R10 script presence and graduation status under ``repo_root``."""
    root = Path(repo_root).resolve() if repo_root is not None else _default_repo_root()
    items: list[dict] = []
    counts = {"graduated": 0, "partial": 0, "pending": 0}

    for entry in R_LAB_ITEMS:
        present = [rel for rel in entry.scripts if (root / rel).is_file()]
        missing = [rel for rel in entry.scripts if rel not in present]
        status = _classify_status(len(present), len(entry.scripts))
        counts[status] += 1
        items.append(
            {
                "id": entry.id,
                "title": entry.title,
                "status": status,
                "scripts_present": present,
                "scripts_missing": missing,
                "tests_present": _matching_tests(root, entry.scripts),
            }
        )

    return {
        "epic": EPIC_NUMBER,
        "issue": ISSUE_NUMBER,
        "repo_root": str(root),
        "summary": {
            "total": len(R_LAB_ITEMS),
            "graduated": counts["graduated"],
            "partial": counts["partial"],
            "pending": counts["pending"],
        },
        "items": items,
    }


def format_json(report: dict) -> str:
    """Format an evaluation report as pretty-printed JSON."""
    return json.dumps(report, indent=2)


def format_markdown(report: dict) -> str:
    """Format an evaluation report as a Markdown summary table."""
    summary = report["summary"]
    lines = [
        f"# Mega-Epic #{report['epic']} — R-Lab Graduation Status (Issue #{report['issue']})",
        "",
        f"Total: **{summary['total']}** | "
        f"Graduated: **{summary['graduated']}** | "
        f"Partial: **{summary['partial']}** | "
        f"Pending: **{summary['pending']}**",
        "",
        "| ID | Title | Status | Scripts Present | Scripts Missing | Tests Present |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for item in report["items"]:
        present = ", ".join(f"`{p}`" for p in item["scripts_present"]) or "-"
        missing = ", ".join(f"`{m}`" for m in item["scripts_missing"]) or "-"
        tests = ", ".join(f"`{t}`" for t in item["tests_present"]) or "-"
        lines.append(
            f"| {item['id']} | {item['title']} | `{item['status']}` | "
            f"{present} | {missing} | {tests} |"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Summarize R1..R10 script presence and graduation status for Mega-Epic #1227."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Repository root to inspect (defaults to parent of scripts/).",
    )
    parser.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="markdown",
        help="Output format (default: markdown).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report = evaluate_r_lab_status(repo_root=args.repo_root)
    if args.format == "json":
        print(format_json(report))
    else:
        print(format_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
