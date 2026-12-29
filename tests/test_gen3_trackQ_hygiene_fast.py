"""Track Q2 (#4097): Native Blood S0 sub-10ms diff-hygiene scanner tests."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
QUALITY_GATES_DIR = REPO_ROOT / "fractalpus-native" / "quality_gates"
HYGIENE_FAST_BLOOD = QUALITY_GATES_DIR / "hygiene_fast.blood"
HYGIENE_FAST_TESTS_BLOOD = QUALITY_GATES_DIR / "hygiene_fast_tests.blood"


def _discover_blood_bin() -> Path | None:
    env_bin = os.environ.get("BLOOD_BIN", "").strip()
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p

    which = shutil.which("blood")
    if which:
        return Path(which)

    candidates: list[Path] = []
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        candidates.append(Path(local_app) / "Programs" / "Blood" / "bin" / "blood.exe")
    candidates.append(Path.home() / ".local" / "bin" / "blood")
    candidates.append(Path.home() / ".local" / "bin" / "blood.exe")

    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def test_hygiene_fast_blood_files_exist_and_obey_safety_invariants() -> None:
    assert HYGIENE_FAST_BLOOD.is_file(), f"Missing {HYGIENE_FAST_BLOOD}"
    assert HYGIENE_FAST_TESTS_BLOOD.is_file(), f"Missing {HYGIENE_FAST_TESTS_BLOOD}"

    src = HYGIENE_FAST_BLOOD.read_text(encoding="utf-8")
    tests_src = HYGIENE_FAST_TESTS_BLOOD.read_text(encoding="utf-8")

    assert "namespace fractalpus_quality_gates" in src
    assert "pub struct HygieneFinding" in src
    assert "pub struct HygieneReport" in src
    assert "pub fn scan_diff_content(" in src
    assert "pub fn scan_diff_batch_json(" in src

    for label, text in (("hygiene_fast.blood", src), ("hygiene_fast_tests.blood", tests_src)):
        assert "std.Unsafe" not in text, f"Forbidden std.Unsafe in {label}"
        assert "std.crypto" not in text, f"Forbidden std.crypto in {label}"
        # Ensure no hardcoded real local user paths (e.g. C:\Users\<real_user>\)
        assert not re.search(r"C:[\\/]Users[\\/](?!<user>|example|runner|ubuntu|runneradmin)[A-Za-z0-9_.-]+", text), (
            f"Hardcoded local user path found in {label}"
        )


def test_hygiene_fast_blood_native_suite_and_sub10ms_kernel() -> None:
    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        pytest.skip("blood binary not installed in this environment")

    with tempfile.TemporaryDirectory(prefix="blood_hygiene_fast_iso_") as tmp_db:
        try:
            proc = subprocess.run(
                [
                    str(blood_bin),
                    "--db",
                    tmp_db,
                    "test",
                    "-k",
                    "hygiene_fast",
                ],
                cwd=str(QUALITY_GATES_DIR),
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            assert proc.returncode == 0, (
                f"blood test failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
            combined = proc.stdout + "\n" + proc.stderr
            assert "failed=0" in combined and "refused=0" in combined
            assert "passed=" in combined and "passed=0" not in combined

            # Verify kernel latency test passed (hygiene_fast batch latency under 10ms)
            t0 = time.perf_counter()
            bench_proc = subprocess.run(
                [
                    str(blood_bin),
                    "--db",
                    tmp_db,
                    "test",
                    "-k",
                    "hygiene_fast batch latency under 10ms",
                ],
                cwd=str(QUALITY_GATES_DIR),
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            _ = time.perf_counter() - t0
            assert bench_proc.returncode == 0, (
                f"blood latency test failed (rc={bench_proc.returncode}):\n"
                f"STDOUT:\n{bench_proc.stdout}\nSTDERR:\n{bench_proc.stderr}"
            )
        finally:
            try:
                subprocess.run(
                    [str(blood_bin), "--db", tmp_db, "cache", "prune"],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
            except (subprocess.TimeoutExpired, OSError):
                pass
