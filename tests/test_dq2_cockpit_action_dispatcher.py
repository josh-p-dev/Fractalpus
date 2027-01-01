"""Behavioral & falsification tests for DQ-2 #8597 Cockpit Action Dispatcher."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.mission_control.action_dispatcher import (
    DEFAULT_AUDIT_RELPATH,
    DEFAULT_STATE_RELPATH,
    GENESIS_PREV_HASH,
    CockpitActionDispatcher,
    format_action_shortcuts_bar,
    resolve_action_shortcut,
    verify_audit_chain,
    verify_session_credential,
)
from fractalpus.mission_control.tui import dispatch_tui_key, render_tui


@pytest.mark.parametrize(
    ("provided", "expected", "want"),
    [
        (None, "secret-token", False),
        ("", "secret-token", False),
        ("   ", "secret-token", False),
        ("secret-token", None, False),
        ("secret-token", "", False),
        ("secret-token", "   ", False),
        ("wrong-token", "secret-token", False),
        ("secret-token", "secret-token", True),
    ],
)
def test_verify_session_credential_fail_closed(
    provided: str | None,
    expected: str | None,
    want: bool,
) -> None:
    assert verify_session_credential(provided, expected) is want


@pytest.mark.parametrize("bad_token", [None, "", "   ", "wrong-token"])
def test_dispatch_rejects_invalid_credential_with_zero_mutations(
    tmp_path: Path,
    bad_token: str | None,
) -> None:
    dispatcher = CockpitActionDispatcher(tmp_path, expected_token="valid-session-tok")
    result = dispatcher.dispatch("pause", session_token=bad_token, target="wave-1")
    assert result.ok is False
    assert result.status_code == 401
    assert not (tmp_path / DEFAULT_STATE_RELPATH).exists()
    assert not (tmp_path / DEFAULT_AUDIT_RELPATH).exists()


def test_dispatch_rejects_invalid_credential_leaves_existing_files_unchanged(
    tmp_path: Path,
) -> None:
    token = "tok-existing-99"
    dispatcher = CockpitActionDispatcher(tmp_path, expected_token=token)
    first = dispatcher.dispatch("pause", session_token=token, target="wave-1")
    assert first.ok is True

    state_path = tmp_path / DEFAULT_STATE_RELPATH
    audit_path = tmp_path / DEFAULT_AUDIT_RELPATH
    before_state = state_path.read_bytes()
    before_audit = audit_path.read_bytes()

    denied = dispatcher.dispatch("resume", session_token="bad", target="wave-1")
    assert denied.ok is False
    assert denied.status_code == 401
    assert state_path.read_bytes() == before_state
    assert audit_path.read_bytes() == before_audit


def test_dispatch_all_actions_and_hash_chain_integrity(tmp_path: Path) -> None:
    secret_token = "super-secret-session-credential-xyz"
    dispatcher = CockpitActionDispatcher(tmp_path, expected_token=secret_token)

    r_pause = dispatcher.dispatch(
        "pause",
        session_token=secret_token,
        actor="op-1",
        target="wave-a",
        reason="maintenance",
    )
    assert r_pause.ok is True
    assert r_pause.status_code == 200
    assert r_pause.seq == 1
    assert r_pause.prev_hash == GENESIS_PREV_HASH
    assert r_pause.state_snapshot is not None
    assert r_pause.state_snapshot["paused"] is True
    assert r_pause.state_snapshot["status"] == "paused"

    r_approve = dispatcher.dispatch(
        "approve",
        session_token=secret_token,
        actor="op-1",
        target="slot-2",
        reason="lgtm",
    )
    assert r_approve.ok is True
    assert r_approve.seq == 2
    assert r_approve.prev_hash == r_pause.audit_hash
    assert r_approve.state_snapshot is not None
    assert len(r_approve.state_snapshot["approvals"]) == 1

    r_rollback = dispatcher.dispatch(
        "rollback",
        session_token=secret_token,
        actor="op-1",
        target="slot-2",
        reason="revert",
    )
    assert r_rollback.ok is True
    assert r_rollback.seq == 3
    assert r_rollback.prev_hash == r_approve.audit_hash
    assert r_rollback.state_snapshot is not None
    assert r_rollback.state_snapshot["paused"] is True
    assert r_rollback.state_snapshot["status"] == "paused"
    assert len(r_rollback.state_snapshot["rollbacks"]) == 1

    r_resume = dispatcher.dispatch(
        "resume",
        session_token=secret_token,
        actor="op-1",
        target="wave-a",
        reason="done",
    )
    assert r_resume.ok is True
    assert r_resume.seq == 4
    assert r_resume.prev_hash == r_rollback.audit_hash
    assert r_resume.state_snapshot is not None
    assert r_resume.state_snapshot["paused"] is False
    assert r_resume.state_snapshot["status"] == "running"

    state_text = (tmp_path / DEFAULT_STATE_RELPATH).read_text(encoding="utf-8")
    audit_text = (tmp_path / DEFAULT_AUDIT_RELPATH).read_text(encoding="utf-8")
    assert secret_token not in state_text
    assert secret_token not in audit_text

    valid, count, reason = verify_audit_chain(tmp_path / DEFAULT_AUDIT_RELPATH)
    assert valid is True
    assert count == 4
    assert reason == "ok"


def test_rollback_restores_previous_running_state(tmp_path: Path) -> None:
    token = "tok-rollback"
    dispatcher = CockpitActionDispatcher(tmp_path, expected_token=token)
    r_pause = dispatcher.dispatch("pause", session_token=token)
    assert r_pause.ok is True
    assert r_pause.state_snapshot is not None
    assert r_pause.state_snapshot["paused"] is True

    r_rollback = dispatcher.dispatch("rollback", session_token=token)
    assert r_rollback.ok is True
    assert r_rollback.state_snapshot is not None
    assert r_rollback.state_snapshot["paused"] is False
    assert r_rollback.state_snapshot["status"] == "running"


def test_verify_audit_chain_detects_tampering(tmp_path: Path) -> None:
    token = "tok-tamper"
    dispatcher = CockpitActionDispatcher(tmp_path, expected_token=token)
    assert dispatcher.dispatch("pause", session_token=token).ok is True
    assert dispatcher.dispatch("resume", session_token=token).ok is True

    audit_path = tmp_path / DEFAULT_AUDIT_RELPATH
    lines = audit_path.read_text(encoding="utf-8").splitlines()
    first = json.loads(lines[0])
    first["actor"] = "tampered-actor"
    lines[0] = json.dumps(first, sort_keys=True, separators=(",", ":"))
    audit_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    valid, count, reason = verify_audit_chain(audit_path)
    assert valid is False
    assert count == 0
    assert "mismatch" in reason


def test_dispatch_unknown_action_returns_400_without_mutation(tmp_path: Path) -> None:
    token = "tok-unknown"
    dispatcher = CockpitActionDispatcher(tmp_path, expected_token=token)
    result = dispatcher.dispatch("explode", session_token=token)
    assert result.ok is False
    assert result.status_code == 400
    assert not (tmp_path / DEFAULT_STATE_RELPATH).exists()
    assert not (tmp_path / DEFAULT_AUDIT_RELPATH).exists()


def test_tui_wiring_and_shortcut_routing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rendered = render_tui({"generated_utc": "2027-01-01T00:00:00Z"}, use_color=False)
    assert format_action_shortcuts_bar() in rendered

    assert resolve_action_shortcut("p") == "pause"
    assert resolve_action_shortcut("U") == "resume"
    assert resolve_action_shortcut("a") == "approve"
    assert resolve_action_shortcut("R") == "rollback"
    assert resolve_action_shortcut("x") is None

    monkeypatch.delenv("FRACTALPUS_COCKPIT_TOKEN", raising=False)
    assert (
        dispatch_tui_key("x", repo_root=tmp_path, session_token="anything")
        is None
    )
    denied = dispatch_tui_key("p", repo_root=tmp_path, session_token="anything")
    assert denied is not None
    assert denied.ok is False
    assert denied.status_code == 401

    monkeypatch.setenv("FRACTALPUS_COCKPIT_TOKEN", "env-cockpit-tok")
    allowed = dispatch_tui_key(
        "P",
        repo_root=tmp_path,
        session_token="env-cockpit-tok",
        target="wave-tui",
    )
    assert allowed is not None
    assert allowed.ok is True
    assert allowed.status_code == 200
    assert allowed.action == "pause"
