"""Wave-2B Integration: Live Blood `fractalpus-architect` Release Benchmark & CLI Parity Suite.

Verifies the real compiled native Blood binary (`fractalpus-architect`) against the Python
`fractalpus.architect.contention_radar.scan_contention` implementation with ZERO mocks:
  1. Static hazard guard across ALL `fractalpus-native/architect/*.blood`:
     - ZERO `std.Unsafe`
     - ZERO unseeded `std.Map` / `std.Set` / `std.OrderedMap` / `Map.new` / `Set.new`
     - `std.SecureMap` present
  2. Real release build (`blood build --release`) into a temporary directory using an
     isolated temp `--db` (runtime `pytest.skip(...)` ONLY if `blood` binary is absent).
  3. Live head-to-head benchmark of `fractalpus-architect scan <repo_root> --json` vs
     Python `scan_contention(<repo_root>)`: schema parity + native speedup assertion.
  4. Live CLI smoke tests for:
     - `fractalpus-architect wave-compile <repo_root> --json`
     - `fractalpus-architect voi-plan <repo_root> --json --budget-tokens 20000`
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from fractalpus.architect.contention_radar import scan_contention

REPO_ROOT = Path(__file__).resolve().parent.parent
ARCHITECT_DIR = REPO_ROOT / "fractalpus-native" / "architect"
DEFAULT_BLOOD_BIN = Path("D:/Fractalpus-ops/research/blood/l2_b/bin/bin/blood.exe")
VALID_BANDS = {"high", "moderate", "contended"}


# ---------------------------------------------------------------------------
# Helpers & Blood Compiler Discovery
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
    """Prune Blood's compiler cache for an isolated DB directory (never runs `blood doctor`)."""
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


def _assert_scan_schema_common(data: dict, label: str) -> None:
    """Assert shared schema contract for both Blood and Python contention scan reports."""
    assert "schema_version" in data and data["schema_version"], (
        f"{label}: missing or empty schema_version"
    )
    assert isinstance(data.get("files_scanned"), int) and data["files_scanned"] > 0, (
        f"{label}: files_scanned must be > 0, got {data.get('files_scanned')!r}"
    )
    score = data.get("swarm_parallelism_score")
    assert isinstance(score, (int, float)) and 0 <= score <= 100, (
        f"{label}: swarm_parallelism_score must be in 0..100, got {score!r}"
    )
    band = data.get("parallelism_band")
    assert band in VALID_BANDS, (
        f"{label}: parallelism_band must be in {VALID_BANDS}, got {band!r}"
    )
    amdahl = data.get("amdahl_serial_fraction_est")
    assert isinstance(amdahl, (int, float)) and 0.0 <= amdahl <= 1.0, (
        f"{label}: amdahl_serial_fraction_est must be in 0..1, got {amdahl!r}"
    )
    top_locks = data.get("top_locks")
    assert isinstance(top_locks, list) and len(top_locks) > 0, (
        f"{label}: top_locks must be a non-empty list"
    )
    languages = data.get("languages")
    assert isinstance(languages, dict) and len(languages) > 0, (
        f"{label}: languages must be a non-empty dict, got {languages!r}"
    )


# ---------------------------------------------------------------------------
# Fixture: Real Release Build of `fractalpus-architect`
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def architect_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Compile the real `fractalpus-architect` release binary into a temp directory."""
    blood_bin = _require_blood_bin()
    assert ARCHITECT_DIR.is_dir(), f"Missing architect directory: {ARCHITECT_DIR}"

    work_dir = tmp_path_factory.mktemp("blood_architect_release")
    db_dir = work_dir / "blood_db"
    db_dir.mkdir(parents=True, exist_ok=True)
    exe_name = "fractalpus-architect.exe" if os.name == "nt" else "fractalpus-architect"
    out_bin = work_dir / exe_name

    try:
        build_proc = subprocess.run(
            [
                str(blood_bin),
                "--db",
                str(db_dir),
                "build",
                "--release",
                "-o",
                str(out_bin),
            ],
            cwd=str(ARCHITECT_DIR),
            capture_output=True,
            text=True,
            timeout=240,
            check=False,
        )
        assert build_proc.returncode == 0, (
            f"blood build --release failed (rc={build_proc.returncode}):\n"
            f"STDOUT:\n{build_proc.stdout}\nSTDERR:\n{build_proc.stderr}"
        )
        assert out_bin.is_file(), f"Release binary was not produced at {out_bin}"
        return out_bin
    finally:
        _prune_blood_cache(blood_bin, db_dir)


# ---------------------------------------------------------------------------
# Pillar 1: Static Hazard Guard Across ALL `fractalpus-native/architect/*.blood`
# ---------------------------------------------------------------------------


def test_architect_all_blood_files_hazard_guard() -> None:
    """All `fractalpus-native/architect/*.blood` files must be safe and use `std.SecureMap`."""
    blood_files = sorted(ARCHITECT_DIR.glob("*.blood"))
    assert blood_files, f"No .blood files found in {ARCHITECT_DIR}"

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
    saw_secure_map = False
    for path in blood_files:
        code = _strip_line_comments(path.read_text(encoding="utf-8"))
        if "std.SecureMap" in code:
            saw_secure_map = True
        for pattern, label in forbidden_patterns:
            if re.search(pattern, code):
                violations.append(f"{path.relative_to(REPO_ROOT)}: forbidden token `{label}`")

    assert not violations, "Static hazard guard violations:\n" + "\n".join(violations)
    assert saw_secure_map, (
        "fractalpus-native/architect/*.blood must use `std.SecureMap` for HashDoS-safe keyed maps"
    )


# ---------------------------------------------------------------------------
# Pillar 2: Live Head-to-Head Benchmark (Blood Native vs Python)
# ---------------------------------------------------------------------------


def test_blood_vs_python_scan_parity_and_speedup(architect_binary: Path) -> None:
    """Benchmark native `fractalpus-architect scan` vs Python `scan_contention`."""
    # Native Blood scan
    t0_blood = time.perf_counter()
    blood_proc = subprocess.run(
        [str(architect_binary), "scan", str(REPO_ROOT), "--json"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    blood_ms = (time.perf_counter() - t0_blood) * 1000.0
    assert blood_proc.returncode == 0, (
        f"fractalpus-architect scan failed (rc={blood_proc.returncode}):\n"
        f"STDOUT:\n{blood_proc.stdout}\nSTDERR:\n{blood_proc.stderr}"
    )
    blood_data = json.loads(blood_proc.stdout)

    # Python scan
    t0_py = time.perf_counter()
    py_data = scan_contention(str(REPO_ROOT), top_n=10, exclude_tests=True)
    python_ms = (time.perf_counter() - t0_py) * 1000.0

    # Schema parity checks
    _assert_scan_schema_common(blood_data, "blood")
    _assert_scan_schema_common(py_data, "python")

    blood_langs = blood_data["languages"]
    assert "python" in blood_langs, f"blood languages missing 'python': {blood_langs}"
    assert "blood" in blood_langs, f"blood languages missing 'blood': {blood_langs}"
    assert "python" in py_data["languages"], f"python languages missing 'python': {py_data['languages']}"

    speedup_x = python_ms / blood_ms if blood_ms > 0 else float("inf")
    print(
        f"\n[BENCH scan] blood_ms={blood_ms:.2f} python_ms={python_ms:.2f} "
        f"speedup_x={speedup_x:.2f}x "
        f"blood_files={blood_data['files_scanned']} py_files={py_data['files_scanned']} "
        f"blood_score={blood_data['swarm_parallelism_score']} ({blood_data['parallelism_band']}) "
        f"py_score={py_data['swarm_parallelism_score']} ({py_data['parallelism_band']}) "
        f"blood_langs={blood_langs}"
    )

    assert blood_ms < python_ms, (
        f"Expected native Blood scan ({blood_ms:.2f} ms) to be faster than Python "
        f"({python_ms:.2f} ms); speedup_x={speedup_x:.2f}x"
    )


# ---------------------------------------------------------------------------
# Pillar 3: Live `wave-compile` and `voi-plan` CLI Gates
# ---------------------------------------------------------------------------


def test_blood_wave_compile_cli(architect_binary: Path) -> None:
    """`fractalpus-architect wave-compile <repo_root> --json` must produce verified disjoint lanes."""
    proc = subprocess.run(
        [str(architect_binary), "wave-compile", str(REPO_ROOT), "--json"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, (
        f"wave-compile failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    plan = json.loads(proc.stdout)
    assert plan.get("disjoint_verified") is True, (
        f"Expected disjoint_verified == True, got {plan.get('disjoint_verified')!r}"
    )
    lane_count = plan.get("lane_count")
    assert isinstance(lane_count, int) and lane_count >= 10, (
        f"Expected lane_count >= 10, got {lane_count!r}"
    )
    splits = plan.get("stage0_strangler_splits")
    assert isinstance(splits, list) and len(splits) > 0, (
        f"Expected non-empty stage0_strangler_splits, got {splits!r}"
    )
    print(
        f"\n[CLI wave-compile] disjoint_verified={plan['disjoint_verified']} "
        f"lane_count={lane_count} stage0_strangler_splits={len(splits)}"
    )


def test_blood_voi_plan_cli(architect_binary: Path) -> None:
    """`fractalpus-architect voi-plan <repo_root> --json --budget-tokens 20000` must cut tokens > 50%."""
    budget = 20000
    proc = subprocess.run(
        [
            str(architect_binary),
            "voi-plan",
            str(REPO_ROOT),
            "--json",
            "--budget-tokens",
            str(budget),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, (
        f"voi-plan failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    decision = json.loads(proc.stdout)
    selected_tokens = decision.get("selected_tokens")
    assert isinstance(selected_tokens, int) and selected_tokens <= budget, (
        f"Expected selected_tokens <= {budget}, got {selected_tokens!r}"
    )
    reduction_pct = decision.get("token_reduction_pct")
    assert isinstance(reduction_pct, (int, float)) and reduction_pct > 50.0, (
        f"Expected token_reduction_pct > 50, got {reduction_pct!r}"
    )
    print(
        f"\n[CLI voi-plan] selected_tokens={selected_tokens} budget={budget} "
        f"token_reduction_pct={reduction_pct:.2f}%"
    )
