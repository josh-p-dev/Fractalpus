from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fractalpus.upgrade_cells import shadow_eviction

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_default_list_processes_nt_passes_silent_kwargs() -> None:
    sentinel = {"creationflags": 0x08000000}
    captured: list[dict[str, object]] = []

    def fake_run(*args, **kwargs):
        captured.append(kwargs)
        return SimpleNamespace(returncode=0, stdout='[{"ProcessId": 123, "Name": "python.exe"}]')

    with (
        patch.object(shadow_eviction.os, "name", "nt"),
        patch.object(shadow_eviction, "windows_silent_subprocess_kwargs", return_value=sentinel),
        patch.object(shadow_eviction.subprocess, "run", side_effect=fake_run),
    ):
        result = shadow_eviction._default_list_processes()

    assert len(captured) == 1
    assert captured[0].get("creationflags") == 0x08000000
    assert result == [
        {"pid": 123, "name": "python.exe", "executable_path": "", "cmdline": ""}
    ]


def test_default_list_processes_posix_passes_silent_kwargs() -> None:
    sentinel = {"creationflags": 0x08000000}
    captured: list[dict[str, object]] = []

    def fake_run(*args, **kwargs):
        captured.append(kwargs)
        return SimpleNamespace(returncode=0, stdout="123 python python -m http.server\n")

    with (
        patch.object(shadow_eviction.os, "name", "posix"),
        patch.object(shadow_eviction, "windows_silent_subprocess_kwargs", return_value=sentinel),
        patch.object(shadow_eviction.subprocess, "run", side_effect=fake_run),
    ):
        result = shadow_eviction._default_list_processes()

    assert len(captured) == 1
    assert captured[0].get("creationflags") == 0x08000000
    assert result == [
        {"pid": 123, "name": "python", "executable_path": "", "cmdline": "python -m http.server"}
    ]


def test_default_kill_pid_nt_passes_silent_kwargs() -> None:
    sentinel = {"creationflags": 0x08000000}
    captured: list[dict[str, object]] = []

    def fake_run(*args, **kwargs):
        captured.append(kwargs)
        return SimpleNamespace(returncode=0, stdout="")

    with (
        patch.object(shadow_eviction.os, "name", "nt"),
        patch.object(shadow_eviction.os, "kill"),
        patch.object(shadow_eviction, "windows_silent_subprocess_kwargs", return_value=sentinel),
        patch.object(shadow_eviction.subprocess, "run", side_effect=fake_run),
    ):
        killed = shadow_eviction._default_kill_pid(99999)

    assert killed is True
    assert len(captured) == 1
    assert captured[0].get("creationflags") == 0x08000000


def test_windows_no_window_gate_script_exits_zero() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(REPO_ROOT / "scripts" / "windows_no_window_gate.py")],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
        **shadow_eviction.windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"windows_no_window_gate.py failed:\n{proc.stdout}\n{proc.stderr}"
