"""Behavioral tests for consolidation auto-retraction engine & invariant extractor (#5895)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from fractalpus.consolidation.auto_retraction_engine import (
    PoisonedBeliefError,
    RetractionBlastReceiptV1,
    TransitiveAutoRetractionEngine,
)
from fractalpus.consolidation.invariant_extractor import (
    InvariantValidationError,
    deduplicate_invariants,
    extract_invariant,
    extract_invariants_batch,
)


def _engine_with_chain() -> TransitiveAutoRetractionEngine:
    engine = TransitiveAutoRetractionEngine(hmac_key="test-key-v1")
    engine.register_claim("root", "Root assumption holds", evidence_digest="sha256:root")
    engine.register_claim("mid", "Derived step holds", premise_ids=("root",), evidence_digest="sha256:mid")
    engine.register_claim("leaf", "Final conclusion holds", premise_ids=("mid",), evidence_digest="sha256:leaf")
    engine.register_claim("unrelated", "Independent claim stays active", evidence_digest="sha256:ind")
    return engine


def test_retraction_linear_chain_and_untouched_active() -> None:
    engine = _engine_with_chain()
    receipt = engine.retract_claim(
        "root",
        reason="root premise refuted by live check",
        expiry_utc="2027-06-01T00:00:00Z",
        refutation_evidence_digest="sha256:refute-1",
    )

    assert receipt.retracted_claim_ids == ("root", "mid", "leaf")
    assert receipt.retracted_count == 3
    assert receipt.untouched_active_count == 1
    assert receipt.cycles_encountered == 0
    assert engine.verify_receipt(receipt) is True

    assert engine.query_belief("root")["status"] == "retracted"
    assert engine.query_belief("mid")["usable"] is False
    assert engine.query_belief("leaf")["retracted_by_root"] == "root"
    assert engine.query_belief("unrelated")["status"] == "active"
    assert engine.assert_active("unrelated").claim_id == "unrelated"


def test_retraction_diamond_dag_has_zero_cycles() -> None:
    engine = TransitiveAutoRetractionEngine()
    engine.register_claim("a", "Top premise")
    engine.register_claim("b", "Left branch", premise_ids=("a",))
    engine.register_claim("c", "Right branch", premise_ids=("a",))
    engine.register_claim("d", "Join node", premise_ids=("b", "c"))
    engine.register_claim("other", "Outside diamond")

    blast = engine.preview_blast_radius("a")
    assert blast["cycles_encountered"] == 0
    assert blast["affected_claim_ids"] == ["a", "b", "c", "d"]
    assert blast["untouched_claim_ids"] == ["other"]

    receipt = engine.retract_claim(
        "a",
        reason="diamond root invalid",
        expiry_utc="2027-01-15T12:00:00Z",
    )
    assert receipt.cycles_encountered == 0
    assert receipt.retracted_count == 4
    assert receipt.untouched_active_count == 1


def test_retraction_self_loop_terminates_with_cycle_count() -> None:
    engine = TransitiveAutoRetractionEngine()
    engine.register_claim("self_node", "Self-referential claim", premise_ids=("self_node",))
    engine.register_claim("safe", "Unrelated active claim")

    receipt = engine.retract_claim(
        "self_node",
        reason="self-loop refuted",
        expiry_utc="2027-02-01T00:00:00Z",
    )
    assert receipt.cycles_encountered >= 1
    assert receipt.retracted_claim_ids == ("self_node",)
    assert receipt.untouched_active_count == 1
    assert engine.assert_active("safe").claim_id == "safe"


def test_retraction_multinode_cycle_terminates_deterministically() -> None:
    engine = TransitiveAutoRetractionEngine()
    engine.register_claim("x", "Node X", premise_ids=("z",))
    engine.register_claim("y", "Node Y", premise_ids=("x",))
    engine.register_claim("z", "Node Z", premise_ids=("y",))
    engine.register_claim("solo", "Unaffected claim")

    receipt = engine.retract_claim(
        "x",
        reason="cyclic belief group poisoned",
        expiry_utc="2027-03-01T00:00:00Z",
    )
    assert receipt.cycles_encountered >= 1
    assert receipt.retracted_claim_ids == ("x", "y", "z")
    assert receipt.retracted_count == 3
    assert receipt.untouched_active_count == 1
    assert engine.query_belief("solo")["usable"] is True


def test_assert_active_fails_closed_on_unknown_and_retracted() -> None:
    engine = _engine_with_chain()
    with pytest.raises(PoisonedBeliefError, match="unknown"):
        engine.assert_active("does-not-exist")

    engine.retract_claim("root", reason="refuted", expiry_utc="2027-04-01T00:00:00Z")
    with pytest.raises(PoisonedBeliefError, match="retracted"):
        engine.assert_active("leaf")


def test_receipt_from_dict_and_verify_receipt_fail_closed() -> None:
    engine = _engine_with_chain()
    receipt = engine.retract_claim("root", reason="bad evidence", expiry_utc="2027-05-01T00:00:00Z")
    valid = receipt.to_dict()

    assert RetractionBlastReceiptV1.from_dict(valid) == receipt

    # Mismatched count
    bad_count = dict(valid, retracted_count=99)
    with pytest.raises(ValueError, match="retracted_count"):
        RetractionBlastReceiptV1.from_dict(bad_count)

    # Negative count
    neg_count = dict(valid, untouched_active_count=-1)
    with pytest.raises(ValueError, match="untouched_active_count"):
        RetractionBlastReceiptV1.from_dict(neg_count)

    # Boolean count rejected
    bool_count = dict(valid, cycles_encountered=True)
    with pytest.raises(ValueError, match="cycles_encountered"):
        RetractionBlastReceiptV1.from_dict(bool_count)

    # Invalid timestamps rejected
    bad_expiry = dict(valid, expiry_utc="not-a-timestamp")
    with pytest.raises(ValueError):
        RetractionBlastReceiptV1.from_dict(bad_expiry)

    bad_issued = dict(valid, issued_at_utc="2027-99-99T00:00:00Z")
    with pytest.raises(ValueError):
        RetractionBlastReceiptV1.from_dict(bad_issued)

    # Tampered signature and tampered field rejected by verify_receipt
    tampered_sig = replace(receipt, signature_hmac_sha256="0" * 64)
    assert engine.verify_receipt(tampered_sig) is False

    tampered_count = replace(receipt, retracted_count=receipt.retracted_count + 1)
    assert engine.verify_receipt(tampered_count) is False

    tampered_expiry = replace(receipt, expiry_utc="invalid-utc")
    assert engine.verify_receipt(tampered_expiry) is False


def test_engine_save_load_roundtrip(tmp_path: Path) -> None:
    state_file = tmp_path / "retraction_state.json"
    engine = _engine_with_chain()
    receipt = engine.retract_claim("root", reason="persist test", expiry_utc="2027-07-01T00:00:00Z")
    saved_path = engine.save(state_file)
    assert saved_path == state_file
    assert state_file.exists()

    reloaded = TransitiveAutoRetractionEngine.load(state_file, hmac_key="test-key-v1")
    assert reloaded.status()["total_claims"] == 4
    assert reloaded.status()["retracted_claims"] == 3
    assert reloaded.status()["active_claims"] == 1
    assert reloaded.query_belief("mid")["receipt_id"] == receipt.receipt_id
    assert reloaded.verify_receipt(receipt) is True


def test_extract_invariant_and_batch_validation_and_determinism() -> None:
    event_a = {
        "statement": "Never commit API secrets in CI logs",
        "scope": "security",
        "polarity": "prohibit",
        "ttl_sec": 3600,
        "created_at_utc": "2027-01-01T00:00:00Z",
        "event_id": "evt-1",
        "root_cause": "unredacted log sink",
    }
    event_b = {
        "statement": "  never   commit API secrets in CI logs ",
        "scope": "security",
        "polarity": "forbid",
        "created_at_utc": "2027-01-01T01:00:00Z",
        "event_id": "evt-2",
    }

    inv_a, inv_b = extract_invariants_batch([event_a, event_b])
    assert inv_a.claim_id == inv_b.claim_id
    assert inv_a.polarity == "forbid"
    assert inv_a.expiry_utc == "2027-01-01T01:00:00Z"
    assert inv_a.metadata["root_cause"] == "unredacted log sink"
    assert len(inv_a.evidence_hash) == 64

    with pytest.raises(InvariantValidationError):
        extract_invariant({"statement": ""})

    with pytest.raises(InvariantValidationError):
        extract_invariant({"statement": "Require review", "ttl_sec": -5})


def test_deduplicate_invariants_preserves_reason_and_earliest_expiry() -> None:
    inv_no_expiry = extract_invariant(
        {
            "statement": "Require signed receipts for retractions",
            "scope": "consolidation",
            "polarity": "require",
            "metadata": {"reason": "audit trail"},
            "root_cause": "unsigned receipt accepted",
        }
    )
    inv_later = extract_invariant(
        {
            "statement": "require   signed receipts for retractions",
            "scope": "consolidation",
            "polarity": "must",
            "expiry_utc": "2027-12-01T00:00:00Z",
            "metadata": {"reason": "tamper prevention", "root_cause": "missing hmac check"},
        }
    )
    inv_earlier = extract_invariant(
        {
            "statement": "Require signed receipts for retractions",
            "scope": "consolidation",
            "polarity": "require",
            "expiry_utc": "2027-06-01T00:00:00Z",
            "metadata": {"reason": "audit trail", "extra": "kept"},
            "root_cause": "unsigned receipt accepted",
        }
    )
    inv_distinct = extract_invariant(
        {
            "statement": "Avoid unbounded retries on 429",
            "scope": "network",
            "polarity": "avoid",
            "expiry_utc": "2027-09-01T00:00:00Z",
            "metadata": {"reason": "backpressure"},
        }
    )

    deduped = deduplicate_invariants([inv_no_expiry, inv_later, inv_earlier, inv_distinct])
    assert len(deduped) == 2

    merged = deduped[0]
    assert merged.claim_id == inv_no_expiry.claim_id
    assert merged.expiry_utc == "2027-06-01T00:00:00Z"
    assert merged.metadata["reason"] == "audit trail | tamper prevention"
    assert merged.metadata["root_cause"] == "missing hmac check | unsigned receipt accepted"
    assert merged.metadata["extra"] == "kept"

    assert deduped[1].claim_id == inv_distinct.claim_id
    assert deduped[1].expiry_utc == "2027-09-01T00:00:00Z"
