"""Top-level sweep orchestrator and CLI entry point for Layer 4 Sleep Autophagy."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
from pathlib import Path
import sys
import time
from typing import Any

from fractalpus.effective_work import DEFAULT_MIN_FAIR_EVAL_INVOCATIONS

from ._common import (
    DEFAULT_AUTOPHAGY_TTL_DAYS,
    DEFAULT_AUTOPHAGY_TTL_WAVES,
    SCHEMA_VERSION,
    _atomic_write_text,
    _f,
    _format_utc,
    _sha256_canonical_json,
    _utc_now,
)
from .antibodies import _compute_entropy_score, emit_graveyard_antibodies
from .borax_shelfware import (
    detect_borax_shelfware_organs,
    detect_stagnant_overlays_and_organs,
)
from .cement_tests import detect_cement_tests
from .pr_plan import build_entropy_reaper_pr_plan
from .ssot_drift import scan_ssot_literal_drift


def run_autophagy_sweep(
    repo_root: Path | str = ".",
    *,
    ops_dir: Path | str | None = None,
    max_commits: int = 120,
    churn_threshold: float = 0.5,
    min_commits: int = 3,
    min_literal_files: int = 2,
    entropy_threshold: float = 1.0,
    dry_run: bool = True,
    emit_graveyard: bool = True,
    write_report: bool | None = None,
    report_path: Path | str | None = None,
    propose_pr: bool = False,
    auto_merge_safe: bool = False,
    ttl_days: int = DEFAULT_AUTOPHAGY_TTL_DAYS,
    ttl_waves: int = DEFAULT_AUTOPHAGY_TTL_WAVES,
    max_non_dominating_releases: int = 2,
    min_zero_effective_waves: int = 2,
    min_fair_eval_invocations: int = DEFAULT_MIN_FAIR_EVAL_INVOCATIONS,
) -> dict[str, Any]:
    """Run a full Layer 4 Sleep Autophagy sweep and return a sealed receipt."""
    start = time.perf_counter()
    root = Path(repo_root).resolve()
    resolved_ops = Path(ops_dir) if ops_dir is not None else root / ".ops"
    if write_report is None:
        write_report = (not dry_run) or (report_path is not None)

    cement = _f("detect_cement_tests", detect_cement_tests)(
        root,
        max_commits=max_commits,
        churn_threshold=churn_threshold,
        min_commits=min_commits,
    )
    drift = _f("scan_ssot_literal_drift", scan_ssot_literal_drift)(root, min_files=min_literal_files)
    shelfware_report = _f("detect_borax_shelfware_organs", detect_borax_shelfware_organs)(
        resolved_ops,
        min_zero_effective_waves=min_zero_effective_waves,
        min_fair_eval_invocations=min_fair_eval_invocations,
    )
    stagnant = _f("detect_stagnant_overlays_and_organs", detect_stagnant_overlays_and_organs)(
        resolved_ops,
        max_non_dominating_releases=max_non_dominating_releases,
        min_zero_effective_waves=min_zero_effective_waves,
        min_fair_eval_invocations=min_fair_eval_invocations,
    )
    findings = {
        "cement_tests": cement,
        "ssot_drift": drift,
        "borax_shelfware": shelfware_report,
    }
    entropy_score = _f("_compute_entropy_score", _compute_entropy_score)(
        cement.get("cement_tests") or [],
        drift.get("literal_drifts") or [],
        shelfware_report.get("borax_shelfware_organs") or [],
    )

    if emit_graveyard:
        graveyard = _f("emit_graveyard_antibodies", emit_graveyard_antibodies)(
            resolved_ops,
            findings,
            repo_root=root,
            dry_run=dry_run,
            ttl_days=ttl_days,
            ttl_waves=ttl_waves,
        )
    else:
        graveyard = {
            "graveyard_path": str(resolved_ops / "graveyard.jsonl"),
            "candidates_seen": 0,
            "appended_count": 0,
            "deduped_count": 0,
            "dry_run": bool(dry_run),
            "scar_ids": [],
        }

    pr_plan = _f("build_entropy_reaper_pr_plan", build_entropy_reaper_pr_plan)(
        root,
        findings,
        ops_dir=resolved_ops,
        propose_pr=propose_pr,
        auto_merge_safe=auto_merge_safe,
        dry_run=dry_run,
        entropy_threshold=entropy_threshold,
    )

    wall_clock_ms = round((time.perf_counter() - start) * 1000.0, 2)
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "mode": "dry_run" if dry_run else "apply",
        "evaluated_utc": _f("_format_utc", _format_utc)(_f("_utc_now", _utc_now)()),
        "wall_clock_ms": wall_clock_ms,
        "repo_root": str(root),
        "entropy_score": entropy_score,
        "cement_tests": cement,
        "ssot_drift": drift,
        "borax_shelfware": shelfware_report,
        "stagnant_overlays_and_organs": stagnant,
        "graveyard": graveyard,
        "entropy_reaper_pr": pr_plan,
        "report_written": False,
        "all_gates_ok": bool(pr_plan["immutable_rails_ok"]),
    }

    target_report = (
        Path(report_path)
        if report_path is not None
        else resolved_ops / "consolidation" / "autophagy_report.json"
    )
    if write_report:
        report["report_written"] = True
        receipt_sha = _f("_sha256_canonical_json", _sha256_canonical_json)(report)
        report["receipt_sha256"] = receipt_sha
        _f("_atomic_write_text", _atomic_write_text)(target_report, json.dumps(report, indent=2, sort_keys=True) + "\n")
    else:
        report["receipt_sha256"] = _f("_sha256_canonical_json", _sha256_canonical_json)(report)

    return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autophagy",
        description="Layer 4 Sleep Autophagy: cement-test and SSOT literal drift sweep.",
    )
    parser.add_argument("--repo", "--repo-root", dest="repo_root", default=".")
    parser.add_argument("--ops-dir", dest="ops_dir", default=None)
    parser.add_argument("--max-commits", type=int, default=120)
    parser.add_argument("--churn-threshold", type=float, default=0.5)
    parser.add_argument("--min-commits", type=int, default=3)
    parser.add_argument("--min-literal-files", type=int, default=2)
    parser.add_argument("--entropy-threshold", type=float, default=1.0)
    parser.add_argument("--min-zero-effective-waves", type=int, default=2)
    parser.add_argument(
        "--min-fair-eval-invocations",
        type=int,
        default=DEFAULT_MIN_FAIR_EVAL_INVOCATIONS,
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--dry-run", dest="dry_run", action="store_true", default=True)
    mode_group.add_argument("--apply", dest="dry_run", action="store_false")
    grav_group = parser.add_mutually_exclusive_group()
    grav_group.add_argument(
        "--emit-graveyard", dest="emit_graveyard", action="store_true", default=True
    )
    grav_group.add_argument("--no-graveyard", dest="emit_graveyard", action="store_false")
    parser.add_argument("--write-report", action="store_true", default=False)
    parser.add_argument("--out", dest="report_path", default=None)
    parser.add_argument("--propose-pr", action="store_true", default=False)
    parser.add_argument("--auto-merge-safe", action="store_true", default=False)
    parser.add_argument("--json", action="store_true", default=False)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _f("_build_parser", _build_parser)()
    args = parser.parse_args(argv)
    try:
        write_report: bool | None = True if args.write_report else None
        report = _f("run_autophagy_sweep", run_autophagy_sweep)(
            args.repo_root,
            ops_dir=args.ops_dir,
            max_commits=args.max_commits,
            churn_threshold=args.churn_threshold,
            min_commits=args.min_commits,
            min_literal_files=args.min_literal_files,
            entropy_threshold=args.entropy_threshold,
            dry_run=args.dry_run,
            emit_graveyard=args.emit_graveyard,
            write_report=write_report,
            report_path=args.report_path,
            propose_pr=args.propose_pr,
            auto_merge_safe=args.auto_merge_safe,
            min_zero_effective_waves=args.min_zero_effective_waves,
            min_fair_eval_invocations=args.min_fair_eval_invocations,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"autophagy error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"autophagy mode={report['mode']} "
            f"entropy={report['entropy_score']} "
            f"cement_tests={report['cement_tests']['flagged_count']} "
            f"ssot_drifts={report['ssot_drift']['drift_count']} "
            f"receipt={report['receipt_sha256'][:12]}"
        )
    return 0
