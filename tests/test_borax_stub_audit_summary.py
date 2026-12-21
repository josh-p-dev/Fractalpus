"""Tests for CLI output modes of scripts/borax_stub_audit.py."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HELPER_PATH = _REPO_ROOT / "scripts" / "_sibling_loader.py"
_HELPER_MOD = sys.modules.get("_sibling_loader")
if _HELPER_MOD is None:
    _HELPER_SPEC = importlib.util.spec_from_file_location("_sibling_loader", _HELPER_PATH)
    assert _HELPER_SPEC is not None and _HELPER_SPEC.loader is not None
    _HELPER_MOD = importlib.util.module_from_spec(_HELPER_SPEC)
    sys.modules["_sibling_loader"] = _HELPER_MOD
    _HELPER_SPEC.loader.exec_module(_HELPER_MOD)

borax_stub_audit = _HELPER_MOD.load_sibling_module("borax_stub_audit", base_dir=_REPO_ROOT / "scripts")


def _make_clean_repo(root: Path) -> Path:
    pkg = root / "fractalpus"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "cli.py").write_text(
        "from fractalpus import good_mod\n\ndef main() -> int:\n    return good_mod.run()\n",
        encoding="utf-8",
    )
    (pkg / "good_mod.py").write_text(
        "def run() -> int:\n    return 0\n",
        encoding="utf-8",
    )
    return root


def _make_alarm_repo(root: Path) -> Path:
    _make_clean_repo(root)
    pkg = root / "fractalpus"
    (pkg / "cli.py").write_text(
        "from fractalpus import good_mod, stub_mod\n\n"
        "def main() -> int:\n    return good_mod.run() + stub_mod.run()\n",
        encoding="utf-8",
    )
    (pkg / "stub_mod.py").write_text(
        "def run() -> int:\n    raise NotImplementedError('todo')\n",
        encoding="utf-8",
    )
    return root


@pytest.fixture
def clean_repo(tmp_path: Path) -> Path:
    return _make_clean_repo(tmp_path / "clean_repo")


@pytest.fixture
def alarm_repo(tmp_path: Path) -> Path:
    return _make_alarm_repo(tmp_path / "alarm_repo")


def test_summary_clean_repo(clean_repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = borax_stub_audit.main(["--repo-root", str(clean_repo), "--summary"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Borax Stub Audit Summary (" in out
    assert "Alarms: 0 (P0=0, P1=0)" in out
    assert "Categories: none" in out
    assert "good_mod.py" not in out


def test_summary_alarm_repo(alarm_repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = borax_stub_audit.main(["--repo-root", str(alarm_repo), "--summary"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Borax Stub Audit Summary (" in out
    assert "Alarms: 1 (P0=1, P1=0)" in out
    assert "Categories:" in out
    assert "STUB_HANDLER_IN_PROD: 1" in out
    assert "Affected files (1):" in out
    assert "fractalpus/stub_mod.py: 1" in out
    assert "good_mod.py" not in out


def test_json_clean_and_alarm_repo(
    clean_repo: Path,
    alarm_repo: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc_clean = borax_stub_audit.main(["--repo-root", str(clean_repo), "--json"])
    assert rc_clean == 0
    clean_data = json.loads(capsys.readouterr().out)
    assert "wiring_scorecard" in clean_data
    assert "alarms" in clean_data
    assert clean_data["alarms"] == []
    assert clean_data["summary"]["total_alarms"] == 0

    rc_alarm = borax_stub_audit.main(["--repo-root", str(alarm_repo), "--json"])
    assert rc_alarm == 0
    alarm_data = json.loads(capsys.readouterr().out)
    assert "wiring_scorecard" in alarm_data
    assert "alarms" in alarm_data
    assert len(alarm_data["alarms"]) == 1
    assert alarm_data["alarms"][0]["alarm_class"] == "STUB_HANDLER_IN_PROD"
    assert alarm_data["alarms"][0]["path"] == "fractalpus/stub_mod.py"


def test_json_summary_clean_repo(
    clean_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = borax_stub_audit.main(["--repo-root", str(clean_repo), "--json", "--summary"])
    assert rc == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert len(lines) == 1
    assert len(out.encode("utf-8")) < 2048
    data = json.loads(lines[0])
    assert set(data.keys()) == {"affected_files", "repo_name", "schema_version", "summary"}
    assert "wiring_scorecard" not in data
    assert "alarms" not in data
    assert data["repo_name"] == "clean_repo"
    assert data["affected_files"] == {}
    assert data["summary"]["total_alarms"] == 0


def test_json_summary_alarm_repo(
    alarm_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = borax_stub_audit.main(["--repo-root", str(alarm_repo), "--json", "--summary"])
    assert rc == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert len(lines) == 1
    assert len(out.encode("utf-8")) < 2048
    data = json.loads(lines[0])
    assert set(data.keys()) == {"affected_files", "repo_name", "schema_version", "summary"}
    assert "wiring_scorecard" not in data
    assert "alarms" not in data
    assert data["repo_name"] == "alarm_repo"
    assert data["affected_files"] == {"fractalpus/stub_mod.py": 1}
    assert data["summary"]["total_alarms"] == 1
    assert data["summary"]["p0_count"] == 1


def test_default_output_clean_and_alarm_repo(
    clean_repo: Path,
    alarm_repo: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc_clean = borax_stub_audit.main(["--repo-root", str(clean_repo)])
    assert rc_clean == 0
    clean_out = capsys.readouterr().out
    assert "Borax Stub Audit (" in clean_out
    assert "Modules:" in clean_out
    assert "Alarms: 0 (P0=0, P1=0)" in clean_out

    rc_alarm = borax_stub_audit.main(["--repo-root", str(alarm_repo)])
    assert rc_alarm == 0
    alarm_out = capsys.readouterr().out
    assert "Borax Stub Audit (" in alarm_out
    assert "Alarms: 1 (P0=1, P1=0)" in alarm_out
    assert "[P0] STUB_HANDLER_IN_PROD fractalpus/stub_mod.py:" in alarm_out


def test_empty_repo_returns_skipped_cleanly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()
    report = borax_stub_audit.run_borax_stub_audit(empty_repo)
    assert report.wiring_scorecard == ()
    assert report.alarms == ()
    assert report.summary["status"] == "skipped"
    assert report.summary["reason"] == "no_scannable_files"
    assert report.summary["total_modules"] == 0
    assert report.summary["total_alarms"] == 0
    assert report.summary["p0_count"] == 0
    assert report.summary["p1_count"] == 0

    rc = borax_stub_audit.main(["--repo-root", str(empty_repo), "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["alarms"] == []
    assert data["summary"]["status"] == "skipped"
    assert data["summary"]["total_alarms"] == 0
