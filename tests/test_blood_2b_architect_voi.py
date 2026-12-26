"""Blood 2B-C: Fractalpus Blood Architect VoI Allocator Verification Suite.

Real integration and static-safety verification tests (zero mocks, zero
`@pytest.mark.skip` decorator stubs — runtime `pytest.skip(...)` is used ONLY
when the `blood` compiler binary is unavailable):
  1. Manifest check: `fractalpus-native/architect/package.blood` declares `name: "architect"`.
  2. Static safety audit (with `//` line comments stripped): zero `std.Unsafe` / `unsafe`
     and zero unseeded maps/sets; `std.SecureMap` is used in `voi_allocator.blood`.
  3. Required public symbols check in `voi_allocator.blood`.
  4. Live Blood compiler gate: `check`, `lint` (0 findings), and `test` with
     an isolated `--db` directory and guaranteed `cache prune` in `finally:`.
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
PACKAGE_MANIFEST = ARCHITECT_DIR / "package.blood"
VOI_ALLOCATOR = ARCHITECT_DIR / "voi_allocator.blood"
VOI_ALLOCATOR_TESTS = ARCHITECT_DIR / "voi_allocator_tests.blood"
DEFAULT_BLOOD_BIN = Path("D:/Fractalpus-ops/research/blood/l2_b/bin/bin/blood.exe")

REQUIRED_PUBLIC_TYPES: tuple[str, ...] = (
    "VoiTarget",
    "VoiRankedTarget",
    "VoiAllocationDecision",
    "VoiConfig",
)

REQUIRED_PUBLIC_FUNCTIONS: tuple[str, ...] = (
    "voi_shannon_entropy",
    "voi_expected_information_gain",
    "voi_evsi",
    "voi_select_batch",
    "voi_update_posterior",
    "voi_decision_to_json",
)


# ---------------------------------------------------------------------------
# Helpers & Discovery
# ---------------------------------------------------------------------------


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
    """Prune Blood's compiler cache for an isolated DB directory."""
    try:
        subprocess.run(
            [str(blood_bin), "--db", str(db_dir), "cache", "prune"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except Exception:
        pass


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


def _read_stripped(path: Path) -> str:
    assert path.is_file(), f"Missing Blood file: {path}"
    return _strip_line_comments(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Pillar 1: Package Manifest Check
# ---------------------------------------------------------------------------


def test_architect_package_manifest() -> None:
    """`fractalpus-native/architect/package.blood` must exist and declare `name: \"architect\"`."""
    assert PACKAGE_MANIFEST.is_file(), f"Missing manifest: {PACKAGE_MANIFEST}"
    content = _read_stripped(PACKAGE_MANIFEST)
    assert re.search(r'name\s*:\s*"architect"', content), (
        'package.blood must declare name: "architect"'
    )


# ---------------------------------------------------------------------------
# Pillar 2: Static Safety & Hazard-Guard Audits
# ---------------------------------------------------------------------------


def test_architect_voi_static_safety() -> None:
    """Zero unsafe tokens and zero unseeded maps/sets; `std.SecureMap` used in allocator."""
    allocator_code = _read_stripped(VOI_ALLOCATOR)
    tests_code = _read_stripped(VOI_ALLOCATOR_TESTS)

    forbidden_unsafe: list[tuple[str, str]] = [
        (r"\bstd\.Unsafe\b", "std.Unsafe"),
        (r"\bunsafe\b", "unsafe"),
    ]
    forbidden_unseeded: list[tuple[str, str]] = [
        (r"\bstd\.Map\b", "std.Map"),
        (r"\bstd\.Set\b", "std.Set"),
        (r"\bMap\.new\b", "Map.new"),
        (r"\bSet\.new\b", "Set.new"),
        (r"\bOrderedMap\b", "OrderedMap"),
    ]

    violations: list[str] = []
    for path, code in ((VOI_ALLOCATOR, allocator_code), (VOI_ALLOCATOR_TESTS, tests_code)):
        rel = path.relative_to(REPO_ROOT)
        for pattern, label in forbidden_unsafe + forbidden_unseeded:
            if re.search(pattern, code):
                violations.append(f"{rel}: forbidden token `{label}`")

    assert not violations, "Static safety violations found:\n" + "\n".join(violations)
    assert "std.SecureMap" in allocator_code, (
        "voi_allocator.blood must use `std.SecureMap` for HashDoS-safe keyed maps"
    )


# ---------------------------------------------------------------------------
# Pillar 3: Required Public Symbols Check
# ---------------------------------------------------------------------------


def test_architect_voi_required_public_symbols() -> None:
    """Verify `namespace architect` and all required public structs and functions exist."""
    allocator_code = _read_stripped(VOI_ALLOCATOR)

    assert re.search(r"\bnamespace\s+architect\b", allocator_code), (
        "voi_allocator.blood must declare `namespace architect`"
    )

    missing_types = [
        sym
        for sym in REQUIRED_PUBLIC_TYPES
        if not re.search(rf"\bpub\s+(?:linear\s+)?(?:struct|enum|type)\s+{re.escape(sym)}\b", allocator_code)
    ]
    assert not missing_types, f"Missing required public types in voi_allocator.blood: {missing_types}"

    missing_fns = [
        sym
        for sym in REQUIRED_PUBLIC_FUNCTIONS
        if not re.search(rf"\bpub\s+fn\s+{re.escape(sym)}\b", allocator_code)
    ]
    assert not missing_fns, f"Missing required public functions in voi_allocator.blood: {missing_fns}"


# ---------------------------------------------------------------------------
# Pillar 4: Live Blood Compiler, Lint & Zero-Mock Test Suite Gate
# ---------------------------------------------------------------------------


def test_blood_architect_voi_check_lint_and_test(tmp_path: Path) -> None:
    """Run real `blood check`, `blood lint` (0 findings), and `blood test` on `fractalpus-native/architect`."""
    blood_bin = _require_blood_bin()
    assert ARCHITECT_DIR.is_dir(), f"Missing architect directory: {ARCHITECT_DIR}"

    db_dir = tmp_path / "blood_db_architect_voi"
    db_dir.mkdir(parents=True, exist_ok=True)
    try:
        check_proc = subprocess.run(
            [str(blood_bin), "--db", str(db_dir), "check"],
            cwd=str(ARCHITECT_DIR),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert check_proc.returncode == 0, (
            f"blood check failed (rc={check_proc.returncode}):\n"
            f"STDOUT:\n{check_proc.stdout}\nSTDERR:\n{check_proc.stderr}"
        )

        lint_proc = subprocess.run(
            [str(blood_bin), "--db", str(db_dir), "lint"],
            cwd=str(ARCHITECT_DIR),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        lint_out = (lint_proc.stdout or "") + "\n" + (lint_proc.stderr or "")
        assert lint_proc.returncode == 0, (
            f"blood lint failed (rc={lint_proc.returncode}):\n{lint_out}"
        )
        assert "warning[" not in lint_out.lower() and "error[" not in lint_out.lower(), (
            f"blood lint reported findings:\n{lint_out}"
        )

        test_proc = subprocess.run(
            [str(blood_bin), "--db", str(db_dir), "test"],
            cwd=str(ARCHITECT_DIR),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert test_proc.returncode == 0, (
            f"blood test failed (rc={test_proc.returncode}):\n"
            f"STDOUT:\n{test_proc.stdout}\nSTDERR:\n{test_proc.stderr}"
        )
    finally:
        _prune_blood_cache(blood_bin, db_dir)
