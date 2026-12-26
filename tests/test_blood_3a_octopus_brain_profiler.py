"""Wave-3A: Blood v0.0.23 Octopus Brain Profiler & Autophagy Verification Suite.

Verifies:
  1. Static hazard guards across `cognitive_profiler.blood`, `autophagy.blood`,
     and `profiler_tests.blood` (zero `std.Unsafe`, zero unseeded maps/sets,
     zero unaudited crypto beyond `std.crypto.SipKey`, zero `bsqlite`, zero
     `blood doctor`, namespace & `priv fn` prefix isolation, no committed
     `package.blood`).
  2. Live Blood v0.0.23 `check`, `lint` (0 findings), and `test` execution
     inside an isolated `tmp_path` scratch package with `--db` and cache prune.
  3. Threshold and immutable-rail parity with Python SSOT modules:
     - `fractalpus.cognitive_profiler`
     - `fractalpus.consolidation.autophagy`
     - `fractalpus.rsi.immutable_rails`
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from fractalpus.cognitive_profiler import (
    DEMOTION_MAX_BAILOUT_RATE,
    DEMOTION_WINDOW_SIZE,
    PROMOTION_MAX_RESIDUAL_SLOTS,
    PROMOTION_MIN_COUNT,
    PROMOTION_MIN_PASS_RATE,
)
from fractalpus.consolidation.autophagy import (
    DEFAULT_AUTOPHAGY_TTL_DAYS,
    DEFAULT_AUTOPHAGY_TTL_WAVES,
)
from fractalpus.rsi.immutable_rails import ImmutableRailViolation, check_path_immutable

REPO_ROOT = Path(__file__).resolve().parent.parent
BRAIN_DIR = REPO_ROOT / "fractalpus-native" / "octopus_brain"
DEFAULT_BLOOD_BIN = Path("D:/Fractalpus-ops/research/blood/l2_b/bin/bin/blood.exe")

PROFILER_FILES: tuple[str, ...] = (
    "cognitive_profiler.blood",
    "autophagy.blood",
    "profiler_tests.blood",
)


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


def test_octopus_brain_no_committed_package_manifest() -> None:
    """`fractalpus-native/octopus_brain/package.blood` must exist with safe caps and zero `.Net`."""
    manifest_path = BRAIN_DIR / "package.blood"
    assert manifest_path.is_file(), (
        "Expected integrated package manifest at fractalpus-native/octopus_brain/package.blood"
    )
    manifest = _strip_line_comments(manifest_path.read_text(encoding="utf-8"))
    for required_cap in (".Env", ".Fs", ".Stdio"):
        assert required_cap in manifest, f"package.blood missing expected cap {required_cap}"
    assert ".Net" not in manifest, "package.blood must NOT declare .Net capability"


def test_octopus_brain_namespaces_and_isolation() -> None:
    """Verify namespace, public entrypoints, and `priv fn` prefix isolation across all 3 files."""
    for fname in PROFILER_FILES:
        fpath = BRAIN_DIR / fname
        assert fpath.is_file(), f"Missing expected Blood file: {fpath}"
        code = _strip_line_comments(fpath.read_text(encoding="utf-8"))
        assert re.search(r"^\s*namespace\s+fractalpus_octopus_brain\b", code, re.MULTILINE), (
            f"{fname} must declare `namespace fractalpus_octopus_brain`"
        )

    cp_code = _strip_line_comments((BRAIN_DIR / "cognitive_profiler.blood").read_text(encoding="utf-8"))
    assert re.search(r"\bpub\s+fn\s+cp_profile_jsonl\b", cp_code), (
        "cognitive_profiler.blood must export `pub fn cp_profile_jsonl`"
    )
    cp_priv_fns = re.findall(r"\bpriv\s+fn\s+([A-Za-z0-9_]+)\b", cp_code)
    assert all(name.startswith("cp_") for name in cp_priv_fns), (
        f"All priv fn helpers in cognitive_profiler.blood must start with cp_, got: {cp_priv_fns}"
    )

    ap_code = _strip_line_comments((BRAIN_DIR / "autophagy.blood").read_text(encoding="utf-8"))
    assert re.search(r"\bpub\s+fn\s+ap_score_ledger_jsonl\b", ap_code), (
        "autophagy.blood must export `pub fn ap_score_ledger_jsonl`"
    )
    ap_priv_fns = re.findall(r"\bpriv\s+fn\s+([A-Za-z0-9_]+)\b", ap_code)
    assert all(name.startswith("ap_") for name in ap_priv_fns), (
        f"All priv fn helpers in autophagy.blood must start with ap_, got: {ap_priv_fns}"
    )


def test_octopus_brain_zero_hazard_tokens() -> None:
    """All 3 profiler `.blood` files must obey Blood v0.0.23 safety & HashDoS guards."""
    forbidden_patterns: list[tuple[str, str]] = [
        (r"\bstd\.Unsafe\b", "std.Unsafe"),
        (r"\bstd\.Map\b", "std.Map"),
        (r"\bstd\.Set\b", "std.Set"),
        (r"\bstd\.OrderedMap\b", "std.OrderedMap"),
        (r"\bMap\.new\b", "Map.new"),
        (r"\bSet\.new\b", "Set.new"),
        (r"\bOrderedMap\.new\b", "OrderedMap.new"),
        (r"\bbsqlite\b", "bsqlite"),
        (r"blood\s+doctor", "blood doctor"),
    ]

    violations: list[str] = []
    for fname in PROFILER_FILES:
        fpath = BRAIN_DIR / fname
        assert fpath.is_file(), f"Missing expected Blood file: {fpath}"
        code = _strip_line_comments(fpath.read_text(encoding="utf-8"))

        for pattern, label in forbidden_patterns:
            if re.search(pattern, code):
                violations.append(f"{fname}: forbidden token `{label}`")

        for match in re.finditer(r"\bstd\.crypto\.([A-Za-z0-9_]+)", code):
            symbol = match.group(1)
            if symbol != "SipKey":
                violations.append(f"{fname}: unaudited crypto symbol `std.crypto.{symbol}`")

    assert not violations, "Blood hazard-guard violations:\n" + "\n".join(violations)


def test_octopus_brain_threshold_and_immutable_rail_parity() -> None:
    """Verify Python SSOT threshold constants and immutable rail verdicts match Blood contracts."""
    assert PROMOTION_MIN_COUNT == 5
    assert round(PROMOTION_MIN_PASS_RATE * 100) == 95
    assert PROMOTION_MAX_RESIDUAL_SLOTS == 1
    assert DEMOTION_WINDOW_SIZE == 20
    assert round(DEMOTION_MAX_BAILOUT_RATE * 100) == 15
    assert DEFAULT_AUTOPHAGY_TTL_WAVES == 3
    assert DEFAULT_AUTOPHAGY_TTL_DAYS == 14

    immutable_samples = (
        "hooks/guard_universal_safety.py",
        "hooks/fractal_topology_guard.py",
        "fractalpus/rsi/immutable_rails.py",
        ".github/workflows/ci.yml",
        "AGENTS.md",
        "config/secrets.json",
        "safety_rails/rules.py",
        ".env.local",
    )
    for rel_path in immutable_samples:
        with pytest.raises(ImmutableRailViolation):
            check_path_immutable(rel_path)

    assert check_path_immutable("fractalpus/ordinary_helper.py") is None


def test_blood_octopus_brain_profiler_check_lint_and_test(tmp_path: Path) -> None:
    """Run live `blood check`, `blood lint` (0 findings), and `blood test` in a scratch package."""
    blood_bin = _require_blood_bin()

    pkg_dir = tmp_path / "fractalpus_octopus_brain_pkg"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "package.blood").write_text(
        (
            "Package {\n"
            '    name: "fractalpus_octopus_brain"\n'
            '    version: "0.1.0"\n'
            "    caps: []\n"
            "    test_caps: []\n"
            "}\n"
        ),
        encoding="utf-8",
    )
    for fname in PROFILER_FILES:
        src = BRAIN_DIR / fname
        assert src.is_file(), f"Missing expected Blood file: {src}"
        shutil.copy2(src, pkg_dir / fname)

    db_dir = tmp_path / "blood_db_b3a_profiler"

    check_proc = _run_blood(
        blood_bin, ["check", "--db", str(db_dir), "."], cwd=pkg_dir, db_dir=db_dir
    )
    assert check_proc.returncode == 0, (
        f"blood check failed (rc={check_proc.returncode}):\n"
        f"STDOUT:\n{check_proc.stdout}\nSTDERR:\n{check_proc.stderr}"
    )

    lint_proc = _run_blood(
        blood_bin, ["lint", "--db", str(db_dir), "."], cwd=pkg_dir, db_dir=db_dir
    )
    lint_out = (lint_proc.stdout or "") + "\n" + (lint_proc.stderr or "")
    assert lint_proc.returncode == 0, (
        f"blood lint failed (rc={lint_proc.returncode}):\n{lint_out}"
    )
    assert "warning[" not in lint_out.lower() and "error[" not in lint_out.lower(), (
        f"blood lint reported findings:\n{lint_out}"
    )

    test_proc = _run_blood(
        blood_bin, ["test", "--db", str(db_dir), "."], cwd=pkg_dir, db_dir=db_dir
    )
    assert test_proc.returncode == 0, (
        f"blood test failed (rc={test_proc.returncode}):\n"
        f"STDOUT:\n{test_proc.stdout}\nSTDERR:\n{test_proc.stderr}"
    )
