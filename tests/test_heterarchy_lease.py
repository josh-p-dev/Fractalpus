"""Unit tests for the Heterarchy Decision-Lease Engine (scripts/heterarchy_lease.py)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.heterarchy_lease import (  # noqa: E402
    AuthorityGraph,
    DecisionLease,
    Evidence,
    EventLog,
    StaleLeaseError,
    build_default_heterarchy_graph,
    main,
    replay_decision,
    run_crash_coronation,
)


def test_default_heterarchy_graph_non_transitive_leadership() -> None:
    graph = build_default_heterarchy_graph()

    assert graph.leader_for("wire_format") == "A"
    assert graph.leader_for("crash_recovery") == "B"
    assert graph.leader_for("backward_compatibility") == "C"

    assert graph.leads("A", "B", "wire_format") is True
    assert graph.leads("B", "A", "crash_recovery") is True
    assert graph.leads("C", "A", "backward_compatibility") is True
    assert graph.leads("C", "B", "backward_compatibility") is True

    # Non-transitive: A leads B on wire_format, but NOT on crash_recovery.
    assert graph.leads("A", "B", "crash_recovery") is False
    assert graph.leads("B", "A", "wire_format") is False

    overlaps = graph.overlaps()
    assert isinstance(overlaps, dict)
    assert len(overlaps) > 0

    data = graph.to_dict()
    assert isinstance(data, dict)
    assert "wire_format" in json.dumps(data)


def test_decision_lease_exit_dissolves_council_when_resolved() -> None:
    log = EventLog()
    with DecisionLease(
        question_id="q-wire-1",
        owner="A",
        affected_peers=["B", "C"],
        reason="wire_format lead",
        settling_check="schema_roundtrip",
        evidence_score=2,
        ttl_seconds=30.0,
        log=log,
    ) as lease:
        assert lease.council_active is True
        decision = lease.submit_decision(
            actor="A",
            decision={"choice": "v2_framed"},
            generation=lease.generation,
            check_passed=True,
        )
        assert decision == {"choice": "v2_framed"}
        assert lease.status == "resolved"

    assert lease.council_active is False
    event_types = [e["event_type"] for e in log.to_list()]
    assert "council_formed" in event_types
    assert "decision_submitted" in event_types
    assert "contract_published" in event_types
    assert "dependents_woken" in event_types
    assert "council_dissolved" in event_types


def test_evidence_ranking_and_transfer_if_stronger() -> None:
    hunch = Evidence(kind="hunch", summary="gut feel", digest="aaa", peer_id="A")
    one_sided = Evidence(kind="one_sided_repro", summary="local repro", digest="bbb", peer_id="B")
    both_sides = Evidence(kind="both_sides_check", summary="dual check", digest="ccc", peer_id="C")

    assert both_sides.rank_key() > one_sided.rank_key() > hunch.rank_key()

    # Deterministic tie-break on equal rank via digest or peer_id.
    tie_low = Evidence(kind="one_sided_repro", summary="low", digest="111", peer_id="B")
    tie_high = Evidence(kind="one_sided_repro", summary="high", digest="999", peer_id="A")
    assert tie_high.rank_key() > tie_low.rank_key()

    log = EventLog()
    with DecisionLease(
        question_id="q-rank-1",
        owner="A",
        affected_peers=["B", "C"],
        reason="initial owner",
        settling_check="dual_verify",
        evidence_score=1,
        ttl_seconds=30.0,
        log=log,
    ) as lease:
        initial_gen = lease.generation
        # Weaker or equal evidence does not transfer.
        equal_hunch = Evidence(kind="hunch", summary="equal", digest="A", peer_id="A")
        assert lease.transfer_if_stronger("B", equal_hunch) is False
        assert lease.owner == "A"
        assert lease.generation == initial_gen

        # Stronger evidence transfers leadership and increments generation.
        assert lease.transfer_if_stronger("B", both_sides) is True
        assert lease.owner == "B"
        assert lease.generation == initial_gen + 1
        assert "A" in lease.previous_owners

    event_types = [e["event_type"] for e in log.to_list()]
    assert "lease_transferred" in event_types


def test_late_decision_from_former_owner_or_stale_generation_rejected() -> None:
    log = EventLog()
    with DecisionLease(
        question_id="q-stale-1",
        owner="A",
        affected_peers=["B"],
        reason="initial",
        settling_check="check",
        evidence_score=1,
        ttl_seconds=30.0,
        log=log,
    ) as lease:
        old_gen = lease.generation
        stronger = Evidence(kind="both_sides_check", summary="proof", digest="fff", peer_id="B")
        assert lease.transfer_if_stronger("B", stronger) is True

        with pytest.raises(StaleLeaseError):
            lease.submit_decision(
                actor="A",
                decision={"choice": "late_choice"},
                generation=old_gen,
            )

        with pytest.raises(StaleLeaseError):
            lease.submit_decision(
                actor="B",
                decision={"choice": "stale_gen_choice"},
                generation=old_gen,
            )

    rejected = [e for e in log.to_list() if e["event_type"] == "late_decision_rejected"]
    assert len(rejected) == 2


def test_ttl_expiry_single_handoff_then_honest_blocked() -> None:
    # With fallback peer: hands off once, then blocks on second expiry.
    log = EventLog()
    with DecisionLease(
        question_id="q-ttl-1",
        owner="A",
        affected_peers=["B", "C"],
        reason="initial",
        settling_check="check",
        evidence_score=1,
        ttl_seconds=0.0,
        log=log,
    ) as lease:
        first_gen = lease.generation
        result1 = lease.expire_or_handoff(fallback_peer="B")
        assert result1 == "handed_off"
        assert lease.handoff_used is True
        assert lease.generation == first_gen + 1

        result2 = lease.expire_or_handoff(fallback_peer="C")
        assert result2 == "blocked"
        assert lease.status == "blocked"
        assert lease.council_active is False

    event_types = [e["event_type"] for e in log.to_list()]
    assert "lease_handoff_on_expiry" in event_types
    assert "lease_blocked_on_expiry" in event_types

    # Without fallback peer: blocks immediately.
    log_no_fallback = EventLog()
    with DecisionLease(
        question_id="q-ttl-2",
        owner="A",
        affected_peers=[],
        reason="solo",
        settling_check="check",
        evidence_score=1,
        ttl_seconds=0.0,
        log=log_no_fallback,
    ) as lease2:
        assert lease2.expire_or_handoff(fallback_peer=None) == "blocked"
        assert lease2.status == "blocked"
        assert lease2.council_active is False


def test_crash_coronation_invariants() -> None:
    result = run_crash_coronation(disable_authority_transfer=False)

    assert result["valid_decisions_count"] == 1
    assert result["rejected_late_decisions"] >= 1
    assert result["unrelated_work_completed"] is True
    assert result["council_active"] is False
    assert result["authority_transfer_disabled"] is False
    assert "graph" in result
    assert "replay" in result
    assert "events" in result


def test_authority_transfer_ablation() -> None:
    log = EventLog()
    with DecisionLease(
        question_id="q-ablation-1",
        owner="A",
        affected_peers=["B"],
        reason="initial",
        settling_check="check",
        evidence_score=1,
        ttl_seconds=30.0,
        disable_authority_transfer=True,
        log=log,
    ) as lease:
        stronger = Evidence(kind="both_sides_check", summary="strong", digest="zzz", peer_id="B")
        assert lease.transfer_if_stronger("B", stronger) is False
        assert lease.owner == "A"

    event_types = [e["event_type"] for e in log.to_list()]
    assert "transfer_skipped_ablation" in event_types

    crash_ablation = run_crash_coronation(disable_authority_transfer=True)
    assert crash_ablation["authority_transfer_disabled"] is True
    assert crash_ablation["council_active"] is False


def test_replay_decision_chronological_narrative_and_dissolved_at() -> None:
    log = EventLog()
    with DecisionLease(
        question_id="q-replay-1",
        owner="A",
        affected_peers=["B"],
        reason="initial",
        settling_check="check",
        evidence_score=1,
        ttl_seconds=30.0,
        log=log,
    ) as lease:
        stronger = Evidence(kind="both_sides_check", summary="dual repro", digest="abc", peer_id="B")
        lease.transfer_if_stronger("B", stronger)
        lease.submit_decision(actor="B", decision={"choice": "adopt"}, generation=lease.generation)

    replay = replay_decision(log)
    assert replay["events_count"] == len(log.to_list())
    assert replay["question_id"] == "q-replay-1"
    assert isinstance(replay["narrative"], list)
    assert len(replay["narrative"]) > 0
    assert replay["dissolved_at"] is not None

    dissolved_events = [e for e in log.to_list() if e["event_type"] == "council_dissolved"]
    assert replay["dissolved_at"] == dissolved_events[-1]["timestamp"]


def test_cli_smoke_tests(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    assert main(["--demo", "--json"]) == 0
    demo_out = json.loads(capsys.readouterr().out)
    assert isinstance(demo_out, dict)

    assert main(["--crash-test", "--json"]) == 0
    crash_out = json.loads(capsys.readouterr().out)
    assert crash_out["valid_decisions_count"] == 1
    assert crash_out["council_active"] is False

    assert main(["--crash-test", "--disable-authority-transfer", "--json"]) == 0
    ablation_out = json.loads(capsys.readouterr().out)
    assert ablation_out["authority_transfer_disabled"] is True

    # Write JSONL event log and verify --replay <tmp_jsonl> --json.
    jsonl_path = tmp_path / "events.jsonl"
    log = EventLog()
    with DecisionLease(
        question_id="q-cli-1",
        owner="A",
        affected_peers=["B"],
        reason="cli test",
        settling_check="check",
        evidence_score=1,
        ttl_seconds=30.0,
        log=log,
    ) as lease:
        lease.submit_decision(actor="A", decision={"ok": True}, generation=lease.generation)
    jsonl_path.write_text(log.to_jsonl(), encoding="utf-8")

    assert main(["--replay", str(jsonl_path), "--json"]) == 0
    replay_out = json.loads(capsys.readouterr().out)
    assert replay_out["question_id"] == "q-cli-1"
    assert replay_out["dissolved_at"] is not None
