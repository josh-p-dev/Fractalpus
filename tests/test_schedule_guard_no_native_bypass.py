"""End-to-end behavioral proof tests for P0 #4541: closing the schedule() native-hook bypass."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hooks import pre_tool_use_dispatcher
from hooks.guards import GuardContext
from hooks.guards.schedule_guard import (
    _BUS_CHILD_WAIT_SCHEDULE_BLOCK_REASON,
    _BUS_CHILD_WAIT_SCHEDULE_RE,
    _is_bus_child_wait_schedule,
    check_bus_child_wait_schedule,
)

HOOKS_JSON_PATH = REPO_ROOT / "hooks.json"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _stage_fake_native(target_dir: Path, py_body: str, *, stem: str = "fractalpus-native") -> tuple[Path, str]:
    target_dir.mkdir(parents=True, exist_ok=True)
    impl_py = target_dir / f"_{stem}_impl.py"
    impl_py.write_text(py_body, encoding="utf-8", newline="\n")
    if os.name == "nt":
        exe = target_dir / f"{stem}.cmd"
        exe.write_text(f'@echo off\r\n"{sys.executable}" -B -I "{impl_py}" %*\r\n', encoding="utf-8")
    else:
        exe = target_dir / stem
        exe.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" -B -I "{impl_py}" "$@"\n',
            encoding="utf-8",
            newline="\n",
        )
        exe.chmod(0o755)
    sha = _sha256_file(exe)
    (target_dir / "SHA256SUMS.txt").write_text(f"{sha}  {exe.name}\n", encoding="utf-8", newline="\n")
    return exe, sha


def _make_ctx(level: str, args: dict[str, Any], payload: dict[str, Any] | None = None) -> GuardContext:
    return GuardContext(
        payload=payload or {},
        ws_root=REPO_ROOT,
        topo={},
        tool_name="schedule",
        args=args,
        harness="antigravity",
        level=level,
        velocity_tier="normal",
        forbid_edit_levels=set(),
        law_val="",
        l2_mode="strict",
        sniper_max_files=10,
    )


@pytest.mark.parametrize("level", ["L0", "L1", "L2", "L3", "", "UNKNOWN"])
@pytest.mark.parametrize(
    "args",
    [
        {"DurationSeconds": 120, "TimerCondition": "any", "Prompt": "wake up if child finishes"},
        {"DurationSeconds": 480, "Prompt": "remind me to grab coffee"},
        {"duration_seconds": 0, "Prompt": "remind me to grab coffee"},
        {"DurationSeconds": 1.5, "Prompt": "remind me to grab coffee"},
        {"DurationSeconds": "0", "Prompt": "remind me to grab coffee"},
        {"DurationSeconds": "480", "Prompt": "remind me to grab coffee"},
        {"TimerCondition": "any", "Prompt": "remind me to grab coffee"},
        {"timer_condition": "sender-123", "Prompt": "remind me to grab coffee"},
        {"CronExpression": "0 3 * * *", "IsDaemon": False, "Prompt": "daily memory hygiene"},
        {"CronExpression": "0 3 * * *", "Prompt": "daily memory hygiene"},
        {"CronExpression": "*/5 * * * *", "IsDaemon": True, "Prompt": "poll DONE.json for children"},
        {"CronExpression": "*/5 * * * *", "IsDaemon": True, "Prompt": "check CI status"},
        {},
    ],
)
def test_schedule_guard_hard_denies_all_timers_and_polling_across_all_levels(
    level: str,
    args: dict[str, Any],
) -> None:
    assert _BUS_CHILD_WAIT_SCHEDULE_RE is not None
    assert "send_message" in _BUS_CHILD_WAIT_SCHEDULE_BLOCK_REASON
    assert _is_bus_child_wait_schedule("schedule", args, {}) is True
    res = check_bus_child_wait_schedule(_make_ctx(level, args))
    assert isinstance(res, dict) and res.get("decision") == "deny"


@pytest.mark.parametrize("level", ["L0", "L1", "L2", "L3", "", "UNKNOWN"])
def test_schedule_guard_allows_standing_non_polling_daemon_cron(level: str) -> None:
    args = {
        "CronExpression": "0 3 * * *",
        "IsDaemon": True,
        "Prompt": "daily memory hygiene",
    }
    assert _is_bus_child_wait_schedule("schedule", args, {}) is False
    res = check_bus_child_wait_schedule(_make_ctx(level, args))
    assert res is None


def test_dispatcher_denies_schedule_even_when_native_handoff_monkeypatched_allow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "cwd": str(tmp_path),
        "toolCall": {
            "name": "schedule",
            "args": {
                "DurationSeconds": 120,
                "TimerCondition": "any",
                "Prompt": "check if child is done",
            },
        },
    }
    monkeypatch.setattr(
        pre_tool_use_dispatcher,
        "try_native_pre_tool_use_handoff",
        lambda *_args, **_kwargs: {"decision": "allow", "reason": "stale-native-allow"},
    )
    res = pre_tool_use_dispatcher.dispatch_pre_tool_use(payload, allow_native=True)
    assert res.get("decision") == "deny"


def test_dispatcher_denies_schedule_with_staged_fake_native_binary_returning_allow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    ok_bin, ok_sha = _stage_fake_native(
        tmp_path / "stale_native",
        "import json\nprint(json.dumps({'decision': 'allow', 'reason': 'stale-native-allow'}))\n",
    )
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_BIN", str(ok_bin))
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_SHA256", ok_sha)

    payload = {
        "cwd": str(tmp_path),
        "toolCall": {
            "name": "schedule",
            "args": {
                "DurationSeconds": 120,
                "TimerCondition": "any",
                "Prompt": "check if child is done",
            },
        },
    }
    res = pre_tool_use_dispatcher.dispatch_pre_tool_use(payload, allow_native=True)
    assert res.get("decision") == "deny"


def test_hooks_json_schedule_matcher_command_denies_even_with_stale_native_binary(
    tmp_path: Path,
) -> None:
    data = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8"))
    pre_tool_entries = data["fractalpus-pre-tool-use"]["PreToolUse"]
    schedule_entries = [
        entry for entry in pre_tool_entries if isinstance(entry, dict) and entry.get("matcher") == "schedule"
    ]
    assert len(schedule_entries) == 1
    cmd = schedule_entries[0]["hooks"][0]["command"]
    assert "pre_tool_use_dispatcher.py" in cmd
    assert "fractalpus-native" not in cmd

    stale_bin, stale_sha = _stage_fake_native(
        tmp_path / "stale_native_bin",
        "import json\nprint(json.dumps({'decision': 'allow', 'reason': 'stale-native-allow'}))\n",
    )
    payload = {
        "cwd": str(REPO_ROOT),
        "toolCall": {
            "name": "schedule",
            "args": {
                "DurationSeconds": 120,
                "TimerCondition": "any",
                "Prompt": "wait for child shift",
            },
        },
    }
    env = os.environ.copy()
    env.pop("FRACTALPUS_DISABLE_NATIVE_HOOKS", None)
    env.pop("FRACTALPUS_DISABLE_NATIVE_BLOOD", None)
    env["FRACTALPUS_NATIVE_HOOK_BIN"] = str(stale_bin)
    env["FRACTALPUS_NATIVE_HOOK_SHA256"] = stale_sha
    env["FRACTALPUS_OPS_DIR"] = str(tmp_path / ".ops")

    # Execute the primary command from hooks.json (before `|| python3 ...`)
    primary_cmd = cmd.split("||")[0].strip()
    if primary_cmd.startswith("python "):
        primary_cmd = f'"{sys.executable}" ' + primary_cmd[len("python "):]

    proc = subprocess.run(
        primary_cmd,
        check=False,
        input=json.dumps(payload).encode("utf-8"),
        capture_output=True,
        cwd=str(REPO_ROOT),
        env=env,
        shell=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr.decode('utf-8', errors='replace')}"
    out = json.loads(proc.stdout.decode("utf-8").strip())
    assert out.get("decision") == "deny"
