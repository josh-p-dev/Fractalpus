"""Unit tests for HR-3 (#9354) causal-memory integrity and decay verifier."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.rsi.causal_memory import (
    BiTemporalCausalGraph,
    CausalLineageIntegrityError,
    CausalNode,
)
from fractalpus.rsi.causal_memory_integrity_verifier import (
    verify_causal_entries,
    verify_causal_graph,
    verify_causal_jsonl,
)


def _node(
    node_id: str,
    *,
    kind: str = "scar",
    valid_from_utc: str = "2027-01-01T00:00:00Z",
    valid_until_utc: str | None = None,
    ttl_days: int = 14,
    causal_parent_ids: tuple[str, ...] = (),
    supersedes_id: str | None = None,
) -> CausalNode:
    return CausalNode(
        node_id=node_id,
        kind=kind,
        claim=f"claim for {node_id}",
        file_scope=(),
        valid_from_utc=valid_from_utc,
        valid_until_utc=valid_until_utc,
        recorded_utc=valid_from_utc,
        supersedes_id=supersedes_id,
        proven_on_commit=None,
        ttl_days=ttl_days,
        recurrence_count=1,
        causal_parent_ids=causal_parent_ids,
        receipt_sha256="deadbeef",
    )


def test_valid_dag_diamond_passes_without_false_cycle() -> None:
    entries = [
        _node("root"),
        _node("left", causal_parent_ids=("root",)),
        _node("right", causal_parent_ids=("root",)),
        _node("leaf", causal_parent_ids=("left", "right")),
    ]
    report = verify_causal_entries(entries, now="2027-01-05T00:00:00Z")
    assert report.passed is True
    assert report.total_entries == 4
    assert report.valid_entries == 4
    assert report.dangling_edges == ()
    assert report.cycles == ()
    assert report.stale_entries == ()
    assert report.malformed_entries == ()
    assert report.findings == ()
    report.raise_for_errors(include_stale=True)


def test_dangling_parent_and_supersedes_detected_and_resolved_with_known_ids() -> None:
    entries = [
        {
            "node_id": "child",
            "kind": "antibody",
            "valid_from_utc": "2027-01-01T00:00:00Z",
            "parent_ids": ["missing_parent"],
            "supersedes_id": "missing_old",
        }
    ]
    report = verify_causal_entries(entries, now="2027-01-02T00:00:00Z")
    assert report.passed is False
    assert [(e.source_id, e.edge_kind, e.target_id) for e in report.dangling_edges] == [
        ("child", "causal_parent", "missing_parent"),
        ("child", "supersedes", "missing_old"),
    ]
    with pytest.raises(CausalLineageIntegrityError, match="dangling_edge"):
        report.raise_for_errors()

    resolved = verify_causal_entries(
        entries,
        now="2027-01-02T00:00:00Z",
        known_ids={"missing_parent", "missing_old"},
    )
    assert resolved.passed is True
    assert resolved.dangling_edges == ()


def test_self_loop_and_multi_node_cycle_deterministic() -> None:
    entries_a = [
        {"node_id": "self", "kind": "scar", "causal_parent_ids": ["self"]},
        {"node_id": "c", "kind": "scar", "causal_parent_ids": ["a"]},
        {"node_id": "a", "kind": "scar", "causal_parent_ids": ["b"]},
        {"node_id": "b", "kind": "scar", "causal_parent_ids": ["c"]},
    ]
    entries_b = list(reversed(entries_a))

    report_a = verify_causal_entries(entries_a, now="2027-01-02T00:00:00Z")
    report_b = verify_causal_entries(entries_b, now="2027-01-02T00:00:00Z")

    assert report_a.passed is False
    assert [c.nodes for c in report_a.cycles] == [
        ("a", "b", "c", "a"),
        ("self", "self"),
    ]
    assert report_a.cycles == report_b.cycles
    with pytest.raises(CausalLineageIntegrityError, match="cycle"):
        report_a.raise_for_errors()


def test_stale_detection_and_fail_on_stale_toggle() -> None:
    now = datetime(2027, 1, 20, 0, 0, tzinfo=timezone.utc)
    entries = [
        {
            "node_id": "exp",
            "kind": "lesson",
            "valid_from_utc": "2027-01-01T00:00:00Z",
            "expires_at": "2027-01-10T00:00:00Z",
        },
        {
            "node_id": "until",
            "kind": "lesson",
            "valid_from_utc": "2027-01-01T00:00:00Z",
            "valid_until_utc": "2027-01-15T00:00:00Z",
        },
        {
            "node_id": "ttl_vf",
            "kind": "scar",
            "valid_from_utc": "2027-01-01T00:00:00Z",
            "ttl_days": 10,
        },
        {
            "node_id": "ttl_created",
            "kind": "cure",
            "created_at": "2027-01-01T00:00:00Z",
            "ttl_days": 5,
        },
        {
            "node_id": "immortal",
            "kind": "cure",
            "valid_from_utc": "2027-01-01T00:00:00Z",
            "ttl_days": 0,
        },
    ]

    strict = verify_causal_entries(entries, now=now, fail_on_stale=True)
    assert strict.passed is False
    assert {s.node_id: s.reason for s in strict.stale_entries} == {
        "exp": "expires_at_elapsed",
        "until": "valid_until_elapsed",
        "ttl_vf": "ttl_expired",
        "ttl_created": "ttl_expired",
    }
    assert all(f.severity == "error" for f in strict.findings if f.code == "stale_entry")
    with pytest.raises(CausalLineageIntegrityError, match="stale"):
        strict.raise_for_errors(include_stale=True)
    # Without include_stale, raise_for_errors does not raise on stale-only report.
    strict.raise_for_errors(include_stale=False)

    lenient = verify_causal_entries(entries, now=now, fail_on_stale=False)
    assert lenient.passed is True
    assert len(lenient.stale_entries) >= 4
    assert {s.node_id for s in lenient.stale_entries} == {
        "exp",
        "until",
        "ttl_vf",
        "ttl_created",
    }
    assert all(f.severity == "warning" for f in lenient.findings if f.code == "stale_entry")


def test_malformed_entries_and_duplicates() -> None:
    entries: list[object] = [
        "not-a-mapping",
        {"kind": "scar"},
        {"node_id": "bad_kind", "kind": "unknown_kind"},
        {"node_id": "bad_ts", "kind": "scar", "valid_from_utc": "not-a-date"},
        {
            "node_id": "reversed",
            "kind": "scar",
            "valid_from_utc": "2027-01-10T00:00:00Z",
            "valid_until_utc": "2027-01-05T00:00:00Z",
        },
        {"node_id": "neg_ttl", "kind": "scar", "ttl_days": -1},
        {"node_id": "bool_ttl", "kind": "scar", "ttl_days": True},
        {"node_id": "dup", "kind": "scar", "valid_from_utc": "2027-01-01T00:00:00Z"},
        {"node_id": "dup", "kind": "scar", "valid_from_utc": "2027-01-02T00:00:00Z"},
    ]
    report = verify_causal_entries(entries, now="2027-01-03T00:00:00Z")
    assert report.passed is False
    assert report.total_entries == 9
    assert report.valid_entries == 1
    assert len(report.malformed_entries) >= 8
    assert {m.node_id for m in report.malformed_entries if m.node_id is not None} >= {
        "bad_kind",
        "bad_ts",
        "reversed",
        "neg_ttl",
        "bool_ttl",
        "dup",
    }
    assert any("duplicate" in m.reason for m in report.malformed_entries)


def test_graph_archive_resolution_jsonl_and_to_dict(tmp_path: Path) -> None:
    graph = BiTemporalCausalGraph(tmp_path / "ops")
    parent = _node("old_root", valid_from_utc="2027-01-01T00:00:00Z", ttl_days=2)
    child = _node(
        "active_child",
        valid_from_utc="2027-01-05T00:00:00Z",
        ttl_days=30,
        causal_parent_ids=("old_root",),
    )
    graph.record_node(parent)
    graph.record_node(child)
    graph.compact_active_forgetting(as_of_utc="2027-01-10T00:00:00Z")

    assert [n.node_id for n in graph.archived_nodes()] == ["old_root"]
    report_with_archive = verify_causal_graph(
        graph, now="2027-01-10T00:00:00Z", include_archive=True
    )
    assert report_with_archive.passed is True

    report_no_archive = verify_causal_graph(
        graph, now="2027-01-10T00:00:00Z", include_archive=False
    )
    assert report_no_archive.passed is False
    assert len(report_no_archive.dangling_edges) == 1

    jsonl_path = tmp_path / "entries.jsonl"
    jsonl_path.write_text(
        json.dumps(child.to_dict()) + "\n",
        encoding="utf-8",
    )
    jsonl_report = verify_causal_jsonl(
        jsonl_path,
        now="2027-01-10T00:00:00Z",
        known_ids={"old_root"},
    )
    assert jsonl_report.passed is True
    payload = jsonl_report.to_dict()
    assert payload["passed"] is True
    assert payload["valid_entries"] == 1
    assert payload["dangling_edges"] == []


def test_rsi_cli_organs_reports_causal_memory_integrity_verifier(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from fractalpus.rsi.cli import main as rsi_main

    ops_dir = tmp_path / "ops"
    graph = BiTemporalCausalGraph(ops_dir)
    graph.record_node(_node("root", valid_from_utc="2027-01-01T00:00:00Z", ttl_days=30))
    graph.record_node(
        _node(
            "child",
            valid_from_utc="2027-01-02T00:00:00Z",
            ttl_days=30,
            causal_parent_ids=("root",),
        )
    )

    exit_code = rsi_main(
        ["organs", "--repo-root", str(tmp_path), "--ops-dir", str(ops_dir), "--json"]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    organs = {entry["name"]: entry for entry in payload["organs"]}
    assert "causal_memory_integrity_verifier" in organs
    verifier_entry = organs["causal_memory_integrity_verifier"]
    assert verifier_entry["status"] == "ready"
    summary = verifier_entry["summary"]
    assert summary["passed"] is True
    assert summary["total_entries"] >= 2
    assert summary["valid_entries"] >= 2
    assert summary["dangling_edge_count"] == 0
    assert summary["cycle_count"] == 0
