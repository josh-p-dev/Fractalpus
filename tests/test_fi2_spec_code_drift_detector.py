"""Tests for FI-2 #8948 Automated Living-Issue Spec-to-Code Drift Detector."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fractalpus.memory_cells.cross_repo_issue_graph import (
    audit_graph_spec_drift,
    build_cross_repo_issue_graph,
)
from fractalpus.memory_cells.spec_code_drift_detector import (
    SCHEMA_VERSION,
    IssueSpecSnapshot,
    SpecDriftReport,
    detect_batch_spec_drift,
    detect_spec_to_code_drift,
)

FIXED_NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

SEVERITY_RANK: dict[str, int] = {
    "none": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}


def _touch(root: Path, rel_path: str, content: str = "# fixture\n") -> None:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def test_clean_issue_all_referenced_paths_exist(tmp_path: Path) -> None:
    _touch(tmp_path, "fractalpus/memory_cells/alpha.py")
    _touch(tmp_path, "tests/test_alpha.py")

    body = """## Owned Globs
- `fractalpus/memory_cells/alpha.py`
- `tests/test_alpha.py`
"""
    snapshot = IssueSpecSnapshot.from_body(
        101,
        body,
        title="Alpha module",
        state="closed",
        repo="org/repo",
    )
    report = detect_spec_to_code_drift(snapshot, tmp_path, now_utc=FIXED_NOW)

    assert report.issue_number == 101
    assert report.issue_state == "closed"
    assert report.drifted is False
    assert report.severity == "none"
    assert report.missing_paths == ()
    assert report.missing_tests == ()
    assert report.stale_references == ()
    assert report.pending_new_modules == ()
    assert report.schema_version == SCHEMA_VERSION
    assert report.checked_at_utc == FIXED_NOW.isoformat()


def test_closed_issue_missing_modules_and_tests_is_critical(tmp_path: Path) -> None:
    _touch(tmp_path, "fractalpus/memory_cells/kept.py")

    closed_body = """## Owned Globs
- `fractalpus/memory_cells/kept.py`
- `fractalpus/memory_cells/deleted_mod.py`
- `tests/test_deleted_mod.py`
"""
    open_new_body = """## Owned Globs
- new-module: `fractalpus/memory_cells/planned_mod.py`
"""
    closed_report = detect_spec_to_code_drift(
        {"number": 201, "state": "closed", "body": closed_body},
        tmp_path,
        now_utc=FIXED_NOW,
    )
    open_report = detect_spec_to_code_drift(
        {"number": 202, "state": "open", "body": open_new_body},
        tmp_path,
        now_utc=FIXED_NOW,
    )

    assert closed_report.drifted is True
    assert closed_report.severity == "critical"
    assert closed_report.missing_paths == ("fractalpus/memory_cells/deleted_mod.py",)
    assert closed_report.missing_tests == ("tests/test_deleted_mod.py",)
    assert closed_report.stale_references == (
        "fractalpus/memory_cells/deleted_mod.py",
        "tests/test_deleted_mod.py",
    )
    assert closed_report.pending_new_modules == ()
    assert SEVERITY_RANK[closed_report.severity] > SEVERITY_RANK[open_report.severity]


def test_closed_issue_missing_only_one_category_is_high(tmp_path: Path) -> None:
    _touch(tmp_path, "fractalpus/memory_cells/present.py")
    _touch(tmp_path, "tests/test_present.py")

    missing_test_issue = {
        "number": 203,
        "state": "merged",
        "body": "- `fractalpus/memory_cells/present.py`\n- `tests/test_missing.py`\n",
    }
    missing_mod_issue = {
        "number": 204,
        "state": "done",
        "body": "- `fractalpus/memory_cells/missing.py`\n- `tests/test_present.py`\n",
    }

    report_test = detect_spec_to_code_drift(missing_test_issue, tmp_path, now_utc=FIXED_NOW)
    report_mod = detect_spec_to_code_drift(missing_mod_issue, tmp_path, now_utc=FIXED_NOW)

    assert report_test.drifted is True
    assert report_test.severity == "high"
    assert report_test.missing_paths == ()
    assert report_test.missing_tests == ("tests/test_missing.py",)
    assert report_test.stale_references == ("tests/test_missing.py",)

    assert report_mod.drifted is True
    assert report_mod.severity == "high"
    assert report_mod.missing_paths == ("fractalpus/memory_cells/missing.py",)
    assert report_mod.missing_tests == ()
    assert report_mod.stale_references == ("fractalpus/memory_cells/missing.py",)


def test_closed_issue_uncreated_new_module_is_high(tmp_path: Path) -> None:
    body = """## Owned Globs
- `new-module: fractalpus/memory_cells/never_built.py`
"""
    report = detect_spec_to_code_drift(
        {"number": 301, "state": "closed", "body": body},
        tmp_path,
        now_utc=FIXED_NOW,
    )

    assert report.drifted is True
    assert report.severity == "high"
    assert report.missing_paths == ("fractalpus/memory_cells/never_built.py",)
    assert report.missing_tests == ()
    assert report.stale_references == ("fractalpus/memory_cells/never_built.py",)
    assert report.pending_new_modules == ()


def test_open_issue_new_module_only_is_low_not_drifted(tmp_path: Path) -> None:
    body = """## Planned Work
- new-module: fractalpus/memory_cells/future_one.py
- new-module: `fractalpus/memory_cells/future_two.py`
"""
    snapshot = IssueSpecSnapshot.from_body(401, body, state="open")
    report = detect_spec_to_code_drift(snapshot, tmp_path, now_utc=FIXED_NOW)

    assert snapshot.new_module_paths == (
        "fractalpus/memory_cells/future_one.py",
        "fractalpus/memory_cells/future_two.py",
    )
    assert snapshot.claimed_paths == ()
    assert report.drifted is False
    assert report.severity == "low"
    assert report.missing_paths == ()
    assert report.missing_tests == ()
    assert report.stale_references == ()
    assert report.pending_new_modules == (
        "fractalpus/memory_cells/future_one.py",
        "fractalpus/memory_cells/future_two.py",
    )


def test_open_issue_missing_existing_path_is_medium_drifted(tmp_path: Path) -> None:
    body = """## Owned Globs
- `fractalpus/memory_cells/renamed_away.py`
- `new-module: fractalpus/memory_cells/upcoming.py`
"""
    report = detect_spec_to_code_drift(
        {"number": 501, "state": "open", "body": body},
        tmp_path,
        now_utc=FIXED_NOW,
    )

    assert report.drifted is True
    assert report.severity == "medium"
    assert report.missing_paths == ("fractalpus/memory_cells/renamed_away.py",)
    assert report.missing_tests == ()
    assert report.stale_references == ("fractalpus/memory_cells/renamed_away.py",)
    assert report.pending_new_modules == ("fractalpus/memory_cells/upcoming.py",)


def test_path_set_input_matches_live_tmp_path_tree(tmp_path: Path) -> None:
    existing_paths = {
        "fractalpus/memory_cells/beta.py",
        "tests/test_beta.py",
    }
    for rel in existing_paths:
        _touch(tmp_path, rel)

    issue = {
        "number": 601,
        "state": "closed",
        "body": (
            "- `fractalpus/memory_cells/beta.py`\n"
            "- `fractalpus/memory_cells/gone.py`\n"
            "- `tests/test_beta.py`\n"
            "- `tests/test_gone.py`\n"
        ),
    }
    live_report = detect_spec_to_code_drift(issue, tmp_path, now_utc=FIXED_NOW)
    set_report = detect_spec_to_code_drift(issue, existing_paths, now_utc=FIXED_NOW)

    assert set_report == live_report
    assert set_report.to_dict() == live_report.to_dict()


def test_snapshot_and_report_round_trip_and_utc_timestamp(tmp_path: Path) -> None:
    body = """## Owned Globs
- `fractalpus/memory_cells/gamma.py`
- `tests/test_gamma.py`
- new-module: `fractalpus/memory_cells/delta.py`
"""
    snapshot = IssueSpecSnapshot.from_body(
        701,
        body,
        title="Gamma/Delta",
        state="open",
        repo="org/repo",
    )
    snapshot_dict = snapshot.to_dict()
    rehydrated_snapshot = IssueSpecSnapshot.from_dict(snapshot_dict)
    assert rehydrated_snapshot == snapshot
    assert rehydrated_snapshot.all_referenced_paths == (
        "fractalpus/memory_cells/delta.py",
        "fractalpus/memory_cells/gamma.py",
        "tests/test_gamma.py",
    )

    _touch(tmp_path, "fractalpus/memory_cells/gamma.py")
    _touch(tmp_path, "tests/test_gamma.py")
    report = detect_spec_to_code_drift(snapshot, tmp_path)

    assert report.checked_at_utc.endswith("+00:00") or report.checked_at_utc.endswith("Z")
    report_dict = report.to_dict()
    rehydrated_report = SpecDriftReport.from_dict(report_dict)
    assert rehydrated_report == report


def test_detect_batch_spec_drift_preserves_order(tmp_path: Path) -> None:
    _touch(tmp_path, "fractalpus/memory_cells/ok.py")
    _touch(tmp_path, "tests/test_ok.py")

    issues = [
        {
            "number": 803,
            "state": "open",
            "body": "- new-module: `fractalpus/memory_cells/later.py`\n",
        },
        {
            "number": 801,
            "state": "closed",
            "body": "- `fractalpus/memory_cells/ok.py`\n- `tests/test_ok.py`\n",
        },
        {
            "number": 802,
            "state": "closed",
            "body": "- `fractalpus/memory_cells/vanished.py`\n- `tests/test_vanished.py`\n",
        },
    ]

    reports = detect_batch_spec_drift(issues, tmp_path, now_utc=FIXED_NOW)

    assert [r.issue_number for r in reports] == [803, 801, 802]
    assert [r.severity for r in reports] == ["low", "none", "critical"]
    assert [r.drifted for r in reports] == [False, False, True]


def test_cross_repo_issue_graph_audit_integration(tmp_path: Path) -> None:
    _touch(tmp_path, "fractalpus/memory_cells/live_mod.py")
    _touch(tmp_path, "tests/test_live_mod.py")

    issues = [
        {
            "repo": "org/fractalpus",
            "number": 901,
            "status": "closed",
            "title": "Clean top-level body",
            "body": "- `fractalpus/memory_cells/live_mod.py`\n- `tests/test_live_mod.py`\n",
        },
        {
            "repo": "org/fractalpus",
            "number": 902,
            "status": "closed",
            "title": "Drifted metadata body",
            "metadata": {
                "body": (
                    "- `fractalpus/memory_cells/live_mod.py`\n"
                    "- `fractalpus/memory_cells/removed_mod.py`\n"
                    "- `tests/test_removed_mod.py`\n"
                ),
            },
        },
        {
            "repo": "org/fractalpus",
            "number": 903,
            "status": "open",
            "title": "Planned new module",
            "body": "- new-module: `fractalpus/memory_cells/next_mod.py`\n",
        },
    ]

    graph = build_cross_repo_issue_graph(issues, default_repo="org/fractalpus")
    audit = audit_graph_spec_drift(graph, tmp_path, now_utc=FIXED_NOW)

    assert list(audit) == [
        "org/fractalpus#901",
        "org/fractalpus#902",
        "org/fractalpus#903",
    ]
    assert audit["org/fractalpus#901"].drifted is False
    assert audit["org/fractalpus#901"].severity == "none"

    assert audit["org/fractalpus#902"].drifted is True
    assert audit["org/fractalpus#902"].severity == "critical"
    assert audit["org/fractalpus#902"].missing_paths == ("fractalpus/memory_cells/removed_mod.py",)
    assert audit["org/fractalpus#902"].missing_tests == ("tests/test_removed_mod.py",)

    assert audit["org/fractalpus#903"].drifted is False
    assert audit["org/fractalpus#903"].severity == "low"
    assert audit["org/fractalpus#903"].pending_new_modules == ("fractalpus/memory_cells/next_mod.py",)
