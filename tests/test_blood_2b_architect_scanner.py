"""Wave-2B Lane L2a: Fractalpus Native Blood Architect Contention Scanner Tests.

Two verification pillars (zero mock tautologies, zero @pytest.mark.skip decorator stubs):
  1. Static safety audit of `fractalpus-native/architect/scanner.blood` (zero `std.Unsafe`,
     zero unseeded `std.Map`/`std.Set`/`OrderedMap` or bare `Map.new`/`Set.new`,
     mandatory `std.SecureMap`).
  2. Live Blood compiler gate: `blood check`, `blood lint` (0 findings), and `blood test`
     with an isolated `tmp_path` `--db` directory and guaranteed cache pruning.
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
SCANNER_PATH = ARCHITECT_DIR / "scanner.blood"
DEFAULT_BLOOD_BIN = Path("D:/Fractalpus-ops/research/blood/l2_b/bin/bin/blood.exe")


def _find_blood_bin() -> Path | None:
    """Locate the Blood compiler binary without assuming a fixed install path."""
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


def test_architect_manifest_exists() -> None:
    """`fractalpus-native/architect/package.blood` must declare `architect`."""
    manifest_path = ARCHITECT_DIR / "package.blood"
    assert manifest_path.is_file(), f"Missing manifest: {manifest_path}"
    content = _strip_line_comments(manifest_path.read_text(encoding="utf-8"))
    assert re.search(r'name\s*:\s*"architect"', content), (
        'package.blood must declare name: "architect"'
    )


def test_architect_scanner_static_safety() -> None:
    """`scanner.blood` must have zero unsafe/unseeded-map tokens and must use `std.SecureMap`."""
    assert SCANNER_PATH.is_file(), f"Missing scanner source: {SCANNER_PATH}"
    code = _strip_line_comments(SCANNER_PATH.read_text(encoding="utf-8"))

    forbidden_patterns: list[tuple[str, str]] = [
        (r"\bstd\.Unsafe\b", "std.Unsafe"),
        (r"\bstd\.Map\b", "std.Map"),
        (r"\bstd\.Set\b", "std.Set"),
        (r"\bstd\.OrderedMap\b", "std.OrderedMap"),
        (r"\bOrderedMap\.new\b", "OrderedMap.new"),
        (r"\bMap\.new\b", "Map.new"),
        (r"\bSet\.new\b", "Set.new"),
    ]

    violations: list[str] = []
    for pattern, label in forbidden_patterns:
        if re.search(pattern, code):
            violations.append(f"{SCANNER_PATH.relative_to(REPO_ROOT)}: forbidden token `{label}`")

    assert not violations, "Static safety violations in scanner.blood:\n" + "\n".join(violations)
    assert "std.SecureMap" in code, (
        "scanner.blood must use `std.SecureMap` for HashDoS-safe keyed maps"
    )


def test_blood_architect_check_lint_and_test(tmp_path: Path) -> None:
    """Run real `blood check`, `blood lint` (0 findings), and `blood test` on `fractalpus-native/architect`."""
    blood_bin = _require_blood_bin()
    assert ARCHITECT_DIR.is_dir(), f"Missing architect directory: {ARCHITECT_DIR}"

    db_dir = tmp_path / "blood_db_architect"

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
