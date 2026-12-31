"""Behavioral edge tests for Ghost Hands browser_farm and seat_runtime hardening."""

from __future__ import annotations

import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.ghost_hands import browser_farm as bf
from fractalpus.ghost_hands import seat_runtime as sr


class TestBrowserFarmHeadroomEdges:
    @pytest.mark.parametrize("bad_value", [True, False, 0, -1, -256.0, float("nan"), float("inf"), float("-inf"), "abc"])
    def test_probe_browser_headroom_rejects_invalid_ram(self, bad_value: object) -> None:
        with pytest.raises(bf.BrowserFarmError):
            bf.probe_browser_headroom(per_browser_ram_mb=bad_value)  # type: ignore[arg-type]

    def test_probe_browser_headroom_falls_back_on_non_finite_psutil(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake_psutil = SimpleNamespace(
            virtual_memory=lambda: SimpleNamespace(available=float("nan"), total=float("inf")),
            cpu_percent=lambda interval=None: float("nan"),
        )
        monkeypatch.setattr(bf, "_psutil", fake_psutil)
        snap = bf.probe_browser_headroom(per_browser_ram_mb=256.0)
        assert math.isfinite(snap.free_ram_mb)
        assert math.isfinite(snap.total_ram_mb)
        assert math.isfinite(snap.cpu_load_pct)
        assert snap.recommended_concurrency >= 1

    def test_dispatch_headroom_rejects_non_finite(self, tmp_path: Path) -> None:
        farm = bf.BrowserFarm(profiles_root=tmp_path / "profiles")
        with pytest.raises(bf.BrowserFarmError):
            bf.dispatch_browser_farm("headroom", {"per_browser_ram_mb": float("nan")}, farm=farm)
        with pytest.raises(bf.BrowserFarmError):
            bf.dispatch_browser_farm("headroom", {"per_browser_ram_mb": True}, farm=farm)


class TestBrowserFarmWindowBoundsEdges:
    @pytest.mark.parametrize(
        "bad_bounds",
        [
            "1234",
            b"1234",
            (0, 0, 100),
            (0, 0, 100, 100, 100),
            (True, 0, 100, 100),
            (0, 0, 0, 100),
            (0, 0, 100, -50),
            (float("nan"), 0, 100, 100),
            (0, float("inf"), 100, 100),
        ],
    )
    def test_provision_profile_rejects_invalid_bounds(self, tmp_path: Path, bad_bounds: object) -> None:
        farm = bf.BrowserFarm(profiles_root=tmp_path / "profiles")
        with pytest.raises(bf.BrowserFarmError):
            farm.provision_profile("agent-1", window_bounds=bad_bounds)  # type: ignore[arg-type]

    def test_provision_profile_valid_bounds_and_release(self, tmp_path: Path) -> None:
        farm = bf.BrowserFarm(profiles_root=tmp_path / "profiles")
        lease = farm.provision_profile("agent-ok", window_bounds=(10, 20, 800, 600))
        assert lease.window_bounds == (10, 20, 800, 600)
        assert lease.active is True
        res = farm.release_profile(lease.lease_id)
        assert res["released"] is True
        assert lease.active is False


class TestSeatRuntimeEdges:
    @pytest.mark.parametrize(
        "bad_event",
        [
            {"kind": "mouse_click", "x": True, "y": 10},
            {"kind": "mouse_click", "x": 10, "y": False},
            {"kind": "mouse_click", "x": float("nan"), "y": 10},
            {"kind": "mouse_click", "x": 10, "y": float("inf")},
            {"kind": "mouse_drag", "x": 1, "y": 2, "end_x": float("-inf"), "end_y": 4},
            {"kind": "mouse_scroll", "delta_y": True},
            {"kind": "mouse_scroll", "delta_y": float("nan")},
        ],
    )
    def test_hardware_input_event_rejects_bool_and_non_finite(self, bad_event: dict[str, object]) -> None:
        with pytest.raises(ValueError):
            sr.HardwareInputEvent.from_raw(bad_event)

    @pytest.mark.parametrize("w,h", [(0, 1080), (1920, -1), (True, 1080), (1920, False)])
    def test_build_win32_sendinput_structs_rejects_invalid_screen_size(self, w: object, h: object) -> None:
        event = sr.HardwareInputEvent(kind="mouse_click", x=10, y=20)
        with pytest.raises(ValueError):
            sr.build_win32_sendinput_structs(event, screen_width=w, screen_height=h)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"width": 0},
            {"height": -5},
            {"width": True},
            {"dpi_scale": 0.0},
            {"dpi_scale": -1.0},
            {"dpi_scale": float("nan")},
            {"dpi_scale": float("inf")},
            {"dpi_scale": True},
        ],
    )
    def test_native_windows_seat_rejects_invalid_dimensions(self, kwargs: dict[str, object]) -> None:
        with pytest.raises(ValueError):
            sr.NativeWindowsVirtualDesktopSeat(desktop_index=2, **kwargs)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"display_num": -1},
            {"display_num": True},
            {"width": 0},
            {"height": False},
        ],
    )
    def test_container_seat_rejects_invalid_params(self, kwargs: dict[str, object]) -> None:
        with pytest.raises(ValueError):
            sr.IsolatedDisplayContainerSeat(**kwargs)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_timeout", [0.0, -1.0, float("nan"), float("inf"), True, False])
    def test_container_seat_run_docker_rejects_invalid_timeout(self, bad_timeout: object) -> None:
        seat = sr.IsolatedDisplayContainerSeat(display_num=100)
        with pytest.raises(ValueError):
            seat._run_docker(["version"], timeout=bad_timeout)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_ttl", [-0.1, float("nan"), float("inf"), float("-inf"), True, False])
    def test_seat_manager_rejects_invalid_ttl_and_max_idle(self, bad_ttl: object) -> None:
        mgr = sr.SeatRuntimeManager()
        with pytest.raises(ValueError):
            mgr.acquire_lease("native_windows_virtual_desktop", ttl_seconds=bad_ttl)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            mgr.cleanup_stale_leases(max_idle_seconds=bad_ttl)  # type: ignore[arg-type]

    def test_seat_manager_valid_lease_lifecycle(self) -> None:
        with sr.SeatRuntimeManager() as mgr:
            seat = mgr.acquire_lease("native_windows_virtual_desktop", owner_id="tester", ttl_seconds=0.0)
            assert mgr.get_seat(seat.seat_id) is seat
            released = mgr.cleanup_stale_leases()
            assert released == [seat.seat_id]
            assert mgr.get_seat(seat.seat_id) is None
