"""Tests for ES-1 #8829 cross-repo living-issue dependency graph."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.memory.role_task_context_router import (
    CrossRepoCycleError as RouterCrossRepoCycleError,
)
from fractalpus.memory.role_task_context_router import resolve_cross_repo_blockers
from fractalpus.memory_cells.cross_repo_issue_graph import (
    CrossRepoCycleError,
    build_cross_repo_issue_graph,
    export_graph_json,
    load_graph_json,
    normalize_issue_ref,
    parse_edge_lines,
)


def test_valid_dag_topo_waves_and_unblocked_leaves() -> None:
    issues = [
        {"issue_ref": "repoA#1", "status": "open", "blocks": ["repoB#2"]},
        {"issue_ref": "repoB#2", "status": "open", "depends_on": ["repoA#1"], "blocks": ["repoA#3"]},
        {"issue_ref": "repoA#3", "status": "open", "depends_on": ["repoB#2"]},
    ]
    fixed_now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    report = build_cross_repo_issue_graph(issues, now_utc=fixed_now)

    assert report.topological_order == ("repoA#1", "repoB#2", "repoA#3")
    assert report.waves == (("repoA#1",), ("repoB#2",), ("repoA#3",))
    assert report.unblocked_leaves == ("repoA#1",)
    assert report.blocked_by == {
        "repoA#1": (),
        "repoB#2": ("repoA#1",),
        "repoA#3": ("repoB#2",),
    }


def test_cycle_detection_fails_closed_with_exact_path() -> None:
    issues = [
        {"issue_ref": "repoA#1", "status": "open", "blocks": ["repoB#2"]},
        {"issue_ref": "repoB#2", "status": "open", "blocks": ["repoA#1"]},
    ]
    with pytest.raises(CrossRepoCycleError) as exc_info:
        build_cross_repo_issue_graph(issues)

    assert exc_info.value.cycle == ("repoA#1", "repoB#2", "repoA#1")
    assert "repoA#1 -> repoB#2 -> repoA#1" in str(exc_info.value)


def test_open_vs_closed_upstream_blocker() -> None:
    open_issues = [
        {"issue_ref": "repoA#1", "status": "open", "blocks": ["repoB#2"]},
        {"issue_ref": "repoB#2", "status": "open"},
    ]
    open_report = build_cross_repo_issue_graph(open_issues)
    assert open_report.blocked_by["repoB#2"] == ("repoA#1",)
    assert open_report.unblocked_leaves == ("repoA#1",)

    closed_issues = [
        {"issue_ref": "repoA#1", "status": "closed", "blocks": ["repoB#2"]},
        {"issue_ref": "repoB#2", "status": "open"},
    ]
    closed_report = build_cross_repo_issue_graph(closed_issues)
    assert closed_report.blocked_by["repoB#2"] == ()
    assert closed_report.unblocked_leaves == ("repoB#2",)


def test_markdown_body_edge_parsing_and_normalization() -> None:
    body = """
    ### Dependencies
    depends_on: owner/repoA#10, #12
    - blocks: owner/repoB#20
    """
    deps, blocks = parse_edge_lines(body, default_repo="owner/repoC")
    assert deps == ("owner/repoA#10", "owner/repoC#12")
    assert blocks == ("owner/repoB#20",)
    assert normalize_issue_ref("#7", default_repo="owner/repoC") == "owner/repoC#7"

    report = build_cross_repo_issue_graph(
        [
            {"issue_ref": "owner/repoC#5", "status": "open", "body": body},
        ]
    )
    assert ("owner/repoA#10", "owner/repoC#5") in report.edges
    assert ("owner/repoC#5", "owner/repoB#20") in report.edges
    assert report.blocked_by["owner/repoC#5"] == ("owner/repoA#10", "owner/repoC#12")


def test_atomic_json_export_round_trip(tmp_path: Path) -> None:
    issues = [
        {"issue_ref": "org/repoA#1", "status": "open", "title": "Root", "blocks": ["org/repoB#2"]},
        {"issue_ref": "org/repoB#2", "status": "open", "title": "Leaf"},
    ]
    report = build_cross_repo_issue_graph(issues)
    out_file = tmp_path / "cross_repo_graph.json"
    written = export_graph_json(report, out_file)

    assert written == out_file
    assert out_file.is_file()
    loaded = load_graph_json(out_file)
    assert loaded.topological_order == report.topological_order
    assert loaded.waves == report.waves
    assert loaded.unblocked_leaves == report.unblocked_leaves
    assert loaded.blocked_by == report.blocked_by
    assert loaded.edges == report.edges
    assert loaded.nodes["org/repoA#1"].title == "Root"


def test_role_task_context_router_integration() -> None:
    report = resolve_cross_repo_blockers(
        [
            {"issue_ref": "repoA#1", "status": "open", "blocks": ["repoB#2"]},
            {"issue_ref": "repoB#2", "status": "open"},
        ]
    )
    assert report.blocked_by["repoB#2"] == ("repoA#1",)

    with pytest.raises(RouterCrossRepoCycleError):
        resolve_cross_repo_blockers(
            [
                {"issue_ref": "repoA#1", "blocks": ["repoB#2"]},
                {"issue_ref": "repoB#2", "blocks": ["repoA#1"]},
            ]
        )
