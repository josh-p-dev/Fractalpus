"""Tests for W18o: wiring borax_stub_audit into org_vitals and --assert-live gate."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import borax_stub_audit  # noqa: E402
import org_vitals  # noqa: E402


def _make_borax_report(*, p0_count: int = 0, p1_count: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        summary={
            "total_modules": 10,
            "wired_live": 9,
            "dead_shelfware": 1,
            "p0_count": p0_count,
            "p1_count": p1_count,
            "alarms_by_class": {"DEAD_SHELFWARE_ENGINE": p1_count} if p1_count else {},
        }
    )


def test_org_vitals_includes_borax_stub_audit_summary(tmp_path: Path) -> None:
    fake_report = _make_borax_report(p0_count=0, p1_count=1)
    with patch.object(borax_stub_audit, "run_borax_stub_audit", return_value=fake_report):
        report = org_vitals.run_vitals(repo_root=tmp_path, fast_local_only=True)

    summary = report.get("borax_stub_audit") or report.get("checks", {}).get("borax_stub_audit")
    assert isinstance(summary, dict)
    for key in (
        "total_modules",
        "wired_live",
        "dead_shelfware",
        "p0_count",
        "p1_count",
        "alarms_by_class",
    ):
        assert key in summary, f"Missing key {key!r} in borax_stub_audit summary"
    assert summary["total_modules"] == 10
    assert summary["wired_live"] == 9
    assert summary["dead_shelfware"] == 1
    assert summary["p0_count"] == 0
    assert summary["p1_count"] == 1


def test_org_vitals_emits_critical_alarm_and_fails_closed_on_p0(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_report = _make_borax_report(p0_count=2, p1_count=0)
    with patch.object(borax_stub_audit, "run_borax_stub_audit", return_value=fake_report):
        report = org_vitals.run_vitals(repo_root=tmp_path, fast_local_only=True)
        alarms = report.get("alarms", [])
        critical_borax = [
            a
            for a in alarms
            if str(a.get("severity", "")).lower() == "critical"
            and "borax" in str(a.get("code", "")).lower()
        ]
        assert critical_borax, f"Expected critical borax alarm, got: {alarms}"
        assert org_vitals._has_failing_alarm(alarms) is True

        rc = org_vitals.main(["--repo-root", str(tmp_path), "--assert-live", "--json"])
        assert rc == 1
        out = json.loads(capsys.readouterr().out)
        assert out["checks"]["borax_stub_audit"]["p0_count"] == 2
