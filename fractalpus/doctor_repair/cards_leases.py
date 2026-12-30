"""Fault handler 2: Corrupt/truncated JSON shift cards & expired bus/desktop leases."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.doctor_repair.models import FaultFinding, RepairAction, SafetySkip
from fractalpus.doctor_repair.pid_locks import is_pid_alive
from fractalpus.doctor_repair.quarantine import quarantine_file


def _parse_timestamp_epoch(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if value > 0 else None
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _extract_owner_pid(obj: dict[str, Any]) -> int | None:
    for key in ("pid", "owner_pid", "holder_pid", "process_id"):
        val = obj.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
        if isinstance(val, str) and val.strip().isdigit():
            return int(val.strip())
    return None


def _is_reclaiming_tmp(path: Path) -> bool:
    name = path.name
    return name.startswith(".reclaiming.") and name.endswith(".tmp")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON atomically using a sibling temp file and ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".reclaiming.{os.getpid()}.{path.name}.tmp")
    encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    try:
        tmp_path.write_text(encoded, encoding="utf-8")
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_remove_file(path: Path) -> None:
    """Atomically reclaim a file by renaming to a ``.reclaiming.<pid>.<name>.tmp`` sibling then unlinking."""
    tmp_path = path.with_name(f".reclaiming.{os.getpid()}.{path.name}.tmp")
    try:
        os.replace(path, tmp_path)
    except FileNotFoundError:
        return
    tmp_path.unlink(missing_ok=True)


def _iter_shift_card_files(ops_dir: Path) -> list[Path]:
    found: set[Path] = set()
    for sub in ("shifts", "cards", "shift_cards", "bus/cards"):
        d = ops_dir / sub
        if d.is_dir():
            for p in d.rglob("*.json"):
                if p.is_file() and "quarantine" not in p.parts and not _is_reclaiming_tmp(p):
                    found.add(p)
    for p in ops_dir.glob("*.json"):
        name = p.name.lower()
        if p.is_file() and not _is_reclaiming_tmp(p) and ("shift" in name or "card" in name):
            found.add(p)
    return sorted(found)


def _iter_lease_files(ops_dir: Path) -> list[Path]:
    found: set[Path] = set()
    for sub in ("leases", "bus/leases", "bus/directory", "desktop_leases"):
        d = ops_dir / sub
        if d.is_dir():
            for p in d.rglob("*.json"):
                if p.is_file() and "quarantine" not in p.parts and not _is_reclaiming_tmp(p):
                    found.add(p)
    for p in ops_dir.glob("*lease*.json"):
        if p.is_file() and not _is_reclaiming_tmp(p):
            found.add(p)
    return sorted(found)


def _has_active_worktree(
    obj: dict[str, Any],
    now_epoch: float | None = None,
) -> tuple[bool, str]:
    """Return ``(True, reason)`` if ``obj`` references an active on-disk worktree.

    Per ``[scar-03ad243f92ec]``, a lease or shift card whose ``worktree_path`` or
    ``worktree`` exists on disk must be strictly preserved when it has a live
    numeric owner PID, OR when it has no dead PID and is not expired.
    """
    wt_raw = obj.get("worktree_path") or obj.get("worktree")
    if not isinstance(wt_raw, str) or not wt_raw.strip():
        return False, ""
    wt_path = Path(wt_raw.strip())
    if not wt_path.exists():
        return False, f"Referenced worktree path does not exist: {wt_raw}"

    owner_pid = _extract_owner_pid(obj)
    if owner_pid is not None:
        if is_pid_alive(owner_pid):
            return True, f"Active worktree {wt_raw} owned by live PID {owner_pid}."
        return False, f"Worktree {wt_raw} owner PID {owner_pid} is dead."

    if now_epoch is None:
        now_epoch = datetime.now(timezone.utc).timestamp()

    expired, exp_reason = _is_lease_expired(obj, now_epoch)
    if expired:
        return False, exp_reason
    return True, f"Active worktree {wt_raw} exists and is not expired."


def _is_lease_expired(obj: dict[str, Any], now_epoch: float) -> tuple[bool, str]:
    for key in ("expires_at", "expire_at", "expiry", "expires_utc"):
        if key in obj:
            exp = _parse_timestamp_epoch(obj.get(key))
            if exp is not None:
                if now_epoch > exp:
                    return True, f"Lease expired at {obj.get(key)}."
                # Not expired by timestamp; check if owner PID is dead
                owner_pid = _extract_owner_pid(obj)
                if owner_pid is not None and not is_pid_alive(owner_pid):
                    return True, f"Lease owner PID {owner_pid} is dead."
                return False, f"Lease is active until {obj.get(key)}."

    ttl = obj.get("ttl_seconds", obj.get("ttl"))
    if isinstance(ttl, (int, float)) and not isinstance(ttl, bool) and ttl > 0:
        for ts_key in ("updated_at", "renewed_at", "created_at", "acquired_at", "ts_utc"):
            base = _parse_timestamp_epoch(obj.get(ts_key))
            if base is not None:
                if now_epoch > base + float(ttl):
                    return True, f"Lease exceeded TTL ({ttl}s since {obj.get(ts_key)})."
                owner_pid = _extract_owner_pid(obj)
                if owner_pid is not None and not is_pid_alive(owner_pid):
                    return True, f"Lease owner PID {owner_pid} is dead."
                return False, "Lease is within active TTL."

    owner_pid = _extract_owner_pid(obj)
    if owner_pid is not None:
        if not is_pid_alive(owner_pid):
            return True, f"Lease owner PID {owner_pid} is dead."
        return False, f"Lease owner PID {owner_pid} is alive."

    return False, "Lease has no expiry timestamp or dead owner PID; preserved for safety."


def scan_and_repair_cards_and_leases(
    repo_root: Path,
    *,
    quarantine_ts: str,
    dry_run: bool = False,
) -> tuple[
    list[FaultFinding],
    list[RepairAction],
    list[SafetySkip],
    list[dict[str, str]],
]:
    """Quarantine corrupt JSON shift cards and clean expired bus/desktop leases."""
    ops_dir = repo_root / ".ops"
    findings: list[FaultFinding] = []
    repairs: list[RepairAction] = []
    skips: list[SafetySkip] = []
    quarantined: list[dict[str, str]] = []
    if not ops_dir.is_dir():
        return findings, repairs, skips, quarantined

    now_epoch = datetime.now(timezone.utc).timestamp()

    # 1. Corrupt / truncated JSON shift cards & active worktree protection
    for card_path in _iter_shift_card_files(ops_dir):
        rel_str = str(card_path.relative_to(repo_root)).replace("\\", "/")
        try:
            raw = card_path.read_text(encoding="utf-8-sig")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise TypeError("Shift card root JSON value must be an object.")
        except (OSError, json.JSONDecodeError, TypeError, ValueError, UnicodeDecodeError) as exc:
            detail = f"Corrupt/truncated JSON shift card: {exc}"
            findings.append(
                FaultFinding(
                    category="shift_card",
                    code="corrupt_shift_card_json",
                    path=rel_str,
                    detail=detail,
                    severity="error",
                    safe_to_repair=True,
                )
            )
            q_dest = quarantine_file(ops_dir, card_path, timestamp=quarantine_ts, dry_run=dry_run)
            q_rel = str(q_dest.relative_to(repo_root)).replace("\\", "/")
            quarantined.append(
                {
                    "original": rel_str,
                    "quarantined": q_rel,
                    "reason": "corrupt_shift_card_json",
                }
            )
            applied = False
            if not dry_run:
                _atomic_remove_file(card_path)
                applied = True
            repairs.append(
                RepairAction(
                    category="shift_card",
                    code="corrupt_shift_card_json",
                    path=rel_str,
                    action="quarantine_and_remove",
                    detail=detail,
                    applied=applied,
                    quarantined_to=q_rel,
                    metadata={"reclaimed_atomically": True, "was_torn_json": True},
                )
            )
            continue

        wt_active, wt_reason = _has_active_worktree(parsed, now_epoch=now_epoch)
        if wt_active:
            skips.append(
                SafetySkip(
                    category="shift_card",
                    code="active_worktree_lease_protected",
                    path=rel_str,
                    reason=wt_reason,
                )
            )

    # 2. Expired or corrupt bus directory / desktop leases
    for lease_path in _iter_lease_files(ops_dir):
        rel_str = str(lease_path.relative_to(repo_root)).replace("\\", "/")
        try:
            raw = lease_path.read_text(encoding="utf-8-sig")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise TypeError("Lease root JSON value must be an object.")
        except (OSError, json.JSONDecodeError, TypeError, ValueError, UnicodeDecodeError) as exc:
            detail = f"Corrupt/truncated lease JSON: {exc}"
            findings.append(
                FaultFinding(
                    category="lease",
                    code="corrupt_lease_json",
                    path=rel_str,
                    detail=detail,
                    severity="error",
                    safe_to_repair=True,
                )
            )
            q_dest = quarantine_file(ops_dir, lease_path, timestamp=quarantine_ts, dry_run=dry_run)
            q_rel = str(q_dest.relative_to(repo_root)).replace("\\", "/")
            quarantined.append(
                {
                    "original": rel_str,
                    "quarantined": q_rel,
                    "reason": "corrupt_lease_json",
                }
            )
            applied = False
            if not dry_run:
                _atomic_remove_file(lease_path)
                applied = True
            repairs.append(
                RepairAction(
                    category="lease",
                    code="corrupt_lease_json",
                    path=rel_str,
                    action="quarantine_and_remove",
                    detail=detail,
                    applied=applied,
                    quarantined_to=q_rel,
                    metadata={"reclaimed_atomically": True, "was_torn_json": True},
                )
            )
            continue

        wt_active, wt_reason = _has_active_worktree(parsed, now_epoch=now_epoch)
        if wt_active:
            skips.append(
                SafetySkip(
                    category="lease",
                    code="active_worktree_lease_protected",
                    path=rel_str,
                    reason=wt_reason,
                )
            )
            continue

        expired, reason = _is_lease_expired(parsed, now_epoch)
        if not expired:
            skips.append(
                SafetySkip(
                    category="lease",
                    code="active_lease_protected",
                    path=rel_str,
                    reason=reason,
                )
            )
            continue

        findings.append(
            FaultFinding(
                category="lease",
                code="expired_lease",
                path=rel_str,
                detail=reason,
                severity="warn",
                safe_to_repair=True,
            )
        )
        applied = False
        if not dry_run:
            _atomic_remove_file(lease_path)
            applied = True
        repairs.append(
            RepairAction(
                category="lease",
                code="expired_lease",
                path=rel_str,
                action="remove_expired_lease",
                detail=reason,
                applied=applied,
            )
        )

    return findings, repairs, skips, quarantined
