"""Per-seat clipboard and Desktop-1 focus isolation guard.

Pure-stdlib policy layer that validates cross-seat clipboard namespace,
token, content-hash isolation, virtual desktop separation, and Desktop-1
focus non-interference. Fails closed on malformed telemetry or violations.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

_DEFAULT_PRIMARY_DESKTOP_IDS = frozenset(
    {
        "desktop-1",
        "default",
        "primary",
        "winsta0\\default",
    }
)


class ClipboardFocusIsolationError(ValueError):
    """Raised when clipboard/focus isolation verification fails closed."""

    def __init__(self, verdict: dict[str, Any], message: str | None = None) -> None:
        self.verdict = verdict
        codes = ", ".join(verdict.get("reason_codes", [])) or "unknown"
        count = len(verdict.get("violations", []))
        detail = message or (
            f"Clipboard/focus isolation guard failed closed ({count} violation(s): {codes})"
        )
        super().__init__(detail)


@dataclass(frozen=True)
class ClipboardFocusIsolationPolicy:
    """Configuration for cross-seat clipboard and focus isolation checks."""

    disallow_shared_clipboard_namespace: bool = True
    disallow_clipboard_hash_bleed: bool = True
    protect_primary_desktop: bool = True
    primary_desktop_ids: frozenset[str] = _DEFAULT_PRIMARY_DESKTOP_IDS
    disallow_cross_seat_focus_collision: bool = True
    allow_empty_clipboard_hash: bool = True


@dataclass(frozen=True)
class ClipboardFocusIsolationVerdict:
    """Deterministic structured verdict returned by ``evaluate_clipboard_focus_isolation``."""

    ok: bool
    isolated: bool
    violations: list[dict[str, Any]] = field(default_factory=list)
    seat_reports: list[dict[str, Any]] = field(default_factory=list)
    reason_codes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize verdict to a plain JSON-compatible dictionary."""
        return {
            "ok": self.ok,
            "isolated": self.isolated,
            "violations": list(self.violations),
            "seat_reports": list(self.seat_reports),
            "reason_codes": list(self.reason_codes),
        }


def _clean_nonempty_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _clean_optional_str(value: Any) -> tuple[bool, str | None]:
    if value is None:
        return True, None
    if not isinstance(value, str):
        return False, None
    stripped = value.strip()
    return True, (stripped if stripped else None)


def _clean_optional_bool(value: Any) -> tuple[bool, bool]:
    if value is None:
        return True, False
    if isinstance(value, bool):
        return True, value
    return False, False


def _clean_optional_focus_id(snapshot: dict[str, Any]) -> tuple[bool, str | None]:
    raw = snapshot.get("focused_hwnd")
    if raw is None:
        raw = snapshot.get("focus_window_id")
    if raw is None:
        return True, None
    if isinstance(raw, bool):
        return False, None
    if isinstance(raw, int):
        return (True, str(raw)) if raw > 0 else (True, None)
    if isinstance(raw, str):
        stripped = raw.strip()
        return True, (stripped if stripped else None)
    return False, None


def _add_seat_map(mapping: dict[str, set[str]], key: str | None, seat_id: str) -> None:
    if key:
        mapping.setdefault(key, set()).add(seat_id)


def evaluate_clipboard_focus_isolation(
    snapshots: Any,
    *,
    policy: ClipboardFocusIsolationPolicy | None = None,
) -> dict[str, Any]:
    """Evaluate cross-seat clipboard and Desktop-1 focus isolation."""
    pol = policy if policy is not None else ClipboardFocusIsolationPolicy()
    violations: list[dict[str, Any]] = []
    seat_reports: list[dict[str, Any]] = []

    if not isinstance(snapshots, list):
        violations.append(
            {
                "reason": "malformed_clipboard_focus_telemetry",
                "source": "clipboard_focus",
                "detail": "snapshots must be a list of dicts",
            }
        )
        verdict = ClipboardFocusIsolationVerdict(
            ok=False,
            isolated=False,
            violations=violations,
            seat_reports=seat_reports,
            reason_codes=["malformed_clipboard_focus_telemetry"],
        )
        return verdict.to_dict()

    primary_ids = frozenset(d.strip().lower() for d in pol.primary_desktop_ids if d.strip())
    namespace_to_seats: dict[str, set[str]] = {}
    token_to_seats: dict[str, set[str]] = {}
    hash_to_seats: dict[str, set[str]] = {}
    desktop_to_seats: dict[str, set[str]] = {}
    focus_to_seats: dict[str, set[str]] = {}
    parsed_seats: list[dict[str, Any]] = []

    for index, snapshot in enumerate(snapshots):
        if not isinstance(snapshot, dict):
            violations.append(
                {
                    "reason": "malformed_clipboard_focus_telemetry",
                    "source": "clipboard_focus",
                    "index": index,
                    "detail": "snapshot must be a dict",
                }
            )
            continue

        seat_id = _clean_nonempty_str(snapshot.get("seat_id"))
        desktop_id = _clean_nonempty_str(snapshot.get("desktop_id"))
        clipboard_namespace = _clean_nonempty_str(snapshot.get("clipboard_namespace"))
        token_ok, clipboard_token = _clean_optional_str(snapshot.get("clipboard_token"))
        hash_ok, clipboard_hash = _clean_optional_str(snapshot.get("clipboard_content_hash"))
        focus_desktop_ok, focus_desktop_id = _clean_optional_str(snapshot.get("focus_desktop_id"))
        primary_focused_ok, primary_desktop_focused = _clean_optional_bool(
            snapshot.get("primary_desktop_focused")
        )
        focus_stolen_ok, focus_stolen_from_primary = _clean_optional_bool(
            snapshot.get("focus_stolen_from_primary")
        )
        focus_id_ok, focus_id = _clean_optional_focus_id(snapshot)

        if (
            seat_id is None
            or desktop_id is None
            or clipboard_namespace is None
            or not token_ok
            or not hash_ok
            or not focus_desktop_ok
            or not primary_focused_ok
            or not focus_stolen_ok
            or not focus_id_ok
            or (not pol.allow_empty_clipboard_hash and clipboard_hash is None)
        ):
            violations.append(
                {
                    "reason": "malformed_clipboard_focus_telemetry",
                    "source": "clipboard_focus",
                    "index": index,
                    "seat_id": seat_id or "",
                    "detail": "missing required field or invalid field type",
                }
            )
            continue

        entry_violations: list[str] = []
        if pol.protect_primary_desktop:
            desktop_is_primary = desktop_id.lower() in primary_ids
            focus_is_primary = focus_desktop_id is not None and focus_desktop_id.lower() in primary_ids
            if (
                desktop_is_primary
                or focus_is_primary
                or primary_desktop_focused
                or focus_stolen_from_primary
            ):
                entry_violations.append("primary_desktop_focus_bleed")
                violations.append(
                    {
                        "reason": "primary_desktop_focus_bleed",
                        "source": "clipboard_focus",
                        "seat_id": seat_id,
                        "desktop_id": desktop_id,
                        "focus_desktop_id": focus_desktop_id,
                        "primary_desktop_focused": primary_desktop_focused,
                        "focus_stolen_from_primary": focus_stolen_from_primary,
                    }
                )

        _add_seat_map(namespace_to_seats, clipboard_namespace, seat_id)
        _add_seat_map(token_to_seats, clipboard_token, seat_id)
        _add_seat_map(hash_to_seats, clipboard_hash, seat_id)
        _add_seat_map(desktop_to_seats, desktop_id.lower(), seat_id)
        _add_seat_map(focus_to_seats, focus_id, seat_id)

        parsed_seats.append(
            {
                "seat_id": seat_id,
                "desktop_id": desktop_id,
                "clipboard_namespace": clipboard_namespace,
                "clipboard_token": clipboard_token,
                "clipboard_content_hash": clipboard_hash,
                "focus_desktop_id": focus_desktop_id,
                "focus_id": focus_id,
                "reasons": entry_violations,
            }
        )

    colliding_reasons_by_seat: dict[str, set[str]] = {}

    if pol.disallow_shared_clipboard_namespace:
        for namespace, seats in sorted(namespace_to_seats.items()):
            if len(seats) > 1:
                seat_ids = sorted(seats)
                violations.append(
                    {
                        "reason": "shared_clipboard_namespace",
                        "source": "clipboard_focus",
                        "clipboard_namespace": namespace,
                        "seat_ids": seat_ids,
                    }
                )
                for sid in seat_ids:
                    colliding_reasons_by_seat.setdefault(sid, set()).add(
                        "shared_clipboard_namespace"
                    )

    for token, seats in sorted(token_to_seats.items()):
        if len(seats) > 1:
            seat_ids = sorted(seats)
            violations.append(
                {
                    "reason": "shared_clipboard_token",
                    "source": "clipboard_focus",
                    "clipboard_token": token,
                    "seat_ids": seat_ids,
                }
            )
            for sid in seat_ids:
                colliding_reasons_by_seat.setdefault(sid, set()).add("shared_clipboard_token")

    if pol.disallow_clipboard_hash_bleed:
        for content_hash, seats in sorted(hash_to_seats.items()):
            if len(seats) > 1:
                seat_ids = sorted(seats)
                violations.append(
                    {
                        "reason": "clipboard_hash_bleed",
                        "source": "clipboard_focus",
                        "clipboard_content_hash": content_hash,
                        "seat_ids": seat_ids,
                    }
                )
                for sid in seat_ids:
                    colliding_reasons_by_seat.setdefault(sid, set()).add("clipboard_hash_bleed")

    for desktop_key, seats in sorted(desktop_to_seats.items()):
        if len(seats) > 1:
            seat_ids = sorted(seats)
            violations.append(
                {
                    "reason": "shared_virtual_desktop",
                    "source": "clipboard_focus",
                    "desktop_id": desktop_key,
                    "seat_ids": seat_ids,
                }
            )
            for sid in seat_ids:
                colliding_reasons_by_seat.setdefault(sid, set()).add("shared_virtual_desktop")

    if pol.disallow_cross_seat_focus_collision:
        for focus_id, seats in sorted(focus_to_seats.items()):
            if len(seats) > 1:
                seat_ids = sorted(seats)
                violations.append(
                    {
                        "reason": "cross_seat_focus_collision",
                        "source": "clipboard_focus",
                        "focused_hwnd": focus_id,
                        "seat_ids": seat_ids,
                    }
                )
                for sid in seat_ids:
                    colliding_reasons_by_seat.setdefault(sid, set()).add(
                        "cross_seat_focus_collision"
                    )

    for entry in parsed_seats:
        sid = entry["seat_id"]
        seat_reasons = sorted(set(entry["reasons"]) | colliding_reasons_by_seat.get(sid, set()))
        seat_ok = len(seat_reasons) == 0
        seat_reports.append(
            {
                "seat_id": sid,
                "desktop_id": entry["desktop_id"],
                "clipboard_namespace": entry["clipboard_namespace"],
                "status": "valid" if seat_ok else "invalid",
                "reason": seat_reasons[0] if seat_reasons else "ok",
                "reason_codes": seat_reasons,
                "isolated": seat_ok,
            }
        )

    reason_codes = sorted({str(v.get("reason", "")) for v in violations if v.get("reason")})
    ok = len(violations) == 0
    isolated = ok

    verdict = ClipboardFocusIsolationVerdict(
        ok=ok,
        isolated=isolated,
        violations=violations,
        seat_reports=seat_reports,
        reason_codes=reason_codes,
    )
    return verdict.to_dict()


def assert_clipboard_focus_isolated(
    snapshots: Any,
    *,
    policy: ClipboardFocusIsolationPolicy | None = None,
) -> dict[str, Any]:
    """Fail closed by raising ``ClipboardFocusIsolationError`` when isolation fails."""
    verdict = evaluate_clipboard_focus_isolation(snapshots, policy=policy)
    if not verdict["ok"] or not verdict["isolated"]:
        raise ClipboardFocusIsolationError(verdict)
    return verdict
