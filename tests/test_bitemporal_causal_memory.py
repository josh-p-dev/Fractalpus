"""Behavioral tests for bi-temporal causal memory and autophagy compaction."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.rsi.causal_memory import (
    AutophagyCompactionReport,
    BiTemporalCausalGraph,
    CausalNode,
    DEFAULT_TTL_DAYS,
    SCHEMA_VERSION,
    VALID_NODE_KINDS,
    format_utc,
    load_causal_graph,
    parse_utc,
    query_active_scars,
)


def _make_scar(
    node_id: str,
    *,
    claim: str = "Lock ordering race in worker pool",
    file_scope: tuple[str, ...] = ("fractalpus/workers/pool.py",),
    valid_from_utc: str = "2026-01-01T00:00:00Z",
    recorded_utc: str = "2026-01-01T00:05:00Z",
    ttl_days: int = DEFAULT_TTL_DAYS,
    causal_parent_ids: tuple[str, ...] = (),
    receipt_sha256: str = "a" * 64,
) -> CausalNode:
    return CausalNode(
        node_id=node_id,
        kind="scar",
        claim=claim,
        file_scope=file_scope,
        valid_from_utc=valid_from_utc,
        valid_until_utc=None,
        recorded_utc=recorded_utc,
        supersedes_id=None,
        proven_on_commit=None,
        ttl_days=ttl_days,
        recurrence_count=1,
        causal_parent_ids=causal_parent_ids,
        receipt_sha256=receipt_sha256,
    )


def test_bitemporal_time_travel_pre_and_post_cure(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    graph = BiTemporalCausalGraph(ops_dir)

    scar = _make_scar(
        "scar-race-1",
        valid_from_utc="2026-01-01T00:00:00Z",
        recorded_utc="2026-01-01T00:05:00Z",
        ttl_days=30,
    )
    graph.record_node(scar)

    cure = graph.supersede_claim(
        "scar-race-1",
        cure_claim="Enforce single lock acquisition order in pool.py",
        proven_on_commit="abc123def456",
        receipt_sha256="b" * 64,
        valid_from_utc="2026-01-05T00:00:00Z",
        recorded_utc="2026-01-06T00:00:00Z",
    )

    assert cure.kind == "cure"
    assert cure.supersedes_id == "scar-race-1"
    assert cure.proven_on_commit == "abc123def456"
    assert "scar-race-1" in cure.causal_parent_ids

    # Pre-cure recording time: even at valid time after cure took effect,
    # the system did not yet know about the cure on 2026-01-05T12:00:00Z.
    pre_record_ids = [
        n.node_id
        for n in graph.query(
            as_of_valid="2026-01-05T12:00:00Z",
            as_of_recorded="2026-01-05T12:00:00Z",
        )
    ]
    assert "scar-race-1" in pre_record_ids
    assert cure.node_id not in pre_record_ids
    assert not graph.is_superseded(
        "scar-race-1",
        as_of_valid="2026-01-05T12:00:00Z",
        as_of_recorded="2026-01-05T12:00:00Z",
    )

    # Post-cure recording time, but valid time BEFORE cure took effect:
    # the historical scar was still valid on 2026-01-03.
    pre_valid_ids = [
        n.node_id
        for n in graph.query(
            as_of_valid="2026-01-03T00:00:00Z",
            as_of_recorded="2026-01-07T00:00:00Z",
        )
    ]
    assert "scar-race-1" in pre_valid_ids
    assert cure.node_id not in pre_valid_ids

    # Post-cure recording time AND post-cure valid time:
    # scar is hidden and cure is active.
    post_cure_ids = [
        n.node_id
        for n in graph.query(
            as_of_valid="2026-01-07T00:00:00Z",
            as_of_recorded="2026-01-07T00:00:00Z",
        )
    ]
    assert "scar-race-1" not in post_cure_ids
    assert cure.node_id in post_cure_ids
    assert graph.is_superseded(
        "scar-race-1",
        as_of_valid="2026-01-07T00:00:00Z",
        as_of_recorded="2026-01-07T00:00:00Z",
    )

    # Reload from disk and verify supersession survives reload.
    reloaded = load_causal_graph(ops_dir)
    assert reloaded.is_superseded(
        "scar-race-1",
        as_of_valid="2026-01-07T00:00:00Z",
        as_of_recorded="2026-01-07T00:00:00Z",
    )
    assert "scar-race-1" not in [
        n.node_id
        for n in reloaded.query(
            as_of_valid="2026-01-07T00:00:00Z",
            as_of_recorded="2026-01-07T00:00:00Z",
        )
    ]


def test_supersede_unknown_node_raises_key_error(tmp_path: Path) -> None:
    graph = BiTemporalCausalGraph(tmp_path / ".ops")
    with pytest.raises(KeyError):
        graph.supersede_claim(
            "missing-scar",
            cure_claim="No-op",
            proven_on_commit="deadbeef",
            receipt_sha256="c" * 64,
        )


def test_causal_node_validation_and_utc_helpers() -> None:
    assert format_utc(parse_utc("2026-02-03T04:05:06+00:00")) == "2026-02-03T04:05:06Z"
    assert format_utc(parse_utc("2026-02-03T04:05:06Z")) == "2026-02-03T04:05:06Z"

    with pytest.raises(ValueError):
        CausalNode(
            node_id="bad-1",
            kind="unknown_kind",
            claim="invalid",
            file_scope=("a\\b.py",),
            valid_from_utc="2026-01-01T00:00:00Z",
            valid_until_utc=None,
            recorded_utc="2026-01-01T00:00:00Z",
            supersedes_id=None,
            proven_on_commit=None,
            ttl_days=14,
            recurrence_count=1,
            causal_parent_ids=(),
            receipt_sha256="d" * 64,
        )

    assert "cure" in VALID_NODE_KINDS
    node = _make_scar("win-path", file_scope=(".\\fractalpus\\rsi\\causal_memory.py",))
    assert node.file_scope == ("fractalpus/rsi/causal_memory.py",)
    assert CausalNode.from_dict(node.to_dict()) == node


def test_cycle_safe_causal_lineage_multi_hop(tmp_path: Path) -> None:
    graph = BiTemporalCausalGraph(tmp_path / ".ops")
    node_a = _make_scar("node-a", causal_parent_ids=("node-c",))
    node_b = CausalNode(
        node_id="node-b",
        kind="lesson",
        claim="Lesson derived from node-a",
        file_scope=("fractalpus/rsi/consult.py",),
        valid_from_utc="2026-01-02T00:00:00Z",
        valid_until_utc=None,
        recorded_utc="2026-01-02T00:00:00Z",
        supersedes_id=None,
        proven_on_commit=None,
        ttl_days=0,
        recurrence_count=1,
        causal_parent_ids=("node-a",),
        receipt_sha256="e" * 64,
    )
    node_c = CausalNode(
        node_id="node-c",
        kind="antibody",
        claim="Antibody closing cycle back to node-b",
        file_scope=("fractalpus/rsi/consult.py",),
        valid_from_utc="2026-01-03T00:00:00Z",
        valid_until_utc=None,
        recorded_utc="2026-01-03T00:00:00Z",
        supersedes_id="node-b",
        proven_on_commit=None,
        ttl_days=0,
        recurrence_count=1,
        causal_parent_ids=(),
        receipt_sha256="f" * 64,
    )

    graph.record_node(node_a)
    graph.record_node(node_b)
    graph.record_node(node_c)

    lineage_ids = [n.node_id for n in graph.get_causal_lineage("node-c")]
    assert "node-b" in lineage_ids
    assert "node-a" in lineage_ids
    assert "node-c" not in lineage_ids
    assert len(lineage_ids) == len(set(lineage_ids))


def test_compact_active_forgetting_preserves_lineage_and_updates_index(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    graveyard_path = ops_dir / "graveyard.jsonl"

    gy_records = [
        {
            "schema_version": SCHEMA_VERSION,
            "id": "scar-expired",
            "scar_id": "scar-expired",
            "created_utc": "2026-01-01T00:00:00Z",
            "valid_from": "2026-01-01T00:00:00Z",
            "expires_utc": "2026-01-05T00:00:00Z",
            "valid_to": "2026-01-05T00:00:00Z",
            "ttl_days": 4,
            "invalid_at": None,
            "superseded_by": None,
            "trust_tier": "receipt_verified",
            "title": "Expired scar",
            "symptom": "Old timeout",
            "antibody_advice": "Avoid old timeout pattern",
            "falsifying_receipt_sha256": "1" * 64,
            "globs": ["fractalpus/old/*.py"],
            "owned_globs": ["fractalpus/old/*.py"],
            "hit_count": 2,
        },
        {
            "schema_version": SCHEMA_VERSION,
            "id": "scar-active",
            "scar_id": "scar-active",
            "created_utc": "2026-01-10T00:00:00Z",
            "valid_from": "2026-01-10T00:00:00Z",
            "expires_utc": "2026-02-10T00:00:00Z",
            "valid_to": "2026-02-10T00:00:00Z",
            "ttl_days": 31,
            "invalid_at": None,
            "superseded_by": None,
            "trust_tier": "receipt_verified",
            "title": "Active scar",
            "symptom": "Current deadlock",
            "antibody_advice": "Use locked append helper",
            "falsifying_receipt_sha256": "2" * 64,
            "globs": ["fractalpus/rsi/*.py"],
            "owned_globs": ["fractalpus/rsi/*.py"],
            "hit_count": 3,
        },
        {
            "schema_version": SCHEMA_VERSION,
            "id": "scar-cured",
            "scar_id": "scar-cured",
            "created_utc": "2026-01-08T00:00:00Z",
            "valid_from": "2026-01-08T00:00:00Z",
            "expires_utc": "2026-02-08T00:00:00Z",
            "valid_to": "2026-02-08T00:00:00Z",
            "ttl_days": 31,
            "invalid_at": None,
            "superseded_by": None,
            "trust_tier": "receipt_verified",
            "title": "Cured scar",
            "symptom": "Path separator drift",
            "antibody_advice": "Normalize POSIX paths",
            "falsifying_receipt_sha256": "3" * 64,
            "globs": ["fractalpus/rsi/causal_memory.py"],
            "owned_globs": ["fractalpus/rsi/causal_memory.py"],
            "hit_count": 1,
        },
    ]
    graveyard_path.write_text(
        "\n".join(json.dumps(r) for r in gy_records) + "\n",
        encoding="utf-8",
    )

    graph = BiTemporalCausalGraph(ops_dir)
    cure = graph.supersede_claim(
        "scar-cured",
        cure_claim="Always normalize file_scope to POSIX separators",
        proven_on_commit="987654fedcba",
        receipt_sha256="4" * 64,
        valid_from_utc="2026-01-12T00:00:00Z",
        recorded_utc="2026-01-12T00:00:00Z",
    )

    report = graph.compact_active_forgetting(as_of_utc="2026-01-15T00:00:00Z")
    assert isinstance(report, AutophagyCompactionReport)
    assert report.expired_pruned == 1
    assert report.superseded_pruned == 1
    assert report.active_after == 2  # scar-active + cure
    assert set(report.archived_node_ids) == {"scar-expired", "scar-cured"}
    assert report.lineage_preserved_count >= 2

    # Index contains only the still-active scar.
    index_path = ops_dir / "graveyard_scars_index.json"
    assert index_path.is_file()
    index_data = json.loads(index_path.read_text(encoding="utf-8"))
    assert index_data["schema_version"] == SCHEMA_VERSION
    assert "scar-active" in index_data["scars"]
    assert "scar-expired" not in index_data["scars"]
    assert "scar-cured" not in index_data["scars"]

    # Reload fresh graph from disk and confirm lineage still resolves archived parent.
    reloaded = load_causal_graph(ops_dir)
    assert reloaded.get_node("scar-expired") is None
    assert reloaded.get_node("scar-cured") is None
    assert reloaded.get_node("scar-active") is not None
    lineage_ids = [n.node_id for n in reloaded.get_causal_lineage(cure.node_id)]
    assert "scar-cured" in lineage_ids

    active_scars = query_active_scars(
        ops_dir,
        file_globs=("fractalpus/rsi/*.py",),
        as_of_valid="2026-01-15T00:00:00Z",
        as_of_recorded="2026-01-15T00:00:00Z",
    )
    assert [s.node_id for s in active_scars] == ["scar-active"]


def test_recurrence_count_increments_for_identical_active_claim(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    graph = BiTemporalCausalGraph(ops_dir)

    first = graph.record_node(
        _make_scar(
            "scar-dup-1",
            claim="Missing fsync before atomic replace",
            file_scope=("fractalpus/rsi/_io.py",),
        )
    )
    assert first.recurrence_count == 1

    second = graph.record_node(
        _make_scar(
            "scar-dup-2",
            claim="Missing fsync before atomic replace",
            file_scope=("fractalpus/rsi/_io.py",),
        )
    )
    assert second.node_id == "scar-dup-1"
    assert second.recurrence_count == 2

    reloaded = load_causal_graph(ops_dir)
    node = reloaded.get_node("scar-dup-1")
    assert node is not None
    assert node.recurrence_count == 2
