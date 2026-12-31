"""Behavioral hardening tests for RSI lineage and proof receipt verification (Issue #6416)."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from fractalpus.rsi.lineage import (
    MutationManifest,
    _compute_lineage_provenance_digest,
    create_mutation_proposal,
    verify_lineage_chain,
    verify_lineage_record,
)
from fractalpus.rsi.proof_receipt import (
    compute_proof_receipt_sha256,
    evaluate_proof_bundle,
    persist_proof_receipt,
    verify_proof_receipt_digest,
)


def _valid_lineage_record(
    mutation_id: str = "mut-1",
    *,
    parent_mutation_id: str | None = None,
    with_digest: bool = True,
) -> dict:
    rec = {
        "schema_version": "1.0",
        "mutation_id": mutation_id,
        "parent_mutation_id": parent_mutation_id,
        "ts_utc": "2026-12-31T00:00:00Z",
        "surface": "routing",
        "target_paths": ["fractalpus/routing.py"],
        "status": "recorded",
    }
    if with_digest:
        rec["provenance_digest"] = _compute_lineage_provenance_digest(rec)
    return rec


def test_lineage_record_rejects_nan_and_inf_scores() -> None:
    for bad_score in (math.nan, math.inf, -math.inf):
        rec = _valid_lineage_record()
        rec["jev_critique_score"] = bad_score
        ok, reasons = verify_lineage_record(rec)
        assert ok is False
        assert "invalid_jev_critique_score" in reasons

        rec2 = _valid_lineage_record()
        rec2["holdout_fitness_vector"] = {"accuracy": bad_score}
        ok2, reasons2 = verify_lineage_record(rec2)
        assert ok2 is False
        assert any(r.startswith("invalid_holdout_fitness_vector_value:") for r in reasons2)


def test_lineage_record_rejects_forged_provenance_digest() -> None:
    rec = _valid_lineage_record()
    rec["provenance_digest"] = "a" * 64
    ok, reasons = verify_lineage_record(rec)
    assert ok is False
    assert "provenance_digest_mismatch" in reasons


def test_lineage_chain_rejects_dangling_parent_and_cycles() -> None:
    dangling = [_valid_lineage_record("mut-2", parent_mutation_id="mut-missing")]
    ok, reasons = verify_lineage_chain(dangling)
    assert ok is False
    assert "dangling_parent:mut-2->mut-missing" in reasons

    a = _valid_lineage_record("a", parent_mutation_id="b")
    b = _valid_lineage_record("b", parent_mutation_id="a")
    ok_cyc, reasons_cyc = verify_lineage_chain([a, b])
    assert ok_cyc is False
    assert any(r.startswith("lineage_cycle:") for r in reasons_cyc)


def test_mutation_manifest_write_json_rejects_nan(tmp_path: Path) -> None:
    prop = create_mutation_proposal(
        proposal_id="p-nan",
        target_surface="routing",
        reason="test nan rejection",
        diff_or_patch={"weight": 1.0},
        rollback_pointer="git:HEAD~1",
        max_waves=1,
    )
    prop.diff_or_patch["weight"] = math.nan
    manifest = MutationManifest(proposals=(prop,), manifest_digest="0" * 64)
    with pytest.raises(ValueError):
        manifest.write_json(tmp_path / "manifest.json")


def test_proof_receipt_rejects_nan_parameters() -> None:
    for bad in (math.nan, math.inf, -math.inf, -1.0):
        with pytest.raises(ValueError, match="required_window_seconds"):
            evaluate_proof_bundle({}, required_window_seconds=bad)

    for bad_int in (-1, True, 1.5):  # type: ignore[list-item]
        with pytest.raises(ValueError, match="min_distinct_scars"):
            evaluate_proof_bundle({}, min_distinct_scars=bad_int)


def test_proof_receipt_canonical_json_and_persist_reject_nan_and_forgery(
    tmp_path: Path,
) -> None:
    nan_receipt = {"schema_version": "rsi_proof_receipt.v1", "score": math.nan}
    with pytest.raises(ValueError):
        compute_proof_receipt_sha256(nan_receipt)

    assert verify_proof_receipt_digest(nan_receipt) is False

    forged = {
        "schema_version": "rsi_proof_receipt.v1",
        "verdict": "PROVEN",
        "proven": True,
        "receipt_sha256": "0" * 64,
    }
    assert verify_proof_receipt_digest(forged) is False
    with pytest.raises(ValueError, match="receipt_sha256 digest verification failed"):
        persist_proof_receipt(tmp_path, forged)
