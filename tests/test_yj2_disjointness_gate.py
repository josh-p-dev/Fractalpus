"""Behavioral tests for Council Pre-Launch Disjointness Verifier (#7595)."""

from __future__ import annotations

import pytest

from fractalpus.planner_council.council import PlannerCouncilEngine
from fractalpus.planner_council.disjointness_gate import (
    DisjointnessGateReceipt,
    DisjointnessViolationError,
    assert_wave_disjoint,
    verify_wave_disjointness,
)


def _ok_a1_proposal() -> dict[str, object]:
    return {
        "intent": "Add fail-closed pre-launch disjointness verification gate.",
        "alternatives_rejected": ["Manual review without deterministic gate."],
        "invariants": ["Overlapping lanes fail closed before dispatch."],
        "verification": ["pytest -q tests/test_yj2_disjointness_gate.py"],
        "consumer_wiring_proof": {
            "producer_paths": ["fractalpus/planner_council/disjointness_gate.py"],
            "runtime_callers": ["fractalpus/planner_council/council.py"],
            "autonomic_trigger": "PlannerCouncilEngine.run_council pre-launch check",
        },
    }


def _ok_a2_critique() -> dict[str, object]:
    return {
        "verdict": "SEALED",
        "critique": "Disjointness invariants verified with fail-closed receipt.",
        "intent": "Add fail-closed pre-launch disjointness verification gate.",
        "alternatives_rejected": ["Manual review without deterministic gate."],
        "invariants": ["Overlapping lanes fail closed before dispatch."],
        "verification": ["pytest -q tests/test_yj2_disjointness_gate.py"],
        "consumer_wiring_proof": {
            "producer_paths": ["fractalpus/planner_council/disjointness_gate.py"],
            "runtime_callers": ["fractalpus/planner_council/council.py"],
            "autonomic_trigger": "PlannerCouncilEngine.run_council pre-launch check",
        },
    }


def test_strictly_disjoint_lanes_pass() -> None:
    receipt = verify_wave_disjointness(
        {
            "lane_a": ["fractalpus/planner_council/disjointness_gate.py"],
            "lane_b": ["fractalpus/planner_council/council.py"],
            "lane_c": ["tests/test_yj2_disjointness_gate.py"],
        },
        lane_runtime_callers={
            "lane_a": ["fractalpus.planner_council.council.run_council"],
            "lane_b": ["fractalpus/bus/dispatcher.py"],
        },
    )
    assert isinstance(receipt, DisjointnessGateReceipt)
    assert receipt.ok is True
    assert receipt.lane_count == 3
    assert receipt.collisions == ()
    assert receipt.ownership_proof is not None
    assert receipt.ownership_proof.ok is True
    payload = receipt.to_dict()
    assert payload["ok"] is True
    assert payload["collisions"] == []


def test_exact_file_collision_fails_closed() -> None:
    receipt = verify_wave_disjointness(
        {
            "lane_a": ["fractalpus/planner_council/council.py"],
            "lane_b": ["fractalpus/planner_council/council.py"],
        }
    )
    assert receipt.ok is False
    assert any(c.kind == "file_overlap" for c in receipt.collisions)
    assert receipt.ownership_proof is not None
    assert receipt.ownership_proof.ok is False


def test_glob_vs_file_collision_fails_closed() -> None:
    receipt = verify_wave_disjointness(
        {
            "lane_a": ["fractalpus/planner_council/*.py"],
            "lane_b": ["fractalpus/planner_council/council.py"],
        }
    )
    assert receipt.ok is False
    assert any(c.kind == "glob_overlap" for c in receipt.collisions)


def test_glob_vs_glob_collision_fails_closed() -> None:
    receipt = verify_wave_disjointness(
        {
            "lane_a": ["fractalpus/planner_council/**"],
            "lane_b": ["fractalpus/planner_council/*.py"],
        }
    )
    assert receipt.ok is False
    assert any(c.kind == "glob_overlap" for c in receipt.collisions)


def test_directory_containment_with_and_without_trailing_slash() -> None:
    receipt_no_slash = verify_wave_disjointness(
        {
            "lane_a": ["fractalpus/planner_council"],
            "lane_b": ["fractalpus/planner_council/council.py"],
        }
    )
    assert receipt_no_slash.ok is False
    assert any(c.kind == "directory_containment" for c in receipt_no_slash.collisions)

    receipt_with_slash = verify_wave_disjointness(
        {
            "lane_a": ["fractalpus/planner_council/"],
            "lane_b": ["fractalpus/planner_council/council.py"],
        }
    )
    assert receipt_with_slash.ok is False
    assert any(c.kind == "directory_containment" for c in receipt_with_slash.collisions)


def test_path_normalization_quirks_caught() -> None:
    receipt = verify_wave_disjointness(
        {
            "lane_a": ["./a/b.py"],
            "lane_b": ["a\\b.py"],
        }
    )
    assert receipt.ok is False
    assert any(c.kind == "file_overlap" for c in receipt.collisions)


def test_overlapping_runtime_callers_fail_closed() -> None:
    receipt = verify_wave_disjointness(
        {
            "epic_a_lane": ["fractalpus/alpha/mod.py"],
            "epic_b_lane": ["fractalpus/beta/mod.py"],
        },
        lane_runtime_callers={
            "epic_a_lane": ["./fractalpus/shared/router.py", "pkg.mod.fn"],
            "epic_b_lane": ["fractalpus\\shared\\router.py"],
        },
    )
    assert receipt.ok is False
    assert any(c.kind == "runtime_caller_overlap" for c in receipt.collisions)


@pytest.mark.parametrize(
    "bad_lane_globs",
    [
        None,
        [],
        {},
        {"   ": ["a/b.py"]},
        {"lane_a": "a/b.py"},
        {"lane_a": []},
        {"lane_a": ["../escape.py"]},
        {"lane_a": ["/abs/path.py"]},
    ],
)
def test_empty_and_malformed_specs_fail_closed(bad_lane_globs: object) -> None:
    receipt = verify_wave_disjointness(bad_lane_globs)  # type: ignore[arg-type]
    assert receipt.ok is False
    assert any(c.kind == "malformed_spec" for c in receipt.collisions)


def test_assert_wave_disjoint_raises_with_receipt() -> None:
    with pytest.raises(DisjointnessViolationError) as exc_info:
        assert_wave_disjoint(
            {
                "lane_a": ["src/app.py"],
                "lane_b": ["src/app.py"],
            }
        )
    assert isinstance(exc_info.value.receipt, DisjointnessGateReceipt)
    assert exc_info.value.receipt.ok is False
    assert exc_info.value.receipt.collisions


def test_council_integration_enforces_disjointness_gate(tmp_path) -> None:
    def fake_llm(seat: str, _sys: str, _usr: str) -> dict[str, object]:
        return _ok_a1_proposal() if seat == "a_1" else _ok_a2_critique()

    engine = PlannerCouncilEngine(
        repo_root=tmp_path,
        llm_runner=fake_llm,
        allow_live_clients=False,
    )

    fail_globs = engine.run_council(
        work_id="yj2-overlap",
        repo="josh-p-dev/Fractalpus",
        base_sha="d7ed3f89",
        owned_globs=["fractalpus/planner_council/disjointness_gate.py"],
        intent="Verify council gate blocks overlapping lane globs.",
        lane_globs={
            "lane_a": ["fractalpus/planner_council"],
            "lane_b": ["fractalpus/planner_council/council.py"],
        },
    )
    assert fail_globs.ok is False
    assert fail_globs.disjointness_receipt is not None
    assert fail_globs.disjointness_receipt.ok is False
    assert any(err.startswith("disjoint_ownership_conflict:") for err in fail_globs.errors)

    fail_callers = engine.run_council(
        work_id="yj2-caller-overlap",
        repo="josh-p-dev/Fractalpus",
        base_sha="d7ed3f89",
        owned_globs=["fractalpus/planner_council/disjointness_gate.py"],
        intent="Verify council gate blocks overlapping runtime callers.",
        lane_globs={
            "lane_a": ["fractalpus/alpha/a.py"],
            "lane_b": ["fractalpus/beta/b.py"],
        },
        lane_runtime_callers={
            "lane_a": ["fractalpus/planner_council/council.py"],
            "lane_b": ["./fractalpus/planner_council/council.py"],
        },
    )
    assert fail_callers.ok is False
    assert fail_callers.disjointness_receipt is not None
    assert fail_callers.disjointness_receipt.ok is False
    assert any(err.startswith("disjoint_ownership_conflict:") for err in fail_callers.errors)

    pass_res = engine.run_council(
        work_id="yj2-clean",
        repo="josh-p-dev/Fractalpus",
        base_sha="d7ed3f89",
        owned_globs=["fractalpus/planner_council/disjointness_gate.py"],
        intent="Verify council gate allows strictly disjoint lanes.",
        lane_globs={
            "lane_a": ["fractalpus/alpha/a.py"],
            "lane_b": ["fractalpus/beta/b.py"],
        },
        lane_runtime_callers={
            "lane_a": ["fractalpus/alpha/caller.py"],
            "lane_b": ["fractalpus/beta/caller.py"],
        },
    )
    assert pass_res.ok is True
    assert pass_res.disjointness_receipt is not None
    assert pass_res.disjointness_receipt.ok is True
    assert pass_res.to_dict()["disjointness_receipt"]["ok"] is True
