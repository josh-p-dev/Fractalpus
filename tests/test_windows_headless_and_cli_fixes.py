"""Behavioral tests for Windows headless subprocesses (#4258), CLI parity (#4048), and worktree doc sync."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import autopilot_cmd
from fractalpus.infra.subprocess_util import scan_paths_for_unprotected_subprocesses

REPO_ROOT = Path(__file__).resolve().parents[1]
TARGET_SUBPROCESS_FILES = (
    "fractalpus/autopilot/immortality.py",
    "scripts/config_loader.py",
    "scripts/anti_theater_guard.py",
    "scripts/check_public_hygiene.py",
)


def _silent_kwargs() -> dict[str, Any]:
    if sys.platform != "win32":
        return {}
    kwargs: dict[str, Any] = {
        "creationflags": int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)),
    }
    if hasattr(subprocess, "STARTUPINFO"):
        si = subprocess.STARTUPINFO()
        si.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
        si.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
        kwargs["startupinfo"] = si
    return kwargs


def test_subprocess_util_zero_violations_on_target_files() -> None:
    paths = [REPO_ROOT / rel for rel in TARGET_SUBPROCESS_FILES]
    report = scan_paths_for_unprotected_subprocesses(paths, repo_root=REPO_ROOT)
    assert report.scanned_files == len(TARGET_SUBPROCESS_FILES)
    assert report.violations == [], f"Unexpected violations: {report.violations}"
    assert report.passed is True


@pytest.mark.parametrize(
    "script_rel",
    (
        "scripts/anti_theater_guard.py",
        "scripts/check_public_hygiene.py",
    ),
)
def test_standalone_guards_isolated_pythonpath(tmp_path: Path, script_rel: str) -> None:
    script_path = REPO_ROOT / script_rel
    env = dict(os.environ)
    env["PYTHONPATH"] = ""

    help_proc = subprocess.run(
        [sys.executable, "-B", str(script_path), "--help"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
        **_silent_kwargs(),
    )
    assert help_proc.returncode == 0, help_proc.stderr or help_proc.stdout

    probe_code = (
        "import importlib.util, json, sys; "
        f"spec = importlib.util.spec_from_file_location('guard_mod', r'{script_path}'); "
        "mod = importlib.util.module_from_spec(spec); "
        "spec.loader.exec_module(mod); "
        "assert 'fractalpus' not in sys.modules, 'must stay standalone without fractalpus'; "
        "assert callable(mod.windows_silent_subprocess_kwargs); "
        "print(json.dumps({'ok': True, 'keys': sorted(mod.windows_silent_subprocess_kwargs().keys())}))"
    )
    probe_proc = subprocess.run(
        [sys.executable, "-B", "-c", probe_code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
        **_silent_kwargs(),
    )
    assert probe_proc.returncode == 0, probe_proc.stderr or probe_proc.stdout
    payload = json.loads(probe_proc.stdout.strip())
    assert payload["ok"] is True
    if sys.platform == "win32":
        assert "creationflags" in payload["keys"]


def test_autopilot_status_cli_accepts_shifts_dir(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    shifts_dir = tmp_path / "custom_shifts"
    repo_dir.mkdir()
    shifts_dir.mkdir()

    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus",
            "autopilot",
            "status",
            "--repo",
            str(repo_dir),
            "--shifts-dir",
            str(shifts_dir),
            "--json",
        ],
        cwd=repo_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
        **_silent_kwargs(),
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "unrecognized arguments" not in (proc.stderr + proc.stdout)
    payload = json.loads(proc.stdout)
    assert isinstance(payload, dict)
    assert "status" in payload


def test_autopilot_status_forwards_shifts_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    captured: dict[str, Any] = {}

    class _FakeSupervisor:
        def __init__(self, *, repo_dir: Path, shifts_dir: str | None = None) -> None:
            captured["repo_dir"] = repo_dir
            captured["shifts_dir"] = shifts_dir

        def status(self) -> dict[str, Any]:
            return {"status": "stopped", "pid": None, "alive": False, "tick_count": 0}

    monkeypatch.setattr(autopilot_cmd, "AutopilotDaemonSupervisor", _FakeSupervisor)

    shifts_dir = str(tmp_path / "shifts_override")
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    autopilot_cmd.register_parser(sub)
    args = parser.parse_args(
        ["autopilot", "status", "--repo", str(tmp_path), "--shifts-dir", shifts_dir, "--json"]
    )
    rc = autopilot_cmd.cmd_autopilot_status(args)
    assert rc == 0
    assert captured["repo_dir"] == tmp_path.resolve()
    assert captured["shifts_dir"] == shifts_dir
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "stopped"


def test_sync_living_docs_prefers_worktree_over_shadow_package(tmp_path: Path) -> None:
    shadow_root = tmp_path / "shadow"
    shadow_docs_sync = shadow_root / "fractalpus" / "docs_sync"
    shadow_docs_sync.mkdir(parents=True)
    (shadow_root / "fractalpus" / "__init__.py").write_text("", encoding="utf-8")
    (shadow_docs_sync / "__init__.py").write_text("", encoding="utf-8")
    (shadow_docs_sync / "s0_facts.py").write_text("SHADOW_SENTINEL = True\n", encoding="utf-8")

    sync_script = REPO_ROOT / "scripts" / "sync_living_docs.py"
    expected_s0 = (REPO_ROOT / "fractalpus" / "docs_sync" / "s0_facts.py").resolve()

    env = dict(os.environ)
    env["PYTHONPATH"] = str(shadow_root)

    probe_code = (
        "import importlib.util, json, sys; "
        f"spec = importlib.util.spec_from_file_location('sync_living_docs_probe', r'{sync_script}'); "
        "mod = importlib.util.module_from_spec(spec); "
        "spec.loader.exec_module(mod); "
        "s0 = sys.modules['fractalpus.docs_sync.s0_facts']; "
        "print(json.dumps({'s0_file': s0.__file__, 'is_shadow': bool(getattr(s0, 'SHADOW_SENTINEL', False))}))"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", probe_code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
        **_silent_kwargs(),
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout.strip())
    assert payload["is_shadow"] is False
    assert Path(payload["s0_file"]).resolve() == expected_s0
