#!/usr/bin/env python3
"""Deterministic CI and merge velocity telemetry aggregator."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys
from typing import Any

_PASS_SYNONYMS = {"pass", "passed", "success", "succeeded", "ok", "green", "true"}
_FAIL_SYNONYMS = {
    "fail",
    "failed",
    "failure",
    "error",
    "errored",
    "red",
    "false",
    "timed_out",
    "cancelled",
}


def _parse_duration_seconds(value: Any, *, divisor: float = 1.0) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value) / divisor
    except (TypeError, ValueError):
        return None
    if math.isnan(num) or math.isinf(num) or num < 0.0:
        return None
    return num


def _normalize_ci_status(raw: dict[str, Any]) -> str:
    for key in ("ci_status", "conclusion", "status"):
        val = raw.get(key)
        if val is None:
            continue
        if isinstance(val, bool):
            return "pass" if val else "fail"
        token = str(val).strip().lower()
        if token in _PASS_SYNONYMS:
            return "pass"
        if token in _FAIL_SYNONYMS:
            return "fail"
    passed = raw.get("passed")
    if isinstance(passed, bool):
        return "pass" if passed else "fail"
    if passed is not None:
        token = str(passed).strip().lower()
        if token in _PASS_SYNONYMS:
            return "pass"
        if token in _FAIL_SYNONYMS:
            return "fail"
    return "unknown"


def normalize_record(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a raw CI/merge record into canonical fields."""
    if not isinstance(raw, dict):
        raise ValueError(f"Expected dict record, got {type(raw).__name__}")

    if "merged" in raw and raw["merged"] is not None:
        merged = bool(raw["merged"])
    else:
        status_str = str(raw.get("status", "")).strip().lower()
        merged = status_str == "merged" or bool(raw.get("merged_at"))

    ci_status = _normalize_ci_status(raw)

    ci_duration_s: float | None = None
    for key in ("ci_duration_s", "duration_s", "duration_seconds"):
        if key in raw:
            parsed = _parse_duration_seconds(raw[key], divisor=1.0)
            if parsed is not None:
                ci_duration_s = parsed
                break
    if ci_duration_s is None:
        for key in ("ci_duration_ms", "duration_ms"):
            if key in raw:
                parsed = _parse_duration_seconds(raw[key], divisor=1000.0)
                if parsed is not None:
                    ci_duration_s = parsed
                    break

    return {
        "merged": merged,
        "ci_status": ci_status,
        "ci_duration_s": ci_duration_s,
    }


def _parse_text_payload(text: str, *, source: str, is_jsonl: bool) -> list[dict[str, Any]]:
    stripped = text.strip()
    if not stripped:
        return []

    if is_jsonl:
        records: list[dict[str, Any]] = []
        for idx, line in enumerate(text.splitlines(), start=1):
            item = line.strip()
            if not item:
                continue
            try:
                obj = json.loads(item)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSONL in {source}:{idx}: {exc}") from exc
            if not isinstance(obj, dict):
                raise ValueError(f"Expected JSON object in {source}:{idx}")
            records.append(obj)
        return records

    try:
        data = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {source}: {exc}") from exc

    if isinstance(data, list):
        for idx, item in enumerate(data):
            if not isinstance(item, dict):
                raise ValueError(f"Expected dict at index {idx} in {source}")
        return data

    if isinstance(data, dict):
        for key in ("records", "receipts"):
            wrapped = data.get(key)
            if isinstance(wrapped, list):
                for idx, item in enumerate(wrapped):
                    if not isinstance(item, dict):
                        raise ValueError(
                            f"Expected dict in '{key}' at index {idx} in {source}"
                        )
                return wrapped
        return [data]

    raise ValueError(f"Unsupported JSON root type {type(data).__name__} in {source}")


def load_records(paths: list[str]) -> list[dict[str, Any]]:
    """Load raw records from file paths or '-' (stdin)."""
    all_records: list[dict[str, Any]] = []
    for raw_path in paths:
        if raw_path == "-":
            text = sys.stdin.read()
            all_records.extend(_parse_text_payload(text, source="<stdin>", is_jsonl=False))
            continue

        path = Path(raw_path)
        if not path.is_file():
            raise FileNotFoundError(f"Input file not found: {raw_path}")
        text = path.read_text(encoding="utf-8")
        is_jsonl = path.suffix.lower() == ".jsonl"
        all_records.extend(_parse_text_payload(text, source=raw_path, is_jsonl=is_jsonl))
    return all_records


def percentile(values: list[float], p: float) -> float | None:
    """Deterministic linear-interpolation percentile rounded to 3 decimals."""
    if not values:
        return None
    if not (0.0 <= p <= 100.0):
        raise ValueError(f"Percentile p must be in [0, 100], got {p}")
    sorted_vals = sorted(values)
    if len(sorted_vals) == 1:
        return round(float(sorted_vals[0]), 3)
    rank = (p / 100.0) * (len(sorted_vals) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    weight = rank - lo
    interp = sorted_vals[lo] * (1.0 - weight) + sorted_vals[hi] * weight
    return round(float(interp), 3)


def summarize_records(
    records: list[dict[str, Any]],
    *,
    scale_up_pass_rate: float = 0.90,
    scale_down_pass_rate: float = 0.70,
    scale_up_min_merges: int = 5,
    max_p90_s: float = 600.0,
    scale_up_max_p90_s: float = 300.0,
) -> dict[str, Any]:
    """Summarize normalized records and compute a gear_shift recommendation."""
    normalized = [normalize_record(rec) for rec in records]

    total_records = len(normalized)
    merge_count = sum(1 for rec in normalized if rec["merged"])
    pass_count = sum(1 for rec in normalized if rec["ci_status"] == "pass")
    fail_count = sum(1 for rec in normalized if rec["ci_status"] == "fail")
    unknown_count = sum(1 for rec in normalized if rec["ci_status"] == "unknown")

    known_count = pass_count + fail_count
    if known_count > 0:
        pass_rate = round(pass_count / known_count, 4)
        fail_rate = round(fail_count / known_count, 4)
    else:
        pass_rate = 0.0
        fail_rate = 0.0

    durations = [
        rec["ci_duration_s"]
        for rec in normalized
        if rec["ci_duration_s"] is not None
    ]
    ci_duration_median_s = percentile(durations, 50.0)
    ci_duration_p90_s = percentile(durations, 90.0)

    if (known_count > 0 and pass_rate < scale_down_pass_rate) or (
        ci_duration_p90_s is not None and ci_duration_p90_s > max_p90_s
    ):
        gear_shift = "scale_down"
    elif (
        merge_count >= scale_up_min_merges
        and pass_rate >= scale_up_pass_rate
        and (ci_duration_p90_s is None or ci_duration_p90_s <= scale_up_max_p90_s)
    ):
        gear_shift = "scale_up"
    else:
        gear_shift = "hold"

    return {
        "total_records": total_records,
        "merge_count": merge_count,
        "pass_count": pass_count,
        "fail_count": fail_count,
        "unknown_count": unknown_count,
        "pass_rate": pass_rate,
        "fail_rate": fail_rate,
        "ci_duration_median_s": ci_duration_median_s,
        "ci_duration_p90_s": ci_duration_p90_s,
        "gear_shift": gear_shift,
    }


def format_text(summary: dict[str, Any]) -> str:
    """Format a velocity summary as a concise markdown table."""
    def _fmt(val: Any) -> str:
        return "n/a" if val is None else str(val)

    rows = [
        ("total_records", _fmt(summary.get("total_records"))),
        ("merge_count", _fmt(summary.get("merge_count"))),
        ("pass_count", _fmt(summary.get("pass_count"))),
        ("fail_count", _fmt(summary.get("fail_count"))),
        ("unknown_count", _fmt(summary.get("unknown_count"))),
        ("pass_rate", _fmt(summary.get("pass_rate"))),
        ("fail_rate", _fmt(summary.get("fail_rate"))),
        ("ci_duration_median_s", _fmt(summary.get("ci_duration_median_s"))),
        ("ci_duration_p90_s", _fmt(summary.get("ci_duration_p90_s"))),
        ("gear_shift", _fmt(summary.get("gear_shift"))),
    ]
    lines = ["| Metric | Value |", "| --- | --- |"]
    for key, val in rows:
        lines.append(f"| {key} | {val} |")
    return "\n".join(lines) + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Aggregate CI/merge velocity telemetry and emit gear_shift guidance."
    )
    parser.add_argument(
        "inputs",
        nargs="*",
        help="Input JSON/JSONL file paths or '-' for stdin.",
    )
    parser.add_argument(
        "--input",
        dest="extra_inputs",
        action="append",
        default=[],
        help="Additional input JSON/JSONL file path or '-' for stdin.",
    )
    parser.add_argument(
        "--format",
        choices=("json", "text"),
        default="json",
        help="Output format (default: json).",
    )
    parser.add_argument(
        "--output",
        help="Optional output file path (defaults to stdout).",
    )
    parser.add_argument(
        "--pretty",
        action="store_true",
        help="Pretty-print JSON output.",
    )
    parser.add_argument(
        "--scale-up-pass-rate",
        type=float,
        default=0.90,
        help="Minimum pass rate required for scale_up (default: 0.90).",
    )
    parser.add_argument(
        "--scale-down-pass-rate",
        type=float,
        default=0.70,
        help="Pass rate threshold below which scale_down triggers (default: 0.70).",
    )
    parser.add_argument(
        "--scale-up-min-merges",
        type=int,
        default=5,
        help="Minimum merge count required for scale_up (default: 5).",
    )
    parser.add_argument(
        "--max-p90-s",
        type=float,
        default=600.0,
        help="Maximum CI p90 duration (s) before scale_down triggers (default: 600.0).",
    )
    parser.add_argument(
        "--scale-up-max-p90-s",
        "--scale-up-max-p90_s",
        dest="scale_up_max_p90_s",
        type=float,
        default=300.0,
        help="Maximum CI p90 duration (s) allowed for scale_up (default: 300.0).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    paths = [*args.inputs, *args.extra_inputs]
    if not paths:
        print("Error: at least one input path or '-' is required.", file=sys.stderr)
        return 2

    try:
        raw_records = load_records(paths)
        summary = summarize_records(
            raw_records,
            scale_up_pass_rate=args.scale_up_pass_rate,
            scale_down_pass_rate=args.scale_down_pass_rate,
            scale_up_min_merges=args.scale_up_min_merges,
            max_p90_s=args.max_p90_s,
            scale_up_max_p90_s=args.scale_up_max_p90_s,
        )
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.format == "text":
        rendered = format_text(summary)
    else:
        indent = 2 if args.pretty else None
        rendered = json.dumps(summary, indent=indent) + "\n"

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
