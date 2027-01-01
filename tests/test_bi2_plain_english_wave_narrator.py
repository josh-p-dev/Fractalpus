"""Behavioral tests for the zero-jargon plain-English wave narrator (BI-2 #8175)."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.humanizer.mission_control_narrator import narrate_mission_control
from fractalpus.humanizer.plain_english_wave_narrator import (
    WaveNarrationReport,
    narrate_wave_plain_english,
    write_wave_narration_report,
)


def test_translates_pr_ci_worktree_and_blocker_telemetry() -> None:
    report = narrate_wave_plain_english(
        {
            "wave_name": "Wave BI",
            "prs": [
                {"number": 8175, "title": "Plain English narrator", "status": "merged"},
                {"number": 8177, "title": "Cockpit summary", "status": "in_review"},
            ],
            "ci_runs": [
                {"name": "Unit tests", "conclusion": "success"},
                {"name": "Lint checks", "conclusion": "failure", "summary": "missing import"},
            ],
            "worktrees": [
                {"branch": "feat/bi2-8175", "status": "clean"},
                {"branch": "feat/bi3-8177", "status": "dirty"},
            ],
            "blockers": [
                {"scope": "BI-3", "reason": "Waiting on review signoff"},
            ],
        }
    )

    assert isinstance(report, WaveNarrationReport)
    text = report.render_plain_text()
    assert "Wave BI: 2 pull request(s) (1 merged)" in report.headline
    assert "2 check(s) (1 passing, 1 needing attention)" in report.headline
    assert "2 workspace(s)" in report.headline
    assert "1 blocker(s)" in report.headline
    assert "#8175 Plain English narrator (merged)." in text
    assert "#8177 Cockpit summary (in review)." in text
    assert "Unit tests: passing checks." in text
    assert "Lint checks: needs attention — missing import" in text
    assert "feat/bi2-8175: clean." in text
    assert "feat/bi3-8177: has local changes." in text
    assert "BI-3: Waiting on review signoff" in text
    assert report.redaction_receipt["zero_raw_leaks"] is True


def test_redacts_paths_uuids_secrets_and_emails() -> None:
    win_path = "C:" + "\\Users\\sample_user\\repo\\file.py"
    posix_path = "/" + "home/sample_user/work/app.py"
    fake_uuid = "12345678-1234-5678-1234-567812345678"
    fake_token = "ghp_" + "A1b2C3d4E5f6G7h8"
    fake_email = "operator" + "@example.com"

    report = narrate_wave_plain_english(
        {
            "wave_name": "Security Wave",
            "prs": [{"number": 101, "title": f"Fix {win_path} and {posix_path}", "status": "open"}],
            "ci_runs": [{"name": f"Run {fake_uuid}", "status": "running", "detail": f"token={fake_token}"}],
            "worktrees": [{"path": posix_path, "status": "clean", "note": f"owner {fake_email}"}],
            "blockers": [f"Contact {fake_email} about {fake_uuid}"],
        }
    )

    text = report.render_plain_text()
    assert win_path not in text
    assert posix_path not in text
    assert fake_uuid not in text
    assert fake_token not in text
    assert fake_email not in text
    assert report.redaction_receipt["zero_raw_leaks"] is True
    assert report.redaction_receipt["total_redactions"] >= 4


def test_empty_telemetry_reports_no_updates_honestly() -> None:
    report = narrate_wave_plain_english({})
    text = report.render_plain_text()

    assert report.headline == "Wave: no updates reported."
    assert "No pull request updates reported." in text
    assert "No check updates reported." in text
    assert "No workspace updates reported." in text
    assert "No blockers reported." in text
    assert report.counts["prs"] == 0
    assert report.counts["merged_prs"] == 0
    assert report.counts["passing_ci"] == 0
    assert report.redaction_receipt["zero_raw_leaks"] is True


def test_mission_control_narrator_wires_wave_telemetry() -> None:
    without_wave = narrate_mission_control({"title": "Ops"})
    assert "Wave Updates:" not in without_wave.summary

    with_wave = narrate_mission_control(
        {
            "title": "Ops",
            "wave_telemetry": {
                "wave_name": "Wave BI",
                "prs": [{"number": 8175, "title": "Wave narrator", "status": "merged"}],
                "ci_runs": [{"name": "Tests", "conclusion": "passed"}],
            },
        }
    )
    assert "Wave Updates:" in with_wave.summary
    assert "Wave BI: 1 pull request(s) (1 merged)" in with_wave.summary
    assert "#8175 Wave narrator (merged)." in with_wave.summary
    assert "Tests: passing checks." in with_wave.summary
    assert with_wave.redaction_receipt["zero_raw_leaks"] is True


def test_write_wave_narration_report_persists_atomically(tmp_path: Path) -> None:
    report = narrate_wave_plain_english(
        {"wave_name": "Persist Wave", "prs": [{"number": 9, "title": "Save report", "status": "merged"}]}
    )
    out = tmp_path / "nested" / "wave_report.json"
    written = write_wave_narration_report(report, out)

    assert written == out
    assert out.exists()
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["headline"] == report.headline
    assert payload["summary"] == report.summary
    assert payload["counts"]["merged_prs"] == 1
