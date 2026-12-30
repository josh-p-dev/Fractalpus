"""Command-line argument parsing and entrypoint for Topology Arena."""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .constants import L3_SCHEMA_VERSION, REGIMES
from .l1_runner import run_arena, run_self_test
from .l3_manifest_and_eval import evaluate_live_arena_trials
from .l3_tasks import generate_l3_code_tasks


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="5-Topology Organizational Arena & Brier/BTS Peer-Audit Calibrator"
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run the full stratified arena and verify all contract invariants.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit strictly valid JSON to stdout.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Deterministic PRNG seed (default: 42).",
    )
    parser.add_argument(
        "--tasks-per-regime",
        type=int,
        default=30,
        help="Number of tasks per regime R1/R2/R3 (default: 30).",
    )
    parser.add_argument(
        "--l3-generate-tasks",
        action="store_true",
        help="Generate Epic L-3 multi-file coding task suite.",
    )
    parser.add_argument(
        "--l3-regime",
        default="all",
        choices=("R1", "R2", "R3", "all"),
        help="Regime for Epic L-3 task generation (default: all).",
    )
    parser.add_argument(
        "--l3-difficulty",
        type=int,
        default=3,
        help="Difficulty 1..5 for Epic L-3 task generation (default: 3).",
    )
    parser.add_argument(
        "--l3-n-tasks",
        type=int,
        default=8,
        help="Number of tasks per regime for Epic L-3 generation (default: 8).",
    )
    parser.add_argument(
        "--l3-out",
        default=None,
        help="Optional output JSON path for generated L-3 tasks.",
    )
    parser.add_argument(
        "--l3-evaluate-trials",
        action="store_true",
        help="Evaluate Epic L-3 live trial records against a frozen manifest.",
    )
    parser.add_argument(
        "--l3-manifest",
        default=None,
        help="Path to frozen L-3 experiment manifest JSON.",
    )
    parser.add_argument(
        "--l3-trials",
        default=None,
        help="Path to L-3 trial records JSON list.",
    )
    parser.add_argument(
        "--l3-out-dir",
        default=None,
        help="Optional output directory for L-3 evaluation reports and SHA-256 receipts.",
    )
    parser.add_argument(
        "--l3-timeout-s",
        type=float,
        default=10.0,
        help="Per-trial subprocess timeout in seconds for blind evaluation (default: 10.0).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.l3_generate_tasks:
        regimes = REGIMES if args.l3_regime == "all" else (args.l3_regime,)
        payload: dict[str, Any] = {
            "schema_version": L3_SCHEMA_VERSION,
            "seed": args.seed,
            "difficulty": args.l3_difficulty,
            "n_tasks_per_regime": args.l3_n_tasks,
            "tasks_by_regime": {
                r: generate_l3_code_tasks(
                    r,
                    n_tasks=args.l3_n_tasks,
                    seed=args.seed,
                    difficulty=args.l3_difficulty,
                )
                for r in regimes
            },
        }
        if args.l3_out is not None:
            out_path = Path(args.l3_out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(payload, indent=2, allow_nan=False), encoding="utf-8")
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=False, allow_nan=False))
        else:
            counts = {r: len(v) for r, v in payload["tasks_by_regime"].items()}
            print(f"l3_schema_version={L3_SCHEMA_VERSION} seed={args.seed} counts={counts}")
        return 0
    if args.l3_evaluate_trials:
        if not args.l3_manifest or not args.l3_trials:
            raise ValueError("--l3-evaluate-trials requires both --l3-manifest and --l3-trials")
        manifest = json.loads(Path(args.l3_manifest).read_text(encoding="utf-8"))
        trial_records = json.loads(Path(args.l3_trials).read_text(encoding="utf-8"))
        payload = evaluate_live_arena_trials(
            manifest,
            trial_records,
            seed=args.seed,
            out_dir=args.l3_out_dir,
            timeout_s=args.l3_timeout_s,
        )
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=False, allow_nan=False))
        else:
            print(
                f"l3_schema_version={L3_SCHEMA_VERSION} manifest_sha256={payload['manifest_sha256'][:12]} "
                f"all_budgets_compliant={payload['all_budgets_compliant']}"
            )
        return 0
    if args.self_test:
        payload = run_self_test(seed=args.seed, tasks_per_regime=args.tasks_per_regime)
        ok = bool(payload["self_test_passed"])
    else:
        payload = run_arena(seed=args.seed, tasks_per_regime=args.tasks_per_regime)
        ok = True
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=False, allow_nan=False))
    else:
        print(f"schema_version={payload['schema_version']} seed={payload['seed']} self_test_passed={payload.get('self_test_passed', 'n/a')}")
    return 0 if ok else 1
