"""Cellular CLI command: ``fractalpus commute``.

Self-registering drop-in CLI command cell for the Two-Way Live Commute Voice
Copilot (``fractalpus.commute_copilot``).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec


def _emit_json(payload: Any, *, flush: bool = False) -> None:
    print(json.dumps(payload, indent=2, sort_keys=False), flush=flush)


def _cmd_brief(args: argparse.Namespace) -> int:
    from fractalpus.commute_copilot import build_commute_briefing

    briefing = build_commute_briefing(
        repo_root=Path(getattr(args, "repo_root", ".")).resolve(),
        inbox_path=Path(args.inbox_path).resolve() if getattr(args, "inbox_path", None) else None,
        speak=bool(getattr(args, "speak", False)),
    )
    if getattr(args, "json", False):
        _emit_json(briefing.to_dict())
    else:
        for ch in briefing.chapters:
            print(f"## {ch.title} ({ch.item_count})")
            print(f"  {ch.summary}")
        if briefing.tts_note:
            print(f"\n[TTS] {briefing.tts_note}")
        if briefing.full_script:
            print("\n" + briefing.full_script)
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    from fractalpus.commute_copilot import create_commute_server

    try:
        server = create_commute_server(
            host=str(getattr(args, "host", "127.0.0.1")),
            port=int(getattr(args, "port", 0)),
            repo_root=Path(getattr(args, "repo_root", ".")).resolve(),
            inbox_path=Path(args.inbox_path).resolve() if getattr(args, "inbox_path", None) else None,
            token=getattr(args, "token", None),
        )
    except ValueError as exc:
        if getattr(args, "json", False):
            _emit_json({"ok": False, "error": str(exc)}, flush=True)
        else:
            print(f"error: {exc}", file=sys.stderr, flush=True)
        return 2

    startup_payload = {
        "ok": True,
        "url": server.url,
        "host": server.host,
        "port": server.port,
        "token": server.token,
    }
    if getattr(args, "json", False):
        _emit_json(startup_payload, flush=True)
    else:
        print(f"Commute Voice Copilot listening on {server.url}", flush=True)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
    return 0


def _cmd_respond(args: argparse.Namespace) -> int:
    from fractalpus.commute_copilot import route_commute_reply

    decision = route_commute_reply(
        action=str(args.action),
        target=getattr(args, "target", None),
        message=str(getattr(args, "message", "") or ""),
        repo_root=Path(getattr(args, "repo_root", ".")).resolve(),
        inbox_path=Path(args.inbox_path).resolve() if getattr(args, "inbox_path", None) else None,
    )
    if getattr(args, "json", False):
        _emit_json(decision.to_dict())
    else:
        if decision.status == "blocked_hard_wall":
            print(f"BLOCKED ({decision.hard_wall_violated}): {decision.reason}", file=sys.stderr)
        elif decision.routed:
            print(
                f"routed [{decision.action}] receipt={decision.receipt_id} "
                f"btw={decision.btw_note_id or 'none'}"
            )
        else:
            print(f"rejected: {decision.reason}", file=sys.stderr)

    if decision.status == "blocked_hard_wall":
        return 3
    return 0 if decision.routed else 2


def _cmd_steer(args: argparse.Namespace) -> int:
    from fractalpus.commute.steering_v2 import execute_voice_steering_turn

    receipt = execute_voice_steering_turn(
        str(args.utterance),
        repo_root=Path(getattr(args, "repo_root", ".")).resolve(),
        confirmed=bool(getattr(args, "confirm", False)),
        tts_provider=str(getattr(args, "tts_provider", "auto")),
        dry_run_tts=not bool(getattr(args, "speak", False)),
    )
    if getattr(args, "json", False):
        _emit_json(receipt)
    else:
        if receipt["status"] == "blocked_hard_wall":
            print(
                f"BLOCKED ({receipt['hard_wall_violated']}): {receipt['audit_reason']}",
                file=sys.stderr,
            )
        elif receipt["status"] == "awaiting_confirmation":
            print(f"CONFIRM REQUIRED [{receipt['intent']}]: {receipt['confirmation_text']}")
        elif receipt["status"] == "executed":
            print(f"[{receipt['intent']}] {receipt['reply_text']}")
        else:
            print(f"{receipt['status']}: {receipt['reply_text']}", file=sys.stderr)

    if receipt["status"] == "blocked_hard_wall":
        return 3
    if receipt["status"] in {"executed", "awaiting_confirmation"}:
        return 0
    return 2


def cmd_commute(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "commute_cmd", None) or "brief"
    if subcmd == "brief":
        return _cmd_brief(args)
    if subcmd == "serve":
        return _cmd_serve(args)
    if subcmd == "respond":
        return _cmd_respond(args)
    if subcmd == "steer":
        return _cmd_steer(args)

    _emit_json({"ok": False, "error": f"unknown commute subcommand: {subcmd}"})
    return 2


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repo",
        "--repo-root",
        dest="repo_root",
        default=".",
        help="Target repository root (default: '.').",
    )
    parser.add_argument(
        "--inbox-path",
        default=None,
        help="Optional explicit path to the /btw inbox JSONL file.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output.",
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "commute",
        help="Two-way live commute voice copilot (brief, serve, respond, steer).",
    )
    sub = p.add_subparsers(dest="commute_cmd")

    p_brief = sub.add_parser("brief", help="Generate a commute voice briefing.")
    _add_common_flags(p_brief)
    p_brief.add_argument("--speak", action="store_true", help="Attempt optional TTS hook.")

    p_serve = sub.add_parser(
        "serve",
        help="Serve the loopback-only HTML5 Push-to-Talk commute web player.",
    )
    _add_common_flags(p_serve)
    p_serve.add_argument("--host", default="127.0.0.1", help="Loopback bind host (default: 127.0.0.1).")
    p_serve.add_argument("--port", type=int, default=0, help="Port to bind (default: 0 for OS-assigned).")
    p_serve.add_argument("--token", default=None, help="Optional auth token (auto-generated if omitted).")

    p_resp = sub.add_parser("respond", help="Route a safe commute reply into the /btw inbox.")
    p_resp.add_argument("action", help="Action verb: approve, pause, prioritize, or ask.")
    p_resp.add_argument("--target", default=None, help="Optional target ID (e.g. #42 or l0).")
    p_resp.add_argument("--message", default="", help="Optional message text.")
    _add_common_flags(p_resp)

    p_steer = sub.add_parser(
        "steer",
        help="Execute a hands-free commute voice steering turn with 5 hard walls.",
    )
    p_steer.add_argument("utterance", help="Spoken natural-language steering directive.")
    _add_common_flags(p_steer)
    p_steer.add_argument(
        "--confirm",
        action="store_true",
        help="Confirm execution of mutating intents (pause_wave, approve_release, queue_priority_issue).",
    )
    p_steer.add_argument(
        "--speak",
        action="store_true",
        help="Route spoken reply through local/cloud TTS instead of offline dry-run.",
    )
    p_steer.add_argument(
        "--tts-provider",
        default="auto",
        help="TTS provider preference (default: auto).",
    )

    p.set_defaults(func=cmd_commute)
    return p


COMMAND_SPEC = CommandSpec(
    name="commute",
    help="Two-way live commute voice copilot (brief, serve, respond, steer).",
    register_parser=register_parser,
    handler=cmd_commute,
    group="media",
)
