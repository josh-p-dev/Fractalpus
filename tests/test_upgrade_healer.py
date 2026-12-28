"""Behavioral tests for dirty-install self-healer (#3271)."""

from __future__ import annotations

import argparse
import errno
import json
import os
from pathlib import Path
import sys
from typing import Any

import pytest

from fractalpus.commands import upgrade_cmd
from fractalpus.doctor_cells import env_parity, locks
from fractalpus.upgrade_cells import (
    evict_shadow_plugin_dirs_resilient,
    find_stale_mcp_daemon_pids,
    heal_dirty_install,
    is_missing_path_error,
    reconcile_ops_lockfile,
    recycle_mcp_pids,
    remove_path_resilient,
    repair_hooks_json,
    scan_site_packages_conflicts,
)


def _make_os_error(winerror: int, msg: str = "os error") -> OSError:
    err = OSError(errno.EACCES if winerror == 32 else errno.ENOENT, msg)
    err.winerror = winerror  # type: ignore[attr-defined]
    return err


def _make_temp_repo(tmp_path: Path, version: str = "9.9.9") -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    plugins = tmp_path / "plugins"
    repo.mkdir()
    plugins.mkdir()
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "fractalpus"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    return repo, plugins


# ---------------------------------------------------------------------------
# 1. Split-brain & pip debris dry-run & apply
# ---------------------------------------------------------------------------


def test_split_brain_and_debris_dry_run_vs_apply(tmp_path: Path) -> None:
    repo, plugins = _make_temp_repo(tmp_path, version="9.9.9")
    sp = tmp_path / "site-packages"
    sp.mkdir()

    current_dist = sp / "fractalpus-9.9.9.dist-info"
    stale_egg = sp / "fractalpus-0.1.0.egg"
    stale_egg_info = sp / "fractalpus-0.2.0.egg-info"
    stale_dist = sp / "fractalpus-0.3.0.dist-info"
    debris_tilde_plus = sp / "~+ractalpus-0.3.0.dist-info"
    debris_tilde_minus = sp / "~-fractalpus-0.2.0"

    for d in (
        current_dist,
        stale_egg,
        stale_egg_info,
        stale_dist,
        debris_tilde_plus,
        debris_tilde_minus,
    ):
        d.mkdir()
        (d / "METADATA").write_text("Name: fractalpus\n", encoding="utf-8")

    probed: list[str] = []

    def fake_prober(py_path: str | Path) -> dict[str, Any]:
        probed.append(str(py_path))
        return {"ok": True, "python": str(py_path), "version": "9.9.9"}

    dry_scan = scan_site_packages_conflicts(
        site_packages_dirs=[sp],
        authoritative_version="9.9.9",
    )
    assert len(dry_scan["conflicts"]) == 3
    assert len(dry_scan["debris"]) == 2

    dry_report = heal_dirty_install(
        repo_root=repo,
        plugins_dir=plugins,
        dry_run=True,
        site_packages_dirs=[sp],
        python_prober=fake_prober,
        process_lister=lambda: [],
        run_doctor_check=False,
    )
    assert dry_report["ok"] is True
    assert dry_report["dry_run"] is True
    assert len(dry_report["split_brain"]["conflicts"]) == 3
    assert len(dry_report["split_brain"]["debris"]) == 2
    assert dry_report["split_brain"]["removed"] == []
    assert stale_egg.exists()
    assert stale_egg_info.exists()
    assert stale_dist.exists()
    assert debris_tilde_plus.exists()
    assert debris_tilde_minus.exists()
    assert current_dist.exists()

    apply_report = heal_dirty_install(
        repo_root=repo,
        plugins_dir=plugins,
        dry_run=False,
        site_packages_dirs=[sp],
        python_prober=fake_prober,
        process_lister=lambda: [],
        run_doctor_check=False,
        retry_delay_s=0.0,
    )
    assert apply_report["ok"] is True
    removed_names = {Path(item["path"]).name for item in apply_report["split_brain"]["removed"]}
    assert removed_names == {
        stale_egg.name,
        stale_egg_info.name,
        stale_dist.name,
        debris_tilde_plus.name,
        debris_tilde_minus.name,
    }
    assert current_dist.exists()
    assert not stale_egg.exists()
    assert not stale_egg_info.exists()
    assert not stale_dist.exists()
    assert not debris_tilde_plus.exists()
    assert not debris_tilde_minus.exists()


# ---------------------------------------------------------------------------
# 2. WinError 32 retry & PID-recycle recovery + WinError 3 graceful recovery
# ---------------------------------------------------------------------------


def test_winerror_32_retry_and_pid_recycle_recovery(tmp_path: Path) -> None:
    repo, plugins = _make_temp_repo(tmp_path, version="9.9.9")
    sp = tmp_path / "site-packages"
    sp.mkdir()
    debris = sp / "~+ractalpus-0.1.0.dist-info"
    debris.mkdir()

    killed: list[int] = []
    attempts = {"count": 0}
    stale_pid = os.getpid() + 50000

    def flaky_remove(path: Path) -> None:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise _make_os_error(32, "sharing violation")
        if path.exists():
            path.rmdir()

    report = heal_dirty_install(
        repo_root=repo,
        plugins_dir=plugins,
        dry_run=False,
        site_packages_dirs=[sp],
        python_prober=lambda p: {"ok": True, "python": str(p)},
        process_lister=lambda: [
            {"pid": stale_pid, "cmdline": "python -m fractalpus mcp serve"},
        ],
        process_killer=lambda pid: (killed.append(pid) or True),
        run_doctor_check=False,
        max_retries=3,
        retry_delay_s=0.0,
        auto_recycle_mcp_on_lock=True,
        remove_fn=flaky_remove,
    )
    assert report["ok"] is True
    assert attempts["count"] == 2
    assert killed == [stale_pid]
    assert report["mcp_processes"]["recycled_pids"] == [stale_pid]
    assert not debris.exists()


def test_winerror_3_graceful_recovery_in_remove_and_shadow_eviction(tmp_path: Path) -> None:
    assert is_missing_path_error(FileNotFoundError("gone")) is True
    assert is_missing_path_error(_make_os_error(3, "path not found")) is True

    missing_target = tmp_path / "vanished"
    res = remove_path_resilient(
        missing_target,
        max_retries=2,
        retry_delay_s=0.0,
        remove_fn=lambda _p: (_ for _ in ()).throw(_make_os_error(3, "path not found")),
    )
    assert res["ok"] is True
    assert res["already_missing"] is True
    assert res["removed"] is False

    plugins = tmp_path / "plugins"
    plugins.mkdir()
    shadow = plugins / "fractalpus.staging"
    shadow.mkdir()

    def missing_move(_src: Path, _dest: Path) -> None:
        raise _make_os_error(3, "path not found")

    evict_res = evict_shadow_plugin_dirs_resilient(
        plugins,
        dry_run=False,
        max_attempts=2,
        retry_delay_s=0.0,
        move_fn=missing_move,
    )
    assert evict_res["ok"] is True
    assert evict_res["degraded"] is False
    assert evict_res["deferred"] == []
    assert len(evict_res["skipped_missing"]) == 1
    assert evict_res["skipped_missing"][0]["already_missing"] is True


# ---------------------------------------------------------------------------
# 3. Exact numeric PID targeting
# ---------------------------------------------------------------------------


def test_exact_numeric_pid_targeting_excludes_self_parent_and_non_mcp() -> None:
    self_pid = os.getpid()
    parent_pid = os.getppid()
    stale_pid = max(self_pid, parent_pid) + 42424

    fake_procs = [
        {"pid": self_pid, "cmdline": "python -m fractalpus mcp serve"},
        {"pid": parent_pid, "cmdline": "python -m fractalpus mcp serve"},
        {"pid": stale_pid - 1, "cmdline": "python -m http.server 8000"},
        {"pid": stale_pid - 2, "cmdline": "powershell Get-CimInstance Win32_Process fractalpus mcp serve"},
        {"pid": stale_pid, "cmdline": "python -m fractalpus mcp serve"},
    ]

    found = find_stale_mcp_daemon_pids(process_lister=lambda: fake_procs)
    assert [p["pid"] for p in found] == [stale_pid]

    killed: list[int] = []
    dry = recycle_mcp_pids(
        found,
        dry_run=True,
        process_killer=lambda pid: (killed.append(pid) or True),
    )
    assert dry["dry_run"] is True
    assert dry["candidate_pids"] == [stale_pid]
    assert dry["recycled_pids"] == []
    assert killed == []

    live = recycle_mcp_pids(
        found,
        dry_run=False,
        process_killer=lambda pid: (killed.append(pid) or True),
    )
    assert live["ok"] is True
    assert live["recycled_pids"] == [stale_pid]
    assert killed == [stale_pid]


# ---------------------------------------------------------------------------
# 4. Stale .ops/fractalpus.lock.json reconciliation
# ---------------------------------------------------------------------------


def test_ops_lockfile_reconciliation_dry_run_and_apply(tmp_path: Path) -> None:
    repo, _plugins = _make_temp_repo(tmp_path, version="9.9.9")
    ops = repo / ".ops"
    ops.mkdir()
    lock_path = ops / "fractalpus.lock.json"
    original = {
        "installed_version": "0.1.0",
        "version": "0.1.0",
        "custom_meta": {"keep": True},
        "updated_utc": "2020-01-01T00:00:00Z",
    }
    lock_path.write_text(json.dumps(original, indent=2), encoding="utf-8")

    dry = reconcile_ops_lockfile(repo, dry_run=True)
    assert dry["ok"] is True
    assert dry["present"] is True
    assert dry["drifted"] is True
    assert dry["updated"] is False
    assert "installed_version" in dry["changes"]
    assert "version" in dry["changes"]
    assert json.loads(lock_path.read_text(encoding="utf-8")) == original

    applied = reconcile_ops_lockfile(repo, dry_run=False)
    assert applied["ok"] is True
    assert applied["drifted"] is True
    assert applied["updated"] is True
    updated = json.loads(lock_path.read_text(encoding="utf-8"))
    assert updated["installed_version"] == "9.9.9"
    assert updated["version"] == "9.9.9"
    assert updated["custom_meta"] == {"keep": True}
    assert updated["updated_utc"] != "2020-01-01T00:00:00Z"
    assert updated["updated_at"] == updated["updated_utc"]


# ---------------------------------------------------------------------------
# 5. Hooks survival & quoted absolute sys.executable repair
# ---------------------------------------------------------------------------


def test_hooks_json_repair_dry_run_and_apply_with_canary(tmp_path: Path) -> None:
    plugins = tmp_path / "plugins"
    hooks_dir = plugins / "fractalpus"
    hooks_dir.mkdir(parents=True)
    hooks_path = hooks_dir / "hooks.json"

    already_quoted = f'"{sys.executable}" -m fractalpus hook pre'
    original = {
        "hooks": {
            "PreToolUse": [
                {"type": "command", "command": "python -m fractalpus hook check --strict"},
                {"type": "command", "command": "python3 scripts/verify.py"},
                {"type": "command", "command": already_quoted},
            ]
        }
    }
    hooks_path.write_text(json.dumps(original, indent=2), encoding="utf-8")

    canary_calls: list[Path] = []

    def fake_canary(path: Path) -> dict[str, Any]:
        canary_calls.append(path)
        return {"ok": True}

    dry = repair_hooks_json(plugins, dry_run=True, hook_canary_runner=fake_canary)
    assert dry["ok"] is True
    assert dry["needs_repair"] is True
    assert dry["repaired"] is False
    assert len(dry["repairs"]) == 2
    assert canary_calls == []
    assert json.loads(hooks_path.read_text(encoding="utf-8")) == original

    applied = repair_hooks_json(plugins, dry_run=False, hook_canary_runner=fake_canary)
    assert applied["ok"] is True
    assert applied["repaired"] is True
    assert len(applied["repairs"]) == 2
    assert canary_calls == [hooks_path]

    repaired_data = json.loads(hooks_path.read_text(encoding="utf-8"))
    cmds = [item["command"] for item in repaired_data["hooks"]["PreToolUse"]]
    assert cmds[0] == f'"{sys.executable}" -m fractalpus hook check --strict'
    assert cmds[1] == f'"{sys.executable}" scripts/verify.py'
    assert cmds[2] == already_quoted


# ---------------------------------------------------------------------------
# 6. Shadow eviction dry-run, CLI end-to-end, & doctor cell alignment
# ---------------------------------------------------------------------------


def test_shadow_eviction_dry_run_leaves_disk_untouched(tmp_path: Path) -> None:
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    shadow = plugins / "fractalpus.staging"
    shadow.mkdir()
    live = plugins / "fractalpus"
    live.mkdir()

    res = evict_shadow_plugin_dirs_resilient(plugins, dry_run=True)
    assert res["ok"] is True
    assert res["dry_run"] is True
    assert res["evicted"] == []
    assert len(res["planned"]) == 1
    assert res["planned"][0]["name"] == "fractalpus.staging"
    assert shadow.exists()
    assert live.exists()


def test_upgrade_cli_heal_dry_run_and_apply(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, plugins = _make_temp_repo(tmp_path, version="9.9.9")
    home = tmp_path / "home"
    home.mkdir()

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    upgrade_cmd.register_parser(sub)

    args_dry = parser.parse_args(
        [
            "upgrade",
            "--heal",
            "--dry-run",
            "--json",
            "--repo-root",
            str(repo),
            "--plugins-dir",
            str(plugins),
            "--home-dir",
            str(home),
        ]
    )
    rc_dry = upgrade_cmd.cmd_upgrade(args_dry)
    out_dry = json.loads(capsys.readouterr().out)
    assert rc_dry == (0 if out_dry.get("ok") else 1)
    assert out_dry["dry_run"] is True
    assert "doctor" in out_dry


def test_doctor_locks_pip_debris_winerror_3_and_32(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sp = tmp_path / "site-packages"
    sp.mkdir()
    debris_missing = sp / "~~ractalpus-0.1.0.dist-info"
    debris_missing.mkdir()
    debris_locked = sp / "~-fractalpus-0.2.0"
    debris_locked.mkdir()

    import site

    monkeypatch.setattr(site, "getsitepackages", lambda: [str(sp)])
    monkeypatch.setattr(site, "getusersitepackages", lambda: "")
    calls: dict[str, int] = {}

    def fake_rmtree(path: Path) -> None:
        key = path.name
        calls[key] = calls.get(key, 0) + 1
        if key == debris_missing.name:
            raise _make_os_error(3, "path not found")
        if key == debris_locked.name and calls[key] == 1:
            raise _make_os_error(32, "sharing violation")
        path.rmdir()

    monkeypatch.setattr(locks.shutil, "rmtree", fake_rmtree)
    monkeypatch.setattr(locks.time, "sleep", lambda _s: None)

    chk = locks._check_lock_pip_debris(tmp_path, {"apply_fix": True, "plugins_dir": None})
    assert chk["status"] == "fixed"
    assert chk["fixed"] is True
    assert calls[debris_missing.name] == 1
    assert calls[debris_locked.name] == 2


def test_doctor_env_parity_ops_lock_json_updates_both_timestamps(tmp_path: Path) -> None:
    repo, _plugins = _make_temp_repo(tmp_path, version="9.9.9")
    ops = repo / ".ops"
    ops.mkdir()
    lock_path = ops / "fractalpus.lock.json"
    lock_path.write_text(
        json.dumps(
            {
                "installed_version": "0.1.0",
                "version": "0.1.0",
                "extra_flag": "keep-me",
            }
        ),
        encoding="utf-8",
    )

    chk_warn = env_parity._check_parity_ops_lock_json(repo, {"apply_fix": False})
    assert chk_warn["status"] == "warn"
    before = json.loads(lock_path.read_text(encoding="utf-8"))
    assert before["installed_version"] == "0.1.0"

    chk_fix = env_parity._check_parity_ops_lock_json(repo, {"apply_fix": True})
    assert chk_fix["status"] == "fixed"
    assert chk_fix["fixed"] is True
    after = json.loads(lock_path.read_text(encoding="utf-8"))
    assert after["installed_version"] == "9.9.9"
    assert after["version"] == "9.9.9"
    assert after["extra_flag"] == "keep-me"
    assert after["updated_at"].endswith("Z")
    assert after["updated_utc"] == after["updated_at"]
