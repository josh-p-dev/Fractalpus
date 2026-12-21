"""OOB CLI, isolated-mode script, and Borax audit tests for w20e_v1110_release."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_fractalpus(
    *args: str,
    cwd: Path = REPO_ROOT,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)
    )
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_experiment_scientist_help_and_self_test() -> None:
    help_res = _run_fractalpus("experiment-scientist", "--help")
    assert help_res.returncode == 0, help_res.stderr
    assert "usage" in help_res.stdout.lower()

    self_res = _run_fractalpus("experiment-scientist", "--self-test")
    assert self_res.returncode == 0, self_res.stderr


def test_topology_help_and_self_test() -> None:
    help_res = _run_fractalpus("topology", "--help")
    assert help_res.returncode == 0, help_res.stderr
    assert "usage" in help_res.stdout.lower()

    self_res = _run_fractalpus("topology", "--self-test")
    assert self_res.returncode == 0, self_res.stderr


def test_script_compile_help() -> None:
    res = _run_fractalpus("script", "compile", "--help")
    assert res.returncode == 0, res.stderr
    assert "usage" in res.stdout.lower()


def test_org_vitals_isolated_assert_live() -> None:
    res = subprocess.run(
        [sys.executable, "-I", "scripts/org_vitals.py", "--assert-live"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    assert "ModuleNotFoundError" not in res.stderr
    assert "ImportError" not in res.stderr


def test_borax_stub_audit_isolated() -> None:
    res = subprocess.run(
        [sys.executable, "-I", "scripts/borax_stub_audit.py", "--repo-root", ".", "--fail-on-p0"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    out = res.stdout
    m = re.search(r"WIRED_LIVE=(\d+)", out)
    assert m is not None and int(m.group(1)) >= 50, out
    assert "PARTIALLY_WIRED_STUB=0" in out
    assert "P0=0" in out


def test_cold_consumer_init_and_dogfood_run(tmp_path: Path) -> None:
    for cmd in (
        ["git", "init"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "Test User"],
    ):
        r = subprocess.run(cmd, cwd=str(tmp_path), capture_output=True, text=True, check=True)
        assert r.returncode == 0

    (tmp_path / "README.md").write_text("# Cold Consumer\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(tmp_path), capture_output=True, text=True, check=True)
    subprocess.run(
        ["git", "commit", "-m", "initial commit"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    )

    init_res = _run_fractalpus("init", "--auto", cwd=tmp_path)
    assert init_res.returncode == 0, f"stdout={init_res.stdout}\nstderr={init_res.stderr}"

    dogfood_res = _run_fractalpus("dogfood", "run", cwd=tmp_path)
    assert dogfood_res.returncode == 0, f"stdout={dogfood_res.stdout}\nstderr={dogfood_res.stderr}"

    # Verify 6/6 stages and overall_status == "ok" from JSON output or stdout
    parsed = None
    for line in dogfood_res.stdout.splitlines():
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
                break
            except json.JSONDecodeError:
                pass
    if parsed is None:
        try:
            parsed = json.loads(dogfood_res.stdout)
        except json.JSONDecodeError:
            parsed = None

    if parsed is not None and "overall_status" in parsed:
        assert parsed["overall_status"] == "ok", parsed
        if "stages" in parsed:
            assert len(parsed["stages"]) == 6
    else:
        assert "6/6" in dogfood_res.stdout or "ok" in dogfood_res.stdout.lower()
