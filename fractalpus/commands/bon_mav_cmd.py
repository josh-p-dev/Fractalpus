"""Cellular CLI command: ``fractalpus bon-mav`` (Aspect-Decomposed BoN-MAV PR verifier)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

from fractalpus.bon_mav.verifier import list_aspects, verify_diff
from fractalpus.commands import CommandSpec


def _load_diff_text(args: argparse.Namespace) -> str:
    diff_file = getattr(args, "diff_file", None)
    if diff_file:
        path = Path(diff_file)
        if not path.is_file():
            raise FileNotFoundError(f"Diff file not found: {path}")
        return path.read_text(encoding="utf-8", errors="replace")

    base_ref = getattr(args, "base", "origin/main") or "origin/main"
    proc = subprocess.run(
        ["git", "diff", base_ref],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git diff {base_ref} failed: {proc.stderr.strip()}")
    return proc.stdout


def cmd_bon_mav(args: argparse.Namespace) -> int:
    sub = getattr(args, "bon_mav_subcommand", None) or "verify"
    if sub == "aspects":
        aspects = list(list_aspects())
        if getattr(args, "json_out", False):
            print(json.dumps({"aspects": aspects}, indent=2))
        else:
            for name in aspects:
                print(name)
        return 0

    try:
        diff_text = _load_diff_text(args)
    except Exception as exc:
        print(f"bon-mav error: {exc}", file=sys.stderr)
        return 2

    raw_aspects = getattr(args, "aspects", None)
    selected = (
        [a.strip() for a in raw_aspects.split(",") if a.strip()]
        if raw_aspects
        else None
    )
    report = verify_diff(
        diff_text,
        aspects=selected,
        use_jev=not getattr(args, "no_jev", False),
        best_of_n=int(getattr(args, "best_of_n", 1) or 1),
    )

    if getattr(args, "json_out", False):
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(
            f"BoN-MAV outcome={report.outcome} approved={report.approved} "
            f"tokens={report.total_tokens}/{report.monolithic_baseline_tokens} "
            f"({report.token_cost_ratio:.1%})"
        )
        for v in report.verdicts:
            status = "PASS" if v.passed else ("VETO" if v.hard_veto else "FAIL")
            print(f"  [{status}] {v.aspect}: score={v.score:.2f} findings={len(v.findings)} backend={v.backend}")
            for f in v.findings:
                loc = f"{f.file_path}:{f.line_number}" if f.line_number else f.file_path
                print(f"    - {f.rule_id} ({f.severity}) {loc}: {f.message}")

    return 0 if report.approved else 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "bon-mav",
        help="Aspect-decomposed BoN-MAV weak-to-strong PR verification engine.",
    )
    sub = p.add_subparsers(dest="bon_mav_subcommand")

    p_verify = sub.add_parser("verify", help="Verify a PR diff across orthogonal aspects.")
    p_verify.add_argument("--diff-file", default=None, help="Path to unified diff file.")
    p_verify.add_argument("--base", default="origin/main", help="Git base ref when --diff-file is omitted.")
    p_verify.add_argument("--aspects", default=None, help="Comma-separated aspect subset.")
    p_verify.add_argument("--best-of-n", type=int, default=1, help="Number of BoN passes per aspect.")
    p_verify.add_argument("--no-jev", action="store_true", help="Disable optional hosted Jev refinement.")
    p_verify.add_argument("--json", dest="json_out", action="store_true", help="Emit structured JSON report.")
    p_verify.set_defaults(func=cmd_bon_mav)

    p_aspects = sub.add_parser("aspects", help="List registered orthogonal aspect verifiers.")
    p_aspects.add_argument("--json", dest="json_out", action="store_true", help="Emit JSON.")
    p_aspects.set_defaults(func=cmd_bon_mav)

    p.set_defaults(func=cmd_bon_mav)
    return p


COMMAND_SPEC = CommandSpec(
    name="bon-mav",
    help="Aspect-decomposed BoN-MAV weak-to-strong PR verification engine.",
    register_parser=register_parser,
    handler=cmd_bon_mav,
    group="verification",
)
