"""Parity tests for Pure-Blood S0 `world_ring_shm` substrate (#6987)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_DIR = REPO_ROOT / "fractalpus-native" / "world_ring_shm"
TOOLCHAIN_DIR = REPO_ROOT / "fractalpus-native" / "toolchain"


def _find_blood_exe() -> str | None:
    which_blood = shutil.which("blood")
    if which_blood and os.path.isfile(which_blood):
        return which_blood
    if str(TOOLCHAIN_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLCHAIN_DIR))
    import blood_locator  # type: ignore[import-not-found]

    finder = getattr(blood_locator, "locate_blood", None)
    if callable(finder):
        candidate = str(finder() or "").strip()
        if candidate and os.path.isfile(candidate):
            return candidate
    res = subprocess.run(
        [sys.executable, str(TOOLCHAIN_DIR / "blood_locator.py")],
        capture_output=True,
        text=True,
        check=False,
    )
    for line in res.stdout.splitlines():
        if line.startswith("blood="):
            candidate = line.split("=", 1)[1].strip()
            if candidate and os.path.isfile(candidate):
                return candidate
    return None


def _run_blood_cli(blood_exe: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [blood_exe, "run", "--", *args],
        cwd=str(PKG_DIR),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def test_world_ring_shm_files_exist_and_no_invented_caps() -> None:
    for fname in ("package.blood", "main.blood", "ring_shm.blood", "ring_shm_tests.blood"):
        assert (PKG_DIR / fname).is_file(), f"Missing {fname}"
    src = (PKG_DIR / "ring_shm.blood").read_text(encoding="utf-8")
    for banned in ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS", "clamp_concurrency"):
        assert banned not in src, f"Banned cap token found: {banned}"
    assert "canon_law_1_perception_only_violation" in src
    assert "fn ring_reader_poll(" in src
    assert "fn ring_push_if_changed(" in src


def test_world_ring_shm_blood_self_test_and_epoch_verify() -> None:
    blood_exe = _find_blood_exe()
    if not blood_exe or not os.path.isfile(blood_exe):
        pytest.skip("blood binary not available in this environment")

    st = _run_blood_cli(blood_exe, "self-test")
    assert st.returncode == 0, f"self-test failed: {st.stderr}\n{st.stdout}"
    st_data = json.loads(st.stdout.strip().splitlines()[-1])
    assert st_data["ok"] is True
    assert st_data["backend"] == "blood_native"

    ok_ep = _run_blood_cli(blood_exe, "verify-epoch", "16", "1,2,3,4")
    assert ok_ep.returncode == 0, f"verify-epoch ok failed: {ok_ep.stderr}"
    ok_data = json.loads(ok_ep.stdout.strip().splitlines()[-1])
    assert ok_data["monotonic"] is True
    assert ok_data["wrap_overwrite"] is False

    wrap_ep = _run_blood_cli(blood_exe, "verify-epoch", "16", "1,10,17")
    assert wrap_ep.returncode == 1, f"verify-epoch wrap expected 1, got {wrap_ep.returncode}"
    wrap_data = json.loads(wrap_ep.stdout.strip().splitlines()[-1])
    assert wrap_data["wrap_overwrite"] is True

    bad_ep = _run_blood_cli(blood_exe, "verify-epoch", "16", "10,12,12,15")
    assert bad_ep.returncode == 1
    bad_data = json.loads(bad_ep.stdout.strip().splitlines()[-1])
    assert bad_data["monotonic"] is False
    assert bad_data["out_of_order_index"] == 2
