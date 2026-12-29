"""CLI subcommands for Ghost Hands Watch PiP server and Tier-B handoff queue.

Provides:
- ``fractalpus hands watch``
- ``fractalpus hands handoffs``
- ``fractalpus hands resume <handoff_id>``
- ``fractalpus hands abort <handoff_id>``
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
import webbrowser
from typing import Any

logger = logging.getLogger(__name__)

WATCH_SUBCOMMANDS = frozenset({"watch", "handoffs", "resume", "abort"})
_DEFAULT_FOCUS_STATUS = "Focus Protected: Desktop 1 Untouched"


def _emit_error(message: str, *, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"ok": False, "error": message}), flush=True)
    else:
        print(f"error: {message}", file=sys.stderr, flush=True)
    return 1


def _format_handoffs_table(handoffs: list[dict[str, Any]]) -> str:
    if not handoffs:
        return "No handoffs found."
    headers = ("ID", "SURFACE", "STATUS", "WALL", "CREATED")
    rows = [
        (
            str(item.get("handoff_id", "")),
            str(item.get("surface_id", "")),
            str(item.get("status", "")),
            str(item.get("wall_reason", "")),
            str(item.get("created_utc", "")),
        )
        for item in handoffs
    ]
    widths = [
        max(len(header), *(len(row[idx]) for row in rows))
        for idx, header in enumerate(headers)
    ]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    lines = [
        fmt.format(*headers),
        fmt.format(*("-" * w for w in widths)),
    ]
    lines.extend(fmt.format(*row) for row in rows)
    return "\n".join(lines)


def _handle_watch(args: argparse.Namespace) -> int:
    from fractalpus.ghost_hands.handoff_queue import HandoffQueue
    from fractalpus.ghost_hands.watch_server import WatchServer

    as_json = bool(getattr(args, "json", False))
    queue = HandoffQueue(store_path=args.store, repo_root=args.repo)
    try:
        server = WatchServer(
            host=args.host,
            port=args.port,
            repo_root=args.repo,
            target_fps=args.fps,
            handoff_queue=queue,
        )
    except ValueError as exc:
        return _emit_error(str(exc), as_json=as_json)

    server.start()
    try:
        if not args.no_open:
            try:
                webbrowser.open(server.authenticated_url)
            except (webbrowser.Error, OSError) as exc:
                logger.debug("Could not open watch URL in browser: %s", exc)

        status_payload = server.get_status_payload()
        focus_status = (
            str(status_payload["focus_status"])
            if isinstance(status_payload, dict) and status_payload.get("focus_status")
            else _DEFAULT_FOCUS_STATUS
        )

        payload: dict[str, Any] = {
            "ok": True,
            "url": server.authenticated_url,
            "base_url": server.base_url,
            "host": args.host,
            "port": server.server_port,
            "token": server.token,
            "focus_status": focus_status,
        }
        if as_json:
            print(json.dumps(payload), flush=True)
        else:
            print(f"Ghost Hands Watch server running at {payload['url']}", flush=True)
            print(f"Base URL: {payload['base_url']}", flush=True)
            print(f"Status: {focus_status}", flush=True)
            print("Press Ctrl+C to stop.", flush=True)

        try:
            while server.is_running:
                time.sleep(0.25)
        except KeyboardInterrupt:
            pass
    finally:
        server.stop()
    return 0


def _handle_handoffs(args: argparse.Namespace) -> int:
    from fractalpus.ghost_hands.handoff_queue import HandoffQueue

    as_json = bool(getattr(args, "json", False))
    queue = HandoffQueue(store_path=args.store, repo_root=args.repo)
    try:
        handoffs = queue.list_handoffs(status=args.status)
    except ValueError as exc:
        return _emit_error(str(exc), as_json=as_json)

    if as_json:
        print(
            json.dumps({"ok": True, "count": len(handoffs), "handoffs": handoffs}),
            flush=True,
        )
    else:
        print(_format_handoffs_table(handoffs), flush=True)
    return 0


def _handle_resume(args: argparse.Namespace) -> int:
    from fractalpus.ghost_hands.handoff_queue import HandoffQueue

    as_json = bool(getattr(args, "json", False))
    queue = HandoffQueue(store_path=args.store, repo_root=args.repo)
    try:
        handoff = queue.resume_handoff(
            args.handoff_id,
            actor=args.actor,
            note=args.note,
        )
    except (KeyError, ValueError) as exc:
        return _emit_error(str(exc), as_json=as_json)

    if as_json:
        print(json.dumps({"ok": True, "handoff": handoff}), flush=True)
    else:
        surface_id = handoff.get("surface_id", "")
        print(
            f"Resumed handoff {handoff.get('handoff_id', args.handoff_id)} "
            f"(surface={surface_id}, status={handoff.get('status', 'resumed')})",
            flush=True,
        )
    return 0


def _handle_abort(args: argparse.Namespace) -> int:
    from fractalpus.ghost_hands.handoff_queue import HandoffQueue

    as_json = bool(getattr(args, "json", False))
    queue = HandoffQueue(store_path=args.store, repo_root=args.repo)
    try:
        handoff = queue.abort_handoff(
            args.handoff_id,
            actor=args.actor,
            reason=args.reason,
        )
    except (KeyError, ValueError) as exc:
        return _emit_error(str(exc), as_json=as_json)

    if as_json:
        print(json.dumps({"ok": True, "handoff": handoff}), flush=True)
    else:
        surface_id = handoff.get("surface_id", "")
        print(
            f"Aborted handoff {handoff.get('handoff_id', args.handoff_id)} "
            f"(surface={surface_id}, status={handoff.get('status', 'aborted')})",
            flush=True,
        )
    return 0


def dispatch_hands_watch(args: argparse.Namespace) -> int:
    """Dispatch ``watch``, ``handoffs``, ``resume``, or ``abort`` subcommands."""
    subcmd = str(getattr(args, "hands_command", "") or "")
    if subcmd == "watch":
        return _handle_watch(args)
    if subcmd == "handoffs":
        return _handle_handoffs(args)
    if subcmd == "resume":
        return _handle_resume(args)
    if subcmd == "abort":
        return _handle_abort(args)
    return _emit_error(
        f"unknown watch subcommand: {subcmd}",
        as_json=bool(getattr(args, "json", False)),
    )


def register_hands_watch_subcommands(
    hands_sub: argparse._SubParsersAction[Any],
    *,
    cmd_handler: Any = None,
) -> None:
    """Register ``watch``, ``handoffs``, ``resume``, and ``abort`` subparsers."""
    handler = cmd_handler if cmd_handler is not None else dispatch_hands_watch

    p_watch = hands_sub.add_parser(
        "watch",
        help="Start the loopback-only Ghost Hands Watch PiP server.",
    )
    p_watch.add_argument("--no-open", action="store_true")
    p_watch.add_argument("--json", action="store_true")
    p_watch.add_argument("--port", type=int, default=0)
    p_watch.add_argument("--host", default="127.0.0.1")
    p_watch.add_argument("--repo", default=".")
    p_watch.add_argument("--fps", type=float, default=4.0)
    p_watch.add_argument("--store", default=None)
    p_watch.set_defaults(func=handler)

    p_handoffs = hands_sub.add_parser(
        "handoffs",
        help="List Tier-B Ghost Hands handoff records.",
    )
    p_handoffs.add_argument("--json", action="store_true")
    p_handoffs.add_argument(
        "--status",
        choices=["pending", "resumed", "aborted", "all"],
        default="all",
    )
    p_handoffs.add_argument("--repo", default=".")
    p_handoffs.add_argument("--store", default=None)
    p_handoffs.set_defaults(func=handler)

    p_resume = hands_sub.add_parser(
        "resume",
        help="Resume a pending Tier-B Ghost Hands handoff.",
    )
    p_resume.add_argument("handoff_id")
    p_resume.add_argument("--note", default="")
    p_resume.add_argument("--actor", default="human")
    p_resume.add_argument("--json", action="store_true")
    p_resume.add_argument("--repo", default=".")
    p_resume.add_argument("--store", default=None)
    p_resume.set_defaults(func=handler)

    p_abort = hands_sub.add_parser(
        "abort",
        help="Abort a pending Tier-B Ghost Hands handoff.",
    )
    p_abort.add_argument("handoff_id")
    p_abort.add_argument("--reason", default="")
    p_abort.add_argument("--actor", default="human")
    p_abort.add_argument("--json", action="store_true")
    p_abort.add_argument("--repo", default=".")
    p_abort.add_argument("--store", default=None)
    p_abort.set_defaults(func=handler)
