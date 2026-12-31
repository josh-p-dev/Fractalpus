"""Behavioral and parity tests for Pure-Blood S0 pheromone_decay_s0."""

from __future__ import annotations

import math

import pytest

from fractalpus.stigmergic_board.native_decay_bridge import (
    evaluate_decay_batch,
    evaluate_decay_batch_python,
    resolve_pheromone_decay_s0_binary,
)


def test_half_life_decay_accuracy() -> None:
    entries = [
        {
            "id": "age-0",
            "weight": 1.0,
            "age_s": 0.0,
            "half_life_s": 60.0,
            "floor_threshold": 0.05,
            "kind": "attract",
        },
        {
            "id": "age-1hl",
            "weight": 1.0,
            "age_s": 60.0,
            "half_life_s": 60.0,
            "floor_threshold": 0.05,
            "kind": "attract",
        },
        {
            "id": "age-2hl",
            "weight": 1.0,
            "age_s": 120.0,
            "half_life_s": 60.0,
            "floor_threshold": 0.05,
            "kind": "repel",
        },
        {
            "id": "age-5hl-pruned",
            "weight": 1.0,
            "age_s": 300.0,
            "half_life_s": 60.0,
            "floor_threshold": 0.05,
            "kind": "repel",
        },
    ]
    res = evaluate_decay_batch_python(entries)
    assert res["ok"] is True
    assert res["evaluated"] == 4
    assert res["pruned"] == 1
    by_id = {item["id"]: item for item in res["active"]}
    assert set(by_id) == {"age-0", "age-1hl", "age-2hl"}
    assert math.isclose(by_id["age-0"]["decayed_weight"], 1.0, rel_tol=1e-9)
    assert math.isclose(by_id["age-1hl"]["decayed_weight"], 0.5, rel_tol=1e-9)
    assert math.isclose(by_id["age-2hl"]["decayed_weight"], 0.25, rel_tol=1e-9)


def test_batch_ordering_and_tie_break() -> None:
    entries = [
        {
            "id": "z-repel",
            "weight": 1.0,
            "age_s": 60.0,
            "half_life_s": 60.0,
            "floor_threshold": 0.0,
            "kind": "repel",
        },
        {
            "id": "a-attract",
            "weight": 1.0,
            "age_s": 60.0,
            "half_life_s": 60.0,
            "floor_threshold": 0.0,
            "kind": "attract",
        },
        {
            "id": "top",
            "weight": 1.0,
            "age_s": 0.0,
            "half_life_s": 60.0,
            "floor_threshold": 0.0,
            "kind": "attract",
        },
    ]
    res = evaluate_decay_batch_python(entries)
    assert [item["id"] for item in res["active"]] == ["top", "a-attract", "z-repel"]


@pytest.mark.parametrize(
    "bad_entry",
    [
        "not-a-dict",
        {"id": "", "weight": 1.0, "age_s": 0.0, "half_life_s": 10.0, "kind": "attract"},
        {"id": "x", "weight": 1.0, "age_s": 0.0, "half_life_s": 0.0, "kind": "attract"},
        {"id": "x", "weight": 1.0, "age_s": 0.0, "half_life_s": -5.0, "kind": "attract"},
        {"id": "x", "weight": float("nan"), "age_s": 0.0, "half_life_s": 10.0, "kind": "attract"},
        {"id": "x", "weight": 1.0, "age_s": float("inf"), "half_life_s": 10.0, "kind": "attract"},
    ],
)
def test_malformed_input_rejected(bad_entry: object) -> None:
    with pytest.raises((ValueError, TypeError)):
        evaluate_decay_batch([bad_entry])  # type: ignore[list-item]


def test_bridge_fallback_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    assert resolve_pheromone_decay_s0_binary() is None
    res = evaluate_decay_batch(
        [
            {
                "id": "sig-1",
                "weight": 0.8,
                "age_s": 30.0,
                "half_life_s": 30.0,
                "floor_threshold": 0.1,
                "kind": "attract",
            }
        ]
    )
    assert res["ok"] is True
    assert res["engine"] == "python_fallback"
    assert len(res["active"]) == 1
    assert math.isclose(res["active"][0]["decayed_weight"], 0.4, rel_tol=1e-9)


def test_native_vs_python_parity() -> None:
    bin_path = resolve_pheromone_decay_s0_binary()
    if bin_path is None:
        pytest.skip("compiled pheromone_decay_s0 binary not present")

    entries = [
        {
            "id": "p1",
            "weight": 1.0,
            "age_s": 45.0,
            "half_life_s": 90.0,
            "floor_threshold": 0.1,
            "kind": "attract",
        },
        {
            "id": "p2",
            "weight": 0.5,
            "age_s": 300.0,
            "half_life_s": 60.0,
            "floor_threshold": 0.1,
            "kind": "repel",
        },
    ]
    py_res = evaluate_decay_batch_python(entries)
    native_res = evaluate_decay_batch(entries)
    assert native_res["engine"] == "blood_s0"
    assert native_res["evaluated"] == py_res["evaluated"]
    assert native_res["pruned"] == py_res["pruned"]
    assert [x["id"] for x in native_res["active"]] == [x["id"] for x in py_res["active"]]
    for n_item, p_item in zip(native_res["active"], py_res["active"], strict=True):
        assert math.isclose(n_item["decayed_weight"], p_item["decayed_weight"], rel_tol=1e-9)


def test_stigmergic_board_live_entrypoint() -> None:
    from fractalpus import stigmergic_board

    assert callable(stigmergic_board.evaluate_decay_batch)
    assert callable(stigmergic_board.evaluate_decay_batch_python)
    assert callable(stigmergic_board.resolve_pheromone_decay_s0_binary)

    entries = [
        {
            "id": "live-a",
            "weight": 1.0,
            "age_s": 60.0,
            "half_life_s": 60.0,
            "floor_threshold": 0.1,
            "kind": "attract",
        },
        {
            "id": "live-pruned",
            "weight": 0.2,
            "age_s": 180.0,
            "half_life_s": 60.0,
            "floor_threshold": 0.1,
            "kind": "repel",
        },
    ]
    res = stigmergic_board.evaluate_decay_batch(entries)
    assert res["ok"] is True
    assert res["evaluated"] == 2
    assert res["pruned"] == 1
    assert [item["id"] for item in res["active"]] == ["live-a"]
    assert math.isclose(res["active"][0]["decayed_weight"], 0.5, rel_tol=1e-9)

