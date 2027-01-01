"""Adversarial tests for BT-2 #8265: hollow-spec audit detector & board enrich CLI."""
from __future__ import annotations

import argparse
import json

import pytest

from fractalpus.board_cells import audit_and_pr
from fractalpus.board_cells.drift_analysis import analyze_board_drift
from fractalpus.board_cells.drift_helpers import (
    MEGA_EPIC_FINDING_KINDS,
    QUALITY_FINDING_KINDS,
)


def test_mega_epic_finding_kinds_length_preserved() -> None:
    """Quality finding kinds stay separate from legacy MEGA_EPIC_FINDING_KINDS."""
    assert len(MEGA_EPIC_FINDING_KINDS) >= 8
    assert set(QUALITY_FINDING_KINDS).isdisjoint(MEGA_EPIC_FINDING_KINDS)
    assert QUALITY_FINDING_KINDS == ("issue_hollow_spec", "living_memory_missing")


def test_audit_flags_hollow_open_issue_with_enrich_remediation() -> None:
    """Thin stub issue (bare file list + 'pytest passes') emits issue_hollow_spec."""
    hollow_issue = {
        "number": 8153,
        "title": "Fix widget parser",
        "state": "OPEN",
        "labels": [{"name": "level:L2"}],
        "body": "Files:\n- foo.py\n- bar.py\npytest passes",
    }
    report = analyze_board_drift([hollow_issue], repo="josh-p-dev/Fractalpus")
    hollow_findings = [
        f for f in report["findings"] if f["kind"] == "issue_hollow_spec"
    ]
    assert len(hollow_findings) == 1
    assert hollow_findings[0]["issue_number"] == 8153
    assert (
        hollow_findings[0]["remediation"]
        == "fractalpus board enrich -R josh-p-dev/Fractalpus --issue 8153"
    )
    assert report["summary"]["by_kind"]["issue_hollow_spec"] == 1


def test_audit_flags_closed_issue_without_living_memory() -> None:
    """Closed issue with only 'PR #123' emits living_memory_missing; structured passes."""
    bad_closed = {
        "number": 9001,
        "title": "Closed without memory",
        "state": "CLOSED",
        "labels": [{"name": "level:L2"}],
        "body": "## Context\nDetails\n\n## Acceptance Criteria\n- [ ] done",
        "comments": [{"body": "PR #123"}],
    }
    good_closed = {
        "number": 9002,
        "title": "Closed with living memory",
        "state": "CLOSED",
        "labels": [{"name": "level:L2"}],
        "body": "## Context\nDetails\n\n## Acceptance Criteria\n- [ ] done",
        "comments": [
            {
                "body": (
                    "## Living Memory Update\n"
                    "- **Decisions Made:** Kept S0 fallback independent.\n"
                    "- **Surprises / Scars:** None.\n"
                    "- **Behavioral Verification:** pytest passed.\n"
                    "- **Drift Check:** Clean.\n"
                )
            }
        ],
    }
    report = analyze_board_drift(
        [],
        closed_issues=[bad_closed, good_closed],
        repo="josh-p-dev/Fractalpus",
    )
    lm_findings = [
        f for f in report["findings"] if f["kind"] == "living_memory_missing"
    ]
    assert [f["issue_number"] for f in lm_findings] == [9001]
    assert report["summary"]["by_kind"]["living_memory_missing"] == 1


def test_board_enrich_dry_run_and_airlock(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--dry-run previews markdown with zero GitHub mutation and blocks on airlock."""
    gh_calls: list[list[str]] = []

    def fake_run_gh(argv: list[str]) -> str:
        gh_calls.append(list(argv))
        return json.dumps({
            "number": 8265,
            "title": "Hollow ticket",
            "body": "Files: a.py\npytest passes",
            "labels": [{"name": "level:L3"}],
            "state": "OPEN",
        })

    monkeypatch.setattr(audit_and_pr, "run_gh", fake_run_gh)
    monkeypatch.setattr(audit_and_pr, "resolve_repo", lambda _r="": "josh-p-dev/Fractalpus")

    args = argparse.Namespace(repo="josh-p-dev/Fractalpus", issue=8265, dry_run=True, apply=False)
    rc = audit_and_pr.cmd_enrich(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert payload["applied"] is False
    assert "## Context & Problem Statement" in payload["enriched_body"]
    assert all("edit" not in call for call in gh_calls)

    # Now inject a synthetic secret token via string concatenation and verify airlock blocks.
    fake_secret = "gh" + "p_" + ("A1b2C3d4E5f6G7h8")
    monkeypatch.setattr(
        audit_and_pr,
        "enrich_issue_spec_s2",
        lambda *_a, **_kw: {"ok": True, "enriched_body": f"Leak: {fake_secret}", "gear_used": "S2_test"},
    )
    rc_blocked = audit_and_pr.cmd_enrich(args)
    assert rc_blocked == 2
    blocked_payload = json.loads(capsys.readouterr().out)
    assert blocked_payload["ok"] is False
    assert blocked_payload["blocked_by"] == "github_airlock"
