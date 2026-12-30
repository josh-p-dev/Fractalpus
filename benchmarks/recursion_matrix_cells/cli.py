"""Command-line interface for the recursion matrix harness."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .core import DEFAULT_RESAMPLES
from .k3_eval import (
    evaluate_k3_candidates_blind,
    freeze_k3_manifest,
    run_gen0_calibration_pilot,
)
from .self_test import run_self_test


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="recursion_matrix",
        description="2nd-Order Recursion Cross-Evaluation Matrix & 2D MAP-Elites Archive",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run the full self-test suite across all 4 pillars.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="emit_json",
        help="Emit strict RFC-8259 JSON output.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=2026,
        help="Deterministic RNG seed for bootstrap resampling.",
    )
    parser.add_argument(
        "--resamples",
        type=int,
        default=DEFAULT_RESAMPLES,
        help="Number of paired bootstrap resamples.",
    )
    parser.add_argument(
        "--out",
        type=str,
        default=None,
        help="Optional output path to write the JSON report.",
    )
    parser.add_argument(
        "--k3-calibrate",
        action="store_true",
        help="Run the K-3 Gen-0 calibration pilot and freeze a manifest.",
    )
    parser.add_argument(
        "--k3-eval-blind",
        action="store_true",
        help="Evaluate K-3 candidate submissions blindly against a frozen manifest.",
    )
    parser.add_argument(
        "--manifest",
        type=str,
        default=None,
        help="Path to a frozen K-3 manifest JSON file (for --k3-eval-blind).",
    )
    parser.add_argument(
        "--submissions",
        type=str,
        default=None,
        help="Path to a K-3 submissions JSON file (for --k3-eval-blind).",
    )
    parser.add_argument(
        "--no-strict-budget",
        action="store_true",
        help="Allow unmatched budgets during --k3-eval-blind.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return 2 if code != 0 else 0

    mode_count = sum(
        1 for flag in (args.self_test, args.k3_calibrate, args.k3_eval_blind) if flag
    )
    if mode_count == 0:
        parser.print_usage(sys.stderr)
        return 2
    if args.resamples < 1:
        sys.stderr.write("error: --resamples must be >= 1\n")
        return 2

    if args.k3_calibrate:
        try:
            pilot = run_gen0_calibration_pilot(seed=args.seed)
            manifest = freeze_k3_manifest(pilot)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"error: k3 calibration failed: {exc}\n")
            return 1
        rendered = json.dumps(manifest, indent=2, sort_keys=True, allow_nan=False)
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(rendered + "\n", encoding="utf-8")
        if args.emit_json:
            sys.stdout.write(rendered + "\n")
        else:
            m = manifest["gen0_baseline_metrics"]
            sys.stdout.write(
                f"k3 calibration PASSED: difficulty={manifest['difficulty']} "
                f"heldout_pass_rate={m['heldout_pass_rate']:.4f} "
                f"heldout_mean_score={m['heldout_mean_score']:.4f} "
                f"sha256={manifest['manifest_sha256'][:12]}\n"
            )
        return 0

    if args.k3_eval_blind:
        if not args.manifest or not args.submissions:
            sys.stderr.write("error: --k3-eval-blind requires --manifest and --submissions\n")
            return 2
        try:
            manifest_data = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
            raw_subs = json.loads(Path(args.submissions).read_text(encoding="utf-8"))
            subs = raw_subs["submissions"] if isinstance(raw_subs, dict) and "submissions" in raw_subs else raw_subs
            report = evaluate_k3_candidates_blind(
                manifest_data,
                subs,
                n_resamples=args.resamples,
                bootstrap_seed=args.seed,
                require_matched_budget=not args.no_strict_budget,
            )
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"error: k3 blind eval failed: {exc}\n")
            return 1
        rendered = json.dumps(report, indent=2, sort_keys=True, allow_nan=False)
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(rendered + "\n", encoding="utf-8")
        if args.emit_json:
            sys.stdout.write(rendered + "\n")
        else:
            sys.stdout.write(
                f"k3 blind eval PASSED: n_candidates={len(report['candidates'])} "
                f"budget_matched={report['budget_matched']} "
                f"occupied_3d={report['archive_3d']['occupied_cells']}/{report['archive_3d']['total_cells']} "
                f"receipt={report['receipt_sha256'][:12]}\n"
            )
        return 0

    report = run_self_test(seed=args.seed, resamples=args.resamples)
    rendered = json.dumps(report, indent=2, sort_keys=True, allow_nan=False)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")

    if args.emit_json:
        sys.stdout.write(rendered + "\n")
    else:
        status = "PASSED" if report["passed"] else "FAILED"
        sys.stdout.write(f"recursion_matrix self-test: {status}\n")
        for key, ok in report["assertions"].items():
            sys.stdout.write(f"  - {key}: {'OK' if ok else 'FAIL'}\n")

    return 0 if report["passed"] is True else 1

