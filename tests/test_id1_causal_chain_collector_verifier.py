"""Unit tests for RSI causal-chain collector integrity verifier (ID-1, #9441)."""

from __future__ import annotations

import argparse
import io
import json
import math
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.bus import close_wave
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


def test_close_wave_verifies_causal_chains_live_entrypoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    chains_path = ops_dir / "rsi" / "causal_chains.jsonl"
    chains_path.parent.mkdir(parents=True, exist_ok=True)
    args = argparse.Namespace(
        wave="wave-id1-live",
        repo_root=str(tmp_path),
        ops_dir=str(ops_dir),
        no_retire=True,
        dry_run=True,
        no_sleep=True,
        archive=False,
        shifts_dir="",
    )

    monkeypatch.setattr(
        close_wave,
        "resolve_org_bus",
        lambda mod=None: SimpleNamespace(
            cmd_close_wave=lambda _a: (print(json.dumps({"ok": True, "wave": _a.wave})) or 0)
        ),
    )

    # Fail-open skip when causal_chains.jsonl is absent.
    buf_skip = io.StringIO()
    with redirect_stdout(buf_skip):
        rc_skip = close_wave.cmd_close_wave(args)
    assert rc_skip == 0
    payload_skip = json.loads(buf_skip.getvalue())
    assert payload_skip["causal_chains"]["ok"] is True
    assert payload_skip["causal_chains"]["skipped"] is True
    assert payload_skip["causal_chains"]["reason"] == "no_causal_chains"

    # Valid signed causal chain passes through cmd_close_wave.
    valid_records = [
        _signed({"evidence_id": "e1", "summary": "root"}),
        _signed({"evidence_id": "e2", "parent_id": "e1", "summary": "child"}),
    ]
    chains_path.write_text(
        "\n".join(json.dumps(rec) for rec in valid_records) + "\n",
        encoding="utf-8",
    )
    buf_ok = io.StringIO()
    with redirect_stdout(buf_ok):
        rc_ok = close_wave.cmd_close_wave(args)
    assert rc_ok == 0
    payload_ok = json.loads(buf_ok.getvalue())
    assert payload_ok["causal_chains"]["ok"] is True
    assert payload_ok["causal_chains"]["require_digests"] is True
    assert payload_ok["causal_chains"]["total_records"] == 2
    assert payload_ok["causal_chains"]["broken_parent_count"] == 0
    assert payload_ok["causal_chains"]["cycle_count"] == 0
    assert payload_ok["causal_chains"]["digest_issue_count"] == 0

    # Broken parent link and tampered digest are reported without crashing close-wave.
    bad_rec = _signed({"evidence_id": "e3", "parent_id": "missing-parent", "summary": "orig"})
    bad_rec["summary"] = "tampered"
    chains_path.write_text(json.dumps(bad_rec) + "\n", encoding="utf-8")
    buf_bad = io.StringIO()
    with redirect_stdout(buf_bad):
        rc_bad = close_wave.cmd_close_wave(args)
    assert rc_bad == 0
    payload_bad = json.loads(buf_bad.getvalue())
    assert payload_bad["causal_chains"]["ok"] is False
    assert payload_bad["causal_chains"]["broken_parent_count"] == 1
    assert payload_bad["causal_chains"]["digest_issue_count"] == 1
