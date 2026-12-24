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
        "[FRACTAL-TOPOLOGY GUARD] L1 | GREEN | >=4 files: launch-one --level L2 | "
        "1-3 files: launch-sniper --sniper-file <f>"
    )

    r_l2 = guard.handle_payload({"cwd": str(tmp_path), "level": "L2", "invocationNum": 0})
    msg_l2 = r_l2["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert msg_l2 == (
        "[FRACTAL-TOPOLOGY GUARD] L2 | GREEN | >=4 files: launch-one --level L3 | "
        "1-3 files: launch-sniper --sniper-file <f>"
    )
