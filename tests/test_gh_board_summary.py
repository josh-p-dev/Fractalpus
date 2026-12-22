"""Standalone unit tests for the --summary compact output flag on scripts/gh_board.py."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._sibling_loader import load_sibling_module

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "gh_board.py"


def _load_gh_board():
    return load_sibling_module("gh_board", base_dir=SCRIPT_PATH.parent, cache_name="gh_board_under_test")


def _sample_board_issues() -> list[dict]:
    return [
        {"number": 1, "title": "Epic One", "labels": [{"name": "type:epic"}], "milestone": None, "url": ""},
        {"number": 2, "title": "Decision Gate", "labels": [{"name": "type:decision"}], "milestone": None, "url": ""},
        {"number": 3, "title": "Active Task", "labels": [{"name": "status:in-progress"}], "milestone": None, "url": ""},
        {"number": 4, "title": "In Review", "labels": [{"name": "status:in-review"}], "milestone": None, "url": ""},
        {"number": 5, "title": "Blocked GPU", "labels": [{"name": "status:blocked-compute"}], "milestone": None, "url": ""},
        {"number": 6, "title": "Ready Task", "labels": [{"name": "status:ready"}], "milestone": None, "url": ""},
    ]


def test_board_summary_text(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load_gh_board()
    monkeypatch.setattr(mod, "resolve_repo", lambda explicit="": "acme/demo")
    monkeypatch.setattr(mod, "_load_org_config", lambda cwd=None: {})
    monkeypatch.setattr(mod, "run_gh", lambda args, stdin_text=None: json.dumps(_sample_board_issues()))

    rc = mod.main(["board", "--summary"])
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if line.strip()]

    assert rc == 0
    assert len(lines) == 1
    assert lines[0] == "[gh_board] repo=acme/demo open=6 epics=1 decisions=1 active=2 ready=1 blocked=1"


def test_board_summary_json(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load_gh_board()
    monkeypatch.setattr(mod, "resolve_repo", lambda explicit="": "acme/demo")
    monkeypatch.setattr(mod, "_load_org_config", lambda cwd=None: {})
    monkeypatch.setattr(mod, "run_gh", lambda args, stdin_text=None: json.dumps(_sample_board_issues()))

    rc = mod.main(["board", "--format", "json", "--summary"])
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if line.strip()]

    assert rc == 0
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert set(data.keys()) == {"repo", "open", "epics", "decisions", "active", "ready", "blocked"}
    assert data == {
        "repo": "acme/demo",
        "open": 6,
        "epics": 1,
        "decisions": 1,
        "active": 2,
        "ready": 1,
        "blocked": 1,
    }


def test_board_default_output_unchanged(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load_gh_board()
    monkeypatch.setattr(mod, "resolve_repo", lambda explicit="": "acme/demo")
    monkeypatch.setattr(mod, "_load_org_config", lambda cwd=None: {})
    monkeypatch.setattr(mod, "run_gh", lambda args, stdin_text=None: json.dumps(_sample_board_issues()))

    assert mod.main(["board"]) == 0
    md_out = capsys.readouterr().out
    assert "# GitHub Swarm Board" in md_out
    assert "## Active Epics (`1`)" in md_out

    assert mod.main(["board", "--format", "json"]) == 0
    json_out = capsys.readouterr().out
    assert "\n" in json_out.strip()
    data = json.loads(json_out)
    assert data["repo"] == "acme/demo"
    assert data["open_count"] == 6
    assert "issues" in data


def test_audit_summary_text_and_strict_rc(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load_gh_board()
    drift_issues = [
        {
            "number": 1,
            "title": "Merged unclosed",
            "state": "OPEN",
            "labels": [{"name": "level:L2"}],
            "body": "Epic #90",
        },
        {
            "number": 90,
            "title": "Wave Epic",
            "state": "OPEN",
            "labels": [{"name": "type:epic"}, {"name": "level:L1"}],
            "body": "",
        },
    ]
    merged_prs = [{"number": 50, "title": "fix: ship #1", "body": "Closes #1"}]
    monkeypatch.setattr(mod, "resolve_repo", lambda explicit="": "acme/demo")
    monkeypatch.setattr(mod, "_fetch_audit_data", lambda repo: (drift_issues, [], merged_prs))

    rc = mod.main(["audit", "--summary", "--strict"])
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if line.strip()]

    assert rc == 1
    assert len(lines) == 1
    assert lines[0] == "[gh_board audit] repo=acme/demo total=1 P0=1 P1=0 P2=0 strict_failed=True"


def test_audit_summary_json(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load_gh_board()
    clean_issues = [
        {
            "number": 90,
            "title": "Wave Epic",
            "state": "OPEN",
            "labels": [{"name": "type:epic"}, {"name": "level:L1"}],
            "body": "",
        },
    ]
    monkeypatch.setattr(mod, "resolve_repo", lambda explicit="": "acme/demo")
    monkeypatch.setattr(mod, "_fetch_audit_data", lambda repo: (clean_issues, [], []))

    rc = mod.main(["audit", "--summary", "--json"])
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if line.strip()]

    assert rc == 0
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert set(data.keys()) == {"repo", "total", "P0", "P1", "P2", "strict_failed"}
    assert data == {
        "repo": "acme/demo",
        "total": 0,
        "P0": 0,
        "P1": 0,
        "P2": 0,
        "strict_failed": False,
    }


def test_audit_default_output_unchanged(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load_gh_board()
    clean_issues = [
        {
            "number": 90,
            "title": "Wave Epic",
            "state": "OPEN",
            "labels": [{"name": "type:epic"}, {"name": "level:L1"}],
            "body": "",
        },
    ]
    monkeypatch.setattr(mod, "resolve_repo", lambda explicit="": "acme/demo")
    monkeypatch.setattr(mod, "_fetch_audit_data", lambda repo: (clean_issues, [], []))

    assert mod.main(["audit"]) == 0
    md_out = capsys.readouterr().out
    assert "No board drift detected." in md_out

    assert mod.main(["audit", "--json"]) == 0
    json_out = capsys.readouterr().out
    data = json.loads(json_out)
    assert "findings" in data
    assert "summary" in data
