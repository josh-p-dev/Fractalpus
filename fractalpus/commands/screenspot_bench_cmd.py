"""Cellular CLI command: ``fractalpus screenspot-bench``."""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError
from fractalpus.ghost_hands.screenspot_grounding_bench import (
    DEFAULT_ALPHA,
    DEFAULT_SUITES,
    ORGAN_ID,
    compare_grounding_runs,
    run_dpi_matrix,
    run_screenspot_bench,
)

_UNIFIED_HELP = """\
usage: fractalpus screenspot-bench <subcommand> [options]

Run synthetic ScreenSpot-style GUI grounding benchmarks, HiDPI DPI-matrix
checks, and anytime-valid e-value regression comparisons across grounding runs.

subcommands:
  run         Run a grounding benchmark suite (exit 0 ok, 1 fail, 2 error/privacy).
  compare     Compare baseline and candidate JSON reports via e-value test
              (exit 0 pass/inconclusive, 1 regress, 2 error).
  dpi-matrix  Verify HiDPI coordinate round-trips and accuracy spread
              (exit 0 ok, 1 fail, 2 error).

Run `fractalpus screenspot-bench <subcommand> --help` for subcommand options.
"""

_COMMAND_HELP = (
    "Run synthetic ScreenSpot-style GUI grounding benchmarks and e-value comparisons."
)

_SUITE_CHOICES = tuple(DEFAULT_SUITES) if DEFAULT_SUITES else (
    "default",
    "compact",
    "small-targets",
    "dpi-matrix",
)


class _ScreenSpotBenchArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass whose ``.error()`` exits cleanly with code 2."""

    def error(self, message: str) -> Any:  # type: ignore[override]
        usage = self.format_usage()
        sys.stderr.write(f"{usage}{self.prog}: error: {message}\n")
        raise SystemExit(2)


def _emit_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _parse_csv(raw: str | None) -> tuple[str, ...] | None:
    if raw is None:
        return None
    items = tuple(part.strip() for part in str(raw).split(",") if part.strip())
    return items if items else None


def _validate_positive_int(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value!r}.")
    return int(value)


def _validate_open_unit_float(name: str, value: float) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or not (0.0 < value < 1.0):
        raise ValueError(f"{name} must be a finite float strictly between 0 and 1, got {value!r}.")
    return float(value)


def _ensure_decision_envelope(
    payload: dict[str, Any],
    *,
    action: str,
    effective: bool,
    before: str,
    after: str,
    receipt_id: str,
) -> dict[str, Any]:
    out = dict(payload)
    if "decision_contract" not in out or not isinstance(out.get("decision_contract"), dict):
        out["decision_contract"] = {
            "schema_version": "DecisionContractV1",
            "producer_id": ORGAN_ID,
            "identified_consumer": "cli.screenspot_bench",
            "activation_mechanism": f"screenspot_bench_cmd.{action}",
            "default_on": True,
        }
    if "decision_effect" not in out or not isinstance(out.get("decision_effect"), dict):
        out["decision_effect"] = {
            "schema_version": "DecisionEffectV1",
            "producer_id": ORGAN_ID,
            "claimed_state": "EFFECTIVE" if effective else "INVOKED",
            "provenance": "live_execution",
            "crash_count": 0,
            "behavioral_delta": {
                "changed": bool(effective),
                "before": str(before),
                "after": str(after),
                "receipt_id": str(receipt_id),
            },
        }
    return out


def _load_json_report(path_arg: str, label: str) -> dict[str, Any]:
    path = Path(path_arg)
    if not path.is_file():
        raise FileNotFoundError(f"{label} report file not found: {path_arg}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{label} report must decode to a JSON object: {path_arg}")
    return data


def _format_run_summary(payload: dict[str, Any]) -> str:
    ok = bool(payload.get("ok", False))
    suite = payload.get("suite", "")
    total = payload.get("tasks_total", 0)
    acc = float(payload.get("acc_at_box", 0.0))
    small_recall = float(payload.get("small_target_recall", 0.0))
    red_pass = payload.get("redaction_checks_passed", 0)
    red_total = payload.get("redaction_checks_total", 0)
    return (
        f"screenspot-bench run: suite={suite} ok={ok} tasks={total} "
        f"acc_at_box={acc:.4f} small_target_recall={small_recall:.4f} "
        f"redaction={red_pass}/{red_total}"
    )


def _format_compare_summary(payload: dict[str, Any]) -> str:
    decision = payload.get("decision", "unknown")
    e_value = float(payload.get("e_value", 0.0))
    alpha = float(payload.get("alpha", DEFAULT_ALPHA))
    paired = int(payload.get("paired_tasks", 0))
    acc_delta = float(payload.get("acc_delta", 0.0))
    small_delta = float(payload.get("small_target_delta", 0.0))
    lat_delta = float(payload.get("latency_p95_delta_ms", 0.0))
    return (
        f"screenspot-bench compare: decision={decision} paired={paired} "
        f"e_value={e_value:.4f} threshold={1.0 / alpha:.4f} "
        f"acc_delta={acc_delta:+.4f} small_target_delta={small_delta:+.4f} "
        f"latency_p95_delta_ms={lat_delta:+.2f}"
    )


def _format_dpi_matrix_summary(payload: dict[str, Any]) -> str:
    ok = bool(payload.get("ok", False))
    bounded = bool(payload.get("round_trip_all_bounded", False))
    spread = float(payload.get("acc_at_box_spread", 0.0))
    scales = payload.get("scales") or []
    return (
        f"screenspot-bench dpi-matrix: ok={ok} scales={len(scales)} "
        f"round_trip_all_bounded={bounded} acc_at_box_spread={spread:.4f}"
    )


def _cmd_run(argv: list[str]) -> int:
    parser = _ScreenSpotBenchArgumentParser(
        prog="fractalpus screenspot-bench run",
        description="Run a synthetic ScreenSpot-style GUI grounding benchmark suite.",
    )
    parser.add_argument(
        "--suite",
        default="default",
        choices=_SUITE_CHOICES,
        help="Benchmark suite preset (default: default).",
    )
    parser.add_argument(
        "--resolutions",
        default=None,
        help="Comma-separated resolution presets (e.g. 1080p,1440p,4K_150,4K_200).",
    )
    parser.add_argument(
        "--categories",
        default=None,
        help="Comma-separated task categories (e.g. ide,cad,browser,dialog).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=2086,
        help="Deterministic PRNG seed for synthetic suite generation (default: 2086).",
    )
    parser.add_argument(
        "--out-dir",
        default=None,
        help="Optional private output directory outside all git repos/worktrees.",
    )
    parser.add_argument(
        "--max-raster-width",
        type=int,
        default=480,
        help="Maximum synthetic raster width in pixels (default: 480).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit JSON output with DecisionContractV1 and DecisionEffectV1.",
    )

    if argv and argv[0] in ("help", "-h", "--help"):
        parser.print_help()
        return 0
    args = parser.parse_args(argv)

    max_raster_width = _validate_positive_int("--max-raster-width", args.max_raster_width)
    resolutions = _parse_csv(args.resolutions)
    categories = _parse_csv(args.categories)

    try:
        report = run_screenspot_bench(
            suite=args.suite,
            resolutions=resolutions,
            categories=categories,
            seed=args.seed,
            out_dir=args.out_dir,
            max_raster_width=max_raster_width,
        )
    except PrivatePathViolationError as exc:
        print(f"screenspot-bench run privacy violation: {exc}", file=sys.stderr)
        return 2

    raw_payload = report.to_dict() if hasattr(report, "to_dict") else dict(report)
    ok = bool(getattr(report, "ok", raw_payload.get("ok", False)))
    receipt_id = str(raw_payload.get("report_sha256", f"run:{args.suite}:{args.seed}"))[:16]
    payload = _ensure_decision_envelope(
        raw_payload,
        action="run",
        effective=ok,
        before=f"suite:{args.suite}:seed={args.seed}",
        after=f"ok={ok}",
        receipt_id=receipt_id,
    )

    if args.as_json:
        _emit_json(payload)
    else:
        print(_format_run_summary(payload))
    return 0 if ok else 1


def _cmd_compare(argv: list[str]) -> int:
    parser = _ScreenSpotBenchArgumentParser(
        prog="fractalpus screenspot-bench compare",
        description="Compare baseline and candidate benchmark JSON reports via e-value test.",
    )
    parser.add_argument(
        "--baseline",
        required=True,
        help="Path to baseline JSON report file.",
    )
    parser.add_argument(
        "--candidate",
        required=True,
        help="Path to candidate JSON report file.",
    )
    parser.add_argument(
        "--alpha",
        type=float,
        default=DEFAULT_ALPHA,
        help=f"Significance level alpha in (0, 1) (default: {DEFAULT_ALPHA}).",
    )
    parser.add_argument(
        "--bet-lambda",
        type=float,
        default=0.5,
        help="Betting parameter lambda in (0, 1) for e-value accumulation (default: 0.5).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit JSON output with DecisionContractV1 and DecisionEffectV1.",
    )

    if argv and argv[0] in ("help", "-h", "--help"):
        parser.print_help()
        return 0
    args = parser.parse_args(argv)

    alpha = _validate_open_unit_float("--alpha", args.alpha)
    bet_lambda = _validate_open_unit_float("--bet-lambda", args.bet_lambda)

    baseline = _load_json_report(args.baseline, "Baseline")
    candidate = _load_json_report(args.candidate, "Candidate")

    comparison = compare_grounding_runs(
        baseline,
        candidate,
        alpha=alpha,
        bet_lambda=bet_lambda,
    )
    raw_payload = comparison.to_dict() if hasattr(comparison, "to_dict") else dict(comparison)
    decision = str(getattr(comparison, "decision", raw_payload.get("decision", ""))).lower()
    base_sha = str(raw_payload.get("baseline_report_sha256", ""))[:8]
    cand_sha = str(raw_payload.get("candidate_report_sha256", ""))[:8]
    receipt_id = (
        f"compare:{base_sha}:{cand_sha}"
        if base_sha or cand_sha
        else f"compare:{decision}:{alpha}"
    )
    payload = _ensure_decision_envelope(
        raw_payload,
        action="compare",
        effective=decision in ("pass", "inconclusive", "regress"),
        before="baseline_vs_candidate",
        after=f"decision={decision}",
        receipt_id=receipt_id,
    )

    if args.as_json:
        _emit_json(payload)
    else:
        print(_format_compare_summary(payload))

    if decision in ("pass", "inconclusive"):
        return 0
    if decision == "regress":
        return 1
    return 2


def _cmd_dpi_matrix(argv: list[str]) -> int:
    parser = _ScreenSpotBenchArgumentParser(
        prog="fractalpus screenspot-bench dpi-matrix",
        description="Run HiDPI coordinate round-trip and accuracy-spread matrix.",
    )
    parser.add_argument(
        "--scales",
        default="1080p,1440p,4K_150,4K_200",
        help="Comma-separated resolution presets or float scale strings.",
    )
    parser.add_argument(
        "--categories",
        default=None,
        help="Comma-separated task categories (optional).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=2086,
        help="Deterministic PRNG seed (default: 2086).",
    )
    parser.add_argument(
        "--max-raster-width",
        type=int,
        default=480,
        help="Maximum synthetic raster width in pixels (default: 480).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit JSON output with DecisionContractV1 and DecisionEffectV1.",
    )

    if argv and argv[0] in ("help", "-h", "--help"):
        parser.print_help()
        return 0
    args = parser.parse_args(argv)

    max_raster_width = _validate_positive_int("--max-raster-width", args.max_raster_width)
    scales = _parse_csv(args.scales)
    categories = _parse_csv(args.categories)

    result = run_dpi_matrix(
        scales=scales,
        categories=categories,
        seed=args.seed,
        max_raster_width=max_raster_width,
    )
    raw_payload = result.to_dict() if hasattr(result, "to_dict") else dict(result)
    ok = bool(getattr(result, "ok", raw_payload.get("ok", False)))
    receipt_id = str(raw_payload.get("report_sha256", f"dpi-matrix:{args.seed}"))[:16]
    payload = _ensure_decision_envelope(
        raw_payload,
        action="dpi-matrix",
        effective=ok,
        before=f"scales={args.scales}",
        after=f"ok={ok}",
        receipt_id=receipt_id,
    )

    if args.as_json:
        _emit_json(payload)
    else:
        print(_format_dpi_matrix_summary(payload))
    return 0 if ok else 1


_SUBCOMMAND_HANDLERS = {
    "run": _cmd_run,
    "compare": _cmd_compare,
    "dpi-matrix": _cmd_dpi_matrix,
}


def _dispatch_screenspot_bench(forwarded: list[str]) -> int:
    if not forwarded or forwarded[0] in ("-h", "--help", "help"):
        print(_UNIFIED_HELP, end="")
        return 0
    subcmd = forwarded[0]
    handler = _SUBCOMMAND_HANDLERS.get(subcmd)
    if handler is None:
        print(f"Unknown screenspot-bench subcommand: {subcmd!r}", file=sys.stderr)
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
    except PrivatePathViolationError as exc:
        print(f"screenspot-bench {subcmd} privacy violation: {exc}", file=sys.stderr)
        return 2
    except (ValueError, OSError, json.JSONDecodeError, TypeError, AttributeError) as exc:
        print(f"screenspot-bench {subcmd} error: {exc}", file=sys.stderr)
        return 2


def cmd_screenspot_bench(args: argparse.Namespace) -> int:
    return _dispatch_screenspot_bench(list(getattr(args, "screenspot_bench_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_cmd = subparsers.add_parser(
        "screenspot-bench",
        add_help=False,
        help=_COMMAND_HELP,
    )
    p_cmd.add_argument("screenspot_bench_args", nargs=argparse.REMAINDER)
    p_cmd.set_defaults(func=cmd_screenspot_bench)
    return p_cmd


COMMAND_SPEC = CommandSpec(
    name="screenspot-bench",
    help=_COMMAND_HELP,
    register_parser=register_parser,
    handler=cmd_screenspot_bench,
    passthrough=True,
    dispatch=_dispatch_screenspot_bench,
    group="ghost_hands",
)
