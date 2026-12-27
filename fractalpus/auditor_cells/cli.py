from __future__ import annotations

import argparse
from collections.abc import Sequence
import json

from fractalpus.anti_theater_guard import run_pre_pr_quality_gate
from fractalpus.auditor_cells._constants import _facade_attr
from fractalpus.auditor_cells.cellular_taste import audit_cellular_taste_diff
from fractalpus.auditor_cells.consequential_gate import run_auditor_cells_gate
from fractalpus.auditor_cells.repo_audit import audit_repo
from fractalpus.auditor_cells.tdd_slop_guard import scan_tdd_slop_guard


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -B -m fractalpus.anti_sandbag_auditor",
        description="Audit PCP contracts, concurrency caps, and learned-helplessness deferrals.",
    )
    parser.add_argument("--repo", default=".", help="Repository root path (default: .).")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    parser.add_argument("--strict", action="store_true", help="Fail on any finding including P2.")
    parser.add_argument("--pcp-only", action="store_true", help="Audit PCP contracts only.")
    parser.add_argument(
        "--scan-python",
        action="store_true",
        default=True,
        dest="scan_python",
        help="Include AST hard-cap slop findings from Python source files as blocking findings (default: enabled).",
    )
    parser.add_argument(
        "--no-scan-python",
        action="store_false",
        dest="scan_python",
        help="Skip AST hard-cap and TDD theater scans on Python source files (recorded in skipped_checks).",
    )
    parser.add_argument(
        "--tdd-slop-guard",
        action="store_true",
        help="Run the fail-closed AST TDD_SLOP_GUARD scanner on test files.",
    )
    parser.add_argument(
        "--cellular-taste",
        action="store_true",
        help="Run the advisory Amdahl / Cellular-Taste PR Physics Check vs --diff-base.",
    )
    parser.add_argument(
        "--consequential-gate",
        "--legible-net",
        action="store_true",
        dest="consequential_gate",
        help="Run the 13-cell THE_LEGIBLE_NET consequential gate (act | escalate | hold).",
    )
    parser.add_argument(
        "--with-anti-theater",
        action="store_true",
        dest="with_anti_theater",
        help="Include anti_theater_guard findings in --consequential-gate.",
    )
    parser.add_argument(
        "--diff-base",
        default=None,
        metavar="REF",
        help="For --tdd-slop-guard or --cellular-taste, compare added/modified lines vs git REF...HEAD.",
    )
    parser.add_argument(
        "--baseline",
        default=None,
        metavar="PATH",
        help="For --tdd-slop-guard, JSON file of suppressed fingerprints.",
    )
    parser.add_argument(
        "--target",
        nargs="+",
        dest="targets",
        default=None,
        metavar="PATH",
        help="Optional explicit file or directory path(s) to scan.",
    )
    return parser


def _run_consequential_gate_cli(args: argparse.Namespace) -> dict[str, object]:
    if args.with_anti_theater:
        return run_pre_pr_quality_gate(
            args.repo,
            diff_base=args.diff_base,
            target_paths=args.targets,
            strict=args.strict,
        )
    return _facade_attr("run_auditor_cells_gate", run_auditor_cells_gate)(
        args.repo,
        diff_base=args.diff_base,
        target_paths=args.targets,
        strict=args.strict,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = _facade_attr("_build_parser", _build_parser)()
    args = parser.parse_args(argv)
    if args.consequential_gate:
        result = _run_consequential_gate_cli(args)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            decision_upper = str(result.get("decision", "hold")).upper()
            counts = result.get("counts", {})
            reasons = ", ".join(str(r) for r in result.get("reasons", ()))
            print(
                f"[consequential_gate] {decision_upper} | "
                f"blocking={counts.get('blocking_p0_p1', 0)} "
                f"anti_spoon={counts.get('anti_spoon_ast', 0)} "
                f"tdd_slop={counts.get('tdd_slop', 0)} "
                f"advisory_p2={counts.get('advisory_p2', 0)} | "
                f"reasons={reasons}"
            )
        decision = str(result.get("decision", "hold"))
        if decision == "act":
            return 0
        if decision == "escalate":
            return 1 if args.strict else 0
        return 1
    if args.tdd_slop_guard:
        result = _facade_attr("scan_tdd_slop_guard", scan_tdd_slop_guard)(
            args.repo,
            target_paths=args.targets,
            diff_base=args.diff_base,
            baseline_path=args.baseline,
            strict=True if args.strict else True,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            status = "PASS" if result["passed"] else "FAIL"
            summary = result["summary"]
            print(
                f"[tdd_slop_guard] {status} | scanned={result['scanned_files']} "
                f"| findings={summary['total_findings']} | parse_errors={len(result['parse_errors'])}"
            )
            if result.get("error"):
                print(f"  ERROR: {result['error']}")
            for item in result["findings"]:
                print(
                    f"  [{item['severity']}] {item['rule']}:{item['kind']} "
                    f"{item['path']}:{item['line']} [{item['fingerprint']}] -> {item['evidence']!r}"
                )
        return int(result["exit_code"])
    if args.cellular_taste or args.diff_base is not None:
        result = _facade_attr("audit_cellular_taste_diff", audit_cellular_taste_diff)(
            args.repo,
            diff_base=args.diff_base or "origin/main",
            target_paths=args.targets,
            strict=args.strict,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            status = "PASS" if result["passed"] else "ERROR"
            summary = result["summary"]
            print(
                f"[cellular_taste] {status} | diff_base={result['diff_base']} "
                f"| findings={summary['total_findings']}"
            )
            if result.get("error"):
                print(f"  ERROR: {result['error']}")
            for item in result["findings"]:
                print(
                    f"  [{item['severity']}] {item['detector']} "
                    f"{item['path']}:{item['line']} -> {item['evidence']}"
                )
        return int(result["exit_code"])
    result = _facade_attr("audit_repo", audit_repo)(
        args.repo,
        pcp_only=args.pcp_only,
        target_paths=args.targets,
        strict=args.strict,
        scan_python=args.scan_python,
        diff_base=None,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        status = "PASS" if result["passed"] else "FAIL"
        summary = result["summary"]
        print(
            f"[anti_sandbag_auditor] {status} | findings={summary['total_findings']} "
            f"| P0={summary['by_severity'].get('P0', 0)} "
            f"P1={summary['by_severity'].get('P1', 0)} "
            f"P2={summary['by_severity'].get('P2', 0)} "
            f"| topology_unlimited={result['topology_unlimited']}"
        )
        pcp = result.get("pcp_contracts")
        if pcp:
            print(
                f"  PCP contracts: {'PASS' if pcp['passed'] else 'FAIL'} "
                f"(checked={len(pcp['checked_files'])}, "
                f"missing_files={len(pcp['missing_files'])}, "
                f"missing_invariants={len(pcp['missing_invariants'])})"
            )
            for mf in pcp["missing_files"]:
                print(f"    MISSING FILE: {mf}")
            for inv in pcp["missing_invariants"]:
                print(f"    MISSING INVARIANT: {inv['file']} :: {inv['invariant']}")
        ct = result.get("cellular_taste")
        if ct:
            if not ct.get("checked"):
                print(f"  Cellular taste: SKIPPED ({ct.get('skipped_reason', 'not checked')})")
            else:
                ct_total = ct.get("summary", {}).get("total_findings", 0)
                print(f"  Cellular taste: ADVISORY ({ct_total} findings)")
        for item in result["findings"]:
            print(
                f"  [{item['severity']}] {item['detector']} "
                f"{item['path']}:{item['line']} -> {item['evidence']!r}"
            )
    return 0 if result["passed"] else 1
