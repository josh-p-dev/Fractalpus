"""Deterministic latency and visual-diff oracle for Swarm Cockpit snapshots."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Tuple

SCHEMA_VERSION = "1.0"
WRAPPER_KEYS: Tuple[str, ...] = (
    "probes",
    "timings",
    "routes",
    "metrics",
    "samples",
    "snapshots",
)
LATENCY_FIELDS: Tuple[str, ...] = (
    "latency_ms",
    "ms",
    "duration_ms",
    "elapsed_ms",
    "p95_ms",
    "p50_ms",
)
NAME_FIELDS: Tuple[str, ...] = ("name", "probe", "metric", "route", "id")
VISUAL_HASH_FIELDS: Tuple[str, ...] = ("screenshot_sha256", "dom_hash", "svg_hash")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _canonical_json_sha256(obj: Any) -> str:
    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _extract_latency(obj: Dict[str, Any]) -> Optional[float]:
    for key in LATENCY_FIELDS:
        val = obj.get(key)
        if _is_number(val):
            return float(val)
    return None


def _extract_name(obj: Dict[str, Any]) -> Optional[str]:
    for key in NAME_FIELDS:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_hashes(obj: Dict[str, Any]) -> Dict[str, Optional[str]]:
    hashes: Dict[str, Optional[str]] = {}
    for field in VISUAL_HASH_FIELDS:
        val = obj.get(field)
        hashes[field] = str(val) if val is not None else None
    hashes["payload_sha256"] = _canonical_json_sha256(obj)
    return hashes


def load_snapshot(path: Path) -> Any:
    """Load a JSON snapshot from disk."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Failed to read snapshot '{path}': {exc}") from exc
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in snapshot '{path}': {exc}") from exc


def normalize_snapshot(data: Any) -> Dict[str, Dict[str, Any]]:
    """Normalize supported snapshot shapes into a sorted probe mapping.

    Each entry maps probe name -> {"latency_ms": float | None, "hashes": {...}}.
    """
    if isinstance(data, dict):
        for wrapper in WRAPPER_KEYS:
            if wrapper in data and isinstance(data[wrapper], (dict, list)):
                return normalize_snapshot(data[wrapper])

        result: Dict[str, Dict[str, Any]] = {}
        for key in sorted(data.keys(), key=str):
            name = str(key)
            val = data[key]
            if _is_number(val):
                result[name] = {
                    "latency_ms": float(val),
                    "hashes": {
                        "screenshot_sha256": None,
                        "dom_hash": None,
                        "svg_hash": None,
                        "payload_sha256": _canonical_json_sha256(val),
                    },
                }
            elif isinstance(val, dict):
                result[name] = {
                    "latency_ms": _extract_latency(val),
                    "hashes": _extract_hashes(val),
                }
            else:
                raise ValueError(
                    f"Unsupported value type for probe '{name}': {type(val).__name__}"
                )
        return result

    if isinstance(data, list):
        buckets: Dict[str, Dict[str, Any]] = {}
        for idx, item in enumerate(data):
            if not isinstance(item, dict):
                raise ValueError(
                    f"Unsupported list element at index {idx}: {type(item).__name__}"
                )
            name = _extract_name(item)
            if name is None:
                raise ValueError(
                    f"List element at index {idx} is missing a probe name field"
                )
            latency = _extract_latency(item)
            hashes = _extract_hashes(item)
            if name not in buckets:
                buckets[name] = {
                    "latencies": [latency] if latency is not None else [],
                    "hashes": {k: v for k, v in hashes.items()},
                }
            else:
                if latency is not None:
                    buckets[name]["latencies"].append(latency)
                for k, v in hashes.items():
                    if v is not None:
                        buckets[name]["hashes"][k] = v

        normalized: Dict[str, Dict[str, Any]] = {}
        for name in sorted(buckets.keys()):
            latencies = buckets[name]["latencies"]
            avg_latency = (
                round(sum(latencies) / len(latencies), 6) if latencies else None
            )
            normalized[name] = {
                "latency_ms": avg_latency,
                "hashes": buckets[name]["hashes"],
            }
        return normalized

    raise ValueError(
        f"Unsupported snapshot top-level type: {type(data).__name__}"
    )


def compare_snapshots(
    before_data: Any,
    after_data: Any,
    max_regression_ms: float = 10.0,
    max_regression_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """Compare before and after snapshots and produce a deterministic report."""
    before = normalize_snapshot(before_data)
    after = normalize_snapshot(after_data)

    all_names = sorted(set(before.keys()) | set(after.keys()))
    latencies: List[Dict[str, Any]] = []
    visual_diffs: List[Dict[str, Any]] = []

    regressions = 0
    removed = 0
    added = 0
    improved = 0
    visual_changes = 0

    hash_fields = VISUAL_HASH_FIELDS + ("payload_sha256",)

    for name in all_names:
        in_before = name in before
        in_after = name in after
        b_entry = before.get(name)
        a_entry = after.get(name)

        if in_before and not in_after:
            removed += 1
            latencies.append(
                {
                    "name": name,
                    "before_ms": b_entry["latency_ms"] if b_entry else None,
                    "after_ms": None,
                    "delta_ms": None,
                    "pct_change": None,
                    "status": "removed",
                    "reasons": ["probe removed"],
                }
            )
            for field in hash_fields:
                b_hash = b_entry["hashes"].get(field) if b_entry else None
                if b_hash is not None:
                    visual_changes += 1
                    visual_diffs.append(
                        {
                            "name": name,
                            "field": field,
                            "before_hash": b_hash,
                            "after_hash": None,
                            "status": "removed",
                        }
                    )
            continue

        if in_after and not in_before:
            added += 1
            latencies.append(
                {
                    "name": name,
                    "before_ms": None,
                    "after_ms": a_entry["latency_ms"] if a_entry else None,
                    "delta_ms": None,
                    "pct_change": None,
                    "status": "added",
                    "reasons": [],
                }
            )
            for field in hash_fields:
                a_hash = a_entry["hashes"].get(field) if a_entry else None
                if a_hash is not None:
                    visual_changes += 1
                    visual_diffs.append(
                        {
                            "name": name,
                            "field": field,
                            "before_hash": None,
                            "after_hash": a_hash,
                            "status": "added",
                        }
                    )
            continue

        # Present in both snapshots
        b_ms = b_entry["latency_ms"] if b_entry else None
        a_ms = a_entry["latency_ms"] if a_entry else None
        delta_ms: Optional[float] = None
        pct_change: Optional[float] = None
        reasons: List[str] = []
        status = "ok"

        if b_ms is not None and a_ms is not None:
            delta_ms = round(a_ms - b_ms, 6)
            if b_ms != 0:
                pct_change = round((delta_ms / b_ms) * 100.0, 4)
            if delta_ms > max_regression_ms:
                reasons.append(
                    f"delta_ms {delta_ms} > max_regression_ms {max_regression_ms}"
                )
            if (
                max_regression_pct is not None
                and pct_change is not None
                and pct_change > max_regression_pct
            ):
                reasons.append(
                    f"pct_change {pct_change}% > max_regression_pct {max_regression_pct}%"
                )
            if reasons:
                status = "regression"
                regressions += 1
            elif delta_ms < 0:
                status = "improved"
                improved += 1

        latencies.append(
            {
                "name": name,
                "before_ms": b_ms,
                "after_ms": a_ms,
                "delta_ms": delta_ms,
                "pct_change": pct_change,
                "status": status,
                "reasons": reasons,
            }
        )

        for field in hash_fields:
            b_hash = b_entry["hashes"].get(field) if b_entry else None
            a_hash = a_entry["hashes"].get(field) if a_entry else None
            if b_hash is None and a_hash is None:
                continue
            if b_hash == a_hash:
                diff_status = "match"
            elif b_hash is None:
                diff_status = "added"
                visual_changes += 1
            elif a_hash is None:
                diff_status = "removed"
                visual_changes += 1
            else:
                diff_status = "changed"
                visual_changes += 1
            visual_diffs.append(
                {
                    "name": name,
                    "field": field,
                    "before_hash": b_hash,
                    "after_hash": a_hash,
                    "status": diff_status,
                }
            )

    has_regression = regressions > 0 or removed > 0

    return {
        "schema_version": SCHEMA_VERSION,
        "summary": {
            "total_probes": len(all_names),
            "regressions": regressions,
            "removed": removed,
            "added": added,
            "improved": improved,
            "visual_changes": visual_changes,
            "has_regression": has_regression,
        },
        "thresholds": {
            "max_regression_ms": max_regression_ms,
            "max_regression_pct": max_regression_pct,
        },
        "latencies": latencies,
        "visual_diffs": visual_diffs,
    }


def _fmt_num(val: Optional[float]) -> str:
    return "-" if val is None else f"{val:.3f}".rstrip("0").rstrip(".")


def format_markdown(report: Dict[str, Any]) -> str:
    """Render a comparison report as human-readable Markdown."""
    summary = report["summary"]
    thresholds = report["thresholds"]
    lines: List[str] = [
        "# Cockpit Latency & Visual Diff",
        "",
        f"- **Result:** {'REGRESSION' if summary['has_regression'] else 'CLEAN'}",
        f"- **Total probes:** {summary['total_probes']}",
        f"- **Regressions:** {summary['regressions']}",
        f"- **Removed:** {summary['removed']}",
        f"- **Added:** {summary['added']}",
        f"- **Improved:** {summary['improved']}",
        f"- **Visual changes:** {summary['visual_changes']}",
        f"- **Thresholds:** max_regression_ms={thresholds['max_regression_ms']}, "
        f"max_regression_pct={thresholds['max_regression_pct']}",
        "",
        "## Latencies",
        "",
        "| Probe | Before (ms) | After (ms) | Delta (ms) | Change (%) | Status | Reasons |",
        "| --- | ---: | ---: | ---: | ---: | --- | --- |",
    ]

    for row in report["latencies"]:
        pct = "-" if row["pct_change"] is None else f"{_fmt_num(row['pct_change'])}%"
        reasons = "; ".join(row["reasons"]) if row["reasons"] else "-"
        lines.append(
            f"| {row['name']} | {_fmt_num(row['before_ms'])} | {_fmt_num(row['after_ms'])} "
            f"| {_fmt_num(row['delta_ms'])} | {pct} | {row['status']} | {reasons} |"
        )

    lines.extend(["", "## Visual Diffs", ""])
    if report["visual_diffs"]:
        lines.extend(
            [
                "| Probe | Field | Before | After | Status |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for v in report["visual_diffs"]:
            b_h = (v["before_hash"] or "-")[:12]
            a_h = (v["after_hash"] or "-")[:12]
            lines.append(
                f"| {v['name']} | {v['field']} | `{b_h}` | `{a_h}` | {v['status']} |"
            )
    else:
        lines.append("No visual hash fields recorded.")

    return "\n".join(lines) + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compare two Swarm Cockpit latency/visual snapshots."
    )
    parser.add_argument("--before", required=True, help="Path to baseline JSON snapshot.")
    parser.add_argument("--after", required=True, help="Path to candidate JSON snapshot.")
    parser.add_argument(
        "--max-regression-ms",
        type=float,
        default=10.0,
        help="Maximum allowed latency regression in ms (default: 10.0).",
    )
    parser.add_argument(
        "--max-regression-pct",
        type=float,
        default=None,
        help="Optional maximum allowed latency regression in percent.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Output JSON instead of Markdown.",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Optional file path to write the rendered output.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entry point."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        before_data = load_snapshot(Path(args.before))
        after_data = load_snapshot(Path(args.after))
        report = compare_snapshots(
            before_data,
            after_data,
            max_regression_ms=args.max_regression_ms,
            max_regression_pct=args.max_regression_pct,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.as_json:
        output = json.dumps(report, indent=2, sort_keys=True) + "\n"
    else:
        output = format_markdown(report)

    if args.out is not None:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(output, encoding="utf-8")

    sys.stdout.write(output)
    return 1 if report["summary"]["has_regression"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
