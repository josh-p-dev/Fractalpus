"""Tests for GE-1 #9087 Role-Scoped Selective Context Budget Packer."""

from __future__ import annotations

import itertools
import json
import math
from datetime import datetime

from fractalpus.memory_cells.compression_fidelity_scorer import (
    pack_and_score_context_budget,
)
from fractalpus.memory_cells.selective_budget_packer import (
    SELECTIVE_BUDGET_PACKER_SCHEMA_VERSION,
    MemoryPackItem,
    format_packed_context,
    pack_selective_context_budget,
)


def _item(
    item_id: str,
    content: str = "",
    *,
    role: str = "",
    size: int | None = None,
    priority: float = 0.0,
    mandatory: bool = False,
) -> MemoryPackItem:
    return MemoryPackItem(
        id=item_id,
        content=content or f"chunk-{item_id}",
        role=role,
        size=size,
        priority=priority,
        mandatory=mandatory,
    )


def test_normal_packing_retains_all_mandatory_and_highest_value_density() -> None:
    items = [
        _item("mand-a", "mandatory #9087", size=40, priority=1.0, mandatory=True),
        _item("mand-b", "mandatory #9084", size=30, priority=2.0, mandatory=True),
        _item("opt-low-density", "low", size=50, priority=25.0),  # density 0.5
        _item("opt-high-density", "high", size=20, priority=40.0),  # density 2.0
        _item("opt-mid-density", "mid", size=10, priority=15.0),  # density 1.5
    ]

    receipt = pack_selective_context_budget(items, budget=100)

    assert receipt.ok is True
    assert receipt.status == "ok"
    assert receipt.schema_version == SELECTIVE_BUDGET_PACKER_SCHEMA_VERSION
    assert receipt.all_mandatory_retained is True
    assert receipt.mandatory_total == 2
    assert set(receipt.mandatory_retained) == {"mand-a", "mand-b"}
    assert receipt.packed_ids == ("mand-b", "mand-a", "opt-high-density", "opt-mid-density")
    assert receipt.dropped_ids == ("opt-low-density",)
    assert receipt.total_size == 100
    assert receipt.remaining_budget == 0
    assert receipt.error == ""
    assert receipt.reason == ""

    # Timestamp is valid UTC ISO-8601 and receipt is JSON serializable.
    parsed_ts = datetime.fromisoformat(receipt.created_at)
    assert parsed_ts.tzinfo is not None
    encoded = json.dumps(receipt.to_dict())
    assert "mand-a" in encoded


def test_role_scoped_filtering_with_and_without_unscoped() -> None:
    items = [
        _item("builder-mand", "builder invariant", role="builder", size=20, mandatory=True),
        _item("builder-opt", "builder detail", role="builder", size=15, priority=5.0),
        _item("global-opt", "shared hint", role="", size=10, priority=10.0),
        _item("reviewer-mand", "reviewer only", role="reviewer", size=500, mandatory=True),
    ]

    with_unscoped = pack_selective_context_budget(
        items, budget=50, target_role="builder", include_unscoped=True
    )
    assert with_unscoped.ok is True
    assert with_unscoped.target_role == "builder"
    assert with_unscoped.packed_ids == ("builder-mand", "global-opt", "builder-opt")
    assert with_unscoped.role_filtered_ids == ("reviewer-mand",)
    assert with_unscoped.total_size == 45

    strict_role = pack_selective_context_budget(
        items, budget=50, target_role="BUILDER", include_unscoped=False
    )
    assert strict_role.ok is True
    assert strict_role.target_role == "builder"
    assert strict_role.packed_ids == ("builder-mand", "builder-opt")
    assert strict_role.role_filtered_ids == ("global-opt", "reviewer-mand")
    assert strict_role.total_size == 35


def test_fail_closed_when_mandatory_anchors_exceed_budget() -> None:
    items = [
        _item("m1", "anchor one", size=40, priority=10.0, mandatory=True),
        _item("m2", "anchor two", size=35, priority=5.0, mandatory=True),
        _item("opt", "optional", size=5, priority=100.0, mandatory=False),
    ]

    receipt = pack_selective_context_budget(items, budget=70)

    assert receipt.ok is False
    assert receipt.status == "overflow"
    assert receipt.error == "mandatory_budget_overflow"
    assert "75" in receipt.reason
    assert "70" in receipt.reason
    assert receipt.packed_items == ()
    assert receipt.packed_ids == ()
    assert receipt.mandatory_retained == ()
    assert receipt.mandatory_total == 2
    assert receipt.all_mandatory_retained is False
    assert receipt.dropped_ids == ("m1", "m2", "opt")


def test_invalid_and_edge_budgets() -> None:
    items = [_item("opt", "hello", size=5, priority=1.0)]

    neg = pack_selective_context_budget(items, budget=-1)
    assert neg.ok is False
    assert neg.status == "invalid_budget"

    bool_budget = pack_selective_context_budget(items, budget=True)  # type: ignore[arg-type]
    assert bool_budget.ok is False
    assert bool_budget.status == "invalid_budget"

    zero_ok = pack_selective_context_budget(items, budget=0)
    assert zero_ok.ok is True
    assert zero_ok.total_size == 0
    assert zero_ok.dropped_ids == ("opt",)

    zero_overflow = pack_selective_context_budget(
        [_item("m", "x", size=1, mandatory=True)],
        budget=0,
    )
    assert zero_overflow.ok is False
    assert zero_overflow.status == "overflow"


def test_invalid_item_fails_closed() -> None:
    bad_size = pack_selective_context_budget(
        [_item("bad", "x", size=-5)],
        budget=10,
    )
    assert bad_size.ok is False
    assert bad_size.status == "invalid_item"

    nan_prio = pack_selective_context_budget(
        [_item("bad", "x", size=2, priority=math.nan)],
        budget=10,
    )
    assert nan_prio.ok is False
    assert nan_prio.status == "invalid_item"


def test_computed_utf8_size_and_zero_cost_optional_item() -> None:
    items = [
        _item("free", "f", size=0, priority=1.0),
        _item("utf8", "éé", priority=2.0),  # 4 UTF-8 bytes
    ]
    receipt = pack_selective_context_budget(items, budget=4)
    assert receipt.ok is True
    assert receipt.packed_ids == ("free", "utf8")
    assert receipt.total_size == 4
    assert format_packed_context(receipt, separator="|") == "f|éé"


def test_determinism_across_all_input_permutations() -> None:
    base_items = [
        _item("m1", "anchor-1", size=10, priority=5.0, mandatory=True),
        _item("a", "opt-a", size=10, priority=20.0),  # density 2.0
        _item("b", "opt-b", size=10, priority=20.0),  # tie-broken by id
        _item("c", "opt-c", size=15, priority=15.0),  # density 1.0
    ]
    reference = pack_selective_context_budget(base_items, budget=30)
    for perm in itertools.permutations(base_items):
        candidate = pack_selective_context_budget(perm, budget=30)
        assert candidate.packed_ids == reference.packed_ids
        assert candidate.dropped_ids == reference.dropped_ids
        assert candidate.mandatory_retained == reference.mandatory_retained
        assert candidate.total_size == reference.total_size


def test_integration_with_compression_fidelity_scorer() -> None:
    items = [
        _item(
            "mand",
            "Keep #9087 and fractalpus/memory_cells/selective_budget_packer.py",
            role="builder",
            priority=10.0,
            mandatory=True,
        ),
        _item(
            "opt-drop",
            "Verbose optional context referencing #9999 that exceeds budget " * 5,
            role="builder",
            priority=1.0,
            mandatory=False,
        ),
    ]
    budget = len(items[0].content.encode("utf-8")) + 10
    receipt, report = pack_and_score_context_budget(
        items,
        budget,
        target_role="builder",
        mandatory_anchors=("Keep #9087",),
        source_id="ge1-test",
    )

    assert receipt.ok is True
    assert receipt.packed_ids == ("mand",)
    assert receipt.dropped_ids == ("opt-drop",)
    assert report.source_id == "ge1-test"
    assert "#9087" in report.preserved_anchors
    assert "fractalpus/memory_cells/selective_budget_packer.py" in report.preserved_anchors
    assert "#9999" in report.missing_anchors
    assert report.fidelity_ok is False
