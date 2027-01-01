"""Module entry point for the same anti-theater guard used by CI, wired to THE_LEGIBLE_NET."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import json
from pathlib import Path
import sys
from typing import Any

from ._paths import load_plugin_script
from .auditor_cells.consequential_gate import run_auditor_cells_gate


def run_pre_pr_quality_gate(
    repo_root: Path | str = ".",
    *,
    diff_base: str | None = None,
    target_paths: Sequence[Path | str] | None = None,
    strict: bool = False,
    live_jev: bool = False,
    jev_transport: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run anti_theater_guard + 13-cell consequential gate into a single THE_LEGIBLE_NET verdict."""
    root = Path(repo_root).resolve()
    guard_mod = load_plugin_script("anti_theater_guard")
    scoped_files: list[str] | None = (
        [str(p) for p in target_paths] if target_paths is not None else None
    )
    at_report = (
        guard_mod.scan_repo(root, files=scoped_files)
        if scoped_files is not None
        else guard_mod.scan_repo(root)
    )
    at_findings: list[dict[str, Any]] = list(at_report.get("findings", []))
    if diff_base is not None and hasattr(guard_mod, "scan_diff"):
        diff_report = guard_mod.scan_diff(root, diff_base)
        if diff_report.get("findings"):
            at_findings.extend(diff_report["findings"])

    gate = run_auditor_cells_gate(
        root,
        diff_base=diff_base,
        target_paths=target_paths,
        strict=strict,
        live_jev=live_jev,
        jev_transport=jev_transport,
    )

    at_parse_errors: list[dict[str, Any]] = list(at_report.get("parse_errors", []))
    counts = dict(gate.get("counts", {}))
    counts["anti_theater"] = len(at_findings)
    counts["anti_theater_parse_errors"] = len(at_parse_errors)
    gate["counts"] = counts

    reasons = list(gate.get("reasons", []))
    if at_findings or at_parse_errors:
        gate["decision"] = "hold"
        if "all_checks_clean" in reasons:
            reasons.remove("all_checks_clean")
        if at_findings:
            reasons.append(f"anti_theater={len(at_findings)}")
        if at_parse_errors:
            reasons.append(f"anti_theater_parse_errors={len(at_parse_errors)}")
    gate["reasons"] = reasons
    gate["anti_theater_report"] = at_report
    return gate


def main(argv: Sequence[str] | None = None) -> int:
    eff_argv = list(sys.argv[1:] if argv is None else argv)
    if "--consequential-gate" in eff_argv or "--legible-net" in eff_argv:
        parser = argparse.ArgumentParser(
            prog="python -m fractalpus.anti_theater_guard",
            description="Run anti_theater_guard + 13-cell THE_LEGIBLE_NET consequential gate.",
        )
        parser.add_argument(
            "--consequential-gate",
            "--legible-net",
            action="store_true",
            dest="consequential_gate",
            help="Run the unified pre-PR THE_LEGIBLE_NET consequential gate.",
        )
        parser.add_argument(
            "--repo-root",
            "--repo",
            dest="repo_root",
            default=".",
            help="Repository root path (default: .).",
        )
        parser.add_argument(
            "--diff-base",
            default=None,
            help="Optional git ref for diff-scoped checks.",
        )
        parser.add_argument(
            "--strict",
            action="store_true",
            help="Treat escalate verdicts as non-zero exit.",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            help="Emit JSON output.",
        )
        args = parser.parse_args(eff_argv)
        result = run_pre_pr_quality_gate(
            args.repo_root,
            diff_base=args.diff_base,
            strict=args.strict,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            decision_upper = str(result.get("decision", "hold")).upper()
            counts = result.get("counts", {})
            reasons = ", ".join(str(r) for r in result.get("reasons", ()))
            print(
                f"[consequential_gate] {decision_upper} | "
                f"anti_theater={counts.get('anti_theater', 0)} "
                f"blocking={counts.get('blocking_p0_p1', 0)} "
                f"anti_spoon={counts.get('anti_spoon_ast', 0)} "
                f"tdd_slop={counts.get('tdd_slop', 0)} | "
                f"reasons={reasons}"
            )
        decision = str(result.get("decision", "hold"))
        if decision == "act":
            return 0
        if decision == "escalate":
            return 1 if args.strict else 0
        return 1
    return int(load_plugin_script("anti_theater_guard").main(argv))


if __name__ == "__main__":
    raise SystemExit(main())
