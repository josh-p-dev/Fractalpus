"""Unit tests for the stateful L0 ops-surface guard in hooks/fractal_topology_guard.py."""
from __future__ import annotations

from pathlib import Path

import pytest

try:
    from scripts._sibling_loader import load_sibling_module
except ModuleNotFoundError:
    import importlib.util as _importlib_util

    _helper_path = Path(__file__).resolve().parent.parent / "scripts" / "_sibling_loader.py"
    _spec = _importlib_util.spec_from_file_location("_sibling_loader_fallback", _helper_path)
    assert _spec is not None and _spec.loader is not None
    _mod = _importlib_util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    load_sibling_module = _mod.load_sibling_module

_HOOK_PATH = Path(__file__).resolve().parent.parent / "hooks" / "fractal_topology_guard.py"


def _load_guard():
    return load_sibling_module(
        "fractal_topology_guard",
        base_dir=_HOOK_PATH.parent,
        cache_name="fractal_topology_guard_l0_ops",
    )


@pytest.fixture()
def guard():
    mod = _load_guard()
    mod.reset_l0_ops_guard_state()
    yield mod
    mod.reset_l0_ops_guard_state()


@pytest.mark.parametrize(
    "cmd",
    [
        "gh run view 12345 --log-failed",
        "gh api repos/org/repo/actions/jobs/99/logs",
        "gh pr merge 42 --squash",
        "pytest tests/test_foo.py",
        "python -m pytest tests/test_foo.py",
        "git commit -m 'wip'",
        "git push origin feat/x",
        "fractalpus bus retire --archive --slot s1",
        "while true; do sleep 5; gh pr checks 1; done",
        "for i in 1 2 3; do Start-Sleep 2; done",
        "gh pr checks 1; gh pr checks 1",
    ],
)
def test_l0_ops_commands_match_and_whisper_yell_block(guard, cmd: str, tmp_path: Path):
    state_path = tmp_path / "ops_state.json"

    d1 = guard.l0_ops_guard_decision(cmd, session_id="s1", state_path=state_path)
    assert d1["level"] == "whisper"
    assert d1["count"] == 1
    assert d1["block"] is False
    assert "chief_of_staff" in d1["message"]
    assert "\n" not in d1["message"]
    legacy_term = "f" + "ounder"
    assert legacy_term not in d1["message"].lower()

    d2 = guard.l0_ops_guard_decision(cmd, session_id="s1", state_path=state_path)
    assert d2["level"] == "yell"
    assert d2["count"] == 2
    assert d2["block"] is False
    assert "chief_of_staff" in d2["message"]
    assert "\n" not in d2["message"]

    d3 = guard.l0_ops_guard_decision(cmd, session_id="s1", state_path=state_path)
    assert d3["level"] == "block"
    assert d3["count"] == 3
    assert d3["block"] is True
    assert "chief_of_staff" in d3["message"]
    assert "\n" not in d3["message"]
    assert legacy_term not in d3["message"].lower()


@pytest.mark.parametrize(
    "cmd",
    [
        "fractalpus --version",
        "fractalpus doctor",
        "fractalpus models show",
        "gh pr list --state open",
        "git log -n 5 --oneline",
        "Get-Content REPORT.md",
        "cat outputs/DONE.json",
    ],
)
def test_l0_strategic_snapshots_allowed_without_escalation(guard, cmd: str, tmp_path: Path):
    state_path = tmp_path / "ops_state.json"
    for _ in range(4):
        dec = guard.l0_ops_guard_decision(cmd, session_id="snap", state_path=state_path)
        assert dec["level"] == "allow"
        assert dec["count"] == 0
        assert dec["block"] is False
        assert dec["message"] == ""


def test_handle_payload_l0_ops_progression_and_l1_allowed(guard, tmp_path: Path):
    art_dir = tmp_path / "art_l0"
    cwd = str(tmp_path)

    r1 = guard.handle_payload({
        "cwd": cwd,
        "level": "L0",
        "conversationId": "conv-l0",
        "artifactDirectoryPath": str(art_dir),
        "toolCall": {"name": "run_command", "args": {"CommandLine": "gh run view 101"}},
    })
    assert "injectSteps" in r1
    msg1 = r1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "WHISPER (1x)" in msg1
    assert "chief_of_staff" in msg1
    assert "\n" not in msg1

    r2 = guard.handle_payload({
        "cwd": cwd,
        "level": "L0",
        "conversationId": "conv-l0",
        "artifactDirectoryPath": str(art_dir),
        "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest tests/test_x.py"}},
    })
    msg2 = r2["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "YELL (2x)" in msg2

    r3 = guard.handle_payload({
        "cwd": cwd,
        "level": "L0",
        "conversationId": "conv-l0",
        "artifactDirectoryPath": str(art_dir),
        "toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin main"}},
    })
    assert r3.get("decision") == "deny"
    assert "BLOCK (3x)" in r3["reason"]
    assert "chief_of_staff" in r3["reason"]
    legacy_term = "f" + "ounder"
    assert legacy_term not in r3["reason"].lower()

    # Non-L0 levels are not blocked by the L0 ops-surface guard.
    r_l1 = guard.handle_payload({
        "cwd": cwd,
        "level": "L1",
        "conversationId": "conv-l1",
        "toolCall": {"name": "run_command", "args": {"CommandLine": "gh run view 101"}},
    })
    assert r_l1.get("decision") == "allow"
