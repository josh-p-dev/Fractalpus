"""Parity and hygiene tests for fractalpus-native/audio_route_s0/per_seat_bus_map.blood."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BLOOD_FILE = REPO_ROOT / "fractalpus-native" / "audio_route_s0" / "per_seat_bus_map.blood"
BLOOD_LOCATOR = REPO_ROOT / "fractalpus-native" / "toolchain" / "blood_locator.py"


def _find_blood() -> Path | None:
    """Locate the Blood compiler binary via blood_locator.py or PATH."""
    if BLOOD_LOCATOR.is_file():
        spec = importlib.util.spec_from_file_location("blood_locator", BLOOD_LOCATOR)
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            for attr in ("find_blood", "locate_blood", "get_blood_path"):
                fn = getattr(mod, attr, None)
                if callable(fn):
                    found = fn()
                    if found:
                        return Path(found)
    which = shutil.which("blood")
    return Path(which) if which else None


@dataclass
class _Binding:
    seat_id: str
    bus_id: str
    owner_pid: int
    gain_pct: int
    muted: bool
    active: bool = True


class PerSeatBusMapOracle:
    """Minimal pure-Python reference oracle for per_seat_bus_map.blood."""

    def __init__(self) -> None:
        self._bindings: list[_Binding] = []
        self._next_seq: int = 1

    def map_seat_bus(
        self,
        seat_id: str,
        owner_pid: int,
        gain_pct: int,
        muted: bool,
    ) -> tuple[bool, str, str, str]:
        if not seat_id:
            return (False, "empty_seat_id", seat_id, "")
        if gain_pct > 100:
            return (False, "invalid_gain", seat_id, "")
        for binding in self._bindings:
            if binding.active and binding.seat_id == seat_id:
                return (False, "seat_already_mapped", seat_id, binding.bus_id)
        for binding in self._bindings:
            if not binding.active:
                binding.seat_id = seat_id
                binding.owner_pid = owner_pid
                binding.gain_pct = gain_pct
                binding.muted = muted
                binding.active = True
                return (True, "ok", seat_id, binding.bus_id)
        bus_id = f"virt-bus-{self._next_seq}"
        self._next_seq += 1
        self._bindings.append(
            _Binding(
                seat_id=seat_id,
                bus_id=bus_id,
                owner_pid=owner_pid,
                gain_pct=gain_pct,
                muted=muted,
                active=True,
            )
        )
        return (True, "ok", seat_id, bus_id)

    def validate_route_access(
        self,
        seat_id: str,
        target_bus_id: str,
        caller_pid: int,
        gain_pct: int,
        muted: bool,
    ) -> tuple[bool, str, str, str]:
        if not seat_id:
            return (False, "empty_seat_id", seat_id, target_bus_id)
        if not target_bus_id:
            return (False, "empty_bus_id", seat_id, target_bus_id)
        if gain_pct > 100:
            return (False, "invalid_gain", seat_id, target_bus_id)
        target: _Binding | None = None
        for binding in self._bindings:
            if binding.active and binding.bus_id == target_bus_id:
                target = binding
                break
        if target is None:
            return (False, "unmapped_bus", seat_id, target_bus_id)
        if target.seat_id != seat_id:
            return (False, "cross_seat_bleed", seat_id, target_bus_id)
        if target.owner_pid != caller_pid:
            return (False, "owner_pid_mismatch", seat_id, target_bus_id)
        return (True, "muted" if muted else "ok", seat_id, target_bus_id)

    def unmap_seat_bus(
        self,
        seat_id: str,
        caller_pid: int,
    ) -> tuple[bool, str, str, str]:
        if not seat_id:
            return (False, "empty_seat_id", seat_id, "")
        target: _Binding | None = None
        for binding in self._bindings:
            if binding.active and binding.seat_id == seat_id:
                target = binding
                break
        if target is None:
            return (False, "seat_not_mapped", seat_id, "")
        if target.owner_pid != caller_pid:
            return (False, "owner_pid_mismatch", seat_id, target.bus_id)
        target.active = False
        return (True, "unmapped", seat_id, target.bus_id)


def test_blood_file_exists_and_hygiene() -> None:
    assert BLOOD_FILE.is_file(), f"Missing Blood source file: {BLOOD_FILE}"
    src = BLOOD_FILE.read_text(encoding="utf-8")
    assert "#[test]" not in src
    assert "@test" not in src
    forbidden = (
        "HARD_" + "CAP_",
        "MAX_" + "WORKERS",
        "MAX_" + "TABS",
    )
    for token in forbidden:
        assert token not in src, f"Forbidden token found: {token}"
    assert "pub fn test_" in src
    assert "-> u8" in src


def test_blood_check_passes() -> None:
    blood = _find_blood()
    if blood is None:
        pytest.skip("Blood compiler binary is unavailable")
    proc = subprocess.run(
        [str(blood), "check", str(BLOOD_FILE)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"blood check failed:\n{proc.stdout}\n{proc.stderr}"


def test_oracle_map_collision_bleed_unmap_reuse() -> None:
    oracle = PerSeatBusMapOracle()

    ok, reason, seat, bus_a = oracle.map_seat_bus("seat-a", 101, 80, False)
    assert (ok, reason, seat, bus_a) == (True, "ok", "seat-a", "virt-bus-1")

    ok, reason, _, _ = oracle.map_seat_bus("seat-a", 101, 80, False)
    assert (ok, reason) == (False, "seat_already_mapped")

    ok, reason, _, _ = oracle.map_seat_bus("seat-b", 202, 101, False)
    assert (ok, reason) == (False, "invalid_gain")

    ok, reason, _, bus_b = oracle.map_seat_bus("seat-b", 202, 50, False)
    assert (ok, reason, bus_b) == (True, "ok", "virt-bus-2")

    ok, reason, _, _ = oracle.validate_route_access("seat-a", bus_b, 101, 50, False)
    assert (ok, reason) == (False, "cross_seat_bleed")

    ok, reason, _, _ = oracle.validate_route_access("seat-a", bus_a, 999, 50, False)
    assert (ok, reason) == (False, "owner_pid_mismatch")

    ok, reason, _, _ = oracle.validate_route_access("seat-a", "virt-bus-99", 101, 50, False)
    assert (ok, reason) == (False, "unmapped_bus")

    ok, reason, _, _ = oracle.validate_route_access("seat-a", bus_a, 101, 150, False)
    assert (ok, reason) == (False, "invalid_gain")

    ok, reason, _, _ = oracle.validate_route_access("seat-a", bus_a, 101, 50, True)
    assert (ok, reason) == (True, "muted")

    ok, reason, _, released = oracle.unmap_seat_bus("seat-a", 101)
    assert (ok, reason, released) == (True, "unmapped", bus_a)

    ok, reason, _, bus_c = oracle.map_seat_bus("seat-c", 303, 75, False)
    assert (ok, reason, bus_c) == (True, "ok", bus_a)


def test_blood_declares_required_parity_symbols() -> None:
    src = BLOOD_FILE.read_text(encoding="utf-8")
    required = (
        "SeatBusBinding",
        "BusRouteResult",
        "PerSeatBusMap",
        "map_seat_bus",
        "validate_route_access",
        "unmap_seat_bus",
        "cross_seat_bleed",
        "owner_pid_mismatch",
        "seat_already_mapped",
        "invalid_gain",
    )
    for symbol in required:
        assert symbol in src, f"Missing required parity symbol: {symbol}"
