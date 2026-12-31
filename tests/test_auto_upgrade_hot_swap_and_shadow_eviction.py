"""Behavioral tests for auto-upgrade hot-swap, WinError 32 shadow neutralization, and host Python discovery."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import fractalpus.local_self_upgrade as lsu
from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
from fractalpus.upgrade_cells import local_main_sync as lms
from fractalpus.upgrade_cells import shadow_eviction as se


def _init_git_repo(repo_dir: Path, branch: str = "main") -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", branch], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True)
    (repo_dir / "README.md").write_text("# test\n", encoding="utf-8")
    (repo_dir / "plugin.json").write_text('{"name":"fractalpus","version":"9.1.0"}\n', encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    return repo_dir


def test_hot_swap_runs_by_default_during_active_goal_shift_and_defers_only_when_opted_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    active_dir = repo / ".ops" / "shifts" / "active"
    active_dir.mkdir(parents=True, exist_ok=True)
    (active_dir / "l0-goal.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-goal-l0",
                "level": "L0",
                "status": "active",
                "pid": os.getpid(),
            }
        ),
        encoding="utf-8",
    )

    # Default run_local_self_upgrade hot-swaps live (dry_run=True exercises past the shift gate).
    res_default = lsu.run_local_self_upgrade(repo, dry_run=True, probe_where=False)
    assert res_default["ok"] is True
    assert res_default.get("deferred") is not True
    assert res_default["dry_run"] is True

    # Opt-in defer_if_active=True defers cleanly.
    res_opt_in = lsu.run_local_self_upgrade(
        repo,
        dry_run=False,
        probe_where=False,
        defer_if_active=True,
    )
    assert res_opt_in["ok"] is True
    assert res_opt_in["deferred"] is True
    assert res_opt_in["status"] == "deferred_active_shifts"
    assert res_opt_in["active_shift_ids"] == ["cid-goal-l0"]

    # AutopilotDaemonSupervisor also hot-swaps by default and defers only on explicit opt-in.
    sup = AutopilotDaemonSupervisor(
        repo_dir=repo,
        shifts_dir=active_dir,
        subsystems=("local_self_upgrade",),
    )
    calls: list[dict[str, Any]] = []

    def fake_upgrade(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"ok": True, "status": "upgraded"}

    monkeypatch.setattr(lsu, "run_local_self_upgrade", fake_upgrade)

    sup_default = sup._run_local_self_upgrade(dry_run=False)
    assert sup_default["ok"] is True
    assert sup_default["status"] == "upgraded"
    assert len(calls) == 1

    sup_deferred = sup._run_local_self_upgrade(dry_run=False, defer_if_active=True)
    assert sup_deferred["ok"] is True
    assert sup_deferred["deferred"] is True
    assert len(calls) == 1


def test_deferred_local_main_sync_never_reports_unswapped_target_version_as_activated(
    tmp_path: Path,
) -> None:
    import argparse

    repo = _init_git_repo(tmp_path / "sync_repo")
    plugins_dir = tmp_path / "plugins"
    live_plugin = plugins_dir / "fractalpus"
    live_plugin.mkdir(parents=True, exist_ok=True)
    (live_plugin / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "8.9.0"}) + "\n",
        encoding="utf-8",
    )

    def fake_upgrade_runner(_ns: argparse.Namespace) -> int:
        print(
            json.dumps(
                {
                    "ok": True,
                    "deferred": True,
                    "status": "deferred_active_shifts",
                    "reason": "active_shifts_running",
                    "active_shifts": 1,
                }
            )
        )
        return 0

    args = argparse.Namespace(
        local_main=True,
        repo=str(repo),
        repo_root=str(repo),
        plugins_dir=str(plugins_dir),
        dry_run=False,
        skip_native=True,
        skip_wheel=True,
        json=True,
    )
    result = lms.run_local_main_with_full_sync(
        args,
        upgrade_runner=fake_upgrade_runner,
        repo_root=repo,
        plugins_dir=plugins_dir,
        home_dir=tmp_path / "home",
    )
    receipt = result["receipt"]
    assert receipt["deferred"] is True
    assert receipt["activated"] is False
    assert receipt["activated_version"] == "8.9.0"
    assert receipt["activated_commit_sha"] == ""
    assert receipt["target_version"] == "9.1.0"
    assert result["hint"] == "plugin swap deferred due to active shifts; re-run with --force to swap live"


def test_check_active_shifts_ignores_zombie_archived_and_stale_embedded_timestamps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "zombie_repo"
    active_dir = repo / ".ops" / "shifts" / "active"
    shifts_dir = repo / ".ops" / "shifts"
    active_dir.mkdir(parents=True, exist_ok=True)

    # 1. Zombie card with old launch_utc even though file mtime is fresh.
    (active_dir / "zombie-old-launch.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-zombie-old",
                "status": "active",
                "launch_utc": "2020-01-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    # 2. Archived timestamp present even though status says active.
    (active_dir / "archived-ts.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-archived-ts",
                "status": "active",
                "archived_utc": "2026-12-30T10:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    # 3. Rotated status.
    (active_dir / "rotated.json").write_text(
        json.dumps({"conversation_id": "cid-rotated", "status": "rotated"}),
        encoding="utf-8",
    )
    # 4. Dead PID.
    (active_dir / "dead-pid.json").write_text(
        json.dumps({"conversation_id": "cid-dead-pid", "status": "active", "pid": 99999999}),
        encoding="utf-8",
    )
    # 5. Same shift_id active in active/ but superseded/retired in shifts/ -> excluded.
    (active_dir / "dup-active.json").write_text(
        json.dumps({"conversation_id": "cid-superseded", "status": "active", "pid": os.getpid()}),
        encoding="utf-8",
    )
    (shifts_dir / "dup-retired.json").write_text(
        json.dumps({"conversation_id": "cid-superseded", "status": "superseded"}),
        encoding="utf-8",
    )

    monkeypatch.setattr(lsu, "_is_pid_alive_safe", lambda pid: pid == os.getpid())

    state = lsu.check_active_shifts_for_upgrade(repo)
    assert state["active_shifts"] == 0
    assert state["active_shift_ids"] == []


def test_evict_shadow_winerror32_kills_only_shadow_pids_and_retries_move(
    tmp_path: Path,
) -> None:
    plugins_dir = tmp_path / "plugins"
    live_dir = plugins_dir / "fractalpus"
    shadow_dir = plugins_dir / ".fractalpus.backup.20261230"
    other_shadow = plugins_dir / ".fractalpus.backup.202612309"
    live_dir.mkdir(parents=True)
    shadow_dir.mkdir(parents=True)
    other_shadow.mkdir(parents=True)
    (live_dir / "plugin.json").write_text('{"version":"9.1.0"}\n', encoding="utf-8")
    (shadow_dir / "plugin.json").write_text('{"version":"8.0.0"}\n', encoding="utf-8")

    killed_pids: list[int] = []
    lock_released = False

    def fake_lister() -> list[dict[str, Any]]:
        return [
            {
                "pid": 42424,
                "name": "python.exe",
                "executable_path": "C:\\Python313\\python.exe",
                "cmdline": f'python.exe "{shadow_dir / "hooks" / "mcp_server.py"}"',
            },
            {
                "pid": 51515,
                "name": "antigravity.exe",
                "executable_path": str(shadow_dir / "antigravity.exe"),
                "cmdline": str(shadow_dir),
            },
            {
                "pid": 61616,
                "name": "python.exe",
                "executable_path": "C:\\Python313\\python.exe",
                "cmdline": f'python.exe "{live_dir / "hooks" / "mcp_server.py"}"',
            },
            {
                "pid": 71717,
                "name": "python.exe",
                "executable_path": "C:\\Python313\\python.exe",
                "cmdline": f'python.exe "{other_shadow / "hooks" / "mcp_server.py"}"',
            },
        ]

    def fake_killer(pid: int) -> bool:
        nonlocal lock_released
        killed_pids.append(pid)
        if pid == 42424:
            lock_released = True
        return True

    def flaky_move(src: Path, dest: Path) -> None:
        if src == shadow_dir and not lock_released:
            err = PermissionError("sharing violation")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        os.replace(src, dest)

    res = se.evict_shadow_plugin_dirs_resilient(
        plugins_dir,
        max_attempts=2,
        retry_delay_s=0.0,
        move_fn=flaky_move,
        process_lister=fake_lister,
        process_killer=fake_killer,
    )
    assert res["ok"] is True
    assert res["degraded"] is False
    assert killed_pids == [42424]
    assert not shadow_dir.exists()
    assert (live_dir / "plugin.json").is_file()


def test_evict_shadow_winerror32_neutralizes_manifests_when_still_locked(
    tmp_path: Path,
) -> None:
    plugins_dir = tmp_path / "plugins"
    live_dir = plugins_dir / "fractalpus"
    shadow_dir = plugins_dir / ".fractalpus.backup.locked"
    (live_dir / "rules").mkdir(parents=True)
    (shadow_dir / "rules").mkdir(parents=True)

    for base in (live_dir, shadow_dir):
        (base / "plugin.json").write_text('{"name":"fractalpus"}\n', encoding="utf-8")
        (base / "hooks.json").write_text("{}\n", encoding="utf-8")
        (base / "mcp_config.json").write_text("{}\n", encoding="utf-8")
        (base / "rules" / "AGENTS.md").write_text("# rules\n", encoding="utf-8")

    def always_locked(_src: Path, _dest: Path) -> None:
        err = PermissionError("locked by sqlite")
        err.winerror = 32  # type: ignore[attr-defined]
        raise err

    res = se.evict_shadow_plugin_dirs_resilient(
        plugins_dir,
        max_attempts=2,
        retry_delay_s=0.0,
        move_fn=always_locked,
        process_lister=list,
        process_killer=lambda _pid: False,
    )
    assert res["ok"] is True
    assert res["degraded"] is True
    assert len(res["deferred"]) == 1
    entry = res["deferred"][0]
    assert entry["neutralized"] is True
    assert set(entry["neutralized_files"]) == {
        "plugin.json",
        "hooks.json",
        "mcp_config.json",
        "rules/AGENTS.md",
    }
    # Shadow manifests are gone; live plugin manifests are untouched.
    assert not (shadow_dir / "plugin.json").exists()
    assert not (shadow_dir / "hooks.json").exists()
    assert not (shadow_dir / "mcp_config.json").exists()
    assert not (shadow_dir / "rules" / "AGENTS.md").exists()
    assert (live_dir / "plugin.json").is_file()
    assert (live_dir / "rules" / "AGENTS.md").is_file()

    # Refusal guard on live directory itself.
    refused = se.neutralize_locked_shadow_plugin_dir(live_dir)
    assert refused["refused"] is True
    assert (live_dir / "plugin.json").is_file()


def test_discover_standard_host_pythons_finds_localappdata_python313_and_conda(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.name != "nt":
        pytest.skip("Windows-specific standard host Python layout test")

    local_app = tmp_path / "LocalAppData"
    user_prof = tmp_path / "UserProfile"
    py313 = local_app / "Programs" / "Python" / "Python313" / "python.exe"
    py311 = local_app / "Programs" / "Python" / "Python311" / "python.exe"
    conda_py = user_prof / "miniconda3" / "python.exe"
    for exe in (py313, py311, conda_py):
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"MZ")

    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    monkeypatch.setenv("USERPROFILE", str(user_prof))
    monkeypatch.setenv("PROGRAMFILES", str(tmp_path / "ProgramFiles"))
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path / "ProgramData"))
    monkeypatch.setattr(
        lsu.subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess(args=["py", "-0p"], returncode=0, stdout="", stderr=""),
    )

    found = lsu._discover_standard_host_pythons()
    norm_found = {os.path.normcase(os.path.normpath(p)) for p in found}
    assert os.path.normcase(os.path.normpath(str(py313))) in norm_found
    assert os.path.normcase(os.path.normpath(str(py311))) in norm_found
    assert os.path.normcase(os.path.normpath(str(conda_py))) in norm_found
    assert lsu.discover_host_python_interpreters is lsu.discover_local_python_interpreters
    assert sys.executable
