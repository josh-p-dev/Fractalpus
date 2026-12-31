"""Behavioral tests for F7-3 (#7177): release_train dirty_working_tree & HTTP 404 ghost retire."""

from __future__ import annotations

from typing import Any

import pytest

from fractalpus.autopilot.subsystems.release_train import (
    _is_blocking_dirty_line,
    evaluate_release_trigger,
)
from fractalpus.supervisor.lifecycle import _retire_conversation_quiet


@pytest.mark.parametrize(
    "line",
    [
        "?? worktrees",
        "?? worktrees/",
        "?? worktrees/some-lane/",
        "?? worktrees/some-lane/file.py",
        "?? .ops",
        "?? .ops/",
        "?? .ops/CURRENT.md",
        "?? AGENTS.md",
        "",
        "   ",
    ],
)
def test_is_blocking_dirty_line_exempts_untracked_local_ops(line: str) -> None:
    assert _is_blocking_dirty_line(line) is False


@pytest.mark.parametrize(
    "line",
    [
        " M fractalpus/cli.py",
        "M  fractalpus/cli.py",
        "A  fractalpus/new_file.py",
        "D  README.md",
        "R  old.py -> new.py",
    ],
)
def test_is_blocking_dirty_line_fails_closed_on_tracked_changes(line: str) -> None:
    assert _is_blocking_dirty_line(line) is True


@pytest.mark.parametrize(
    "line",
    [
        " M AGENTS.md",
        " M .ops/CURRENT.md",
        " M worktrees/tracked.txt",
        "?? fractalpus/untracked_source.py",
    ],
)
def test_is_blocking_dirty_line_fails_closed_on_tracked_ops_and_untracked_src(line: str) -> None:
    assert _is_blocking_dirty_line(line) is True


def test_evaluate_release_trigger_skips_when_dirty() -> None:
    should_cut, trigger_reason, skip_reason = evaluate_release_trigger(
        enabled=True,
        force=False,
        is_dirty=True,
        ci_status={"ok": True},
        unreleased_commits=5,
        user_facing_commits=2,
        oldest_user_facing_age_minutes=60.0,
        seconds_since_last_cut=3600.0,
        min_commits=1,
        max_interval_minutes=30,
        cooldown_minutes=0,
        require_green_ci=True,
    )
    assert should_cut is False
    assert trigger_reason is None
    assert skip_reason == "dirty_working_tree"


def test_retire_conversation_quiet_handles_404_without_update() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def _fake_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((method, payload))
        raise RuntimeError("HTTP 404: conversation not_found")

    result = _retire_conversation_quiet("ghost-cid-404", call_cs_fn=_fake_cs)

    assert calls == [("GetConversation", {"conversationId": "ghost-cid-404"})]
    assert result["retired"] == ""
    assert result["pruned_not_found"] == "ghost-cid-404"
    assert result["not_found"] is True
    assert result["archived"] is False


def test_retire_conversation_quiet_reraises_non_404_error() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def _fake_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((method, payload))
        raise RuntimeError("HTTP 500: internal server error")

    with pytest.raises(RuntimeError, match="HTTP 500"):
        _retire_conversation_quiet("broken-cid-500", call_cs_fn=_fake_cs)

    assert calls == [("GetConversation", {"conversationId": "broken-cid-500"})]


def test_retire_conversation_quiet_updates_existing_conversation() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def _fake_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((method, payload))
        if method == "GetConversation":
            return {
                "conversation": {
                    "annotations": {"title": "Active L3", "tags": ["l3"]},
                }
            }
        return {"ok": True}

    result = _retire_conversation_quiet("live-cid-1", call_cs_fn=_fake_cs)

    assert result["retired"] == "live-cid-1"
    assert result["archived"] is True
    assert result["new_title"] == "[SHIFT-ENDED] Active L3"
    assert len(calls) == 2
    assert calls[1][0] == "UpdateConversation"
    assert calls[1][1]["annotations"]["pinned"] is False
    assert calls[1][1]["annotations"]["archived"] is True
