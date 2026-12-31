"""Gen-3 organ cell: ``desktop_pool_seat_scheduler`` — disjoint HDESK/Chrome-profile seat leases."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from fractalpus.desktop_pool import SeatPoolScheduler
from fractalpus.runtime.headroom_broker import CrossProjectHeadroomBroker

ORGAN_META: dict[str, Any] = {
    "name": "desktop_pool_seat_scheduler",
    "description": "Disjoint virtual desktop (HDESK 2..N) and isolated Chrome-profile seat-pool lease scheduler",
    "priority": 57,
    "tags": ("desktop_pool", "seat_scheduler", "hdesk", "headroom"),
}

_REGISTRY_LOCK = threading.RLock()
_SCHEDULERS: dict[tuple[str, str], SeatPoolScheduler] = {}


def _get_scheduler(
    repo_root: Path,
    session_id: str,
    *,
    reset: bool = False,
) -> SeatPoolScheduler:
    key = (str(repo_root), session_id)
    with _REGISTRY_LOCK:
        if reset or key not in _SCHEDULERS:
            state_dir = repo_root / ".ops" / "desktop_pool" / session_id
            broker = CrossProjectHeadroomBroker(
                state_file=state_dir / "headroom_broker_state.json",
            )
            _SCHEDULERS[key] = SeatPoolScheduler(
                headroom_broker=broker,
                profile_root=state_dir / "chrome_profiles",
                workspace=f"desktop_pool:{session_id}",
            )
        return _SCHEDULERS[key]


def handle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Dispatch desktop-pool seat scheduler actions (status/snapshot, acquire, release)."""
    action = str(args.get("action", "status") or "status").strip().lower()
    session_id = str(args.get("session_id", "default") or "default")
    reset = bool(args.get("reset", False))
    scheduler = _get_scheduler(repo_root, session_id, reset=reset)

    if action in ("status", "snapshot"):
        snapshot = scheduler.pool_snapshot()
        return {
            "ok": True,
            "organ": ORGAN_META["name"],
            "action": action,
            "snapshot": snapshot.to_dict(),
            "repo_root": str(repo_root),
        }

    if action == "acquire":
        agent_id = args.get("agent_id")
        if not isinstance(agent_id, str) or not agent_id.strip():
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "action": "acquire",
                "error": "agent_id must be a non-empty string",
                "repo_root": str(repo_root),
            }
        result = scheduler.acquire_seat(
            agent_id,
            requested_desktop_index=args.get("requested_desktop_index"),
            requested_hdesk_uri=args.get("requested_hdesk_uri"),
            requested_chrome_profile=args.get("requested_chrome_profile"),
            provider=args.get("provider"),
            wait_age_seconds=float(args.get("wait_age_seconds", 0.0)),
        )
        return {
            "ok": result.ok,
            "organ": ORGAN_META["name"],
            "action": "acquire",
            "result": result.to_dict(),
            "repo_root": str(repo_root),
        }

    if action == "release":
        target = args.get("seat_id") or args.get("agent_id")
        if not isinstance(target, str) or not target.strip():
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "action": "release",
                "error": "seat_id or agent_id must be a non-empty string",
                "repo_root": str(repo_root),
            }
        receipt = scheduler.release_seat(target)
        return {
            "ok": bool(receipt.get("ok")),
            "organ": ORGAN_META["name"],
            "action": "release",
            "receipt": receipt,
            "repo_root": str(repo_root),
        }

    return {
        "ok": False,
        "organ": ORGAN_META["name"],
        "error": f"Unknown desktop_pool_seat_scheduler action: {action!r}",
        "repo_root": str(repo_root),
    }
