"""Behavioral and adversarial tests for FC-1 #8902 prior-art & graveyard recall deduplication."""

from __future__ import annotations

from datetime import datetime, timezone

from fractalpus.memory_cells import prior_art_graveyard_recall as recall_mod
from fractalpus.memory_cells.living_memory_index import (
    LivingMemoryDocument,
    LivingMemoryIndex,
)
from fractalpus.memory_cells.prior_art_graveyard_recall import (
    DEFAULT_SIMILARITY_THRESHOLD,
    RECALL_SCHEMA_VERSION,
    DeduplicatedRecallPayload,
    RecallEntry,
    deduplicate_recall_records,
    normalize_signature,
    token_similarity,
    tokenize_recall_text,
)


def test_near_duplicate_graveyard_entries_collapse_to_most_recent_and_preserve_reasons() -> None:
    records = [
        {
            "issue_id": "gy-101",
            "kind": "graveyard",
            "title": "Retry worker leaked background socket handles on timeout",
            "summary": "Async retry worker leaked socket handles when gateway timeout fired.",
            "failure_reason": "fd exhaustion under burst retries",
            "updated_at_utc": "2026-01-10T08:00:00Z",
        },
        {
            "issue_id": "gy-102",
            "kind": "graveyard",
            "title": "Retry worker leaked background socket handles after timeout",
            "summary": "Async retry worker leaked socket handles when gateway timeout hit.",
            "failure_reason": "unclosed socket kept event loop alive",
            "updated_at_utc": "2026-02-15T12:30:00Z",
        },
        {
            "issue_id": "gy-103",
            "kind": "graveyard",
            "title": "Retry worker leaked background socket handles during timeout",
            "summary": "Async retry worker leaked socket handles when gateway timeout occurred.",
            "failure_reason": "fd exhaustion under burst retries",
            "updated_at_utc": "2026-01-25T09:15:00Z",
        },
    ]

    payload = deduplicate_recall_records(records, similarity_threshold=DEFAULT_SIMILARITY_THRESHOLD)

    assert isinstance(payload, DeduplicatedRecallPayload)
    assert payload.schema_version == RECALL_SCHEMA_VERSION
    assert payload.input_count == 3
    assert payload.canonical_count == 1
    assert payload.collapsed_duplicate_count == 2
    assert payload.cluster_map == {"gy-102": ["gy-101", "gy-103"]}
    assert payload.preserved_failure_reasons == (
        "fd exhaustion under burst retries",
        "unclosed socket kept event loop alive",
    )
    assert len(payload.canonical_entries) == 1
    canonical_entry = payload.canonical_entries[0]
    assert canonical_entry["entry_id"] == "gy-102"
    assert canonical_entry["duplicate_ids"] == ["gy-101", "gy-103"]
    assert canonical_entry["preserved_failure_reasons"] == [
        "fd exhaustion under burst retries",
        "unclosed socket kept event loop alive",
    ]


def test_distinct_records_and_different_kinds_do_not_collapse() -> None:
    records = [
        {
            "entry_id": "pa-1",
            "kind": "prior_art",
            "title": "Token bucket rate limiter with retry backoff",
            "summary": "Reusable adaptive backoff strategy for HTTP 429 responses.",
            "updated_at_utc": "2026-03-01T00:00:00Z",
        },
        {
            "entry_id": "gy-1",
            "kind": "graveyard",
            "title": "Token bucket rate limiter with retry backoff",
            "summary": "Reusable adaptive backoff strategy for HTTP 429 responses.",
            "failure_reason": "jitter omitted caused thundering herd",
            "updated_at_utc": "2026-03-02T00:00:00Z",
        },
        {
            "entry_id": "pa-2",
            "kind": "prior_art",
            "title": "SQLite WAL checkpoint compaction scheduler",
            "summary": "Periodic passive checkpointing keeps read latency predictable.",
            "updated_at_utc": "2026-03-03T00:00:00Z",
        },
    ]

    payload = deduplicate_recall_records(records)

    assert payload.input_count == 3
    assert payload.canonical_count == 3
    assert payload.collapsed_duplicate_count == 0
    assert {entry["entry_id"] for entry in payload.canonical_entries} == {"pa-1", "gy-1", "pa-2"}
    assert all(dup_ids == [] for dup_ids in payload.cluster_map.values())


def test_exact_normalized_signature_clusters_across_punctuation_and_casing() -> None:
    sig_a = normalize_signature("Deadlock: Mutex-Order_Inversion! (v2)")
    sig_b = normalize_signature("deadlock mutex order inversion v2")
    assert sig_a == sig_b

    records = [
        {
            "id": "sig-old",
            "kind": "graveyard",
            "title": "Alpha worker stall",
            "summary": "First report.",
            "signature": "Deadlock: Mutex-Order_Inversion! (v2)",
            "failure_reason": "lock A acquired before lock B",
            "updated_at": "2026-01-01T00:00:00Z",
        },
        {
            "id": "sig-new",
            "kind": "graveyard",
            "title": "Completely different phrasing",
            "summary": "Second report.",
            "signature": "deadlock mutex order inversion v2",
            "failure_reason": "lock B acquired before lock A",
            "updated_at": "2026-04-01T00:00:00Z",
        },
    ]

    payload = deduplicate_recall_records(records)

    assert payload.input_count == 2
    assert payload.canonical_count == 1
    assert payload.collapsed_duplicate_count == 1
    assert payload.cluster_map == {"sig-new": ["sig-old"]}
    assert payload.preserved_failure_reasons == (
        "lock A acquired before lock B",
        "lock B acquired before lock A",
    )


def test_empty_malformed_and_missing_timestamp_handling() -> None:
    empty_payload = deduplicate_recall_records([])
    assert empty_payload.input_count == 0
    assert empty_payload.canonical_count == 0
    assert empty_payload.collapsed_duplicate_count == 0
    assert empty_payload.clusters == ()
    assert empty_payload.canonical_entries == ()
    assert empty_payload.cluster_map == {}

    records: list[object] = [
        "not-a-mapping",
        123,
        None,
        {
            "entry_id": "undated-entry",
            "kind": "graveyard",
            "title": "Cache invalidation race during hot reload",
            "summary": "Concurrent readers observed stale config snapshot.",
            "failure_reason": "missing generation counter",
            "updated_at_utc": "not-a-valid-timestamp",
        },
        {
            "entry_id": "dated-entry",
            "kind": "graveyard",
            "title": "Cache invalidation race during hot reload",
            "summary": "Concurrent readers observed stale config snapshot.",
            "failure_reason": "write barrier absent",
            "updated_at_utc": datetime(2026, 2, 1, 0, 0, tzinfo=timezone.utc).isoformat(),
        },
    ]

    payload = deduplicate_recall_records(records)  # type: ignore[arg-type]

    assert payload.input_count == 2
    assert payload.canonical_count == 1
    assert payload.collapsed_duplicate_count == 1
    assert payload.cluster_map == {"dated-entry": ["undated-entry"]}
    assert payload.preserved_failure_reasons == (
        "missing generation counter",
        "write barrier absent",
    )


def test_living_memory_index_query_deduplicated_integration() -> None:
    index = LivingMemoryIndex()
    index.add_document(
        LivingMemoryDocument(
            issue_id="5001",
            title="Subprocess pipe buffer deadlock on large stdout output",
            body="Worker hung forever because stdout pipe filled before wait returned.",
            updated_at_utc="2026-01-12T00:00:00Z",
            metadata={
                "kind": "graveyard",
                "failure_reason": "stdout buffer deadlock",
            },
        )
    )
    index.add_document(
        LivingMemoryDocument(
            issue_id="5002",
            title="Subprocess pipe buffer deadlock on large stdout payload",
            body="Worker hung forever because stdout pipe filled before wait completed.",
            updated_at_utc="2026-03-18T00:00:00Z",
            metadata={
                "kind": "graveyard",
                "failure_reason": "missing communicate drain",
            },
        )
    )
    index.add_document(
        LivingMemoryDocument(
            issue_id="5003",
            title="Deterministic JSON canonical serializer helper",
            body="Sorted keys and compact separators produce stable hashes.",
            updated_at_utc="2026-03-20T00:00:00Z",
            metadata={
                "kind": "prior_art",
            },
        )
    )

    payload = index.query_deduplicated("subprocess pipe buffer deadlock stdout", top_k=10)

    assert isinstance(payload, DeduplicatedRecallPayload)
    assert payload.input_count == 2
    assert payload.canonical_count == 1
    assert payload.collapsed_duplicate_count == 1
    assert payload.cluster_map == {"5002": ["5001"]}
    assert payload.preserved_failure_reasons == (
        "missing communicate drain",
        "stdout buffer deadlock",
    )


def test_public_helpers_and_direct_module_import() -> None:
    tokens_a = tokenize_recall_text("Retry worker socket timeout!")
    tokens_b = tokenize_recall_text("Retry worker socket timeout handler")
    sim = token_similarity(tokens_a, tokens_b)
    assert 0.0 < sim <= 1.0
    assert recall_mod.RECALL_SCHEMA_VERSION == RECALL_SCHEMA_VERSION
    assert hasattr(RecallEntry, "to_dict")
