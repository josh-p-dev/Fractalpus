"""Unit and integration tests for FS-1 #9010 duplicate-issue & scope-collision detector."""
from __future__ import annotations

import argparse
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from fractalpus.board_cells import lifecycle
from fractalpus.board_cells.duplicate_scope_detector import (
    IssueScopeDescriptor,
    detect_duplicate_scopes,
)


def test_empty_and_single_issue_inputs_pass() -> None:
    empty_report = detect_duplicate_scopes([])
    assert empty_report.has_collisions is False
    assert empty_report.collisions == ()
    assert empty_report.checked_issues == 0

    single_report = detect_duplicate_scopes([
        IssueScopeDescriptor(
            repo="org/alpha",
            issue_number=101,
            title="Add retry backoff for API client",
            owned_paths=("src/alpha/retry.py",),
        )
    ])
    assert single_report.has_collisions is False
    assert single_report.collisions == ()
    assert single_report.checked_issues == 1


def test_disjoint_issues_pass() -> None:
    report = detect_duplicate_scopes([
        IssueScopeDescriptor(
            repo="org/alpha",
            issue_number=10,
            title="Add retry backoff for API client",
            owned_paths=("src/alpha/retry.py",),
        ),
        IssueScopeDescriptor(
            repo="org/beta",
            issue_number=20,
            title="Improve CLI markdown table formatting",
            owned_paths=("src/beta/formatter.py",),
        ),
    ])
    assert report.has_collisions is False
    assert report.collisions == ()
    assert report.checked_issues == 2


def test_near_duplicate_titles_cross_repo_fail_closed() -> None:
    a = IssueScopeDescriptor(
        repo="org/alpha",
        issue_number=101,
        title="[FS-1] P1 Add cross-repo duplicate scope detector",
    )
    b = IssueScopeDescriptor(
        repo="org/beta",
        issue_number=202,
        title="[P0] Implement cross-repo duplicate scope detector #99",
    )
    report = detect_duplicate_scopes([a, b], title_similarity_threshold=0.60)
    assert report.has_collisions is True
    assert len(report.collisions) == 1
    col = report.collisions[0]
    assert "near_duplicate_title" in col.collision_types
    assert col.title_similarity >= 0.60
    assert col.issue_a == a
    assert col.issue_b == b
    assert "org/alpha#101 vs org/beta#202" in col.evidence


def test_overlapping_exact_paths_with_normalization_fail_closed() -> None:
    a = IssueScopeDescriptor(
        repo="org/alpha",
        issue_number=1,
        title="Refactor parser module",
        owned_paths=("new-module: ./src\\pkg\\detector.py",),
    )
    b = IssueScopeDescriptor(
        repo="org/beta",
        issue_number=2,
        title="Optimize validation engine",
        owned_paths=("src/pkg/detector.py",),
    )
    report = detect_duplicate_scopes([a, b])
    assert report.has_collisions is True
    assert len(report.collisions) == 1
    col = report.collisions[0]
    assert "owned_path_collision" in col.collision_types
    assert col.colliding_paths == ("src/pkg/detector.py",)
    assert "src/pkg/detector.py" in col.evidence


def test_overlapping_glob_paths_exact_vs_glob_and_glob_vs_glob() -> None:
    a = IssueScopeDescriptor(
        repo="org/alpha",
        issue_number=11,
        title="Update board cell lifecycle",
        owned_paths=("fractalpus/board_cells/*.py",),
    )
    b = IssueScopeDescriptor(
        repo="org/beta",
        issue_number=12,
        title="Harden queue metrics",
        owned_paths=("fractalpus/board_cells/lifecycle.py",),
    )
    c = IssueScopeDescriptor(
        repo="org/gamma",
        issue_number=13,
        title="Audit dispatch telemetry",
        owned_paths=("fractalpus/board_cells/life*.py",),
    )
    report = detect_duplicate_scopes([a, b, c])
    assert report.has_collisions is True
    assert len(report.collisions) == 3
    for col in report.collisions:
        assert "owned_path_collision" in col.collision_types
        assert len(col.colliding_paths) >= 1


def test_non_overlapping_globs_and_sibling_paths_pass() -> None:
    a = IssueScopeDescriptor(
        repo="org/alpha",
        issue_number=1,
        title="Update CLI docs",
        owned_paths=("docs/cli/*.md",),
    )
    b = IssueScopeDescriptor(
        repo="org/beta",
        issue_number=2,
        title="Add parser unit tests",
        owned_paths=("tests/parser/*.py",),
    )
    report = detect_duplicate_scopes([a, b])
    assert report.has_collisions is False
    assert report.collisions == ()


def test_closed_issues_filtered_unless_include_closed() -> None:
    open_issue = IssueScopeDescriptor(
        repo="org/alpha",
        issue_number=1,
        title="Build duplicate scope detector",
        owned_paths=("src/detector.py",),
        state="open",
    )
    closed_issue = IssueScopeDescriptor(
        repo="org/beta",
        issue_number=2,
        title="Build duplicate scope detector",
        owned_paths=("src/detector.py",),
        state="closed",
    )
    skipped = detect_duplicate_scopes([open_issue, closed_issue], include_closed=False)
    assert skipped.has_collisions is False
    assert skipped.checked_issues == 1

    included = detect_duplicate_scopes([open_issue, closed_issue], include_closed=True)
    assert included.has_collisions is True
    assert included.checked_issues == 2


def test_report_serialization_and_from_mapping() -> None:
    desc_a = IssueScopeDescriptor.from_mapping({
        "repo": "org/alpha",
        "number": 42,
        "title": "Add telemetry exporter",
        "owned_paths": ["src/telemetry/exporter.py"],
        "labels": [{"name": "status:ready"}],
        "state": "open",
    })
    desc_b = IssueScopeDescriptor.from_mapping({
        "repo": "org/beta",
        "issue_number": 43,
        "title": "Add telemetry exporter",
        "paths": "src/telemetry/exporter.py",
    })
    report = detect_duplicate_scopes([desc_a, desc_b])
    payload = report.to_dict()
    assert payload["has_collisions"] is True
    assert payload["checked_issues"] == 2
    assert payload["title_similarity_threshold"] == 0.60
    assert isinstance(payload["evaluated_at"], str) and payload["evaluated_at"]
    assert len(payload["collisions"]) == 1
    assert payload["collisions"][0]["colliding_paths"] == ["src/telemetry/exporter.py"]


def test_lifecycle_helper_and_cmd_create_wiring(capsys: pytest.CaptureFixture[str]) -> None:
    peer = IssueScopeDescriptor(
        repo="org/beta",
        issue_number=55,
        title="Implement cross-repo duplicate detector",
        owned_paths=("fractalpus/board_cells/duplicate_scope_detector.py",),
    )
    report = lifecycle.check_cross_repo_scope_collisions(
        "Implement cross-repo duplicate detector",
        repo="org/alpha",
        owned_paths=("fractalpus/board_cells/duplicate_scope_detector.py",),
        peer_scopes=(peer,),
    )
    assert report.has_collisions is True

    args = argparse.Namespace(
        repo="org/alpha",
        title="Implement cross-repo duplicate detector",
        title_file=None,
        body="Body text",
        body_file=None,
        label=[],
        milestone=None,
        epic=None,
        dry_run=True,
        allow_duplicate=False,
        hotfix=False,
        reason="",
        auto_enrich=False,
        enforce_spec_quality=False,
        owned_paths=("fractalpus/board_cells/duplicate_scope_detector.py",),
        peer_scopes=(peer,),
    )
    fake_guard = SimpleNamespace(title=args.title, body=args.body)
    with (
        patch.object(lifecycle, "resolve_repo", return_value="org/alpha"),
        patch.object(lifecycle, "guard_outgoing_payload", return_value=fake_guard),
    ):
        rc = lifecycle.cmd_create(args)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True
    assert out["scope_collision_report"]["has_collisions"] is True

    args.dry_run = False
    with (
        patch.object(lifecycle, "resolve_repo", return_value="org/alpha"),
        patch.object(lifecycle, "guard_outgoing_payload", return_value=fake_guard),
        patch.object(lifecycle, "check_duplicate_before_create"),
        patch.object(lifecycle, "run_gh") as mock_gh,
    ):
        with pytest.raises(ValueError, match="Cross-repo duplicate/scope collision detected"):
            lifecycle.cmd_create(args)
        mock_gh.assert_not_called()
