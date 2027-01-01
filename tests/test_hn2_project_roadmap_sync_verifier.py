"""Behavioral tests for HN-2 Project Roadmap Sync & Snapshot Parity Verifier."""

from __future__ import annotations

import pytest

from fractalpus.board_cells.project_roadmap import verify_roadmap_sync_snapshot
from fractalpus.board_cells.project_roadmap_sync_verifier import (
    RoadmapSyncVerificationResult,
    StatusDrift,
    canonicalize_roadmap_items,
    compute_roadmap_digest,
    verify_project_roadmap_sync,
    verify_snapshot_digest,
)


def _sample_source() -> dict[str, object]:
    return {
        "items": [
            {"id": "101", "title": "Auth overhaul", "status": "In-Progress"},
            {"id": "102", "title": "Billing audit", "labels": [{"name": "status:todo"}]},
            {"id": "103", "title": "Metrics cleanup", "state": "CLOSED"},
        ]
    }


def _sample_synced() -> dict[str, object]:
    return {
        "items": [
            {"id": "103", "title": "Metrics cleanup", "status": "closed"},
            {"id": "101", "title": "Auth overhaul", "labels": ["status:in-progress"]},
            {"id": "102", "title": "Billing audit", "status": "TODO"},
        ]
    }


def test_clean_sync_and_matching_sha384_digest() -> None:
    src = _sample_source()
    syn = _sample_synced()
    digest = compute_roadmap_digest(src)

    assert digest.startswith("sha384:")
    assert len(digest) == len("sha384:") + 96

    result = verify_project_roadmap_sync(src, syn, expected_digest=digest)
    assert isinstance(result, RoadmapSyncVerificationResult)
    assert result.ok is True
    assert result.digest_match is True
    assert result.source_digest == result.synced_digest == digest
    assert result.dropped_items == ()
    assert result.extra_items == ()
    assert result.status_drifts == ()
    assert result.source_count == 3
    assert result.synced_count == 3
    assert result.issues == ()

    as_dict = result.to_dict()
    assert as_dict["ok"] is True
    assert as_dict["source_digest"] == digest


def test_ordering_invariance_and_raw_hex_expected_digest() -> None:
    src = _sample_source()
    syn = _sample_synced()
    raw_hex = compute_roadmap_digest(src).removeprefix("sha384:")

    assert canonicalize_roadmap_items(src) == canonicalize_roadmap_items(syn)
    assert verify_snapshot_digest(syn, raw_hex) is True

    result = verify_project_roadmap_sync(src, syn, expected_digest=raw_hex)
    assert result.ok is True
    assert result.expected_digest == f"sha384:{raw_hex}"
    assert result.digest_match is True


def test_detects_dropped_items() -> None:
    src = _sample_source()
    syn = {"items": [{"id": "101", "title": "Auth overhaul", "status": "in-progress"}]}

    result = verify_project_roadmap_sync(src, syn)
    assert result.ok is False
    assert result.dropped_items == ("102", "103")
    assert result.extra_items == ()
    assert result.digest_match is False


def test_detects_extra_unexpected_items() -> None:
    src = _sample_source()
    syn = _sample_synced()
    assert isinstance(syn["items"], list)
    syn["items"].append({"id": "999", "title": "Ghost item", "status": "open"})

    result = verify_project_roadmap_sync(src, syn)
    assert result.ok is False
    assert result.extra_items == ("999",)
    assert result.dropped_items == ()
    assert result.digest_match is False


def test_detects_status_drift() -> None:
    src = _sample_source()
    syn = _sample_synced()
    assert isinstance(syn["items"], list)
    syn["items"][2] = {"id": "102", "title": "Billing audit", "status": "done"}

    result = verify_project_roadmap_sync(src, syn)
    assert result.ok is False
    assert len(result.status_drifts) == 1
    drift = result.status_drifts[0]
    assert isinstance(drift, StatusDrift)
    assert drift.item_id == "102"
    assert drift.source_status == "todo"
    assert drift.synced_status == "done"
    assert drift.to_dict()["item_id"] == "102"


def test_expected_digest_mismatch() -> None:
    src = _sample_source()
    syn = _sample_synced()
    wrong_digest = "sha384:" + ("0" * 96)

    result = verify_project_roadmap_sync(src, syn, expected_digest=wrong_digest)
    assert result.ok is False
    assert result.digest_match is False
    assert any("expected_digest mismatch" in issue for issue in result.issues)


@pytest.mark.parametrize("field_name", ["digest_sha384", "sha384", "digest"])
def test_embedded_digest_mismatch_on_synced_snapshot(field_name: str) -> None:
    src = _sample_source()
    syn = _sample_synced()
    syn[field_name] = "sha384:" + ("f" * 96)

    result = verify_project_roadmap_sync(src, syn)
    assert result.ok is False
    assert result.digest_match is False
    assert any("Embedded digest mismatch" in issue for issue in result.issues)


def test_empty_snapshots_and_verify_snapshot_digest() -> None:
    empty_a: dict[str, list[dict[str, str]]] = {"items": []}
    empty_b: list[dict[str, str]] = []
    digest = compute_roadmap_digest(empty_a)

    assert verify_snapshot_digest(empty_b, digest) is True
    assert verify_snapshot_digest(empty_b, "not-a-digest") is False

    result = verify_project_roadmap_sync(empty_a, empty_b, expected_digest=digest)
    assert result.ok is True
    assert result.source_count == 0
    assert result.synced_count == 0


def test_duplicate_item_ids_and_malformed_containers_fail_closed() -> None:
    dup_src = {
        "items": [
            {"id": "10", "title": "First", "status": "open"},
            {"id": "10", "title": "Second", "status": "open"},
        ]
    }
    res_dup = verify_project_roadmap_sync(dup_src, {"items": [{"id": "10", "status": "open"}]})
    assert res_dup.ok is False
    assert any("duplicate item_id" in issue for issue in res_dup.issues)

    res_bad_container = verify_project_roadmap_sync({"unexpected": []}, {"items": []})
    assert res_bad_container.ok is False
    assert any("Malformed snapshot mapping" in issue for issue in res_bad_container.issues)

    res_bad_entry = verify_project_roadmap_sync({"items": ["not-a-dict"]}, {"items": []})
    assert res_bad_entry.ok is False
    assert any("malformed entry" in issue for issue in res_bad_entry.issues)


def test_verify_roadmap_sync_snapshot_delegation_helper() -> None:
    src = _sample_source()
    syn = _sample_synced()
    digest = compute_roadmap_digest(src)

    payload = verify_roadmap_sync_snapshot(src, syn, expected_digest=digest)
    assert isinstance(payload, dict)
    assert payload["ok"] is True
    assert payload["digest_match"] is True
    assert payload["source_digest"] == digest
    assert payload["synced_digest"] == digest
