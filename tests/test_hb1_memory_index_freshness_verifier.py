"""Unit and integration tests for HB-1 (#9235) memory index freshness verifier."""

from __future__ import annotations

from pathlib import Path

from fractalpus.memory_cells.living_memory_index import (
    LivingMemoryDocument,
    LivingMemoryIndex,
)
from fractalpus.memory_cells.memory_index_freshness_verifier import (
    DIGEST_ALGORITHM,
    compute_record_sha384,
    verify_memory_index_freshness,
)


def _sample_docs() -> list[LivingMemoryDocument]:
    return [
        LivingMemoryDocument(
            issue_id="101",
            title="Alpha memory record",
            body="Initial body content for alpha.",
            roles=("builder",),
            epic_id="9000",
            owned_globs=("fractalpus/memory_cells/*",),
            updated_at_utc="2027-01-01T00:00:00+00:00",
        ),
        LivingMemoryDocument(
            issue_id="102",
            title="Beta memory record",
            body="Initial body content for beta.",
            roles=("verifier",),
            epic_id="9000",
            owned_globs=("tests/*",),
            updated_at_utc="2027-01-01T01:00:00+00:00",
        ),
    ]


def test_synchronized_index_passes() -> None:
    docs = _sample_docs()
    digest_map = {doc.issue_id: compute_record_sha384(doc) for doc in docs}
    receipt = verify_memory_index_freshness(
        digest_map,
        docs,
        checked_at="2027-01-01T12:00:00+00:00",
    )

    assert receipt.fresh is True
    assert receipt.checked_count == 2
    assert receipt.stale_ids == ()
    assert receipt.orphan_ids == ()
    assert receipt.missing_ids == ()
    assert receipt.checked_at == "2027-01-01T12:00:00+00:00"
    assert receipt.digest_algorithm == DIGEST_ALGORITHM
    assert receipt.to_dict()["fresh"] is True


def test_mutated_source_record_same_count_reports_stale_ids() -> None:
    indexed = _sample_docs()
    live = [
        LivingMemoryDocument(
            issue_id="101",
            title="Alpha memory record",
            body="MUTATED body content for alpha.",
            roles=("builder",),
            epic_id="9000",
            owned_globs=("fractalpus/memory_cells/*",),
            updated_at_utc="2027-01-01T00:00:00+00:00",
        ),
        indexed[1],
    ]

    receipt = verify_memory_index_freshness(indexed, live)

    assert receipt.fresh is False
    assert receipt.checked_count == 2
    assert receipt.stale_ids == ("101",)
    assert receipt.orphan_ids == ()
    assert receipt.missing_ids == ()


def test_deleted_source_record_reports_orphan_ids() -> None:
    indexed = _sample_docs()
    live = [indexed[0]]

    receipt = verify_memory_index_freshness(indexed, live)

    assert receipt.fresh is False
    assert receipt.checked_count == 2
    assert receipt.stale_ids == ()
    assert receipt.orphan_ids == ("102",)
    assert receipt.missing_ids == ()


def test_new_live_record_missing_from_index_reports_missing_ids() -> None:
    docs = _sample_docs()
    indexed = [docs[0]]
    live = docs

    receipt = verify_memory_index_freshness(indexed, live)

    assert receipt.fresh is False
    assert receipt.checked_count == 2
    assert receipt.stale_ids == ()
    assert receipt.orphan_ids == ()
    assert receipt.missing_ids == ("102",)


def test_living_memory_index_verify_freshness_save_load_roundtrip(tmp_path: Path) -> None:
    docs = _sample_docs()
    index = LivingMemoryIndex()
    index.add_documents(docs)

    saved_path = tmp_path / "living_memory_index.json"
    index.save(saved_path)
    reloaded = LivingMemoryIndex.load(saved_path)

    digests = reloaded.record_digests()
    assert set(digests.keys()) == {"101", "102"}
    assert all(len(d) == 96 for d in digests.values())

    fresh_receipt = reloaded.verify_freshness(
        docs,
        checked_at="2027-01-01T15:00:00+00:00",
    )
    assert fresh_receipt.fresh is True
    assert fresh_receipt.stale_ids == ()
    assert fresh_receipt.orphan_ids == ()
    assert fresh_receipt.missing_ids == ()

    # Drift with mixed stale + orphan + missing
    mutated_101 = LivingMemoryDocument(
        issue_id="#101",
        title="Alpha memory record",
        body="Edited body.",
        roles=("builder",),
        epic_id="9000",
        owned_globs=("fractalpus/memory_cells/*",),
        updated_at_utc="2027-01-01T00:00:00+00:00",
    )
    new_103 = LivingMemoryDocument(
        issue_id="103",
        title="Gamma memory record",
        body="Brand new record.",
    )
    drift_receipt = reloaded.verify_freshness([mutated_101, new_103])
    assert drift_receipt.fresh is False
    assert drift_receipt.stale_ids == ("101",)
    assert drift_receipt.orphan_ids == ("102",)
    assert drift_receipt.missing_ids == ("103",)
