"""Tests for ZO-2 #7826 Virtual-Desktop Focus-Isolation Telemetry."""

from __future__ import annotations

import json
import threading

import pytest

from fractalpus.desktop_pool.focus_isolation_telemetry import (
    FocusIsolationTelemetry,
)
from fractalpus.desktop_pool.virtual_desktop_allocator import (
    NoopVirtualDesktopBackend,
    VirtualDesktopAllocator,
)


class _Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self._now = start

    def __call__(self) -> float:
        self._now += 1.0
        return self._now


class _FailingDestroyBackend(NoopVirtualDesktopBackend):
    def destroy_desktop(self, desktop_id: str) -> bool:
        raise RuntimeError(f"backend destroy failure for {desktop_id}")


def test_clean_isolated_leases_and_json_receipts() -> None:
    clock = _Clock()
    telemetry = FocusIsolationTelemetry(clock=clock)

    r2 = telemetry.register_lease(
        desktop_id="desk-2",
        seat_id="seat-2",
        desktop_index=2,
        hdesk_uri="hdesk://desktop-2",
        epoch=1,
        lease_token="tok-2",
    )
    assert r2.state == "bound"
    assert r2.verified_zero_focus_steal is True

    r3 = telemetry.register_lease(
        desktop_id="desk-3",
        seat_id="seat-3",
        desktop_index=3,
        hdesk_uri="hdesk://desktop-3",
        epoch=2,
        lease_token="tok-3",
    )
    assert r3.state == "bound"

    active2 = telemetry.mark_active(
        "desk-2",
        epoch=1,
        lease_token="tok-2",
        foreground_window="chrome-seat-2",
        foreground_desktop_index=2,
        foreground_desktop_uri="hdesk://desktop-2",
    )
    assert active2.state == "active"
    assert active2.observation_count == 1
    assert active2.verified_zero_focus_steal is True

    obs3 = telemetry.record_observation(
        desktop_id="desk-3",
        foreground_window="editor-seat-3",
        foreground_desktop_index=3,
        foreground_desktop_uri="HDESK://DESKTOP-3/",
        epoch=2,
        lease_token="tok-3",
    )
    assert obs3.ok is True
    assert obs3.violated is False
    assert obs3.violation_kind is None
    assert obs3.violation is None
    json.dumps(obs3.to_dict())

    fin2 = telemetry.finalize_lease("desk-2")
    fin3 = telemetry.finalize_lease("desk-3")
    assert fin2.state == "released"
    assert fin2.verified_zero_focus_steal is True
    assert fin3.state == "released"
    assert fin3.verified_zero_focus_steal is True
    json.dumps(fin2.to_dict())
    json.dumps(fin3.to_dict())

    summary = telemetry.summary()
    json.dumps(summary)
    assert summary["total_leases"] == 2
    assert summary["live_leases"] == 0
    assert summary["released_leases"] == 2
    assert summary["failed_leases"] == 0
    assert summary["total_observations"] == 2
    assert summary["total_focus_steals"] == 0
    assert summary["verified_zero_focus_steal"] is True


@pytest.mark.parametrize(
    ("bad_index", "bad_uri"),
    [
        (1, "hdesk://desktop-2"),
        (0, "hdesk://desktop-2"),
        (-1, "hdesk://desktop-2"),
        (None, "default"),
        (None, "desktop-1"),
        (None, "desktop_1"),
        (None, "desktop1"),
        (None, "winsta0/default"),
        (None, "primary"),
        (None, "hdesk://desktop-1"),
        (None, "hdesk://default"),
        (None, "winsta0\\desktop-1"),
        (None, "hdesk://primary"),
        (None, "winsta0/desktop_1"),
    ],
)
def test_desktop_1_focus_steal_fails_closed(
    bad_index: int | None,
    bad_uri: str | None,
) -> None:
    telemetry = FocusIsolationTelemetry(clock=_Clock())
    telemetry.register_lease(
        desktop_id="desk-2",
        seat_id="seat-2",
        desktop_index=2,
        hdesk_uri="hdesk://desktop-2",
        epoch=1,
        lease_token="tok-2",
    )
    telemetry.mark_active("desk-2", epoch=1, lease_token="tok-2")

    res = telemetry.record_observation(
        desktop_id="desk-2",
        foreground_window="stolen-window",
        foreground_desktop_index=bad_index,
        foreground_desktop_uri=bad_uri,
        epoch=1,
        lease_token="tok-2",
    )
    assert res.ok is False
    assert res.violated is True
    assert res.violation_kind == "desktop_1_focus_steal"
    assert res.violation is not None

    receipt = telemetry.get_receipt("desk-2")
    assert receipt is not None
    assert receipt.state == "failed"
    assert receipt.focus_steal_count == 1
    assert receipt.verified_zero_focus_steal is False

    # Finalizing a failed lease keeps it failed.
    fin = telemetry.finalize_lease("desk-2", final_state="released")
    assert fin.state == "failed"
    assert fin.verified_zero_focus_steal is False


def test_register_lease_on_forbidden_desktop_fails_closed() -> None:
    telemetry = FocusIsolationTelemetry(clock=_Clock())
    receipt = telemetry.register_lease(
        desktop_id="desk-1",
        seat_id="seat-1",
        desktop_index=1,
        hdesk_uri="hdesk://desktop-1",
        epoch=1,
        lease_token="tok-1",
    )
    assert receipt.state == "failed"
    assert receipt.focus_steal_count == 1
    assert receipt.verified_zero_focus_steal is False
    assert receipt.violations[0].violation_kind == "desktop_1_focus_steal"


def test_cross_seat_desktop_bleed_fails_closed() -> None:
    telemetry = FocusIsolationTelemetry(clock=_Clock())
    telemetry.register_lease(
        desktop_id="desk-2",
        seat_id="seat-2",
        desktop_index=2,
        hdesk_uri="hdesk://desktop-2",
        epoch=1,
        lease_token="tok-2",
    )
    res_idx = telemetry.record_observation(
        desktop_id="desk-2",
        foreground_window="win-a",
        foreground_desktop_index=3,
        foreground_desktop_uri="hdesk://desktop-2",
    )
    assert res_idx.ok is False
    assert res_idx.violated is True
    assert res_idx.violation_kind == "cross_seat_desktop_bleed"

    telemetry.register_lease(
        desktop_id="desk-4",
        seat_id="seat-4",
        desktop_index=4,
        hdesk_uri="hdesk://desktop-4",
        epoch=2,
        lease_token="tok-4",
    )
    res_uri = telemetry.record_observation(
        desktop_id="desk-4",
        foreground_window="win-b",
        foreground_desktop_index=4,
        foreground_desktop_uri="hdesk://desktop-5",
    )
    assert res_uri.ok is False
    assert res_uri.violated is True
    assert res_uri.violation_kind == "cross_seat_desktop_bleed"


def test_epoch_token_missing_identity_unknown_and_released_fail_closed() -> None:
    telemetry = FocusIsolationTelemetry(clock=_Clock())

    unknown = telemetry.record_observation(
        desktop_id="missing-desk",
        foreground_window="win",
        foreground_desktop_index=2,
    )
    assert unknown.ok is False
    assert unknown.violated is True
    assert unknown.violation_kind == "unknown_lease"

    telemetry.register_lease(
        desktop_id="desk-epoch",
        seat_id="s-e",
        desktop_index=2,
        hdesk_uri="hdesk://desktop-2",
        epoch=5,
        lease_token="good-tok",
    )
    bad_epoch = telemetry.record_observation(
        desktop_id="desk-epoch",
        foreground_window="win",
        foreground_desktop_index=2,
        epoch=4,
        lease_token="good-tok",
    )
    assert bad_epoch.violation_kind == "epoch_mismatch"

    telemetry.register_lease(
        desktop_id="desk-tok",
        seat_id="s-t",
        desktop_index=3,
        hdesk_uri="hdesk://desktop-3",
        epoch=1,
        lease_token="good-tok",
    )
    bad_tok = telemetry.record_observation(
        desktop_id="desk-tok",
        foreground_window="win",
        foreground_desktop_index=3,
        epoch=1,
        lease_token="wrong-tok",
    )
    assert bad_tok.violation_kind == "invalid_lease_token"

    telemetry.register_lease(
        desktop_id="desk-nowin",
        seat_id="s-nw",
        desktop_index=4,
        hdesk_uri="hdesk://desktop-4",
        epoch=1,
        lease_token="tok",
    )
    no_win = telemetry.record_observation(
        desktop_id="desk-nowin",
        foreground_window="   ",
        foreground_desktop_index=4,
    )
    assert no_win.violation_kind == "missing_foreground_identity"

    telemetry.register_lease(
        desktop_id="desk-nodesk",
        seat_id="s-nd",
        desktop_index=5,
        hdesk_uri="hdesk://desktop-5",
        epoch=1,
        lease_token="tok",
    )
    no_desk = telemetry.record_observation(
        desktop_id="desk-nodesk",
        foreground_window="valid-win",
        foreground_desktop_index=None,
        foreground_desktop_uri=None,
    )
    assert no_desk.violation_kind == "missing_foreground_identity"

    telemetry.register_lease(
        desktop_id="desk-rel",
        seat_id="s-r",
        desktop_index=6,
        hdesk_uri="hdesk://desktop-6",
        epoch=1,
        lease_token="tok",
    )
    telemetry.finalize_lease("desk-rel", final_state="released")
    after_rel = telemetry.record_observation(
        desktop_id="desk-rel",
        foreground_window="valid-win",
        foreground_desktop_index=6,
    )
    assert after_rel.violation_kind == "lease_not_live"


def test_allocator_end_to_end_focus_isolation_lifecycle() -> None:
    allocator = VirtualDesktopAllocator(clock=_Clock())
    res = allocator.allocate(seat_id="seat-a", agent_id="agent-a")
    assert res.ok is True
    assert res.admitted is True
    assert res.allocation is not None
    alloc = res.allocation

    allocator.activate(
        alloc.desktop_id,
        epoch=alloc.epoch,
        lease_token=alloc.lease_token,
        foreground_window="app-seat-a",
        foreground_desktop_index=alloc.desktop_index,
        foreground_desktop_uri=alloc.hdesk_uri,
    )

    obs = allocator.record_focus_observation(
        desktop_id=alloc.desktop_id,
        foreground_window="app-seat-a-dialog",
        foreground_desktop_index=alloc.desktop_index,
        foreground_desktop_uri=alloc.hdesk_uri,
        epoch=alloc.epoch,
        lease_token=alloc.lease_token,
    )
    assert obs.ok is True
    assert obs.violated is False

    snap = allocator.snapshot()
    assert "focus_isolation" in snap
    assert snap["focus_isolation"]["total_observations"] == 2
    assert snap["focus_isolation"]["verified_zero_focus_steal"] is True
    json.dumps(snap)

    rel = allocator.release(alloc.desktop_id)
    assert rel["ok"] is True
    assert "focus_isolation_receipt" in rel
    assert rel["focus_isolation_receipt"]["verified_zero_focus_steal"] is True
    assert rel["focus_isolation_receipt"]["state"] == "released"

    receipt = allocator.get_focus_isolation_receipt(alloc.desktop_id)
    assert receipt is not None
    assert receipt.observation_count == 2
    assert allocator.focus_isolation_summary()["verified_zero_focus_steal"] is True


def test_allocator_release_failure_marks_receipt_failed() -> None:
    allocator = VirtualDesktopAllocator(
        backend=_FailingDestroyBackend(),
        clock=_Clock(),
    )
    res = allocator.allocate(seat_id="seat-fail", agent_id="agent-fail")
    assert res.allocation is not None
    rel = allocator.release(res.allocation.desktop_id)
    assert rel["ok"] is False
    assert rel["focus_isolation_receipt"]["state"] == "failed"
    assert rel["focus_isolation_receipt"]["verified_zero_focus_steal"] is False


def test_concurrent_observations_thread_safety() -> None:
    telemetry = FocusIsolationTelemetry(clock=_Clock())
    seat_count = 6
    obs_per_seat = 25

    for idx in range(2, 2 + seat_count):
        telemetry.register_lease(
            desktop_id=f"desk-{idx}",
            seat_id=f"seat-{idx}",
            desktop_index=idx,
            hdesk_uri=f"hdesk://desktop-{idx}",
            epoch=idx,
            lease_token=f"tok-{idx}",
        )
        telemetry.mark_active(f"desk-{idx}", epoch=idx, lease_token=f"tok-{idx}")

    errors: list[Exception] = []

    def _worker(idx: int) -> None:
        try:
            for n in range(obs_per_seat):
                out = telemetry.record_observation(
                    desktop_id=f"desk-{idx}",
                    foreground_window=f"win-{idx}-{n}",
                    foreground_desktop_index=idx,
                    foreground_desktop_uri=f"hdesk://desktop-{idx}",
                    epoch=idx,
                    lease_token=f"tok-{idx}",
                )
                assert out.ok is True
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=_worker, args=(idx,))
        for idx in range(2, 2 + seat_count)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    summary = telemetry.summary()
    assert summary["total_leases"] == seat_count
    assert summary["total_observations"] == seat_count * obs_per_seat
    assert summary["total_focus_steals"] == 0
    assert summary["verified_zero_focus_steal"] is True
