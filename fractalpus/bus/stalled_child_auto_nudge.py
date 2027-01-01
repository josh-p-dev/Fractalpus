"""Proactive stalled-child auto-nudge & recovery heartbeat cell (BG-1 #8165).

Single-pass, event-driven detector for stalled/silent shift-card lanes with
per-card cooldown deduplication, per-card error isolation, and atomic JSON
receipt persistence. Zero polling loops and zero invented concurrency caps.
"""

from __future__ import annotations

import json
import pathlib
import re
from datetime import datetime, timezone
from typing import Any

from fractalpus.bus import resolve_org_bus
from fractalpus.fs_atomic import atomic_write_json

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_CARD_TERMINAL_STATUSES = frozenset(
    {"retired", "archived", "completed", "done", "ended", "closed"}
)
_TIMESTAMP_FIELDS = (
    "last_heartbeat_utc",
    "heartbeat_utc",
    "updated_utc",
    "updated_at",
    "created_utc",
    "launched_utc",
)
_DEFAULT_STALL_SECONDS = 900.0
_DEFAULT_COOLDOWN_SECONDS = 600.0
_DEFAULT_RECEIPT_NAME = "stalled_child_nudge_receipt.json"
_DEFAULT_NUDGE_TEMPLATE = (
    "[BUS-AUTO-NUDGE] Stalled-child recovery ping ({age_s}s since last heartbeat): "
    "report active status, blockers, or DONE.json receipt."
)


def _is_skip_filename(name: str) -> bool:
    lower = pathlib.Path(name).name.lower()
    return lower in {
        "manifest.json",
        "index.json",
        "bus_directory.json",
        "directory.json",
        _DEFAULT_RECEIPT_NAME,
    } or lower.endswith(("_manifest.json", ".staleness.json"))


def _is_active_card(card: dict[str, Any]) -> bool:
    if bool(card.get("retired")) or bool(card.get("archived")) or card.get("active") is False:
        return False
    status = str(card.get("status") or "").strip().lower()
    if status in _CARD_TERMINAL_STATUSES:
        return False
    title = str(card.get("title") or "").strip()
    return not title.startswith("[SHIFT-ENDED]")


def _parse_timestamp_utc(value: Any) -> datetime | None:
    """Parse an ISO-8601 string or epoch number into a timezone-aware UTC datetime."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_card_heartbeat(
    card: dict[str, Any],
    card_path: pathlib.Path,
) -> tuple[datetime, str]:
    """Return ``(heartbeat_dt_utc, source_field)`` with file mtime fallback."""
    for field in _TIMESTAMP_FIELDS:
        parsed = _parse_timestamp_utc(card.get(field))
        if parsed is not None:
            return parsed, field
    mtime = card_path.stat().st_mtime
    return datetime.fromtimestamp(mtime, tz=timezone.utc), "mtime"


def _resolve_shifts_dir(repo_root: str = "", shifts_dir: str = "") -> pathlib.Path:
    if str(shifts_dir or "").strip():
        return pathlib.Path(shifts_dir).resolve()
    effective_repo = (
        pathlib.Path(repo_root).resolve()
        if str(repo_root or "").strip()
        else pathlib.Path.cwd().resolve()
    )
    return effective_repo / ".ops" / "shifts"


def _load_previous_nudges(receipt_path: pathlib.Path) -> dict[str, str]:
    """Load per-CID ``last_nudged_utc`` history from an existing receipt JSON."""
    if not receipt_path.is_file():
        return {}
    try:
        data = json.loads(receipt_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    history = data.get("last_nudged_utc_by_cid")
    if not isinstance(history, dict):
        return {}
    return {
        str(k).strip(): str(v).strip()
        for k, v in history.items()
        if str(k).strip() and str(v).strip()
    }


def detect_stalled_children(
    *,
    repo_root: str = "",
    shifts_dir: str = "",
    stall_seconds: float = _DEFAULT_STALL_SECONDS,
    now_utc: datetime | None = None,
    errors: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Scan active shift cards once and return those whose heartbeat age >= stall_seconds."""
    resolved_shifts = _resolve_shifts_dir(repo_root=repo_root, shifts_dir=shifts_dir)
    ref_now = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    threshold_s = max(0.0, float(stall_seconds))

    scan_dirs: list[pathlib.Path] = []
    active_dir = resolved_shifts / "active"
    if active_dir.is_dir():
        scan_dirs.append(active_dir)
    if resolved_shifts.is_dir():
        scan_dirs.append(resolved_shifts)

    seen_cids: set[str] = set()
    stalled: list[dict[str, Any]] = []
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
            try:
                hb_dt, hb_source = _extract_card_heartbeat(data, path)
            except OSError as exc:
                if errors is not None:
                    errors.append({"card_file": str(path), "error": f"stat_failed: {exc}"})
                continue
            age_s = max(0.0, (ref_now - hb_dt).total_seconds())
            if age_s < threshold_s:
                continue
            stalled.append(
                {
                    "conversation_id": cid,
                    "slot": str(data.get("slot") or "").strip(),
                    "level": str(data.get("level") or data.get("role_level") or "").strip().upper(),
                    "title": str(data.get("title") or "").strip()[:120],
                    "card_file": str(path),
                    "heartbeat_utc": hb_dt.isoformat(),
                    "heartbeat_source": hb_source,
                    "age_seconds": round(age_s, 3),
                }
            )
    return stalled


def nudge_stalled_children(
    *,
    repo_root: str = "",
    shifts_dir: str = "",
    stall_seconds: float = _DEFAULT_STALL_SECONDS,
    cooldown_seconds: float = _DEFAULT_COOLDOWN_SECONDS,
    dry_run: bool = False,
    message: str = "",
    exclude_cids: list[str] | set[str] | None = None,
    receipt_path: str = "",
    now_utc: datetime | None = None,
    org_bus_mod: Any = None,
) -> dict[str, Any]:
    """Single-pass stalled-child detection, cooldown-gated nudge emission, and atomic receipt."""
    ob = resolve_org_bus(org_bus_mod)
    ref_now = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    now_iso = ref_now.isoformat()
    cooldown_s = max(0.0, float(cooldown_seconds))
    excluded = {str(c).strip() for c in (exclude_cids or ()) if str(c).strip()}

    resolved_shifts = _resolve_shifts_dir(repo_root=repo_root, shifts_dir=shifts_dir)
    target_receipt = (
        pathlib.Path(receipt_path).resolve()
        if str(receipt_path or "").strip()
        else (resolved_shifts / _DEFAULT_RECEIPT_NAME)
    )
    last_nudged_map = _load_previous_nudges(target_receipt)

    discovery_errors: list[dict[str, str]] = []
    stalled_targets = detect_stalled_children(
        repo_root=repo_root,
        shifts_dir=shifts_dir,
        stall_seconds=stall_seconds,
        now_utc=ref_now,
        errors=discovery_errors,
    )

    nudged: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    for target in stalled_targets:
        cid = target["conversation_id"]
        if cid in excluded:
            skipped.append({"conversation_id": cid, "reason": "excluded"})
            continue

        prev_dt = _parse_timestamp_utc(last_nudged_map.get(cid))
        if prev_dt is not None:
            since_last_s = (ref_now - prev_dt).total_seconds()
            if since_last_s < cooldown_s:
                skipped.append(
                    {
                        "conversation_id": cid,
                        "reason": "cooldown_active",
                        "since_last_nudge_seconds": round(max(0.0, since_last_s), 3),
                    }
                )
                continue

        age_int = round(target["age_seconds"])
        nudge_text = (
            str(message or "").strip()
            or _DEFAULT_NUDGE_TEMPLATE.format(age_s=age_int)
        )

        if dry_run:
            nudged.append({**target, "dry_run": True, "sent": False})
            continue

        try:
            send_receipt = ob.send_conversation_message(cid, nudge_text)
            if isinstance(send_receipt, dict) and (
                (send_receipt.get("sent") is False and not send_receipt.get("queued"))
                or send_receipt.get("ok") is False
            ):
                errors.append(
                    {
                        "conversation_id": cid,
                        "error": str(send_receipt.get("error") or "send_failed"),
                    }
                )
            else:
                last_nudged_map[cid] = now_iso
                nudged.append(
                    {
                        **target,
                        "dry_run": False,
                        "sent": True,
                        "nudged_utc": now_iso,
                        "receipt": send_receipt,
                    }
                )
        except Exception as exc:  # noqa: BLE001 - per-card isolation
            errors.append({"conversation_id": cid, "error": str(exc)})

    result: dict[str, Any] = {
        "schema_version": "1.0",
        "ok": not errors,
        "action": "stalled_child_auto_nudge",
        "checked_utc": now_iso,
        "dry_run": bool(dry_run),
        "stall_seconds": max(0.0, float(stall_seconds)),
        "cooldown_seconds": cooldown_s,
        "stalled_count": len(stalled_targets),
        "nudged_count": len(nudged),
        "nudged": nudged,
        "skipped": skipped,
        "errors": errors,
        "discovery_errors": discovery_errors,
        "receipt_path": str(target_receipt),
        "last_nudged_utc_by_cid": last_nudged_map,
    }
    atomic_write_json(target_receipt, result)
    return result


__all__ = [
    "detect_stalled_children",
    "nudge_stalled_children",
]
