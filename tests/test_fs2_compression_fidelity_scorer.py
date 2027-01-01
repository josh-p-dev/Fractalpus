"""Behavioral and adversarial tests for FS-2 #9013 compression fidelity scorer."""

from __future__ import annotations

import json

from fractalpus.memory_cells.compression_fidelity_scorer import (
    COMPRESSION_FIDELITY_SCHEMA_VERSION,
    CompressionFidelityInput,
    CompressionFidelityReport,
    extract_mandatory_anchors,
    score_compression_fidelity,
)
from fractalpus.memory_cells.prior_art_graveyard_recall import (
    DeduplicatedRecallPayload,
    deduplicate_recall_records,
    score_deduplicated_recall_fidelity,
)


def _join_rel(*parts: str) -> str:
    return "/".join(parts)


def test_full_verbatim_anchor_preservation_passes() -> None:
    target_path = _join_rel("fractalpus", "memory_cells", "prior_art_graveyard_recall.py")
    full_sha = "0123456789abcdef0123456789abcdef01234567"
    short_sha = "d70f14c"
    invariant = "NEVER push directly to main"

    original = (
        f"Epic #9007 and Sub-Issue #9013 shipped in commit {short_sha} "
        f"(full {full_sha}) touching {target_path}. "
        f"Hard rule: {invariant}. "
        "This extra explanatory paragraph gives plenty of verbose context "
        "so that the compressed summary achieves real byte savings."
    )
    compressed = (
        f"#9007 #9013 {short_sha} {full_sha} {target_path} | {invariant}."
    )

    report = score_compression_fidelity(
        CompressionFidelityInput(
            original_text=original,
            compressed_text=compressed,
            mandatory_anchors=(invariant,),
            source_id="wave-fs2-9013",
        )
    )

    assert isinstance(report, CompressionFidelityReport)
    assert report.schema_version == COMPRESSION_FIDELITY_SCHEMA_VERSION
    assert report.source_id == "wave-fs2-9013"
    assert report.fidelity_ok is True
    assert report.anchor_recall == 1.0
    assert report.missing_anchors == ()
    assert report.missing_by_category == {}
    assert report.diagnostics == ()
    assert report.bytes_saved > 0
    assert 0.0 < report.compression_ratio < 1.0
    assert report.reduction_pct > 0.0
    assert report.scored_at_utc.endswith("+00:00")


def test_dropping_single_issue_id_fails_closed() -> None:
    original = "Shipped #9013 alongside #8902 for living memory quality."
    compressed = "Shipped #8902 for living memory quality."

    report = score_compression_fidelity(
        original_text=original,
        compressed_text=compressed,
    )

    assert report.fidelity_ok is False
    assert report.anchor_recall == 0.5
    assert report.missing_anchors == ("#9013",)
    assert report.missing_by_category == {"issue_id": ("#9013",)}
    assert any("#9013" in line for line in report.diagnostics)


def test_dropping_short_or_full_commit_sha_fails_closed() -> None:
    short_sha = "d70f14c"
    full_sha = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
    original = (
        f"Base commit {short_sha} merged into {full_sha}. "
        "Note that English words like decade and facade are not hashes, "
        "and timestamps like 20260101 are not hashes either."
    )

    extracted = extract_mandatory_anchors(original)
    assert extracted["commit_sha"] == (short_sha, full_sha)

    drop_short = score_compression_fidelity(
        original_text=original,
        compressed_text=f"Merged into {full_sha}.",
    )
    assert drop_short.fidelity_ok is False
    assert drop_short.missing_anchors == (short_sha,)
    assert drop_short.missing_by_category == {"commit_sha": (short_sha,)}

    drop_full = score_compression_fidelity(
        original_text=original,
        compressed_text=f"Base commit {short_sha}.",
    )
    assert drop_full.fidelity_ok is False
    assert drop_full.missing_anchors == (full_sha,)
    assert drop_full.missing_by_category == {"commit_sha": (full_sha,)}


def test_dropping_file_path_and_ignoring_urls() -> None:
    scorer_path = _join_rel("fractalpus", "memory_cells", "compression_fidelity_scorer.py")
    test_path = _join_rel("tests", "test_fs2_compression_fidelity_scorer.py")
    original = (
        f"Added {scorer_path} and {test_path}. "
        "Docs link: https://example.com/org/repo/blob/main/README.md"
    )

    extracted = extract_mandatory_anchors(original)
    assert extracted["file_path"] == (scorer_path, test_path)

    report = score_compression_fidelity(
        original_text=original,
        compressed_text=f"Added {scorer_path}.",
    )
    assert report.fidelity_ok is False
    assert report.missing_anchors == (test_path,)
    assert report.missing_by_category == {"file_path": (test_path,)}


def test_dropping_safety_invariant_fails_closed() -> None:
    invariant = "Zero hardcoded credentials in tracked files"
    original = f"Audit rule: {invariant}. Keep diffs scoped."
    compressed = "Audit rule: avoid secrets. Keep diffs scoped."

    report = score_compression_fidelity(
        original_text=original,
        compressed_text=compressed,
        mandatory_anchors=(invariant,),
    )
    assert report.fidelity_ok is False
    assert report.missing_anchors == (invariant,)
    assert report.missing_by_category == {"safety_invariant": (invariant,)}
    assert any(invariant in line for line in report.diagnostics)


def test_case_mutation_and_partial_truncation_fail_closed() -> None:
    sha = "a1b2c3d"
    path = _join_rel("scripts", "check_organ_wiring.py")
    original = f"Verified {sha} on {path}."
    # Case mutation on SHA and path plus partial truncation on SHA.
    compressed = f"Verified A1B2C3 on {_join_rel('Scripts', 'check_organ_wiring.py')}."

    report = score_compression_fidelity(
        original_text=original,
        compressed_text=compressed,
    )
    assert report.fidelity_ok is False
    assert set(report.missing_anchors) == {sha, path}
    assert report.anchor_recall == 0.0


def test_empty_and_expansion_edge_cases_and_json_round_trip() -> None:
    empty_report = score_compression_fidelity(original_text="", compressed_text="")
    assert empty_report.original_chars == 0
    assert empty_report.compressed_chars == 0
    assert empty_report.original_bytes == 0
    assert empty_report.compressed_bytes == 0
    assert empty_report.compression_ratio == 0.0
    assert empty_report.bytes_saved == 0
    assert empty_report.reduction_pct == 0.0
    assert empty_report.mandatory_anchor_count == 0
    assert empty_report.anchor_recall == 1.0
    assert empty_report.fidelity_ok is True

    expanded = score_compression_fidelity(
        original_text="ok",
        compressed_text="ok with additional verbose context",
    )
    assert expanded.compression_ratio > 1.0
    assert expanded.bytes_saved < 0
    assert expanded.reduction_pct < 0.0
    assert expanded.fidelity_ok is True

    serialized = json.dumps(expanded.to_dict(), allow_nan=False)
    decoded = json.loads(serialized)
    assert decoded["schema_version"] == COMPRESSION_FIDELITY_SCHEMA_VERSION
    assert decoded["fidelity_ok"] is True
    assert decoded["scored_at_utc"].endswith("+00:00")


def test_prior_art_graveyard_recall_wiring_integration() -> None:
    mod_path = _join_rel("fractalpus", "memory_cells", "prior_art_graveyard_recall.py")
    shared_sha = "d70f14c"
    invariant = "preserve every distinct failure reason"

    records = [
        {
            "issue_id": "gy-201",
            "kind": "graveyard",
            "title": "Retry worker leaked background socket handles on timeout",
            "summary": (
                f"Seen in #8902 at {shared_sha} touching {mod_path}; "
                f"invariant: {invariant}."
            ),
            "failure_reason": "fd exhaustion under burst retries",
            "updated_at_utc": "2026-01-10T08:00:00Z",
        },
        {
            "issue_id": "gy-202",
            "kind": "graveyard",
            "title": "Retry worker leaked background socket handles after timeout",
            "summary": (
                f"Seen in #8902 at {shared_sha} touching {mod_path}; "
                f"invariant: {invariant}."
            ),
            "failure_reason": "unclosed socket kept event loop alive",
            "updated_at_utc": "2026-02-15T12:30:00Z",
        },
    ]

    payload = deduplicate_recall_records(records)
    assert payload.canonical_count == 1
    assert payload.collapsed_duplicate_count == 1

    passing_report = score_deduplicated_recall_fidelity(
        records,
        payload,
        mandatory_anchors=(invariant,),
        source_id="gy-cluster",
    )
    assert passing_report.fidelity_ok is True
    assert passing_report.anchor_recall == 1.0
    assert passing_report.missing_anchors == ()

    dropped_entry = dict(payload.canonical_entries[0])
    dropped_entry["summary"] = "Retried after timeout without anchor details."
    degraded_payload = DeduplicatedRecallPayload(
        schema_version=payload.schema_version,
        input_count=payload.input_count,
        canonical_count=payload.canonical_count,
        collapsed_duplicate_count=payload.collapsed_duplicate_count,
        clusters=payload.clusters,
        canonical_entries=(dropped_entry,),
        preserved_failure_reasons=payload.preserved_failure_reasons,
        cluster_map=payload.cluster_map,
    )

    failing_report = score_deduplicated_recall_fidelity(
        records,
        degraded_payload,
        mandatory_anchors=(invariant,),
        source_id="gy-cluster-dropped",
    )
    assert failing_report.fidelity_ok is False
    assert set(failing_report.missing_anchors) == {
        "#8902",
        shared_sha,
        mod_path,
        invariant,
    }
