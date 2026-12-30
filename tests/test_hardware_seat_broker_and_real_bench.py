"""Behavioral tests for HardwareSeatBroker, input purity gating, and real bench.rs."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fractalpus.ghost_hands.hardware_seat_broker import (
    HardwareSeatBroker,
    InputPurityError,
    SeatPlane,
    build_ghost_handsd_bench_command,
    input_purity_gate,
    validate_input_purity,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
BENCH_RS_PATH = (
    REPO_ROOT
    / "crates"
    / "fractalpus-ghost-hands"
    / "src"
    / "bin"
    / "ghost_handsd_cells"
    / "bench.rs"
)


class TestInputPurityGate:
    @pytest.mark.parametrize(
        "banned_method",
        [
            "bpy",
            "bpy.ops.mesh.primitive_cube_add",
            "WM_SETTEXT",
            "wm_settext",
            "CDP Runtime.evaluate",
            "cdp",
            "fluidsynth",
            "reaper -renderproject",
            "osc",
            "urllib",
            "urllib.request.urlopen",
        ],
    )
    def test_rejects_banned_shortcuts(self, banned_method: str) -> None:
        with pytest.raises(InputPurityError):
            validate_input_purity(banned_method)
        with pytest.raises(InputPurityError):
            input_purity_gate(banned_method)

    @pytest.mark.parametrize(
        "allowed_method",
        [
            "mouse_move",
            "mouse_click",
            "mouse_drag",
            "mouse_scroll",
            "key_press",
            "key_down",
            "key_up",
            "send_input",
            "uinput",
        ],
    )
    def test_accepts_genuine_hardware_input(self, allowed_method: str) -> None:
        assert input_purity_gate(allowed_method) == allowed_method


class TestHardwareSeatBroker:
    def test_concurrent_disjoint_allocation_and_reallocation(self) -> None:
        broker = HardwareSeatBroker()
        planes = [SeatPlane.WINDOWS_ISOLATED, SeatPlane.LINUX_UINPUT]

        def _allocate(idx: int):
            plane = planes[idx % 2]
            return broker.acquire_seat(plane, owner_id=f"worker-{idx}")

        with ThreadPoolExecutor(max_workers=12) as pool:
            leases = list(pool.map(_allocate, range(24)))

        seat_ids = {lease.seat_id for lease in leases}
        plane_displays = {(lease.plane, lease.display_id) for lease in leases}
        assert len(seat_ids) == 24
        assert len(plane_displays) == 24
        assert all(lease.isolated for lease in leases)
        assert all(lease.display_id != 1 for lease in leases)

        released = leases[0]
        assert broker.release_seat(released.seat_id) is True
        assert broker.release_seat(released.seat_id) is False

        reallocated = broker.acquire_seat(released.plane, owner_id="worker-reused")
        assert reallocated.plane == released.plane
        assert reallocated.display_id == released.display_id
        assert reallocated.seat_id != released.seat_id

    def test_rejects_desktop_1_and_primary_desktop_when_isolated(self) -> None:
        broker = HardwareSeatBroker()
        with pytest.raises(PermissionError):
            broker.acquire_seat(SeatPlane.WINDOWS_ISOLATED, desktop_id=1)
        with pytest.raises(PermissionError):
            broker.acquire_seat(SeatPlane.WINDOWS_ISOLATED, display_id=1)
        with pytest.raises(PermissionError):
            broker.acquire_seat(SeatPlane.LINUX_UINPUT, is_primary_desktop=True)

    def test_dispatch_enforces_input_purity_gate(self) -> None:
        broker = HardwareSeatBroker()
        lease = broker.acquire_seat(SeatPlane.WINDOWS_ISOLATED, owner_id="author-1")

        event = broker.dispatch_hardware_input(
            lease.seat_id, "mouse_click", {"x": 120, "y": 240, "button": "left"}
        )
        assert event["input_purity_verified"] is True
        assert event["method"] == "mouse_click"
        assert event["plane"] == SeatPlane.WINDOWS_ISOLATED.value

        with pytest.raises(InputPurityError):
            broker.dispatch_hardware_input(lease.seat_id, "CDP Runtime.evaluate", {"expr": "1+1"})

    def test_shared_world_state_fabric_and_persistence(self, tmp_path: Path) -> None:
        state_file = tmp_path / "world_state.json"
        broker = HardwareSeatBroker(state_path=state_file)
        win_lease = broker.acquire_seat(SeatPlane.WINDOWS_ISOLATED, owner_id="win")
        lin_lease = broker.acquire_seat(SeatPlane.LINUX_UINPUT, owner_id="lin")

        e1 = broker.publish_world_state(
            win_lease.seat_id,
            dirty_tiles=("0,0", "1,0"),
            frame_hash="sha256:aaa111",
            timestamp_ms=1000,
        )
        e2 = broker.publish_world_state(
            lin_lease.seat_id,
            dirty_tiles=("2,1",),
            frame_hash="sha256:bbb222",
            timestamp_ms=1010,
        )

        assert e2.revision == e1.revision + 1
        assert broker.read_world_state(win_lease.seat_id) == e1
        assert broker.read_world_state(lin_lease.seat_id) == e2
        assert e1.plane == SeatPlane.WINDOWS_ISOLATED
        assert e2.plane == SeatPlane.LINUX_UINPUT
        assert e1.dirty_tiles == ("0,0", "1,0")
        assert e2.frame_hash == "sha256:bbb222"
        assert e2.timestamp_ms == 1010

        reloaded = HardwareSeatBroker(state_path=state_file)
        snap = reloaded.snapshot_world_state()
        assert snap[win_lease.seat_id] == e1
        assert snap[lin_lease.seat_id] == e2

    def test_bench_command_builder(self) -> None:
        cmd = build_ghost_handsd_bench_command(
            addr="127.0.0.1:9000", iterations=5, plane=SeatPlane.LINUX_UINPUT
        )
        assert cmd == [
            "ghost-handsd",
            "bench",
            "--addr",
            "127.0.0.1:9000",
            "--iterations",
            "5",
            "--plane",
            "linux_uinput",
        ]


class TestRealBenchRsContract:
    def test_bench_rs_includes_real_hardware_input_and_frame_capture(self) -> None:
        assert BENCH_RS_PATH.exists(), f"Missing {BENCH_RS_PATH}"
        source = BENCH_RS_PATH.read_text(encoding="utf-8")
        assert "input_purity_verified" in source
        assert "PING" not in source or "PONG" not in source or "capture" in source.lower()
        assert "frame" in source.lower()
