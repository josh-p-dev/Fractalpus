"""24-shift lossless rotation and mid-wave crash soak harness (pure Python stdlib)."""

from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.bus.state_store import BusStateStore

DEFAULT_SOAK_SHIFTS = 24
DEFAULT_CRASH_INTERVAL = 4
DEFAULT_WAL_BUDGET_BYTES = 1024 * 1024  # 1 MiB
_SLOT_NAME = "soak-lane-01"
_LEASE_KEY = f"slot:{_SLOT_NAME}"


@dataclass(frozen=True)
class ShiftSoakEvent:
    """Receipt for a single Shift N -> Shift N+1 rotation step."""

    shift_index: int
    outgoing_cid: str
    incoming_cid: str
    crashed: bool
    lease_recovered: bool
    pr_pointers_preserved: int
    pr_pointers_expected: int
    wal_bytes: int
    lock_lock_files: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "shift_index": self.shift_index,
            "outgoing_cid": self.outgoing_cid,
            "incoming_cid": self.incoming_cid,
            "crashed": self.crashed,
            "lease_recovered": self.lease_recovered,
            "pr_pointers_preserved": self.pr_pointers_preserved,
            "pr_pointers_expected": self.pr_pointers_expected,
            "wal_bytes": self.wal_bytes,
            "lock_lock_files": self.lock_lock_files,
        }


@dataclass(frozen=True)
class MultiShiftSoakReport:
    """Structured result returned by :func:`run_multi_shift_soak`."""

    shifts_completed: int
    crashes_injected: int
    leases_recovered: int
    lost_leases: int
    lost_prs: int
    handoff_fidelity: float
    lock_lock_files: int
    max_wal_bytes: int
    wal_budget_bytes: int
    wal_bounded: bool
    passed: bool
    violations: tuple[str, ...]
    journal_mode: str
    shift_events: tuple[ShiftSoakEvent, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "shifts_completed": self.shifts_completed,
            "crashes_injected": self.crashes_injected,
            "leases_recovered": self.leases_recovered,
            "lost_leases": self.lost_leases,
            "lost_prs": self.lost_prs,
            "handoff_fidelity": self.handoff_fidelity,
            "lock_lock_files": self.lock_lock_files,
            "max_wal_bytes": self.max_wal_bytes,
            "wal_budget_bytes": self.wal_budget_bytes,
            "wal_bounded": self.wal_bounded,
            "passed": self.passed,
            "violations": list(self.violations),
            "journal_mode": self.journal_mode,
            "shift_events": [ev.to_dict() for ev in self.shift_events],
        }


def _wal_file_size(db_path: Path) -> int:
    wal_path = Path(f"{db_path}-wal")
    try:
        return wal_path.stat().st_size
    except OSError:
        return 0


def _count_lock_lock_artifacts(root_dir: Path) -> int:
    return sum(1 for _ in root_dir.rglob("*.lock.lock"))


def _execute_soak(
    root_dir: Path,
    *,
    shifts: int,
    crash_interval: int,
    wal_budget_bytes: int,
    checkpoint_every: int,
    inject_dropped_lease_at_shift: int | None,
    inject_dropped_pr_at_shift: int | None,
    inject_lock_lock_at_shift: int | None,
    inject_wal_bloat_bytes: int,
) -> MultiShiftSoakReport:
    db_path = root_dir / "bus_state.db"
    store = BusStateStore(db_path)
    store.initialize()
    journal_mode = store.journal_mode().lower()

    initial_cid = "cid-00"
    expected_prs: list[str] = ["PR-1000"]
    store.upsert_shift_card(
        {
            "conversation_id": initial_cid,
            "slot": _SLOT_NAME,
            "level": "L3",
            "role": "builder",
            "status": "active",
            "pr_pointers": list(expected_prs),
        }
    )
    store.acquire_lease(
        _LEASE_KEY,
        initial_cid,
        ttl_s=300.0,
        metadata={"shift": 0, "generation": 0},
    )

    events: list[ShiftSoakEvent] = []
    crashes_injected = 0
    leases_recovered = 0
    lost_leases = 0
    lost_prs = 0
    max_lock_lock = 0
    max_wal_bytes = 0
    violations: list[str] = []

    for idx in range(1, shifts + 1):
        outgoing_cid = f"cid-{idx - 1:02d}"
        incoming_cid = f"cid-{idx:02d}"
        is_crash = crash_interval > 0 and idx % crash_interval == 0
        lease_recovered = False

        if is_crash:
            crashes_injected += 1
            store.append_event(
                "worker_crashed",
                conversation_id=outgoing_cid,
                slot=_SLOT_NAME,
                payload={"shift_index": idx, "reason": "injected_mid_wave_crash"},
            )

        # Exact-once lease recovery / handoff
        existing_lease = store.get_lease(_LEASE_KEY)
        if inject_dropped_lease_at_shift == idx:
            store.release_lease(_LEASE_KEY, owner_cid=outgoing_cid)
        else:
            if existing_lease is not None:
                store.release_lease(_LEASE_KEY, owner_cid=str(existing_lease["owner_cid"]))
            acquired = store.acquire_lease(
                _LEASE_KEY,
                incoming_cid,
                ttl_s=300.0,
                metadata={"shift": idx, "recovered_from_crash": is_crash},
            )
            if is_crash and acquired:
                leases_recovered += 1
                lease_recovered = True

        active_lease = store.get_lease(_LEASE_KEY)
        if active_lease is None or str(active_lease["owner_cid"]) != incoming_cid:
            lost_leases += 1
            msg = f"dropped_lease:shift={idx}:expected={incoming_cid}"
            if msg not in violations:
                violations.append(msg)

        # Carry forward PR pointers from outgoing shift card in SQLite
        prev_card = store.get_shift_card(outgoing_cid) or {}
        carried_prs = list(prev_card.get("pr_pointers", []))
        new_pr = f"PR-{1000 + idx}"
        expected_prs.append(new_pr)
        next_prs = [*carried_prs, new_pr]

        if inject_dropped_pr_at_shift == idx and next_prs:
            next_prs = next_prs[:-1]

        store.upsert_shift_card(
            {
                "conversation_id": incoming_cid,
                "slot": _SLOT_NAME,
                "level": "L3",
                "role": "builder",
                "status": "active",
                "parent_cid": outgoing_cid,
                "pr_pointers": next_prs,
            }
        )
        store.upsert_forwarding_alias(f"prev:{outgoing_cid}", incoming_cid)
        store.append_event(
            "shift_rotated",
            conversation_id=incoming_cid,
            slot=_SLOT_NAME,
            payload={
                "shift_index": idx,
                "outgoing_cid": outgoing_cid,
                "crashed": is_crash,
                "pr_count": len(next_prs),
            },
        )

        # Verify PR pointers persisted in SQLite
        stored_card = store.get_shift_card(incoming_cid) or {}
        stored_prs = set(stored_card.get("pr_pointers", []))
        missing_prs = [pr for pr in expected_prs if pr not in stored_prs]
        if missing_prs:
            lost_prs += len(missing_prs)
            msg = f"dropped_pr_pointer:shift={idx}:missing={','.join(missing_prs)}"
            if msg not in violations:
                violations.append(msg)

        # Check for forbidden .lock.lock artifacts
        if inject_lock_lock_at_shift == idx:
            (root_dir / f"soak_{idx}.lock.lock").write_text("injected", encoding="utf-8")

        lock_count = _count_lock_lock_artifacts(root_dir)
        max_lock_lock = max(max_lock_lock, lock_count)
        if lock_count > 0:
            msg = f"lock_lock_artifact:shift={idx}:count={lock_count}"
            if msg not in violations:
                violations.append(msg)

        # Periodic WAL checkpoint to keep WAL bounded
        if checkpoint_every > 0 and idx % checkpoint_every == 0 and inject_wal_bloat_bytes <= 0:
            store.compact_wal(mode="TRUNCATE", force=True, allow_truncate=True)

        wal_bytes = _wal_file_size(db_path) + max(0, inject_wal_bloat_bytes)
        max_wal_bytes = max(max_wal_bytes, wal_bytes)

        events.append(
            ShiftSoakEvent(
                shift_index=idx,
                outgoing_cid=outgoing_cid,
                incoming_cid=incoming_cid,
                crashed=is_crash,
                lease_recovered=lease_recovered,
                pr_pointers_preserved=len(expected_prs) - len(missing_prs),
                pr_pointers_expected=len(expected_prs),
                wal_bytes=wal_bytes,
                lock_lock_files=lock_count,
            )
        )

    wal_bounded = max_wal_bytes <= wal_budget_bytes
    if not wal_bounded:
        violations.append(
            f"wal_budget_exceeded:max_wal_bytes={max_wal_bytes}:budget={wal_budget_bytes}"
        )

    if journal_mode != "wal":
        violations.append(f"unexpected_journal_mode:{journal_mode}")

    total_checks = max(1, shifts + len(expected_prs))
    failed_checks = lost_leases + lost_prs
    handoff_fidelity = 1.0 if failed_checks == 0 else max(0.0, 1.0 - (failed_checks / total_checks))

    return MultiShiftSoakReport(
        shifts_completed=shifts,
        crashes_injected=crashes_injected,
        leases_recovered=leases_recovered,
        lost_leases=lost_leases,
        lost_prs=lost_prs,
        handoff_fidelity=handoff_fidelity,
        lock_lock_files=max_lock_lock,
        max_wal_bytes=max_wal_bytes,
        wal_budget_bytes=wal_budget_bytes,
        wal_bounded=wal_bounded,
        passed=len(violations) == 0,
        violations=tuple(violations),
        journal_mode=journal_mode,
        shift_events=tuple(events),
    )


def run_multi_shift_soak(
    shifts: int = DEFAULT_SOAK_SHIFTS,
    *,
    crash_interval: int = DEFAULT_CRASH_INTERVAL,
    wal_budget_bytes: int = DEFAULT_WAL_BUDGET_BYTES,
    checkpoint_every: int = DEFAULT_CRASH_INTERVAL,
    db_dir: Path | str | None = None,
    inject_dropped_lease_at_shift: int | None = None,
    inject_dropped_pr_at_shift: int | None = None,
    inject_lock_lock_at_shift: int | None = None,
    inject_wal_bloat_bytes: int = 0,
) -> MultiShiftSoakReport:
    """Run a deterministic multi-shift rotation & mid-wave crash soak test.

    Executes ``shifts`` consecutive Shift N -> Shift N+1 rotations against a real
    temp SQLite-WAL :class:`~fractalpus.bus.state_store.BusStateStore`, injecting
    simulated worker crashes every ``crash_interval`` shifts and verifying
    exact-once lease recovery, zero lost PR pointers, bounded WAL size, and zero
    ``.lock.lock`` artifacts.
    """
    if shifts < 1:
        raise ValueError(f"shifts must be >= 1, got {shifts}")
    if crash_interval < 0:
        raise ValueError(f"crash_interval must be >= 0, got {crash_interval}")
    if wal_budget_bytes < 1:
        raise ValueError(f"wal_budget_bytes must be >= 1, got {wal_budget_bytes}")

    kwargs = {
        "shifts": shifts,
        "crash_interval": crash_interval,
        "wal_budget_bytes": wal_budget_bytes,
        "checkpoint_every": checkpoint_every,
        "inject_dropped_lease_at_shift": inject_dropped_lease_at_shift,
        "inject_dropped_pr_at_shift": inject_dropped_pr_at_shift,
        "inject_lock_lock_at_shift": inject_lock_lock_at_shift,
        "inject_wal_bloat_bytes": inject_wal_bloat_bytes,
    }
    if db_dir is not None:
        root_dir = Path(db_dir)
        root_dir.mkdir(parents=True, exist_ok=True)
        return _execute_soak(root_dir, **kwargs)

    with tempfile.TemporaryDirectory(prefix="fractalpus_soak_") as tmp:
        return _execute_soak(Path(tmp), **kwargs)


__all__ = [
    "DEFAULT_CRASH_INTERVAL",
    "DEFAULT_SOAK_SHIFTS",
    "DEFAULT_WAL_BUDGET_BYTES",
    "MultiShiftSoakReport",
    "ShiftSoakEvent",
    "run_multi_shift_soak",
]
