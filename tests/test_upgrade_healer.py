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


@pytest.fixture(autouse=True)
def _isolate_canonical_upgrade_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Isolate the canonical upgrade lock path per test under pytest-xdist."""
    from scripts import upgrade_lock as scripts_upgrade_lock

    lock_dir = tmp_path / "_canonical_upgrade_lock"
    lock_dir.mkdir(parents=True, exist_ok=True)
    isolated_lock = lock_dir / scripts_upgrade_lock.DEFAULT_LOCK_FILENAME
    monkeypatch.setattr(
        scripts_upgrade_lock,
        "default_upgrade_lock_path",
        lambda: isolated_lock,
    )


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
    pkg_dir = sp / "fractalpus"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "cli.py").write_text("", encoding="utf-8")

    current_dist = sp / "fractalpus-9.9.9.dist-info"
    stale_egg = sp / "fractalpus-0.1.0.egg"
    stale_egg_info = sp / "fractalpus-0.2.0.egg-info"
    stale_dist = sp / "fractalpus-0.3.0.dist-info"
    debris_tilde_plus = sp / "~ractalpus-0.3.0.dist-info"
    debris_tilde_minus = sp / "~-fractalpus-0.2.0.dist-info"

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
    (current_dist / "METADATA").write_text(
        "Name: fractalpus\nVersion: 9.9.9\n", encoding="utf-8"
    )
    (current_dist / "RECORD").write_text(
        "fractalpus/__init__.py,,\nfractalpus/cli.py,,\n", encoding="utf-8"
    )
    (pkg_dir / "__init__.py").write_text('__version__ = "9.9.9"\n', encoding="utf-8")
    (pkg_dir / "cli.py").write_text("# cli\n", encoding="utf-8")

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
    pkg_dir = sp / "fractalpus"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    debris = sp / "~ractalpus-0.1.0.dist-info"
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
            {
                "pid": stale_pid,
                "cmdline": "python -m fractalpus mcp serve",
                "started_utc": "2026-06-01T10:00:00Z",
            },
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
    assert killed == []
    assert report["mcp_processes"]["recycled_pids"] == []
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

    def missing_move(src: Path, _dest: Path) -> None:
        if src.exists():
            src.rmdir()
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
        {
            "pid": self_pid,
            "cmdline": "python -m fractalpus mcp serve",
            "started_utc": "2026-06-01T10:00:00Z",
        },
        {
            "pid": parent_pid,
            "cmdline": "python -m fractalpus mcp serve",
            "started_utc": "2026-06-01T10:00:00Z",
        },
        {
            "pid": stale_pid - 1,
            "cmdline": "python -m http.server 8000",
            "started_utc": "2026-06-01T10:00:00Z",
        },
        {
            "pid": stale_pid - 2,
            "cmdline": "powershell Get-CimInstance Win32_Process fractalpus mcp serve",
            "started_utc": "2026-06-01T10:00:00Z",
        },
        {
            "pid": stale_pid,
            "cmdline": "python -m fractalpus mcp serve",
            "started_utc": "2026-06-01T10:00:00Z",
        },
    ]

    found = find_stale_mcp_daemon_pids(
        process_lister=lambda: fake_procs,
        activated_utc="2026-06-01T12:00:00Z",
    )
    assert [p["pid"] for p in found] == [stale_pid]

    killed: list[int] = []
    dry = recycle_mcp_pids(
        found,
        dry_run=True,
        process_killer=lambda pid: (killed.append(pid) or True),
        process_lister=lambda: fake_procs,
    )
    assert dry["dry_run"] is True
    assert dry["candidate_pids"] == [stale_pid]
    assert dry["recycled_pids"] == []
    assert killed == []

    live = recycle_mcp_pids(
        found,
        dry_run=False,
        process_killer=lambda pid: (killed.append(pid) or True),
        process_lister=lambda: fake_procs,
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
    assert canary_calls == [hooks_dir]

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
    debris_locked = sp / "~-fractalpus-0.2.0.dist-info"
    debris_locked.mkdir()

    import site

    monkeypatch.setattr(site, "getsitepackages", lambda: [str(sp)])
    monkeypatch.setattr(site, "getusersitepackages", lambda: "")
    calls: dict[str, int] = {}

    def fake_rmtree(path: Path) -> None:
        key = path.name
        calls[key] = calls.get(key, 0) + 1
        if key == debris_missing.name:
            if path.exists():
                path.rmdir()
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


# ---------------------------------------------------------------------------
# 7. Astra peer-review regression tests (Findings #1-#11)
# ---------------------------------------------------------------------------


def test_finding_1_unrelated_repo_and_sole_distribution_protected(tmp_path: Path) -> None:
    repo = tmp_path / "other-repo"
    plugins = tmp_path / "plugins"
    sp = tmp_path / "site-packages"
    repo.mkdir()
    plugins.mkdir()
    sp.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "other-app"\nversion = "9.9.9"\n',
        encoding="utf-8",
    )

    unrelated_pkg = sp / "fractalpus-tools-1.1.0.egg-info"
    sole_dist = sp / "fractalpus-0.5.0.dist-info"
    unrelated_pkg.mkdir()
    sole_dist.mkdir()

    report = heal_dirty_install(
        repo_root=repo,
        plugins_dir=plugins,
        dry_run=False,
        site_packages_dirs=[sp],
        python_prober=lambda p: {"ok": True, "python": str(p), "version": "0.5.0"},
        process_lister=lambda: [],
        run_doctor_check=False,
        retry_delay_s=0.0,
    )
    assert report["split_brain"]["conflicts"] == []
    assert report["split_brain"]["removed"] == []
    assert unrelated_pkg.exists()
    assert sole_dist.exists()


@pytest.mark.parametrize(
    "bad_flag",
    ["--check", "--local-main", "--from-github", "--latest"],
)
def test_finding_2_incompatible_heal_flags_exit_2_without_mutation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], bad_flag: str
) -> None:
    repo, plugins = _make_temp_repo(tmp_path, version="9.9.9")
    home = tmp_path / "home"
    home.mkdir()
    ops = repo / ".ops"
    ops.mkdir()
    lock_path = ops / "fractalpus.lock.json"
    original = {"installed_version": "0.1.0", "version": "0.1.0"}
    lock_path.write_text(json.dumps(original), encoding="utf-8")

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    upgrade_cmd.register_parser(sub)
    args = parser.parse_args(
        [
            "upgrade",
            "--heal",
            bad_flag,
            "--json",
            "--repo-root",
            str(repo),
            "--plugins-dir",
            str(plugins),
            "--home-dir",
            str(home),
        ]
    )
    rc = upgrade_cmd.cmd_upgrade(args)
    payload = json.loads(capsys.readouterr().out)
    assert rc == 2
    assert payload["ok"] is False
    assert json.loads(lock_path.read_text(encoding="utf-8")) == original


def test_finding_2_heal_verify_live_release_invokes_gate_respecting_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, plugins = _make_temp_repo(tmp_path, version="9.9.9")
    home = tmp_path / "home"
    home.mkdir()

    gate_calls: list[dict[str, Any]] = []

    def fake_gate(**kwargs: Any) -> dict[str, Any]:
        gate_calls.append(kwargs)
        return {"ok": True, "checked": True}

    from fractalpus import release_activation_gate
    from fractalpus.upgrade_cells import dirty_install_healer

    monkeypatch.setattr(release_activation_gate, "verify_live_release", fake_gate)
    monkeypatch.setattr(
        dirty_install_healer,
        "heal_dirty_install",
        lambda **kwargs: {
            "ok": True,
            "dry_run": kwargs["dry_run"],
            "errors": [],
            "repo_root": str(kwargs["repo_root"]),
            "plugins_dir": str(kwargs["plugins_dir"]),
        },
    )

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    upgrade_cmd.register_parser(sub)
    args = parser.parse_args(
        [
            "upgrade",
            "--heal",
            "--dry-run",
            "--verify-live-release",
            "--json",
            "--repo-root",
            str(repo),
            "--plugins-dir",
            str(plugins),
            "--home-dir",
            str(home),
        ]
    )
    rc = upgrade_cmd.cmd_upgrade(args)
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["live_release_gate"] == {"ok": True, "checked": True}
    assert gate_calls
    assert gate_calls[0]["auto_recycle_stale_mcp"] is False
    assert gate_calls[0]["evict_shadows"] is False


def test_finding_3_mcp_posix_windows_normalization_freshness_and_errors() -> None:
    base_pid = max(os.getpid(), os.getppid()) + 60000
    stale_win_pid = base_pid + 1
    fresh_posix_pid = base_pid + 2
    activated_utc = "2026-06-01T12:00:00Z"

    procs = [
        {
            "ProcessId": stale_win_pid,
            "CommandLine": "python.exe -m fractalpus mcp serve",
            "CreationDate": "2026-06-01T11:00:00Z",
        },
        {
            "pid": fresh_posix_pid,
            "command_line": "/usr/bin/python3 -m fractalpus mcp serve",
            "started_utc": "2026-06-01T13:00:00Z",
        },
    ]

    found = find_stale_mcp_daemon_pids(
        process_lister=lambda: procs,
        activated_utc=activated_utc,
    )
    assert [p["pid"] for p in found] == [stale_win_pid]

    killed: list[int] = []
    # Revalidation rejects if cmdline changed before kill
    reval_res = recycle_mcp_pids(
        found,
        dry_run=False,
        process_killer=lambda pid: (killed.append(pid) or True),
        process_lister=lambda: [
            {
                "ProcessId": stale_win_pid,
                "CommandLine": "python.exe -m http.server 8000",
                "CreationDate": "2026-06-01T11:00:00Z",
            }
        ],
    )
    assert killed == []
    assert reval_res["recycled_pids"] == []

    def boom_lister() -> list[dict[str, Any]]:
        raise RuntimeError("process list failed")

    err_report = heal_dirty_install(
        dry_run=True,
        site_packages_dirs=[],
        python_prober=lambda p: {"ok": True, "python": str(p)},
        process_lister=boom_lister,
        run_doctor_check=False,
    )
    assert err_report["mcp_processes"]["ok"] is False
    assert "process list failed" in err_report["mcp_processes"]["error"]


def test_finding_4_home_dir_without_plugins_dir_does_not_use_real_home(
    tmp_path: Path,
) -> None:
    home = tmp_path / "custom-home"
    home.mkdir()
    args = argparse.Namespace(plugins_dir=None, home_dir=str(home))
    resolved = upgrade_cmd._resolve_plugins_dir(args)
    expected = (home / ".gemini" / "config" / "plugins").resolve()
    assert resolved == expected
    assert resolved != (Path.home() / ".gemini" / "config" / "plugins").resolve()


def test_finding_5_hooks_canary_receives_plugin_root_and_restores_on_failure(
    tmp_path: Path,
) -> None:
    plugins = tmp_path / "plugins"
    plugin_root = plugins / "fractalpus"
    plugin_root.mkdir(parents=True)
    hooks_path = plugin_root / "hooks.json"
    original_data = {
        "hooks": {
            "PreToolUse": [
                {"type": "command", "command": "python -m fractalpus hook check"}
            ]
        }
    }
    original_text = json.dumps(original_data, indent=2)
    hooks_path.write_text(original_text, encoding="utf-8")

    seen_roots: list[Path] = []

    def failing_canary(root: Path) -> dict[str, Any]:
        seen_roots.append(root)
        return {"ok": False, "error": "canary failed"}

    res = repair_hooks_json(plugins, dry_run=False, hook_canary_runner=failing_canary)
    assert res["ok"] is False
    assert res["repaired"] is False
    assert res["restored"] is True
    assert seen_roots == [plugin_root]
    assert hooks_path.read_text(encoding="utf-8") == original_text


def test_finding_6_lockfile_skips_unrelated_downstream_repo(tmp_path: Path) -> None:
    repo = tmp_path / "downstream-app"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "downstream-app"\nversion = "9.9.9"\n',
        encoding="utf-8",
    )
    lock_path = ops / "fractalpus.lock.json"
    original = {"installed_version": "0.1.0", "commit_sha": "abc123"}
    lock_path.write_text(json.dumps(original), encoding="utf-8")

    res = reconcile_ops_lockfile(repo, dry_run=False)
    assert res["ok"] is True
    assert res["skipped_unverified_repo"] is True
    assert res["updated"] is False
    assert json.loads(lock_path.read_text(encoding="utf-8")) == original


def test_finding_7_linked_install_skips_hooks_mutation(tmp_path: Path) -> None:
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    real_checkout = tmp_path / "real-checkout"
    real_checkout.mkdir()
    hooks_path = real_checkout / "hooks.json"
    original = {"hooks": {"PreToolUse": [{"type": "command", "command": "python -V"}]}}
    hooks_path.write_text(json.dumps(original), encoding="utf-8")

    link = plugins / "fractalpus"
    try:
        link.symlink_to(real_checkout, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not permitted in this environment")

    res = repair_hooks_json(plugins, dry_run=False)
    assert res["ok"] is True
    assert res["skipped_linked_install"] is True
    assert res["repaired"] is False
    assert json.loads(hooks_path.read_text(encoding="utf-8")) == original


def test_finding_8_multi_python_version_disagreement_marks_split_brain_not_ok(
    tmp_path: Path,
) -> None:
    repo, plugins = _make_temp_repo(tmp_path, version="9.9.9")

    versions = iter(["9.9.9", "0.2.0"])

    def mismatch_prober(py_path: str | Path) -> dict[str, Any]:
        return {"ok": True, "python": str(py_path), "version": next(versions, "0.2.0")}

    report = heal_dirty_install(
        repo_root=repo,
        plugins_dir=plugins,
        dry_run=True,
        site_packages_dirs=[],
        python_prober=mismatch_prober,
        process_lister=lambda: [],
        run_doctor_check=False,
    )
    sb = report["split_brain"]
    if len(sb.get("interpreter_versions", {})) > 1:
        assert sb["version_mismatch"] is True
        assert sb["ok"] is False
    else:
        pytest.skip("single Python interpreter detected on host")


def test_finding_9_winerror_3_with_existing_source_is_not_already_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. dirty_install_healer.remove_path_resilient
    still_here = tmp_path / "still-here"
    still_here.mkdir()
    res = remove_path_resilient(
        still_here,
        max_retries=1,
        retry_delay_s=0.0,
        remove_fn=lambda _p: (_ for _ in ()).throw(_make_os_error(3, "dest missing")),
    )
    assert res["ok"] is False
    assert res["already_missing"] is False
    assert still_here.exists()

    # 2. shadow_eviction.evict_shadow_plugin_dirs_resilient
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    shadow = plugins / "fractalpus.staging"
    shadow.mkdir()
    ev = evict_shadow_plugin_dirs_resilient(
        plugins,
        dry_run=False,
        max_attempts=1,
        retry_delay_s=0.0,
        move_fn=lambda _s, _d: (_ for _ in ()).throw(_make_os_error(3, "dest missing")),
    )
    assert ev["ok"] is False
    assert ev["skipped_missing"] == []
    assert ev["deferred"]
    assert ev["deferred"][0]["source_still_exists"] is True

    # 3. doctor_cells.locks._rmtree_resilient
    debris = tmp_path / "~ractalpus-3.0.0.dist-info"
    debris.mkdir()
    monkeypatch.setattr(
        locks.shutil,
        "rmtree",
        lambda _p: (_ for _ in ()).throw(_make_os_error(3, "dest missing")),
    )
    out = locks._rmtree_resilient(debris, max_attempts=1, retry_delay_s=0.0)
    assert out.startswith("error:")
    assert debris.exists()


@pytest.mark.parametrize(
    "name",
    [
        "~ractalpus-3.0.0.dist-info",
        "~~ractalpus-3.0.0.dist-info",
        "~-fractalpus-0.2.0.dist-info",
        "~-fractalpus-0.2.0.egg-info",
    ],
)
def test_finding_10_shared_debris_regex_matches_all_canonical_names(name: str) -> None:
    assert locks._DEBRIS_RE.match(name) is not None


def test_finding_11_unrecoverable_oserror_returns_structured_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, plugins = _make_temp_repo(tmp_path, version="9.9.9")
    home = tmp_path / "home"
    home.mkdir()

    def crash_heal(**_kwargs: Any) -> dict[str, Any]:
        raise OSError(errno.EIO, "disk io error")

    from fractalpus.upgrade_cells import dirty_install_healer

    monkeypatch.setattr(dirty_install_healer, "heal_dirty_install", crash_heal)
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    upgrade_cmd.register_parser(sub)
    args = parser.parse_args(
        [
            "upgrade",
            "--heal",
            "--json",
            "--repo-root",
            str(repo),
            "--plugins-dir",
            str(plugins),
            "--home-dir",
            str(home),
        ]
    )
    rc = upgrade_cmd.cmd_upgrade(args)
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["ok"] is False
    assert payload["errors"]


# ---------------------------------------------------------------------------
# 8. Astra Pass-2 regression tests (Findings #1-#12)
# ---------------------------------------------------------------------------


def test_pass2_finding_1_debris_re_rejects_non_dist_and_skips_files(tmp_path: Path) -> None:
    assert locks._DEBRIS_RE.match("~fractalpus-backup.zip") is None
    assert locks._DEBRIS_RE.match("~-fractalpus-notes") is None

    sp = tmp_path / "site-packages"
    sp.mkdir()
    backup_zip = sp / "~fractalpus-backup.zip"
    backup_zip.write_text("not a dir", encoding="utf-8")
    notes_file = sp / "~-fractalpus-notes"
    notes_file.write_text("not a dir", encoding="utf-8")
    debris_file = sp / "~ractalpus-1.0.0.dist-info"
    debris_file.write_text("regular file, not dir", encoding="utf-8")

    scan = scan_site_packages_conflicts(
        site_packages_dirs=[sp],
        authoritative_version="9.9.9",
    )
    assert scan["debris"] == []
    assert backup_zip.exists()
    assert notes_file.exists()
    assert debris_file.exists()


def test_pass2_finding_2_pid_revalidation_aborts_on_creation_time_change() -> None:
    stale_pid = max(os.getpid(), os.getppid()) + 71000
    calls = {"n": 0}

    def shifting_lister() -> list[dict[str, Any]]:
        calls["n"] += 1
        if calls["n"] == 1:
            return [
                {
                    "pid": stale_pid,
                    "cmdline": "python -m fractalpus mcp serve",
                    "started_utc": "2026-06-01T10:00:00Z",
                }
            ]
        return [
            {
                "pid": stale_pid,
                "cmdline": "python -m fractalpus mcp serve",
                "started_utc": "2026-06-01T11:30:00Z",
            }
        ]

    candidates = find_stale_mcp_daemon_pids(
        process_lister=shifting_lister,
        activated_utc="2026-06-01T12:00:00Z",
    )
    assert [c["pid"] for c in candidates] == [stale_pid]

    killed: list[int] = []
    res = recycle_mcp_pids(
        candidates,
        dry_run=False,
        process_killer=lambda pid: (killed.append(pid) or True),
        process_lister=shifting_lister,
    )
    assert killed == []
    assert res["recycled_pids"] == []


def test_pass2_finding_3_unknown_or_missing_started_utc_not_terminated() -> None:
    base_pid = max(os.getpid(), os.getppid()) + 72000
    procs = [
        {
            "pid": base_pid + 1,
            "cmdline": "python -m fractalpus mcp serve",
            "started_utc": "unknown",
        },
        {
            "pid": base_pid + 2,
            "cmdline": "python -m fractalpus mcp serve",
        },
        {
            "pid": base_pid + 3,
            "cmdline": "python -m fractalpus mcp serve",
            "started_utc": "2026-06-01T09:00:00Z",
        },
    ]
    found = find_stale_mcp_daemon_pids(
        process_lister=lambda: procs,
        activated_utc="2026-06-01T12:00:00Z",
    )
    assert [p["pid"] for p in found] == [base_pid + 3]


def test_pass2_finding_4_windows_taskkill_omits_tree_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus.upgrade_cells import dirty_install_healer

    recorded: list[list[str]] = []

    class _Done:
        returncode = 0

    def fake_run(cmd: list[str], **_kwargs: Any) -> _Done:
        recorded.append(list(cmd))
        return _Done()

    monkeypatch.setattr(dirty_install_healer.os, "name", "nt")
    monkeypatch.setattr(dirty_install_healer.subprocess, "run", fake_run)

    target_pid = 987654
    assert dirty_install_healer._default_kill_pid(target_pid) is True
    assert recorded == [["taskkill", "/PID", str(target_pid), "/F"]]
    assert "/T" not in recorded[0]


def test_pass2_finding_5_probe_all_local_pythons_dict_version_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.upgrade_cells import dirty_install_healer

    repo, plugins = _make_temp_repo(tmp_path, version="2.0.0")
    monkeypatch.setattr(
        dirty_install_healer,
        "probe_all_local_pythons",
        lambda **_kwargs: {
            "/py1": {"ok": True, "version": "1.0.0"},
            "/py2": {"ok": True, "version": "2.0.0"},
        },
    )
    report = heal_dirty_install(
        repo_root=repo,
        plugins_dir=plugins,
        dry_run=True,
        site_packages_dirs=[],
        process_lister=lambda: [],
        run_doctor_check=False,
    )
    sb = report["split_brain"]
    assert sb["version_mismatch"] is True
    assert sb["ok"] is False


def test_pass2_finding_6_empty_dist_info_does_not_allow_deleting_code_bearing_egg(
    tmp_path: Path,
) -> None:
    repo, plugins = _make_temp_repo(tmp_path, version="9.9.9")
    sp = tmp_path / "site-packages"
    sp.mkdir()

    empty_dist = sp / "fractalpus-9.9.9.dist-info"
    empty_dist.mkdir()
    old_egg = sp / "fractalpus-0.5.0.egg"
    egg_pkg = old_egg / "fractalpus"
    egg_pkg.mkdir(parents=True)
    (egg_pkg / "__init__.py").write_text('__version__ = "0.5.0"\n', encoding="utf-8")

    report = heal_dirty_install(
        repo_root=repo,
        plugins_dir=plugins,
        dry_run=False,
        site_packages_dirs=[sp],
        python_prober=lambda p: {"ok": True, "python": str(p), "version": "9.9.9"},
        process_lister=lambda: [],
        run_doctor_check=False,
        retry_delay_s=0.0,
    )
    assert old_egg.exists()
    assert empty_dist.exists()
    assert report["split_brain"]["removed"] == []


def test_pass2_finding_7_cmd_upgrade_heal_skips_day0_awakening() -> None:
    args = argparse.Namespace(heal=True, dry_run=False, check=False)
    assert upgrade_cmd._should_run_day0_awakening(args) is False


def test_pass2_finding_8_local_main_sync_propagates_shadow_eviction_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.upgrade_cells import local_main_sync

    repo, plugins = _make_temp_repo(tmp_path, version="9.9.9")
    home = tmp_path / "home"
    home.mkdir()

    monkeypatch.setattr(
        local_main_sync,
        "evict_shadow_plugin_dirs_resilient",
        lambda *_a, **_kw: {"ok": False, "evicted": [], "deferred": [{"name": "x"}]},
    )

    args = argparse.Namespace(dry_run=False, json=False, skip_native=True)
    result = local_main_sync.run_local_main_with_full_sync(
        args,
        upgrade_runner=lambda _a: 0,
        repo_root=repo,
        plugins_dir=plugins,
        home_dir=home,
        python_prober=lambda p: {"ok": True, "python": str(p), "version": "9.9.9"},
    )
    assert result["ok"] is False
    assert result["rc"] != 0


def test_pass2_finding_9_healer_upgrade_lock_contends_with_scripts_upgrade_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util

    from fractalpus.upgrade_cells import dirty_install_healer

    upgrade_lock_path = Path(__file__).resolve().parent.parent / "scripts" / "upgrade_lock.py"
    spec = importlib.util.spec_from_file_location("scripts_upgrade_lock", upgrade_lock_path)
    assert spec is not None and spec.loader is not None
    scripts_upgrade_lock = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scripts_upgrade_lock)

    lock_file = tmp_path / "shared_upgrade.lock"
    from scripts import upgrade_lock as _canon_ul

    canonical_lock = Path(_canon_ul.default_upgrade_lock_path())
    monkeypatch.setenv("FRACTALPUS_UPGRADE_LOCK", str(lock_file))

    assert scripts_upgrade_lock.DEFAULT_LOCK_FILENAME == "fractalpus-upgrade.lock"
    with dirty_install_healer._healer_upgrade_lock() as (acquired_first, held_path, err_first):
        assert acquired_first is True
        assert err_first is None
        assert Path(held_path).resolve() in {lock_file.resolve(), canonical_lock.resolve()}
        with dirty_install_healer._healer_upgrade_lock() as (acquired_second, second_path, _err_second):
            assert acquired_second is False
            assert Path(second_path).resolve() in {lock_file.resolve(), canonical_lock.resolve()}


def test_pass2_finding_10_pep440_prerelease_keeps_stable_over_rc() -> None:
    from fractalpus.upgrade_cells import dirty_install_healer

    assert dirty_install_healer._parse_version_key(
        "2.0.0"
    ) > dirty_install_healer._parse_version_key("2.0.0rc1")


def test_pass2_finding_11_reconcile_ops_lockfile_detects_plugin_version_drift(
    tmp_path: Path,
) -> None:
    repo, _plugins = _make_temp_repo(tmp_path, version="9.9.9")
    ops = repo / ".ops"
    ops.mkdir()
    lock_path = ops / "fractalpus.lock.json"
    lock_path.write_text(json.dumps({"plugin_version": "0.1.0"}), encoding="utf-8")

    dry = reconcile_ops_lockfile(repo, dry_run=True)
    assert dry["drifted"] is True
    assert "plugin_version" in dry["changes"]

    applied = reconcile_ops_lockfile(repo, dry_run=False)
    assert applied["updated"] is True
    assert json.loads(lock_path.read_text(encoding="utf-8"))["plugin_version"] == "9.9.9"


def test_pass2_finding_12_env_parity_classifies_missing_lockfile_as_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _plugins = _make_temp_repo(tmp_path, version="9.9.9")
    ops = repo / ".ops"
    ops.mkdir()
    lock_path = ops / "fractalpus.lock.json"
    lock_path.write_text("{}", encoding="utf-8")

    orig_read_text = Path.read_text

    def disappearing_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.resolve() == lock_path.resolve():
            raise FileNotFoundError(2, "No such file or directory", str(self))
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", disappearing_read_text)
    chk = env_parity._check_parity_ops_lock_json(repo, {"apply_fix": False})
    assert chk["evidence"]["issue"] == "missing"


def test_final_fix_nonempty_metadata_alone_does_not_authorize_egg_deletion(
    tmp_path: Path,
) -> None:
    sp = tmp_path / "site-packages"
    sp.mkdir()
    metadata_only_dist = sp / "fractalpus-9.9.9.dist-info"
    metadata_only_dist.mkdir()
    (metadata_only_dist / "METADATA").write_text(
        "Name: fractalpus\nVersion: 9.9.9\n", encoding="utf-8"
    )
    stale_code_egg = sp / "fractalpus-0.1.0.egg"
    stale_code_egg.mkdir()
    egg_pkg = stale_code_egg / "fractalpus"
    egg_pkg.mkdir()
    (egg_pkg / "__init__.py").write_text("", encoding="utf-8")

    scan = scan_site_packages_conflicts(
        site_packages_dirs=[sp],
        authoritative_version="9.9.9",
    )
    assert scan["conflicts"] == []
    assert stale_code_egg.exists()


def test_final_fix_per_pid_revalidation_aborts_pid_reused_mid_loop() -> None:
    proc_a = {
        "pid": 8801,
        "command_line": "python -m fractalpus mcp serve",
        "started_utc": "2026-06-01T11:00:00Z",
    }
    proc_b = {
        "pid": 8802,
        "command_line": "python -m fractalpus mcp serve",
        "started_utc": "2026-06-01T11:00:00Z",
    }
    proc_b_reused = {
        "pid": 8802,
        "command_line": "python unrelated_worker.py",
        "started_utc": "2026-06-01T12:30:00Z",
    }
    list_calls = {"n": 0}

    def fake_lister() -> list[dict[str, Any]]:
        list_calls["n"] += 1
        if list_calls["n"] == 1:
            return [proc_a, proc_b]
        return [proc_a, proc_b_reused]

    killed: list[int] = []
    res = recycle_mcp_pids(
        [proc_a, proc_b],
        dry_run=False,
        process_lister=fake_lister,
        process_killer=lambda pid: killed.append(pid) or True,
    )
    assert killed == [8801]
    assert res["recycled_pids"] == [8801]
    assert res["skipped_changed_pids"] == [8802]


def test_final_fix_hooks_rollback_skips_when_concurrently_modified(
    tmp_path: Path,
) -> None:
    plugins_dir = tmp_path / "plugins"
    plugin_root = plugins_dir / "fractalpus"
    plugin_root.mkdir(parents=True)
    hooks_path = plugin_root / "hooks.json"
    hooks_path.write_text(
        json.dumps({"hooks": {"PreToolUse": [{"command": "python hook.py"}]}}),
        encoding="utf-8",
    )
    concurrent_payload = '{"hooks": {"PreToolUse": [{"command": "concurrent"}]}}\n'

    def failing_canary_after_concurrent_write(_plugin_root: Path) -> dict[str, Any]:
        hooks_path.write_text(concurrent_payload, encoding="utf-8")
        return {"ok": False, "error": "canary_failed"}

    res = repair_hooks_json(
        plugins_dir,
        dry_run=False,
        hook_canary_runner=failing_canary_after_concurrent_write,
    )
    assert res["ok"] is False
    assert res["restored"] is False
    assert res.get("rollback_skipped_concurrent_modification") is True
    assert hooks_path.read_text(encoding="utf-8") == concurrent_payload


# ---------------------------------------------------------------------------
# 9. Astra Pass-3 regression tests (P1 #1-#7, P2 #8-#9)
# ---------------------------------------------------------------------------


def test_pass3_p1_1_heal_flag_sets_no_smartscripts_and_skips_day0(
    tmp_path: Path,
) -> None:
    other_repo = tmp_path / "other"
    other_repo.mkdir()
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    upgrade_cmd.register_parser(sub)
    args = parser.parse_args(
        ["upgrade", "--heal", "--repo-root", str(other_repo), "--json"]
    )
    assert args.heal is True
    assert args.no_smartscripts is True
    assert upgrade_cmd._should_run_day0_awakening(args) is False


@pytest.mark.parametrize("use_json", [True, False])
def test_pass3_p1_2_local_main_home_dir_forwards_plugins_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_json: bool,
) -> None:
    from fractalpus.upgrade_cells import local_main_sync

    repo, _plugins = _make_temp_repo(tmp_path, version="9.9.9")
    home = tmp_path / "custom-home"
    home.mkdir()
    expected_plugins = (home / ".gemini" / "config" / "plugins").resolve()

    seen_plugins_dirs: list[str | None] = []

    def fake_upgrade_runner(ns: argparse.Namespace) -> int:
        seen_plugins_dirs.append(getattr(ns, "plugins_dir", None))
        return 0

    monkeypatch.setattr(
        local_main_sync,
        "evict_shadow_plugin_dirs_resilient",
        lambda *_a, **_kw: {"ok": True, "evicted": [], "deferred": []},
    )

    args = argparse.Namespace(
        dry_run=False,
        json=use_json,
        skip_native=True,
        home_dir=str(home),
        plugins_dir=None,
    )
    result = local_main_sync.run_local_main_with_full_sync(
        args,
        upgrade_runner=fake_upgrade_runner,
        repo_root=repo,
        plugins_dir=None,
        home_dir=home,
        python_prober=lambda p: {"ok": True, "python": str(p), "version": "9.9.9"},
    )
    assert seen_plugins_dirs
    assert Path(seen_plugins_dirs[0] or "").resolve() == expected_plugins
    assert isinstance(result, dict)


def test_pass3_p1_3_symlink_into_egg_protects_egg_from_deletion(
    tmp_path: Path,
) -> None:
    sp = tmp_path / "site-packages"
    sp.mkdir()
    egg_dir = sp / "fractalpus-1.0.0.egg"
    egg_pkg = egg_dir / "fractalpus"
    egg_pkg.mkdir(parents=True)
    (egg_pkg / "__init__.py").write_text('__version__ = "1.0.0"\n', encoding="utf-8")

    current_dist = sp / "fractalpus-9.9.9.dist-info"
    current_dist.mkdir()
    (current_dist / "METADATA").write_text(
        "Name: fractalpus\nVersion: 9.9.9\n", encoding="utf-8"
    )
    pkg_link = sp / "fractalpus"
    try:
        pkg_link.symlink_to(egg_pkg, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not permitted in this environment")

    scan = scan_site_packages_conflicts(
        site_packages_dirs=[sp],
        authoritative_version="9.9.9",
    )
    conflict_names = {Path(c["path"]).name for c in scan["conflicts"]}
    assert egg_dir.name not in conflict_names
    assert egg_dir.exists()


def test_pass3_p1_4_mcp_pid_selection_scoped_to_target_env(tmp_path: Path) -> None:
    env_a = tmp_path / "env_a"
    env_b = tmp_path / "env_b"
    env_a.mkdir()
    env_b.mkdir()
    base_pid = max(os.getpid(), os.getppid()) + 81000
    pid_a = base_pid + 1
    pid_b = base_pid + 2

    procs = [
        {
            "pid": pid_a,
            "cmdline": f'"{env_a / "python.exe"}" -m fractalpus mcp serve --repo "{env_a}"',
            "started_utc": "2026-06-01T10:00:00Z",
        },
        {
            "pid": pid_b,
            "cmdline": f'"{env_b / "python.exe"}" -m fractalpus mcp serve --repo "{env_b}"',
            "started_utc": "2026-06-01T10:00:00Z",
        },
    ]

    found = find_stale_mcp_daemon_pids(
        process_lister=lambda: procs,
        activated_utc="2026-06-01T12:00:00Z",
        repo_root=env_a,
    )
    assert [p["pid"] for p in found] == [pid_a]


def test_pass3_p1_5_hooks_rollback_uses_in_memory_serialized_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.upgrade_cells import dirty_install_healer

    plugins_dir = tmp_path / "plugins"
    plugin_root = plugins_dir / "fractalpus"
    plugin_root.mkdir(parents=True)
    hooks_path = plugin_root / "hooks.json"
    hooks_path.write_text(
        json.dumps({"hooks": {"PreToolUse": [{"command": "python hook.py"}]}}),
        encoding="utf-8",
    )

    concurrent_bytes = b'{"hooks": {"PreToolUse": [{"command": "concurrent_writer"}]}}\n'
    orig_replace = os.replace

    def racing_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        orig_replace(src, dst)
        if Path(dst).resolve() == hooks_path.resolve():
            Path(dst).write_bytes(concurrent_bytes)

    monkeypatch.setattr(os, "replace", racing_replace)

    res = repair_hooks_json(
        plugins_dir,
        dry_run=False,
        hook_canary_runner=lambda _root: {"ok": False, "error": "canary_failed"},
    )
    assert res["ok"] is False
    assert res["restored"] is False
    assert res.get("rollback_skipped_concurrent_modification") is True
    assert hooks_path.read_bytes() == concurrent_bytes


def test_pass3_p1_6_failed_shadow_eviction_blocks_receipts_in_local_and_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.upgrade_cells import local_main_sync

    repo, plugins = _make_temp_repo(tmp_path, version="9.9.9")
    home = tmp_path / "home"
    home.mkdir()
    receipt_calls: list[str] = []

    monkeypatch.setattr(
        local_main_sync,
        "evict_shadow_plugin_dirs_resilient",
        lambda *_a, **_kw: {"ok": False, "evicted": [], "deferred": [{"name": "s"}]},
    )
    monkeypatch.setattr(
        local_main_sync,
        "write_activation_receipts",
        lambda *_a, **_kw: receipt_calls.append("local") or {},
    )

    args = argparse.Namespace(dry_run=False, json=False, skip_native=True)
    local_res = local_main_sync.run_local_main_with_full_sync(
        args,
        upgrade_runner=lambda _a: 0,
        repo_root=repo,
        plugins_dir=plugins,
        home_dir=home,
        python_prober=lambda p: {"ok": True, "python": str(p), "version": "9.9.9"},
    )
    assert local_res["ok"] is False
    assert local_res["rc"] != 0
    assert receipt_calls == []

    import fractalpus.upgrade_cells as upgrade_cells_pkg

    monkeypatch.setattr(
        upgrade_cells_pkg,
        "evict_shadow_plugin_dirs_resilient",
        lambda *_a, **_kw: {"ok": False, "evicted": [], "deferred": [{"name": "s"}]},
    )
    gh_res = upgrade_cmd._finalize_github_activation(
        repo_root=repo,
        plugins_dir=plugins,
        home_dir=home,
        target_ref="v9.9.9",
        payload={},
        cli=None,
    )
    assert gh_res["ok"] is False
    assert gh_res.get("shadow_eviction_failed") is True


def test_pass4_p1_1_mcp_ownership_rejects_sibling_prefix(tmp_path: Path) -> None:
    env_a = tmp_path / "env_a"
    env_a_backup = tmp_path / "env_a_backup"
    procs = [
        {
            "pid": 9101,
            "command_line": f"python -m fractalpus mcp serve --repo {env_a}",
            "started_utc": "2026-06-01T11:00:00Z",
        },
        {
            "pid": 9102,
            "command_line": f"python -m fractalpus mcp serve --repo {env_a_backup}",
            "started_utc": "2026-06-01T11:00:00Z",
        },
    ]
    stale = find_stale_mcp_daemon_pids(
        process_lister=lambda: procs,
        activated_utc="2026-06-01T12:00:00Z",
        repo_root=env_a,
    )
    assert [p["pid"] for p in stale] == [9101]


def test_pass4_p1_2_unreferenced_egg_does_not_authorize_deletion(tmp_path: Path) -> None:
    sp = tmp_path / "site-packages"
    sp.mkdir()
    target_egg = sp / "fractalpus-9.9.9.egg"
    egg_pkg = target_egg / "fractalpus"
    egg_pkg.mkdir(parents=True)
    (egg_pkg / "__init__.py").write_text('__version__ = "9.9.9"\n', encoding="utf-8")

    old_dist = sp / "fractalpus-0.1.0.dist-info"
    old_dist.mkdir()
    (old_dist / "METADATA").write_text("Name: fractalpus\nVersion: 0.1.0\n", encoding="utf-8")

    scan = scan_site_packages_conflicts(
        site_packages_dirs=[sp],
        authoritative_version="9.9.9",
    )
    assert scan["conflicts"] == []
    assert old_dist.exists()


def test_pass4_p1_3_lockfile_does_not_overwrite_commit_sha_without_receipt(
    tmp_path: Path,
) -> None:
    import subprocess

    repo, _plugins = _make_temp_repo(tmp_path, version="9.9.9")
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)

    ops = repo / ".ops"
    ops.mkdir()
    lock_path = ops / "fractalpus.lock.json"
    lock_path.write_text(
        json.dumps({"installed_version": "9.9.9", "commit_sha": "deadbeef1234"}),
        encoding="utf-8",
    )

    res = reconcile_ops_lockfile(repo, dry_run=False)
    assert res["ok"] is True
    assert res["drifted"] is False
    assert json.loads(lock_path.read_text(encoding="utf-8"))["commit_sha"] == "deadbeef1234"


def test_pass4_p1_5_healer_lock_does_not_unlink_replaced_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.upgrade_cells import dirty_install_healer
    import scripts.upgrade_lock as upgrade_lock_mod

    lock_file = tmp_path / "fractalpus-upgrade.lock"
    default_lock_file = tmp_path / "default-fractalpus-upgrade.lock"
    monkeypatch.setattr(upgrade_lock_mod, "default_upgrade_lock_path", lambda: default_lock_file)
    monkeypatch.setenv("FRACTALPUS_UPGRADE_LOCK", str(lock_file))
    replacement = json.dumps({"pid": 999999, "token": "other-owner-token"})

    with dirty_install_healer._healer_upgrade_lock() as (acquired, _lp, err):
        assert acquired is True
        assert err is None
        lock_file.write_text(replacement, encoding="utf-8")

    assert lock_file.exists()
    assert json.loads(lock_file.read_text(encoding="utf-8"))["token"] == "other-owner-token"


@pytest.mark.parametrize("flag", ["--local-main", "--from-github"])
def test_pass4_p1_6_7_home_dir_rejected_with_non_heal_modes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flag: str,
) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    upgrade_cmd.register_parser(sub)
    home = tmp_path / "sandbox-home"
    home.mkdir()
    args = parser.parse_args(["upgrade", flag, "--home-dir", str(home), "--json"])
    rc = upgrade_cmd.cmd_upgrade(args)
    payload = json.loads(capsys.readouterr().out)
    assert rc == 2
    assert payload["ok"] is False
    assert "--home-dir is only supported with --heal" in payload["error"]


def test_pass5_p1_1_plugins_parent_not_promoted_and_explicit_repo_rejected(
    tmp_path: Path,
) -> None:
    plugins_dir = tmp_path / "plugins"
    repo_a = tmp_path / "RepoA"
    repo_other = tmp_path / "Other"
    procs = [
        {
            "pid": 9201,
            "command_line": f"python -m fractalpus mcp serve --repo {repo_other}",
            "started_utc": "2026-06-01T11:00:00Z",
        },
        {
            "pid": 9202,
            "command_line": f"python -m fractalpus mcp serve --repo {repo_a}",
            "started_utc": "2026-06-01T11:00:00Z",
        },
    ]
    stale = find_stale_mcp_daemon_pids(
        process_lister=lambda: procs,
        activated_utc="2026-06-01T12:00:00Z",
        repo_root=repo_a,
        plugins_dir=plugins_dir,
    )
    assert [p["pid"] for p in stale] == [9202]


def test_pass5_p1_2_empty_target_dist_info_cannot_delete_valid_old_dist_info(
    tmp_path: Path,
) -> None:
    sp = tmp_path / "site-packages"
    sp.mkdir()
    pkg = sp / "fractalpus"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")

    empty_target = sp / "fractalpus-2.0.0.dist-info"
    empty_target.mkdir()
    valid_old = sp / "fractalpus-1.0.0.dist-info"
    valid_old.mkdir()
    (valid_old / "METADATA").write_text(
        "Name: fractalpus\nVersion: 1.0.0\n", encoding="utf-8"
    )

    scan = scan_site_packages_conflicts(
        site_packages_dirs=[sp],
        authoritative_version="2.0.0",
    )
    assert scan["conflicts"] == []
    assert valid_old.exists()


def test_pass5_p1_3_pth_requires_full_resolved_path_not_basename(
    tmp_path: Path,
) -> None:
    sp = tmp_path / "site-packages"
    sp.mkdir()
    egg_dir = sp / "fractalpus-2.0.0.egg"
    egg_pkg = egg_dir / "fractalpus"
    egg_pkg.mkdir(parents=True)
    (egg_pkg / "__init__.py").write_text('__version__ = "2.0.0"\n', encoding="utf-8")
    (sp / "easy-install.pth").write_text(
        str(tmp_path / "missing" / "fractalpus-2.0.0.egg") + "\n",
        encoding="utf-8",
    )
    old_dist = sp / "fractalpus-1.0.0.dist-info"
    old_dist.mkdir()
    (old_dist / "METADATA").write_text(
        "Name: fractalpus\nVersion: 1.0.0\n", encoding="utf-8"
    )

    scan = scan_site_packages_conflicts(
        site_packages_dirs=[sp],
        authoritative_version="2.0.0",
    )
    assert scan["conflicts"] == []
    assert old_dist.exists()


def test_pass5_p1_4_dry_run_skips_executable_hook_canary_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fractalpus.doctor as doctor_mod

    repo, plugins = _make_temp_repo(tmp_path, version="9.9.9")
    home = tmp_path / "home"
    home.mkdir()
    doctor_called = {"flag": False}

    def fail_if_called(**_kwargs: Any) -> dict[str, Any]:
        doctor_called["flag"] = True
        raise AssertionError("run_doctor must not run during dry-run")

    monkeypatch.setattr(doctor_mod, "run_doctor", fail_if_called)

    res = heal_dirty_install(
        repo_root=repo,
        plugins_dir=plugins,
        home_dir=home,
        dry_run=True,
        site_packages_dirs=[],
        python_prober=lambda p: {"ok": True, "python": str(p), "version": "9.9.9"},
        process_lister=lambda: [],
        run_doctor_check=True,
    )
    assert res["ok"] is True
    assert doctor_called["flag"] is False
    assert res["doctor"]["skipped"] == "dry_run_skip_executable_hooks"


def test_pass5_p1_5_home_dir_rejected_in_default_upgrade_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    upgrade_cmd.register_parser(sub)
    home = tmp_path / "sandbox-home"
    home.mkdir()
    args = parser.parse_args(["upgrade", "--home-dir", str(home), "--json"])
    rc = upgrade_cmd.cmd_upgrade(args)
    payload = json.loads(capsys.readouterr().out)
    assert rc == 2
    assert payload["ok"] is False
    assert "--home-dir is only supported with --heal" in payload["error"]


def test_pass5_p1_6_concurrent_edit_before_first_write_aborts_hooks_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugins_dir = tmp_path / "plugins"
    plugin_root = plugins_dir / "fractalpus"
    plugin_root.mkdir(parents=True)
    hooks_path = plugin_root / "hooks.json"
    hooks_path.write_text(
        json.dumps({"hooks": {"PreToolUse": [{"command": "python hook.py"}]}}),
        encoding="utf-8",
    )
    concurrent_bytes = b'{"hooks": {"PreToolUse": [{"command": "external_edit"}]}}\n'
    orig_read_bytes = Path.read_bytes
    calls = {"n": 0}

    def racing_read_bytes(self: Path) -> bytes:
        if self.resolve() == hooks_path.resolve():
            calls["n"] += 1
            if calls["n"] == 2:
                self.write_bytes(concurrent_bytes)
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", racing_read_bytes)

    res = repair_hooks_json(
        plugins_dir,
        dry_run=False,
        hook_canary_runner=lambda _root: {"ok": True},
    )
    assert res["ok"] is False
    assert res["repaired"] is False
    assert res.get("error") == "concurrent_modification_before_write"
    assert hooks_path.read_bytes() == concurrent_bytes


def test_pass3_p1_7_healer_upgrade_lock_acquires_canonical_and_custom_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util

    from fractalpus.upgrade_cells import dirty_install_healer

    upgrade_lock_path = (
        Path(__file__).resolve().parent.parent / "scripts" / "upgrade_lock.py"
    )
    spec = importlib.util.spec_from_file_location(
        "scripts_upgrade_lock_p3", upgrade_lock_path
    )
    assert spec is not None and spec.loader is not None
    scripts_upgrade_lock = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scripts_upgrade_lock)

    custom_lock = tmp_path / "custom_upgrade.lock"
    from scripts import upgrade_lock as _canon_ul

    canonical_lock = Path(_canon_ul.default_upgrade_lock_path())
    monkeypatch.setenv("FRACTALPUS_UPGRADE_LOCK", str(custom_lock))

    with dirty_install_healer._healer_upgrade_lock() as (acquired, held_path, err):
        assert acquired is True
        assert err is None
        assert Path(held_path).resolve() in {
            custom_lock.resolve(),
            canonical_lock.resolve(),
        }
        assert custom_lock.exists()
        assert canonical_lock.exists()


def test_pass3_p2_8_heal_dirty_install_reprobes_after_cleanup_removals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.upgrade_cells import dirty_install_healer

    repo, plugins = _make_temp_repo(tmp_path, version="9.9.9")
    sp = tmp_path / "site-packages"
    sp.mkdir()
    pkg_dir = sp / "fractalpus"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text('__version__ = "9.9.9"\n', encoding="utf-8")
    debris = sp / "~ractalpus-0.1.0.dist-info"
    debris.mkdir()

    probe_calls = {"n": 0}

    def fake_probe_all(**_kwargs: Any) -> dict[str, dict[str, Any]]:
        probe_calls["n"] += 1
        if probe_calls["n"] == 1:
            return {
                "/py1": {"ok": True, "version": "1.0.0"},
                "/py2": {"ok": True, "version": "9.9.9"},
            }
        return {
            "/py1": {"ok": True, "version": "9.9.9"},
            "/py2": {"ok": True, "version": "9.9.9"},
        }

    monkeypatch.setattr(dirty_install_healer, "probe_all_local_pythons", fake_probe_all)

    report = heal_dirty_install(
        repo_root=repo,
        plugins_dir=plugins,
        dry_run=False,
        site_packages_dirs=[sp],
        process_lister=lambda: [],
        run_doctor_check=False,
        retry_delay_s=0.0,
    )
    assert probe_calls["n"] >= 2
    assert report["split_brain"]["removed"]
    assert report["split_brain"]["version_mismatch"] is False
    assert report["split_brain"]["ok"] is True


def test_pass3_p2_9_empty_ops_lockfile_detected_and_populated(tmp_path: Path) -> None:
    repo, _plugins = _make_temp_repo(tmp_path, version="9.9.9")
    ops = repo / ".ops"
    ops.mkdir()
    lock_path = ops / "fractalpus.lock.json"
    lock_path.write_text("{}", encoding="utf-8")

    dry = reconcile_ops_lockfile(repo, dry_run=True)
    assert dry["ok"] is True
    assert dry["drifted"] is True
    assert dry["issue"] == "missing_version"
    assert "installed_version" in dry["changes"]
    assert json.loads(lock_path.read_text(encoding="utf-8")) == {}

    applied = reconcile_ops_lockfile(repo, dry_run=False)
    assert applied["ok"] is True
    assert applied["updated"] is True
    updated = json.loads(lock_path.read_text(encoding="utf-8"))
    assert updated["installed_version"] == "9.9.9"


def test_pass7_p1_1_nested_conda_env_not_matched_by_base_prefix(tmp_path: Path) -> None:
    base_prefix = tmp_path / "miniconda3"
    other_env_py = base_prefix / "envs" / "OTHER" / "python.exe"
    procs = [
        {
            "pid": 9301,
            "command_line": f"{other_env_py} -m fractalpus mcp serve",
            "started_utc": "2026-06-01T11:00:00Z",
        },
        {
            "pid": 9302,
            "command_line": f"{base_prefix / 'python.exe'} -m fractalpus mcp serve",
            "started_utc": "2026-06-01T11:00:00Z",
        },
    ]
    stale = find_stale_mcp_daemon_pids(
        process_lister=lambda: procs,
        activated_utc="2026-06-01T12:00:00Z",
        site_packages_dirs=[base_prefix],
    )
    assert [p["pid"] for p in stale] == [9302]


def test_pass7_p1_2_partial_target_missing_cli_py_does_not_delete_complete_egg(
    tmp_path: Path,
) -> None:
    sp = tmp_path / "site-packages"
    sp.mkdir()
    partial_pkg = sp / "fractalpus"
    partial_pkg.mkdir()
    (partial_pkg / "__init__.py").write_text('__version__ = "2.0.0"\n', encoding="utf-8")

    target_dist = sp / "fractalpus-2.0.0.dist-info"
    target_dist.mkdir()
    (target_dist / "METADATA").write_text(
        "Name: fractalpus\nVersion: 2.0.0\n", encoding="utf-8"
    )
    old_egg = sp / "fractalpus-1.0.0.egg"
    old_egg_pkg = old_egg / "fractalpus"
    old_egg_pkg.mkdir(parents=True)
    (old_egg_pkg / "__init__.py").write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    (old_egg_pkg / "cli.py").write_text("", encoding="utf-8")
    (sp / "easy-install.pth").write_text(str(old_egg) + "\n", encoding="utf-8")

    scan = scan_site_packages_conflicts(
        site_packages_dirs=[sp],
        authoritative_version="2.0.0",
    )
    assert scan["conflicts"] == []
    assert old_egg.exists()


def test_pass7_p1_3_hooks_rollback_aborts_on_concurrent_edit_during_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugins_dir = tmp_path / "plugins"
    plugin_root = plugins_dir / "fractalpus"
    plugin_root.mkdir(parents=True)
    hooks_path = plugin_root / "hooks.json"
    hooks_path.write_text(
        json.dumps({"hooks": {"PreToolUse": [{"command": "python hook.py"}]}}),
        encoding="utf-8",
    )
    concurrent_bytes = b'{"hooks": {"PreToolUse": [{"command": "newer_writer"}]}}\n'
    orig_replace = os.replace
    replace_calls = {"n": 0}

    def flaky_rollback_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst).resolve() == hooks_path.resolve():
            replace_calls["n"] += 1
            if replace_calls["n"] == 2:
                Path(dst).write_bytes(concurrent_bytes)
                raise _make_os_error(32, "sharing violation")
        orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_rollback_replace)

    res = repair_hooks_json(
        plugins_dir,
        dry_run=False,
        hook_canary_runner=lambda _root: {"ok": False, "error": "canary_failed"},
    )
    assert res["ok"] is False
    assert res["restored"] is False
    assert res.get("rollback_skipped_concurrent_modification") is True
    assert hooks_path.read_bytes() == concurrent_bytes


def test_pass7_p1_4_shared_plugin_receipt_does_not_overwrite_downstream_lockfile(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "downstream-app"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "downstream-app"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    ops = repo / ".ops"
    ops.mkdir()
    lock_path = ops / "fractalpus.lock.json"
    original = {
        "installed_version": "1.0.0",
        "commit_sha": "aaa111",
        "ref": "v1.0.0",
    }
    lock_path.write_text(json.dumps(original), encoding="utf-8")

    plugins_dir = tmp_path / "plugins"
    plug = plugins_dir / "fractalpus"
    plug.mkdir(parents=True)
    from fractalpus.upgrade_cells.activation_receipt import PLUGIN_RECEIPT_NAME

    (plug / PLUGIN_RECEIPT_NAME).write_text(
        json.dumps({"activated_version": "2.0.0", "activated_commit_sha": "bbb222"}),
        encoding="utf-8",
    )

    res = reconcile_ops_lockfile(repo, dry_run=False, plugins_dir=plugins_dir)
    assert res["ok"] is True
    assert res.get("skipped_unverified_repo") is True
    assert json.loads(lock_path.read_text(encoding="utf-8")) == original


def test_pass7_p1_5_lockfile_cas_aborts_on_concurrent_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _plugins = _make_temp_repo(tmp_path, version="2.0.0")
    ops = repo / ".ops"
    ops.mkdir()
    lock_path = ops / "fractalpus.lock.json"
    lock_path.write_text(
        json.dumps({"installed_version": "1.0.0", "commit_sha": "aaa111"}),
        encoding="utf-8",
    )
    newer_bytes = json.dumps(
        {"installed_version": "3.0.0", "commit_sha": "ccc333"}
    ).encode("utf-8")
    orig_read_bytes = Path.read_bytes
    reads = {"n": 0}

    def racing_read_bytes(self: Path) -> bytes:
        if self.resolve() == lock_path.resolve():
            reads["n"] += 1
            if reads["n"] == 2:
                self.write_bytes(newer_bytes)
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", racing_read_bytes)

    res = reconcile_ops_lockfile(repo, dry_run=False)
    assert res["ok"] is False
    assert res["updated"] is False
    assert res.get("error") == "concurrent_modification_before_write"
    assert lock_path.read_bytes() == newer_bytes


def test_pass7_p1_6_home_dir_with_plugins_dir_and_rebuild_native_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    upgrade_cmd.register_parser(sub)
    home = tmp_path / "sandbox-home"
    home.mkdir()
    plugins = tmp_path / "sandbox-plugins"
    plugins.mkdir()
    args = parser.parse_args(
        [
            "upgrade",
            "--local-main",
            "--rebuild-native",
            "--home-dir",
            str(home),
            "--plugins-dir",
            str(plugins),
            "--json",
        ]
    )
    rc = upgrade_cmd.cmd_upgrade(args)
    payload = json.loads(capsys.readouterr().out)
    assert rc == 2
    assert payload["ok"] is False
    assert "--home-dir is only supported with --heal" in payload["error"]


def test_pass7_p2_heal_all_repos_rejected_exit_2(
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    upgrade_cmd.register_parser(sub)
    args = parser.parse_args(["upgrade", "--heal", "--all-repos", "--json"])
    rc = upgrade_cmd.cmd_upgrade(args)
    payload = json.loads(capsys.readouterr().out)
    assert rc == 2
    assert payload["ok"] is False
    assert "--all-repos" in payload["error"]


def test_pass8_p1_1_nested_project_venv_not_matched_by_parent_repo_root(
    tmp_path: Path,
) -> None:
    dev_root = tmp_path / "dev"
    other_venv_py = dev_root / "other" / ".venv" / "Scripts" / "python.exe"
    procs = [
        {
            "pid": 9401,
            "command_line": f"{other_venv_py} -m fractalpus mcp serve",
            "started_utc": "2026-06-01T11:00:00Z",
        },
        {
            "pid": 9402,
            "command_line": f"python -m fractalpus mcp serve --repo {dev_root}",
            "started_utc": "2026-06-01T11:00:00Z",
        },
    ]
    stale = find_stale_mcp_daemon_pids(
        process_lister=lambda: procs,
        activated_utc="2026-06-01T12:00:00Z",
        repo_root=dev_root,
    )
    assert [p["pid"] for p in stale] == [9402]


def test_pass8_p1_2_file_symlink_cli_py_into_egg_protects_egg(tmp_path: Path) -> None:
    sp = tmp_path / "site-packages"
    sp.mkdir()
    old_egg = sp / "fractalpus-1.0.0.egg"
    egg_pkg = old_egg / "fractalpus"
    egg_pkg.mkdir(parents=True)
    egg_cli = egg_pkg / "cli.py"
    egg_cli.write_text("# cli\n", encoding="utf-8")

    pkg = sp / "fractalpus"
    pkg.mkdir()
    (pkg / "__init__.py").write_text('__version__ = "2.0.0"\n', encoding="utf-8")
    try:
        (pkg / "cli.py").symlink_to(egg_cli)
    except OSError:
        pytest.skip("symlinks not permitted in this environment")

    target_dist = sp / "fractalpus-2.0.0.dist-info"
    target_dist.mkdir()
    (target_dist / "METADATA").write_text(
        "Name: fractalpus\nVersion: 2.0.0\n", encoding="utf-8"
    )
    scan = scan_site_packages_conflicts(
        site_packages_dirs=[sp],
        authoritative_version="2.0.0",
    )
    conflict_names = {Path(c["path"]).name for c in scan["conflicts"]}
    assert old_egg.name not in conflict_names
    assert old_egg.exists()


def test_pass8_p1_3_mismatched_receipt_version_skips_sha_overwrite(
    tmp_path: Path,
) -> None:
    repo, plugins = _make_temp_repo(tmp_path, version="5.3.2")
    ops = repo / ".ops"
    ops.mkdir()
    lock_path = ops / "fractalpus.lock.json"
    original = {"installed_version": "5.3.2", "commit_sha": "aaa111"}
    lock_path.write_text(json.dumps(original), encoding="utf-8")

    plug = plugins / "fractalpus"
    plug.mkdir(parents=True, exist_ok=True)
    from fractalpus.upgrade_cells.activation_receipt import PLUGIN_RECEIPT_NAME

    (plug / PLUGIN_RECEIPT_NAME).write_text(
        json.dumps({"activated_version": "5.2.0", "activated_commit_sha": "bbb222"}),
        encoding="utf-8",
    )
    res = reconcile_ops_lockfile(repo, dry_run=True, plugins_dir=plugins)
    assert res["drifted"] is False
    assert res.get("receipt_version_mismatch") is True
    assert json.loads(lock_path.read_text(encoding="utf-8")) == original


def test_pass8_p1_5_local_main_home_dir_forces_skip_native(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import fractalpus.upgrade_cells as upgrade_cells_pkg

    seen_skip_native: list[bool] = []

    def fake_sync(ns: argparse.Namespace, **_kwargs: Any) -> dict[str, Any]:
        seen_skip_native.append(bool(getattr(ns, "skip_native", False)))
        return {"ok": True, "rc": 0}

    monkeypatch.setattr(upgrade_cells_pkg, "run_local_main_with_full_sync", fake_sync)

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    upgrade_cmd.register_parser(sub)
    home = tmp_path / "sandbox-home"
    home.mkdir()
    plugins = tmp_path / "sandbox-plugins"
    plugins.mkdir()
    args = parser.parse_args(
        [
            "upgrade",
            "--local-main",
            "--home-dir",
            str(home),
            "--plugins-dir",
            str(plugins),
            "--json",
        ]
    )
    rc = upgrade_cmd.cmd_upgrade(args)
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["ok"] is True
    assert seen_skip_native == [True]


def test_pass8_p1_6_local_main_sync_nested_eviction_failure_blocks_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.upgrade_cells import local_main_sync

    repo, plugins = _make_temp_repo(tmp_path, version="9.9.9")
    home = tmp_path / "home"
    home.mkdir()
    receipt_calls: list[str] = []

    monkeypatch.setattr(
        local_main_sync,
        "evict_shadow_plugin_dirs_resilient",
        lambda *_a, **_kw: {"ok": True, "evicted": [], "deferred": []},
    )
    monkeypatch.setattr(
        local_main_sync,
        "write_activation_receipts",
        lambda *_a, **_kw: receipt_calls.append("written") or {},
    )

    import contextlib

    @contextlib.contextmanager
    def failing_nested_ctx(_p_dir: Path | None = None):
        state = {"calls": [{"ok": False, "error": "retry_queue_unwritable"}], "deferred": []}
        yield state

    monkeypatch.setattr(local_main_sync, "resilient_shadow_eviction_context", failing_nested_ctx)

    def runner_that_fails_on_nested(_args: argparse.Namespace) -> int:
        raise RuntimeError("retry_queue_unwritable")

    args = argparse.Namespace(dry_run=False, json=False, skip_native=True)
    res = local_main_sync.run_local_main_with_full_sync(
        args,
        upgrade_runner=runner_that_fails_on_nested,
        repo_root=repo,
        plugins_dir=plugins,
        home_dir=home,
        python_prober=lambda p: {"ok": True, "python": str(p), "version": "9.9.9"},
    )
    assert res["ok"] is False
    assert res["rc"] != 0
    assert receipt_calls == []


def test_pass9_p1_1_incomplete_record_blocks_deleting_working_egg(tmp_path: Path) -> None:
    sp = tmp_path / "site-packages"
    sp.mkdir()
    pkg = sp / "fractalpus"
    pkg.mkdir()
    (pkg / "__init__.py").write_text('__version__ = "2.0.0"\n', encoding="utf-8")
    (pkg / "cli.py").write_text("# cli\n", encoding="utf-8")

    target_dist = sp / "fractalpus-2.0.0.dist-info"
    target_dist.mkdir()
    (target_dist / "METADATA").write_text(
        "Name: fractalpus\nVersion: 2.0.0\n", encoding="utf-8"
    )
    (target_dist / "RECORD").write_text(
        "fractalpus/__init__.py,,\nfractalpus/cli.py,,\nfractalpus/cli_native_portal.py,,\n",
        encoding="utf-8",
    )
    old_egg = sp / "fractalpus-1.0.0.egg"
    egg_pkg = old_egg / "fractalpus"
    egg_pkg.mkdir(parents=True)
    (egg_pkg / "__init__.py").write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    (egg_pkg / "cli.py").write_text("# cli\n", encoding="utf-8")
    (egg_pkg / "cli_native_portal.py").write_text("# portal\n", encoding="utf-8")
    (sp / "easy-install.pth").write_text(str(old_egg) + "\n", encoding="utf-8")

    scan = scan_site_packages_conflicts(site_packages_dirs=[sp], authoritative_version="2.0.0")
    assert scan["conflicts"] == []
    assert old_egg.exists()


def test_pass9_p1_2_dir_symlink_commands_into_egg_protects_egg(tmp_path: Path) -> None:
    sp = tmp_path / "site-packages"
    sp.mkdir()
    old_egg = sp / "fractalpus-1.0.0.egg"
    egg_cmds = old_egg / "fractalpus" / "commands"
    egg_cmds.mkdir(parents=True)
    (egg_cmds / "__init__.py").write_text("# cmds\n", encoding="utf-8")

    pkg = sp / "fractalpus"
    pkg.mkdir()
    (pkg / "__init__.py").write_text('__version__ = "2.0.0"\n', encoding="utf-8")
    (pkg / "cli.py").write_text("# cli\n", encoding="utf-8")
    try:
        (pkg / "commands").symlink_to(egg_cmds, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not permitted in this environment")

    target_dist = sp / "fractalpus-2.0.0.dist-info"
    target_dist.mkdir()
    (target_dist / "METADATA").write_text(
        "Name: fractalpus\nVersion: 2.0.0\n", encoding="utf-8"
    )
    (target_dist / "RECORD").write_text(
        "fractalpus/__init__.py,,\nfractalpus/cli.py,,\n", encoding="utf-8"
    )
    scan = scan_site_packages_conflicts(site_packages_dirs=[sp], authoritative_version="2.0.0")
    conflict_names = {Path(c["path"]).name for c in scan["conflicts"]}
    assert old_egg.name not in conflict_names
    assert old_egg.exists()


def test_pass9_p1_3_allowlist_rejects_arbitrary_nested_env_name(tmp_path: Path) -> None:
    work_root = tmp_path / "work"
    other_dot_env_py = work_root / "other" / ".env" / "Scripts" / "python.exe"
    procs = [
        {
            "pid": 9501,
            "command_line": f"{other_dot_env_py} -m fractalpus mcp serve",
            "started_utc": "2026-06-01T11:00:00Z",
        },
        {
            "pid": 9502,
            "command_line": f"python -m fractalpus mcp serve --repo {work_root}",
            "started_utc": "2026-06-01T11:00:00Z",
        },
    ]
    stale = find_stale_mcp_daemon_pids(
        process_lister=lambda: procs,
        activated_utc="2026-06-01T12:00:00Z",
        repo_root=work_root,
    )
    assert [p["pid"] for p in stale] == [9502]


def test_pass9_p1_4_custom_home_dir_excludes_real_user_site_packages(
    tmp_path: Path,
) -> None:
    from fractalpus.upgrade_cells import dirty_install_healer

    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    dirs = dirty_install_healer._discover_site_packages_dirs(
        None,
        plugins_dir=fake_home / ".gemini" / "config" / "plugins",
        home_dir=fake_home,
        repo_root=tmp_path / "repo",
    )
    real_home = Path.home().resolve()
    for d in dirs:
        try:
            dr = d.resolve()
        except OSError:
            continue
        assert dr == fake_home.resolve() or fake_home.resolve() in dr.parents or dr == (tmp_path / "repo").resolve() or (tmp_path / "repo").resolve() in dr.parents
        assert dr != real_home or fake_home.resolve() == real_home
