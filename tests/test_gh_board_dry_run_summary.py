from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import gh_board  # noqa: E402


def test_create_dry_run_outputs_single_line_json_without_gh_calls(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[list[str]] = []

    def _forbid_gh(args: list[str], stdin_text: str | None = None) -> str:
        calls.append(args)
        raise AssertionError(f"Unexpected gh call during --dry-run: {args}")

    monkeypatch.setattr(gh_board, "run_gh", _forbid_gh)

    rc = gh_board.main([
        "create",
        "--repo", "acme/demo",
        "--title", "Preview ticket",
        "--body", "Hello world",
        "--label", "type:feature,level:L3",
        "--label", "status:ready",
        "--milestone", "W68",
        "--epic", "317",
        "--dry-run",
    ])
    assert rc == 0
    assert calls == []

    out = capsys.readouterr().out.strip()
    assert "\n" not in out
    payload = json.loads(out)
    assert payload == {
        "dry_run": True,
        "action": "create",
        "repo": "acme/demo",
        "title": "Preview ticket",
        "labels": ["type:feature", "level:L3", "status:ready"],
        "milestone": "W68",
        "epic": 317,
        "body_len": len("Hello world"),
    }


def test_transition_dry_run_outputs_single_line_json_without_gh_calls(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[list[str]] = []

    def _forbid_gh(args: list[str], stdin_text: str | None = None) -> str:
        calls.append(args)
        raise AssertionError(f"Unexpected gh call during --dry-run: {args}")

    monkeypatch.setattr(gh_board, "run_gh", _forbid_gh)

    rc = gh_board.main([
        "transition",
        "--repo", "acme/demo",
        "--issue", "965",
        "--status", "in-review",
        "--comment", "PR opened",
        "--dry-run",
    ])
    assert rc == 0
    assert calls == []

    out = capsys.readouterr().out.strip()
    assert "\n" not in out
    payload = json.loads(out)
    assert payload == {
        "dry_run": True,
        "action": "transition",
        "repo": "acme/demo",
        "issue": 965,
        "added": "status:in-review",
        "removed": [],
        "has_comment": True,
    }


def test_transition_dry_run_rejects_invalid_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbid_gh(args: list[str], stdin_text: str | None = None) -> str:
        raise AssertionError(f"Unexpected gh call during --dry-run: {args}")

    monkeypatch.setattr(gh_board, "run_gh", _forbid_gh)

    with pytest.raises(ValueError, match="Invalid status"):
        gh_board.main([
            "transition",
            "--repo", "acme/demo",
            "--issue", "965",
            "--status", "not-a-status",
            "--dry-run",
        ])


def test_create_without_dry_run_preserves_default_behavior(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[list[str]] = []

    def _mock_gh(args: list[str], stdin_text: str | None = None) -> str:
        calls.append(args)
        if args[:2] == ["issue", "create"]:
            return "https://github.com/acme/demo/issues/42\n"
        if args[:2] == ["issue", "view"]:
            return json.dumps({
                "id": "I_42",
                "number": 42,
                "title": "Real ticket",
                "labels": [],
                "url": "https://github.com/acme/demo/issues/42",
            })
        raise AssertionError(f"Unexpected gh call: {args}")

    monkeypatch.setattr(gh_board, "run_gh", _mock_gh)

    rc = gh_board.main([
        "create",
        "--repo", "acme/demo",
        "--title", "Real ticket",
        "--label", "type:feature",
    ])
    assert rc == 0
    assert calls[0][:2] == ["issue", "create"]
    assert calls[1][:2] == ["issue", "view"]

    payload = json.loads(capsys.readouterr().out.strip())
    assert payload == {
        "repo": "acme/demo",
        "number": 42,
        "url": "https://github.com/acme/demo/issues/42",
        "epic": None,
    }


def test_transition_without_dry_run_preserves_default_behavior(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[list[str]] = []

    def _mock_gh(args: list[str], stdin_text: str | None = None) -> str:
        calls.append(args)
        if args[:2] == ["issue", "view"]:
            return json.dumps({
                "id": "I_965",
                "number": 965,
                "title": "Dry run ticket",
                "labels": [{"name": "status:ready"}],
                "url": "https://github.com/acme/demo/issues/965",
            })
        if args[:2] == ["issue", "edit"]:
            return ""
        raise AssertionError(f"Unexpected gh call: {args}")

    monkeypatch.setattr(gh_board, "run_gh", _mock_gh)

    rc = gh_board.main([
        "transition",
        "--repo", "acme/demo",
        "--issue", "965",
        "--status", "in-progress",
    ])
    assert rc == 0
    assert [c[:2] for c in calls] == [["issue", "view"], ["issue", "edit"]]

    payload = json.loads(capsys.readouterr().out.strip())
    assert payload == {
        "repo": "acme/demo",
        "issue": 965,
        "added": "status:in-progress",
        "removed": ["status:ready"],
    }
