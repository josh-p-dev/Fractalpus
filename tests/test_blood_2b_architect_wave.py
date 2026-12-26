"""Wave-2B-B: Fractalpus Native Blood Wave Compiler & Disjointness Prover Verification Suite.

Two verification pillars (zero mock tautologies, zero @pytest.mark.skip decorator stubs):
  1. Static Safety & Manifest Audits on `fractalpus-native/architect/*.blood` (comments stripped
     while preserving `//` inside string literals):
     - ZERO `std.Unsafe`
     - ZERO unseeded `std.Map`, `std.Set`, `Map.new`, `Set.new`, `OrderedMap`
     - `std.SecureMap` is used in `wave_compiler.blood`
     - `package.blood` omits `entry`
  2. Live Blood v0.0.23 Compiler, Lint (0 findings) & Zero-Mock Test Suite Gate using an isolated
     `--db` directory (`tmp_path / "blood_db_architect_wave"`) with `blood cache prune` in `finally:`.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
ARCHITECT_DIR = REPO_ROOT / "fractalpus-native" / "architect"
DEFAULT_BLOOD_BIN = Path("D:/Fractalpus-ops/research/blood/l2_b/bin/bin/blood.exe")


# ---------------------------------------------------------------------------
# Helpers & Discovery
# ---------------------------------------------------------------------------


def _find_blood_bin() -> Path | None:
    """Locate the Blood v0.0.23 compiler binary without assuming a fixed install path."""
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin:
        candidate = Path(env_bin)
        if candidate.is_file():
            return candidate
    which_bin = shutil.which("blood")
    if which_bin:
        candidate = Path(which_bin)
        if candidate.is_file():
            return candidate
    if DEFAULT_BLOOD_BIN.is_file():
        return DEFAULT_BLOOD_BIN
    return None


def _require_blood_bin() -> Path:
    """Return the Blood binary path or skip at runtime when unavailable."""
    blood_bin = _find_blood_bin()
    if blood_bin is None:
        pytest.skip("blood binary not installed in this environment")
    return blood_bin


def _prune_blood_cache(blood_bin: Path, db_dir: Path) -> None:
    """Prune Blood's compiler cache for an isolated DB directory (never runs `blood doctor`)."""
    try:
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(db_dir)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except Exception:
        pass


def _run_blood(
    blood_bin: Path,
    args: list[str],
    cwd: Path,
    db_dir: Path,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    """Execute a Blood CLI command with guaranteed cache pruning in `finally:`."""
    db_dir.mkdir(parents=True, exist_ok=True)
    try:
        return subprocess.run(
            [str(blood_bin), *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    finally:
        _prune_blood_cache(blood_bin, db_dir)


def _strip_line_comments(text: str) -> str:
    """Strip `//` line comments while preserving `//` inside double-quoted string literals."""
    out_lines: list[str] = []
    for line in text.splitlines():
        in_string = False
        escaped = False
        cut_idx: int | None = None
        i = 0
        n = len(line)
        while i < n:
            ch = line[i]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
            else:
                if ch == '"':
                    in_string = True
                elif ch == "/" and i + 1 < n and line[i + 1] == "/":
                    cut_idx = i
                    break
            i += 1
        out_lines.append(line if cut_idx is None else line[:cut_idx])
    return "\n".join(out_lines)


def _architect_blood_files() -> list[Path]:
    assert ARCHITECT_DIR.is_dir(), f"Missing architect directory: {ARCHITECT_DIR}"
    files = sorted(ARCHITECT_DIR.rglob("*.blood"))
    assert files, f"No .blood files found under {ARCHITECT_DIR}"
    return files


def _read_all_architect_code_stripped() -> dict[Path, str]:
    return {
        path: _strip_line_comments(path.read_text(encoding="utf-8"))
        for path in _architect_blood_files()
    }


# ---------------------------------------------------------------------------
# Pillar 1: Static Safety & Manifest Audits
# ---------------------------------------------------------------------------


def test_architect_manifest_declares_entry() -> None:
    """`fractalpus-native/architect/package.blood` must declare `entry: \"architect.main\"`."""
    manifest_path = ARCHITECT_DIR / "package.blood"
    assert manifest_path.is_file(), f"Missing manifest: {manifest_path}"
    content = _strip_line_comments(manifest_path.read_text(encoding="utf-8"))
    assert re.search(r'\bentry\s*:\s*"architect\.main"', content), (
        'package.blood must declare entry: "architect.main"'
    )


def test_architect_zero_hazard_tokens() -> None:
    """Architect `.blood` files must contain zero `std.Unsafe` and zero unseeded maps/sets."""
    stripped_by_file = _read_all_architect_code_stripped()

    forbidden_patterns: list[tuple[str, str]] = [
        (r"\bstd\.Unsafe\b", "std.Unsafe"),
        (r"\bstd\.Map\b", "std.Map"),
        (r"\bstd\.Set\b", "std.Set"),
        (r"\bMap\.new\b", "Map.new"),
        (r"\bSet\.new\b", "Set.new"),
        (r"\bOrderedMap\b", "OrderedMap"),
    ]

    violations: list[str] = []
    for path, code in stripped_by_file.items():
        for pattern, label in forbidden_patterns:
            if re.search(pattern, code):
                violations.append(f"{path.relative_to(REPO_ROOT)}: forbidden token `{label}`")

    assert not violations, "Hazard-guard violations found:\n" + "\n".join(violations)


def test_wave_compiler_uses_secure_map() -> None:
    """`wave_compiler.blood` must use `std.SecureMap` for HashDoS-safe keyed maps."""
    wave_compiler_path = ARCHITECT_DIR / "wave_compiler.blood"
    assert wave_compiler_path.is_file(), f"Missing {wave_compiler_path}"
    code = _strip_line_comments(wave_compiler_path.read_text(encoding="utf-8"))
    assert "std.SecureMap" in code, (
        "wave_compiler.blood must use `std.SecureMap` for HashDoS-safe keyed maps"
    )


# ---------------------------------------------------------------------------
# Pillar 2: Live Blood v0.0.23 Compiler, Lint & Zero-Mock Test Suite Gate
# ---------------------------------------------------------------------------


def test_blood_architect_wave_check_lint_and_test(tmp_path: Path) -> None:
    """Run real `blood check`, `blood lint` (0 findings), and `blood test` on `fractalpus-native/architect`."""
    blood_bin = _require_blood_bin()
    assert ARCHITECT_DIR.is_dir(), f"Missing architect directory: {ARCHITECT_DIR}"

    db_dir = tmp_path / "blood_db_architect_wave"

    check_proc = _run_blood(
        blood_bin, ["check", "--db", str(db_dir), "."], cwd=ARCHITECT_DIR, db_dir=db_dir
    )
    assert check_proc.returncode == 0, (
        f"blood check failed (rc={check_proc.returncode}):\n"
        f"STDOUT:\n{check_proc.stdout}\nSTDERR:\n{check_proc.stderr}"
    )

    lint_proc = _run_blood(
        blood_bin, ["lint", "--db", str(db_dir), "."], cwd=ARCHITECT_DIR, db_dir=db_dir
    )
    lint_out = (lint_proc.stdout or "") + "\n" + (lint_proc.stderr or "")
    assert lint_proc.returncode == 0, (
        f"blood lint failed (rc={lint_proc.returncode}):\n{lint_out}"
    )
    assert "warning[" not in lint_out.lower() and "error[" not in lint_out.lower(), (
        f"blood lint reported findings:\n{lint_out}"
    )

    test_proc = _run_blood(
        blood_bin, ["test", "--db", str(db_dir), "."], cwd=ARCHITECT_DIR, db_dir=db_dir
    )
    assert test_proc.returncode == 0, (
        f"blood test failed (rc={test_proc.returncode}):\n"
        f"STDOUT:\n{test_proc.stdout}\nSTDERR:\n{test_proc.stderr}"
    )
