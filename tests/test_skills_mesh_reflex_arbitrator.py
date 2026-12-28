"""Behavioral tests for fractalpus.skills_mesh.reflex_arbitrator."""

from __future__ import annotations

import pytest

from fractalpus.skills_mesh.reflex_arbitrator import (
    ReflexArbitrator,
    ReflexCandidate,
    canonical_payload_hash,
)


def test_circular_a_b_a_chain_breaks_with_cycle_receipt() -> None:
    arbitrator = ReflexArbitrator()

    step_a = ReflexCandidate(
        root="session-1",
        capability_name="cap_alpha",
        envelope_id="env-1",
        event_surface="PostToolUse",
        payload={"step": "a"},
    )
    receipt_a = arbitrator.evaluate_one(step_a)
    assert receipt_a.accepted is True
    assert receipt_a.status == "accepted"

    step_b = ReflexCandidate(
        root="session-1",
        capability_name="cap_beta",
        envelope_id="env-2",
        event_surface="PostToolUse",
        payload={"step": "b"},
        visited_chain=receipt_a.visited_chain,
    )
    receipt_b = arbitrator.evaluate_one(step_b)
    assert receipt_b.accepted is True
    assert receipt_b.status == "accepted"

    # Re-entering (session-1, cap_alpha, env-1) with a new payload must still break on cycle.
    reenter_a = ReflexCandidate(
        root="session-1",
        capability_name="cap_alpha",
        envelope_id="env-1",
        event_surface="PostToolUse",
        payload={"step": "a-again"},
        visited_chain=receipt_b.visited_chain,
    )
    receipt_cycle = arbitrator.evaluate_one(reenter_a)
    assert receipt_cycle.accepted is False
    assert receipt_cycle.status == "blocked_cycle"
    assert receipt_cycle.cycle_node == ("session-1", "cap_alpha", "env-1")
    assert receipt_cycle.visited_chain == (
        ("session-1", "cap_alpha", "env-1"),
        ("session-1", "cap_beta", "env-2"),
        ("session-1", "cap_alpha", "env-1"),
    )
    assert "causal cycle" in receipt_cycle.reason


def test_distinct_envelope_and_distinct_payload_pass_through() -> None:
    arbitrator = ReflexArbitrator()

    first = ReflexCandidate(
        root="session-2",
        capability_name="cap_alpha",
        envelope_id="env-10",
        event_surface="PreInvocation",
        payload={"delta": 1},
    )
    second_same_cap_new_delta = ReflexCandidate(
        root="session-2",
        capability_name="cap_alpha",
        envelope_id="env-11",
        event_surface="PreInvocation",
        payload={"delta": 2},
        visited_chain=first.next_visited_chain(),
    )
    third_revert_to_first_state = ReflexCandidate(
        root="session-2",
        capability_name="cap_alpha",
        envelope_id="env-12",
        event_surface="PreInvocation",
        payload={"delta": 1},
        visited_chain=second_same_cap_new_delta.next_visited_chain(),
    )

    assert arbitrator.evaluate_one(first).accepted is True
    assert arbitrator.evaluate_one(second_same_cap_new_delta).accepted is True
    # Reverting from delta=2 back to delta=1 is a genuine state transition with a new envelope_id.
    assert arbitrator.evaluate_one(third_revert_to_first_state).accepted is True


def test_identical_repeated_payload_hash_is_deduplicated() -> None:
    arbitrator = ReflexArbitrator()

    first = ReflexCandidate(
        root="session-3",
        capability_name="cap_gamma",
        envelope_id="env-1",
        event_surface="Stop",
        payload={"a": 1, "b": 2},
    )
    # Different key insertion order produces identical canonical SHA-256 hash.
    repeat_reordered = ReflexCandidate(
        root="session-3",
        capability_name="cap_gamma",
        envelope_id="env-2",
        event_surface="Stop",
        payload={"b": 2, "a": 1},
    )

    assert canonical_payload_hash(first.payload) == canonical_payload_hash(repeat_reordered.payload)

    r1 = arbitrator.evaluate_one(first)
    r2 = arbitrator.evaluate_one(repeat_reordered)

    assert r1.accepted is True
    assert r1.status == "accepted"
    assert r2.accepted is False
    assert r2.status == "deduplicated"
    assert r2.payload_hash == r1.payload_hash

    # A different root is isolated by default when scope_dedup_by_root=True.
    other_root = ReflexCandidate(
        root="session-4",
        capability_name="cap_gamma",
        envelope_id="env-1",
        event_surface="Stop",
        payload={"a": 1, "b": 2},
    )
    assert arbitrator.evaluate_one(other_root).accepted is True


def test_global_dedup_scope_suppresses_across_roots_when_opted_in() -> None:
    arbitrator = ReflexArbitrator(scope_dedup_by_root=False)
    c1 = ReflexCandidate(
        root="root-a",
        capability_name="cap_delta",
        envelope_id="e1",
        event_surface="PostToolUse",
        payload={"ok": True},
    )
    c2 = ReflexCandidate(
        root="root-b",
        capability_name="cap_delta",
        envelope_id="e2",
        event_surface="PostToolUse",
        payload={"ok": True},
    )
    assert arbitrator.evaluate_one(c1).status == "accepted"
    assert arbitrator.evaluate_one(c2).status == "deduplicated"


def test_concurrent_arbitration_orders_by_priority_and_emits_all_receipts() -> None:
    arbitrator = ReflexArbitrator()

    low = ReflexCandidate(
        root="s1",
        capability_name="cap_low",
        envelope_id="e-low",
        event_surface="PreToolUse",
        payload={"v": 1},
        priority=10,
    )
    tie_b = ReflexCandidate(
        root="s1",
        capability_name="cap_mid_b",
        envelope_id="e-b",
        event_surface="PreToolUse",
        payload={"v": 2},
        priority=50,
    )
    tie_a = ReflexCandidate(
        root="s1",
        capability_name="cap_mid_a",
        envelope_id="e-a",
        event_surface="PreToolUse",
        payload={"v": 3},
        priority=50,
    )
    dup_low_priority = ReflexCandidate(
        root="s1",
        capability_name="cap_mid_a",
        envelope_id="e-a-dup",
        event_surface="PreToolUse",
        payload={"v": 3},
        priority=20,
    )
    cycled = ReflexCandidate(
        root="s1",
        capability_name="cap_cyc",
        envelope_id="e-cyc",
        event_surface="PreToolUse",
        payload={"v": 99},
        priority=100,
        visited_chain=(("s1", "cap_cyc", "e-cyc"),),
    )

    result = arbitrator.arbitrate([low, tie_b, dup_low_priority, cycled, tie_a])

    assert [c.capability_name for c in result.accepted] == [
        "cap_mid_a",
        "cap_mid_b",
        "cap_low",
    ]
    assert [c.envelope_id for c in result.suppressed] == ["e-cyc", "e-a-dup"]
    assert [(r.rank, r.capability_name, r.status) for r in result.receipts] == [
        (0, "cap_cyc", "blocked_cycle"),
        (1, "cap_mid_a", "accepted"),
        (2, "cap_mid_b", "accepted"),
        (3, "cap_mid_a", "deduplicated"),
        (4, "cap_low", "accepted"),
    ]


def test_optional_max_depth_only_applies_when_specified() -> None:
    # Unbounded by default: a chain of 50 distinct nodes passes freely.
    unbounded = ReflexArbitrator()
    long_chain = tuple(("r", f"cap_{i}", f"env_{i}") for i in range(50))
    deep_candidate = ReflexCandidate(
        root="r",
        capability_name="cap_50",
        envelope_id="env_50",
        event_surface="PostToolUse",
        payload={"depth": 50},
        visited_chain=long_chain,
    )
    assert unbounded.evaluate_one(deep_candidate).accepted is True

    # Caller-specified max_depth blocks when chain length reaches limit.
    bounded = ReflexArbitrator(max_depth=2)
    at_limit = ReflexCandidate(
        root="r",
        capability_name="cap_2",
        envelope_id="env_2",
        event_surface="PostToolUse",
        payload={"depth": 2},
        visited_chain=(("r", "cap_0", "env_0"), ("r", "cap_1", "env_1")),
    )
    receipt = bounded.evaluate_one(at_limit)
    assert receipt.accepted is False
    assert receipt.status == "blocked_depth"

    with pytest.raises(ValueError, match="max_depth"):
        ReflexArbitrator(max_depth=-1)


def test_dry_run_record_false_does_not_mutate_dedup_state() -> None:
    arbitrator = ReflexArbitrator()
    candidate = ReflexCandidate(
        root="s1",
        capability_name="cap_preview",
        envelope_id="env-1",
        event_surface="Stop",
        payload={"x": 42},
    )

    preview = arbitrator.arbitrate([candidate], record=False)
    assert preview.receipts[0].accepted is True

    real_run = arbitrator.arbitrate([candidate], record=True)
    assert real_run.receipts[0].accepted is True

    repeat = arbitrator.arbitrate([candidate], record=True)
    assert repeat.receipts[0].status == "deduplicated"
