"""E2E behavioral tests for Ghost Hands browser_farm & seat_runtime isolation (#6956)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.browser_farm import (
    ALLOWED_HARDWARE_ACTIONS,
    FORBIDDEN_HOLLOWING_ACTIONS,
    FORBIDDEN_LAUNCH_FLAGS,
    BrowserFarm,
    BrowserFarmError,
    TabGroupSpec,
    probe_browser_headroom,
)
from fractalpus.ghost_hands.browser_farm import (
    CanonLawViolationError as BrowserCanonLawError,
)
from fractalpus.ghost_hands.seat_runtime import (
    FORBIDDEN_BYPASS_ACTIONS,
    IsolatedDisplayContainerSeat,
    NativeWindowsVirtualDesktopSeat,
    SeatRuntimeManager,
    probe_system_headroom,
)
from fractalpus.ghost_hands.seat_runtime import (
    CanonLawViolationError as SeatCanonLawError,
)


def _recording_hardware_driver(
    calls: list[tuple[str, str, dict[str, Any]]],
) -> Any:
    def _driver(lease_id: str, action_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((lease_id, action_type, dict(payload)))
        return {
            "ok": True,
            "driver": "recording_hardware_driver",
            "focus_steal_prevented": True,
        }

    return _driver


class TestBrowserFarmProfileIsolation:
    """Multi-seat private Chrome profile isolation and teardown."""

    def test_multi_seat_profiles_are_strictly_disjoint(self, tmp_path: Path) -> None:
        farm = BrowserFarm(profiles_root=tmp_path / "profiles", repo_root=tmp_path)
        leases = [
            farm.provision_profile(
                f"agent-{idx}",
                seat_id=f"seat-{idx}",
                tab_group_id=f"tg-{idx}",
                window_bounds=(idx * 100, idx * 50, 1280, 720),
            )
            for idx in range(3)
        ]

        assert len({lease.lease_id for lease in leases}) == 3
        assert len({lease.user_data_dir for lease in leases}) == 3
        assert len({lease.seat_id for lease in leases}) == 3
        assert len({lease.tab_group_id for lease in leases}) == 3

        for lease in leases:
            profile_dir = Path(lease.user_data_dir)
            assert profile_dir.is_dir()
            marker = json.loads((profile_dir / "ghost_hands_lease.json").read_text(encoding="utf-8"))
            assert marker["lease_id"] == lease.lease_id
            assert marker["seat_id"] == lease.seat_id
            assert marker["active"] is True

        # Writing state into seat 0 does not bleed into seats 1 or 2.
        sentinel = Path(leases[0].user_data_dir) / "seat0_state.txt"
        sentinel.write_text("seat-0-only", encoding="utf-8")
        assert not (Path(leases[1].user_data_dir) / "seat0_state.txt").exists()
        assert not (Path(leases[2].user_data_dir) / "seat0_state.txt").exists()

        # Releasing seat 0 cleans only seat 0.
        rel = farm.release_profile(leases[0].lease_id, cleanup_dir=True)
        assert rel["ok"] is True
        assert rel["released"] is True
        assert rel["cleaned_dir"] is True
        assert not Path(leases[0].user_data_dir).exists()
        assert Path(leases[1].user_data_dir).is_dir()
        assert Path(leases[2].user_data_dir).is_dir()

        status = farm.status()
        assert status["active_count"] == 2
        assert status["total_provisioned"] == 3
        assert status["total_released"] == 1

    def test_refuses_personal_browser_profile_directory(self, tmp_path: Path) -> None:
        synthetic_personal = tmp_path / "AppData" / "Local" / "Google" / "Chrome" / "User Data"
        with pytest.raises(BrowserFarmError, match="personal browser profile"):
            BrowserFarm(profiles_root=synthetic_personal, repo_root=tmp_path)

    def test_dry_run_launch_isolates_user_data_dir_and_rejects_forbidden_flags(
        self, tmp_path: Path
    ) -> None:
        farm = BrowserFarm(profiles_root=tmp_path / "profiles", repo_root=tmp_path)
        lease = farm.provision_profile("agent-launch", seat_id="seat-2")

        launch = farm.launch_browser(
            lease.lease_id,
            urls=("https://example.com",),
            dry_run=True,
        )
        assert launch["ok"] is True
        assert launch["dry_run"] is True
        cmd = launch["command"]
        assert f"--user-data-dir={lease.user_data_dir}" in cmd
        assert "--new-window" in cmd
        assert "--no-first-run" in cmd

        for flag in FORBIDDEN_LAUNCH_FLAGS:
            with pytest.raises(BrowserCanonLawError, match="remote-debugging"):
                farm.launch_browser(
                    lease.lease_id,
                    dry_run=True,
                    extra_args=(f"{flag}=9222",),
                )

        with pytest.raises(BrowserCanonLawError, match="profile override"):
            farm.launch_browser(
                lease.lease_id,
                dry_run=True,
                extra_args=("--user-data-dir=/tmp/override",),
            )

        assert len(farm.violation_audit_log) == len(FORBIDDEN_LAUNCH_FLAGS) + 1

    def test_canon_law_hardware_only_actions_and_payload_guard(self, tmp_path: Path) -> None:
        farm = BrowserFarm(profiles_root=tmp_path / "profiles", repo_root=tmp_path)
        lease = farm.provision_profile("agent-hw", seat_id="seat-3")
        recorded: list[tuple[str, str, dict[str, Any]]] = []
        driver = _recording_hardware_driver(recorded)

        for action in sorted(ALLOWED_HARDWARE_ACTIONS):
            receipt = farm.send_hardware_action(
                lease.lease_id,
                action,
                {"x": 10, "y": 20},
                hardware_driver=driver,
            )
            assert receipt.ok is True
            assert receipt.focus_steal_prevented is True
            assert receipt.driver == "recording_hardware_driver"

        for forbidden in sorted(FORBIDDEN_HOLLOWING_ACTIONS):
            with pytest.raises(BrowserCanonLawError):
                farm.send_hardware_action(lease.lease_id, forbidden, {})

        with pytest.raises(BrowserCanonLawError, match="Forbidden bypass marker"):
            farm.send_hardware_action(
                lease.lease_id,
                "type_text",
                {"text": "Runtime.evaluate('1+1')"},
                hardware_driver=driver,
            )

    def test_tab_group_navigation_uses_hardware_driver_only(self, tmp_path: Path) -> None:
        farm = BrowserFarm(profiles_root=tmp_path / "profiles", repo_root=tmp_path)
        lease = farm.provision_profile("agent-tg", seat_id="seat-4")
        recorded: list[tuple[str, str, dict[str, Any]]] = []
        driver = _recording_hardware_driver(recorded)

        spec = TabGroupSpec(
            tab_group_id="tg-isolated",
            title="Isolated",
            color="green",
            urls=("https://example.org",),
        )
        res = farm.open_tab_group(lease.lease_id, spec, hardware_driver=driver)
        assert res["ok"] is True
        action_sequence = [entry[1] for entry in recorded]
        assert action_sequence == ["focus_isolated_window", "key_combo", "type_text", "key_press"]


class TestSeatRuntimeIsolationAndCleanup:
    """SeatRuntimeManager isolation, exception-safe teardown, and Canon Law 1."""

    def test_desktop_1_protection_is_enforced(self) -> None:
        with pytest.raises(SeatCanonLawError, match="desktop_index must be >= 2"):
            NativeWindowsVirtualDesktopSeat(desktop_index=1)

        with pytest.raises(SeatCanonLawError, match="Desktop 1 is always protected"):
            NativeWindowsVirtualDesktopSeat(desktop_index=2, allow_desktop_1_focus_steal=True)

        seat = NativeWindowsVirtualDesktopSeat(desktop_index=2)
        assert seat.allow_desktop_1_focus_steal is False
        yield_info = seat.check_human_yield()
        assert yield_info["desktop_1_protected"] is True
        assert yield_info["desktop_index"] == 2

    def test_context_manager_releases_seat_on_exception(self) -> None:
        mgr = SeatRuntimeManager()
        with pytest.raises(RuntimeError, match="boom"), mgr.lease(
            NativeWindowsVirtualDesktopSeat.surface_kind,
            owner_id="worker-a",
            desktop_index=2,
        ) as seat:
            assert mgr.get_seat(seat.seat_id) is seat
            assert len(mgr.list_seats()) == 1
            raise RuntimeError("boom")

        assert mgr.list_seats() == []
        assert mgr.get_lease(seat.seat_id) is None

    def test_stale_lease_cleanup_preserves_fresh_seats(self) -> None:
        mgr = SeatRuntimeManager()
        stale = mgr.acquire_lease(
            NativeWindowsVirtualDesktopSeat.surface_kind,
            owner_id="stale-owner",
            ttl_seconds=1.0,
            desktop_index=2,
        )
        fresh = mgr.acquire_lease(
            IsolatedDisplayContainerSeat.surface_kind,
            owner_id="fresh-owner",
            ttl_seconds=10.0,
            display_num=101,
        )
        base_ns = 1_000_000_000
        assert mgr.heartbeat_lease(stale.seat_id, now_ns=base_ns) is True
        assert mgr.heartbeat_lease(fresh.seat_id, now_ns=base_ns + 5_000_000_000) is True

        expired = mgr.cleanup_stale_leases(now_ns=base_ns + 6_000_000_000)
        assert expired == [stale.seat_id]
        assert mgr.get_seat(stale.seat_id) is None
        assert mgr.get_seat(fresh.seat_id) is fresh

        assert mgr.release_all() == 1
        assert mgr.list_seats() == []

    def test_ax_tree_is_strictly_read_only_and_bypass_actions_rejected(self) -> None:
        seat = NativeWindowsVirtualDesktopSeat(desktop_index=3)
        tree = seat.read_ax_tree()
        assert tree["read_only"] is True
        assert tree["seat_id"] == seat.seat_id

        with pytest.raises(SeatCanonLawError):
            seat.read_ax_tree(allow_write=True)
        with pytest.raises(SeatCanonLawError):
            seat.read_ax_tree(mutate=True)
        with pytest.raises(SeatCanonLawError):
            seat.write_ax_tree({"name": "x"})
        with pytest.raises(SeatCanonLawError):
            seat.mutate_ax({"name": "x"})

        for forbidden in sorted(FORBIDDEN_BYPASS_ACTIONS):
            with pytest.raises(SeatCanonLawError):
                seat.send_hardware_input({"kind": forbidden})


class TestDynamicHeadroomNoInventedCaps:
    """Concurrency recommendations come from live OS headroom, not static caps."""

    def test_headroom_probes_return_positive_finite_values(self) -> None:
        browser_hr = probe_browser_headroom(per_browser_ram_mb=256.0)
        assert browser_hr.free_ram_mb > 0
        assert browser_hr.total_ram_mb >= browser_hr.free_ram_mb
        assert browser_hr.cpu_count >= 1
        assert browser_hr.recommended_concurrency >= 1

        seat_hr = probe_system_headroom()
        assert seat_hr.cpu_count >= 1
        assert seat_hr.recommended_seats >= 1
