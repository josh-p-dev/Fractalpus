"""Cellular CLI command: ``fractalpus epistemic-cal``."""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.infra.subprocess_util import headless_subprocess_kwargs
from fractalpus.epistemic_calibration import (
    DEFAULT_PREDICTIONS_PATH,
    DEFAULT_PRIOR_STRENGTH,
    DEFAULT_RUBBER_STAMP_CONF,
    VerifierPrediction,
    load_predictions,
    recalibrate_verifiers,
    score_all_verifiers,
    score_scope_delivery,
)
from fractalpus.epistemic_calibration.dual_blade_scope_scorer import is_valid_unified_diff

_UNIFIED_HELP = """\
usage: fractalpus epistemic-cal <subcommand> [options]

Calibrate verifier predictions (Brier, log-loss, ECE, Platt/Isotonic/Temperature)
and run Dual-Blade scope-narrowing anti-sandbagging audits.

subcommands:
  score-verifiers  Score verifier calibration metrics and quorum weights (exit 0 ok, 2 error).
  recalibrate      Fit Platt/Isotonic/Temperature calibrators per verifier (exit 0 ok, 2 error).
  audit-scope      Audit a unified diff against a brief scope spec (exit 0 act, 1 hold/escalate, 2 error).

Run `fractalpus epistemic-cal <subcommand> --help` for subcommand options.
"""

_COMMAND_HELP = (
    "Calibrate verifier predictions and audit diffs for scope-narrowing."
)


class _EpistemicCalArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass whose ``.error()`` exits cleanly with code 2."""

    def error(self, message: str) -> Any:  # type: ignore[override]
        usage = self.format_usage()
        sys.stderr.write(f"{usage}{self.prog}: error: {message}\n")
        raise SystemExit(2)


def _parse_predictions_text(raw: str) -> tuple[list[VerifierPrediction], list[dict[str, Any]]]:
    """Parse predictions from raw JSON array or JSONL text, quarantining bad entries."""
    stripped = raw.strip()
    if not stripped:
        return [], []

    records: list[VerifierPrediction] = []
    quarantined: list[dict[str, Any]] = []

    if stripped.startswith("["):
        data = json.loads(stripped)
        if not isinstance(data, list):
            raise ValueError("Expected JSON array of prediction objects.")
        for idx, item in enumerate(data, start=1):
            if not isinstance(item, dict):
                quarantined.append({"line": idx, "error": "entry must be a JSON object", "raw": item})
                continue
            try:
                records.append(VerifierPrediction.from_mapping(item))
            except (ValueError, TypeError, KeyError) as exc:
                quarantined.append({"line": idx, "error": str(exc), "raw": item})
        return records, quarantined

    for idx, line in enumerate(raw.splitlines(), start=1):
        text = line.strip()
        if not text:
            continue
        try:
            item = json.loads(text)
            if not isinstance(item, dict):
                raise ValueError("entry must be a JSON object")
            records.append(VerifierPrediction.from_mapping(item))
        except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            quarantined.append({"line": idx, "error": str(exc), "raw": text})
    return records, quarantined


def _load_prediction_records(
    input_arg: str | None,
) -> tuple[list[VerifierPrediction], list[dict[str, Any]]]:
    """Load verifier predictions from ``--input`` (file, ``-`` stdin, or default path)."""
    if input_arg == "-":
        return _parse_predictions_text(sys.stdin.read())
    if input_arg is not None:
        path = Path(input_arg)
        if not path.is_file():
            raise FileNotFoundError(f"Predictions input file not found: {input_arg}")
        return load_predictions(path)
    return load_predictions(DEFAULT_PREDICTIONS_PATH)


def _emit_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _format_score_summary(result: dict[str, Any], quarantined_count: int) -> str:
    lines = [
        f"epistemic-cal score-verifiers: total={result.get('total_records', 0)} "
        f"scored={result.get('scored_records', 0)} quarantined={quarantined_count}"
    ]
    reports = result.get("reports") or {}
    norm_weights = result.get("normalized_weights") or {}
    for vid in sorted(reports):
        rep = reports[vid]
        if hasattr(rep, "to_dict"):
            rep = rep.to_dict()
        lines.append(
            f"  - {vid}: n={rep.get('sample_count', 0)} "
            f"brier={rep.get('brier_score', 0.0):.4f} "
            f"ece={rep.get('ece', 0.0):.4f} "
            f"weight={rep.get('quorum_weight', 0.0):.4f} "
            f"(norm={norm_weights.get(vid, 0.0):.4f})"
        )
    return "\n".join(lines)


def _format_recalibrate_summary(result: dict[str, Any], quarantined_count: int) -> str:
    method = result.get("method", "all")
    lines = [
        f"epistemic-cal recalibrate: method={method} "
        f"total={result.get('total_records', 0)} "
        f"scored={result.get('scored_records', 0)} quarantined={quarantined_count}"
    ]
    norm_weights = result.get("normalized_weights") or {}
    verifiers = result.get("verifiers") or result.get("calibrators") or {}
    if isinstance(verifiers, dict):
        for vid in sorted(verifiers):
            info = verifiers[vid]
            status = info.get("status", "ok") if isinstance(info, dict) else "ok"
            lines.append(
                f"  - {vid}: status={status} norm_weight={norm_weights.get(vid, 0.0):.4f}"
            )
    return "\n".join(lines)


def _format_audit_summary(report: dict[str, Any]) -> str:
    verdict = str(report.get("verdict", "unknown"))
    risk = float(report.get("risk_score", 0.0))
    findings = report.get("findings") or []
    lines = [
        f"epistemic-cal audit-scope: verdict={verdict} risk_score={risk:.4f} findings={len(findings)}"
    ]
    rationale = report.get("rationale")
    if rationale:
        lines.append(f"  rationale: {rationale}")
    for item in findings:
        if isinstance(item, dict):
            fam = item.get("family", "")
            sev = item.get("severity", "")
            msg = item.get("message", "")
            loc = item.get("file_path", "")
            line_no = item.get("line_number", 0)
            where = f" ({loc}:{line_no})" if loc and line_no else (f" ({loc})" if loc else "")
            lines.append(f"  - [{sev}] {fam}: {msg}{where}")
        else:
            lines.append(f"  - {item}")
    return "\n".join(lines)


def _validate_finite_float(
    name: str,
    value: float,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    if isinstance(value, bool) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}.")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value!r}.")
    if max_value is not None and value > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {value!r}.")
    return float(value)


def _run_git_diff(base_ref: str) -> str:
    if not base_ref or base_ref.startswith("-"):
        raise ValueError(f"Invalid --base ref (must not start with '-'): {base_ref!r}")
    proc = subprocess.run(
        ["git", "diff", base_ref, "--"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        **headless_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"exit code {proc.returncode}"
        raise ValueError(f"git diff {base_ref} failed: {detail}")
    return proc.stdout


def _cmd_score_verifiers(argv: list[str]) -> int:
    parser = _EpistemicCalArgumentParser(
        prog="fractalpus epistemic-cal score-verifiers",
        description="Compute verifier Brier score, log-loss, ECE, and quorum weights.",
    )
    parser.add_argument(
        "--input",
        default=None,
        help="Path to JSONL or JSON predictions file, or '-' for stdin.",
    )
    parser.add_argument("--n-bins", type=int, default=10, help="Number of ECE reliability bins.")
    parser.add_argument("--threshold", type=float, default=0.5, help="Classification threshold.")
    parser.add_argument(
        "--prior-strength",
        type=float,
        default=DEFAULT_PRIOR_STRENGTH,
        help="Bayesian shrinkage prior strength.",
    )
    parser.add_argument(
        "--rubber-stamp-conf",
        type=float,
        default=DEFAULT_RUBBER_STAMP_CONF,
        help="Confidence threshold for rubber-stamp pass detection.",
    )
    parser.add_argument("--ops-dir", default=None, help="Optional .ops directory for ledger event.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    if argv and argv[0] in ("help", "-h", "--help"):
        parser.print_help()
        return 0
    args = parser.parse_args(argv)

    threshold = _validate_finite_float("--threshold", args.threshold, min_value=0.0, max_value=1.0)
    prior_strength = _validate_finite_float("--prior-strength", args.prior_strength, min_value=0.0)
    rubber_stamp_conf = _validate_finite_float(
        "--rubber-stamp-conf", args.rubber_stamp_conf, min_value=0.0, max_value=1.0
    )

    records, quarantined = _load_prediction_records(args.input)
    result = score_all_verifiers(
        records,
        n_bins=args.n_bins,
        threshold=threshold,
        prior_strength=prior_strength,
        rubber_stamp_conf=rubber_stamp_conf,
        ops_dir=args.ops_dir,
    )
    payload = dict(result)
    payload["quarantined_count"] = len(quarantined)
    if args.as_json:
        _emit_json(payload)
    else:
        print(_format_score_summary(payload, len(quarantined)))
    return 0


def _cmd_recalibrate(argv: list[str]) -> int:
    parser = _EpistemicCalArgumentParser(
        prog="fractalpus epistemic-cal recalibrate",
        description="Fit Platt, isotonic, or temperature calibrators per verifier.",
    )
    parser.add_argument(
        "--input",
        default=None,
        help="Path to JSONL or JSON predictions file, or '-' for stdin.",
    )
    parser.add_argument(
        "--method",
        choices=("platt", "isotonic", "temperature", "all"),
        default="all",
        help="Calibration method to fit (default: all).",
    )
    parser.add_argument("--n-bins", type=int, default=10, help="Number of ECE reliability bins.")
    parser.add_argument("--threshold", type=float, default=0.5, help="Classification threshold.")
    parser.add_argument(
        "--prior-strength",
        type=float,
        default=DEFAULT_PRIOR_STRENGTH,
        help="Bayesian shrinkage prior strength.",
    )
    parser.add_argument(
        "--rubber-stamp-conf",
        type=float,
        default=DEFAULT_RUBBER_STAMP_CONF,
        help="Confidence threshold for rubber-stamp pass detection.",
    )
    parser.add_argument("--ops-dir", default=None, help="Optional .ops directory for ledger event.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    if argv and argv[0] in ("help", "-h", "--help"):
        parser.print_help()
        return 0
    args = parser.parse_args(argv)

    threshold = _validate_finite_float("--threshold", args.threshold, min_value=0.0, max_value=1.0)
    prior_strength = _validate_finite_float("--prior-strength", args.prior_strength, min_value=0.0)
    rubber_stamp_conf = _validate_finite_float(
        "--rubber-stamp-conf", args.rubber_stamp_conf, min_value=0.0, max_value=1.0
    )

    records, quarantined = _load_prediction_records(args.input)
    result = recalibrate_verifiers(
        records,
        method=args.method,
        n_bins=args.n_bins,
        threshold=threshold,
        prior_strength=prior_strength,
        rubber_stamp_conf=rubber_stamp_conf,
        ops_dir=args.ops_dir,
    )
    payload = dict(result)
    payload["quarantined_count"] = len(quarantined)
    if args.as_json:
        _emit_json(payload)
    else:
        print(_format_recalibrate_summary(payload, len(quarantined)))
    return 0


def _cmd_audit_scope(argv: list[str]) -> int:
    parser = _EpistemicCalArgumentParser(
        prog="fractalpus epistemic-cal audit-scope",
        description=(
            "Run Dual-Blade scope-narrowing anti-sandbagging audit on a unified diff. "
            "Exit codes: 0=act, 1=hold/escalate, 2=usage/input error."
        ),
    )
    brief_group = parser.add_mutually_exclusive_group(required=True)
    brief_group.add_argument("--brief-file", default=None, help="Path to brief text file.")
    brief_group.add_argument("--brief", default=None, help="Inline brief text.")

    diff_group = parser.add_mutually_exclusive_group(required=False)
    diff_group.add_argument("--diff-file", default=None, help="Path to unified diff file.")
    diff_group.add_argument(
        "--base",
        default=None,
        help="Git base ref for `git diff <base>` (default: origin/main).",
    )

    pr_group = parser.add_mutually_exclusive_group(required=False)
    pr_group.add_argument("--pr-summary", default=None, help="Inline PR summary text.")
    pr_group.add_argument("--pr-summary-file", default=None, help="Path to PR summary text file.")

    parser.add_argument(
        "--verifiers-input",
        default=None,
        help="Optional JSONL/JSON verifier outcomes file used to compute quorum weights.",
    )
    parser.add_argument(
        "--verifier-votes-json",
        default=None,
        help="Optional JSON object string mapping verifier_id -> defect risk probability.",
    )
    parser.add_argument(
        "--escalate-threshold",
        type=float,
        default=0.25,
        help="Risk score threshold for escalate verdict (default: 0.25).",
    )
    parser.add_argument(
        "--hold-threshold",
        type=float,
        default=0.60,
        help="Risk score threshold for hold verdict (default: 0.60).",
    )
    parser.add_argument("--ops-dir", default=None, help="Optional .ops directory for ledger event.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    if argv and argv[0] in ("help", "-h", "--help"):
        parser.print_help()
        return 0
    args = parser.parse_args(argv)

    escalate_threshold = _validate_finite_float(
        "--escalate-threshold", args.escalate_threshold, min_value=0.0, max_value=1.0
    )
    hold_threshold = _validate_finite_float(
        "--hold-threshold", args.hold_threshold, min_value=0.0, max_value=1.0
    )
    if escalate_threshold > hold_threshold:
        raise ValueError(
            f"--escalate-threshold ({escalate_threshold}) must be <= --hold-threshold ({hold_threshold})."
        )

    if args.brief_file is not None:
        brief_path = Path(args.brief_file)
        if not brief_path.is_file():
            raise FileNotFoundError(f"Brief file not found: {args.brief_file}")
        brief_text = brief_path.read_text(encoding="utf-8")
    else:
        brief_text = str(args.brief or "")

    if args.diff_file is not None:
        diff_path = Path(args.diff_file)
        if not diff_path.is_file():
            raise FileNotFoundError(f"Diff file not found: {args.diff_file}")
        diff_text = diff_path.read_text(encoding="utf-8")
        if diff_text.strip() and not is_valid_unified_diff(diff_text):
            raise ValueError(f"Invalid unified diff in --diff-file: {args.diff_file}")
    else:
        base_ref = args.base if args.base is not None else "origin/main"
        diff_text = _run_git_diff(base_ref)

    if args.pr_summary_file is not None:
        pr_path = Path(args.pr_summary_file)
        if not pr_path.is_file():
            raise FileNotFoundError(f"PR summary file not found: {args.pr_summary_file}")
        pr_summary = pr_path.read_text(encoding="utf-8")
    else:
        pr_summary = str(args.pr_summary or "")

    verifier_weights: dict[str, float] | None = None
    if args.verifiers_input is not None:
        v_path = Path(args.verifiers_input)
        if not v_path.is_file():
            raise FileNotFoundError(f"Verifiers input file not found: {args.verifiers_input}")
        v_records, _ = load_predictions(v_path)
        scored = score_all_verifiers(v_records)
        raw_weights = scored.get("quorum_weights") or {}
        verifier_weights = {str(k): float(v) for k, v in raw_weights.items()}

    verifier_votes: dict[str, float] | None = None
    if args.verifier_votes_json is not None:
        parsed_votes = json.loads(args.verifier_votes_json)
        if not isinstance(parsed_votes, dict):
            raise ValueError("--verifier-votes-json must decode to a JSON object.")
        verifier_votes = {}
        for k, v in parsed_votes.items():
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ValueError(f"Invalid probability for verifier {k!r}: {v!r}")
            verifier_votes[str(k)] = float(v)

    report = score_scope_delivery(
        brief_text,
        diff_text,
        pr_summary=pr_summary,
        verifier_weights=verifier_weights,
        verifier_votes=verifier_votes,
        escalate_threshold=escalate_threshold,
        hold_threshold=hold_threshold,
        ops_dir=args.ops_dir,
    )
    payload = report.to_dict() if hasattr(report, "to_dict") else dict(report)
    if args.as_json:
        _emit_json(payload)
    else:
        print(_format_audit_summary(payload))

    verdict = str(payload.get("verdict", "")).lower()
    if verdict == "act":
        return 0
    if verdict in ("hold", "escalate"):
        return 1
    return 2


_SUBCOMMAND_HANDLERS = {
    "score-verifiers": _cmd_score_verifiers,
    "recalibrate": _cmd_recalibrate,
    "audit-scope": _cmd_audit_scope,
}


def _dispatch_epistemic_cal(forwarded: list[str]) -> int:
    if not forwarded or forwarded[0] in ("-h", "--help", "help"):
        print(_UNIFIED_HELP, end="")
        return 0
    subcmd = forwarded[0]
    handler = _SUBCOMMAND_HANDLERS.get(subcmd)
    if handler is None:
        print(f"Unknown epistemic-cal subcommand: {subcmd!r}", file=sys.stderr)
        print(_UNIFIED_HELP, end="")
        return 2
    try:
        return int(handler(forwarded[1:]))
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        print(str(exc.code), file=sys.stderr)
        return 2
    except (ValueError, OSError, json.JSONDecodeError, TypeError, AttributeError) as exc:
        print(f"epistemic-cal {subcmd} error: {exc}", file=sys.stderr)
        return 2


def cmd_epistemic_cal(args: argparse.Namespace) -> int:
    return _dispatch_epistemic_cal(list(getattr(args, "epistemic_cal_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_cmd = subparsers.add_parser(
        "epistemic-cal",
        add_help=False,
        help=_COMMAND_HELP,
    )
    p_cmd.add_argument("epistemic_cal_args", nargs=argparse.REMAINDER)
    p_cmd.set_defaults(func=cmd_epistemic_cal)
    return p_cmd


COMMAND_SPEC = CommandSpec(
    name="epistemic-cal",
    help=_COMMAND_HELP,
    register_parser=register_parser,
    handler=cmd_epistemic_cal,
    passthrough=True,
    dispatch=_dispatch_epistemic_cal,
    group="verification",
)
