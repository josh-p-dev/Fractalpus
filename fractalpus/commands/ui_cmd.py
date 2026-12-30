"""Drop-in cellular CLI command: ``fractalpus ui``."""

from __future__ import annotations

import argparse
import json
import sys
import webbrowser
from pathlib import Path

from fractalpus.commands import CommandSpec


def cmd_ui(args: argparse.Namespace) -> int:
    """Launch the $0 local web or ANSI TUI Mission Control cockpit."""
    from fractalpus.mission_control.data import collect_snapshot
    from fractalpus.mission_control.server import (
        create_cockpit_server,
        validate_loopback_host,
    )
    from fractalpus.mission_control.tui import run_snapshot, run_tui

    repo_root = Path(args.repo).resolve() if getattr(args, "repo", None) else Path.cwd().resolve()
    include_prs = not bool(getattr(args, "no_prs", False))

    if getattr(args, "snapshot", False):
        if getattr(args, "json", False):
            snap = collect_snapshot(repo_root, include_prs=False)
            print(json.dumps(snap, indent=2, default=str))
            return 0
        return run_snapshot(repo_root)

    if getattr(args, "once", False) and getattr(args, "json", False):
        snap = collect_snapshot(repo_root, include_prs=include_prs)
        print(json.dumps(snap, indent=2, default=str))
        return 0

    if getattr(args, "tui", False):
        return run_tui(
            repo_root,
            once=bool(getattr(args, "once", False)),
            interval_s=float(getattr(args, "interval", 2.0)),
            include_prs=include_prs,
        )

    try:
        host = validate_loopback_host(str(getattr(args, "host", "127.0.0.1")))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if getattr(args, "once", False):
        snap = collect_snapshot(repo_root, include_prs=include_prs)
        print(json.dumps(snap, indent=2, default=str))
        return 0

    port = int(getattr(args, "port", 0))
    server, url, _token = create_cockpit_server(
        repo_root,
        host=host,
        port=port,
        include_prs=include_prs,
    )
    print(f"Fractalpus Mission Control running at: {url}", flush=True)
    if not getattr(args, "no_open", False):
        try:
            webbrowser.open(url)
        except (OSError, webbrowser.Error):
            print("note: could not auto-open browser; open the URL above manually.", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_ui = subparsers.add_parser(
        "ui",
        help="Launch the $0 loopback-only Mission Control web or ANSI TUI dashboard.",
    )
    p_ui.add_argument("--repo", default=None, help="Repository directory to inspect (defaults to cwd).")
    p_ui.add_argument("--tui", action="store_true", help="Render ANSI terminal dashboard instead of HTTP server.")
    p_ui.add_argument(
        "--snapshot",
        action="store_true",
        help="Render a fast ($0 local) plain-English Mission Control snapshot and exit 0.",
    )
    p_ui.add_argument("--once", action="store_true", help="Render a single snapshot and exit 0.")
    p_ui.add_argument("--json", action="store_true", help="Emit raw JSON snapshot (with --once).")
    p_ui.add_argument("--port", type=int, default=0, help="TCP port to bind (default: 0 ephemeral).")
    p_ui.add_argument(
        "--host",
        default="127.0.0.1",
        help="Loopback host to bind (default: 127.0.0.1; non-loopback rejected).",
    )
    p_ui.add_argument("--interval", type=float, default=2.0, help="Refresh interval seconds for --tui loop.")
    p_ui.add_argument("--no-open", action="store_true", help="Do not auto-open the browser.")
    p_ui.add_argument("--no-prs", action="store_true", help="Skip gh PR/CI query for faster offline snapshots.")
    p_ui.set_defaults(func=cmd_ui)
    return p_ui


COMMAND_SPEC = CommandSpec(
    name="ui",
    help="Launch the $0 loopback-only Mission Control web or ANSI TUI dashboard.",
    register_parser=register_parser,
    handler=cmd_ui,
    group="observability",
)
