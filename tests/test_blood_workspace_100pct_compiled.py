from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_DIR = REPO_ROOT / "fractalpus-native"
_EXE_SUFFIX = ".exe" if os.name == "nt" else ""
LIFECYCLE_EXE = NATIVE_DIR / "target" / "release" / f"fractalpus_lifecycle{_EXE_SUFFIX}"


def _run(
    cmd: list[str],
    cwd: Path = REPO_ROOT,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_blood_status_reports_zero_source_only_crates() -> None:
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)
    cmd = [sys.executable, "-m", "fractalpus", "blood", "status", "--json"]

    proc = _run(cmd, env=env)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    summary = payload["summary"]
    assert summary["total_crates"] > 0
    if shutil.which("blood") is None and summary["compiled_crates"] == 0:
        pytest.skip("Blood toolchain not installed on Python-only CI runner")
    assert summary["source_only_crates"] == 0
    assert summary["compiled_crates"] == summary["total_crates"]


def test_lifecycle_binary_self_test_and_version() -> None:
    if not LIFECYCLE_EXE.is_file() and shutil.which("blood") is None:
        pytest.skip("Blood toolchain not installed on Python-only CI runner")
    assert LIFECYCLE_EXE.is_file(), f"Missing lifecycle binary: {LIFECYCLE_EXE}"

    ver = _run([str(LIFECYCLE_EXE), "--version"])
    assert ver.returncode == 0, f"stdout={ver.stdout}\nstderr={ver.stderr}"
    assert "fractalpus-lifecycle" in ver.stdout

    st = _run([str(LIFECYCLE_EXE), "self-test", "--json"])
    assert st.returncode == 0, f"stdout={st.stdout}\nstderr={st.stderr}"
    payload = json.loads(st.stdout)
    assert payload.get("ok") is True
    assert payload.get("crate") == "fractalpus_lifecycle"


def test_repeated_atomic_writes_leave_no_blood_tmp_files(tmp_path: Path) -> None:
    target = tmp_path / "atomic_target.json"
    for i in range(10):
        tmp_file = tmp_path / f".atomic_target.{os.getpid()}.{i}.blood-tmp"
        tmp_file.write_text(json.dumps({"iter": i}), encoding="utf-8")
        os.replace(tmp_file, target)

    leftovers = list(tmp_path.rglob("*.blood-tmp"))
    assert leftovers == [], f"leftover .blood-tmp files: {leftovers}"
    assert json.loads(target.read_text(encoding="utf-8")) == {"iter": 9}
