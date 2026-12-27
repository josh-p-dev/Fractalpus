#!/usr/bin/env python3
"""CLI runner for the Stage 5 Blind Unfamiliar-Mission Crucible (#2722).

Usage:
    python -B scripts/run_stage5_pottery_crucible.py --offline-verify --json
    python -B scripts/run_stage5_pottery_crucible.py --live --json \
        --budget-usd 0.60 --report-out docs/reports/STAGE5_POTTERY_CRUCIBLE_RECEIPT.md
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Ensure repo root is importable when invoked directly
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from benchmarks.stage5_pottery_crucible.crucible import (
    DEFAULT_BUDGET_USD,
    render_markdown_receipt,
    run_stage5_crucible,
)
from fractalpus.intel.openrouter_client import redact_egress_text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Stage 5 Blind Unfamiliar-Mission Crucible (Pottery Cooperative Crate Exchange)."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--live",
        action="store_true",
        help="Execute real live OpenRouter + hosted Jev S1 crucible.",
    )
    mode.add_argument(
        "--offline-verify",
        action="store_true",
        help="Run offline structural & hygiene verification (zero network spend).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print sanitized JSON report to stdout.",
    )
    parser.add_argument(
        "--budget-usd",
        type=float,
        default=DEFAULT_BUDGET_USD,
        help="Hard BudgetLedger spend cap in USD (default: 0.60).",
    )
    parser.add_argument(
        "--max-turns",
        type=int,
        default=25,
        help="Max LLM turns per arm per wave (default: 25).",
    )
    parser.add_argument(
        "--report-out",
        type=str,
        default=None,
        help="Optional path to write public-hygiene-redacted Markdown receipt.",
    )
    parser.add_argument(
        "--skip-astra-judge",
        action="store_true",
        help="Skip blind gpt-6.3-astra judge invocation.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    live = bool(args.live) and not bool(args.offline_verify)

    report = run_stage5_crucible(
        live=live,
        budget_usd=args.budget_usd,
        max_turns=args.max_turns,
        skip_astra_judge=args.skip_astra_judge,
    )

    if args.report_out:
        md = render_markdown_receipt(report)
        out_path = Path(args.report_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md, encoding="utf-8", newline="\n")

    if args.json:
        sanitized_json = redact_egress_text(json.dumps(report, indent=2))
        print(sanitized_json)
    else:
        ev = report["evaluation"]
        print(
            f"Stage 5 Pottery Crucible ({'LIVE' if live else 'OFFLINE'}): "
            f"criteria={ev['criteria_passed']}/{ev['criteria_total']} "
            f"thresholds={ev['thresholds_passed']}/{ev['thresholds_total']} "
            f"spend=${report['total_live_spend_usd']:.6f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
