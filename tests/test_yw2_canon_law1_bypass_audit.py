"""Tests for YW-2 Canon Law 1 bypass audit."""

from __future__ import annotations

import pytest

from fractalpus.ghost_hands.canon_law1_bypass_audit import (
    ALL_BYPASS_PATTERNS,
    assert_canon_law1_clean,
    audit_action_payload,
    audit_studio_workflow,
)
from fractalpus.ghost_hands.safety_walls import (
    _BANNED_SHORTCUT_PATTERNS,
    INPUT_PURITY_EXIT_CODE,
    audit_canon_law1_workflow,
)


def _join(*parts: str) -> str:
    return "".join(parts)


@pytest.mark.parametrize(
    "cmd",
    [
        _join("import ", "b", "py"),
        _join("blender ", "--back", "ground ", "--py", "thon script.py"),
        _join("reaper ", "-render", "project proj.rpp"),
        _join("fluid", "synth font.sf2 song.mid"),
        _join("ur", "llib.request.urlopen('https://example.test')"),
        _join("cu", "rl https://example.test"),
        _join("wg", "et https://example.test"),
        _join("req", "uests.get('https://example.test')"),
        _join("req", "uests.post('https://example.test')"),
        _join("Runtime", ".evaluate('1+1')"),
        _join("WM_", "SETTEXT"),
        _join("private_", "osc trigger"),
        _join("private_", "rpc call"),
        _join("python", "osc udp client"),
    ],
)
def test_blocks_all_banned_hollowing_shortcuts(cmd: str) -> None:
    verdict = audit_action_payload(cmd)
    assert not verdict.allowed
    assert verdict.exit_code == INPUT_PURITY_EXIT_CODE
    assert verdict.rule_code.startswith("SHORTCUT_")
    assert len(verdict.payload_sha256) == 64


def test_reuses_safety_walls_patterns() -> None:
    for entry in _BANNED_SHORTCUT_PATTERNS:
        assert entry in ALL_BYPASS_PATTERNS


def test_allows_valid_hardware_action_and_backend() -> None:
    verdict = audit_action_payload(
        {"action": "mouse_click", "backend": "win32_sendinput", "x": 10, "y": 20}
    )
    assert verdict.allowed
    assert verdict.exit_code == 0
    assert verdict.rule_code == "OK_HARDWARE_INPUT"
    assert verdict.action == "mouse_click"
    assert verdict.backend == "win32_sendinput"


def test_fails_closed_on_unknown_or_banned_backend() -> None:
    banned = audit_action_payload({"action": "mouse_click", "backend": "cdp"})
    assert not banned.allowed
    assert banned.rule_code == "INVALID_HARDWARE_BACKEND"

    unknown = audit_action_payload({"action": "mouse_click", "backend": "mystery_driver"})
    assert not unknown.allowed
    assert unknown.rule_code == "INVALID_HARDWARE_BACKEND"

    missing = audit_action_payload({"action": "mouse_click"})
    assert not missing.allowed
    assert missing.rule_code == "MISSING_HARDWARE_BACKEND"


def test_fails_closed_on_empty_and_ambiguous_payloads() -> None:
    assert not audit_action_payload("").allowed
    assert not audit_action_payload({}).allowed
    amb = audit_action_payload("do_something_ambiguous")
    assert not amb.allowed
    assert amb.rule_code == "AMBIGUOUS_PAYLOAD"


def test_workflow_report_is_tamper_evident_and_wired() -> None:
    actions = [
        {"action": "mouse_move", "backend": "win32_sendinput"},
        {"action": "key_press", "backend": "sendinput", "cmd": _join("cu", "rl https://x.test")},
    ]
    report = audit_canon_law1_workflow(actions)
    assert not report.ok
    assert report.exit_code == INPUT_PURITY_EXIT_CODE
    assert report.total_actions == 2
    assert report.allowed_count == 1
    assert report.blocked_count == 1
    assert len(report.report_sha256) == 64

    clean_report = audit_studio_workflow([{"action": "mouse_click", "backend": "sendinput"}])
    assert clean_report.ok
    assert clean_report.exit_code == 0
    assert assert_canon_law1_clean([{"action": "mouse_click", "backend": "sendinput"}]).ok

    with pytest.raises(ValueError, match="Canon Law 1 bypass audit failed"):
        assert_canon_law1_clean(actions)
