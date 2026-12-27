from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

from fractalpus.smartscripts import fleet_ops


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _init_nested_blood_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "blood_repo"
    pkg_dir = repo / "fractalpus-native" / "hooks"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "package.blood").write_text('name = "hooks"\n', encoding="utf-8")
    (pkg_dir / "guards_extended.blood").write_text("fn ok() -> i32 { 0 }\n", encoding="utf-8")

    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    (pkg_dir / "guards_extended.blood").write_text("fn ok() -> i32 { 1 }\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "update blood hook")
    return repo


def _install_fake_blood_cli(bin_dir: Path, log_path: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "blood_driver.py"
    script.write_text(
        "import json, os, pathlib, sys\n"
        "cwd = pathlib.Path.cwd().resolve()\n"
        "args = sys.argv[1:]\n"
        "if not (cwd / 'package.blood').is_file():\n"
        "    sys.stderr.write(f'error: no Blood workspace or package found in {cwd}\\n')\n"
        "    raise SystemExit(2)\n"
        "if '--db' not in args:\n"
        "    sys.stderr.write('error: missing --db flag\\n')\n"
        "    raise SystemExit(3)\n"
        "db_val = args[args.index('--db') + 1]\n"
        "entry = {'cwd': str(cwd), 'args': args, 'db_exists': pathlib.Path(db_val).is_dir()}\n"
        f"with open({str(log_path)!r}, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(entry) + '\\n')\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        wrapper = bin_dir / "blood.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" -B "{script}" %*\r\n', encoding="utf-8")
        return wrapper
    wrapper = bin_dir / "blood"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" -B "{script}" "$@"\n', encoding="utf-8")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return wrapper


def test_build_blood_checks_scopes_package_cwd_and_db(tmp_path: Path, monkeypatch) -> None:
    repo = _init_nested_blood_repo(tmp_path)
    bin_dir = tmp_path / "bin"
    log_path = tmp_path / "blood_calls.jsonl"
    _install_fake_blood_cli(bin_dir, log_path)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    checks = fleet_ops._build_blood_checks(repo, ["fractalpus-native/hooks/guards_extended.blood"])
    check_names = [name for name, _, _ in checks]
    assert len(check_names) == len(set(check_names))

    expected_pkg_dir = (repo / "fractalpus-native" / "hooks").resolve()
    expected_check_db = (repo / ".ops" / "blood_pre_pr_db" / "fractalpus_native_hooks_check").resolve()
    expected_test_db = (repo / ".ops" / "blood_pre_pr_db" / "fractalpus_native_hooks_test").resolve()

    by_name = {name: (cmd, cwd) for name, cmd, cwd in checks}
    assert set(by_name) == {"blood_check_fractalpus_native_hooks", "blood_test_fractalpus_native_hooks"}

    for subcmd, key, expected_db in [
        ("check", "blood_check_fractalpus_native_hooks", expected_check_db),
        ("test", "blood_test_fractalpus_native_hooks", expected_test_db),
    ]:
        cmd, cwd = by_name[key]
        assert cwd == expected_pkg_dir
        assert cmd[1:4] == [subcmd, "--db", str(expected_db)]


def test_fleet_pre_pr_checks_executes_blood_in_package_dir_with_db(tmp_path: Path, monkeypatch) -> None:
    repo = _init_nested_blood_repo(tmp_path)
    bin_dir = tmp_path / "bin"
    log_path = tmp_path / "blood_calls.jsonl"
    _install_fake_blood_cli(bin_dir, log_path)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    res = fleet_ops._fleet_pre_pr_checks(
        repo_root=str(repo),
        base_ref="HEAD~1",
        skip_pytest=True,
        dry_run=False,
    )
    assert res["exit_code"] == 0, res
    assert res["all_passed"] is True
    assert res["checks_passed"] is True

    calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(calls) == 2
    expected_pkg_dir = str((repo / "fractalpus-native" / "hooks").resolve())
    expected_dbs = {
        "check": str((repo / ".ops" / "blood_pre_pr_db" / "fractalpus_native_hooks_check").resolve()),
        "test": str((repo / ".ops" / "blood_pre_pr_db" / "fractalpus_native_hooks_test").resolve()),
    }

    subcmds = set()
    for call in calls:
        subcmd = call["args"][0]
        assert call["cwd"] == expected_pkg_dir
        assert call["db_exists"] is True
        assert "--db" in call["args"]
        assert call["args"][call["args"].index("--db") + 1] == expected_dbs[subcmd]
        subcmds.add(subcmd)
    assert subcmds == {"check", "test"}
