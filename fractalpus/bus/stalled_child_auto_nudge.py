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
from fractalpus.supervisor.stall import (
    EVENT_STALL_RESCUE,
    _extract_parent_cid,
    _has_done_sentinel,
    evaluate_dropped_wakeup_stall,
)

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
_DEFAULT_ESCALATE_AFTER_RETRIES = 2
_DEFAULT_BACKOFF_MULTIPLIER = 1.5
_DEFAULT_RECEIPT_NAME = "stalled_child_nudge_receipt.json"
_DEFAULT_NUDGE_TEMPLATE = (
    "[STALL_RESCUE] Stalled-child recovery ping ({age_s}s since last heartbeat; "
    "signals={signals}; attempt={attempt}/{escalate_after}): "
    "report active status, blockers, or DONE.json receipt."
)
_DEFAULT_ESCALATION_TEMPLATE = (
    "[STALL_RESCUE][ESCALATION] Child slot={slot} ({cid}) unrecovered after "
    "{attempts} nudge(s) (signals={signals}, age={age_s}s, dirty={is_dirty}, "
    "commits_ahead={commits_ahead}). DONE.json missing."
)


def _load_nudge_policy(repo_root: str = "") -> dict[str, float | int]:
    """Derive stall-rescue retry/backoff thresholds from repo config with sane defaults.

    Reads optional ``supervisor.stall_rescue`` or ``stall_rescue`` keys from
    ``.ops/fractalpus.json`` or ``fractalpus.config.json`` with zero invented
    concurrency caps.
    """
    policy: dict[str, float | int] = {
        "stall_seconds": _DEFAULT_STALL_SECONDS,
        "cooldown_seconds": _DEFAULT_COOLDOWN_SECONDS,
        "escalate_after_retries": _DEFAULT_ESCALATE_AFTER_RETRIES,
        "backoff_multiplier": _DEFAULT_BACKOFF_MULTIPLIER,
    }
    base = pathlib.Path(repo_root).resolve() if str(repo_root or "").strip() else pathlib.Path.cwd().resolve()
    for rel in (".ops/fractalpus.json", "fractalpus.config.json"):
        cfg_path = base / rel
        if not cfg_path.is_file():
            continue
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        sup = raw.get("supervisor") if isinstance(raw.get("supervisor"), dict) else {}
        section = (
            sup.get("stall_rescue")
            if isinstance(sup.get("stall_rescue"), dict)
            else raw.get("stall_rescue")
        )
        if not isinstance(section, dict):
            continue
        for key in ("stall_seconds", "cooldown_seconds", "backoff_multiplier"):
            val = section.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and float(val) >= 0:
                policy[key] = float(val)
        esc = section.get("escalate_after_retries")
        if isinstance(esc, int) and not isinstance(esc, bool) and esc >= 1:
            policy["escalate_after_retries"] = esc
        break
    return policy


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


def _load_nudge_state(receipt_path: pathlib.Path) -> dict[str, dict[str, Any]]:
    """Load per-CID nudge history, attempt counts, and escalation timestamps."""
    state: dict[str, dict[str, Any]] = {
        "last_nudged_utc_by_cid": {},
        "nudge_attempts_by_cid": {},
        "escalated_utc_by_cid": {},
    }
    if not receipt_path.is_file():
        return state
    try:
        data = json.loads(receipt_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return state
    if not isinstance(data, dict):
        return state
    for map_key in ("last_nudged_utc_by_cid", "escalated_utc_by_cid"):
        raw_map = data.get(map_key)
        if isinstance(raw_map, dict):
            state[map_key] = {
                str(k).strip(): str(v).strip()
                for k, v in raw_map.items()
                if str(k).strip() and str(v).strip()
            }
    raw_attempts = data.get("nudge_attempts_by_cid")
    if isinstance(raw_attempts, dict):
        attempts: dict[str, int] = {}
        for k, v in raw_attempts.items():
            ck = str(k).strip()
            if ck and isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                attempts[ck] = v
        state["nudge_attempts_by_cid"] = attempts
    return state


def detect_stalled_children(
    *,
    repo_root: str = "",
    shifts_dir: str = "",
    stall_seconds: float | None = None,
    now_utc: datetime | None = None,
    brain_roots: list[pathlib.Path] | None = None,
    base_ref: str = "origin/main",
    check_worktree: bool = True,
    check_transcript: bool = True,
    errors: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Scan active shift cards once and return those stalled by heartbeat or dropped-wakeup signals."""
    policy = _load_nudge_policy(repo_root=repo_root)
    eff_stall_s = (
        float(policy["stall_seconds"])
        if stall_seconds is None
        else float(stall_seconds)
    )
    resolved_shifts = _resolve_shifts_dir(repo_root=repo_root, shifts_dir=shifts_dir)
    ref_now = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    now_ts = ref_now.timestamp()
    threshold_s = max(0.0, eff_stall_s)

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
            if _has_done_sentinel(data):
                continue
            try:
                hb_dt, hb_source = _extract_card_heartbeat(data, path)
            except OSError as exc:
                if errors is not None:
                    errors.append({"card_file": str(path), "error": f"stat_failed: {exc}"})
                continue
            age_s = max(0.0, (ref_now - hb_dt).total_seconds())
            slot = str(data.get("slot") or "").strip()
            parent_cid = _extract_parent_cid(data)
            wt_override: dict[str, Any] | None = (
                {"checked": False, "is_dirty": False, "dirty_files_count": 0, "commits_ahead": 0}
                if not check_worktree
                else None
            )
            tx_roots = brain_roots if check_transcript else []
            rescue_evt = evaluate_dropped_wakeup_stall(
                slot,
                cid,
                entry=data,
                base_ref=base_ref,
                brain_roots=tx_roots,
                now_ts=now_ts,
                stall_seconds=threshold_s,
                last_heartbeat_ts=hb_dt.timestamp(),
                done_present=False,
                worktree_state=wt_override,
                nonblocking=True,
            )
            heartbeat_stalled = age_s >= threshold_s
            if not heartbeat_stalled and rescue_evt is None:
                continue
            rescue_data = rescue_evt.get("data", {}) if isinstance(rescue_evt, dict) else {}
            signals = list(rescue_data.get("signals") or [])
            if heartbeat_stalled and "heartbeat_idle" not in signals:
                signals.append("heartbeat_idle")
            stalled.append(
                {
                    "conversation_id": cid,
                    "parent_cid": parent_cid,
                    "slot": slot,
                    "level": str(data.get("level") or data.get("role_level") or "").strip().upper(),
                    "title": str(data.get("title") or "").strip()[:120],
                    "card_file": str(path),
                    "heartbeat_utc": hb_dt.isoformat(),
                    "heartbeat_source": hb_source,
                    "age_seconds": round(age_s, 3),
                    "done_present": False,
                    "stall_event": EVENT_STALL_RESCUE if rescue_evt is not None else "STALL_IDLE",
                    "stall_signals": signals,
                    "is_dirty": bool(rescue_data.get("is_dirty")),
                    "dirty_files_count": int(rescue_data.get("dirty_files_count") or 0),
                    "commits_ahead": int(rescue_data.get("commits_ahead") or 0),
                    "transcript_age_s": rescue_data.get("transcript_age_s"),
                }
            )
    return stalled


def nudge_stalled_children(
    *,
    repo_root: str = "",
    shifts_dir: str = "",
    stall_seconds: float | None = None,
    cooldown_seconds: float | None = None,
    escalate_after_retries: int | None = None,
    backoff_multiplier: float | None = None,
    dry_run: bool = False,
    message: str = "",
    exclude_cids: list[str] | set[str] | None = None,
    receipt_path: str = "",
    now_utc: datetime | None = None,
    brain_roots: list[pathlib.Path] | None = None,
    base_ref: str = "origin/main",
    check_worktree: bool = True,
    check_transcript: bool = True,
    org_bus_mod: Any = None,
) -> dict[str, Any]:
    """Single-pass stalled-child detection, backoff-gated STALL_RESCUE nudge, parent escalation, and atomic receipt."""
    ob = resolve_org_bus(org_bus_mod)
    policy = _load_nudge_policy(repo_root=repo_root)
    eff_stall_s = max(0.0, float(policy["stall_seconds"] if stall_seconds is None else stall_seconds))
    eff_cooldown_s = max(
        0.0, float(policy["cooldown_seconds"] if cooldown_seconds is None else cooldown_seconds)
    )
    eff_escalate_after = max(
        1, int(policy["escalate_after_retries"] if escalate_after_retries is None else escalate_after_retries)
    )
    eff_backoff_mult = max(
        1.0, float(policy["backoff_multiplier"] if backoff_multiplier is None else backoff_multiplier)
    )

    ref_now = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    now_iso = ref_now.isoformat()
    excluded = {str(c).strip() for c in (exclude_cids or ()) if str(c).strip()}

    resolved_shifts = _resolve_shifts_dir(repo_root=repo_root, shifts_dir=shifts_dir)
    target_receipt = (
        pathlib.Path(receipt_path).resolve()
        if str(receipt_path or "").strip()
        else (resolved_shifts / _DEFAULT_RECEIPT_NAME)
    )
    nudge_state = _load_nudge_state(target_receipt)
    last_nudged_map: dict[str, str] = nudge_state["last_nudged_utc_by_cid"]
    attempts_map: dict[str, int] = nudge_state["nudge_attempts_by_cid"]
    escalated_map: dict[str, str] = nudge_state["escalated_utc_by_cid"]

    discovery_errors: list[dict[str, str]] = []
    stalled_targets = detect_stalled_children(
        repo_root=repo_root,
        shifts_dir=shifts_dir,
        stall_seconds=eff_stall_s,
        now_utc=ref_now,
        brain_roots=brain_roots,
        base_ref=base_ref,
        check_worktree=check_worktree,
        check_transcript=check_transcript,
        errors=discovery_errors,
    )

    nudged: list[dict[str, Any]] = []
    escalated: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    for target in stalled_targets:
        cid = target["conversation_id"]
        if cid in excluded:
            skipped.append({"conversation_id": cid, "reason": "excluded"})
            continue

        prev_attempts = int(attempts_map.get(cid, 0))
        effective_cooldown_s = eff_cooldown_s * (eff_backoff_mult ** max(0, prev_attempts - 1))
        prev_dt = _parse_timestamp_utc(last_nudged_map.get(cid))
        if prev_dt is not None:
            since_last_s = (ref_now - prev_dt).total_seconds()
            if since_last_s < effective_cooldown_s:
                skipped.append(
                    {
                        "conversation_id": cid,
                        "reason": "cooldown_active",
                        "since_last_nudge_seconds": round(max(0.0, since_last_s), 3),
                        "effective_cooldown_seconds": round(effective_cooldown_s, 3),
                        "attempt_count": prev_attempts,
                    }
                )
                continue

        age_int = round(target["age_seconds"])
        signals_str = ",".join(target.get("stall_signals") or ["heartbeat_idle"])
        parent_cid = str(target.get("parent_cid") or "").strip()
        next_attempt = prev_attempts + 1
        should_escalate = (
            prev_attempts >= eff_escalate_after
            and bool(parent_cid)
            and bool(_UUID_RE.match(parent_cid))
            and parent_cid != cid
            and cid not in escalated_map
        )

        if should_escalate:
            esc_text = _DEFAULT_ESCALATION_TEMPLATE.format(
                slot=target.get("slot") or cid,
                cid=cid,
                attempts=prev_attempts,
                signals=signals_str,
                age_s=age_int,
                is_dirty=target.get("is_dirty", False),
                commits_ahead=target.get("commits_ahead", 0),
            )
            if dry_run:
                escalated.append(
                    {
                        **target,
                        "dry_run": True,
                        "sent": False,
                        "escalated_to": parent_cid,
                        "attempt_count": prev_attempts,
                    }
                )
            else:
                try:
                    esc_receipt = ob.send_conversation_message(parent_cid, esc_text)
                    if isinstance(esc_receipt, dict) and (
                        (esc_receipt.get("sent") is False and not esc_receipt.get("queued"))
                        or esc_receipt.get("ok") is False
                    ):
                        errors.append(
                            {
                                "conversation_id": parent_cid,
                                "child_conversation_id": cid,
                                "error": str(esc_receipt.get("error") or "escalation_send_failed"),
                            }
                        )
                    else:
                        escalated_map[cid] = now_iso
                        escalated.append(
                            {
                                **target,
                                "dry_run": False,
                                "sent": True,
                                "escalated_to": parent_cid,
                                "escalated_utc": now_iso,
                                "attempt_count": prev_attempts,
                                "receipt": esc_receipt,
                            }
                        )
                except Exception as exc:  # noqa: BLE001 - per-card isolation
                    errors.append(
                        {
                            "conversation_id": parent_cid,
                            "child_conversation_id": cid,
                            "error": str(exc),
                        }
                    )

        nudge_text = (
            str(message or "").strip()
            or _DEFAULT_NUDGE_TEMPLATE.format(
                age_s=age_int,
                signals=signals_str,
                attempt=next_attempt,
                escalate_after=eff_escalate_after,
            )
        )

        if dry_run:
            nudged.append(
                {
                    **target,
                    "dry_run": True,
                    "sent": False,
                    "event": EVENT_STALL_RESCUE,
                    "attempt_count": next_attempt,
                }
            )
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
                attempts_map[cid] = next_attempt
                nudged.append(
                    {
                        **target,
                        "dry_run": False,
                        "sent": True,
                        "event": EVENT_STALL_RESCUE,
                        "nudged_utc": now_iso,
                        "attempt_count": next_attempt,
                        "receipt": send_receipt,
                    }
                )
        except Exception as exc:  # noqa: BLE001 - per-card isolation
            errors.append({"conversation_id": cid, "error": str(exc)})

    result: dict[str, Any] = {
        "schema_version": "1.1",
        "ok": not errors,
        "action": "stalled_child_auto_nudge",
        "checked_utc": now_iso,
        "dry_run": bool(dry_run),
        "stall_seconds": eff_stall_s,
        "cooldown_seconds": eff_cooldown_s,
        "escalate_after_retries": eff_escalate_after,
        "backoff_multiplier": eff_backoff_mult,
        "stalled_count": len(stalled_targets),
        "nudged_count": len(nudged),
        "escalated_count": len(escalated),
        "nudged": nudged,
        "escalated": escalated,
        "skipped": skipped,
        "errors": errors,
        "discovery_errors": discovery_errors,
        "receipt_path": str(target_receipt),
        "last_nudged_utc_by_cid": last_nudged_map,
        "nudge_attempts_by_cid": attempts_map,
        "escalated_utc_by_cid": escalated_map,
    }
    atomic_write_json(target_receipt, result)
    return result


__all__ = [
    "detect_stalled_children",
    "nudge_stalled_children",
]
