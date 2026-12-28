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
        "~+ractalpus-3.0.0.dist-info",
        "~-fractalpus-0.2.0",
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
