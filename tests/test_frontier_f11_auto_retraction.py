"""Behavioral red-team falsification tests for transitive auto-retraction (#3270)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from fractalpus.consolidation.auto_retraction_engine import (
    SCHEMA_VERSION_RECEIPT,
    BeliefDependencyGraph,
    BeliefNode,
    PoisonedBeliefError,
    RetractionBlastReceiptV1,
    TransitiveAutoRetractionEngine,
)
from fractalpus.consolidation.supersession_graph import BeliefSupersessionGraph

EXPIRY_FUTURE = "2099-01-01T00:00:00Z"
DIGEST_REFUTE = "sha256:refute-0001"


def _build_multihop_engine(
    *,
    supersession_graph: BeliefSupersessionGraph | None = None,
    hmac_key: str | None = None,
) -> TransitiveAutoRetractionEngine:
    engine = TransitiveAutoRetractionEngine(
        supersession_graph=supersession_graph,
        hmac_key=hmac_key,
    )
    engine.register_claim("A", "Root premise A", evidence_digest="sha256:a")
    engine.register_claim("B", "Derived claim B", premise_ids=("A",), evidence_digest="sha256:b")
    engine.register_claim("C", "Derived claim C", premise_ids=("B",), evidence_digest="sha256:c")
    engine.register_claim("D", "Derived claim D", premise_ids=("A",), evidence_digest="sha256:d")
    engine.register_claim("E", "Independent claim E", evidence_digest="sha256:e")
    return engine


def test_exact_transitive_blast_radius_preview_and_retraction() -> None:
    engine = _build_multihop_engine()

    preview = engine.preview_blast_radius("A")
    assert preview["root_claim_id"] == "A"
    assert set(preview["affected_claim_ids"]) == {"A", "B", "C", "D"}
    assert len(preview["affected_claim_ids"]) == 4
    assert preview["untouched_claim_ids"] == ["E"]
    assert preview["cycles_encountered"] == 0
    assert preview["hop_distances"] == {"A": 0, "B": 1, "D": 1, "C": 2}

    # Preview must not mutate claim state.
    for cid in ("A", "B", "C", "D", "E"):
        assert engine.query_belief(cid)["usable"] is True

    receipt = engine.retract_claim(
        "A",
        reason="root premise falsified by counterexample",
        expiry_utc=EXPIRY_FUTURE,
        refutation_evidence_digest=DIGEST_REFUTE,
    )

    assert receipt.schema_version == SCHEMA_VERSION_RECEIPT
    assert receipt.root_claim_id == "A"
    assert set(receipt.retracted_claim_ids) == {"A", "B", "C", "D"}
    assert receipt.retracted_count == 4
    assert receipt.untouched_active_count == 1
    assert receipt.cycles_encountered == 0
    assert receipt.supersession_edges_recorded == 0

    for cid in ("A", "B", "C", "D"):
        assert engine.query_belief(cid)["status"] == "retracted"
        assert engine.query_belief(cid)["usable"] is False

    e_query = engine.query_belief("E")
    assert e_query["status"] == "active"
    assert e_query["usable"] is True
    assert engine.assert_active("E").claim_id == "E"


def test_poisoned_memory_reuse_fail_closed() -> None:
    engine = _build_multihop_engine()
    reason = "sensor drift invalidated root premise"
    receipt = engine.retract_claim(
        "A",
        reason=reason,
        expiry_utc=EXPIRY_FUTURE,
        refutation_evidence_digest=DIGEST_REFUTE,
    )

    c_query = engine.query_belief("C")
    assert c_query["claim_id"] == "C"
    assert c_query["status"] == "retracted"
    assert c_query["usable"] is False
    assert c_query["retracted_by_root"] == "A"
    assert c_query["reason"] == reason
    assert c_query["expiry_utc"] == EXPIRY_FUTURE
    assert c_query["receipt_id"] == receipt.receipt_id

    with pytest.raises(PoisonedBeliefError):
        engine.assert_active("C")

    unknown_query = engine.query_belief("unknown")
    assert unknown_query == {"claim_id": "unknown", "status": "unknown", "usable": False}

    with pytest.raises(PoisonedBeliefError):
        engine.assert_active("unknown")

    with pytest.raises(KeyError):
        engine.preview_blast_radius("unknown")

    graph = BeliefDependencyGraph()
    with pytest.raises(KeyError):
        graph.compute_blast_radius("unknown")


def test_cycle_guard_terminates_deterministically() -> None:
    engine = TransitiveAutoRetractionEngine()
    # Cycle: X -> Y -> Z -> X, tail Z -> W, independent I
    engine.register_claim("X", "Claim X", premise_ids=("Z",))
    engine.register_claim("Y", "Claim Y", premise_ids=("X",))
    engine.register_claim("Z", "Claim Z", premise_ids=("Y",))
    engine.register_claim("W", "Claim W", premise_ids=("Z",))
    engine.register_claim("I", "Independent claim I")

    preview = engine.preview_blast_radius("X")
    assert set(preview["affected_claim_ids"]) == {"X", "Y", "Z", "W"}
    assert preview["untouched_claim_ids"] == ["I"]
    assert preview["cycles_encountered"] >= 1
    assert preview["hop_distances"] == {"X": 0, "Y": 1, "Z": 2, "W": 3}

    receipt = engine.retract_claim(
        "X",
        reason="cycle root refuted",
        expiry_utc=EXPIRY_FUTURE,
        refutation_evidence_digest=DIGEST_REFUTE,
    )
    assert receipt.retracted_count == 4
    assert set(receipt.retracted_claim_ids) == {"X", "Y", "Z", "W"}
    assert receipt.untouched_active_count == 1
    assert receipt.cycles_encountered >= 1

    for cid in ("X", "Y", "Z", "W"):
        with pytest.raises(PoisonedBeliefError):
            engine.assert_active(cid)
    assert engine.assert_active("I").claim_id == "I"


def test_diamond_dag_reports_zero_cycles_and_shortest_hops() -> None:
    engine = TransitiveAutoRetractionEngine()
    engine.register_claim("A", "Top")
    engine.register_claim("B", "Left", premise_ids=("A",))
    engine.register_claim("C", "Right", premise_ids=("A",))
    engine.register_claim("D", "Join", premise_ids=("B", "C"))

    preview = engine.preview_blast_radius("A")
    assert set(preview["affected_claim_ids"]) == {"A", "B", "C", "D"}
    assert preview["cycles_encountered"] == 0
    assert preview["hop_distances"] == {"A": 0, "B": 1, "C": 1, "D": 2}

    receipt = engine.retract_claim(
        "A",
        reason="diamond root retracted",
        expiry_utc=EXPIRY_FUTURE,
    )
    assert set(receipt.retracted_claim_ids) == {"A", "B", "C", "D"}
    assert receipt.retracted_count == 4
    assert receipt.cycles_encountered == 0
    assert receipt.untouched_active_count == 0


def test_receipt_signature_and_tamper_detection() -> None:
    engine = _build_multihop_engine()
    receipt = engine.retract_claim(
        "A",
        reason="empirical refutation",
        expiry_utc=EXPIRY_FUTURE,
        refutation_evidence_digest=DIGEST_REFUTE,
    )

    assert receipt.verify_signature() is True
    assert engine.verify_receipt(receipt) is True

    tampered_cases = [
        replace(receipt, reason="forged reason"),
        replace(receipt, retracted_count=receipt.retracted_count + 1),
        replace(receipt, retracted_claim_ids=("A",)),
        replace(receipt, root_claim_id="E"),
        replace(receipt, expiry_utc="2099-12-31T00:00:00Z"),
        replace(receipt, supersession_edges_recorded=99),
    ]
    for tampered in tampered_cases:
        assert tampered.verify_signature() is False
        assert engine.verify_receipt(tampered) is False

    custom_engine = _build_multihop_engine(hmac_key="unit-test-domain-tag-alpha")
    custom_receipt = custom_engine.retract_claim(
        "A",
        reason="signed under custom domain tag",
        expiry_utc=EXPIRY_FUTURE,
    )
    assert custom_receipt.verify_signature(hmac_key="unit-test-domain-tag-alpha") is True
    assert custom_engine.verify_receipt(custom_receipt) is True
    assert custom_receipt.verify_signature() is False
    assert custom_receipt.verify_signature(hmac_key="unit-test-domain-tag-beta") is False


@pytest.mark.parametrize("bad_reason", ["", "   "])
def test_retract_claim_rejects_empty_reason(bad_reason: str) -> None:
    engine = _build_multihop_engine()
    with pytest.raises(ValueError):
        engine.retract_claim("A", reason=bad_reason, expiry_utc=EXPIRY_FUTURE)
    assert engine.query_belief("A")["usable"] is True


@pytest.mark.parametrize(
    "bad_expiry",
    [
        "",
        "   ",
        "2099-01-01",
        "2099-01-01T00:00:00",
        "not-a-timestamp",
    ],
)
def test_retract_claim_rejects_invalid_or_naive_expiry(bad_expiry: str) -> None:
    engine = _build_multihop_engine()
    with pytest.raises(ValueError):
        engine.retract_claim("A", reason="valid reason", expiry_utc=bad_expiry)
    assert engine.query_belief("A")["usable"] is True


def test_supersession_graph_bridge_with_contradicting_claim(tmp_path: Path) -> None:
    dag_path = tmp_path / "dag.jsonl"
    dag = BeliefSupersessionGraph(dag_path)
    engine = _build_multihop_engine(supersession_graph=dag)

    receipt = engine.retract_claim(
        "A",
        reason="superseded by newer measurement",
        expiry_utc=EXPIRY_FUTURE,
        refutation_evidence_digest=DIGEST_REFUTE,
        contradicted_by_claim_id="A_v2",
    )

    assert receipt.supersession_edges_recorded == 4
    assert dag_path.is_file()
    loaded = dag.load()
    assert len(loaded.edges) == 4
    assert len(loaded.quarantined) == 0

    for cid in ("A", "B", "C", "D"):
        assert dag.resolve_active_belief(cid, now_utc="2026-06-01T00:00:00Z") == "A_v2"
    assert dag.resolve_active_belief("E", now_utc="2026-06-01T00:00:00Z") == "E"


def test_supersession_graph_bridge_tombstone_and_self_guard(tmp_path: Path) -> None:
    dag_path = tmp_path / "dag_tombstone.jsonl"
    dag = BeliefSupersessionGraph(dag_path)
    engine = _build_multihop_engine(supersession_graph=dag)

    receipt = engine.retract_claim(
        "A",
        reason="retracted without replacement",
        expiry_utc=EXPIRY_FUTURE,
    )
    expected_tombstone = f"retracted:{receipt.receipt_id}"
    assert receipt.supersession_edges_recorded == 4
    for cid in ("A", "B", "C", "D"):
        assert dag.resolve_active_belief(cid, now_utc="2026-06-01T00:00:00Z") == expected_tombstone

    # Self-contradiction target must fall back to tombstone instead of raising a self-loop error.
    self_receipt = engine.retract_claim(
        "E",
        reason="self-target fallback check",
        expiry_utc=EXPIRY_FUTURE,
        contradicted_by_claim_id="E",
    )
    assert self_receipt.supersession_edges_recorded == 1
    assert (
        dag.resolve_active_belief("E", now_utc="2026-06-01T00:00:00Z")
        == f"retracted:{self_receipt.receipt_id}"
    )


def test_supersession_graph_none_records_zero_edges() -> None:
    engine = _build_multihop_engine(supersession_graph=None)
    receipt = engine.retract_claim(
        "A",
        reason="no external dag attached",
        expiry_utc=EXPIRY_FUTURE,
    )
    assert receipt.supersession_edges_recorded == 0
    assert engine.status()["supersession_graph_attached"] is False


def test_persistence_roundtrip_preserves_state_and_fail_closed_behavior(tmp_path: Path) -> None:
    state_path = tmp_path / "retraction_state.json"
    engine = _build_multihop_engine()

    # Saving without any configured path fails closed.
    with pytest.raises(ValueError):
        engine.save()

    receipt = engine.retract_claim(
        "A",
        reason="persisted retraction",
        expiry_utc=EXPIRY_FUTURE,
        refutation_evidence_digest=DIGEST_REFUTE,
    )
    saved_path = engine.save(state_path)
    assert saved_path == state_path
    assert state_path.is_file()

    restored = TransitiveAutoRetractionEngine.load(state_path)
    status = restored.status()
    assert status["total_claims"] == 5
    assert status["active_claims"] == 1
    assert status["retracted_claims"] == 4
    assert status["receipts_count"] == 1

    assert restored.verify_receipt(receipt) is True
    for cid in ("A", "B", "C", "D"):
        info = restored.query_belief(cid)
        assert info["status"] == "retracted"
        assert info["usable"] is False
        assert info["retracted_by_root"] == "A"
        assert info["receipt_id"] == receipt.receipt_id
        with pytest.raises(PoisonedBeliefError):
            restored.assert_active(cid)

    assert restored.query_belief("E")["usable"] is True
    assert restored.assert_active("E").claim_id == "E"


def test_dataclass_roundtrips_and_reregistration() -> None:
    node = BeliefNode(
        claim_id="N1",
        statement="Statement one",
        premise_ids=("P1", "P2"),
        evidence_digest="sha256:n1",
        status="active",
        created_at_utc="2026-01-01T00:00:00Z",
        metadata={"source": "unit-test"},
    )
    node_rt = BeliefNode.from_dict(node.to_dict())
    assert node_rt == node

    engine = _build_multihop_engine()
    receipt = engine.retract_claim(
        "A",
        reason="roundtrip receipt check",
        expiry_utc=EXPIRY_FUTURE,
        refutation_evidence_digest=DIGEST_REFUTE,
    )
    receipt_dict = receipt.to_dict()
    assert receipt_dict["schema_version"] == SCHEMA_VERSION_RECEIPT
    assert isinstance(receipt_dict["retracted_claim_ids"], list)
    receipt_rt = RetractionBlastReceiptV1.from_dict(receipt_dict)
    assert receipt_rt == receipt
    assert receipt_rt.verify_signature() is True

    # Re-registering a claim with new premises must remove stale reverse links.
    graph = BeliefDependencyGraph()
    graph.add_claim("P1", "Premise 1")
    graph.add_claim("P2", "Premise 2")
    graph.add_claim("Child", "Child claim", premise_ids=("P1",))
    graph.add_claim("Child", "Child claim moved", premise_ids=("P2",))

    assert graph.compute_blast_radius("P1")["affected_claim_ids"] == ["P1"]
    assert set(graph.compute_blast_radius("P2")["affected_claim_ids"]) == {"P2", "Child"}
