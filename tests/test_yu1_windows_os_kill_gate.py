"""Behavioral tests for YU-1: Windows os.kill guards and AST CI gate (#7681)."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts import windows_no_window_gate


def test_ast_gate_rejects_unguarded_os_kill(tmp_path: Path) -> None:
    target = tmp_path / "bad_kill.py"
    target.write_text(
        "import os\n"
        "def check(pid: int) -> bool:\n"
        "    os.kill(pid, 0)\n"
        "    return True\n",
        encoding="utf-8",
    )
    violations = windows_no_window_gate.scan_file(target)
    assert len(violations) == 1
    assert violations[0]["call"] == "os.kill"
    assert "os.name == 'nt'" in violations[0]["message"]


def test_ast_gate_accepts_guarded_os_kill(tmp_path: Path) -> None:
    target = tmp_path / "good_kill.py"
    target.write_text(
        "import os\n"
        "def check(pid: int) -> bool:\n"
        "    if os.name == 'nt':\n"
        "        return False\n"
        "    os.kill(pid, 0)\n"
        "    return True\n",
        encoding="utf-8",
    )
    assert windows_no_window_gate.scan_file(target) == []


def test_reap_orphans_skips_os_kill_on_windows() -> None:
    from fractalpus.autopilot import cross_os_proc
    from fractalpus.bus import reap_orphans

    with (
        patch.object(os, "name", "nt"),
        patch.object(os, "kill", side_effect=AssertionError("os.kill called on Windows")),
        patch.object(cross_os_proc, "is_pid_alive", return_value=True),
    ):
        assert reap_orphans._is_pid_alive_safe(12345) is True


def test_restart_recovery_skips_os_kill_on_windows() -> None:
    from fractalpus.autopilot import cross_os_proc
    from fractalpus.bus import restart_recovery

    with (
        patch.object(os, "name", "nt"),
        patch.object(os, "kill", side_effect=AssertionError("os.kill called on Windows")),
        patch.object(cross_os_proc, "is_pid_alive", return_value=False),
    ):
        assert restart_recovery._is_pid_alive(12345) is False


def test_intervention_bridge_skips_os_kill_on_windows() -> None:
    from fractalpus.autopilot import cross_os_proc
    from fractalpus.metacognition import intervention_bridge

    with (
        patch.object(os, "name", "nt"),
        patch.object(os, "kill", side_effect=AssertionError("os.kill called on Windows")),
        patch.object(cross_os_proc, "is_pid_alive", return_value=True),
    ):
        assert intervention_bridge._is_pid_alive(12345) is True


def test_release_train_skips_os_kill_on_windows() -> None:
    from fractalpus.autopilot import cross_os_proc, daemon_supervisor
    from fractalpus.autopilot.subsystems import release_train

    with (
        patch.object(os, "name", "nt"),
        patch.object(os, "kill", side_effect=AssertionError("os.kill called on Windows")),
        patch.object(daemon_supervisor, "is_pid_alive", side_effect=RuntimeError("boom")),
        patch.object(cross_os_proc, "is_pid_alive", return_value=True),
    ):
        assert release_train._pid_is_alive(12345) is True


@pytest.mark.parametrize(
    "module_path,func_name",
    [
        ("fractalpus.autopilot.daemon_supervisor", "_terminate_pid"),
        ("fractalpus.autopilot.multi_repo_hub", "_terminate_hub_pid"),
    ],
)
def test_terminate_helpers_avoid_os_kill_on_windows(module_path: str, func_name: str) -> None:
    mod = __import__(module_path, fromlist=[func_name])
    source = Path(mod.__file__).read_text(encoding="utf-8")
    assert 'if os.name == "nt":\n        return False' in source
