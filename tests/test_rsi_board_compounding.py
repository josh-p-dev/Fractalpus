"""Unit tests for Issue #1329: GitHub Board Drift Gate & Failure-to-Gate Scar Sync."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from hooks import session_start
from scripts import invoke_astra_portable as astra
from scripts import org_vitals


def _make_receipt(exit_code: int = 0) -> astra.PortableAstraReceipt:
    return astra.PortableAstraReceipt(
        mode="audit",
        model="gpt-6.3-astra",
        effort="medium",
        codex_exe="codex",
        cwd="/tmp/repo",
        exit_code=exit_code,
        elapsed_s=1.23,
        session_id="sess-abc-123",
        output_path=None,
        output_bytes=42,
        output_sha256="deadbeef",
        log_path=None,
        argv=[],
    )


def test_summarize_astra_findings_prefers_bullets_and_clamps() -> None:
    text = "Intro line\n- P1: missing cache check\n- P2: doc typo\nTail line"
    summary = astra._summarize_astra_findings(text, max_chars=200)
    assert "P1: missing cache check" in summary
    assert "P2: doc typo" in summary

    long_summary = astra._summarize_astra_findings("- " + ("x" * 600), max_chars=80)
    assert len(long_summary) <= 80


def test_detect_shift_card_issue(tmp_path: Path) -> None:
    assert astra._detect_shift_card_issue(tmp_path) is None
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "SHIFT_CARD.json").write_text(json.dumps({"ticket_issue": "1329"}), encoding="utf-8")
    assert astra._detect_shift_card_issue(tmp_path) == 1329
    assert astra._parse_astra_verdict("## Verdict — FAIL\n- P1: bug", 0) == "FAIL"
    assert astra._parse_astra_verdict("## Verdict — PASS\n- clean", 0) == "PASS"
    assert astra._parse_astra_verdict("some neutral text", 0) == "UNKNOWN"
    assert astra._parse_astra_verdict("## Verdict — PASS", 1) == "FAIL"
    (ops / "SHIFT_CARD.json").write_text("{bad json", encoding="utf-8")
    with mock.patch.object(astra, "pcp_engine", None):
        assert astra._detect_shift_card_issue(tmp_path) is None


def test_post_astra_gh_receipt_success_and_fail_open(tmp_path: Path) -> None:
    receipt = _make_receipt(exit_code=0)
    captured: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        captured.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with mock.patch.object(astra.subprocess, "run", side_effect=fake_run):
        ok = astra._post_astra_gh_receipt(
            1329,
            receipt=receipt,
            output_text="- PASS: no P0/P1 findings",
            rsi_epic=317,
            cwd=tmp_path,
        )
    assert ok is True
    assert captured and captured[0][:4] == ["gh", "issue", "comment", "1329"]
    body = captured[0][5]
    assert "PASS" in body
    assert "medium" in body
    assert "sess-abc-123" in body
    assert "#317" in body

    # Fail-open on OSError, TimeoutExpired, and non-zero rc
    with mock.patch.object(astra.subprocess, "run", side_effect=OSError("gh missing")):
        assert astra._post_astra_gh_receipt(1329, receipt=receipt, output_text="", cwd=tmp_path) is False
    with mock.patch.object(
        astra.subprocess, "run", side_effect=subprocess.TimeoutExpired("gh", 15)
    ):
        assert astra._post_astra_gh_receipt(1329, receipt=receipt, output_text="", cwd=tmp_path) is False
    with mock.patch.object(
        astra.subprocess,
        "run",
        return_value=subprocess.CompletedProcess(["gh"], 1, stdout="", stderr="offline"),
    ):
        assert astra._post_astra_gh_receipt(1329, receipt=_make_receipt(1), output_text="- FAIL", cwd=tmp_path) is False


def test_parse_board_audit_payload_and_cache(tmp_path: Path) -> None:
    sample = {
        "summary": {
            "total_findings": 34,
            "by_kind": {
                "stale_in_progress": 12,
                "mega_epic_starvation": 2,
                "mega_epic_close_readiness": 10,
                "mega_epic_unlinked_epic": 6,
            },
        },
        "findings": [],
    }
    parsed = org_vitals._parse_board_audit_payload(sample)
    assert parsed["schema"] == org_vitals.BOARD_AUDIT_CACHE_SCHEMA
    assert parsed["stale_in_progress"] == 12
    assert parsed["starved_mega_epics"] == 2
    assert parsed["mega_epic_close_readiness"] == 10
    assert parsed["mega_epic_unlinked_epic"] == 6
    assert parsed["total_findings"] == 34

    # run_audit=True writes cache and emits alarms
    proc = subprocess.CompletedProcess(["python"], 0, stdout=json.dumps(sample), stderr="")
    with mock.patch.object(org_vitals.subprocess, "run", return_value=proc):
        result = org_vitals.check_board_drift(tmp_path, run_audit=True)
    cache_file = tmp_path / ".ops" / "board_audit_cache.json"
    assert cache_file.is_file()
    codes = {a["code"] for a in result["alarms"]}
    assert "BOARD_STALE_IN_PROGRESS" in codes
    assert "BOARD_MEGA_EPIC_STARVED" in codes

    # Offline run_audit=True fails open to existing cache
    with mock.patch.object(org_vitals.subprocess, "run", side_effect=OSError("offline")):
        fallback = org_vitals.check_board_drift(tmp_path, run_audit=True)
    assert fallback["cache"]["stale_in_progress"] == 12

    # run_audit=False reads cache without subprocess
    with mock.patch.object(org_vitals.subprocess, "run") as spy:
        cached = org_vitals.check_board_drift(tmp_path, run_audit=False)
    spy.assert_not_called()
    assert cached["cache"]["total_findings"] == 34


def test_session_start_board_audit_cache_reader(tmp_path: Path) -> None:
    assert session_start._read_board_audit_cache(tmp_path) is None
    assert session_start.format_board_audit_digest(None) == ""
    assert (
        session_start.format_board_audit_digest(
            {"stale_in_progress": 0, "starved_mega_epics": 0, "total_findings": 0}
        )
        == ""
    )

    ops = tmp_path / ".ops"
    ops.mkdir()
    cache = {
        "schema": session_start.BOARD_AUDIT_CACHE_SCHEMA,
        "stale_in_progress": 12,
        "starved_mega_epics": 2,
        "total_findings": 34,
    }
    (ops / "board_audit_cache.json").write_text(json.dumps(cache), encoding="utf-8")
    loaded = session_start._read_board_audit_cache(tmp_path)
    assert loaded is not None
    digest = session_start.format_board_audit_digest(loaded)
    assert "[BOARD DRIFT]" in digest
    assert "stale_in_progress=12" in digest
    assert "starved_mega_epics=2" in digest
    assert "total=34" in digest


def test_persistent_mega_epic_not_treated_as_close_noise() -> None:
    sample = {
        "summary": {
            "total_findings": 2,
            "by_kind": {
                "merged_pr_unclosed_issue": 1,
                "mega_epic_close_readiness": 1,
            },
        },
        "findings": [
            {
                "kind": "merged_pr_unclosed_issue",
                "issue": 1227,
                "title": "[MEGA-EPIC R] RSI Loop",
                "labels": ["type:mega-epic"],
            },
            {
                "kind": "mega_epic_close_readiness",
                "issue": 346,
                "title": "[MEGA-EPIC] Core",
                "labels": [{"name": "type:mega-epic"}],
            },
        ],
    }
    parsed = org_vitals._parse_board_audit_payload(sample)
    assert parsed["suppressed_mega_epic_closes"] == 1
    assert parsed["mega_epic_close_readiness"] == 0
    assert parsed["starved_mega_epics"] == 1
    assert "fractalpus board create --epic" in org_vitals.get_remediation_hint(
        "BOARD_MEGA_EPIC_STARVED"
    )

