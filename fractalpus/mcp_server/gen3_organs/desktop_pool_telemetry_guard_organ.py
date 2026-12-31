"""Gen-3 organ cell: ``desktop_pool_telemetry_guard`` — mosaic pool telemetry & Desktop-1 guard."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from fractalpus.desktop_pool.pool_telemetry_guard import (
    CapturePathViolationError,
    DesktopPoolTelemetryGuard,
    validate_capture_path,
)

ORGAN_META: dict[str, Any] = {
    "name": "desktop_pool_telemetry_guard",
    "description": (
        "Watchable mosaic pool telemetry aggregator, Desktop-1 non-interference guard, "
        "and fail-closed local capture privacy rail"
    ),
    "priority": 57,
    "tags": ("desktop_pool", "telemetry", "desktop1_guard", "privacy_rail"),
}

_REGISTRY_LOCK = threading.RLock()
_GUARDS: dict[tuple[str, str], DesktopPoolTelemetryGuard] = {}


def _get_guard(repo_root: Path, session_id: str, *, reset: bool = False) -> DesktopPoolTelemetryGuard:
    key = (str(repo_root), session_id)
    with _REGISTRY_LOCK:
        if reset or key not in _GUARDS:
            _GUARDS[key] = DesktopPoolTelemetryGuard()
        return _GUARDS[key]


def handle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Dispatch mosaic pool telemetry, Desktop-1 guard, and capture privacy rail actions."""
    action = str(args.get("action", "status") or "status").strip().lower()
    session_id = str(args.get("session_id", "default") or "default")
    reset = bool(args.get("reset", False))
    guard = _get_guard(repo_root, session_id, reset=reset)

    if action == "status":
        telemetry = guard.aggregate_telemetry()
        return {
            "ok": True,
            "organ": ORGAN_META["name"],
            "action": "status",
            "overall_status": telemetry["overall_status"],
            "total_seats": telemetry["total_seats"],
            "healthy_seats": telemetry["healthy_seats"],
            "desktop1_compliant": telemetry["desktop1_compliant"],
            "focus_steal_count": telemetry["focus_steal_count"],
            "human_yield_count": telemetry["human_yield_count"],
            "plain_english_summary": guard.render_plain_english_summary(),
            "repo_root": str(repo_root),
        }

    if action == "summary":
        telemetry = guard.aggregate_telemetry()
        return {
            "ok": True,
            "organ": ORGAN_META["name"],
            "action": "summary",
            "telemetry": telemetry,
            "plain_english_summary": guard.render_plain_english_summary(),
            "repo_root": str(repo_root),
        }

    if action == "record_seat":
        seat_id = args.get("seat_id")
        desktop_id = args.get("desktop_id")
        if not isinstance(seat_id, str) or not seat_id.strip():
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "error": "seat_id must be a non-empty string",
                "repo_root": str(repo_root),
            }
        if not isinstance(desktop_id, str) or not desktop_id.strip():
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "error": "desktop_id must be a non-empty string",
                "repo_root": str(repo_root),
            }
        actions_completed = args.get("actions_completed", 0)
        latency_ms = args.get("latency_ms", 0.0)
        if not isinstance(actions_completed, int) or isinstance(actions_completed, bool):
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "error": "actions_completed must be an integer",
                "repo_root": str(repo_root),
            }
        if not isinstance(latency_ms, (int, float)) or isinstance(latency_ms, bool):
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "error": "latency_ms must be a number",
                "repo_root": str(repo_root),
            }
        try:
            snapshot = guard.record_seat(
                seat_id=seat_id,
                desktop_id=desktop_id,
                status=str(args.get("status", "healthy") or "healthy"),
                actions_completed=actions_completed,
                latency_ms=float(latency_ms),
                last_heartbeat_ts=args.get("last_heartbeat_ts"),
                active_task=str(args.get("active_task", "") or ""),
            )
        except ValueError as exc:
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "error": str(exc),
                "repo_root": str(repo_root),
            }
        return {
            "ok": True,
            "organ": ORGAN_META["name"],
            "action": "record_seat",
            "seat": snapshot.to_dict(),
            "repo_root": str(repo_root),
        }

    if action == "record_focus_event":
        desktop_id = args.get("desktop_id")
        event_type = args.get("event_type")
        if not isinstance(desktop_id, str) or not desktop_id.strip():
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "error": "desktop_id must be a non-empty string",
                "repo_root": str(repo_root),
            }
        if not isinstance(event_type, str) or not event_type.strip():
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "error": "event_type must be a non-empty string",
                "repo_root": str(repo_root),
            }
        receipt = guard.record_focus_event(
            desktop_id=desktop_id,
            event_type=event_type,
            seat_id=str(args.get("seat_id", "") or ""),
            detail=str(args.get("detail", "") or ""),
            timestamp=args.get("timestamp"),
        )
        telemetry = guard.aggregate_telemetry()
        return {
            "ok": True,
            "organ": ORGAN_META["name"],
            "action": "record_focus_event",
            "receipt": receipt.to_dict(),
            "desktop1_compliant": telemetry["desktop1_compliant"],
            "focus_steal_count": telemetry["focus_steal_count"],
            "alerts": telemetry["alerts"],
            "repo_root": str(repo_root),
        }

    if action == "validate_capture_path":
        raw_path = args.get("path")
        allowed_external_roots = args.get("allowed_external_roots")
        try:
            resolved = validate_capture_path(
                raw_path,
                repo_root=repo_root,
                allowed_external_roots=allowed_external_roots,
            )
        except CapturePathViolationError as exc:
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "action": "validate_capture_path",
                "allowed": False,
                "reason": exc.reason,
                "error": str(exc),
                "repo_root": str(repo_root),
            }
        return {
            "ok": True,
            "organ": ORGAN_META["name"],
            "action": "validate_capture_path",
            "allowed": True,
            "resolved_path": str(resolved),
            "repo_root": str(repo_root),
        }

    return {
        "ok": False,
        "organ": ORGAN_META["name"],
        "error": f"Unknown desktop_pool_telemetry_guard action: {action!r}",
        "repo_root": str(repo_root),
    }
