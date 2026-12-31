"""Cellular CLI command: ``fractalpus proprioception``."""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

_KPI_LATENCY_LABELS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("bus launch", ("bus launch", "bus_launch", "bus-launch")),
    ("bus retire", ("bus retire", "bus_retire", "bus-retire")),
    ("autopilot", ("autopilot",)),
    ("doctor", ("doctor",)),
)


def _resolve_repo(repo_arg: str | None) -> tuple[Path | None, str | None]:
    try:
        raw = Path(repo_arg).expanduser() if repo_arg else Path.cwd()
        resolved = raw.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        return None, f"Invalid --repo path {repo_arg!r}: {exc}"
    if not resolved.exists():
        return None, f"Repository path does not exist: {resolved}"
    if not resolved.is_dir():
        return None, f"Repository path is not a directory: {resolved}"
    return resolved, None


def _emit_error(message: str, *, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"ok": False, "error": message}, indent=2))
    else:
        print(f"[proprioception] error: {message}")
    return 2


def _fmt_metric(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.2f}"
    return str(value)


def _extract_latency_entry(latencies: Mapping[str, Any], candidate_keys: tuple[str, ...]) -> Any:
    for key in candidate_keys:
        if key in latencies:
            return latencies[key]
    return None


def _format_latency_pair(latencies: Mapping[str, Any], candidate_keys: tuple[str, ...]) -> str:
    entry = _extract_latency_entry(latencies, candidate_keys)
    if isinstance(entry, Mapping):
        p50 = entry.get("p50_ms") if "p50_ms" in entry else entry.get("p50")
        p95 = entry.get("p95_ms") if "p95_ms" in entry else entry.get("p95")
        return f"p50={_fmt_metric(p50)} p95={_fmt_metric(p95)}"
    if entry is not None:
        return f"p50={_fmt_metric(entry)} p95=n/a"
    return "p50=n/a p95=n/a"


def _format_latencies_lines(latencies: Any) -> list[str]:
    if not isinstance(latencies, Mapping) or not latencies:
        return ["  latencies: none"]
    lines = ["  latencies:"]
    for key, value in latencies.items():
        if isinstance(value, Mapping):
            p50 = value.get("p50_ms") if "p50_ms" in value else value.get("p50")
            p95 = value.get("p95_ms") if "p95_ms" in value else value.get("p95")
            lines.append(f"    {key}: p50={_fmt_metric(p50)} p95={_fmt_metric(p95)}")
        else:
            lines.append(f"    {key}: {_fmt_metric(value)}")
    return lines


def _build_kpi_payload(receipt: Mapping[str, Any]) -> dict[str, Any]:
    latencies_raw = receipt.get("latencies")
    latencies = dict(latencies_raw) if isinstance(latencies_raw, Mapping) else {}
    return {
        "founder_interventions_per_shift": receipt.get("founder_interventions_per_shift"),
        "target_founder_interventions_per_shift": 0,
        "org_health": receipt.get("classification") or receipt.get("status"),
        "status": receipt.get("status"),
        "signals_count": receipt.get("signals_count", 0),
        "probe_elapsed_ms": receipt.get("probe_elapsed_ms"),
        "latencies": latencies,
        "timestamp_utc": receipt.get("timestamp_utc"),
    }


def _format_kpi_summary(kpi_payload: Mapping[str, Any]) -> str:
    latencies_raw = kpi_payload.get("latencies")
    latencies = latencies_raw if isinstance(latencies_raw, Mapping) else {}
    lines = [
        "[proprioception kpi]",
        (
            "  founder_interventions_per_shift: "
            f"{_fmt_metric(kpi_payload.get('founder_interventions_per_shift'))} "
            f"(target: {kpi_payload.get('target_founder_interventions_per_shift', 0)})"
        ),
        f"  org_health: {kpi_payload.get('org_health') or 'n/a'}",
        f"  status: {kpi_payload.get('status') or 'n/a'}",
        f"  signals_count: {kpi_payload.get('signals_count', 0)}",
        f"  probe_elapsed_ms: {_fmt_metric(kpi_payload.get('probe_elapsed_ms'))}",
        f"  timestamp_utc: {kpi_payload.get('timestamp_utc') or 'n/a'}",
        "  latencies:",
    ]
    for label, candidate_keys in _KPI_LATENCY_LABELS:
        lines.append(f"    {label}: {_format_latency_pair(latencies, candidate_keys)}")
    return "\n".join(lines)


def _format_receipt_summary(receipt: Mapping[str, Any]) -> str:
    actions_raw = receipt.get("actions_taken")
    actions = list(actions_raw) if isinstance(actions_raw, list) else []
    missing_raw = receipt.get("missing_dependencies")
    missing = list(missing_raw) if isinstance(missing_raw, list) else []

    lines = [
        "[proprioception]",
        f"  status: {receipt.get('status') or 'n/a'}",
        f"  classification: {receipt.get('classification') or 'n/a'}",
        f"  probe_elapsed_ms: {_fmt_metric(receipt.get('probe_elapsed_ms'))}",
        (
            "  founder_interventions_per_shift: "
            f"{_fmt_metric(receipt.get('founder_interventions_per_shift'))}"
        ),
        f"  signals_count: {receipt.get('signals_count', 0)}",
        f"  actions_taken: {len(actions)}",
    ]
    for action in actions:
        lines.append(f"    - {action}")
    if missing:
        lines.append(f"  missing_dependencies: {', '.join(str(item) for item in missing)}")
    lines.extend(_format_latencies_lines(receipt.get("latencies")))
    return "\n".join(lines)


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "proprioception",
        help="Inspect autonomic org proprioception, reflexes, and KPIs.",
    )
    p.add_argument(
        "--repo",
        default=None,
        help="Target repository directory (defaults to current working directory).",
    )
    p.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit machine-readable JSON output.",
    )
    p.add_argument(
        "--run-once",
        action="store_true",
        default=False,
        help="Execute one full proprioception cycle (dry-run by default unless --apply or --heal).",
    )
    p.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Enable live reflexes when running proprioception.",
    )
    p.add_argument(
        "--heal",
        action="store_true",
        default=False,
        help="Alias enabling live reflexes / bus tidy auto-heal.",
    )
    p.add_argument(
        "--kpi",
        action="store_true",
        default=False,
        help=(
            "Print focused KPI summary (founder_interventions_per_shift, target 0, "
            "org health, and p50/p95 latencies for bus launch, bus retire, autopilot, doctor)."
        ),
    )
    p.set_defaults(func=cmd_proprioception)
    return p


def cmd_proprioception(args: argparse.Namespace) -> int:
    from fractalpus.autopilot.subsystems.proprioception import (
        load_latest_proprioception,
        run_proprioception,
    )

    as_json = bool(getattr(args, "json", False))
    repo_dir, repo_error = _resolve_repo(getattr(args, "repo", None))
    if repo_error is not None or repo_dir is None:
        return _emit_error(repo_error or "Invalid --repo path.", as_json=as_json)

    effective_dry_run = not (
        bool(getattr(args, "apply", False)) or bool(getattr(args, "heal", False))
    )
    if bool(getattr(args, "run_once", False)):
        receipt = run_proprioception(repo_dir, dry_run=effective_dry_run)
    else:
        loaded = load_latest_proprioception(repo_dir)
        receipt = loaded if loaded is not None else run_proprioception(repo_dir, dry_run=True)

    if bool(getattr(args, "kpi", False)):
        kpi_payload = _build_kpi_payload(receipt)
        if as_json:
            print(json.dumps(kpi_payload, indent=2))
        else:
            print(_format_kpi_summary(kpi_payload))
    elif as_json:
        print(json.dumps(receipt, indent=2))
    else:
        print(_format_receipt_summary(receipt))

    status = str(receipt.get("status") or "")
    if status == "error":
        return 1
    if status in {"ok", "waiting_for_dependencies"}:
        return 0
    return 1


COMMAND_SPEC = CommandSpec(
    name="proprioception",
    help="Inspect autonomic org proprioception, reflexes, and KPIs.",
    register_parser=register_parser,
    handler=cmd_proprioception,
    group="autopilot",
)
