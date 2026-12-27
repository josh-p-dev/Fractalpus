"""Cellular CLI command: ``fractalpus jev-craft`` (Jev 1.16.0 LTSafe craft advisor)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.jev_cells.craft_advisor import (
    design_jev_pack,
    estimate_jev116_cost_breakdown,
    lint_jev_pack,
    permute_choice_options,
    recommend_jev_pattern,
)

_UNIFIED_HELP = """\
usage: fractalpus jev-craft <subcommand> [options]

Jev 1.16.0 LTSafe craft advisor: lint packs, permute Choice options,
recommend canonical patterns, design starter packs, and estimate costs.

subcommands:
  lint      Lint a Jev pack JSON for jaggedness failure modes.
  permute   Generate cyclic Choice option permutations to eliminate order bias.
  design    Design a Jev 1.16.0 starter pack (OpenRouter optional; deterministic fallback).
  patterns  Recommend canonical Jev 1.16.0 patterns for a task.
  cost      Estimate honest Jev 1.16.0 input cost ($0.021 promo vs $0.042 std).

Run `fractalpus jev-craft <subcommand> --help` for subcommand options.
"""


def _read_text_input(input_arg: str | None) -> str:
    if input_arg is None or input_arg == "-":
        return sys.stdin.read()
    return Path(input_arg).read_text(encoding="utf-8")


def _read_json_input(input_arg: str | None) -> Any:
    raw = _read_text_input(input_arg).strip()
    if not raw:
        raise ValueError("Expected non-empty JSON input.")
    return json.loads(raw)


def _emit(payload: Any, *, as_json: bool, summary: str) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(summary)


def _cmd_lint(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus jev-craft lint",
        description="Lint a Jev pack JSON for jaggedness failure modes.",
    )
    parser.add_argument("--input", default="-", help="Path to pack JSON or '-' for stdin.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    args = parser.parse_args(argv)

    pack = _read_json_input(args.input)
    if not isinstance(pack, dict):
        raise ValueError("Pack JSON must be an object.")
    report = lint_jev_pack(pack)
    summary = (
        f"jev-craft lint: ok={report['ok']} "
        f"(errors={report['error_count']}, warnings={report['warning_count']}, "
        f"advisories={report['advisory_count']})"
    )
    _emit(report, as_json=args.as_json, summary=summary)
    return 0 if report["error_count"] == 0 else 1


def _cmd_permute(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus jev-craft permute",
        description="Generate cyclic Choice option permutations.",
    )
    parser.add_argument("--input", default="-", help="Path to Choice question JSON or '-' for stdin.")
    parser.add_argument("--shifts", default=None, help="Optional comma-separated shift indices (e.g. 0,1,2).")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    args = parser.parse_args(argv)

    question = _read_json_input(args.input)
    if not isinstance(question, dict):
        raise ValueError("Choice question JSON must be an object.")
    shifts = (
        [int(s.strip()) for s in args.shifts.split(",") if s.strip()]
        if args.shifts
        else None
    )
    variants = permute_choice_options(question, shifts=shifts)
    payload = {"count": len(variants), "variants": variants}
    summary = f"jev-craft permute: generated {len(variants)} cyclic variants."
    _emit(payload, as_json=args.as_json, summary=summary)
    return 0


def _cmd_design(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus jev-craft design",
        description="Design a Jev 1.16.0 starter pack.",
    )
    parser.add_argument("--prompt", default=None, help="Task prompt string.")
    parser.add_argument("--input", default=None, help="Path to prompt text file or '-' for stdin.")
    parser.add_argument(
        "--no-openrouter",
        action="store_true",
        help="Skip OpenRouter and use deterministic starter template.",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    args = parser.parse_args(argv)

    prompt = args.prompt if args.prompt is not None else _read_text_input(args.input or "-")
    result = design_jev_pack(prompt, use_openrouter=not args.no_openrouter)
    summary = (
        f"jev-craft design: source={result['source']} "
        f"pattern={result['recommended_pattern']} lint_ok={result['lint']['ok']}"
    )
    _emit(result, as_json=args.as_json, summary=summary)
    return 0


def _cmd_patterns(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus jev-craft patterns",
        description="Recommend canonical Jev 1.16.0 patterns for a task.",
    )
    parser.add_argument("--task", default="", help="Task description to match against patterns.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    args = parser.parse_args(argv)

    result = recommend_jev_pattern(args.task)
    top = result["recommended"]
    summary = f"jev-craft patterns: top={top['id']} ({top['title']}) — {top['summary']}"
    _emit(result, as_json=args.as_json, summary=summary)
    return 0


def _cmd_cost(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus jev-craft cost",
        description="Estimate Jev 1.16.0 input cost.",
    )
    parser.add_argument("--input-tokens", type=int, required=True, help="Number of input tokens.")
    parser.add_argument("--now-utc", default=None, help="Optional ISO-8601 UTC timestamp override.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    args = parser.parse_args(argv)

    breakdown = estimate_jev116_cost_breakdown(args.input_tokens, now_utc=args.now_utc)
    summary = (
        f"jev-craft cost: {breakdown['input_tokens']} tokens @ "
        f"${breakdown['rate_usd_per_1m']}/1M ({breakdown['tier']}) = "
        f"${breakdown['estimated_usd']:.6f} USD (output=$0)"
    )
    _emit(breakdown, as_json=args.as_json, summary=summary)
    return 0


_SUBCOMMAND_HANDLERS = {
    "lint": _cmd_lint,
    "permute": _cmd_permute,
    "design": _cmd_design,
    "patterns": _cmd_patterns,
    "cost": _cmd_cost,
}


def _dispatch_jev_craft(forwarded: list[str]) -> int:
    if not forwarded or forwarded[0] in ("-h", "--help", "help"):
        print(_UNIFIED_HELP, end="")
        return 0
    subcmd = forwarded[0]
    handler = _SUBCOMMAND_HANDLERS.get(subcmd)
    if handler is None:
        print(f"Unknown jev-craft subcommand: {subcmd!r}\n{_UNIFIED_HELP}", end="")
        return 2
    try:
        return int(handler(forwarded[1:]))
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"jev-craft {subcmd} error: {exc}", file=sys.stderr)
        return 2


def cmd_jev_craft(args: argparse.Namespace) -> int:
    return _dispatch_jev_craft(list(getattr(args, "jev_craft_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_jev_craft = subparsers.add_parser(
        "jev-craft",
        add_help=False,
        help="Jev 1.16.0 LTSafe pack linter, Choice permuter, pattern advisor, and cost estimator.",
    )
    p_jev_craft.add_argument("jev_craft_args", nargs=argparse.REMAINDER)
    p_jev_craft.set_defaults(func=cmd_jev_craft)
    return p_jev_craft


COMMAND_SPEC = CommandSpec(
    name="jev-craft",
    help="Jev 1.16.0 LTSafe pack linter, Choice permuter, pattern advisor, and cost estimator.",
    register_parser=register_parser,
    handler=cmd_jev_craft,
    passthrough=True,
    dispatch=_dispatch_jev_craft,
    group="diagnostics",
)
