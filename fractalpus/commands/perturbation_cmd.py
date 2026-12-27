"""Cellular CLI command: ``fractalpus perturbation`` (SS-09/10/11 & Scoreboard V2)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.jev_cells.perturbation_scoreboard_v2 import (
    audit_pack_ss09_11,
    audit_repo_ss09_11,
    format_one_line_summary,
    render_scoreboard,
    scrub_sensitive_text,
)

_UNIFIED_HELP = """\
usage: fractalpus perturbation <subcommand> [options]

Audit Jev/S1 packs and repository intelligent gates against SS-09 (polarity flip),
SS-10 (Choice option permutation), SS-11 (non-degenerate 3-outcome & SS-31 credit),
cosmetic pass-throughs, and blind 0.5 cutoffs, and render LegibleNetScoreboardV2.

subcommands:
  audit       Audit a pack JSON or repository gates (exit 0 pass, 1 fail, 2 error).
  scoreboard  Render 1-Page Legible Net Scoreboard (exit 0 rendered, 2 error).

Run `fractalpus perturbation <subcommand> --help` for subcommand options.
"""

_COMMAND_HELP = (
    "Audit SS-09/10/11 perturbation contracts and render LegibleNetScoreboardV2."
)

_SCOREBOARD_SCHEMA = "LegibleNetScoreboardV2"


class _ScrubbingArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that scrubs error output before writing to stderr."""

    def error(self, message: str) -> Any:  # type: ignore[override]
        usage = scrub_sensitive_text(self.format_usage())
        err = scrub_sensitive_text(f"{self.prog}: error: {message}")
        sys.stderr.write(f"{usage}{err}\n")
        raise SystemExit(2)


def _read_json_input(input_arg: str) -> Any:
    if input_arg == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(input_arg).read_text(encoding="utf-8")
    raw = raw.strip()
    if not raw:
        raise ValueError("Expected non-empty JSON input.")
    return json.loads(raw)


def _resolve_source(
    input_arg: str | None,
    repo_arg: str | None,
) -> tuple[str | None, str | None]:
    """Resolve mutually exclusive ``--input`` vs ``--repo`` source selection."""
    if input_arg is not None and repo_arg is not None:
        raise ValueError("Specify at most one of --input or --repo, not both.")
    if input_arg is not None or repo_arg is not None:
        return input_arg, repo_arg
    if not sys.stdin.isatty():
        return "-", None
    return None, "."


def _build_pack_kwargs(
    *,
    prob_drift_tolerance: float | None,
    now_utc: str | None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if prob_drift_tolerance is not None:
        kwargs["prob_drift_tolerance"] = prob_drift_tolerance
    if now_utc is not None:
        kwargs["now_utc"] = now_utc
    return kwargs


def _emit_json(payload: Any) -> None:
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    print(scrub_sensitive_text(text))


def _emit_text(text: str) -> None:
    scrubbed = scrub_sensitive_text(text)
    if scrubbed.endswith("\n"):
        print(scrubbed, end="")
    else:
        print(scrubbed)


def _format_violation(item: Any) -> str:
    if isinstance(item, dict):
        return json.dumps(item, ensure_ascii=False)
    return str(item)


_SCOREBOARD_DICT_FIELDS = (
    "ss09",
    "ss10",
    "ss11",
    "ss31_credit",
    "jaggedness_lint",
    "cost",
    "decision_contract",
    "decision_effect",
)


def _validate_scoreboard_payload(data: dict[str, Any]) -> None:
    """Validate basic structural types of a precomputed LegibleNetScoreboardV2 JSON."""
    if "questions" in data and data["questions"] is not None:
        if not isinstance(data["questions"], list) or not all(
            isinstance(item, dict) for item in data["questions"]
        ):
            raise ValueError(
                f"Malformed {_SCOREBOARD_SCHEMA} payload: 'questions' must be a list of objects."
            )
    if "violations" in data and data["violations"] is not None:
        if not isinstance(data["violations"], list):
            raise ValueError(
                f"Malformed {_SCOREBOARD_SCHEMA} payload: 'violations' must be a list."
            )
    for field in _SCOREBOARD_DICT_FIELDS:
        if field in data and data[field] is not None and not isinstance(data[field], dict):
            raise ValueError(
                f"Malformed {_SCOREBOARD_SCHEMA} payload: '{field}' must be an object."
            )


def _cmd_audit(argv: list[str]) -> int:
    parser = _ScrubbingArgumentParser(
        prog="fractalpus perturbation audit",
        description=(
            "Audit a Jev/S1 pack JSON or repo-wide intelligent gates against SS-09, "
            "SS-10, SS-11, cosmetic pass-throughs, and blind 0.5 cutoffs. "
            "Exit codes: 0=pass, 1=perturbation failure, 2=invalid usage/input."
        ),
    )
    parser.add_argument(
        "--input",
        default=None,
        help="Path to pack JSON or '-' for stdin (defaults to stdin if piped, else --repo .).",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="Path to repository root for repo-wide intelligent gate sweep.",
    )
    parser.add_argument(
        "--prob-drift-tolerance",
        type=float,
        default=None,
        help="Maximum allowed cyclic Choice probability drift for pack audits.",
    )
    parser.add_argument(
        "--now-utc",
        default=None,
        help="Optional ISO-8601 UTC timestamp override for cost pricing.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit pretty-printed JSON report (scrubbed).",
    )
    if argv and argv[0] == "help":
        parser.print_help()
        return 0
    args = parser.parse_args(argv)

    input_arg, repo_arg = _resolve_source(args.input, args.repo)
    if input_arg is not None:
        data = _read_json_input(input_arg)
        if not isinstance(data, dict):
            raise ValueError("Pack JSON must be an object.")
        report = audit_pack_ss09_11(
            data,
            **_build_pack_kwargs(
                prob_drift_tolerance=args.prob_drift_tolerance,
                now_utc=args.now_utc,
            ),
        )
    else:
        assert repo_arg is not None
        report = audit_repo_ss09_11(repo_arg, now_utc=args.now_utc)

    passed = report.get("passed") is True
    if args.as_json:
        _emit_json(report)
    else:
        _emit_text(format_one_line_summary(report))
        if not passed:
            for item in report.get("violations") or []:
                _emit_text(f"  - {_format_violation(item)}")
    return 0 if passed else 1


def _cmd_scoreboard(argv: list[str]) -> int:
    parser = _ScrubbingArgumentParser(
        prog="fractalpus perturbation scoreboard",
        description=(
            "Render the 1-Page Legible Net Scoreboard + 1-line run summary + "
            "DecisionContractV1/DecisionEffectV1 payload. "
            "Exit codes: 0=rendered cleanly, 2=invalid usage/input."
        ),
    )
    parser.add_argument(
        "--input",
        default=None,
        help=(
            "Path to pack JSON or precomputed LegibleNetScoreboardV2 JSON, "
            "or '-' for stdin (defaults to stdin if piped, else --repo .)."
        ),
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="Path to repository root for repo-wide intelligent gate sweep.",
    )
    parser.add_argument(
        "--format",
        dest="fmt",
        choices=("markdown", "text", "json"),
        default="markdown",
        help="Scoreboard output format (default: markdown).",
    )
    parser.add_argument(
        "--prob-drift-tolerance",
        type=float,
        default=None,
        help="Maximum allowed cyclic Choice probability drift for pack audits.",
    )
    parser.add_argument(
        "--now-utc",
        default=None,
        help="Optional ISO-8601 UTC timestamp override for cost pricing.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Force JSON output format (equivalent to --format json).",
    )
    if argv and argv[0] == "help":
        parser.print_help()
        return 0
    args = parser.parse_args(argv)

    input_arg, repo_arg = _resolve_source(args.input, args.repo)
    if input_arg is not None:
        data = _read_json_input(input_arg)
        if not isinstance(data, dict):
            raise ValueError("Input JSON must be an object.")
        if data.get("schema_version") == _SCOREBOARD_SCHEMA:
            _validate_scoreboard_payload(data)
            report = data
        else:
            report = audit_pack_ss09_11(
                data,
                **_build_pack_kwargs(
                    prob_drift_tolerance=args.prob_drift_tolerance,
                    now_utc=args.now_utc,
                ),
            )
    else:
        assert repo_arg is not None
        report = audit_repo_ss09_11(repo_arg, now_utc=args.now_utc)

    fmt = "json" if args.as_json else args.fmt
    try:
        rendered = render_scoreboard(report, fmt=fmt)
    except (ValueError, TypeError, AttributeError, KeyError) as exc:
        raise ValueError(f"Malformed {_SCOREBOARD_SCHEMA} payload: {exc}") from exc
    _emit_text(rendered)
    return 0


_SUBCOMMAND_HANDLERS = {
    "audit": _cmd_audit,
    "scoreboard": _cmd_scoreboard,
}


def _dispatch_perturbation(forwarded: list[str]) -> int:
    if not forwarded or forwarded[0] in ("-h", "--help", "help"):
        print(_UNIFIED_HELP, end="")
        return 0
    subcmd = forwarded[0]
    handler = _SUBCOMMAND_HANDLERS.get(subcmd)
    if handler is None:
        err = scrub_sensitive_text(f"Unknown perturbation subcommand: {subcmd!r}")
        print(err, file=sys.stderr)
        print(_UNIFIED_HELP, end="")
        return 2
    try:
        return int(handler(forwarded[1:]))
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        print(scrub_sensitive_text(str(exc.code)), file=sys.stderr)
        return 2
    except (ValueError, OSError, json.JSONDecodeError, TypeError, AttributeError) as exc:
        err = scrub_sensitive_text(f"perturbation {subcmd} error: {exc}")
        print(err, file=sys.stderr)
        return 2


def cmd_perturbation(args: argparse.Namespace) -> int:
    return _dispatch_perturbation(list(getattr(args, "perturbation_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_perturbation = subparsers.add_parser(
        "perturbation",
        add_help=False,
        help=_COMMAND_HELP,
    )
    p_perturbation.add_argument("perturbation_args", nargs=argparse.REMAINDER)
    p_perturbation.set_defaults(func=cmd_perturbation)
    return p_perturbation


COMMAND_SPEC = CommandSpec(
    name="perturbation",
    help=_COMMAND_HELP,
    register_parser=register_parser,
    handler=cmd_perturbation,
    passthrough=True,
    dispatch=_dispatch_perturbation,
    group="diagnostics",
)
