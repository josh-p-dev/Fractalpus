"""Behavioral tests for ZOrderCollisionArbiter and SeatFabricSupervisor integration."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.desktop_pool.seat_fabric_supervisor import SeatFabricSupervisor
from fractalpus.desktop_pool.zorder_collision_arbiter import (
    DEFAULT_DESKTOP_1_ID,
    SeatWindowState,
    WindowBounds,
    ZOrderCollisionArbiter,
)


def _window(
    seat_id: str,
    *,
    x: float = 0.0,
    y: float = 0.0,
    width: float = 400.0,
    height: float = 300.0,
    z_index: int = 1,
    desktop_id: str = DEFAULT_DESKTOP_1_ID,
    visible: bool = True,
    minimized: bool = False,
    has_foreground: bool = False,
    window_id: str | None = None,
) -> SeatWindowState:
    return SeatWindowState(
        seat_id=seat_id,
        window_id=window_id or f"win-{seat_id}",
        bounds=WindowBounds(x=x, y=y, width=width, height=height),
        z_index=z_index,
        desktop_id=desktop_id,
        visible=visible,
        minimized=minimized,
        has_foreground=has_foreground,
    )


def test_non_overlapping_windows_allowed() -> None:
    arbiter = ZOrderCollisionArbiter(clock_ms=lambda: 1000.0)
    arbiter.register_window(_window("seat-a", x=0, y=0, width=400, height=300, has_foreground=True))
    arbiter.register_window(_window("seat-b", x=500, y=0, width=400, height=300))

    verdict = arbiter.arbitrate_dispatch("seat-a")
    assert verdict.allowed is True
    assert verdict.action == "allow"
    assert verdict.collisions == ()
    assert verdict.foreground_contention is None
    assert verdict.reason == "clear"


def test_overlapping_zorder_collision_identifies_occluder_and_area() -> None:
    arbiter = ZOrderCollisionArbiter(clock_ms=lambda: 2000.0)
    arbiter.register_window(
        _window("seat-bottom", x=0, y=0, width=300, height=200, z_index=2, has_foreground=True)
    )
    arbiter.register_window(
        _window("seat-top", x=100, y=50, width=300, height=200, z_index=5)
    )

    collisions = arbiter.detect_collisions("seat-bottom")
    assert len(collisions) == 1
    col = collisions[0]
    assert col.occluder_seat_id == "seat-top"
    assert col.occluded_seat_id == "seat-bottom"
    assert col.intersection_area == 200.0 * 150.0

    verdict = arbiter.arbitrate_dispatch("seat-bottom")
    assert verdict.allowed is False
    assert verdict.action == "defer_collision"
    assert len(verdict.collisions) == 1


def test_minimized_hidden_zero_area_and_other_desktop_ignored() -> None:
    arbiter = ZOrderCollisionArbiter(clock_ms=lambda: 3000.0)
    arbiter.register_window(
        _window("seat-a", x=0, y=0, width=400, height=300, z_index=1, has_foreground=True)
    )
    arbiter.register_window(
        _window("seat-min", x=0, y=0, width=400, height=300, z_index=9, minimized=True)
    )
    arbiter.register_window(
        _window("seat-hidden", x=0, y=0, width=400, height=300, z_index=9, visible=False)
    )
    arbiter.register_window(
        _window("seat-zero", x=0, y=0, width=0, height=300, z_index=9)
    )
    arbiter.register_window(
        _window("seat-d2", x=0, y=0, width=400, height=300, z_index=9, desktop_id="desktop-2")
    )

    verdict = arbiter.arbitrate_dispatch("seat-a")
    assert verdict.allowed is True
    assert verdict.collisions == ()


def test_desktop_1_foreground_contention_variants() -> None:
    arbiter = ZOrderCollisionArbiter(clock_ms=lambda: 4000.0)
    arbiter.register_window(_window("seat-a", x=0, y=0, width=200, height=200))
    arbiter.register_window(_window("seat-b", x=300, y=0, width=200, height=200))

    # No foreground owner tracked yet.
    v_none = arbiter.arbitrate_dispatch("seat-a")
    assert v_none.allowed is False
    assert v_none.action == "defer_foreground_contention"
    assert v_none.foreground_contention is not None
    assert v_none.foreground_contention.contention_type == "no_foreground_owner"

    # Another active seat holds Desktop-1 foreground.
    arbiter.set_foreground_owner(DEFAULT_DESKTOP_1_ID, "seat-b")
    v_other = arbiter.arbitrate_dispatch("seat-a")
    assert v_other.allowed is False
    assert v_other.action == "defer_foreground_contention"
    assert v_other.foreground_contention is not None
    assert v_other.foreground_contention.contention_type == "other_seat_foreground"
    assert v_other.foreground_contention.foreground_owner == "seat-b"

    # External window holds Desktop-1 foreground.
    v_ext = arbiter.arbitrate_dispatch("seat-a", foreground_owner="external-dialog-hwnd")
    assert v_ext.allowed is False
    assert v_ext.action == "defer_foreground_contention"
    assert v_ext.foreground_contention is not None
    assert v_ext.foreground_contention.contention_type == "external_window_foreground"

    # Target seat holds Desktop-1 foreground.
    arbiter.set_foreground_owner(DEFAULT_DESKTOP_1_ID, "seat-a")
    v_ok = arbiter.arbitrate_dispatch("seat-a")
    assert v_ok.allowed is True
    assert v_ok.action == "allow"


def test_atomic_receipt_written_and_roundtrips(tmp_path: Path) -> None:
    arbiter = ZOrderCollisionArbiter(clock_ms=lambda: 5000.0)
    arbiter.register_window(_window("seat-a", x=0, y=0, width=400, height=300, has_foreground=True))

    receipt_file = tmp_path / "receipts" / "verdict_seat_a.json"
    verdict = arbiter.arbitrate_dispatch("seat-a", receipt_path=receipt_file)
    assert verdict.receipt_path == str(receipt_file)
    assert receipt_file.is_file()

    payload = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert payload["allowed"] is True
    assert payload["action"] == "allow"
    assert payload["seat_id"] == "seat-a"
    assert payload["desktop_id"] == DEFAULT_DESKTOP_1_ID
    assert payload["timestamp_ms"] == 5000.0
    assert payload["receipt_path"] == str(receipt_file)


def test_supervisor_live_integration_and_cleanup(tmp_path: Path) -> None:
    supervisor = SeatFabricSupervisor()

    supervisor.register_seat_window(
        _window("seat-1", x=0, y=0, width=500, height=400, z_index=1, has_foreground=True)
    )
    supervisor.register_seat_window(
        _window("seat-2", x=250, y=100, width=500, height=400, z_index=3)
    )

    receipt_file = tmp_path / "supervisor_verdict.json"
    v_col = supervisor.arbitrate_seat_input_dispatch("seat-1", receipt_path=receipt_file)
    assert v_col.allowed is False
    assert v_col.action == "defer_collision"
    assert receipt_file.is_file()

    # Releasing seat-2 removes its window state, clearing the collision for seat-1.
    supervisor.release_seat("seat-2")
    v_clear = supervisor.arbitrate_seat_input_dispatch("seat-1")
    assert v_clear.allowed is True
    assert v_clear.action == "allow"

    history = supervisor.recent_zorder_verdicts(seat_id="seat-1")
    assert len(history) == 2

    supervisor.teardown_all()
    assert supervisor.zorder_arbiter.list_windows() == ()


def test_many_non_overlapping_seats_no_invented_caps() -> None:
    arbiter = ZOrderCollisionArbiter(clock_ms=lambda: 6000.0)
    total_seats = 60
    for idx in range(total_seats):
        arbiter.register_window(
            _window(
                f"seat-{idx:03d}",
                x=float(idx * 500),
                y=0.0,
                width=400.0,
                height=300.0,
                z_index=idx,
            )
        )

    assert len(arbiter.list_windows()) == total_seats
    for idx in range(total_seats):
        sid = f"seat-{idx:03d}"
        arbiter.set_foreground_owner(DEFAULT_DESKTOP_1_ID, sid)
        verdict = arbiter.arbitrate_dispatch(sid)
        assert verdict.allowed is True
        assert verdict.action == "allow"
