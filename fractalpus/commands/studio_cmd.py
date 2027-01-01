"""Cellular CLI command: ``fractalpus studio``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.crucibles.canon_law1_e2e_pipeline import (
    format_canon_law1_summary,
    run_canon_law1_e2e_pipeline,
)


def _format_human(action: str, result: dict[str, Any]) -> str:
    installed = bool(result.get("installed", False))
    available = bool(result.get("available", False))
    version = result.get("version") or "unknown"
    lines = [
        f"studio ({action}): installed={installed} available={available} version={version}"
    ]

    if not available:
        hint = result.get("missing_hint")
        if hint:
            lines.append(f"hint: {hint}")
        error = result.get("error")
        if error:
            lines.append(f"error: {error}")
        return "\n".join(lines)

    if action in ("inspect", "status"):
        lines.append(f"scripts: {result.get('scripts_count', 0)}")
        lines.append(f"traces: {result.get('traces_count', 0)}")
        packs = result.get("studio_registry_packs")
        if isinstance(packs, list):
            lines.append(f"registry_packs: {len(packs)}")
    elif action == "export":
        lines.append(f"output_path: {result.get('output_path')}")
        lines.append(f"bytes_written: {result.get('bytes_written', 0)}")
        lines.append(f"sha256: {result.get('sha256')}")
    elif action == "launch":
        lines.append(f"url: {result.get('url')}")
        lines.append(f"stopped: {result.get('stopped', False)}")

    error = result.get("error")
    if error:
        lines.append(f"error: {error}")
    return "\n".join(lines)


def _emit(action: str, result: dict[str, Any], as_json: bool) -> int:
    if as_json:
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
    else:
        print(_format_human(action, result))
    return 0


def cmd_studio(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    raw_action = getattr(args, "studio_command", None)
    export_html = getattr(args, "export_html", None)
    repo_root_raw = getattr(args, "repo_root", None)
    repo_root = Path(repo_root_raw) if repo_root_raw else None
    action = str(raw_action or "launch")

    if action in ("verify-canon-law1", "verify"):
        bundle_path = getattr(args, "bundle", None)
        receipt = run_canon_law1_e2e_pipeline(bundle_path, repo_root=repo_root)
        if as_json:
            print(receipt.to_json(indent=2))
        else:
            print(format_canon_law1_summary(receipt))
        return 0 if receipt.passed else 1

    import importlib

    studio = importlib.import_module("fractalpus.bridges.ssdepot_v030_studio")

    if raw_action is None and export_html:
        result = studio.export_studio_html(
            Path(export_html),
            repo_root=repo_root,
            title=getattr(args, "title", None),
        )
        return _emit("export", result, as_json)

    if action in ("inspect", "status"):
        result = studio.inspect_studio(repo_root=repo_root)
        return _emit(action, result, as_json)

    if action == "export":
        output_raw = getattr(args, "output", None)
        output_path = Path(output_raw) if output_raw else None
        result = studio.export_studio_html(
            output_path,
            repo_root=repo_root,
            title=getattr(args, "title", None),
        )
        return _emit("export", result, as_json)

    host = str(getattr(args, "host", "127.0.0.1"))
    port = int(getattr(args, "port", 8765))
    no_browser = bool(getattr(args, "no_browser", False))
    duration_seconds = getattr(args, "duration_seconds", None)
    result = studio.launch_studio_server(
        host=host,
        port=port,
        repo_root=repo_root,
        open_browser=not no_browser,
        duration_seconds=duration_seconds,
    )
    return _emit("launch", result, as_json)


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_studio = subparsers.add_parser(
        "studio",
        help="Launch, inspect, or export the optional SmartScript Depot Studio.",
    )
    p_studio.add_argument("--export-html", default=None, help="Export standalone HTML snapshot to PATH.")
    p_studio.add_argument("--host", default="127.0.0.1", help="Loopback host to bind (default: 127.0.0.1).")
    p_studio.add_argument("--port", type=int, default=8765, help="Port to bind (default: 8765).")
    p_studio.add_argument("--repo-root", default=None, help="Repository root to inspect.")
    p_studio.add_argument("--title", default=None, help="Custom HTML title for exported Studio snapshot.")
    p_studio.add_argument("--no-browser", action="store_true", default=False, help="Do not open a browser.")
    p_studio.add_argument("--duration-seconds", type=float, default=None, help="Stop server after N seconds.")
    p_studio.add_argument("--json", action="store_true", default=False, help="Output JSON.")
    p_studio.set_defaults(func=cmd_studio, studio_command=None)

    studio_sub = p_studio.add_subparsers(dest="studio_command")

    p_launch = studio_sub.add_parser("launch", help="Launch the loopback-only Studio server.")
    p_launch.add_argument("--host", default="127.0.0.1", help="Loopback host to bind (default: 127.0.0.1).")
    p_launch.add_argument("--port", type=int, default=8765, help="Port to bind (default: 8765).")
    p_launch.add_argument("--repo-root", default=None, help="Repository root to inspect.")
    p_launch.add_argument("--no-browser", action="store_true", default=False, help="Do not open a browser.")
    p_launch.add_argument("--duration-seconds", type=float, default=None, help="Stop server after N seconds.")
    p_launch.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON.")
    p_launch.set_defaults(func=cmd_studio, studio_command="launch")

    for alias in ("inspect", "status"):
        p_inspect = studio_sub.add_parser(
            alias,
            help="Probe Studio availability and discover Fractalpus scripts/traces.",
        )
        p_inspect.add_argument("--repo-root", default=None, help="Repository root to inspect.")
        p_inspect.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON.")
        p_inspect.set_defaults(func=cmd_studio, studio_command=alias)

    p_export = studio_sub.add_parser("export", help="Export a standalone Studio HTML snapshot.")
    p_export.add_argument("--output", required=True, help="Output HTML file path.")
    p_export.add_argument("--repo-root", default=None, help="Repository root to inspect.")
    p_export.add_argument("--title", default=None, help="Custom HTML title for exported Studio snapshot.")
    p_export.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON.")
    p_export.set_defaults(func=cmd_studio, studio_command="export")

    p_verify = studio_sub.add_parser(
        "verify-canon-law1",
        aliases=["verify"],
        help="Run the end-to-end Canon Law 1 verification pipeline on a JSON bundle.",
    )
    p_verify.add_argument("--bundle", required=True, help="Path to the Canon Law 1 JSON bundle.")
    p_verify.add_argument("--repo-root", default=None, help="Repository root for resolving relative artifact paths.")
    p_verify.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON.")
    p_verify.set_defaults(func=cmd_studio, studio_command="verify-canon-law1")

    return p_studio


COMMAND_SPEC = CommandSpec(
    name="studio",
    help="Launch, inspect, or export the optional SmartScript Depot Studio.",
    register_parser=register_parser,
    handler=cmd_studio,
    group="lab",
)
