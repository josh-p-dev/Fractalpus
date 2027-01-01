"""Tests for GP-1 #9160 Cross-Shift Anchor-Priority Fidelity Regression Verifier."""

from __future__ import annotations

import json
import math
from datetime import datetime

from fractalpus.memory_cells.anchor_priority_fidelity_verifier import (
    ANCHOR_PRIORITY_FIDELITY_SCHEMA_VERSION,
    ShiftPackingSnapshot,
    verify_cross_shift_anchor_fidelity,
)
from fractalpus.memory_cells.selective_budget_packer import (
    MemoryPackItem,
    pack_selective_context_budget,
    verify_shift_packing_chain,
)


def _snap(
    shift_index: int,
    *,
    budget: int = 100,
    total_size: int = 60,
    mandatory_ids: tuple[str, ...] = ("m1", "m2"),
    packed_ids: tuple[str, ...] = ("m1", "m2", "opt1"),
    priorities: dict[str, float] | None = None,
    timestamp: str = "",
) -> ShiftPackingSnapshot:
    return ShiftPackingSnapshot(
        shift_index=shift_index,
        budget=budget,
        total_size=total_size,
        mandatory_ids=mandatory_ids,
        packed_ids=packed_ids,
        priorities=priorities if priorities is not None else {"m1": 10.0, "m2": 5.0, "opt1": 1.0},
        timestamp=timestamp,
    )


def test_healthy_multi_shift_chain_passes_with_monotonic_priority() -> None:
    snapshots = [
        _snap(0, priorities={"m1": 10.0, "m2": 5.0, "opt1": 1.0}),
        _snap(1, total_size=75, priorities={"m1": 10.0, "m2": 5.0, "opt1": 2.0}),
        _snap(2, total_size=80, priorities={"m1": 12.0, "m2": 6.0}),
    ]

    verdict = verify_cross_shift_anchor_fidelity(snapshots)

    assert verdict.schema_version == ANCHOR_PRIORITY_FIDELITY_SCHEMA_VERSION
    assert verdict.fidelity_ok is True
    assert verdict.status == "ok"
    assert verdict.shifts_checked == 3
    assert verdict.failing_shift_index is None
    assert verdict.dropped_anchor_ids == ()
    assert verdict.demoted_anchor_ids == ()
    assert verdict.budget_overflow_shifts == ()
    assert verdict.errors == ()

    parsed_ts = datetime.fromisoformat(verdict.created_at)
    assert parsed_ts.tzinfo is not None
    encoded = json.dumps(verdict.to_dict())
    assert ANCHOR_PRIORITY_FIDELITY_SCHEMA_VERSION in encoded


def test_empty_and_invalid_inputs_fail_closed() -> None:
    empty = verify_cross_shift_anchor_fidelity([])
    assert empty.fidelity_ok is False
    assert empty.status == "empty_snapshots"
    assert empty.shifts_checked == 0
    assert empty.failing_shift_index is None
    assert empty.errors

    not_seq = verify_cross_shift_anchor_fidelity("invalid")  # type: ignore[arg-type]
    assert not_seq.fidelity_ok is False
    assert not_seq.status == "invalid_input"

    bad_item = verify_cross_shift_anchor_fidelity(["not-a-snapshot"])  # type: ignore[list-item]
    assert bad_item.fidelity_ok is False
    assert bad_item.status == "invalid_input"
    assert bad_item.failing_shift_index == 0

    neg_budget = verify_cross_shift_anchor_fidelity([_snap(0, budget=-10)])
    assert neg_budget.fidelity_ok is False
    assert neg_budget.status == "invalid_input"
    assert neg_budget.failing_shift_index == 0

    bad_prio = verify_cross_shift_anchor_fidelity([_snap(0, priorities={"m1": math.nan})])
    assert bad_prio.fidelity_ok is False
    assert bad_prio.status == "invalid_input"
    assert bad_prio.failing_shift_index == 0


def test_budget_overflow_fails_closed() -> None:
    snapshots = [
        _snap(0, budget=100, total_size=80),
        _snap(1, budget=100, total_size=120),
        _snap(2, budget=100, total_size=105),
    ]

    verdict = verify_cross_shift_anchor_fidelity(snapshots)

    assert verdict.fidelity_ok is False
    assert verdict.status == "budget_overflow"
    assert verdict.shifts_checked == 3
    assert verdict.failing_shift_index == 1
    assert verdict.budget_overflow_shifts == (1, 2)
    assert verdict.dropped_anchor_ids == ()
    assert verdict.demoted_anchor_ids == ()


def test_dropped_mandatory_anchor_detected_at_exact_shift() -> None:
    snapshots = [
        _snap(0, mandatory_ids=("m1", "m2"), packed_ids=("m1", "m2", "opt1")),
        _snap(1, mandatory_ids=("m1", "m2"), packed_ids=("m1", "m2")),
        _snap(2, mandatory_ids=("m1",), packed_ids=("m1", "opt1")),
    ]

    verdict = verify_cross_shift_anchor_fidelity(snapshots)

    assert verdict.fidelity_ok is False
    assert verdict.status == "anchor_dropped"
    assert verdict.failing_shift_index == 2
    assert verdict.dropped_anchor_ids == ("m2",)
    assert verdict.demoted_anchor_ids == ()


def test_explicit_mandatory_anchor_ids_override_baseline() -> None:
    snapshots = [
        _snap(0, mandatory_ids=("m1",), packed_ids=("m1", "opt1")),
        _snap(1, mandatory_ids=("m1",), packed_ids=("m1",)),
    ]

    verdict = verify_cross_shift_anchor_fidelity(
        snapshots,
        mandatory_anchor_ids=("m1", "opt1"),
    )

    assert verdict.fidelity_ok is False
    assert verdict.status == "anchor_dropped"
    assert verdict.failing_shift_index == 1
    assert verdict.dropped_anchor_ids == ("opt1",)


def test_priority_demotion_relative_to_baseline_and_previous() -> None:
    snapshots = [
        _snap(0, priorities={"m1": 10.0, "m2": 5.0}),
        _snap(1, priorities={"m1": 10.0, "m2": 4.5}),
        _snap(2, priorities={"m1": 9.0, "m2": 6.0}),
    ]

    verdict = verify_cross_shift_anchor_fidelity(snapshots)

    assert verdict.fidelity_ok is False
    assert verdict.status == "priority_demoted"
    assert verdict.failing_shift_index == 1
    assert verdict.demoted_anchor_ids == ("m1", "m2")
    assert verdict.dropped_anchor_ids == ()


def test_relative_ordering_inversion_without_absolute_drop() -> None:
    snapshots = [
        _snap(0, priorities={"m1": 10.0, "m2": 5.0}),
        _snap(1, priorities={"m1": 10.0, "m2": 15.0}),
    ]

    verdict = verify_cross_shift_anchor_fidelity(snapshots)

    assert verdict.fidelity_ok is False
    assert verdict.status == "priority_demoted"
    assert verdict.failing_shift_index == 1
    assert verdict.demoted_anchor_ids == ("m1",)
    assert any("inverted" in err for err in verdict.errors)


def test_integration_with_selective_budget_packer_chain() -> None:
    base_items = [
        MemoryPackItem(id="m1", content="anchor-one", size=20, priority=10.0, mandatory=True),
        MemoryPackItem(id="m2", content="anchor-two", size=20, priority=5.0, mandatory=True),
        MemoryPackItem(id="opt", content="optional", size=10, priority=1.0, mandatory=False),
    ]
    r0 = pack_selective_context_budget(base_items, budget=60)
    r1 = pack_selective_context_budget(base_items, budget=45)

    ok_verdict = verify_shift_packing_chain([r0, r1])
    assert ok_verdict.fidelity_ok is True
    assert ok_verdict.status == "ok"
    assert ok_verdict.shifts_checked == 2

    # Demote priority of m1 across shifts -> fails closed
    demoted_items = [
        MemoryPackItem(id="m1", content="anchor-one", size=20, priority=2.0, mandatory=True),
        MemoryPackItem(id="m2", content="anchor-two", size=20, priority=5.0, mandatory=True),
    ]
    r2 = pack_selective_context_budget(demoted_items, budget=60)
    bad_verdict = verify_shift_packing_chain([r0, r1, r2])
    assert bad_verdict.fidelity_ok is False
    assert bad_verdict.status == "priority_demoted"
    assert bad_verdict.failing_shift_index == 2
    assert bad_verdict.demoted_anchor_ids == ("m1",)

    # Snapshot round-trip serialization check
    snap = ShiftPackingSnapshot.from_receipt(0, r0)
    snap_dict = snap.to_dict()
    assert snap_dict["shift_index"] == 0
    assert snap_dict["budget"] == 60
    assert snap_dict["total_size"] == 50
    assert set(snap_dict["mandatory_ids"]) == {"m1", "m2"}
    assert json.dumps(snap_dict)
