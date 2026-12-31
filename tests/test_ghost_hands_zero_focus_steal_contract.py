"""Contract tests for Ghost Hands zero focus-steal, isolation, cleanup, and Canon Law 1."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.ghost_hands.browser_farm import (
    BrowserFarm,
    BrowserFarmError,
)
from fractalpus.ghost_hands.browser_farm import (
    CanonLawViolationError as BrowserCanonLawViolationError,
)
from fractalpus.ghost_hands.seat_runtime import (
    CanonLawViolationError as SeatCanonLawViolationError,
)
from fractalpus.ghost_hands.seat_runtime import (
    NativeWindowsVirtualDesktopSeat,
    SeatRuntimeManager,
)


def _synthetic_chrome_profile(base: Path) -> Path:
    return base / "AppData" / "Local" / "Google" / "Chrome" / "User Data"


def test_desktop_1_protection() -> None:
    with pytest.raises(SeatCanonLawViolationError):
        NativeWindowsVirtualDesktopSeat(desktop_index=1)
    with pytest.raises(SeatCanonLawViolationError):
        NativeWindowsVirtualDesktopSeat(desktop_index=0)
    with pytest.raises(SeatCanonLawViolationError):
        NativeWindowsVirtualDesktopSeat(desktop_index=2, allow_desktop_1_focus_steal=True)

    seat = NativeWindowsVirtualDesktopSeat(desktop_index=2)
    status = seat.check_human_yield()
    assert status["desktop_1_protected"] is True
    assert status["desktop_index"] == 2


def test_browser_farm_isolated_profile_provisioning(tmp_path: Path) -> None:
    farm = BrowserFarm(profiles_root=tmp_path / "profiles", repo_root=tmp_path)
    lease_a = farm.provision_profile("agent-alpha")
    lease_b = farm.provision_profile("agent-beta")

    assert lease_a.user_data_dir != lease_b.user_data_dir
    assert Path(lease_a.user_data_dir).is_dir()
    assert Path(lease_b.user_data_dir).is_dir()

    personal_dir = _synthetic_chrome_profile(tmp_path / "synthetic-home")
    with pytest.raises(BrowserFarmError):
        BrowserFarm(profiles_root=personal_dir, repo_root=tmp_path)


@pytest.mark.parametrize(
    "flag",
    [
        "--remote-debugging-port=9222",
        "--remote-debugging-pipe",
        "--user-data-dir=/tmp/other",
    ],
)
def test_browser_farm_launch_rejects_forbidden_flags(tmp_path: Path, flag: str) -> None:
    farm = BrowserFarm(profiles_root=tmp_path / "profiles", repo_root=tmp_path)
    lease = farm.provision_profile("agent-flags")

    with pytest.raises(BrowserCanonLawViolationError):
        farm.launch_browser(lease.lease_id, dry_run=True, extra_args=[flag])

    assert len(farm.violation_audit_log) == 1
    assert farm.violation_audit_log[0]["lease_id"] == lease.lease_id
    assert farm.violation_audit_log[0]["detail"] == flag


def test_clean_release_and_cleanup_on_error(tmp_path: Path) -> None:
    manager = SeatRuntimeManager()
    captured_seat_id: list[str] = []

    with (
        pytest.raises(RuntimeError, match="boom"),
        manager.lease(NativeWindowsVirtualDesktopSeat.surface_kind, desktop_index=2) as seat,
    ):
        captured_seat_id.append(seat.seat_id)
        raise RuntimeError("boom")

    assert manager.get_seat(captured_seat_id[0]) is None
    assert manager.get_lease(captured_seat_id[0]) is None

    class _FailingCloseSeat(NativeWindowsVirtualDesktopSeat):
        def close(self) -> None:
            raise OSError("close failed")

    failing_seat = _FailingCloseSeat(desktop_index=2)
    manager._seats[failing_seat.seat_id] = failing_seat
    assert manager.release_seat(failing_seat.seat_id) is True
    assert manager.get_seat(failing_seat.seat_id) is None

    farm = BrowserFarm(profiles_root=tmp_path / "profiles", repo_root=tmp_path)
    lease = farm.provision_profile("agent-cleanup")
    profile_dir = Path(lease.user_data_dir)
    assert profile_dir.exists()

    result = farm.release_profile(lease.lease_id, cleanup_dir=True)
    assert result["released"] is True
    assert result["cleaned_dir"] is True
    assert lease.active is False
    assert not profile_dir.exists()


def test_canon_law_1_fail_closed_rejection(tmp_path: Path) -> None:
    farm = BrowserFarm(profiles_root=tmp_path / "profiles", repo_root=tmp_path)
    lease = farm.provision_profile("agent-canon")

    with pytest.raises(BrowserCanonLawViolationError):
        farm.send_hardware_action(lease.lease_id, "runtime.evaluate", {})
    with pytest.raises(BrowserCanonLawViolationError):
        farm.send_hardware_action(lease.lease_id, "wm_settext", {"text": "x"})
    with pytest.raises(BrowserCanonLawViolationError):
        farm.send_hardware_action(
            lease.lease_id,
            "type_text",
            {"text": "call runtime.evaluate() now"},
        )

    seat = NativeWindowsVirtualDesktopSeat(desktop_index=2)
    with pytest.raises(SeatCanonLawViolationError):
        seat.read_ax_tree(allow_write=True)
    with pytest.raises(SeatCanonLawViolationError):
        seat.read_ax_tree(mutate=True)
    with pytest.raises(SeatCanonLawViolationError):
        seat.write_ax_tree()
    with pytest.raises(SeatCanonLawViolationError):
        seat.mutate_ax()
    with pytest.raises(SeatCanonLawViolationError):
        seat.send_hardware_input({"kind": "ax_write"})
