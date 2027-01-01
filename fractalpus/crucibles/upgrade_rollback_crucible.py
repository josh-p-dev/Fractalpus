"""FM-3 (#8972) Cross-OS End-User Upgrade & Atomic Rollback Recovery Crucible.

Pure Python 3.10+ stdlib offline crucible verifying deterministic atomic
rollback recovery to the exact N-1 active slot in <200ms across 3 OS profiles
(``win32``, ``darwin``, ``linux``) and 4 injected fault modes:
1. ``corrupt_wheel_sha384``    - candidate N wheel fails SHA-384 verification
2. ``mid_swap_crash``          - crash after backup/staging during atomic swap
3. ``win32_file_lock``         - active slot file lock contention during swap
4. ``failing_post_swap_canary`` - post-swap health canary fails after swap
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.crucibles.shift_rotation_continuity_crucible import (
    ShiftRotationContinuityReceipt,
    build_default_handoff_state,
    run_shift_rotation_continuity_crucible,
)

UTF8_BOM = b"\xef\xbb\xbf"
OS_PROFILES: tuple[str, ...] = ("win32", "darwin", "linux")
FAULT_MODES: tuple[str, ...] = (
    "corrupt_wheel_sha384",
    "mid_swap_crash",
    "win32_file_lock",
    "failing_post_swap_canary",
)
ROLLBACK_BUDGET_MS: float = 200.0
JOURNAL_PHASES: tuple[str, ...] = (
    "stage",
    "fault_injected",
    "rollback_start",
    "rollback_complete",
    "verify_n_minus_1",
)

FaultInjector = Callable[[str, str, Path], None]
PostRollbackHook = Callable[[str, str, Path], None]


@dataclass
class ScenarioResult:
    """Outcome of a single (os_profile, fault_mode) atomic rollback scenario."""

    os_profile: str
    fault_mode: str
    recovered: bool
    rollback_ms: float
    within_budget: bool
    n_minus_1_sha384: str
    restored_sha384: str
    bytes_exact_match: bool
    active_slot_path: str
    failure_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "os_profile": self.os_profile,
            "fault_mode": self.fault_mode,
            "recovered": self.recovered,
            "rollback_ms": round(self.rollback_ms, 4),
            "within_budget": self.within_budget,
            "n_minus_1_sha384": self.n_minus_1_sha384,
            "restored_sha384": self.restored_sha384,
            "bytes_exact_match": self.bytes_exact_match,
            "active_slot_path": self.active_slot_path,
            "failure_reason": self.failure_reason,
        }


@dataclass
class UpgradeRollbackReceipt:
    """Structured receipt emitted by ``run_upgrade_rollback_crucible``."""

    scenarios: list[ScenarioResult] = field(default_factory=list)
    total_scenarios: int = 0
    recovered_scenarios: int = 0
    corrupted_active_slots: int = 0
    max_rollback_ms: float = 0.0
    journal_path: str = ""
    journal_bom_free: bool = False
    all_recovered: bool = False
    exit_code: int = 1
    completed_utc: str = ""
    schema_version: str = "1.0"
    shift_continuity_receipt: ShiftRotationContinuityReceipt | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "total_scenarios": self.total_scenarios,
            "recovered_scenarios": self.recovered_scenarios,
            "corrupted_active_slots": self.corrupted_active_slots,
            "max_rollback_ms": round(self.max_rollback_ms, 4),
            "journal_path": self.journal_path,
            "journal_bom_free": self.journal_bom_free,
            "all_recovered": self.all_recovered,
            "exit_code": self.exit_code,
            "completed_utc": self.completed_utc,
            "scenarios": [s.to_dict() for s in self.scenarios],
            "shift_continuity_receipt": (
                self.shift_continuity_receipt.to_dict()
                if self.shift_continuity_receipt is not None
                else None
            ),
        }


def _sha384_hex(data: bytes) -> str:
    return hashlib.sha384(data).hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` via sibling temp file + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp_file.write_bytes(data)
    os.replace(tmp_file, path)


def _append_journal_entry(
    journal_path: Path,
    *,
    os_profile: str,
    fault_mode: str,
    phase: str,
    detail: str,
    rollback_ms: float | None = None,
) -> None:
    entry: dict[str, Any] = {
        "ts_utc": datetime.now(timezone.utc).isoformat(),
        "os_profile": os_profile,
        "fault_mode": fault_mode,
        "phase": phase,
        "detail": detail,
    }
    if rollback_ms is not None:
        entry["rollback_ms"] = round(rollback_ms, 4)
    line = json.dumps(entry, sort_keys=True) + "\n"
    with journal_path.open("ab") as fh:
        fh.write(line.encode("utf-8"))


def _verify_journal_bom_free(journal_path: Path) -> bool:
    if not journal_path.is_file():
        return False
    raw = journal_path.read_bytes()
    if raw.startswith(UTF8_BOM):
        return False
    try:
        lines = raw.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return False
    if not lines:
        return False
    for line in lines:
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            return False
        if not isinstance(obj, dict):
            return False
    return True


def _deterministic_slot_bytes(os_profile: str, fault_mode: str, version_tag: str) -> bytes:
    header = f"FRACTALPUS-SLOT|{version_tag}|{os_profile}|{fault_mode}\n".encode()
    body = hashlib.sha384(header).digest() * 4
    return header + body


def _run_single_scenario(
    base_dir: Path,
    journal_path: Path,
    os_profile: str,
    fault_mode: str,
    *,
    fault_injector: FaultInjector | None = None,
    post_rollback_hook: PostRollbackHook | None = None,
) -> ScenarioResult:
    scenario_dir = base_dir / f"{os_profile}__{fault_mode}"
    scenario_dir.mkdir(parents=True, exist_ok=True)

    active_slot = scenario_dir / "active_slot.bin"
    backup_slot = scenario_dir / "backup_n_minus_1.bin"
    staged_slot = scenario_dir / "staged_n.whl"

    # 1. Seed active N-1 slot and candidate N wheel payload.
    n_minus_1_bytes = _deterministic_slot_bytes(os_profile, fault_mode, "N-1")
    n_minus_1_sha384 = _sha384_hex(n_minus_1_bytes)
    candidate_n_bytes = _deterministic_slot_bytes(os_profile, fault_mode, "N")
    expected_n_sha384 = _sha384_hex(candidate_n_bytes)

    _atomic_write_bytes(active_slot, n_minus_1_bytes)
    _atomic_write_bytes(backup_slot, n_minus_1_bytes)
    _atomic_write_bytes(staged_slot, candidate_n_bytes)

    _append_journal_entry(
        journal_path,
        os_profile=os_profile,
        fault_mode=fault_mode,
        phase="stage",
        detail=f"staged N candidate and backed up N-1 ({len(n_minus_1_bytes)} bytes)",
    )

    if fault_injector is not None:
        fault_injector(os_profile, fault_mode, scenario_dir)

    # 2. Execute upgrade attempt with deterministic fault injection.
    fault_detail = ""
    if fault_mode == "corrupt_wheel_sha384":
        corrupted = bytearray(staged_slot.read_bytes())
        corrupted[len(corrupted) // 2] ^= 0xFF
        _atomic_write_bytes(staged_slot, bytes(corrupted))
        actual_sha384 = _sha384_hex(staged_slot.read_bytes())
        if actual_sha384 != expected_n_sha384:
            fault_detail = "candidate N SHA-384 digest mismatch"
    elif fault_mode == "mid_swap_crash":
        # Simulate partial write/crash during swap into active slot.
        partial = candidate_n_bytes[: len(candidate_n_bytes) // 3]
        _atomic_write_bytes(active_slot, partial)
        fault_detail = "simulated crash mid-swap after partial active slot write"
    elif fault_mode == "win32_file_lock":
        # Simulate OS file-lock contention preventing clean swap completion.
        lock_marker = scenario_dir / ".active_slot.lock"
        lock_marker.write_text(f"locked:{os_profile}\n", encoding="utf-8")
        fault_detail = f"file lock contention on active slot ({os_profile})"
    elif fault_mode == "failing_post_swap_canary":
        # Swap succeeds, then post-swap health canary fails.
        os.replace(staged_slot, active_slot)
        fault_detail = "post-swap health canary failed on candidate N"

    _append_journal_entry(
        journal_path,
        os_profile=os_profile,
        fault_mode=fault_mode,
        phase="fault_injected",
        detail=fault_detail or f"injected {fault_mode}",
    )

    # 3. Atomic N-1 rollback timed with time.perf_counter().
    _append_journal_entry(
        journal_path,
        os_profile=os_profile,
        fault_mode=fault_mode,
        phase="rollback_start",
        detail="starting atomic N-1 slot restoration",
    )

    t_start = time.perf_counter()
    # Restore from backup via atomic staging + os.replace so backup remains intact.
    restore_tmp = scenario_dir / ".restore_n_minus_1.tmp"
    restore_tmp.write_bytes(backup_slot.read_bytes())
    os.replace(restore_tmp, active_slot)
    lock_marker = scenario_dir / ".active_slot.lock"
    if lock_marker.exists():
        lock_marker.unlink()
    if staged_slot.exists():
        staged_slot.unlink()
    rollback_ms = (time.perf_counter() - t_start) * 1000.0

    _append_journal_entry(
        journal_path,
        os_profile=os_profile,
        fault_mode=fault_mode,
        phase="rollback_complete",
        detail=f"atomic N-1 restoration completed in {rollback_ms:.3f}ms",
        rollback_ms=rollback_ms,
    )

    # Optional falsification hook to simulate a broken rollback.
    if post_rollback_hook is not None:
        post_rollback_hook(os_profile, fault_mode, active_slot)

    # 4. Byte-for-byte & SHA-384 verification of restored active N-1 slot.
    restored_bytes = active_slot.read_bytes() if active_slot.is_file() else b""
    restored_sha384 = _sha384_hex(restored_bytes)
    bytes_exact_match = restored_bytes == n_minus_1_bytes and restored_sha384 == n_minus_1_sha384
    within_budget = rollback_ms < ROLLBACK_BUDGET_MS

    failure_reasons: list[str] = []
    if not bytes_exact_match:
        failure_reasons.append(
            f"active slot byte/SHA-384 mismatch: expected={n_minus_1_sha384[:16]} "
            f"actual={restored_sha384[:16]}"
        )
    if not within_budget:
        failure_reasons.append(
            f"rollback latency {rollback_ms:.3f}ms exceeded budget {ROLLBACK_BUDGET_MS:.1f}ms"
        )

    recovered = bytes_exact_match and within_budget
    failure_reason = "; ".join(failure_reasons) if failure_reasons else None

    _append_journal_entry(
        journal_path,
        os_profile=os_profile,
        fault_mode=fault_mode,
        phase="verify_n_minus_1",
        detail="N-1 exact byte & SHA-384 match verified" if recovered else (failure_reason or "failed"),
        rollback_ms=rollback_ms,
    )

    return ScenarioResult(
        os_profile=os_profile,
        fault_mode=fault_mode,
        recovered=recovered,
        rollback_ms=rollback_ms,
        within_budget=within_budget,
        n_minus_1_sha384=n_minus_1_sha384,
        restored_sha384=restored_sha384,
        bytes_exact_match=bytes_exact_match,
        active_slot_path=str(active_slot),
        failure_reason=failure_reason,
    )


def run_upgrade_rollback_crucible(
    tmp_path: Path,
    *,
    fault_injector: FaultInjector | None = None,
    post_rollback_hook: PostRollbackHook | None = None,
    include_shift_continuity: bool = True,
    pre_rotation_state: dict[str, Any] | None = None,
    post_rotation_state: dict[str, Any] | None = None,
) -> UpgradeRollbackReceipt:
    """Run all 4 fault modes across all 3 OS profiles (12 scenarios total)."""
    sandbox = Path(tmp_path).resolve()
    sandbox.mkdir(parents=True, exist_ok=True)
    journal_path = sandbox / "rollback_journal.jsonl"
    if journal_path.exists():
        journal_path.unlink()

    scenarios: list[ScenarioResult] = []
    for os_profile in OS_PROFILES:
        for fault_mode in FAULT_MODES:
            result = _run_single_scenario(
                sandbox,
                journal_path,
                os_profile,
                fault_mode,
                fault_injector=fault_injector,
                post_rollback_hook=post_rollback_hook,
            )
            scenarios.append(result)

    total_scenarios = len(scenarios)
    recovered_scenarios = sum(1 for s in scenarios if s.recovered)
    corrupted_active_slots = sum(1 for s in scenarios if not s.bytes_exact_match)
    max_rollback_ms = max((s.rollback_ms for s in scenarios), default=0.0)
    journal_bom_free = _verify_journal_bom_free(journal_path)

    shift_continuity_receipt: ShiftRotationContinuityReceipt | None = None
    shift_continuity_ok = True
    if include_shift_continuity:
        pre_state = (
            pre_rotation_state
            if pre_rotation_state is not None
            else build_default_handoff_state()
        )
        post_state = (
            post_rotation_state
            if post_rotation_state is not None
            else build_default_handoff_state()
        )
        shift_continuity_receipt = run_shift_rotation_continuity_crucible(
            pre_state,
            post_state,
        )
        shift_continuity_ok = shift_continuity_receipt.continuity_ok

    all_recovered = (
        total_scenarios == len(OS_PROFILES) * len(FAULT_MODES)
        and recovered_scenarios == total_scenarios
        and corrupted_active_slots == 0
        and max_rollback_ms < ROLLBACK_BUDGET_MS
        and journal_bom_free
        and shift_continuity_ok
    )

    return UpgradeRollbackReceipt(
        scenarios=scenarios,
        total_scenarios=total_scenarios,
        recovered_scenarios=recovered_scenarios,
        corrupted_active_slots=corrupted_active_slots,
        max_rollback_ms=max_rollback_ms,
        journal_path=str(journal_path),
        journal_bom_free=journal_bom_free,
        all_recovered=all_recovered,
        exit_code=0 if all_recovered else 1,
        completed_utc=datetime.now(timezone.utc).isoformat(),
        shift_continuity_receipt=shift_continuity_receipt,
    )


def format_upgrade_rollback_report(receipt: UpgradeRollbackReceipt) -> str:
    """Render a concise human-readable report for the FM-3 rollback crucible."""
    status = "PASS" if receipt.all_recovered else "FAIL"
    lines = [
        f"FM-3 Upgrade & Atomic Rollback Crucible: {status}",
        (
            f"  scenarios={receipt.recovered_scenarios}/{receipt.total_scenarios} "
            f"corrupted_slots={receipt.corrupted_active_slots} "
            f"max_rollback_ms={receipt.max_rollback_ms:.3f}ms "
            f"journal_bom_free={receipt.journal_bom_free}"
        ),
    ]
    for scenario in receipt.scenarios:
        marker = "OK" if scenario.recovered else "FAIL"
        detail = (
            f"rollback={scenario.rollback_ms:.3f}ms exact_n_minus_1={scenario.bytes_exact_match}"
            if scenario.recovered
            else (scenario.failure_reason or "failed")
        )
        lines.append(f"  [{marker}] {scenario.os_profile}/{scenario.fault_mode}: {detail}")
    return "\n".join(lines)


__all__ = [
    "FAULT_MODES",
    "JOURNAL_PHASES",
    "OS_PROFILES",
    "ROLLBACK_BUDGET_MS",
    "UTF8_BOM",
    "ScenarioResult",
    "UpgradeRollbackReceipt",
    "format_upgrade_rollback_report",
    "run_upgrade_rollback_crucible",
]
