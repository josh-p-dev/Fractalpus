"""Cellular CLI command: ``fractalpus status``."""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.commands._shared import get_cli_module

_HIGH_SEVERITY_FAMILIES = frozenset({"plugin_lock_contention", "hook_guard_denials"})
_NON_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _collect_status(*args: Any, **kwargs: Any) -> dict[str, Any]:
    cli = get_cli_module()
    return cli._collect_status(*args, **kwargs)


def _slugify(value: str) -> str:
    slug = _NON_SLUG_RE.sub("-", value.lower()).strip("-")
    return slug or "scar"


def _scar_priority(family: str, occurrences: int) -> str:
    if occurrences >= 5 or family in _HIGH_SEVERITY_FAMILIES:
        return "P0"
    if occurrences >= 2:
        return "P1"
    return "P2"


def _scar_recency_key(item: dict[str, Any]) -> tuple[int, float]:
    dt = item.get("_latest_dt")
    if isinstance(dt, datetime):
        return (1, dt.timestamp())
    return (0, 0.0)


def propose_scar_snipers(repo_root: Path, *, limit: int = 5) -> list[dict[str, Any]]:
    """Rank recurring live scars and emit 1-tap disjoint sniper proposals."""
    ops_dir = Path(repo_root) / ".ops"
    if not ops_dir.is_dir():
        return []

    from fractalpus.feedback.deep_synthesizer import (
        _classify_scar_family,
        _collect_scar_records,
        _extract_occurrences,
        _extract_scar_text,
        _parse_iso_timestamp,
    )

    records = _collect_scar_records(ops_dir)
    if not records:
        return []

    buckets: dict[str, dict[str, Any]] = {}
    for rec in records:
        summary, text_lower = _extract_scar_text(rec)
        explicit_family = (
            rec.get("family") if isinstance(rec, dict) and isinstance(rec.get("family"), str) else None
        )
        family, suggested_fix = _classify_scar_family(text_lower, explicit_family=explicit_family)
        occurrences = _extract_occurrences(rec)

        ts_raw: Any = None
        if isinstance(rec, dict):
            ts_raw = (
                rec.get("utc")
                or rec.get("timestamp")
                or rec.get("last_seen")
                or rec.get("updated_at")
                or rec.get("recorded_at")
                or rec.get("ts")
            )
        parsed_dt = _parse_iso_timestamp(ts_raw)

        bucket = buckets.get(family)
        if bucket is None:
            bucket = {
                "family": family,
                "occurrences": 0,
                "record_count": 0,
                "suggested_fix": suggested_fix,
                "sample": summary,
                "last_seen": str(ts_raw) if ts_raw else None,
                "_latest_dt": parsed_dt,
            }
            buckets[family] = bucket

        bucket["occurrences"] += occurrences
        bucket["record_count"] += 1
        prev_dt = bucket.get("_latest_dt")
        if parsed_dt is not None and (prev_dt is None or parsed_dt >= prev_dt):
            bucket["_latest_dt"] = parsed_dt
            bucket["last_seen"] = str(ts_raw)

    priority_rank = {"P0": 0, "P1": 1, "P2": 2}
    enriched: list[dict[str, Any]] = []
    for bucket in buckets.values():
        family = str(bucket["family"])
        occ = int(bucket["occurrences"])
        priority = _scar_priority(family, occ)
        bucket["priority"] = priority
        enriched.append(bucket)

    enriched.sort(
        key=lambda item: (
            priority_rank.get(str(item["priority"]), 9),
            -int(item["occurrences"]),
            -_scar_recency_key(item)[0],
            -_scar_recency_key(item)[1],
            str(item["family"]),
        )
    )

    proposals: list[dict[str, Any]] = []
    for idx, item in enumerate(enriched[: max(0, int(limit))], start=1):
        family = str(item["family"])
        occ = int(item["occurrences"])
        slug = _slugify(family)
        title = f"Fix recurring {family} scar ({occ}x)"
        proposals.append(
            {
                "rank": idx,
                "family": family,
                "priority": str(item["priority"]),
                "occurrences": occ,
                "record_count": int(item["record_count"]),
                "last_seen": item.get("last_seen"),
                "sample": str(item["sample"]),
                "suggested_fix": str(item["suggested_fix"]),
                "title": title,
                "sniper_command": f'fractalpus bus launch-sniper --slot scar-{slug} --title "{title}"',
            }
        )
    return proposals


def build_status_triage_overlay(
    repo_root: Path,
    *,
    now: datetime | None = None,
    limit: int = 5,
) -> dict[str, Any]:
    """Compute fail-safe scar sniper proposals, degraded counts, and live operator HUD."""
    from fractalpus.hud.live_operator_status import build_live_operator_status

    ref_now = now if now is not None else datetime.now(timezone.utc)
    operator_status = build_live_operator_status(repo_root, now=ref_now).to_dict()

    ops_dir = Path(repo_root) / ".ops"
    if not ops_dir.is_dir():
        return {
            "scar_sniper_proposals": [],
            "degraded_organs_count": {
                "live": 0,
                "historical": 0,
                "total_organs": 0,
                "total_records": 0,
            },
            "operator_status": operator_status,
            "bottleneck_radar": operator_status.get("bottleneck_radar", {}),
        }

    from fractalpus.feedback.deep_synthesizer import _synthesize_degraded_organs

    degraded = _synthesize_degraded_organs(ops_dir, now=ref_now)
    live_count = len(degraded.get("live", []))
    historical_count = len(degraded.get("stale", []))
    return {
        "scar_sniper_proposals": propose_scar_snipers(repo_root, limit=limit),
        "degraded_organs_count": {
            "live": live_count,
            "historical": historical_count,
            "total_organs": live_count + historical_count,
            "total_records": int(degraded.get("total_records", 0)),
        },
        "operator_status": operator_status,
        "bottleneck_radar": operator_status.get("bottleneck_radar", {}),
    }


def format_status_triage_lines(overlay: dict[str, Any], *, verbose: bool = True) -> list[str]:
    """Render status triage lines (plain English when ``verbose=False``, raw telemetry when ``True``)."""
    counts = overlay.get("degraded_organs_count") or {}
    live = int(counts.get("live", 0))
    historical = int(counts.get("historical", 0))
    total_records = int(counts.get("total_records", 0))
    if verbose:
        lines = [
            f"Degraded organs: live={live} historical={historical} (records={total_records})"
        ]
    elif live == 0:
        if historical > 0:
            plural = "s" if historical != 1 else ""
            lines = [
                f"Health: all clear right now ({historical} older issue{plural} resolved or stale)"
            ]
        else:
            lines = ["Health: all clear right now"]
    else:
        issue_word = "issue needs" if live == 1 else "issues need"
        older_note = f" ({historical} older)" if historical > 0 else ""
        lines = [f"Health: {live} active {issue_word} attention{older_note}"]
    operator_status = overlay.get("operator_status")
    if isinstance(operator_status, dict):
        from fractalpus.hud.live_operator_status import (
            format_live_operator_status_lines,
        )

        lines.extend(format_live_operator_status_lines(operator_status))
    proposals = overlay.get("scar_sniper_proposals") or []
    if proposals:
        if verbose:
            lines.append("Scar-to-PR Sniper Proposals:")
            for prop in proposals:
                lines.append(
                    f"  [{prop['priority']}] {prop['family']} ({prop['occurrences']}x): "
                    f"{prop['sniper_command']}"
                )
        else:
            lines.append("Suggested quick fixes:")
            for prop in proposals:
                label = str(prop["family"]).replace("_", " ")
                fix = str(prop.get("suggested_fix") or prop.get("title") or "").strip()
                if fix:
                    lines.append(
                        f"  [{prop['priority']}] {label} (seen {prop['occurrences']}x) - {fix}"
                    )
                else:
                    lines.append(f"  [{prop['priority']}] {label} (seen {prop['occurrences']}x)")
            lines.append("  Run with --verbose for technical details and fix commands.")
    return lines


def cmd_status(args: argparse.Namespace) -> int:
    if getattr(args, "native", False) or getattr(args, "fast", False):
        from fractalpus.cli_native_portal import try_native_cli_hotpath

        forwarded = ["status", "--native"]
        if getattr(args, "repo", None):
            forwarded.extend(["--repo", str(args.repo)])
        if getattr(args, "plugins_dir", None):
            forwarded.extend(["--plugins-dir", str(args.plugins_dir)])
        if getattr(args, "json", False):
            forwarded.append("--json")
        native_rc = try_native_cli_hotpath(forwarded)
        if native_rc is not None:
            return int(native_rc)

    if any(
        getattr(args, flag, False)
        for flag in ("tree", "swarm", "verbose", "summary", "watch", "shifts_dir")
    ):
        from fractalpus import status_reader

        sr_argv: list[str] = []
        if getattr(args, "tree", False):
            sr_argv.append("--tree")
        elif getattr(args, "swarm", False):
            sr_argv.append("--swarm")
        elif getattr(args, "verbose", False):
            sr_argv.append("--verbose")
        elif getattr(args, "summary", False):
            sr_argv.append("--summary")
        elif getattr(args, "json", False):
            sr_argv.append("--json")
        if getattr(args, "watch", False):
            sr_argv.append("--watch")
        if getattr(args, "interval", None) is not None:
            sr_argv.extend(["--interval", str(args.interval)])
        if getattr(args, "repo", None):
            sr_argv.extend(["--repo", str(args.repo)])
        if getattr(args, "shifts_dir", None):
            sr_argv.extend(["--shifts-dir", str(args.shifts_dir)])
        return int(status_reader.main(sr_argv))

    repo_root = Path(args.repo).resolve() if getattr(args, "repo", None) else Path.cwd().resolve()

    if not getattr(args, "json", False) and not getattr(args, "plugins_dir", None):
        from fractalpus.mission_control.tui import run_snapshot

        rc = int(run_snapshot(repo_root))
        if rc == 0:
            overlay = build_status_triage_overlay(repo_root)
            for line in format_status_triage_lines(overlay, verbose=False):
                print(line)
        return rc

    if getattr(args, "json", False):
        cli = get_cli_module()
        plugins_dir = (
            Path(args.plugins_dir).expanduser().resolve()
            if getattr(args, "plugins_dir", None)
            else cli._default_plugins_parent_dir()
        )
        payload = cli._collect_status(
            repo_dir=repo_root,
            plugins_dir=plugins_dir,
        )
        overlay = build_status_triage_overlay(repo_root)
        payload["scar_sniper_proposals"] = overlay["scar_sniper_proposals"]
        payload["degraded_organs_count"] = overlay["degraded_organs_count"]
        payload["operator_status"] = overlay["operator_status"]
        payload["bottleneck_radar"] = overlay.get("bottleneck_radar", {})
        print(json.dumps(payload, indent=2))
        return 0

    cli = get_cli_module()
    return int(cli.cmd_status(args))


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_status = subparsers.add_parser(
        "status",
        help="Inspect plugin version, install mode/target, repo schema, and legacy conflicts.",
    )
    p_status.add_argument("--repo", help="Repository directory to inspect (defaults to cwd).")
    p_status.add_argument("--plugins-dir", help="Plugins parent directory (defaults to ~/.gemini/config/plugins).")
    p_status.add_argument("--json", action="store_true", help="Output JSON.")
    p_status.add_argument("--tree", action="store_true", help="Show hierarchical mission and live lane tree.")
    p_status.add_argument("--swarm", action="store_true", help="Show compact swarm summary.")
    p_status.add_argument("--verbose", action="store_true", help="Show source health and schema warnings.")
    p_status.add_argument("--summary", action="store_true", help="Show compact <=2047-byte summary.")
    p_status.add_argument("--watch", action="store_true", help="Poll status until interrupted (TTY only).")
    p_status.add_argument("--interval", type=float, default=None, help="Watch refresh interval in seconds.")
    p_status.add_argument("--shifts-dir", default=None, help="Override shifts directory path.")
    p_status.add_argument("--native", action="store_true", help="Route through the native Blood CLI binary when available.")
    p_status.add_argument("--fast", action="store_true", help="Alias for --native fast-path status.")
    p_status.set_defaults(func=cmd_status)
    return p_status


COMMAND_SPEC = CommandSpec(
    name="status",
    help="Inspect plugin version, install mode/target, repo schema, and legacy conflicts.",
    register_parser=register_parser,
    handler=cmd_status,
    group="core",
)
