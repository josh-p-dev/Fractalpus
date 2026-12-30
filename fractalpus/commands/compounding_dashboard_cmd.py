"""Cellular CLI command: ``fractalpus compounding-dashboard`` (live compounding dashboard)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.economics.live_compounding_dashboard import (
    build_dashboard_snapshot,
    render_dashboard_markdown,
    snapshot_to_dict,
)


def _parse_repos(raw_repos: list[str] | None) -> list[str]:
    if not raw_repos:
        return ["."]
    repos: list[str] = []
    for item in raw_repos:
        for part in item.split(","):
            cleaned = part.strip()
            if cleaned:
                repos.append(cleaned)
    return repos or ["."]


def _render_output(
    payload: dict[str, Any],
    *,
    snapshot: Any,
    fmt: str,
    as_json: bool,
    markdown_override: str | None = None,
) -> str:
    if fmt == "markdown" and not as_json:
        if markdown_override is not None:
            return markdown_override
        return render_dashboard_markdown(snapshot)
    if as_json:
        return json.dumps(payload, indent=2, sort_keys=True)
    return json.dumps(payload, sort_keys=True)


def _write_or_print(text: str, output_path: str | None) -> None:
    if output_path:
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text + ("" if text.endswith("\n") else "\n"), encoding="utf-8")
    else:
        print(text)


def cmd_compounding_dashboard(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "dashboard_cmd", None) or "snapshot"
    repos = _parse_repos(getattr(args, "repos", None))
    shift_hours = float(getattr(args, "shift_hours", 8.0))
    fmt = getattr(args, "format", "json") or "json"
    as_json = bool(getattr(args, "json", False))
    output_path = getattr(args, "output", None)

    snapshot = build_dashboard_snapshot(repo_roots=repos, shift_hours=shift_hours)
    data = snapshot_to_dict(snapshot)

    if subcmd == "snapshot":
        payload: dict[str, Any] = {"command": "snapshot", **data}
        text = _render_output(payload, snapshot=snapshot, fmt=fmt, as_json=as_json)
        _write_or_print(text, output_path)
        return 0

    if subcmd == "deltas":
        deltas = data.get("deltas", data.get("compounding_deltas", {}))
        payload = {
            "command": "deltas",
            "repo_labels": data.get("repo_labels", []),
            "shift_hours": shift_hours,
            "deltas": deltas,
        }
        if fmt == "markdown" and not as_json:
            md = render_dashboard_markdown(snapshot)
            _write_or_print(md, output_path)
        else:
            text = _render_output(payload, snapshot=snapshot, fmt="json", as_json=as_json)
            _write_or_print(text, output_path)
        return 0

    if subcmd == "export":
        payload = {"command": "export", **data}
        text = _render_output(payload, snapshot=snapshot, fmt=fmt, as_json=as_json)
        _write_or_print(text, output_path)
        return 0

    raise ValueError(f"Unknown compounding-dashboard subcommand: {subcmd!r}")


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repos",
        nargs="+",
        default=["."],
        help="Repository paths (space-separated or comma-separated). Defaults to '.'.",
    )
    parser.add_argument(
        "--shift-hours",
        type=float,
        default=8.0,
        help="Shift duration in hours for delta calculations (default: 8.0).",
    )
    parser.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="json",
        help="Output format: json or markdown (default: json).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Shortcut for pretty-printed deterministic JSON output.",
    )
    parser.add_argument(
        "--output",
        help="Optional file path to write the exported JSON or Markdown.",
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_dash = subparsers.add_parser(
        "compounding-dashboard",
        help="Live compounding metrics dashboard across repositories.",
    )
    p_dash.set_defaults(func=cmd_compounding_dashboard, dashboard_cmd="snapshot")
    _add_common_args(p_dash)
    sub = p_dash.add_subparsers(dest="dashboard_cmd")

    p_snapshot = sub.add_parser("snapshot", help="Build and display a live compounding snapshot.")
    _add_common_args(p_snapshot)
    p_snapshot.set_defaults(func=cmd_compounding_dashboard, dashboard_cmd="snapshot")

    p_deltas = sub.add_parser("deltas", help="Show compounding deltas over the shift window.")
    _add_common_args(p_deltas)
    p_deltas.set_defaults(func=cmd_compounding_dashboard, dashboard_cmd="deltas")

    p_export = sub.add_parser("export", help="Export the compounding dashboard snapshot.")
    _add_common_args(p_export)
    p_export.set_defaults(func=cmd_compounding_dashboard, dashboard_cmd="export")

    return p_dash


COMMAND_SPEC = CommandSpec(
    name="compounding-dashboard",
    help="Live compounding metrics dashboard across repositories.",
    register_parser=register_parser,
    handler=cmd_compounding_dashboard,
    group="economics",
)
