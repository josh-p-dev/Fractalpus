"""Self-registering CLI cell for ``fractalpus octopus-census``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

_STATUS_CHOICES = ("EFFECTIVE_LIVE", "INVOKED_ONLY", "WIRED_IDLE", "UNWIRED")


def _extract_count(counts: dict[str, Any], lower_key: str, upper_key: str) -> int:
    raw = counts.get(lower_key, counts.get(upper_key, 0))
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def _clamp_banner(banner: str, max_len: int = 200) -> str:
    text = " ".join(str(banner).splitlines()).strip()
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    return text[: max_len - 3].rstrip() + "..."


def _format_top_roi_lines(report: dict[str, Any]) -> list[str]:
    candidates = report.get("top_roi_organs")
    if candidates is None:
        candidates = report.get("top_roi")
    if not isinstance(candidates, list) or not candidates:
        return ["  (none)"]

    lines: list[str] = []
    for item in candidates:
        if isinstance(item, dict):
            organ_id = str(
                item.get("organ_id") or item.get("id") or item.get("name") or "unknown"
            )
            roi = item.get("roi_score", item.get("roi", item.get("tokens_saved_est")))
            eff = item.get("effective_count", item.get("effective"))
            parts = [organ_id]
            if roi is not None:
                parts.append(f"roi={roi}")
            if eff is not None:
                parts.append(f"effective={eff}")
            lines.append("  - " + " | ".join(parts))
        else:
            lines.append(f"  - {item}")
    return lines


def _format_human_report(
    banner: str,
    counts: dict[str, int],
    report: dict[str, Any],
) -> str:
    autophagy = report.get("autophagy_candidates")
    if isinstance(autophagy, list):
        autophagy_count = len(autophagy)
    else:
        raw_count = report.get("autophagy_candidate_count", 0)
        try:
            autophagy_count = int(raw_count)
        except (TypeError, ValueError):
            autophagy_count = 0

    lines = [
        banner,
        "Status breakdown:",
        f"  EFFECTIVE_LIVE: {counts['effective_live']}",
        f"  INVOKED_ONLY:   {counts['invoked_only']}",
        f"  WIRED_IDLE:     {counts['wired_idle']}",
        f"  UNWIRED:        {counts['unwired']}",
        "Top ROI organs:",
        *_format_top_roi_lines(report),
        f"Autophagy candidates: {autophagy_count}",
    ]
    return "\n".join(lines)


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Register the ``octopus-census`` subcommand parser."""
    p = subparsers.add_parser(
        "octopus-census",
        help="Live 110-organ activation census and capability ledger report",
    )
    p.add_argument(
        "--live",
        action="store_true",
        help="Run live census against the repo and .ops/capability_ledger.jsonl (read-only by default).",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit full JSON report to stdout.",
    )
    p.add_argument(
        "--strict-report",
        action="store_true",
        help="Exit with code 2 if unwired > 0 or effective_live == 0, else 0.",
    )
    p.add_argument(
        "--banner-only",
        action="store_true",
        help="Print only the <=200-char digest_banner.",
    )
    p.add_argument(
        "--ops-dir",
        default=None,
        help="Optional path to the .ops directory.",
    )
    p.add_argument(
        "--repo-root",
        default=None,
        help="Optional path to the repository root.",
    )
    p.add_argument(
        "--top-n",
        type=int,
        default=10,
        help="Maximum number of top ROI organs to include (default: 10).",
    )
    p.add_argument(
        "--autophagy-min-waves",
        type=int,
        default=3,
        help="Minimum idle waves before flagging an organ for autophagy (default: 3).",
    )
    p.add_argument(
        "--status",
        choices=_STATUS_CHOICES,
        default=None,
        help="Optional status filter for reported organs.",
    )
    p.add_argument(
        "--record",
        action="store_true",
        help="Also emit a live activation receipt via record_organ_activation.",
    )
    p.set_defaults(func=cmd_octopus_census)
    return p


def cmd_octopus_census(args: argparse.Namespace) -> int:
    """Execute the ``octopus-census`` command."""
    from fractalpus.octopus_ledger.census import (
        format_census_digest,
        run_organ_census,
    )

    ops_dir = getattr(args, "ops_dir", None)
    repo_root = getattr(args, "repo_root", None) or Path(__file__).resolve().parents[2]
    if ops_dir is None:
        ops_dir = Path(repo_root) / ".ops"
    top_n = int(getattr(args, "top_n", 10))
    autophagy_min_waves = int(getattr(args, "autophagy_min_waves", 3))
    status_filter = getattr(args, "status", None)

    report = run_organ_census(
        repo_root=repo_root,
        ops_dir=ops_dir,
        autophagy_min_waves=autophagy_min_waves,
        top_n=top_n,
        status_filter=status_filter,
    )

    if getattr(args, "record", False):
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            "octopus_census",
            phase="cli",
            invoked=True,
            effective=True,
            ops_dir=ops_dir,
            kind="cli_cell",
        )

    raw_banner = report.get("digest_banner") or format_census_digest(
        report, max_len=200
    )
    banner = _clamp_banner(raw_banner, max_len=200)

    raw_counts = report.get("counts")
    counts_dict = raw_counts if isinstance(raw_counts, dict) else {}
    counts = {
        "effective_live": _extract_count(
            counts_dict, "effective_live", "EFFECTIVE_LIVE"
        ),
        "invoked_only": _extract_count(counts_dict, "invoked_only", "INVOKED_ONLY"),
        "wired_idle": _extract_count(counts_dict, "wired_idle", "WIRED_IDLE"),
        "unwired": _extract_count(counts_dict, "unwired", "UNWIRED"),
    }

    if getattr(args, "banner_only", False):
        print(banner)
    elif getattr(args, "json", False):
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(_format_human_report(banner, counts, report))

    if getattr(args, "strict_report", False):
        if counts["unwired"] > 0 or counts["effective_live"] == 0:
            return 2
        return 0
    return 0


COMMAND_SPEC = CommandSpec(
    name="octopus-census",
    help="Live 110-organ activation census and capability ledger report",
    register_parser=register_parser,
    handler=cmd_octopus_census,
    group="telemetry",
)
