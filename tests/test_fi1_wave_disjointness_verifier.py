"""Behavioral and adversarial tests for wave glob disjointness verification."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from fractalpus.board_cells._common import get_facade_module, set_facade_module
from fractalpus.board_cells.audit_and_pr import audit_wave_disjointness, cmd_audit
from fractalpus.board_cells.wave_disjointness_verifier import (
    DisjointnessAuditReport,
    GlobConflict,
    WaveGlobClaim,
    claim_from_issue_dict,
    classify_glob_conflict,
    normalize_claim_glob,
    parse_owned_globs_from_markdown,
    verify_wave_disjointness,
)


def _assert_valid_iso_utc(timestamp_utc: str) -> None:
    assert isinstance(timestamp_utc, str)
    assert timestamp_utc.endswith(("+00:00", "Z"))
    parsed = datetime.fromisoformat(timestamp_utc.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timezone.utc.utcoffset(parsed)


def test_disjoint_wave_claims_pass() -> None:
    claims = [
        WaveGlobClaim(
            issue_id="101",
            owned_globs=("fractalpus/board_cells/wave_disjointness_verifier.py",),
            wave_id="wave-alpha",
            epic_id="100",
            title="Verifier module",
        ),
        WaveGlobClaim(
            issue_id="102",
            owned_globs=("tests/test_fi1_wave_disjointness_verifier.py",),
            wave_id="wave-alpha",
            epic_id="100",
            title="Verifier tests",
        ),
        WaveGlobClaim(
            issue_id="103",
            owned_globs=("docs/wave_guide.md",),
            wave_id="wave-alpha",
            epic_id="100",
            title="Docs update",
        ),
    ]

    report = verify_wave_disjointness(claims)

    assert isinstance(report, DisjointnessAuditReport)
    assert report.disjoint is True
    assert report.conflicts == ()
    assert report.invalid_claims == ()
    assert len(report.checked_claims) == 3
    _assert_valid_iso_utc(report.timestamp_utc)

    payload = report.to_dict()
    required_keys = {
        "disjoint",
        "ok",
        "conflict_count",
        "conflicts",
        "checked_count",
        "checked_claims",
        "invalid_claims",
        "timestamp_utc",
    }
    assert required_keys.issubset(payload)
    assert payload["disjoint"] is True
    assert payload["ok"] is True
    assert payload["conflict_count"] == 0
    assert payload["checked_count"] == 3


def test_exact_duplicate_files_fail_closed() -> None:
    claims = [
        WaveGlobClaim(
            issue_id="201",
            owned_globs=("fractalpus/board_cells/audit_and_pr.py",),
            wave_id="w-a",
            epic_id="200",
        ),
        WaveGlobClaim(
            issue_id="202",
            owned_globs=("fractalpus\\board_cells\\audit_and_pr.py",),
            wave_id="w-a",
            epic_id="200",
        ),
    ]

    report = verify_wave_disjointness(claims)

    assert report.disjoint is False
    assert len(report.conflicts) == 1
    conflict = report.conflicts[0]
    assert isinstance(conflict, GlobConflict)
    assert conflict.kind == "exact"
    assert conflict.issue_a == "201"
    assert conflict.issue_b == "202"
    assert conflict.glob_a == "fractalpus/board_cells/audit_and_pr.py"
    assert conflict.glob_b == "fractalpus/board_cells/audit_and_pr.py"
    assert conflict.to_dict()["kind"] == "exact"


def test_exact_duplicate_case_insensitive_detection() -> None:
    assert (
        classify_glob_conflict(
            "fractalpus/board_cells/Audit_And_PR.py",
            "fractalpus/board_cells/audit_and_pr.py",
        )
        == "exact"
    )


def test_directory_glob_and_literal_dir_prefix_overlap_fail_closed() -> None:
    assert (
        classify_glob_conflict(
            "fractalpus/board_cells/**",
            "fractalpus/board_cells/audit_and_pr.py",
        )
        == "directory_prefix"
    )
    assert (
        classify_glob_conflict(
            "fractalpus/board_cells",
            "fractalpus/board_cells/foo.py",
        )
        == "directory_prefix"
    )
    assert (
        classify_glob_conflict(
            "fractalpus/board_cells/*",
            "fractalpus/board_cells/foo.py",
        )
        == "directory_prefix"
    )

    report = verify_wave_disjointness([
        WaveGlobClaim(
            issue_id="301",
            owned_globs=("fractalpus/board_cells/**",),
        ),
        WaveGlobClaim(
            issue_id="302",
            owned_globs=("fractalpus/board_cells/audit_and_pr.py",),
        ),
        WaveGlobClaim(
            issue_id="303",
            owned_globs=("fractalpus/board_cells",),
        ),
    ])

    assert report.disjoint is False
    kinds_by_pair = {
        (c.issue_a, c.issue_b): c.kind
        for c in report.conflicts
    }
    assert kinds_by_pair[("301", "302")] == "directory_prefix"
    assert kinds_by_pair[("302", "303")] == "directory_prefix"


def test_wildcard_vs_wildcard_overlap_fails_closed() -> None:
    assert (
        classify_glob_conflict(
            "fractalpus/board_cells/*.py",
            "fractalpus/board_cells/audit_*.py",
        )
        == "wildcard_overlap"
    )

    report = verify_wave_disjointness([
        WaveGlobClaim(
            issue_id="401",
            owned_globs=("fractalpus/board_cells/*.py",),
        ),
        WaveGlobClaim(
            issue_id="402",
            owned_globs=("fractalpus/board_cells/audit_*.py",),
        ),
    ])

    assert report.disjoint is False
    assert len(report.conflicts) == 1
    assert report.conflicts[0].kind == "wildcard_overlap"


def test_non_overlapping_wildcards_pass() -> None:
    assert (
        classify_glob_conflict(
            "fractalpus/board_cells/*.py",
            "tests/*.py",
        )
        is None
    )
    assert classify_glob_conflict("*.py", "*.md") is None

    report = verify_wave_disjointness([
        WaveGlobClaim(issue_id="501", owned_globs=("fractalpus/board_cells/*.py",)),
        WaveGlobClaim(issue_id="502", owned_globs=("tests/*.py",)),
        WaveGlobClaim(issue_id="503", owned_globs=("*.md",)),
    ])
    assert report.disjoint is True
    assert report.conflicts == ()


def test_normalize_claim_glob_sanitizes_prefixes_quotes_punctuation_and_slashes() -> None:
    assert (
        normalize_claim_glob("  `new-module: fractalpus\\board_cells\\verifier.py`,  ")
        == "fractalpus/board_cells/verifier.py"
    )
    assert (
        normalize_claim_glob("NEW-MODULE:   ./tests\\test_alpha.py;:")
        == "tests/test_alpha.py"
    )
    assert normalize_claim_glob('"fractalpus/board_cells/audit_and_pr.py",') == (
        "fractalpus/board_cells/audit_and_pr.py"
    )


def test_normalize_claim_glob_rejects_invalid_and_absolute_paths() -> None:
    synthetic_win_abs = "X:" + "\\" + "repo" + "\\" + "secret.py"
    for bad in ("", "   ", "../foo.py", "fractalpus/../secret.py", "/etc/passwd", synthetic_win_abs):
        with pytest.raises(ValueError):
            normalize_claim_glob(bad)


def test_parse_owned_globs_from_markdown_prefers_explicit_sections_only() -> None:
    body = (
        "## Background\n"
        "Previously touched `fractalpus/unrelated/ignored.py` and `README.md`.\n\n"
        "## Owned Globs\n"
        "- `new-module: fractalpus\\board_cells\\wave_disjointness_verifier.py`,\n"
        "* fractalpus/board_cells/audit_and_pr.py;\n"
        "1. `fractalpus/board_cells/WAVE_DISJOINTNESS_VERIFIER.py`\n\n"
        "## Verification Notes\n"
        "Ran pytest on `tests/unrelated_other.py`.\n\n"
        "## Strict Owned Globs\n"
        "- `tests/test_fi1_wave_disjointness_verifier.py`\n"
    )

    globs = parse_owned_globs_from_markdown(body)

    assert globs == [
        "fractalpus/board_cells/wave_disjointness_verifier.py",
        "fractalpus/board_cells/audit_and_pr.py",
        "tests/test_fi1_wave_disjointness_verifier.py",
    ]


def test_parse_owned_globs_from_markdown_falls_back_when_no_explicit_heading() -> None:
    body = "This issue modifies `fractalpus/board_cells/audit_and_pr.py` and `docs/guide.md`."
    globs = parse_owned_globs_from_markdown(body)
    assert "fractalpus/board_cells/audit_and_pr.py" in globs
    assert "docs/guide.md" in globs


def test_invalid_traversal_and_absolute_paths_fail_closed() -> None:
    synthetic_win_abs = "Z:" + "\\" + "outside" + "\\" + "file.py"
    issues = [
        {
            "number": 601,
            "title": "Traversal attempt",
            "owned_globs": ["../foo.py", "fractalpus/board_cells/ok.py"],
        },
        {
            "number": 602,
            "title": "Absolute path attempt",
            "owned_globs": ["/abs/path.py", synthetic_win_abs],
        },
        {
            "number": 603,
            "title": "Clean claim",
            "owned_globs": ["tests/clean_file.py"],
        },
    ]

    report_closed = verify_wave_disjointness(issues, fail_closed_on_invalid=True)
    assert report_closed.disjoint is False
    assert "601" in report_closed.invalid_claims
    assert "602" in report_closed.invalid_claims
    assert "603" not in report_closed.invalid_claims
    assert any(c.kind == "invalid_glob" and c.issue_a == "601" for c in report_closed.conflicts)
    assert any(c.kind == "invalid_glob" and c.issue_a == "602" for c in report_closed.conflicts)

    report_permissive = verify_wave_disjointness(issues, fail_closed_on_invalid=False)
    assert report_permissive.disjoint is True
    assert report_permissive.conflicts == ()


def test_claim_from_issue_dict_explicit_fields_override_body_and_deduplicate() -> None:
    issue = {
        "number": 707,
        "wave": "wave-7",
        "epic": "700",
        "title": "Explicit override",
        "owned_globs": [
            "fractalpus/board_cells/alpha.py",
            "new-module: fractalpus\\board_cells\\ALPHA.py",
        ],
        "body": "## Owned Globs\n- `fractalpus/board_cells/should_not_appear.py`\n",
    }

    claim = claim_from_issue_dict(issue)

    assert claim.issue_id == "707"
    assert claim.wave_id == "wave-7"
    assert claim.epic_id == "700"
    assert claim.owned_globs == ("fractalpus/board_cells/alpha.py",)
    assert claim.invalid_globs == ()
    assert claim.to_dict()["issue_id"] == "707"


def test_duplicate_issue_id_does_not_create_spurious_self_conflict() -> None:
    claims = [
        WaveGlobClaim(
            issue_id="808",
            owned_globs=("fractalpus/board_cells/audit_and_pr.py",),
            wave_id="w-self",
        ),
        WaveGlobClaim(
            issue_id="808",
            owned_globs=("fractalpus/board_cells/audit_and_pr.py",),
            wave_id="w-self",
        ),
    ]

    report = verify_wave_disjointness(claims)

    assert report.disjoint is True
    assert report.conflicts == ()
    assert len(report.checked_claims) == 2


def test_audit_wave_disjointness_integration_disjoint_and_conflicting() -> None:
    disjoint_issues = [
        {
            "number": 901,
            "title": "Builder",
            "body": "## Owned Globs\n- `fractalpus/board_cells/alpha.py`\n",
        },
        {
            "number": 902,
            "title": "Verifier",
            "body": "## Owned Globs\n- `tests/test_alpha.py`\n",
        },
    ]
    ok_report = audit_wave_disjointness(disjoint_issues, wave_id="w-int", epic_id="900")
    assert isinstance(ok_report, DisjointnessAuditReport)
    assert ok_report.disjoint is True
    _assert_valid_iso_utc(ok_report.timestamp_utc)
    ok_dict = ok_report.to_dict()
    assert ok_dict["ok"] is True
    assert ok_dict["conflict_count"] == 0
    assert ok_dict["checked_count"] == 2

    conflicting_issues = [
        {
            "number": 903,
            "title": "Writer A",
            "body": "## Owned Globs\n- `fractalpus/board_cells/shared.py`\n",
        },
        {
            "number": 904,
            "title": "Writer B",
            "body": "## Owned Globs\n- `fractalpus/board_cells/**`\n",
        },
    ]
    bad_report = audit_wave_disjointness(conflicting_issues, wave_id="w-int", epic_id="900")
    assert bad_report.disjoint is False
    assert len(bad_report.conflicts) == 1
    assert bad_report.conflicts[0].kind == "directory_prefix"
    bad_dict = bad_report.to_dict()
    assert bad_dict["disjoint"] is False
    assert bad_dict["ok"] is False
    assert bad_dict["conflict_count"] == 1


def test_cmd_audit_check_disjoint_attaches_report_and_fails_strict(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    conflicting_issues = [
        {
            "number": 11,
            "title": "A",
            "body": "## Owned Globs\n- `fractalpus/board_cells/dup.py`\n",
            "labels": [],
            "state": "OPEN",
        },
        {
            "number": 12,
            "title": "B",
            "body": "## Owned Globs\n- `fractalpus/board_cells/dup.py`\n",
            "labels": [],
            "state": "OPEN",
        },
    ]

    prev_facade = get_facade_module()
    fake_facade = SimpleNamespace(
        resolve_repo=lambda repo: "owner/repo",
        _fetch_audit_data=lambda repo: (conflicting_issues, [], []),
    )
    set_facade_module(fake_facade)
    monkeypatch.setattr(
        "fractalpus.board_cells.audit_and_pr.emit_board_decision_receipt",
        lambda **kwargs: None,
    )

    args = argparse.Namespace(
        repo="owner/repo",
        ops_dir="",
        stale_hours=24.0,
        strict=True,
        semantic=False,
        summary=False,
        json=True,
        check_disjoint=True,
    )

    try:
        exit_code = cmd_audit(args)
    finally:
        set_facade_module(prev_facade)
    output = json.loads(capsys.readouterr().out)

    assert exit_code == 1
    assert output["strict_failed"] is True
    assert "wave_disjointness" in output
    assert output["wave_disjointness"]["disjoint"] is False
    assert output["wave_disjointness"]["conflict_count"] == 1
    assert output["wave_disjointness"]["conflicts"][0]["kind"] == "exact"


def test_cmd_audit_without_check_disjoint_omits_wave_disjointness(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prev_facade = get_facade_module()
    fake_facade = SimpleNamespace(
        resolve_repo=lambda repo: "owner/repo",
        _fetch_audit_data=lambda repo: ([], [], []),
    )
    set_facade_module(fake_facade)
    monkeypatch.setattr(
        "fractalpus.board_cells.audit_and_pr.emit_board_decision_receipt",
        lambda **kwargs: None,
    )

    args = argparse.Namespace(
        repo="owner/repo",
        ops_dir="",
        stale_hours=24.0,
        strict=True,
        semantic=False,
        summary=False,
        json=True,
        check_disjoint=False,
    )

    try:
        exit_code = cmd_audit(args)
    finally:
        set_facade_module(prev_facade)
    output = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert "wave_disjointness" not in output
