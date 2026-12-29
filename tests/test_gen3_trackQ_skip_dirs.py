"""Parity and native verification tests for `fractalpus-native/architect/skip_dirs.blood`."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from fractalpus.architect.ast_conflict_cones import _EFFECTIVE_SKIP_DIRS

REPO_ROOT = Path(__file__).resolve().parents[1]
ARCHITECT_DIR = REPO_ROOT / "fractalpus-native" / "architect"
SKIP_DIRS_BLOOD = ARCHITECT_DIR / "skip_dirs.blood"


def _discover_blood_bin() -> Path | None:
    """Locate the Blood compiler binary across env, PATH, and standard install dirs."""
    candidates: list[Path] = []
    env_bin = os.environ.get("BLOOD_BIN", "").strip()
    if env_bin:
        candidates.append(Path(env_bin))
    which_bin = shutil.which("blood")
    if which_bin:
        candidates.append(Path(which_bin))
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        candidates.append(Path(local_app_data) / "Programs" / "Blood" / "bin" / "blood.exe")
    candidates.append(Path.home() / ".local" / "bin" / "blood")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def test_skip_dirs_blood_exists_and_safety_hygiene() -> None:
    assert SKIP_DIRS_BLOOD.is_file(), f"Missing {SKIP_DIRS_BLOOD}"
    src = SKIP_DIRS_BLOOD.read_text(encoding="utf-8")
    assert "namespace architect" in src
    # Strip comments before checking forbidden stdlib imports.
    code_lines = [line for line in src.splitlines() if not line.lstrip().startswith("//")]
    code_only = "\n".join(code_lines)
    assert "std.Unsafe" not in code_only
    assert "std.crypto" not in code_only
    for symbol in (
        "pub fn is_canonical_skip_dir",
        "pub fn should_skip_rel_path",
        "pub struct FilterBatchResult",
        "pub fn filter_paths_batch",
        "pub fn filter_paths_json",
    ):
        assert symbol in code_only, f"Missing public symbol: {symbol}"


def test_skip_dirs_blood_parity_with_ast_conflict_cones() -> None:
    src = SKIP_DIRS_BLOOD.read_text(encoding="utf-8")
    quoted_literals = set(re.findall(r'"([^"]+)"', src))
    missing = sorted(d for d in _EFFECTIVE_SKIP_DIRS if d not in quoted_literals)
    assert not missing, f"skip_dirs.blood missing canonical skip dirs from ast_conflict_cones: {missing}"


def test_skip_dirs_blood_native_tests_pass() -> None:
    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        return

    with tempfile.TemporaryDirectory(prefix="blood_skip_dirs_db_") as tmp_db:
        try:
            proc = subprocess.run(
                [str(blood_bin), "test", "--db", tmp_db, "-k", "skip_dirs"],
                cwd=str(ARCHITECT_DIR),
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            assert proc.returncode == 0, (
                f"blood test failed (rc={proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        finally:
            try:
                subprocess.run(
                    [str(blood_bin), "--db", tmp_db, "cache", "prune"],
                    cwd=str(ARCHITECT_DIR),
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
            except (subprocess.TimeoutExpired, OSError):
                pass
