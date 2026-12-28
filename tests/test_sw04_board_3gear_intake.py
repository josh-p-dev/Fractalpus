"""Behavioral tests for SW04 (#3387): 3-Gear intake guard wired into board_cells lifecycle."""

from __future__ import annotations

import argparse
import json
from typing import Any

import pytest

from fractalpus import board_cells
from fractalpus.board_cells import _common, intake_guard, lifecycle
from fractalpus.board_cells.intake_guard import (
    DuplicateIssueError,
    IntakeGuardError,
    assess_atomicity_and_priority,
    check_duplicate_before_create,
    guard_outgoing_payload,
    scrub_payload,
)


def _synth_sk() -> str:
    return "sk-" + "TestSynthKey0123456789"


def _synth_ghp() -> str:
    return "ghp_" + "SynthTokAbCdEf0123456789"


def _synth_win_home() -> str:
    return "C:\\" + "Users\\" + "synth_alice\\notes.txt"


def _synth_win_home_slash() -> str:
    return "C:/" + "Users/" + "synth_alice/notes.txt"


def _synth_mac_home() -> str:
    return "/Users/" + "synth_bob/workspace"


def _synth_linux_home() -> str:
    return "/home/" + "synth_carol/repo"


def _create_args(**overrides: Any) -> argparse.Namespace:
    base: dict[str, Any] = {
        "repo": "org/repo",
        "title": "Fix widget parser edge case",
        "title_file": "",
        "body": "Handles empty input cleanly with unit coverage.",
        "body_file": "",
        "milestone": "",
        "label": ["type:bug"],
        "epic": 0,
        "dry_run": False,
        "allow_duplicate": False,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def _comment_args(**overrides: Any) -> argparse.Namespace:
    base: dict[str, Any] = {
        "repo": "org/repo",
        "issue": 42,
        "body": "Clean receipt comment referencing PR #99.",
        "body_file": "",
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def _transition_args(**overrides: Any) -> argparse.Namespace:
    base: dict[str, Any] = {
        "repo": "org/repo",
        "issue": 42,
        "status": "in-review",
        "comment": "PR #99 ready for review.",
        "dry_run": False,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def _close_args(**overrides: Any) -> argparse.Namespace:
    base: dict[str, Any] = {
        "repo": "org/repo",
        "issue": 42,
        "comment": "Merged in PR #99 (verified).",
        "allow_no_evidence": False,
        "approve_mega_epic_close": False,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def _patch_lifecycle_gh(monkeypatch: pytest.MonkeyPatch, calls: list[list[str]], handler=None) -> None:
    def _fake_run_gh(args: list[str], stdin_text: str | None = None) -> str:
        calls.append(list(args))
        if handler is not None:
            return handler(args, stdin_text)
        if args[:2] == ["issue", "list"]:
            return "[]"
        if args[:2] == ["issue", "create"]:
            return "https://github.com/org/repo/issues/101"
        return ""

    def _fake_node(repo: str, num: int) -> dict[str, Any]:
        return {
            "id": f"I_node_{num}",
            "number": num,
            "url": f"https://github.com/{repo}/issues/{num}",
            "labels": [{"name": "status:ready"}],
        }

    monkeypatch.setattr(_common, "run_gh", _fake_run_gh)
    monkeypatch.setattr(lifecycle, "run_gh", _fake_run_gh)
    monkeypatch.setattr(lifecycle, "_get_issue_node", _fake_node)
    monkeypatch.setattr(_common, "_load_org_config", lambda cwd=None: {})
    monkeypatch.setattr(lifecycle, "_load_org_config", lambda cwd=None: {})
    facade = board_cells.get_facade_module()
    if facade is not None:
        if hasattr(facade, "run_gh"):
            monkeypatch.setattr(facade, "run_gh", _fake_run_gh)
        if hasattr(facade, "_get_issue_node"):
            monkeypatch.setattr(facade, "_get_issue_node", _fake_node)
        if hasattr(facade, "_load_org_config"):
            monkeypatch.setattr(facade, "_load_org_config", lambda cwd=None: {})


def test_intake_guard_cell_auto_discovered() -> None:
    assert "intake_guard" in board_cells.discover_cell_names()
    assert board_cells.guard_outgoing_payload is guard_outgoing_payload


@pytest.mark.parametrize(
    ("secret_value", "expected_rule"),
    [
        (_synth_sk(), "openai_sk"),
        (_synth_ghp(), "github_ghp"),
        ("github_pat_" + "AbCdEf0123456789_xyz", "github_pat"),
        ("AIza" + "SynthFakeKey0123456789", "google_aiza"),
        ("AKIA" + "SYNTH0123456789A", "aws_access_key"),
        ("Bearer " + "eyJhbGciOiJIUzI1NiJ9.synth.sig", "bearer_token"),
        ("-----BEGIN " + "RSA PRIVATE KEY-----", "private_key_block"),
        (_synth_win_home(), "win_user_home_backslash"),
        (_synth_win_home_slash(), "win_user_home_slash"),
        (_synth_mac_home(), "macos_user_home"),
        (_synth_linux_home(), "linux_user_home"),
        ("See .ops/captures/desktop.png for proof", "private_capture_path"),
        ("Attached foo.cul-capture.png", "private_capture_path"),
        ("Read ~/.ssh/id_rsa for details", "private_ssh_material"),
    ],
)
def test_gear0_blocks_secrets_homes_and_vault_without_leaking_value(
    secret_value: str,
    expected_rule: str,
) -> None:
    with pytest.raises(IntakeGuardError) as exc_info:
        guard_outgoing_payload(title="Safe title", body=f"Leak: {secret_value}", action="create")

    err = exc_info.value
    assert expected_rule in err.violations
    assert secret_value not in str(err)
    assert "synth_alice" not in str(err)
    assert "synth_bob" not in str(err)
    assert "synth_carol" not in str(err)


def test_scrub_payload_redacts_and_allows_already_redacted_placeholders() -> None:
    dirty = f"token={_synth_sk()} path={_synth_win_home()} mac={_synth_mac_home()}"
    res = scrub_payload(title="Clean", body=dirty)
    assert res.changed is True
    assert _synth_sk() not in res.body
    assert "synth_alice" not in res.body
    assert "synth_bob" not in res.body
    assert "[REDACTED_SECRET]" in res.body
    assert "<USER_HOME>" in res.body

    clean_res = guard_outgoing_payload(
        title="Clean",
        body="Previously scrubbed: [REDACTED_SECRET] at <USER_HOME>/app and Bearer [REDACTED_SECRET]",
        action="comment",
    )
    assert clean_res.changed is False
    assert clean_res.redactions == ()


def test_cmd_create_blocks_secret_and_home_path_before_gh(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    _patch_lifecycle_gh(monkeypatch, calls)

    with pytest.raises(IntakeGuardError):
        lifecycle.cmd_create(_create_args(body=f"key={_synth_ghp()}"))
    assert calls == []

    with pytest.raises(IntakeGuardError):
        lifecycle.cmd_create(_create_args(title=f"Bug on {_synth_win_home()}"))
    assert calls == []

    with pytest.raises(IntakeGuardError):
        lifecycle.cmd_create(_create_args(body=f"seen at {_synth_mac_home()}", dry_run=True))
    assert calls == []


def test_cmd_comment_blocks_secret_and_home_path_before_gh(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    _patch_lifecycle_gh(monkeypatch, calls)

    with pytest.raises(IntakeGuardError):
        lifecycle.cmd_comment(_comment_args(body=f"Here is {_synth_sk()}"))
    assert calls == []

    with pytest.raises(IntakeGuardError):
        lifecycle.cmd_comment(_comment_args(body=f"Saved in {_synth_linux_home()}"))
    assert calls == []


def test_transition_and_close_block_secret_before_gh(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    _patch_lifecycle_gh(monkeypatch, calls)

    with pytest.raises(IntakeGuardError):
        lifecycle.cmd_transition(_transition_args(comment=f"debug {_synth_win_home()}"))
    assert calls == []

    with pytest.raises(IntakeGuardError):
        lifecycle.transition_issue("org/repo", 42, "in-review", comment=f"tok={_synth_ghp()}")
    assert calls == []

    with pytest.raises(IntakeGuardError):
        lifecycle.cmd_close(_close_args(comment=f"Verified PR #99 at {_synth_mac_home()}"))
    assert calls == []


def test_cmd_create_dedup_exact_title_fallback_and_override(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    existing = [
        {
            "number": 77,
            "title": "Fix widget parser edge case",
            "body": "Handles empty input cleanly",
            "url": "https://github.com/org/repo/issues/77",
            "labels": [],
        }
    ]
    calls: list[list[str]] = []

    def _handler(args: list[str], stdin_text: str | None) -> str:
        if args[:2] == ["issue", "list"]:
            return json.dumps(existing)
        if args[:2] == ["issue", "create"]:
            return "https://github.com/org/repo/issues/102"
        return ""

    _patch_lifecycle_gh(monkeypatch, calls, handler=_handler)
    # Force Jev unavailable so local S0 fallback is exercised deterministically.
    monkeypatch.setattr(
        "fractalpus.board.gh_portal._default_jev_ask_pack",
        lambda state, questions, caller_scope="": type("R", (), {"status": "fallback", "fallback_reason": "unkeyed"})(),
    )

    with pytest.raises(DuplicateIssueError) as exc_info:
        lifecycle.cmd_create(_create_args())
    assert "#77" in str(exc_info.value)
    assert all(c[:2] != ["issue", "create"] for c in calls)

    calls.clear()
    rc = lifecycle.cmd_create(_create_args(allow_duplicate=True))
    assert rc == 0
    assert any(c[:2] == ["issue", "create"] for c in calls)
    payload = json.loads(capsys.readouterr().out)
    assert payload["number"] == 102


def test_gear1_jev_semantic_dedup_blocks_and_allows() -> None:
    existing = [
        {
            "number": 55,
            "title": "Prevent API key leakage in gh issue create",
            "body": "Scrub tokens before invoking gh CLI.",
            "url": "https://github.com/org/repo/issues/55",
        }
    ]

    def _jev_dup(state: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
        return {"answers": {"dup_55": {"probability": 0.91}}}

    with pytest.raises(DuplicateIssueError) as exc_info:
        check_duplicate_before_create(
            "Block secret tokens in gh issue create",
            "Prevent API key leakage when invoking gh CLI.",
            existing_issues=existing,
            jev_fn=_jev_dup,
        )
    assert exc_info.value.gear_used == "S1_jev"
    assert exc_info.value.probability == pytest.approx(0.91)

    def _jev_not_dup(state: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
        return {"answers": {"dup_55": {"probability": 0.12}}}

    res = check_duplicate_before_create(
        "Add API key rotation reminder to docs",
        "Prevent leakage by documenting rotation schedule.",
        existing_issues=existing,
        jev_fn=_jev_not_dup,
    )
    assert res["is_duplicate"] is False
    assert res["gear_used"] == "S1_jev"


def test_gear1_jev_error_degrades_gracefully_to_s0_fallback() -> None:
    existing = [
        {
            "number": 88,
            "title": "Refactor cache invalidation logic",
            "body": "Clean up stale cache keys.",
            "url": "https://github.com/org/repo/issues/88",
        }
    ]

    def _jev_boom(state: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
        raise RuntimeError("no_api_key")

    res = check_duplicate_before_create(
        "Add telemetry export for cache invalidation metrics",
        "Track hit/miss counts.",
        existing_issues=existing,
        jev_fn=_jev_boom,
    )
    assert res["is_duplicate"] is False
    assert res["gear_used"] == "S0_fallback"
    assert "RuntimeError" in (res.get("error") or "")


def test_assess_atomicity_and_priority_fail_open() -> None:
    def _jev_ok(state: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "answers": {
                "priority_perm_0": {"probs": {"p0": 0.8, "p1": 0.15, "p2": 0.05}},
                "priority_perm_1": {"probs": {"p0": 0.75, "p1": 0.2, "p2": 0.05}},
                "priority_perm_2": {"probs": {"p0": 0.85, "p1": 0.1, "p2": 0.05}},
                "is_atomic": {"probability": 0.92},
            }
        }

    res = assess_atomicity_and_priority("Fix P0 crash", "Scoped to 1 file with tests.", jev_fn=_jev_ok)
    assert res["priority"] == "p0"
    assert res["is_atomic"] is True
    assert res["gear_used"] == "S1_jev"
    assert intake_guard.MODEL_SLUG_JEV_1_16_0
