"""Cellular CLI command: ``fractalpus btw``.

Self-registering drop-in CLI command cell for the out-of-band BTW inbox
(``fractalpus.bandwidth.btw_inbox``).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

_SUBCOMMANDS = frozenset(
    {"add", "list", "ack", "resolve", "clear", "decisions", "banner", "help"}
)

_HELP_TEXT = """\
usage: fractalpus btw <command|note> [options]

Out-of-band BTW inbox commands:
  "<note>" [options]
      Shorthand for `add "<note>"`.
  add "<note>" [--target T] [--priority P] [--needs-reply|--decision] [--repo R] [--inbox-path P] [--json]
      Record a new BTW note in the inbox.
  list [--all] [--status S] [--target T] [--repo R] [--inbox-path P] [--json]
      List BTW notes (pending by default, or all with --all).
  ack <id> [--repo R] [--inbox-path P] [--json]
      Acknowledge a BTW note by ID.
  resolve <id> --reply "<text>" [--repo R] [--inbox-path P] [--json]
      Resolve a decision/reply-pending BTW note with a reply.
  clear [--all] [--repo R] [--inbox-path P] [--json]
      Clear acknowledged/resolved BTW notes (or all notes with --all).
  decisions [--repo R] [--inbox-path P] [--json]
      Show pending decisions waiting for a reply.
  banner [--target T] [--repo R] [--inbox-path P] [--json]
      Print a non-destructive checkpoint banner of pending BTW notes.
  help
      Show this help message.
"""


def _emit_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, sort_keys=False))


def _emit_error(message: str, *, as_json: bool, exit_code: int = 2) -> int:
    if as_json:
        _emit_json({"ok": False, "error": message})
    else:
        print(f"error: {message}", file=sys.stderr)
    return exit_code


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
        help="Optional explicit path to the BTW inbox file.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output.",
    )


def _resolve_repo_root(raw: str | None) -> Path:
    return Path(raw or ".").resolve()


def _resolve_inbox_path(raw: str | None) -> Path | None:
    return Path(raw).resolve() if raw else None


def _cmd_add(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus btw add", add_help=False)
    parser.add_argument("note", help="BTW note text.")
    parser.add_argument("--target", default=None, help="Optional target agent/lane.")
    parser.add_argument("--priority", default=None, help="Optional priority level.")
    parser.add_argument(
        "--needs-reply",
        "--decision",
        dest="needs_reply",
        action="store_true",
        help="Mark note as requiring a reply/decision.",
    )
    _add_common_flags(parser)
    args = parser.parse_args(argv)

    from fractalpus.bandwidth.btw_inbox import add_btw_note

    try:
        kwargs: dict[str, Any] = {
            "repo_root": _resolve_repo_root(args.repo_root),
            "inbox_path": _resolve_inbox_path(args.inbox_path),
            "target": args.target,
            "needs_reply": True if args.needs_reply else None,
        }
        if args.priority is not None:
            kwargs["priority"] = args.priority
        note = add_btw_note(str(args.note), **kwargs)
    except ValueError as exc:
        return _emit_error(str(exc), as_json=bool(args.json), exit_code=2)

    if args.json:
        _emit_json({"ok": True, "note": note})
    else:
        note_id = note.get("id", "") if isinstance(note, dict) else ""
        print(f"added btw note {note_id}: {args.note}")
    return 0


def _cmd_list(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus btw list", add_help=False)
    parser.add_argument("--all", dest="include_all", action="store_true", help="Include all statuses.")
    parser.add_argument("--status", default=None, help="Filter by status.")
    parser.add_argument("--target", default=None, help="Filter by target.")
    _add_common_flags(parser)
    args = parser.parse_args(argv)

    from fractalpus.bandwidth.btw_inbox import list_btw_notes

    try:
        notes = list_btw_notes(
            repo_root=_resolve_repo_root(args.repo_root),
            inbox_path=_resolve_inbox_path(args.inbox_path),
            include_all=bool(args.include_all),
            status=args.status,
            target=args.target,
        )
    except ValueError as exc:
        return _emit_error(str(exc), as_json=bool(args.json), exit_code=2)

    if args.json:
        _emit_json({"ok": True, "notes": notes, "count": len(notes)})
    else:
        if not notes:
            print("No BTW notes.")
        else:
            for item in notes:
                if isinstance(item, dict):
                    nid = item.get("id", "?")
                    status = item.get("status", "?")
                    target = item.get("target") or "*"
                    text = item.get("text") or item.get("note") or ""
                    print(f"[{nid}] ({status}) @{target}: {text}")
                else:
                    print(str(item))
    return 0


def _cmd_ack(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus btw ack", add_help=False)
    parser.add_argument("note_id", help="BTW note ID to acknowledge.")
    _add_common_flags(parser)
    args = parser.parse_args(argv)

    from fractalpus.bandwidth.btw_inbox import ack_btw_note

    try:
        note = ack_btw_note(
            str(args.note_id),
            repo_root=_resolve_repo_root(args.repo_root),
            inbox_path=_resolve_inbox_path(args.inbox_path),
        )
    except ValueError as exc:
        return _emit_error(str(exc), as_json=bool(args.json), exit_code=2)

    if not note:
        return _emit_error(f"Note not found: {args.note_id}", as_json=bool(args.json), exit_code=1)

    if args.json:
        _emit_json({"ok": True, "note": note})
    else:
        print(f"acked btw note {args.note_id}")
    return 0


def _cmd_resolve(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus btw resolve", add_help=False)
    parser.add_argument("note_id", help="BTW note ID to resolve.")
    parser.add_argument("--reply", required=True, help="Reply text resolving the note.")
    _add_common_flags(parser)
    args = parser.parse_args(argv)

    from fractalpus.bandwidth.btw_inbox import resolve_btw_note

    try:
        note = resolve_btw_note(
            str(args.note_id),
            reply=str(args.reply),
            repo_root=_resolve_repo_root(args.repo_root),
            inbox_path=_resolve_inbox_path(args.inbox_path),
        )
    except ValueError as exc:
        return _emit_error(str(exc), as_json=bool(args.json), exit_code=2)

    if not note:
        return _emit_error(f"Note not found: {args.note_id}", as_json=bool(args.json), exit_code=1)

    if args.json:
        _emit_json({"ok": True, "note": note})
    else:
        print(f"resolved btw note {args.note_id}")
    return 0


def _cmd_clear(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus btw clear", add_help=False)
    parser.add_argument("--all", dest="clear_all", action="store_true", help="Clear all notes.")
    _add_common_flags(parser)
    args = parser.parse_args(argv)

    from fractalpus.bandwidth.btw_inbox import clear_btw_notes

    try:
        result = clear_btw_notes(
            repo_root=_resolve_repo_root(args.repo_root),
            inbox_path=_resolve_inbox_path(args.inbox_path),
            include_all=bool(args.clear_all),
        )
    except ValueError as exc:
        return _emit_error(str(exc), as_json=bool(args.json), exit_code=2)

    if args.json:
        payload = result if isinstance(result, dict) else {"ok": True, "cleared": result}
        if isinstance(payload, dict) and "ok" not in payload:
            payload = {"ok": True, **payload}
        _emit_json(payload)
    else:
        print(f"cleared btw notes: {result}")
    return 0


def _cmd_decisions(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus btw decisions", add_help=False)
    _add_common_flags(parser)
    args = parser.parse_args(argv)

    from fractalpus.bandwidth.btw_inbox import (
        collect_pending_decisions,
        format_decisions_inbox,
    )

    try:
        decisions = collect_pending_decisions(
            repo_root=_resolve_repo_root(args.repo_root),
            inbox_path=_resolve_inbox_path(args.inbox_path),
        )
    except ValueError as exc:
        return _emit_error(str(exc), as_json=bool(args.json), exit_code=2)

    if args.json:
        _emit_json(decisions)
    else:
        text = format_decisions_inbox(decisions)
        if text:
            print(text)
    return 0


def _cmd_banner(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus btw banner", add_help=False)
    parser.add_argument("--target", default=None, help="Optional target filter.")
    _add_common_flags(parser)
    args = parser.parse_args(argv)

    from fractalpus.bandwidth.btw_inbox import (
        format_btw_checkpoint_banner,
        list_btw_notes,
    )

    try:
        notes = list_btw_notes(
            repo_root=_resolve_repo_root(args.repo_root),
            inbox_path=_resolve_inbox_path(args.inbox_path),
            target=args.target,
        )
        banner = format_btw_checkpoint_banner(notes)
    except ValueError as exc:
        return _emit_error(str(exc), as_json=bool(args.json), exit_code=2)

    if args.json:
        _emit_json({"ok": True, "banner": banner, "notes": notes, "count": len(notes)})
    else:
        if banner:
            print(banner)
    return 0


def dispatch_btw(argv: list[str]) -> int:
    args = list(argv or [])
    if not args or args[0] in {"-h", "--help", "help"}:
        sys.stdout.write(_HELP_TEXT)
        return 0

    first = args[0]
    rest = args[1:]

    if first == "add":
        return _cmd_add(rest)
    if first == "list":
        return _cmd_list(rest)
    if first == "ack":
        return _cmd_ack(rest)
    if first == "resolve":
        return _cmd_resolve(rest)
    if first == "clear":
        return _cmd_clear(rest)
    if first == "decisions":
        return _cmd_decisions(rest)
    if first == "banner":
        return _cmd_banner(rest)

    if not first.startswith("-") and first not in _SUBCOMMANDS:
        return _cmd_add(args)

    return _emit_error(f"Unknown btw subcommand or option: {first}", as_json=("--json" in args), exit_code=2)


def cmd_btw(args: argparse.Namespace) -> int:
    return dispatch_btw(list(getattr(args, "btw_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_btw = subparsers.add_parser(
        "btw",
        add_help=False,
        help="Out-of-band BTW inbox (add, list, ack, resolve, clear, decisions, banner).",
    )
    p_btw.add_argument("btw_args", nargs=argparse.REMAINDER)
    p_btw.set_defaults(func=cmd_btw)
    return p_btw


COMMAND_SPEC = CommandSpec(
    name="btw",
    help="Out-of-band BTW inbox (add, list, ack, resolve, clear, decisions, banner).",
    register_parser=register_parser,
    handler=cmd_btw,
    passthrough=True,
    dispatch=dispatch_btw,
    group="coordination",
)
