"""Behavioral regression tests for TV-2 (#6705): clean-allow noop outcome integrity."""
from __future__ import annotations

import json
import pathlib

import pytest

from fractalpus.board_cells.lifecycle import (
    transition_issue,
    validate_close_evidence,
    validate_mega_epic_close,
)
from fractalpus.bus._title_guard import (
    format_sidebar_title,
    sanitize_conversation_title,
)


def _read_ledger_events(ops_dir: pathlib.Path) -> list[dict]:
    events: list[dict] = []
    for path in ops_dir.rglob("*.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return events


def _outcome(event: dict) -> str | None:
    detail = event.get("detail")
    if isinstance(detail, dict) and "outcome" in detail:
        return detail.get("outcome")
    return event.get("outcome")


def _crash_count(event: dict) -> int:
    detail = event.get("detail")
    if isinstance(detail, dict):
        eff = detail.get("decision_effect")
        if isinstance(eff, dict):
            return int(eff.get("crash_count", 0))
    eff = event.get("decision_effect")
    if isinstance(eff, dict):
        return int(eff.get("crash_count", 0))
    return 0


def test_title_guard_clean_pass_emits_noop(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    assert sanitize_conversation_title("Clean Title") == "Clean Title"
    assert format_sidebar_title("Clean Title", prepend_level=False) == "Clean Title"

    events = [
        ev for ev in _read_ledger_events(ops_dir)
        if ev.get("organ_id") == "fractalpus.bus.title_guard"
        or ev.get("capability_id") == "fractalpus.bus.title_guard"
    ]
    assert events, "Expected title_guard ledger events"
    assert all(_outcome(ev) == "noop" for ev in events)
    assert all(_crash_count(ev) == 0 for ev in events)


def test_title_guard_mutation_and_rejection_do_not_emit_noop(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    assert sanitize_conversation_title("## Heading Title") == "Heading Title"
    with pytest.raises(ValueError, match="must not be empty"):
        sanitize_conversation_title("   ")
    with pytest.raises(ValueError, match="Raw markdown"):
        format_sidebar_title("# Heading", reject_raw_markdown=True)

    events = [
        ev for ev in _read_ledger_events(ops_dir)
        if ev.get("organ_id") == "fractalpus.bus.title_guard"
        or ev.get("capability_id") == "fractalpus.bus.title_guard"
    ]
    assert len(events) >= 3
    assert all(_outcome(ev) != "noop" for ev in events)
    assert any(_crash_count(ev) == 1 for ev in events)


def test_lifecycle_clean_allow_and_noop_transition_emit_noop(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    ok, reason = validate_close_evidence("Verified in PR #123")
    assert ok is True
    assert reason == "pr_ref"

    ok_mega, reason_mega = validate_mega_epic_close(["status:ready"], "ok")
    assert ok_mega is True
    assert reason_mega == "not_mega_epic"

    def _fake_runner(cmd: list[str]) -> str:
        if cmd[:2] == ["issue", "view"]:
            return json.dumps({"labels": [{"name": "status:in-progress"}]})
        return ""

    res = transition_issue(
        "owner/repo",
        42,
        "in-progress",
        runner=_fake_runner,
    )
    assert res["added"] == "status:in-progress"
    assert res["removed"] == []

    events = [
        ev for ev in _read_ledger_events(ops_dir)
        if ev.get("organ_id") == "fractalpus.board_cells.lifecycle"
        or ev.get("capability_id") == "fractalpus.board_cells.lifecycle"
    ]
    assert len(events) >= 3
    assert all(_outcome(ev) == "noop" for ev in events)
    assert all(_crash_count(ev) == 0 for ev in events)


def test_lifecycle_rejection_and_real_transition_do_not_emit_noop(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    ok, _ = validate_close_evidence("looks good")
    assert ok is False

    ok_mega, _ = validate_mega_epic_close(["type:mega-epic"], "done")
    assert ok_mega is False

    def _fake_runner(cmd: list[str]) -> str:
        if cmd[:2] == ["issue", "view"]:
            return json.dumps({"labels": [{"name": "status:ready"}]})
        return ""

    res = transition_issue(
        "owner/repo",
        42,
        "in-progress",
        runner=_fake_runner,
    )
    assert res["added"] == "status:in-progress"
    assert res["removed"] == ["status:ready"]

    events = [
        ev for ev in _read_ledger_events(ops_dir)
        if ev.get("organ_id") == "fractalpus.board_cells.lifecycle"
        or ev.get("capability_id") == "fractalpus.board_cells.lifecycle"
    ]
    assert len(events) >= 3
    assert all(_outcome(ev) != "noop" for ev in events)
    assert any(_crash_count(ev) == 1 for ev in events)
