"""Tests for schedule() bus-child wait blocking and PreInvocation sniper+launch-one reminders."""
from __future__ import annotations

from pathlib import Path
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HOOKS_DIR = _REPO_ROOT / "hooks"
if str(_HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(_HOOKS_DIR))

import fractal_topology_guard as guard  # noqa: E402


EXPECTED_BLOCK_REASON = (
    "Do not use blind schedule() timers to wait for bus children — use "
    "fractalpus bus watch --parent-cid <cid> --shifts-dir <dir> --wake-mode any "
    "(WaitMsBeforeAsync=500), which wakes in ~2s."
)


@pytest.mark.parametrize("level", ["L1", "L2"])
@pytest.mark.parametrize(
    "prompt",
    [
        "Check if DONE.json exists for child shift",
        "Poll for bus child completion",
        "Waiting for L2 child to finish",
        "Check launch-sniper shift deliverable.md",
    ],
)
def test_schedule_duration_blocked_when_waiting_for_bus_child(
    tmp_path: Path, level: str, prompt: str
) -> None:
    payload = {
        "cwd": str(tmp_path),
        "level": level,
        "toolCall": {
            "name": "schedule",
            "args": {
                "DurationSeconds": 60,
                "Prompt": prompt,
            },
        },
    }
    res = guard.handle_payload(payload)
    assert res.get("decision") == "deny", res
    assert res.get("reason") == EXPECTED_BLOCK_REASON


def test_schedule_duration_blocked_via_payload_context(tmp_path: Path) -> None:
    payload = {
        "cwd": str(tmp_path),
        "level": "L1",
        "context": "Waiting for DONE.json from bus child",
        "toolCall": {
            "name": "schedule",
            "args": {
                "DurationSeconds": 30,
                "Prompt": "Wake up",
            },
        },
    }
    res = guard.handle_payload(payload)
    assert res.get("decision") == "deny", res
    assert res.get("reason") == EXPECTED_BLOCK_REASON


def test_schedule_duration_allowed_for_non_bus_prompt(tmp_path: Path) -> None:
    payload = {
        "cwd": str(tmp_path),
        "level": "L1",
        "toolCall": {
            "name": "schedule",
            "args": {
                "DurationSeconds": 120,
                "Prompt": "Check GitHub Actions CI status on PR #42",
            },
        },
    }
    res = guard.handle_payload(payload)
    assert res.get("decision") == "allow", res


def test_schedule_cron_without_duration_allowed(tmp_path: Path) -> None:
    payload = {
        "cwd": str(tmp_path),
        "level": "L2",
        "toolCall": {
            "name": "schedule",
            "args": {
                "CronExpression": "*/5 * * * *",
                "Prompt": "Check DONE.json",
            },
        },
    }
    res = guard.handle_payload(payload)
    assert res.get("decision") == "allow", res


def test_preinvocation_reminder_shows_both_paths_for_l1_and_l2(tmp_path: Path) -> None:
    r_l1 = guard.handle_payload({"cwd": str(tmp_path), "level": "L1", "invocationNum": 0})
    msg_l1 = r_l1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert msg_l1 == (
        "[FRACTAL-TOPOLOGY GUARD] L1 | GREEN | >=11 files: launch-one --level L2 | "
        "1-10 files: launch-sniper --sniper-file <f>"
    )

    r_l2 = guard.handle_payload({"cwd": str(tmp_path), "level": "L2", "invocationNum": 0})
    msg_l2 = r_l2["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert msg_l2 == (
        "[FRACTAL-TOPOLOGY GUARD] L2 | GREEN | >=11 files: launch-one --level L3 | "
        "1-10 files: launch-sniper --sniper-file <f>"
    )


@pytest.mark.parametrize("section", ["topology", "adaptive_topology"])
def test_preinvocation_pulse_honors_custom_sniper_max_files(tmp_path: Path, section: str) -> None:
    import json

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({section: {"sniper_max_files": 4}}),
        encoding="utf-8",
    )

    r_l1 = guard.handle_payload({"cwd": str(tmp_path), "level": "L1", "invocationNum": 0})
    msg_l1 = r_l1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert msg_l1 == (
        "[FRACTAL-TOPOLOGY GUARD] L1 | GREEN | >=5 files: launch-one --level L2 | "
        "1-4 files: launch-sniper --sniper-file <f>"
    )

    r_l2 = guard.handle_payload({"cwd": str(tmp_path), "level": "L2", "invocationNum": 0})
    msg_l2 = r_l2["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert msg_l2 == (
        "[FRACTAL-TOPOLOGY GUARD] L2 | GREEN | >=5 files: launch-one --level L3 | "
        "1-4 files: launch-sniper --sniper-file <f>"
    )


def test_hooks_json_registers_schedule_matcher_for_topology_guard() -> None:
    import json

    hooks_data = json.loads((_REPO_ROOT / "hooks.json").read_text(encoding="utf-8"))
    pre_tool_use = hooks_data["fractalpus-topology-guard"]["PreToolUse"]
    schedule_entries = [e for e in pre_tool_use if e.get("matcher") == "schedule"]
    assert schedule_entries, "hooks.json must register matcher 'schedule' under fractalpus-topology-guard.PreToolUse"
    commands = [
        h.get("command", "")
        for entry in schedule_entries
        for h in entry.get("hooks", [])
    ]
    assert any("hooks/fractal_topology_guard.py" in cmd for cmd in commands), commands


@pytest.mark.parametrize("level", ["L0", "L1", "L2"])
def test_schedule_timer_condition_fallback_blocked(tmp_path: Path, level: str) -> None:
    payload = {
        "cwd": str(tmp_path),
        "level": level,
        "toolCall": {
            "name": "schedule",
            "args": {
                "DurationSeconds": 120,
                "TimerCondition": "any",
                "Prompt": "Waiting reactively for l2_w2a_merge... fallback",
            },
        },
    }
    res = guard.handle_payload(payload)
    assert res.get("decision") == "deny", res
    assert res.get("reason") == EXPECTED_BLOCK_REASON


def test_direct_invocation_without_pythonpath_loads_sibling_helpers() -> None:
    import json
    import os
    import subprocess

    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    payload = {"level": "L1", "toolCall": {"name": "run_command", "args": {"CommandLine": "echo ok"}}}
    proc = subprocess.run(
        [sys.executable, str(_HOOKS_DIR / "fractal_topology_guard.py")],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=str(_REPO_ROOT),
        env=env,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == "", proc.stderr
    data = json.loads(proc.stdout)
    assert data.get("decision") == "allow", data


@pytest.mark.parametrize("level", ["L1", "L2"])
def test_set_content_ops_dir_encoding_utf8_no_false_positive(tmp_path: Path, level: str) -> None:
    import json

    repo = tmp_path / "repo"
    ops_dir = tmp_path / "ops_runtime"
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    ops_dir.mkdir(parents=True, exist_ok=True)
    (repo / ".ops" / "fractalpus.json").write_text(
        json.dumps(
            {
                "topology": {"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0},
                "paths": {"ops_runtime_dir": str(ops_dir)},
            }
        ),
        encoding="utf-8",
    )
    payload = {
        "cwd": str(repo),
        "level": level,
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": f'Set-Content -Path {ops_dir / "note.md"} -Value "ok" -Encoding UTF8'},
        },
    }
    res = guard.handle_payload(payload)
    assert res.get("decision") == "allow", (level, res)
