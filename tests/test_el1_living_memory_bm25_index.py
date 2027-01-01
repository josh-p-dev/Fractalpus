"""Behavioral, persistence, integration, and performance tests for EL-1 #8773."""

from __future__ import annotations

import json
import math
import statistics
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus.memory.role_task_context_router import (
    query_living_memory_index,
    route_role_task_context,
)
from fractalpus.memory_cells.living_memory_index import (
    DEFAULT_B,
    DEFAULT_EPIC_BOOST,
    DEFAULT_GLOB_BOOST,
    DEFAULT_HALF_LIFE_DAYS,
    DEFAULT_K1,
    DEFAULT_RECENCY_WEIGHT,
    DEFAULT_ROLE_BOOST,
    INDEX_SCHEMA_VERSION,
    LivingMemoryDocument,
    LivingMemoryIndex,
    tokenize,
)

_FIXED_NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def test_bm25_term_frequency_saturation() -> None:
    index = LivingMemoryIndex(k1=1.5, b=0.75, recency_weight=0.0)
    index.index_issue("1", "Single", "quorum alpha beta gamma delta")
    index.index_issue("2", "Double", "quorum quorum alpha beta gamma")
    index.index_issue("3", "Twenty", " ".join(["quorum"] * 20) + " alpha beta")

    hits = index.query("quorum", top_k=3, now_utc=_FIXED_NOW)
    assert [hit.issue_id for hit in hits] == ["3", "2", "1"]

    by_id = {hit.issue_id: hit.bm25_score for hit in hits}
    gain_1_to_2 = by_id["2"] - by_id["1"]
    gain_2_to_20 = by_id["3"] - by_id["2"]
    assert gain_1_to_2 > 0.0
    assert gain_2_to_20 > 0.0
    # Sublinear TF saturation: going from 1->2 adds more per extra occurrence than 2->20.
    assert (gain_2_to_20 / 18.0) < gain_1_to_2
    assert by_id["3"] < by_id["1"] * 3.0


def test_bm25_idf_rare_term_beats_common_term() -> None:
    index = LivingMemoryIndex(recency_weight=0.0)
    for i in range(1, 19):
        index.index_issue(str(i), f"Common doc {i}", "pipeline scheduler retry common")
    index.index_issue("19", "Common only", "pipeline scheduler retry common")
    index.index_issue("20", "Rare only", "pipeline scheduler retry deadletter")

    hits = index.query("common deadletter", top_k=20, now_utc=_FIXED_NOW)
    assert hits[0].issue_id == "20"
    assert hits[0].bm25_score > hits[1].bm25_score


def test_bm25_length_normalization_prefers_concise_match() -> None:
    index = LivingMemoryIndex(b=0.75, recency_weight=0.0)
    index.index_issue("concise", "Cache lock", "atomic lease renewal invariant")
    bloated_filler = " ".join(f"filler{i}" for i in range(120))
    index.index_issue(
        "bloated",
        "Cache lock bloated",
        f"atomic lease renewal invariant {bloated_filler}",
    )

    hits = index.query("atomic lease renewal", top_k=2, now_utc=_FIXED_NOW)
    assert [hit.issue_id for hit in hits] == ["concise", "bloated"]
    assert hits[0].bm25_score > hits[1].bm25_score


def test_metadata_boosts_role_epic_globs_and_recency_decay() -> None:
    index = LivingMemoryIndex(
        role_boost=2.0,
        epic_boost=1.5,
        glob_boost=1.0,
        recency_weight=1.0,
        half_life_days=30.0,
    )
    ts_now = _FIXED_NOW.isoformat()
    ts_old = (_FIXED_NOW - timedelta(days=90)).isoformat()

    index.index_issue(
        "baseline",
        "Worker retry policy",
        "handle transient timeout backoff",
        role_id="verifier",
        epic_id="100",
        owned_globs=["docs/notes.md"],
        updated_at_utc=ts_old,
    )
    index.index_issue(
        "role-hit",
        "Worker retry policy",
        "handle transient timeout backoff",
        role_id="builder",
        epic_id="100",
        owned_globs=["docs/notes.md"],
        updated_at_utc=ts_old,
    )
    index.index_issue(
        "epic-hit",
        "Worker retry policy",
        "handle transient timeout backoff",
        role_id="verifier",
        epic_id="8773",
        owned_globs=["docs/notes.md"],
        updated_at_utc=ts_old,
    )
    index.index_issue(
        "glob-hit",
        "Worker retry policy",
        "handle transient timeout backoff",
        role_id="verifier",
        epic_id="100",
        owned_globs=["fractalpus/memory_cells/*.py", "tests/test_memory*.py"],
        updated_at_utc=ts_old,
    )
    index.index_issue(
        "fresh-hit",
        "Worker retry policy",
        "handle transient timeout backoff",
        role_id="verifier",
        epic_id="100",
        owned_globs=["docs/notes.md"],
        updated_at_utc=ts_now,
    )
    index.index_issue(
        "all-boosts",
        "Worker retry policy",
        "handle transient timeout backoff",
        role_id="builder",
        epic_id="8773",
        owned_globs=["fractalpus/memory_cells/living_memory_index.py"],
        updated_at_utc=ts_now,
    )

    hits = index.query(
        "worker retry timeout",
        top_k=10,
        role_id="builder",
        epic_id="8773",
        owned_globs=["fractalpus/memory_cells/*.py", "tests/test_memory_index.py"],
        now_utc=_FIXED_NOW,
    )
    by_id = {hit.issue_id: hit for hit in hits}
    assert hits[0].issue_id == "all-boosts"
    assert by_id["role-hit"].metadata_boost > by_id["baseline"].metadata_boost
    assert by_id["epic-hit"].metadata_boost > by_id["baseline"].metadata_boost
    assert by_id["glob-hit"].metadata_boost > by_id["baseline"].metadata_boost
    assert by_id["fresh-hit"].metadata_boost > by_id["baseline"].metadata_boost

    # Check exact exponential decay gap between 0 days and 90 days (3 half-lives -> 1/8).
    recency_delta = by_id["fresh-hit"].metadata_boost - by_id["baseline"].metadata_boost
    assert math.isclose(recency_delta, 1.0 - 0.125, rel_tol=1e-6, abs_tol=1e-6)


def test_missing_and_invalid_timestamps_do_not_crash() -> None:
    index = LivingMemoryIndex(recency_weight=1.0, half_life_days=30.0)
    index.index_issue("valid-fresh", "Sync loop", "atomic write guard", updated_at_utc=_FIXED_NOW)
    index.index_issue("missing-ts", "Sync loop", "atomic write guard", updated_at_utc="")
    index.index_issue("bad-ts", "Sync loop", "atomic write guard", updated_at_utc="not-a-timestamp")
    index.index_issue("nan-ts", "Sync loop", "atomic write guard", updated_at_utc="nan")

    hits = index.query("atomic write guard", top_k=4, now_utc=_FIXED_NOW)
    assert len(hits) == 4
    assert hits[0].issue_id == "valid-fresh"
    by_id = {hit.issue_id: hit for hit in hits}
    assert by_id["valid-fresh"].metadata_boost == pytest.approx(1.0)
    assert by_id["missing-ts"].metadata_boost == pytest.approx(0.0)
    assert by_id["bad-ts"].metadata_boost == pytest.approx(0.0)
    assert by_id["nan-ts"].metadata_boost == pytest.approx(0.0)


def test_exact_issue_id_ranking_first_over_keyword_distractors() -> None:
    index = LivingMemoryIndex(role_boost=5.0, epic_boost=5.0, recency_weight=1.0)
    index.index_issue(
        "4242",
        "Sparse target record",
        "minimal note",
        role_id="verifier",
        updated_at_utc=(_FIXED_NOW - timedelta(days=365)).isoformat(),
    )
    for i in range(1, 6):
        index.index_issue(
            f"900{i}",
            "BM25 compaction router cache index",
            " ".join(["bm25", "compaction", "router", "cache", "index"] * 6),
            role_id="builder",
            epic_id="8773",
            updated_at_utc=_FIXED_NOW.isoformat(),
        )

    for query_kwargs in (
        {"query_text": "#4242 bm25 compaction router"},
        {"query_text": "4242 bm25 compaction router"},
        {"query_text": "bm25 compaction router", "issue_id": "4242"},
    ):
        hits = index.query(
            top_k=5,
            role_id="builder",
            epic_id="8773",
            now_utc=_FIXED_NOW,
            **query_kwargs,
        )
        assert hits[0].issue_id == "4242"
        assert hits[0].exact_issue_match is True
        assert all(not h.exact_issue_match for h in hits[1:])


def test_role_scoped_filtering_strict_and_non_strict() -> None:
    index = LivingMemoryIndex(role_boost=2.5, recency_weight=0.0)
    index.index_issue("r-builder", "Gate check", "strict scoping invariant", role_id="builder")
    index.index_issue("r-verifier", "Gate check", "strict scoping invariant", role_id="verifier")
    index.index_issue("r-star", "Gate check", "strict scoping invariant", role_id="*")
    index.index_issue("r-all", "Gate check", "strict scoping invariant", role_id="all")
    index.index_issue("r-any", "Gate check", "strict scoping invariant", role_id="any")
    index.index_issue("r-empty", "Gate check", "strict scoping invariant")

    strict_hits = index.query(
        "strict scoping invariant",
        top_k=10,
        role_id="builder",
        strict_role=True,
        now_utc=_FIXED_NOW,
    )
    strict_ids = {hit.issue_id for hit in strict_hits}
    assert strict_ids == {"r-builder", "r-star", "r-all", "r-any", "r-empty"}
    assert "r-verifier" not in strict_ids
    assert strict_hits[0].issue_id == "r-builder"

    loose_hits = index.query(
        "strict scoping invariant",
        top_k=10,
        role_id="builder",
        strict_role=False,
        now_utc=_FIXED_NOW,
    )
    loose_ids = {hit.issue_id for hit in loose_hits}
    assert "r-verifier" in loose_ids
    assert loose_hits[0].issue_id == "r-builder"
    assert loose_hits[0].metadata_boost > next(h for h in loose_hits if h.issue_id == "r-verifier").metadata_boost


def test_crud_replacement_remove_and_clear() -> None:
    index = LivingMemoryIndex(recency_weight=0.0)
    assert len(index) == 0

    doc = LivingMemoryDocument(
        issue_id="101",
        title="Initial title",
        body="obsoletealpha uniqueoldtoken",
        roles=("builder",),
        epic_id="10",
        owned_globs=("fractalpus/a.py",),
    )
    index.add_document(doc)
    assert len(index) == 1

    added = index.add_documents(
        [
            {"issue_id": "102", "title": "Second", "body": "sharedtoken beta"},
            {"issue_id": "103", "title": "Third", "body": "sharedtoken gamma"},
        ]
    )
    assert added == 2
    assert len(index) == 3

    index.index_issue("104", "Fourth", "sharedtoken delta", role_id="verifier")
    assert len(index) == 4

    # Replace existing issue_id=101: old terms must no longer match.
    index.index_issue("101", "Updated title", "freshtoken replacement", role_id="builder")
    assert len(index) == 4
    assert index.query("obsoletealpha", top_k=5, now_utc=_FIXED_NOW) == []
    assert index.query("uniqueoldtoken", top_k=5, now_utc=_FIXED_NOW) == []
    new_hits = index.query("freshtoken", top_k=5, now_utc=_FIXED_NOW)
    assert [h.issue_id for h in new_hits] == ["101"]

    # Remove existing and non-existing documents.
    assert index.remove_document("102") is True
    assert index.remove_document("does-not-exist") is False
    assert len(index) == 3
    assert index.query("beta", top_k=5, now_utc=_FIXED_NOW) == []

    # Clear resets index completely.
    index.clear()
    assert len(index) == 0
    assert index.avgdl == 0.0
    assert index.query("sharedtoken", top_k=5, now_utc=_FIXED_NOW) == []


def test_atomic_persistence_round_trip(tmp_path: Path) -> None:
    index = LivingMemoryIndex(
        k1=DEFAULT_K1 + 0.25,
        b=DEFAULT_B - 0.1,
        role_boost=DEFAULT_ROLE_BOOST + 0.5,
        epic_boost=DEFAULT_EPIC_BOOST + 0.25,
        glob_boost=DEFAULT_GLOB_BOOST + 0.5,
        recency_weight=DEFAULT_RECENCY_WEIGHT + 0.2,
        half_life_days=DEFAULT_HALF_LIFE_DAYS + 15.0,
    )
    index.index_issue(
        "501",
        "Atomic index write",
        "persist postings and metadata cleanly",
        role_id="builder",
        epic_id="8773",
        owned_globs=["fractalpus/memory_cells/living_memory_index.py"],
        updated_at_utc=_FIXED_NOW,
        metadata={"source": "unit-test", "tier": "el-1"},
    )
    index.index_issue(
        "502",
        "Fallback compaction",
        "section boundary compaction with role filters",
        role_id="verifier",
        epic_id="8576",
        owned_globs=["fractalpus/memory/role_task_context_router.py"],
        updated_at_utc=_FIXED_NOW - timedelta(days=10),
        metadata={"source": "unit-test", "tier": "do-1"},
    )
    index.index_issue(
        "503",
        "Hybrid BM25 query",
        "combine bm25 metadata boosts and recency decay",
        roles=["builder", "architect"],
        epic_id="8773",
        owned_globs=["fractalpus/memory/*.py"],
        updated_at_utc=_FIXED_NOW - timedelta(days=2),
    )

    target = tmp_path / "living_memory_index.json"
    saved_path = index.save(target)
    assert saved_path == target
    assert target.exists()

    # Verify zero leftover .tmp files in tmp_path.
    leftover_tmp = [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftover_tmp == []

    # Verify persisted schema_version and params in JSON payload.
    raw = json.loads(target.read_text(encoding="utf-8"))
    assert raw["schema_version"] == INDEX_SCHEMA_VERSION
    assert raw["k1"] == pytest.approx(index.k1)
    assert raw["b"] == pytest.approx(index.b)
    assert raw["role_boost"] == pytest.approx(index.role_boost)
    assert raw["epic_boost"] == pytest.approx(index.epic_boost)
    assert raw["glob_boost"] == pytest.approx(index.glob_boost)
    assert raw["recency_weight"] == pytest.approx(index.recency_weight)
    assert raw["half_life_days"] == pytest.approx(index.half_life_days)

    loaded = LivingMemoryIndex.load(target)
    assert len(loaded) == len(index)
    assert loaded.k1 == pytest.approx(index.k1)
    assert loaded.b == pytest.approx(index.b)
    assert loaded.role_boost == pytest.approx(index.role_boost)
    assert loaded.epic_boost == pytest.approx(index.epic_boost)
    assert loaded.glob_boost == pytest.approx(index.glob_boost)
    assert loaded.recency_weight == pytest.approx(index.recency_weight)
    assert loaded.half_life_days == pytest.approx(index.half_life_days)

    before_hits = index.query(
        "atomic bm25 metadata compaction",
        top_k=10,
        role_id="builder",
        epic_id="8773",
        owned_globs=["fractalpus/memory_cells/*.py"],
        now_utc=_FIXED_NOW,
    )
    after_hits = loaded.query(
        "atomic bm25 metadata compaction",
        top_k=10,
        role_id="builder",
        epic_id="8773",
        owned_globs=["fractalpus/memory_cells/*.py"],
        now_utc=_FIXED_NOW,
    )

    assert [h.issue_id for h in after_hits] == [h.issue_id for h in before_hits]
    for before, after in zip(before_hits, after_hits, strict=True):
        assert after.score == pytest.approx(before.score, abs=1e-9)
        assert after.bm25_score == pytest.approx(before.bm25_score, abs=1e-9)
        assert after.metadata_boost == pytest.approx(before.metadata_boost, abs=1e-9)
        assert after.exact_issue_match == before.exact_issue_match
        assert after.roles == before.roles
        assert after.epic_id == before.epic_id
        assert after.owned_globs == before.owned_globs
        assert after.updated_at_utc == before.updated_at_utc
        assert after.metadata == before.metadata


def test_performance_10k_issues_median_and_p95_under_25ms() -> None:
    index = LivingMemoryIndex()
    roles = ("builder", "verifier", "architect", "scout", "chief_of_staff", "*")
    epics = ("8001", "8576", "8773", "9002", "9100")
    globs = (
        "fractalpus/memory/*.py",
        "fractalpus/memory_cells/*.py",
        "fractalpus/bus/*.py",
        "tests/test_memory*.py",
        "scripts/*.py",
    )
    vocab = [f"term_{i:03d}" for i in range(400)]

    docs: list[LivingMemoryDocument] = []
    for i in range(10_000):
        base = (i * 7) % len(vocab)
        body_terms = [vocab[(base + j * 13) % len(vocab)] for j in range(12)]
        title_terms = [vocab[(base + j * 29) % len(vocab)] for j in range(3)]
        ts = (_FIXED_NOW - timedelta(days=(i % 180))).isoformat()
        docs.append(
            LivingMemoryDocument(
                issue_id=str(10_000 + i),
                title=f"Issue {' '.join(title_terms)}",
                body=" ".join(body_terms),
                roles=(roles[i % len(roles)],),
                epic_id=epics[i % len(epics)],
                owned_globs=(globs[i % len(globs)],),
                updated_at_utc=ts,
            )
        )
    index.add_documents(docs)
    assert len(index) == len(docs)

    queries = [
        (f"{vocab[(q * 11) % len(vocab)]} {vocab[(q * 17) % len(vocab)]}", roles[q % 5], epics[q % 5], (globs[q % 5],))
        for q in range(40)
    ]

    # Warm-up query to avoid first-call cold effects.
    warmup = index.query("term_001 term_014", top_k=10, role_id="builder", now_utc=_FIXED_NOW)
    assert len(warmup) <= 10

    latencies_ms: list[float] = []
    for q_text, role, epic, q_globs in queries:
        t0 = time.perf_counter()
        hits = index.query(
            q_text,
            top_k=10,
            role_id=role,
            strict_role=False,
            epic_id=epic,
            owned_globs=q_globs,
            now_utc=_FIXED_NOW,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(elapsed_ms)
        assert len(hits) <= 10

    sorted_lat = sorted(latencies_ms)
    median_ms = statistics.median(sorted_lat)
    p95_idx = min(len(sorted_lat) - 1, math.ceil(0.95 * len(sorted_lat)) - 1)
    p95_ms = sorted_lat[p95_idx]

    assert median_ms < 25.0, f"median query latency too high: {median_ms:.3f} ms"
    assert p95_ms < 25.0, f"p95 query latency too high: {p95_ms:.3f} ms"


def test_router_integration_query_and_route_with_index() -> None:
    sections = [
        {
            "issue_id": "101",
            "heading": "Unrelated Builder Note",
            "body": "General formatting guidelines for markdown documentation.",
            "role_id": "builder",
            "epic_id": "100",
        },
        {
            "issue_id": "8773",
            "heading": "BM25 Index Contract",
            "body": "Vectorless BM25 metadata hybrid index with atomic JSON persistence.",
            "role_id": "builder",
            "epic_id": "8773",
            "owned_globs": ["fractalpus/memory_cells/living_memory_index.py"],
            "updated_at_utc": _FIXED_NOW.isoformat(),
        },
        {
            "issue_id": "999",
            "heading": "Verifier Exclusive BM25 Note",
            "body": "Vectorless BM25 metadata hybrid index verifier-only checklist.",
            "role_id": "verifier",
            "epic_id": "8773",
            "updated_at_utc": _FIXED_NOW.isoformat(),
        },
    ]

    hits = query_living_memory_index(
        "vectorless bm25 atomic",
        living_issue_sections=sections,
        top_k=5,
        role_id="builder",
        strict_role=True,
        epic_id="8773",
        owned_globs=["fractalpus/memory_cells/*.py"],
        now_utc=_FIXED_NOW,
    )
    assert [hit.issue_id for hit in hits] == ["8773"]

    routed = route_role_task_context(
        sections,
        [],
        role_id="builder",
        owned_globs=["fractalpus/memory_cells/*.py"],
        max_chars=240,
        now_utc=_FIXED_NOW,
        index_query="vectorless bm25 atomic",
        epic_id="8773",
    )
    assert routed.char_count <= 240
    assert routed.excluded_role_count == 1
    assert routed.kept_sections[0] == "BM25 Index Contract"
    assert "Verifier Exclusive BM25 Note" not in routed.text


def test_tokenize_preserves_issue_ids_underscores_and_hyphens() -> None:
    tokens = tokenize("Fix #8773 in living_memory-index v1")
    assert "8773" in tokens
    assert "living_memory-index" in tokens
    assert "fix" in tokens
    assert "v1" in tokens
