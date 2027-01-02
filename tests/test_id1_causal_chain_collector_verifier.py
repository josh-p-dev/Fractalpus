"""Unit tests for RSI causal-chain collector integrity verifier (ID-1, #9441)."""

from __future__ import annotations

import math

import pytest

from fractalpus.rsi.causal_chain_collector import verify_collected_causal_chains
from fractalpus.rsi.causal_chain_collector_verifier import (
    DEFAULT_DIGEST_FIELD,
    canonical_json_bytes,
    compute_evidence_digest,
    detect_broken_parent_links,
    detect_parent_cycles,
    format_sha384_digest,
    is_valid_sha384_digest,
    sha384_canonical_json,
    verify_causal_chain_integrity,
    verify_evidence_digest,
)


def _signed(rec: dict[str, object], *, bare: bool = False) -> dict[str, object]:
    out = dict(rec)
    digest = compute_evidence_digest(out)
    out[DEFAULT_DIGEST_FIELD] = digest.removeprefix("sha384:") if bare else digest
    return out


def test_valid_linear_chain_and_branching_dag_pass() -> None:
    records = [
        _signed({"evidence_id": "e1", "summary": "root"}, bare=False),
        _signed({"evidence_id": "e2", "parent_id": "e1", "summary": "child-a"}, bare=True),
        _signed({"evidence_id": "e3", "parent_id": "e1", "summary": "child-b"}, bare=False),
        _signed({"evidence_id": "e4", "parent_id": "e2", "summary": "leaf"}, bare=True),
    ]
    verdict = verify_causal_chain_integrity(records)
    assert verdict["ok"] is True
    assert verdict["total_records"] == 4
    assert verdict["broken_parent_count"] == 0
    assert verdict["cycle_count"] == 0
    assert verdict["digest_issue_count"] == 0
    assert verdict["checked_utc"].endswith("Z")


def test_broken_parent_link_flagged() -> None:
    records = [
        _signed({"evidence_id": "e1", "summary": "root"}),
        _signed({"evidence_id": "e2", "parent_id": "missing-parent", "summary": "orphan"}),
    ]
    broken = detect_broken_parent_links(records)
    assert len(broken) == 1
    assert broken[0]["node_id"] == "e2"
    assert broken[0]["parent_id"] == "missing-parent"
    assert broken[0]["reason"] == "missing_parent_reference"

    verdict = verify_causal_chain_integrity(records)
    assert verdict["ok"] is False
    assert verdict["broken_parent_count"] == 1


def test_cycles_self_two_and_three_node_flagged() -> None:
    self_cycle = [_signed({"evidence_id": "a", "parent_id": "a"})]
    assert detect_parent_cycles(self_cycle) == [["a"]]

    two_cycle = [
        _signed({"evidence_id": "b", "parent_id": "a"}),
        _signed({"evidence_id": "a", "parent_id": "b"}),
    ]
    assert detect_parent_cycles(two_cycle) == [["a", "b"]]

    three_cycle = [
        _signed({"evidence_id": "c", "parent_id": "a"}),
        _signed({"evidence_id": "a", "parent_id": "b"}),
        _signed({"evidence_id": "b", "parent_id": "c"}),
    ]
    assert detect_parent_cycles(three_cycle) == [["a", "b", "c"]]

    verdict = verify_causal_chain_integrity(three_cycle)
    assert verdict["ok"] is False
    assert verdict["cycle_count"] == 1
    assert verdict["cycles"] == [["a", "b", "c"]]


def test_digest_missing_malformed_and_mismatch() -> None:
    missing = {"evidence_id": "e1", "summary": "no digest"}
    assert verify_evidence_digest(missing)["status"] == "missing"

    wrong_len = {"evidence_id": "e2", DEFAULT_DIGEST_FIELD: "abcd"}
    assert verify_evidence_digest(wrong_len)["status"] == "malformed"

    non_hex = {"evidence_id": "e3", DEFAULT_DIGEST_FIELD: "z" * 96}
    assert verify_evidence_digest(non_hex)["status"] == "malformed"

    non_str = {"evidence_id": "e4", DEFAULT_DIGEST_FIELD: 12345}
    assert verify_evidence_digest(non_str)["status"] == "malformed"

    tampered = _signed({"evidence_id": "e5", "summary": "original"})
    tampered["summary"] = "tampered"
    res = verify_evidence_digest(tampered)
    assert res["ok"] is False
    assert res["status"] == "mismatch"

    payload_ok = {"evidence_id": "e6", "summary": "expected"}
    with_payload = {
        "evidence_id": "e6",
        DEFAULT_DIGEST_FIELD: f"sha384:{sha384_canonical_json(payload_ok)}",
    }
    assert verify_evidence_digest(with_payload, payload=payload_ok)["ok"] is True
    assert verify_evidence_digest(with_payload, payload={"different": True})["status"] == "mismatch"


def test_require_digests_false_still_catches_topology_issues() -> None:
    valid_unsigned = [
        {"evidence_id": "e1"},
        {"evidence_id": "e2", "parent_id": "e1"},
    ]
    assert verify_causal_chain_integrity(valid_unsigned, require_digests=False)["ok"] is True

    broken_unsigned = [
        {"evidence_id": "e1", "parent_id": "ghost"},
    ]
    verdict = verify_causal_chain_integrity(broken_unsigned, require_digests=False)
    assert verdict["ok"] is False
    assert verdict["digest_issue_count"] == 0
    assert verdict["broken_parent_count"] == 1


def test_collector_integration_helper_and_format_helpers() -> None:
    records = [_signed({"evidence_id": "r1"})]
    verdict = verify_collected_causal_chains(records)
    assert verdict["ok"] is True
    assert verdict["total_records"] == 1

    raw_hex = sha384_canonical_json({"k": "v"})
    assert is_valid_sha384_digest(raw_hex) is True
    assert is_valid_sha384_digest(format_sha384_digest(raw_hex)) is True
    with pytest.raises(ValueError, match="invalid_sha384_hex"):
        format_sha384_digest("bad")


def test_non_finite_float_fails_fast() -> None:
    with pytest.raises(ValueError):
        canonical_json_bytes({"x": math.nan})
    with pytest.raises(ValueError):
        sha384_canonical_json({"x": math.inf})
