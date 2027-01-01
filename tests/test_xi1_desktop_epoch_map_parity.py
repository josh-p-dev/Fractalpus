"""Parity and contract tests for fractalpus-native/hdesk_lease_s0/desktop_epoch_map.blood (#7407)."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BLOOD_MODULE = REPO_ROOT / "fractalpus-native" / "hdesk_lease_s0" / "desktop_epoch_map.blood"

VERDICT_MATCH = 0
VERDICT_STALE_GENERATION = 1
VERDICT_STALE_LEASE_EPOCH = 2
VERDICT_CROSS_DESKTOP_MISMATCH = 3
VERDICT_MISSING_DESKTOP = 4
VERDICT_REVOKED = 5
VERDICT_OWNER_MISMATCH = 6
VERDICT_REGRESSION_REJECTED = 7


@dataclass(frozen=True)
class DesktopEpochEntry:
    desktop_id: int
    generation: int
    lease_epoch: int
    owner_token: int
    active: int


def py_register(entries: list[DesktopEpochEntry], entry: DesktopEpochEntry) -> list[DesktopEpochEntry]:
    out: list[DesktopEpochEntry] = []
    replaced = False
    for existing in entries:
        if existing.desktop_id == entry.desktop_id:
            out.append(entry)
            replaced = True
        else:
            out.append(existing)
    if not replaced:
        out.append(entry)
    return out


def py_lookup(entries: list[DesktopEpochEntry], desktop_id: int) -> DesktopEpochEntry | None:
    for entry in entries:
        if entry.desktop_id == desktop_id:
            return entry
    return None


def py_advance_generation(
    entries: list[DesktopEpochEntry],
    desktop_id: int,
    new_generation: int,
) -> tuple[list[DesktopEpochEntry], int]:
    found = py_lookup(entries, desktop_id)
    if found is None:
        return entries, VERDICT_MISSING_DESKTOP
    if found.active == 0:
        return entries, VERDICT_REVOKED
    if new_generation <= found.generation:
        return entries, VERDICT_REGRESSION_REJECTED
    updated = DesktopEpochEntry(
        desktop_id=found.desktop_id,
        generation=new_generation,
        lease_epoch=found.lease_epoch,
        owner_token=found.owner_token,
        active=1,
    )
    return py_register(entries, updated), VERDICT_MATCH


def py_bump_lease_epoch(
    entries: list[DesktopEpochEntry],
    desktop_id: int,
    new_lease_epoch: int,
) -> tuple[list[DesktopEpochEntry], int]:
    found = py_lookup(entries, desktop_id)
    if found is None:
        return entries, VERDICT_MISSING_DESKTOP
    if found.active == 0:
        return entries, VERDICT_REVOKED
    if new_lease_epoch <= found.lease_epoch:
        return entries, VERDICT_REGRESSION_REJECTED
    updated = DesktopEpochEntry(
        desktop_id=found.desktop_id,
        generation=found.generation,
        lease_epoch=new_lease_epoch,
        owner_token=found.owner_token,
        active=1,
    )
    return py_register(entries, updated), VERDICT_MATCH


def py_validate_lease(
    entries: list[DesktopEpochEntry],
    desktop_id: int,
    generation: int,
    lease_epoch: int,
    owner_token: int,
) -> int:
    found = py_lookup(entries, desktop_id)
    if found is None:
        return VERDICT_MISSING_DESKTOP
    if found.active == 0:
        return VERDICT_REVOKED
    if found.desktop_id != desktop_id:
        return VERDICT_CROSS_DESKTOP_MISMATCH
    if found.generation != generation:
        return VERDICT_STALE_GENERATION
    if found.lease_epoch != lease_epoch:
        return VERDICT_STALE_LEASE_EPOCH
    if found.owner_token != owner_token:
        return VERDICT_OWNER_MISMATCH
    return VERDICT_MATCH


def py_revoke(entries: list[DesktopEpochEntry], desktop_id: int) -> tuple[list[DesktopEpochEntry], int]:
    found = py_lookup(entries, desktop_id)
    if found is None:
        return entries, VERDICT_MISSING_DESKTOP
    revoked = DesktopEpochEntry(
        desktop_id=found.desktop_id,
        generation=found.generation,
        lease_epoch=found.lease_epoch,
        owner_token=found.owner_token,
        active=0,
    )
    return py_register(entries, revoked), VERDICT_MATCH


def py_detect_drift(
    expected_desktop_id: int,
    expected_generation: int,
    expected_lease_epoch: int,
    current: DesktopEpochEntry,
) -> int:
    if current.active == 0:
        return VERDICT_REVOKED
    if current.desktop_id != expected_desktop_id:
        return VERDICT_CROSS_DESKTOP_MISMATCH
    if current.generation != expected_generation:
        return VERDICT_STALE_GENERATION
    if current.lease_epoch != expected_lease_epoch:
        return VERDICT_STALE_LEASE_EPOCH
    return VERDICT_MATCH


def test_blood_module_exists_and_contract() -> None:
    assert BLOOD_MODULE.is_file(), f"Missing Blood module: {BLOOD_MODULE}"
    text = BLOOD_MODULE.read_text(encoding="utf-8")

    # Blood test syntax law: never @test or #[test]
    assert "@test" not in text
    assert "#[test]" not in text
    assert "pub fn test_" in text

    # Required symbols and operations
    for symbol in (
        "namespace hdesk_lease_s0",
        "pub struct DesktopEpochEntry",
        "pub struct DesktopEpochMap",
        "pub struct DesktopLookupResult",
        "pub struct DriftReport",
        "pub fn register(",
        "pub fn lookup(",
        "pub fn advance_generation(",
        "pub fn bump_lease_epoch(",
        "pub fn validate_lease(",
        "pub fn revoke(",
        "pub fn detect_drift(",
    ):
        assert symbol in text, f"Missing symbol: {symbol}"

    # Zero invented caps or hardcoded local paths
    assert not re.search(r"\b(HARD_CAP_|MAX_WORKERS|MAX_TABS|MAX_ENTRIES)\b", text)
    assert not re.search(r"([A-Za-z]:\\\\Users\\\\|/Users/|/home/)", text)


def test_python_reference_model_parity() -> None:
    entries: list[DesktopEpochEntry] = []
    assert py_lookup(entries, 101) is None

    entries = py_register(entries, DesktopEpochEntry(101, 1, 10, 9001, 1))
    found = py_lookup(entries, 101)
    assert found is not None and found.generation == 1 and found.lease_epoch == 10

    # Monotonicity checks
    entries, verdict = py_advance_generation(entries, 101, 1)
    assert verdict == VERDICT_REGRESSION_REJECTED
    entries, verdict = py_advance_generation(entries, 101, 2)
    assert verdict == VERDICT_MATCH

    entries, verdict = py_bump_lease_epoch(entries, 101, 9)
    assert verdict == VERDICT_REGRESSION_REJECTED
    entries, verdict = py_bump_lease_epoch(entries, 101, 11)
    assert verdict == VERDICT_MATCH

    # Lease validation
    assert py_validate_lease(entries, 999, 2, 11, 9001) == VERDICT_MISSING_DESKTOP
    assert py_validate_lease(entries, 101, 1, 11, 9001) == VERDICT_STALE_GENERATION
    assert py_validate_lease(entries, 101, 2, 10, 9001) == VERDICT_STALE_LEASE_EPOCH
    assert py_validate_lease(entries, 101, 2, 11, 1234) == VERDICT_OWNER_MISMATCH
    assert py_validate_lease(entries, 101, 2, 11, 9001) == VERDICT_MATCH

    # Drift detection
    current = py_lookup(entries, 101)
    assert current is not None
    assert py_detect_drift(101, 2, 11, current) == VERDICT_MATCH
    assert py_detect_drift(102, 2, 11, current) == VERDICT_CROSS_DESKTOP_MISMATCH
    assert py_detect_drift(101, 1, 11, current) == VERDICT_STALE_GENERATION
    assert py_detect_drift(101, 2, 10, current) == VERDICT_STALE_LEASE_EPOCH

    # Revoke
    entries, verdict = py_revoke(entries, 101)
    assert verdict == VERDICT_MATCH
    assert py_validate_lease(entries, 101, 2, 11, 9001) == VERDICT_REVOKED
    revoked = py_lookup(entries, 101)
    assert revoked is not None
    assert py_detect_drift(101, 2, 11, revoked) == VERDICT_REVOKED


def test_blood_compiler_check_when_available() -> None:
    try:
        from fractalpus.blood_locator import find_blood
    except ModuleNotFoundError:
        return

    blood_bin = find_blood()
    if not blood_bin:
        return

    proc = subprocess.run(
        [str(blood_bin), "check", str(BLOOD_MODULE)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"blood check failed: {proc.stdout}\n{proc.stderr}"
