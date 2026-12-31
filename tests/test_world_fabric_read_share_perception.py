"""Behavioral tests for read-share metrics and Canon Law 1 read-only perception."""

from __future__ import annotations

import pytest

from fractalpus.ghost_hands.perception import (
    CanonLawViolationError,
    extract_readonly_ax_elements,
    unmap_jev_box_to_px,
)
from fractalpus.world_fabric.read_share_metrics import (
    ReadShareLedger,
    verify_witness_receipt,
)


def test_read_share_ledger_happy_path_and_witness() -> None:
    ledger = ReadShareLedger()
    r1 = ledger.record_lookup(
        "agent-a",
        "k1",
        hit=False,
        latency_ms=100.0,
        cost_usd=0.02,
        cold_baseline_latency_ms=100.0,
        cold_baseline_cost_usd=0.02,
        bytes_served=1024,
        cold_baseline_bytes=1024,
    )
    r2 = ledger.record_lookup(
        "agent-b",
        "k1",
        hit=True,
        latency_ms=10.0,
        cost_usd=0.0,
        cold_baseline_latency_ms=100.0,
        cold_baseline_cost_usd=0.02,
        entry_version=1,
        current_version=1,
        bytes_served=1024,
        cold_baseline_bytes=1024,
    )
    assert r1.hit is False
    assert r2.hit is True
    assert r2.cross_agent_reuse is True

    summary = ledger.summarize_scaling()
    assert summary.total_lookups == 2
    assert summary.hits == 1
    assert summary.misses == 1
    assert summary.cross_agent_reuse_hits == 1
    assert summary.coherency_verified is True

    receipt = summary.to_witness_receipt()
    assert verify_witness_receipt(receipt) is True
    tampered = dict(receipt)
    tampered["plain_english_summary"] = "tampered"
    assert verify_witness_receipt(tampered) is False


@pytest.mark.parametrize(
    "field_name,bad_value",
    [
        ("latency_ms", -1.0),
        ("latency_ms", float("nan")),
        ("latency_ms", float("inf")),
        ("latency_ms", True),
        ("latency_ms", "10.0"),
        ("cost_usd", -0.01),
        ("cost_usd", float("nan")),
        ("cost_usd", False),
        ("cold_baseline_latency_ms", float("inf")),
        ("cold_baseline_cost_usd", -1.0),
        ("bytes_served", -10),
        ("bytes_served", True),
        ("bytes_served", 12.5),
        ("cold_baseline_bytes", -1),
        ("cold_baseline_bytes", False),
        ("entry_version", -1),
        ("entry_version", True),
        ("current_version", False),
    ],
)
def test_read_share_ledger_rejects_invalid_counters(field_name: str, bad_value: object) -> None:
    ledger = ReadShareLedger()
    kwargs: dict[str, object] = {
        "hit": False,
        "latency_ms": 5.0,
    }
    kwargs[field_name] = bad_value
    with pytest.raises((TypeError, ValueError)):
        ledger.record_lookup("agent-a", "k1", **kwargs)  # type: ignore[arg-type]


def test_extract_readonly_ax_elements_happy_path() -> None:
    tree = {
        "role": "window",
        "name": "Main",
        "bbox": {"x": 0, "y": 0, "width": 800, "height": 600},
        "children": [
            {
                "id": "btn-ok",
                "role": "button",
                "name": "OK",
                "bbox": [10, 20, 110, 60],
            }
        ],
    }
    elements = extract_readonly_ax_elements(tree)
    assert len(elements) == 2
    assert elements[0].readonly is True
    assert elements[0].bbox == (0, 0, 800, 600)
    assert elements[1].element_id == "btn-ok"
    assert elements[1].bbox == (10, 20, 110, 60)


@pytest.mark.parametrize(
    "bad_tree",
    [
        {"role": "button", "name": "X", "action": "click"},
        {"role": "textbox", "name": "Y", "allow_write": True},
        {"role": "textbox", "name": "Z", "readonly": False},
    ],
)
def test_extract_readonly_ax_elements_enforces_canon_law_1(bad_tree: dict[str, object]) -> None:
    with pytest.raises(CanonLawViolationError):
        extract_readonly_ax_elements(bad_tree)


@pytest.mark.parametrize(
    "bad_bbox",
    [
        [True, 0, 10, 10],
        [0, float("nan"), 10, 10],
        [0, 0, float("inf"), 10],
        {"x": 0, "y": 0, "width": False, "height": 10},
        {"x1": 0, "y1": 0, "x2": "10", "y2": 10},
    ],
)
def test_extract_readonly_ax_elements_rejects_malformed_bbox(bad_bbox: object) -> None:
    tree = {"role": "button", "name": "Bad", "bbox": bad_bbox}
    with pytest.raises((TypeError, ValueError)):
        extract_readonly_ax_elements(tree)


def test_unmap_jev_box_to_px_happy_and_invalid() -> None:
    px = unmap_jev_box_to_px(
        {"left": 0.25, "right": 0.75, "top": 0.1, "bottom": 0.6},
        (0.0, 0.0, 1.0, 1.0),
        (1000, 500),
    )
    assert px == (250, 50, 500, 250)

    for bad_val in (True, float("nan"), float("inf"), "0.5"):
        with pytest.raises((TypeError, ValueError)):
            unmap_jev_box_to_px(
                {"left": bad_val, "right": 0.75, "top": 0.1, "bottom": 0.6},
                (0.0, 0.0, 1.0, 1.0),
                (1000, 500),
            )
