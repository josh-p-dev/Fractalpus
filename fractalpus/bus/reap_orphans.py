"""Cellular registration for the reap-orphans subcommand."""
from __future__ import annotations

import json
import pathlib
from typing import Any

from fractalpus.bus import register_bus_command, resolve_org_bus

_TERMINAL_STATUSES = frozenset({"retired", "archived", "completed", "done"})
_PROTECTED_LEVELS = frozenset({"L0", "L1"})


def _load_cards(org_bus: Any, *, shifts_dir: str = "", repo_root: str = "") -> list[dict[str, Any]]:
    loader = getattr(org_bus, "_load_shift_cards", None)
    if callable(loader):
        try:
            cards = loader(shifts_dir=shifts_dir, repo_root=repo_root)
            if isinstance(cards, list):
                return [c for c in cards if isinstance(c, dict)]
        except TypeError:
            try:
                cards = loader(repo_root=repo_root)
                if isinstance(cards, list):
                    return [c for c in cards if isinstance(c, dict)]
            except Exception:
                pass
        except Exception:
            pass

    resolver = getattr(org_bus, "_resolve_shifts_dirs", None)
    dirs: list[pathlib.Path] = []
    if callable(resolver):
        try:
            resolved = resolver(shifts_dir=shifts_dir, repo_root=repo_root)
            dirs = [pathlib.Path(d) for d in (resolved or [])]
        except Exception:
            dirs = []
    elif shifts_dir:
        dirs = [pathlib.Path(shifts_dir)]
    elif repo_root:
        dirs = [pathlib.Path(repo_root) / ".ops" / "shifts"]

    cards: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for d in dirs:
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.json")):
            key = str(p.resolve()) if p.exists() else str(p)
            if key in seen_paths:
                continue
            seen_paths.add(key)
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    cards.append(data)
            except Exception:
                continue
    return cards


def _card_cid(card: dict[str, Any]) -> str:
    return str(card.get("conversation_id") or card.get("cid") or "").strip()


def _card_parent_cid(card: dict[str, Any]) -> str:
    return str(card.get("parent_conversation_id") or card.get("parent_cid") or "").strip()


def _card_level(card: dict[str, Any]) -> str:
    return str(card.get("level") or "").strip().upper()


def _card_title(card: dict[str, Any]) -> str:
    return str(card.get("title") or "").strip()


def _is_terminal_card(card: dict[str, Any]) -> bool:
    if bool(card.get("retired")) or bool(card.get("archived")):
        return True
    if card.get("active") is False:
        return True
    status = str(card.get("status") or "").strip().lower()
    if status in _TERMINAL_STATUSES:
        return True
    if _card_title(card).startswith("[SHIFT-ENDED]"):
        return True
    return False


def sweep_orphans(
    *,
    shifts_dir: str = "",
    repo_root: str = "",
    dry_run: bool = False,
    max_age_hours: float = 24.0,
    org_bus_mod: Any = None,
) -> dict[str, Any]:
    """Unpin and archive orphaned non-L0/L1 conversations."""
    _ = max_age_hours  # Reserved for stale-age heuristics.
    org_bus = resolve_org_bus(org_bus_mod)
    cards = _load_cards(org_bus, shifts_dir=shifts_dir, repo_root=repo_root)

    retired_cids: set[str] = set()
    for card in cards:
        cid = _card_cid(card)
        if cid and _is_terminal_card(card):
            retired_cids.add(cid)

    candidates: list[dict[str, Any]] = []
    seen_candidates: set[str] = set()
    skipped_protected = 0

    for card in cards:
        cid = _card_cid(card)
        if not cid or cid in seen_candidates:
            continue
        if bool(card.get("archived")):
            continue
        level = _card_level(card)
        if level in _PROTECTED_LEVELS:
            skipped_protected += 1
            continue

        parent_cid = _card_parent_cid(card)
        parent_retired = bool(parent_cid and parent_cid in retired_cids)
        self_terminal = (
            bool(card.get("retired"))
            or bool(card.get("done_sentinel"))
            or _card_title(card).startswith("[SHIFT-ENDED]")
        )
        if not (parent_retired or self_terminal):
            continue

        seen_candidates.add(cid)
        candidates.append(
            {
                "conversation_id": cid,
                "slot": str(card.get("slot") or ""),
                "level": level,
                "parent_conversation_id": parent_cid,
                "reason": "parent_retired" if parent_retired else "terminal_card",
            }
        )

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "scanned": len(cards),
            "orphans_found": len(candidates),
            "reaped": [],
            "would_reap": candidates,
            "skipped_protected": skipped_protected,
            "errors": [],
        }

    reaped: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    apply_pin = getattr(org_bus, "_apply_conversation_pin", None)

    for cand in candidates:
        cid = cand["conversation_id"]
        if not callable(apply_pin):
            errors.append({"conversation_id": cid, "error": "_apply_conversation_pin unavailable"})
            continue
        try:
            apply_pin(cid, pinned=False, archived=True)
            reaped.append(cand)
        except Exception as exc:
            errors.append({"conversation_id": cid, "error": str(exc)})

    return {
        "ok": True,
        "dry_run": False,
        "scanned": len(cards),
        "orphans_found": len(candidates),
        "reaped": reaped,
        "would_reap": [],
        "skipped_protected": skipped_protected,
        "errors": errors,
    }


def _cmd_reap_orphans(args: Any) -> int:
    result = sweep_orphans(
        shifts_dir=getattr(args, "shifts_dir", ""),
        repo_root=getattr(args, "repo_root", ""),
        dry_run=bool(getattr(args, "dry_run", False)),
        max_age_hours=float(getattr(args, "max_age_hours", 24.0)),
    )
    print(json.dumps(result, indent=2))
    return 0


@register_bus_command(
    ("reap-orphans",),
    help="Unpin and archive orphaned L2/L3/sniper/trial chats",
)
def register_reap_orphans_commands(subparsers: Any, org_bus_mod: Any = None) -> None:
    _ = org_bus_mod
    p = subparsers.add_parser(
        "reap-orphans",
        allow_abbrev=False,
        help="Unpin and archive orphaned L2/L3/sniper/trial chats",
    )
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--shifts-dir", default="")
    p.add_argument("--repo-root", default="")
    p.add_argument(
        "--max-age-hours",
        type=float,
        default=24.0,
        help="Consider terminal/stale non-L0/L1 cards older than this many hours",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="No-op compat flag; stdout is always JSON",
    )
    p.set_defaults(func=_cmd_reap_orphans)
