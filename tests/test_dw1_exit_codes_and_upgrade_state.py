"""Real CLI & state-sync tests for DW-1 (#8648):
1. `fractalpus hands capture` exit code reflects `captured and task_success`.
2. `fractalpus census` exits non-zero by default when failing, 0 with `--no-fail`.
3. `downstream_auto_upgrade` atomically writes BOM-less UTF-8 dual state files
   with verified `canary_ok: true`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.upgrade_cells.downstream_auto_upgrade import (
    STATE_FILENAME,
    run_downstream_auto_upgrade,
    sync_upgrade_state_and_lockfile,
)


_WORKTREE_ROOT = Path(__file__).resolve().parents[1]


def _write_gh_shim(tmp_path: Path, payload: dict[str, Any], exit_code: int) -> Path:
    shim_py = tmp_path / "gh_shim.py"
    shim_py.write_text(
        f"import json, sys\nprint(json.dumps({payload!r}))\nsys.exit({exit_code})\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        shim_cmd = tmp_path / "gh_shim.cmd"
        shim_cmd.write_text(
            f'@echo off\r\n"{sys.executable}" "{shim_py}" %*\r\n',
            encoding="utf-8",
        )
        return shim_cmd
    shim_py.chmod(0o755)
    return shim_py


@pytest.mark.parametrize(
    ("payload", "shim_exit", "expected_cli_exit"),
    [
        ({"captured": True, "task_success": True, "hwnd": "owned-demo"}, 1, 0),
        ({"captured": False, "task_success": False, "hwnd": "owned-demo"}, 0, 1),
        ({"captured": True, "task_success": False, "hwnd": "owned-demo"}, 0, 1),
    ],
)
def test_hands_capture_exit_code_matches_captured_and_task_success(
    tmp_path: Path,
    payload: dict[str, Any],
    shim_exit: int,
    expected_cli_exit: int,
) -> None:
    shim = _write_gh_shim(tmp_path, payload, shim_exit)
    driver = tmp_path / "run_gh_capture.py"
    driver.write_text(
        "import argparse, sys\n"
        "from pathlib import Path\n"
        "from fractalpus.commands.hands_cmd import cmd_gh_capture\n"
        "args = argparse.Namespace(\n"
        "    hwnd='owned-demo',\n"
        "    json=True,\n"
        "    cli_bin=sys.argv[1],\n"
        "    kill_switch_path=Path(sys.argv[2]),\n"
        "    outcome_log=Path(sys.argv[3]),\n"
        "    allow_hwnd=None,\n"
        "    config=None,\n"
        ")\n"
        "sys.exit(cmd_gh_capture(args))\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_WORKTREE_ROOT)
    env["FRACTALPUS_GHOST_HANDS_CLI_BIN"] = str(shim)
    env["FRACTALPUS_HOME"] = str(tmp_path / "fp_home")
    proc = subprocess.run(
        [
            sys.executable,
            str(driver),
            str(shim),
            str(tmp_path / "ks_absent"),
            str(tmp_path / "outcomes.jsonl"),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == expected_cli_exit, (
        f"Expected exit {expected_cli_exit}, got {proc.returncode}; "
        f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    )
    parsed = json.loads(proc.stdout.strip())
    assert parsed["captured"] is payload["captured"]
    assert parsed["task_success"] is payload["task_success"]


def test_census_exits_nonzero_on_failure_and_zero_with_no_fail(tmp_path: Path) -> None:
    driver = tmp_path / "run_failing_census.py"
    driver.write_text(
        "import argparse, sys\n"
        "import fractalpus.vitals.live_reality_census as lrc\n"
        "lrc.run_live_reality_census = lambda root: {'overall_ok': False, 'checks': [{'id': 'demo', 'ok': False}]}\n"
        "from fractalpus.commands.census_cmd import cmd_census\n"
        "no_fail = '--no-fail' in sys.argv[2:]\n"
        "rc = cmd_census(argparse.Namespace(json=True, no_fail=no_fail, strict=False, repo_root=sys.argv[1]))\n"
        "sys.exit(rc)\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_WORKTREE_ROOT)
    proc_default = subprocess.run(
        [sys.executable, str(driver), str(tmp_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    report = json.loads(proc_default.stdout)
    assert report["overall_ok"] is False
    assert proc_default.returncode == 1

    proc_no_fail = subprocess.run(
        [sys.executable, str(driver), str(tmp_path), "--no-fail"],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    report_nf = json.loads(proc_no_fail.stdout)
    assert report_nf["overall_ok"] is False
    assert proc_no_fail.returncode == 0


def test_census_exits_zero_when_overall_ok_true(tmp_path: Path) -> None:
    driver = tmp_path / "run_passing_census.py"
    driver.write_text(
        "import sys\n"
        "import fractalpus.vitals.live_reality_census as lrc\n"
        "lrc.run_live_reality_census = lambda root: {'overall_ok': True, 'checks': []}\n"
        "from fractalpus.commands.census_cmd import cmd_census\n"
        "import argparse\n"
        "rc = cmd_census(argparse.Namespace(json=True, no_fail=False, strict=False, repo_root=sys.argv[1]))\n"
        "sys.exit(rc)\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_WORKTREE_ROOT)
    proc = subprocess.run(
        [sys.executable, str(driver), str(tmp_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0
    assert json.loads(proc.stdout)["overall_ok"] is True


def test_repo_synced_dual_writes_bomless_state_with_canary_ok(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "downstream_repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"auto_upgrade": {"enabled": True, "verify_canary": True}}),
        encoding="utf-8",
    )
    (ops_dir / "fractalpus.lock.json").write_text(
        json.dumps({"installed_version": "1.0.0", "version": "1.0.0", "plugin_version": "1.0.0"}),
        encoding="utf-8",
    )
    user_state = tmp_path / "user_home" / STATE_FILENAME

    monkeypatch.setattr(
        "fractalpus.upgrade_cells.downstream_auto_upgrade.verify_live_install_health",
        lambda: {"ok": True, "import_ok": True, "cli_ok": True, "version": "1.2.3", "error": ""},
    )

    receipt = run_downstream_auto_upgrade(
        repo,
        force=True,
        installed_version="1.2.3",
        user_state_path=user_state,
        fetch_fn=lambda **_: {
            "ok": True,
            "not_modified": False,
            "tag": "v1.2.3",
            "version": "1.2.3",
            "etag": '"abc"',
            "wheel_sha256_verified": True,
        },
    )
    assert receipt["status"] == "repo_synced"
    assert receipt["canary_ok"] is True

    repo_state = ops_dir / STATE_FILENAME
    for path in (repo_state, user_state):
        assert path.is_file()
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path}"
        data = json.loads(raw.decode("utf-8"))
        assert data["installed_version"] == "1.2.3"
        assert data["canary_ok"] is True


def test_sync_upgrade_state_and_lockfile_dual_writes_bomless(tmp_path: Path) -> None:
    repo = tmp_path / "sync_repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    user_state = tmp_path / "user_state" / STATE_FILENAME

    res = sync_upgrade_state_and_lockfile(
        repo,
        "2.0.0",
        previous_version="1.9.0",
        ref="v2.0.0",
        state_path=user_state,
        canary_ok=True,
    )
    assert res["ok"] is True
    repo_state = ops_dir / STATE_FILENAME
    assert res["repo_state_path"] == str(repo_state)

    for path in (user_state, repo_state):
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path}"
        data = json.loads(raw.decode("utf-8"))
        assert data["installed_version"] == "2.0.0"
        assert data["previous_version"] == "1.9.0"
        assert data["canary_ok"] is True
