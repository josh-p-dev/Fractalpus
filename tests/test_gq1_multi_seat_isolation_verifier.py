"""Tests for Multi-Seat Canon Law 1 Hardware-Isolation & Seat-Collision Verifier (GQ-1, #9161)."""

from __future__ import annotations

import hashlib
import json

from fractalpus.ghost_hands.multi_seat_isolation_verifier import (
    SeatLeaseRecord,
    verify_multi_seat_isolation,
)
from fractalpus.ghost_hands.multi_seat_spine import MultiSeatSpine, SpineTaskSpec


def _make_lease(
    seat_id: str,
    *,
    display_id: str = "disp-1",
    window_handle: str = "0x1001",
    input_device_id: str = "hid-1",
    hardware_mode: str = "os_hardware_input",
    canon_law_1_hardware_only: bool = True,
) -> SeatLeaseRecord:
    return SeatLeaseRecord(
        seat_id=seat_id,
        display_id=display_id,
        window_handle=window_handle,
        input_device_id=input_device_id,
        hardware_mode=hardware_mode,
        canon_law_1_hardware_only=canon_law_1_hardware_only,
    )


def test_disjoint_multi_seat_leases_pass_with_sha384_receipt() -> None:
    leases = [
        _make_lease("seat-a", display_id="disp-1", window_handle="0x1001", input_device_id="hid-1"),
        _make_lease("seat-b", display_id="disp-2", window_handle="0x1002", input_device_id="hid-2"),
        _make_lease("seat-c", display_id="disp-3", window_handle="0x1003", input_device_id="hid-3"),
    ]
    receipt = verify_multi_seat_isolation(leases, checked_at="2027-01-01T00:00:00+00:00")

    assert receipt.isolated is True
    assert receipt.seat_count == 3
    assert receipt.collisions == ()
    assert receipt.canon_law_violations == ()
    assert receipt.missing_field_violations == ()
    assert bytes.fromhex(receipt.receipt_sha384)

    expected_payload = {
        "isolated": True,
        "seat_count": 3,
        "collisions": [],
        "canon_law_violations": [],
        "missing_field_violations": [],
        "checked_at": "2027-01-01T00:00:00+00:00",
    }
    expected_digest = hashlib.sha384(
        json.dumps(expected_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    assert receipt.receipt_sha384 == expected_digest
    assert receipt.to_dict()["isolated"] is True


def test_collision_same_window_handle_fails_closed() -> None:
    leases = [
        _make_lease("seat-a", display_id="disp-1", window_handle="0xDEAD", input_device_id="hid-1"),
        _make_lease("seat-b", display_id="disp-2", window_handle="0xDEAD", input_device_id="hid-2"),
    ]
    receipt = verify_multi_seat_isolation(leases)

    assert receipt.isolated is False
    assert len(receipt.collisions) == 1
    c = receipt.collisions[0]
    assert c.resource_type == "window_handle"
    assert c.resource_id == "0xDEAD"
    assert c.seat_ids == ("seat-a", "seat-b")


def test_collision_same_display_id_fails_closed() -> None:
    leases = [
        _make_lease("seat-x", display_id="mon-0", window_handle="0x1111", input_device_id="hid-1"),
        _make_lease("seat-y", display_id="mon-0", window_handle="0x2222", input_device_id="hid-2"),
    ]
    receipt = verify_multi_seat_isolation(leases)

    assert receipt.isolated is False
    assert len(receipt.collisions) == 1
    assert receipt.collisions[0].resource_type == "display_id"
    assert receipt.collisions[0].seat_ids == ("seat-x", "seat-y")


def test_collision_same_input_device_id_fails_closed() -> None:
    leases = [
        _make_lease("seat-1", display_id="disp-1", window_handle="0x1111", input_device_id="hid-shared"),
        _make_lease("seat-2", display_id="disp-2", window_handle="0x2222", input_device_id="hid-shared"),
    ]
    receipt = verify_multi_seat_isolation(leases)

    assert receipt.isolated is False
    assert len(receipt.collisions) == 1
    assert receipt.collisions[0].resource_type == "input_device_id"
    assert receipt.collisions[0].seat_ids == ("seat-1", "seat-2")


def test_duplicate_seat_id_and_missing_fields_fail_closed() -> None:
    leases = [
        _make_lease("seat-dup", display_id="disp-1", window_handle="0x1", input_device_id="hid-1"),
        _make_lease("seat-dup", display_id="", window_handle="0x2", input_device_id="hid-2"),
    ]
    receipt = verify_multi_seat_isolation(leases)

    assert receipt.isolated is False
    assert any(c.resource_type == "seat_id" and c.resource_id == "seat-dup" for c in receipt.collisions)
    assert any("missing display_id" in msg for msg in receipt.missing_field_violations)


def test_canon_law_1_non_hardware_mode_fails_closed() -> None:
    leases = [
        _make_lease(
            "seat-bad",
            display_id="disp-1",
            window_handle="0x1",
            input_device_id="hid-1",
            hardware_mode="cdp_runtime_evaluate",
            canon_law_1_hardware_only=False,
        ),
    ]
    receipt = verify_multi_seat_isolation(leases)

    assert receipt.isolated is False
    assert len(receipt.canon_law_violations) == 2
    assert any("canon_law_1_hardware_only" in v for v in receipt.canon_law_violations)
    assert any("cdp_runtime_evaluate" in v for v in receipt.canon_law_violations)


def test_multi_seat_spine_rejects_collision_before_dispatch() -> None:
    spine = MultiSeatSpine()
    dispatched: list[str] = []

    def observe_factory(_spec: SpineTaskSpec):
        def _obs():
            return b"\x00" * 16

        return _obs

    def dispatch_factory(spec: SpineTaskSpec):
        def _disp(_step):
            dispatched.append(spec.seat_id)
            return True

        return _disp

    specs = [
        SpineTaskSpec(
            seat_id="seat-a",
            agent_id="agent-a",
            surface_id="surf-a",
            display_id="disp-1",
            window_handle="0xSAME",
            input_device_id="hid-1",
        ),
        SpineTaskSpec(
            seat_id="seat-b",
            agent_id="agent-b",
            surface_id="surf-b",
            display_id="disp-2",
            window_handle="0xSAME",
            input_device_id="hid-2",
        ),
    ]

    report = spine.run_batch(
        specs,
        observe_factory=observe_factory,
        dispatch_factory=dispatch_factory,
    )

    assert report.ok is False
    assert report.rejected_count == 2
    assert report.succeeded_count == 0
    assert dispatched == []
    assert report.isolation_receipt is not None
    assert report.isolation_receipt.isolated is False
    assert report.isolation_receipt.collisions[0].resource_type == "window_handle"
    assert report.isolation_receipt.collisions[0].seat_ids == ("seat-a", "seat-b")
    assert "isolation_receipt" in report.to_dict()
