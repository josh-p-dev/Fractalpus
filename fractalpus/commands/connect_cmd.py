"""Self-registering cellular CLI for cross-harness connect bridge.

Exposes ``fractalpus connect`` with subcommands:
- ``detect``: detect available coding harnesses on this host
- ``status``: inspect connect bridge status and recent receipts
- ``bridge``: dispatch a task across supported coding harnesses
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.connect_bridge import SUPPORTED_HARNESSES

__all__ = ["COMMAND_SPEC", "cmd_connect", "register_connect_parser"]

_HARNESS_CHOICES = SUPPORTED_HARNESSES


def _emit(payload: Any, *, as_json: bool, lines: list[str] | None = None) -> None:
    if as_json:
        print(json.dumps(payload, indent=2))
        return
    if lines:
        for line in lines:
            print(line)
    else:
        print(json.dumps(payload, indent=2))


def _handle_detect(args: argparse.Namespace) -> int:
    from fractalpus.connect_bridge import SUPPORTED_HARNESSES, detect_harnesses

    raw_harnesses = detect_harnesses()
    harnesses = [
        item.to_dict() if hasattr(item, "to_dict") else dict(item)
        for item in raw_harnesses
    ]
    available = [item for item in harnesses if item.get("available")]
    payload: dict[str, Any] = {
        "harnesses": harnesses,
        "available_count": len(available),
        "supported_harnesses": list(SUPPORTED_HARNESSES),
    }
    lines: list[str] = []
    for item in harnesses:
        name = item.get("harness") or "unknown"
        is_avail = bool(item.get("available"))
        tag = "[OK]" if is_avail else "[MISSING]"
        detail = item.get("executable_path") or item.get("notes") or ""
        suffix = f" ({detail})" if detail else ""
        lines.append(f"{tag} {name}{suffix}")
    lines.append(f"Available: {len(available)}/{len(harnesses)}")
    _emit(payload, as_json=bool(args.json), lines=lines)
    return 0


def _handle_status(args: argparse.Namespace) -> int:
    from fractalpus.connect_bridge import get_bridge_status

    output_dir = Path(args.output_dir) if args.output_dir else None
    status = get_bridge_status(output_dir=output_dir)
    supported = status.get("supported_harnesses") or []
    available = status.get("available_harnesses") or []
    lines = [
        f"Available harnesses: {status.get('available_count', 0)}/{len(supported)}"
        + (f" ({', '.join(available)})" if available else ""),
    ]
    if status.get("output_dir"):
        lines.append(f"Output dir: {status['output_dir']}")
        lines.append(f"Receipt exists: {bool(status.get('receipt_exists'))}")
        receipt = status.get("receipt")
        if isinstance(receipt, dict):
            lines.append(f"Receipt status: {receipt.get('status', 'unknown')}")
        if status.get("receipt_error"):
            lines.append(f"Receipt error: {status['receipt_error']}")
    _emit(status, as_json=bool(args.json), lines=lines)
    return 0


def _handle_bridge(args: argparse.Namespace) -> int:
    from fractalpus.connect_bridge import bridge_dispatch

    out_dir = (
        Path(args.output_dir)
        if args.output_dir
        else Path.cwd() / ".ops" / "connect_bridge" / (args.slot or args.harness)
    )
    receipt = bridge_dispatch(
        args.harness,
        args.prompt,
        output_dir=out_dir,
        slot=args.slot,
        epic=args.epic,
        issue=args.issue,
        dry_run=bool(args.dry_run),
    )
    status = receipt.get("status", "unknown")
    exit_code = receipt.get("exit_code")
    receipt_path = receipt.get("receipt_path") or str(out_dir)
    command = receipt.get("command")
    cmd_str = " ".join(str(part) for part in command) if isinstance(command, list) else str(command or "")
    lines = [
        f"Status: {status}",
        f"Exit code: {exit_code}",
        f"Receipt: {receipt_path}",
    ]
    if cmd_str:
        lines.append(f"Command: {cmd_str}")
    _emit(receipt, as_json=bool(args.json), lines=lines)
    return 0 if status in ("dry_run", "completed") else 1


def _handle_heal(args: argparse.Namespace) -> int:
    from fractalpus.scale_ops import heal_git_locks, resolve_mechanical_conflicts

    repo_path = Path(args.repo) if args.repo else Path.cwd()
    lock_report = heal_git_locks(
        repo_path,
        stale_after_seconds=float(args.stale_after),
        dry_run=bool(args.dry_run),
    )
    payload: dict[str, Any] = {
        "repo_path": str(repo_path),
        "dry_run": bool(args.dry_run),
        "lock_heal": lock_report.to_dict(),
    }
    lines = [
        f"Lock heal: removed={lock_report.removed_count} skipped={lock_report.skipped_count} errors={lock_report.error_count}",
    ]
    if args.autorebase:
        rebase_receipt = resolve_mechanical_conflicts(
            repo_path,
            dry_run=bool(args.dry_run),
        )
        payload["autorebase"] = rebase_receipt.to_dict()
        lines.append(
            f"Autorebase: resolved={rebase_receipt.resolved_count} skipped={rebase_receipt.skipped_count} unchanged={rebase_receipt.unchanged_count}",
        )
    _emit(payload, as_json=bool(args.json), lines=lines)
    return 0 if lock_report.error_count == 0 else 1


def cmd_connect(args: argparse.Namespace) -> int:
    action = getattr(args, "connect_action", None)
    if action == "detect":
        return _handle_detect(args)
    if action == "status":
        return _handle_status(args)
    if action == "bridge":
        return _handle_bridge(args)
    if action == "heal":
        return _handle_heal(args)
    print("Usage: fractalpus connect {detect,status,bridge,heal}", file=sys.stderr)
    return 2


def register_connect_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_connect = subparsers.add_parser(
        "connect",
        help="Detect harnesses, inspect bridge status, and dispatch tasks across coding harnesses.",
    )
    p_connect.set_defaults(func=cmd_connect)
    sub = p_connect.add_subparsers(dest="connect_action", metavar="<action>")

    # detect
    p_detect = sub.add_parser("detect", help="Detect available coding harnesses.")
    p_detect.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_detect.set_defaults(func=cmd_connect)

    # status
    p_status = sub.add_parser("status", help="Inspect connect bridge status.")
    p_status.add_argument("--output-dir", default=None, help="Optional bridge output directory.")
    p_status.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_status.set_defaults(func=cmd_connect)

    # bridge
    p_bridge = sub.add_parser("bridge", help="Dispatch a task to a target coding harness.")
    p_bridge.add_argument(
        "--harness",
        required=True,
        choices=_HARNESS_CHOICES,
        help="Target coding harness.",
    )
    p_bridge.add_argument("--prompt", required=True, help="Task prompt text to dispatch.")
    p_bridge.add_argument("--output-dir", default=None, help="Optional output directory for receipts.")
    p_bridge.add_argument("--slot", default=None, help="Optional slot identifier.")
    p_bridge.add_argument("--epic", default=None, help="Optional epic identifier.")
    p_bridge.add_argument("--issue", default=None, help="Optional issue identifier.")
    p_bridge.add_argument("--dry-run", action="store_true", help="Preview command without executing.")
    p_bridge.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_bridge.set_defaults(func=cmd_connect)

    # heal
    p_heal = sub.add_parser("heal", help="Heal stale Git locks and optionally autorebase mechanical conflicts.")
    p_heal.add_argument("--repo", default=None, help="Repository or worktree path (defaults to cwd).")
    p_heal.add_argument("--stale-after", type=float, default=120.0, help="Stale lock age threshold in seconds.")
    p_heal.add_argument("--autorebase", action="store_true", help="Also resolve mechanical lockfile/managed-doc conflicts.")
    p_heal.add_argument("--dry-run", action="store_true", help="Report actions without modifying files.")
    p_heal.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_heal.set_defaults(func=cmd_connect)

    return p_connect


COMMAND_SPEC = CommandSpec(
    name="connect",
    help="Detect harnesses, inspect bridge status, and dispatch tasks across coding harnesses.",
    register_parser=register_connect_parser,
    handler=cmd_connect,
    group="bridges",
)
