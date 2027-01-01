"""Bus command cell: wake — post-restart liveness wake across active shift cards."""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from typing import Any

from fractalpus.bus import BusCommandSpec, register_bus_command, resolve_org_bus
from fractalpus.bus.stalled_child_auto_nudge import nudge_stalled_children

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_CARD_TERMINAL_STATUSES = frozenset({"retired", "archived", "completed", "done", "ended", "closed"})
_DEFAULT_WAKE_MESSAGE = (
    "[BUS-WAKE] Post-restart liveness ping: confirm active status and resume your assigned work."
)


def _is_skip_filename(name: str) -> bool:
    lower = pathlib.Path(name).name.lower()
    return (
        lower in {"manifest.json", "index.json", "bus_directory.json", "directory.json"}
        or lower.endswith(("_manifest.json", ".staleness.json"))
    )


def _is_active_card(card: dict[str, Any]) -> bool:
    if bool(card.get("retired")) or bool(card.get("archived")) or card.get("active") is False:
        return False
    status = str(card.get("status") or "").strip().lower()
    if status in _CARD_TERMINAL_STATUSES:
        return False
    title = str(card.get("title") or "").strip()
    return not title.startswith("[SHIFT-ENDED]")


def _discover_active_cards(
    *,
    shifts_dir: str = "",
    repo_root: str = "",
    errors: list[dict[str, str]] | None = None,
) -> list[dict[str, str]]:
    effective_repo = (
        pathlib.Path(repo_root).resolve()
        if str(repo_root or "").strip()
        else pathlib.Path.cwd().resolve()
    )
    resolved_shifts = (
        pathlib.Path(shifts_dir).resolve()
        if str(shifts_dir or "").strip()
        else (effective_repo / ".ops" / "shifts")
    )
    scan_dirs: list[pathlib.Path] = []
    active_dir = resolved_shifts / "active"
    if active_dir.is_dir():
        scan_dirs.append(active_dir)
    if resolved_shifts.is_dir():
        scan_dirs.append(resolved_shifts)

    seen_cids: set[str] = set()
    targets: list[dict[str, str]] = []
    for sdir in scan_dirs:
        try:
            files = sorted(sdir.glob("*.json"))
        except OSError as exc:
            if errors is not None:
                errors.append({"card_file": str(sdir), "error": f"scan_failed: {exc}"})
            continue
        for path in files:
            if not path.is_file() or _is_skip_filename(path.name):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as exc:
                if errors is not None:
                    errors.append({"card_file": str(path), "error": f"invalid_card: {exc}"})
                continue
            if not isinstance(data, dict):
                if errors is not None:
                    errors.append({"card_file": str(path), "error": "card_not_object"})
                continue
            if not _is_active_card(data):
                continue
            cid = str(data.get("conversation_id") or data.get("cid") or "").strip()
            if not cid or not _UUID_RE.match(cid) or cid in seen_cids:
                continue
            seen_cids.add(cid)
            targets.append(
                {
                    "conversation_id": cid,
                    "slot": str(data.get("slot") or "").strip(),
                    "level": str(data.get("level") or data.get("role_level") or "").strip().upper(),
                    "title": str(data.get("title") or "").strip()[:120],
                    "card_file": str(path),
                }
            )
    return targets


def wake_active_conversations(
    *,
    repo_root: str = "",
    shifts_dir: str = "",
    dry_run: bool = False,
    message: str = "",
    exclude_cids: list[str] | set[str] | None = None,
    stalled_only: bool = False,
    stall_seconds: float = 900.0,
    cooldown_seconds: float = 600.0,
    receipt_path: str = "",
    org_bus_mod: Any = None,
) -> dict[str, Any]:
    """Send a post-restart liveness wake ping to active shift cards with per-card error isolation."""
    if stalled_only:
        return nudge_stalled_children(
            repo_root=repo_root,
            shifts_dir=shifts_dir,
            stall_seconds=stall_seconds,
            cooldown_seconds=cooldown_seconds,
            dry_run=dry_run,
            message=message,
            exclude_cids=exclude_cids,
            receipt_path=receipt_path,
            org_bus_mod=org_bus_mod,
        )
    ob = resolve_org_bus(org_bus_mod)
    excluded = {str(c).strip() for c in (exclude_cids or ()) if str(c).strip()}
    wake_text = str(message or "").strip() or _DEFAULT_WAKE_MESSAGE
    discovery_errors: list[dict[str, str]] = []
    targets = _discover_active_cards(
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        errors=discovery_errors,
    )

    woken: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []

    for target in targets:
        cid = target["conversation_id"]
        if cid in excluded:
            skipped.append({"conversation_id": cid, "reason": "excluded"})
            continue
        if dry_run:
            woken.append({**target, "dry_run": True, "sent": False})
            continue
        try:
            receipt = ob.send_conversation_message(cid, wake_text)
            if isinstance(receipt, dict) and (
                (receipt.get("sent") is False and not receipt.get("queued"))
                or receipt.get("ok") is False
            ):
                errors.append(
                    {
                        "conversation_id": cid,
                        "error": str(receipt.get("error") or "send_failed"),
                    }
                )
            else:
                woken.append({**target, "dry_run": False, "sent": True, "receipt": receipt})
        except Exception as exc:  # noqa: BLE001 - per-conversation isolation
            errors.append({"conversation_id": cid, "error": str(exc)})

    return {
        "ok": not errors,
        "action": "wake",
        "dry_run": bool(dry_run),
        "total_targets": len(targets),
        "woken_count": len(woken),
        "woken": woken,
        "skipped": skipped,
        "errors": errors,
        "discovery_errors": discovery_errors,
    }


def _cmd_wake(args: argparse.Namespace) -> int:
    all_active = bool(getattr(args, "all_active", False))
    stalled_only = bool(getattr(args, "stalled_only", False))
    if not all_active and not stalled_only:
        print(
            json.dumps(
                {
                    "ok": False,
                    "action": "wake",
                    "error": "Provide --all-active or --stalled-only to wake shift cards.",
                }
            ),
            file=sys.stderr,
            flush=True,
        )
        return 2
    result = wake_active_conversations(
        repo_root=str(getattr(args, "repo_root", "") or ""),
        shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
        dry_run=bool(getattr(args, "dry_run", False)),
        message=str(getattr(args, "message", "") or ""),
        exclude_cids=list(getattr(args, "exclude", None) or []),
        stalled_only=stalled_only,
        stall_seconds=float(getattr(args, "stall_seconds", 900.0)),
        cooldown_seconds=float(getattr(args, "cooldown_seconds", 600.0)),
        receipt_path=str(getattr(args, "receipt_path", "") or ""),
    )
    stream = sys.stdout if result.get("ok") else sys.stderr
    print(json.dumps(result, indent=2), file=stream, flush=True)
    return 0 if result.get("ok") else 1


@register_bus_command("wake", help="Post-restart liveness wake across active shift cards.")
def register_wake_commands(subparsers: Any, org_bus_mod: Any = None) -> None:
    _ = org_bus_mod
    p_wake = subparsers.add_parser(
        "wake",
        allow_abbrev=False,
        help="Send a post-restart liveness wake ping to active shift cards.",
    )
    p_wake.add_argument(
        "--all-active",
        action="store_true",
        help="Wake all active (non-retired, non-archived) shift cards",
    )
    p_wake.add_argument(
        "--stalled-only",
        action="store_true",
        help="Detect and nudge only stalled/silent active shift cards",
    )
    p_wake.add_argument(
        "--stall-seconds",
        type=float,
        default=900.0,
        help="Heartbeat age threshold in seconds before a card is considered stalled",
    )
    p_wake.add_argument(
        "--cooldown-seconds",
        type=float,
        default=600.0,
        help="Per-card cooldown in seconds between repeated auto-nudges",
    )
    p_wake.add_argument(
        "--receipt-path",
        default="",
        help="Optional override path for the atomic stalled-child nudge receipt JSON",
    )
    p_wake.add_argument("--dry-run", action="store_true", help="List wake targets without sending messages")
    p_wake.add_argument("--message", default="", help="Custom wake ping message")
    p_wake.add_argument("--exclude", action="append", default=[], help="Conversation ID to skip (repeatable)")
    p_wake.add_argument("--repo-root", default="", help="Repository root for shift card discovery")
    p_wake.add_argument("--shifts-dir", default="", help="Optional override shifts directory")
    p_wake.add_argument("--json", action="store_true", help="No-op compat flag; stdout is always JSON")
    p_wake.set_defaults(func=_cmd_wake)


BUS_COMMAND_SPEC = BusCommandSpec(
    names=("wake",),
    register=register_wake_commands,
    help="Post-restart liveness wake across active shift cards",
)
