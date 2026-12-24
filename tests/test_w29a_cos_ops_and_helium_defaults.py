from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hooks.fractal_topology_guard import (
    _is_exempt_cos_ops_cmd,
    _match_l0_ops_surface,
    _match_l1_execution_surface,
    handle_payload,
)
from scripts import config_loader, fractalpus_cli


@pytest.mark.parametrize(
    "cmd",
    [
        "gh pr merge 123 --squash",
        "gh pr checks 123",
        "gh pr view 123",
        'gh issue comment 724 --body "hi"',
        "gh issue close 724",
        "gh run list",
        "gh run watch 123",
        "gh release view v2.1.0",
        "fractalpus ship --dry-run",
        "git tag v2.1.1",
        "git push origin v2.1.1",
    ],
)
def test_is_exempt_cos_ops_cmd_allows(cmd: str) -> None:
    assert _is_exempt_cos_ops_cmd(cmd) is True


@pytest.mark.parametrize(
    "cmd",
    [
        "git push origin main",
        "git push origin master",
        "git push --force origin v2.1.1",
        "git push -f origin v2.1.1",
        "git push origin feat/x",
        'python -c "print(1)"',
    ],
)
def test_is_exempt_cos_ops_cmd_rejects(cmd: str) -> None:
    assert _is_exempt_cos_ops_cmd(cmd) is False


@pytest.mark.parametrize(
    "cmd",
    [
        'fractalpus board create --title "Fix gh pr merge" --body "Mentioning gh pr merge and git push and pytest"',
        "gh issue comment 724 --body 'run gh pr merge later'",
    ],
)
def test_surface_matchers_ignore_quoted_message_args(cmd: str) -> None:
    assert _match_l0_ops_surface(cmd) == ""
    assert _match_l1_execution_surface(cmd) == ""


def test_l1_execution_surface_still_matches_real_pr_merge() -> None:
    assert _match_l1_execution_surface("gh pr merge 123 --squash") != ""


@pytest.mark.parametrize(
    "cmd",
    [
        "gh pr merge 123 --squash",
        "git tag v2.1.1",
        "git push origin v2.1.1",
        "fractalpus ship --dry-run",
    ],
)
def test_handle_payload_l1_chief_of_staff_allows_ops_cmds(cmd: str) -> None:
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "run_command",
        "tool_input": {"CommandLine": cmd},
        "level": "L1",
        "role": "chief_of_staff",
    }
    res = handle_payload(payload)
    serialized = json.dumps(res) if res is not None else ""
    assert "[L1-EXEC GUARD]" not in serialized
    if isinstance(res, dict):
        assert res.get("decision") != "deny"
        hook_out = res.get("hookSpecificOutput") or {}
        assert hook_out.get("permissionDecision") != "deny"


def test_fractalpus_config_json_helium_defaults() -> None:
    cfg = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    models = cfg["models"]
    assert models["l0"] == "gemini-4-neon-high"
    assert models["l1"] == "gemini-helium-high"
    assert models["l2"] == "gemini-helium-medium"
    assert models["l3"] == "gemini-helium-medium"
    for key in ("l3_subagent", "worker", "subagent"):
        assert models[key] == "gemini-helium-low", f"models[{key!r}] != gemini-helium-low"

    assert cfg["gear_state"]["default"] == "eco"
    expected_gears = {
        "eco": {
            "l0": ["gemini-4-neon-high"],
            "l1": ["gemini-helium-high"],
            "l2": ["gemini-helium-medium"],
            "l3": ["gemini-helium-low"],
            "worker": ["gemini-helium-low"],
        },
        "cruise": {
            "l0": ["gemini-4-neon-high"],
            "l1": ["gemini-helium-high"],
            "l2": ["gemini-helium-medium"],
            "l3": ["gemini-helium-medium"],
            "worker": ["gemini-helium-low"],
        },
        "high": {
            "l0": ["gemini-4-neon-xhigh"],
            "l1": ["gemini-4-neon-high"],
            "l2": ["gemini-helium-high"],
            "l3": ["gemini-helium-medium"],
            "worker": ["gemini-helium-medium"],
        },
        "overdrive": {
            "l0": ["gemini-4-neon-xhigh"],
            "l1": ["gemini-4-neon-high"],
            "l2": ["gemini-4-neon-high"],
            "l3": ["gemini-helium-high"],
            "worker": ["gemini-helium-medium"],
        },
    }
    for gear, expected in expected_gears.items():
        g_models = cfg["gears"][gear]["models"]
        for tier, expected_models in expected.items():
            assert g_models[tier] == expected_models, f"gears[{gear!r}].models[{tier!r}] != {expected_models!r}"

    assert "hydrogen" in cfg["banned_models"]["universal_substrings"]


def test_fallback_defaults_match_helium_defaults() -> None:
    cl = config_loader._FALLBACK_DEFAULTS
    assert cl["models"]["l0"] == "gemini-4-neon-high"
    assert cl["models"]["l1"] == "gemini-helium-high"
    assert cl["models"]["l2"] == "gemini-helium-medium"
    assert cl["models"]["l3"] == "gemini-helium-medium"
    for key in ("l3_subagent", "worker", "subagent"):
        assert cl["models"][key] == "gemini-helium-low"
    assert cl["gear_state"]["default"] == "eco"

    cli = fractalpus_cli._FALLBACK_DEFAULT_CONFIG
    assert cli["models"]["l0"] == "gemini-4-neon-high"
    assert cli["models"]["l1"] == "gemini-helium-high"
    assert cli["models"]["l2"] == "gemini-helium-medium"
    assert cli["models"]["l3"] == "gemini-helium-medium"
    for key in ("l3_subagent", "worker", "subagent"):
        assert cli["models"][key] == "gemini-helium-low"
