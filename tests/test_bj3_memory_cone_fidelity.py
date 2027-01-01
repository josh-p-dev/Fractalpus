"""Behavioral tests for cross-shift memory-cone compression fidelity verifier (BJ-3 #8181)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.consolidation.lossless_handoff_compressor import (
    compress_handoff,
    extract_irreducible_anchors,
)
from fractalpus.consolidation.memory_cone_fidelity import (
    MemoryConeFidelityError,
    MemoryConeFidelityReport,
    verify_memory_cone_fidelity,
)


def _sample_anchors() -> dict[str, list[str]]:
    return {
        "founder_rulings": [
            "STOP_CONDITION: Never drop founder rulings during compaction.",
        ],
        "tensions_and_hedges": [
            "HEDGE: Tail latency under concurrent load is not yet verified.",
        ],
        "uuids": ["550e8400-e29b-41d4-a716-446655440000"],
        "commit_shas": ["a1b2c3d4e5f6"],
        "issue_pr_refs": ["#8181"],
        "file_paths": ["fractalpus/consolidation/memory_cone_fidelity.py"],
        "exit_codes": ["exit_code=0"],
    }


def test_verify_memory_cone_fidelity_passes_when_all_anchors_preserved() -> None:
    anchors = _sample_anchors()
    report = verify_memory_cone_fidelity(
        anchors,
        anchors,
        required_tokens=["#8181", "STOP_CONDITION:"],
        strict=True,
        label="shift-1-to-2",
    )
    assert isinstance(report, MemoryConeFidelityReport)
    assert report.passed is True
    assert report.digest_match is True
    assert report.dropped_founder_rulings == []
    assert report.dropped_hedges == []
    assert report.dropped_required_tokens == []
    assert report.failure_reasons == []
    assert report.retained_anchor_count == report.source_anchor_count


def test_verify_memory_cone_fidelity_fails_closed_on_dropped_founder_ruling() -> None:
    source = _sample_anchors()
    compressed = {k: list(v) for k, v in source.items()}
    compressed["founder_rulings"] = []

    report = verify_memory_cone_fidelity(source, compressed, strict=False)
    assert report.passed is False
    assert report.dropped_founder_rulings == source["founder_rulings"]
    assert report.digest_match is False

    with pytest.raises(MemoryConeFidelityError) as exc_info:
        verify_memory_cone_fidelity(source, compressed, strict=True)
    assert exc_info.value.report.dropped_founder_rulings == source["founder_rulings"]


def test_verify_memory_cone_fidelity_fails_closed_on_dropped_hedge() -> None:
    source = _sample_anchors()
    compressed = {k: list(v) for k, v in source.items()}
    compressed["tensions_and_hedges"] = []

    with pytest.raises(MemoryConeFidelityError) as exc_info:
        verify_memory_cone_fidelity(source, compressed, strict=True)
    assert exc_info.value.report.passed is False
    assert exc_info.value.report.dropped_hedges == source["tensions_and_hedges"]


def test_verify_memory_cone_fidelity_fails_closed_on_dropped_required_token() -> None:
    anchors = _sample_anchors()
    with pytest.raises(MemoryConeFidelityError) as exc_info:
        verify_memory_cone_fidelity(
            anchors,
            anchors,
            required_tokens=["ANCHOR_TOKEN_MUST_SURVIVE"],
            strict=True,
        )
    assert exc_info.value.report.dropped_required_tokens == ["ANCHOR_TOKEN_MUST_SURVIVE"]


def test_verify_memory_cone_fidelity_writes_atomic_receipt(tmp_path: Path) -> None:
    anchors = _sample_anchors()
    receipt_file = tmp_path / "receipts" / "memory_cone_fidelity.json"
    report = verify_memory_cone_fidelity(
        anchors,
        anchors,
        receipt_path=receipt_file,
        label="atomic-write-check",
    )
    assert receipt_file.is_file()
    assert report.receipt_path == str(receipt_file)
    loaded = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert loaded["passed"] is True
    assert loaded["label"] == "atomic-write-check"
    assert loaded["source_anchor_digest"] == report.source_anchor_digest


def test_compress_handoff_wires_memory_cone_fidelity_runtime() -> None:
    text = (
        "STOP_CONDITION: Never drop founder rulings during compaction.\n"
        "HEDGE: Tail latency under concurrent load is not yet verified.\n"
        "Tracking #8181 commit a1b2c3d4e5f6 exit_code=0.\n"
        "File: fractalpus/consolidation/memory_cone_fidelity.py"
    )
    capsule = compress_handoff(text, strict=True, dry_run=True, offline=True)
    assert capsule.three_gear_receipt is not None
    assert capsule.three_gear_receipt.get("memory_cone_fidelity_passed") is True

    extracted = extract_irreducible_anchors(text)
    report = verify_memory_cone_fidelity(extracted, capsule, strict=True)
    assert report.passed is True
