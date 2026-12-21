"""Unit tests for org_vitals --only-warnings compact filter flag."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import org_vitals


def _sample_mixed_report() -> dict[str, object]:
    return {
        "status": "alarm",
        "health_state": "degraded",
        "elapsed_ms": 12.3,
        "alarms": [
            {"code": "WARN_A", "severity": "warning", "detail": "warning detail"},
            {"code": "ALARM_B", "severity": "alarm", "detail": "alarm detail"},
            {"code": "ERR_C", "severity": "error", "detail": "error detail"},
            {"code": "CRIT_D", "severity": "critical", "detail": "critical detail"},
            {"code": "DEG_E", "severity": "degraded", "detail": "degraded detail"},
            {"code": "INFO_F", "severity": "info", "detail": "info detail"},
            {"code": "ADV_G", "severity": "advisory", "detail": "advisory detail"},
            {"code": "OK_H", "severity": "ok", "detail": "ok detail"},
        ],
        "remediation_hints": {
            "WARN_A": "fix warn",
            "ALARM_B": "fix alarm",
            "INFO_F": "ignore info",
            "ADV_G": "ignore advisory",
        },
    }


def _sample_advisory_only_report() -> dict[str, object]:
    return {
        "status": "alarm",
        "health_state": "healthy",
        "elapsed_ms": 5.0,
        "alarms": [
            {"code": "ADV_1", "severity": "advisory", "detail": "just advisory"},
            {"code": "INFO_2", "severity": "info", "detail": "just info"},
            {"code": "OK_3", "severity": "ok", "detail": "all good"},
        ],
        "remediation_hints": {
            "ADV_1": "optional hint",
            "INFO_2": "info hint",
        },
    }


def test_filter_report_warnings_keeps_warning_and_higher() -> None:
    report = _sample_mixed_report()
    filtered = org_vitals.filter_report_warnings(report)

    assert filtered["status"] == "alarm"
    assert [a["code"] for a in filtered["alarms"]] == [
        "WARN_A",
        "ALARM_B",
        "ERR_C",
        "CRIT_D",
        "DEG_E",
    ]
    assert filtered["remediation_hints"] == {
        "WARN_A": "fix warn",
        "ALARM_B": "fix alarm",
    }
    # Original report is not mutated.
    assert len(report["alarms"]) == 8


def test_filter_report_warnings_empty_sets_status_ok() -> None:
    report = _sample_advisory_only_report()
    filtered = org_vitals.filter_report_warnings(report)

    assert filtered["status"] == "ok"
    assert filtered["alarms"] == []
    assert filtered["remediation_hints"] == {}


def test_main_only_warnings_json(monkeypatch, capsys) -> None:
    monkeypatch.setattr(org_vitals, "run_vitals", lambda **_: _sample_mixed_report())
    rc = org_vitals.main(["--only-warnings", "--json"])
    assert rc == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "alarm"
    assert [a["code"] for a in payload["alarms"]] == [
        "WARN_A",
        "ALARM_B",
        "ERR_C",
        "CRIT_D",
        "DEG_E",
    ]
    assert payload["remediation_hints"] == {
        "WARN_A": "fix warn",
        "ALARM_B": "fix alarm",
    }


def test_main_only_warnings_text_mixed_and_advisory_only(monkeypatch, capsys) -> None:
    monkeypatch.setattr(org_vitals, "run_vitals", lambda **_: _sample_mixed_report())
    rc = org_vitals.main(["--only-warnings", "--format", "text"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "WARN_A" in out
    assert "ALARM_B" in out
    assert "INFO_F" not in out
    assert "ADV_G" not in out

    monkeypatch.setattr(org_vitals, "run_vitals", lambda **_: _sample_advisory_only_report())
    rc = org_vitals.main(["--only-warnings", "--format", "text"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "META-RSI VITALS: OK (no alarms)"


def test_main_only_warnings_oneline(monkeypatch, capsys) -> None:
    monkeypatch.setattr(org_vitals, "run_vitals", lambda **_: _sample_mixed_report())
    rc = org_vitals.main(["--only-warnings", "--format", "oneline"])
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert "vitals=ALARM" in out
    assert "alarms=5" in out
    assert "codes=ALARM_B,CRIT_D,DEG_E,ERR_C,WARN_A" in out
    assert "INFO_F" not in out
    assert "ADV_G" not in out


def test_main_only_warnings_json_summary(monkeypatch, capsys) -> None:
    monkeypatch.setattr(org_vitals, "run_vitals", lambda **_: _sample_mixed_report())
    rc = org_vitals.main(["--only-warnings", "--json-summary"])
    assert rc == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "alarm"
    assert summary["alarm_count"] == 5
    assert summary["alarm_codes"] == [
        "ALARM_B",
        "CRIT_D",
        "DEG_E",
        "ERR_C",
        "WARN_A",
    ]
    assert summary["recommended_action"] == "remediate"
