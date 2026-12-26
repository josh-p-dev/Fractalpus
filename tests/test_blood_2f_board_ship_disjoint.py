"""Lane 2F parity, static-guard, brace-expansion, manifest, and benchmark suite.

Tests the native Blood board-ship disjointness checker (`fractalpus-native/board_ship/disjoint`)
head-to-head against the Python reference oracle (`scripts/gh_board.py`).
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import time
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_NATIVE_PKG_DIR = _REPO_ROOT / "fractalpus-native" / "board_ship" / "disjoint"
_PACKAGE_BLOOD = _NATIVE_PKG_DIR / "package.blood"
_PLAN_VALIDATOR_BLOOD = _NATIVE_PKG_DIR / "plan_validator.blood"
_GH_BOARD_PY = _REPO_ROOT / "scripts" / "gh_board.py"
_FALLBACK_BLOOD_BIN = Path(r"D:\Fractalpus-ops\research\blood\l2_b\bin\bin\blood.exe")


def _load_gh_board() -> Any:
    """Load scripts/gh_board.py via importlib without mutating sys.path."""
    spec = importlib.util.spec_from_file_location("_gh_board_ref_2f", _GH_BOARD_PY)
    assert spec is not None and spec.loader is not None, f"Cannot load {_GH_BOARD_PY}"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_GH_BOARD = _load_gh_board()


def _find_blood_bin() -> Path | None:
    """Locate the Blood compiler binary."""
    env_bin = os.environ.get("FRACTALPUS_BLOOD_BIN")
    if env_bin:
        cand = Path(env_bin)
        if cand.is_file():
            return cand
    which_bin = shutil.which("blood")
    if which_bin:
        cand = Path(which_bin)
        if cand.is_file():
            return cand
    if _FALLBACK_BLOOD_BIN.is_file():
        return _FALLBACK_BLOOD_BIN
    return None


def _strip_comments_and_strings(source: str) -> str:
    """Strip // line comments and double-quoted string literals from Blood source."""
    out: list[str] = []
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            while i < n and source[i] != "\n":
                i += 1
            continue
        if ch == '"':
            i += 1
            while i < n:
                if source[i] == "\\":
                    i += 2
                    continue
                if source[i] == '"':
                    i += 1
                    break
                i += 1
            out.append('""')
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _run_bin(
    binary: Path,
    args: list[str],
    *,
    stdin_text: str | None = None,
    timeout: float = 15.0,
) -> subprocess.CompletedProcess[str]:
    """Run the compiled Blood binary with UTF-8 stdio."""
    return subprocess.run(
        [str(binary), *args],
        input=stdin_text,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _parse_json_stdout(proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    raw = (proc.stdout or "").strip()
    assert raw, f"Expected JSON stdout, got empty output (rc={proc.returncode}, stderr={proc.stderr!r})"
    parsed = json.loads(raw)
    assert isinstance(parsed, dict), f"Expected JSON object, got {type(parsed).__name__}: {parsed!r}"
    return parsed


@pytest.fixture(scope="module")
def disjoint_bin(tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest) -> Path:
    """Compile fractalpus-native/board_ship/disjoint in release mode once per module."""
    blood_bin = _find_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood toolchain binary (blood.exe) is not available.")
    if not _PACKAGE_BLOOD.is_file():
        pytest.skip(f"Blood package manifest not found: {_PACKAGE_BLOOD}")

    db_dir = tmp_path_factory.mktemp("blood_2f_disjoint_db")

    def prune_store() -> None:
        subprocess.run(
            [str(blood_bin), "--db", str(db_dir), "cache", "prune"],
            cwd=_NATIVE_PKG_DIR,
            timeout=30,
            check=True,
        )

    request.addfinalizer(prune_store)
    out_dir = tmp_path_factory.mktemp("blood_2f_bin")
    out_exe = out_dir / ("board_ship_disjoint.exe" if os.name == "nt" else "board_ship_disjoint")

    cmd = [
        str(blood_bin),
        "build",
        "--release",
        "--db",
        str(db_dir),
        "-o",
        str(out_exe),
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(_NATIVE_PKG_DIR),
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Blood release build failed (rc={proc.returncode}):\n"
        f"CMD: {cmd}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    assert out_exe.is_file(), f"Expected compiled binary at {out_exe}"

    return out_exe


# ---------------------------------------------------------------------------
# 1. Static Guards (always run even without blood.exe)
# ---------------------------------------------------------------------------


def _blood_source_files() -> list[Path]:
    files = sorted(_NATIVE_PKG_DIR.glob("*.blood"))
    assert files, f"No .blood files found in {_NATIVE_PKG_DIR}"
    return files


def test_static_zero_std_unsafe() -> None:
    """No .blood file may reference std.Unsafe outside comments/strings."""
    offenders: list[str] = []
    for path in _blood_source_files():
        cleaned = _strip_comments_and_strings(path.read_text(encoding="utf-8"))
        if re.search(r"\bstd\.Unsafe\b", cleaned):
            offenders.append(path.name)
    assert not offenders, f"Forbidden std.Unsafe usage in: {offenders}"


def test_static_zero_unseeded_maps_or_sets() -> None:
    """No .blood file may instantiate unseeded Map.new / Set.new / OrderedMap.new."""
    pattern = re.compile(r"\b(?:std\.)?(?:Map|Set|OrderedMap)\.new\b")
    offenders: list[str] = []
    for path in _blood_source_files():
        cleaned = _strip_comments_and_strings(path.read_text(encoding="utf-8"))
        hits = pattern.findall(cleaned)
        if hits:
            offenders.append(f"{path.name}: {hits}")
    assert not offenders, f"Forbidden unseeded map/set constructors in: {offenders}"


def test_static_secure_map_used_in_plan_validator() -> None:
    """plan_validator.blood must use std.SecureMap and decode_secure_map."""
    assert _PLAN_VALIDATOR_BLOOD.is_file(), f"Missing {_PLAN_VALIDATOR_BLOOD}"
    text = _PLAN_VALIDATOR_BLOOD.read_text(encoding="utf-8")
    assert "std.SecureMap" in text, "plan_validator.blood must use std.SecureMap"
    assert "decode_secure_map" in text, "plan_validator.blood must use decode_secure_map"


def test_static_package_manifest() -> None:
    """package.blood must declare board_ship_disjoint name and entry."""
    assert _PACKAGE_BLOOD.is_file(), f"Missing {_PACKAGE_BLOOD}"
    text = _PACKAGE_BLOOD.read_text(encoding="utf-8")
    assert re.search(r'name\s*:\s*"board_ship_disjoint"', text), "Invalid or missing package name"
    assert re.search(r'entry\s*:\s*"board_ship_disjoint\.main"', text), "Invalid or missing package entry"


# ---------------------------------------------------------------------------
# 2. Version Smoke Test
# ---------------------------------------------------------------------------


def test_version_flag(disjoint_bin: Path) -> None:
    proc = _run_bin(disjoint_bin, ["--version"])
    assert proc.returncode == 0, f"--version failed: stderr={proc.stderr!r}"
    assert "board-ship-disjoint" in proc.stdout


# ---------------------------------------------------------------------------
# 3. Head-to-Head Parity: globs_may_overlap & invalid glob rejection
# ---------------------------------------------------------------------------


_GLOB_OVERLAP_PAIRS: list[tuple[str, str]] = [
    # Exact, case-insensitivity, separators, leading ./, duplicate //, trailing /
    ("scripts/gh_board.py", "scripts/gh_board.py"),
    ("Scripts/GH_Board.PY", "scripts/gh_board.py"),
    (r"scripts\gh_board.py", "scripts/gh_board.py"),
    ("./scripts/gh_board.py", "scripts//gh_board.py"),
    ("scripts/dir/", "scripts/dir"),
    ("scripts/a.py", "scripts/b.py"),
    # ** zero-segment, multi-segment, deep nested, disjoint subtrees
    ("src/**/foo.py", "src/foo.py"),
    ("src/**/foo.py", "src/a/b/c/foo.py"),
    ("src/**/*.py", "src/a/b/bar.py"),
    ("src/**", "tests/**"),
    ("a/**/x.py", "b/**/x.py"),
    ("a/**/pre_*.py", "a/b/pre_foo.py"),
    # Inline **
    ("src/foo**bar.py", "src/foo/x/bar.py"),
    ("src/foo**bar.py", "src/fooxxxbar.py"),
    ("src/foo**bar.py", "tests/foo/bar.py"),
    # *, ?, character classes, negated class, literal leading ]
    ("src/*.py", "src/app.py"),
    ("src/app?.py", "src/app1.py"),
    ("src/app?.py", "src/app12.py"),
    ("src/v[0-9].py", "src/v3.py"),
    ("src/v[0-9].py", "src/va.py"),
    ("src/[a-z]*.py", "src/alpha.py"),
    ("src/v[!0-9].py", "src/va.py"),
    ("src/v[!0-9].py", "src/v5.py"),
    ("src/v[^0-9].py", "src/v5.py"),
    ("src/v[^0-9].py", "src/v^.py"),
    ("src/v[^0-9].py", "src/va.py"),
    ("src/[]a].py", "src/].py"),
    ("src/[]a].py", "src/a.py"),
    ("src/[]a].py", "src/b.py"),
    # Directory-prefix overlap
    ("src/foo", "src/foo/bar.py"),
    ("src/foo", "src/foobar/baz.py"),
    ("src/foo*", "src/foobar/baz.py"),
    ("src/foo/bar.py", "src/foo"),
    # Wildcard vs wildcard literal prefix/ext disjointness
    ("src/alpha_*.py", "src/beta_*.py"),
    ("src/alpha_*.py", "src/alpha_*.rs"),
    ("src/alpha_*.py", "src/*_file.py"),
]


@pytest.mark.parametrize("glob_a,glob_b", _GLOB_OVERLAP_PAIRS)
def test_globs_overlap_parity(disjoint_bin: Path, glob_a: str, glob_b: str) -> None:
    expected = bool(_GH_BOARD.globs_may_overlap(glob_a, glob_b))
    proc = _run_bin(disjoint_bin, ["globs-overlap", glob_a, glob_b])
    assert proc.returncode == 0, f"Unexpected rc={proc.returncode} for ({glob_a!r}, {glob_b!r}): {proc.stdout!r} {proc.stderr!r}"
    data = _parse_json_stdout(proc)
    assert data.get("overlap") is expected, (
        f"Parity mismatch for ({glob_a!r}, {glob_b!r}): python={expected}, blood={data}"
    )


@pytest.mark.parametrize(
    "directory,pattern,witness",
    [
        ("src/foo", "src/**/bar.py", "src/foo/bar.py"),
        ("src/a/b/bar.rs", "src/**/*.py", "src/a/b/bar.rs/file.py"),
        ("a/b/other_*.py", "a/**/pre_*.py", "a/b/other_x.py/pre_y.py"),
        ("a/b/foo.rs", "a/**/foo.py", "a/b/foo.rs/foo.py"),
        ("src/foo/bar.rs", "src/foo**bar.py", "src/foo/bar.rs/bar.py"),
    ],
)
def test_globstar_prefix_witness(
    disjoint_bin: Path, directory: str, pattern: str, witness: str
) -> None:
    # Python excludes cuts ending in **. A directory can have a file-like name.
    for left, right in (
        (directory, witness),
        (pattern, witness),
        (directory, pattern),
        (pattern, directory),
    ):
        proc = _run_bin(disjoint_bin, ["globs-overlap", left, right])
        assert proc.returncode == 0, proc.stderr
        assert _parse_json_stdout(proc)["overlap"] is True, (left, right, witness)


_INVALID_GLOBS: list[str] = [
    "..",
    "a/../b",
    "",
    "   ",
    "/etc/passwd",
    "C:/foo",
    r"d:\bar",
    "./.",
]


@pytest.mark.parametrize("bad_glob", _INVALID_GLOBS)
def test_invalid_glob_rejection_parity(disjoint_bin: Path, bad_glob: str) -> None:
    with pytest.raises(ValueError):
        _GH_BOARD.globs_may_overlap(bad_glob, "src/ok.py")

    proc = _run_bin(disjoint_bin, ["globs-overlap", bad_glob, "src/ok.py"])
    assert proc.returncode == 1, f"Expected exit 1 for invalid glob {bad_glob!r}, got {proc.returncode}"
    data = _parse_json_stdout(proc)
    assert data.get("ok") is False, f"Expected ok=false for {bad_glob!r}, got {data}"
    assert isinstance(data.get("error"), str) and data["error"], f"Expected non-empty error for {bad_glob!r}, got {data}"


# ---------------------------------------------------------------------------
# 4. Head-to-Head Parity: check-plan (--file and --stdin)
# ---------------------------------------------------------------------------


def _overlap_tuples(overlaps: list[dict[str, Any]]) -> list[tuple[str, str, str, str]]:
    return sorted(
        (str(o["epic_a"]), str(o["glob_a"]), str(o["epic_b"]), str(o["glob_b"]))
        for o in overlaps
    )


def _check_plan_both_modes(
    disjoint_bin: Path,
    tmp_path: Path,
    name: str,
    payload: Any,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    raw = json.dumps(payload)
    plan_file = tmp_path / f"{name}.json"
    plan_file.write_text(raw, encoding="utf-8")

    proc_file = _run_bin(disjoint_bin, ["check-plan", "--file", str(plan_file)])
    data_file = _parse_json_stdout(proc_file)

    proc_stdin = _run_bin(disjoint_bin, ["check-plan", "--stdin"], stdin_text=raw)
    data_stdin = _parse_json_stdout(proc_stdin)

    assert proc_file.returncode == proc_stdin.returncode, (
        f"--file vs --stdin rc mismatch for {name}: file={proc_file.returncode}, stdin={proc_stdin.returncode}"
    )
    assert data_file["ok"] == data_stdin["ok"]
    assert data_file["valid"] == data_stdin["valid"]
    assert data_file["errors"] == data_stdin["errors"]
    assert _overlap_tuples(data_file["overlaps"]) == _overlap_tuples(data_stdin["overlaps"])
    return proc_file, data_file


def test_check_plan_clean_disjoint(disjoint_bin: Path, tmp_path: Path) -> None:
    plan = {
        "epics": [
            {
                "key": "epic-a",
                "title": "Epic A",
                "status": "ready",
                "owned_globs": ["src/alpha/**/*.py"],
                "sub_issues": [
                    {
                        "key": "epic-a-1",
                        "title": "Sub A1",
                        "status": "status:in-review",
                        "owned_globs": ["tests/test_alpha.py"],
                    }
                ],
            },
            {
                "key": "epic-b",
                "title": "Epic B",
                "status": "blocked-gpu",
                "owned_globs": ["src/beta/**/*.py"],
                "sub_issues": [
                    {
                        "key": "epic-b-1",
                        "title": "Sub B1",
                        "labels": ["lane:beta"],
                        "owned_globs": ["tests/test_beta.py"],
                    }
                ],
            },
        ],
        "standalone_issues": [
            {"key": "solo-1", "existing_issue": 42, "status": "ready"},
        ],
    }
    assert _GH_BOARD.validate_wave_plan(plan) == []
    assert _GH_BOARD.find_epic_glob_overlaps(plan) == []

    proc, data = _check_plan_both_modes(disjoint_bin, tmp_path, "clean_disjoint", plan)
    assert proc.returncode == 0
    assert data["ok"] is True
    assert data["valid"] is True
    assert data["errors"] == []
    assert data["overlaps"] == []


def test_check_plan_overlapping_epics_direct_and_sub_issues(disjoint_bin: Path, tmp_path: Path) -> None:
    plan = {
        "epics": [
            {
                "key": "epic-1",
                "title": "Epic One",
                "owned_globs": ["src/shared/core.py"],
                "sub_issues": [
                    {
                        "key": "epic-1-sub",
                        "title": "Sub One",
                        "owned_globs": ["scripts/wave/*.py"],
                    }
                ],
            },
            {
                "key": "epic-2",
                "title": "Epic Two",
                "owned_globs": ["src/shared/*.py"],
                "sub_issues": [
                    {
                        "key": "epic-2-sub",
                        "title": "Sub Two",
                        "owned_globs": ["scripts/wave/runner.py"],
                    }
                ],
            },
        ]
    }
    py_errs = _GH_BOARD.validate_wave_plan(plan)
    assert py_errs == []
    py_overlaps = _GH_BOARD.find_epic_glob_overlaps(plan)
    assert len(py_overlaps) == 2

    proc, data = _check_plan_both_modes(disjoint_bin, tmp_path, "overlapping_epics", plan)
    assert proc.returncode == 1
    assert data["ok"] is False
    assert data["valid"] is True
    assert _overlap_tuples(data["overlaps"]) == _overlap_tuples(py_overlaps)


def test_check_plan_read_only_exemptions(disjoint_bin: Path, tmp_path: Path) -> None:
    plan = {
        "epics": [
            {
                "key": "writer-1",
                "title": "Writer One",
                "owned_globs": ["src/core/**"],
                "sub_issues": [
                    {
                        "key": "ro-sub",
                        "title": "RO Sub",
                        "mode": "  READ_ONLY  ",
                        "owned_globs": ["docs/**"],
                    }
                ],
            },
            {
                "key": "reader-bool",
                "title": "Reader Bool",
                "read_only": True,
                "owned_globs": ["src/core/**"],
            },
            {
                "key": "reader-mode",
                "title": "Reader Mode",
                "mode": "  READ_ONLY  ",
                "owned_globs": ["src/core/engine.py"],
            },
            {
                "key": "writer-2",
                "title": "Writer Two",
                "owned_globs": ["docs/guide.md"],
            },
        ]
    }
    assert _GH_BOARD.validate_wave_plan(plan) == []
    assert _GH_BOARD.find_epic_glob_overlaps(plan) == []

    proc, data = _check_plan_both_modes(disjoint_bin, tmp_path, "read_only_exempt", plan)
    assert proc.returncode == 0
    assert data["ok"] is True
    assert data["valid"] is True
    assert data["overlaps"] == []


_PLAN_SCHEMA_CASES: list[tuple[str, Any, bool]] = [
    ("non_object_root", [], False),
    (
        "duplicate_key_across_sections",
        {
            "epics": [
                {
                    "key": "dup",
                    "title": "Epic Dup",
                    "sub_issues": [{"key": "sub-1", "title": "Sub"}],
                }
            ],
            "standalone_issues": [{"key": "dup", "title": "Solo Dup"}],
        },
        False,
    ),
    (
        "duplicate_key_sub_issue",
        {
            "epics": [
                {
                    "key": "ep-a",
                    "title": "Epic A",
                    "sub_issues": [
                        {"key": "shared", "title": "S1"},
                        {"key": "shared", "title": "S2"},
                    ],
                }
            ]
        },
        False,
    ),
    (
        "missing_title_no_existing",
        {"epics": [{"key": "ep-no-title"}]},
        False,
    ),
    (
        "valid_positive_existing_without_title",
        {"standalone_issues": [{"key": "solo-ex", "existing_issue": 123}]},
        True,
    ),
    (
        "invalid_existing_bool",
        {"epics": [{"key": "e1", "title": "T", "existing_issue": True}]},
        False,
    ),
    (
        "invalid_existing_negative",
        {"epics": [{"key": "e1", "title": "T", "existing_issue": -1}]},
        False,
    ),
    (
        "invalid_existing_float",
        {"epics": [{"key": "e1", "title": "T", "existing_issue": 1.5}]},
        False,
    ),
    (
        "invalid_existing_string",
        {"epics": [{"key": "e1", "title": "T", "existing_issue": "42"}]},
        False,
    ),
    (
        "invalid_status_done",
        {"epics": [{"key": "e1", "title": "T", "status": "done"}]},
        False,
    ),
    (
        "invalid_status_nope",
        {"epics": [{"key": "e1", "title": "T", "status": "nope"}]},
        False,
    ),
    (
        "invalid_status_object",
        {"epics": [{"key": "e1", "title": "T", "status": {"bad": True}}]},
        False,
    ),
    (
        "invalid_status_array",
        {"epics": [{"key": "e1", "title": "T", "status": ["ready"]}]},
        False,
    ),
    (
        "invalid_status_int",
        {"epics": [{"key": "e1", "title": "T", "status": 123}]},
        False,
    ),
    (
        "invalid_status_bool",
        {"epics": [{"key": "e1", "title": "T", "status": True}]},
        False,
    ),
    (
        "valid_status_null",
        {"epics": [{"key": "e1", "title": "T", "status": None}]},
        True,
    ),
    (
        "valid_status_empty",
        {"epics": [{"key": "e1", "title": "T", "status": ""}]},
        True,
    ),
    (
        "valid_status_in_review_and_blocked_gpu",
        {
            "epics": [
                {"key": "e1", "title": "T1", "status": "status:in-review"},
                {"key": "e2", "title": "T2", "status": "blocked-gpu"},
            ]
        },
        True,
    ),
    (
        "bad_labels_non_list",
        {"epics": [{"key": "e1", "title": "T", "labels": "bug"}]},
        False,
    ),
    (
        "bad_labels_int_item",
        {"epics": [{"key": "e1", "title": "T", "labels": ["ok", 7]}]},
        False,
    ),
    (
        "invalid_owned_glob_traversal",
        {"epics": [{"key": "e1", "title": "T", "owned_globs": ["src/../secret"]}]},
        False,
    ),
    (
        "invalid_owned_glob_abs",
        {"epics": [{"key": "e1", "title": "T", "owned_globs": ["/etc/passwd"]}]},
        False,
    ),
    (
        "invalid_owned_glob_empty",
        {"epics": [{"key": "e1", "title": "T", "owned_globs": [""]}]},
        False,
    ),
    (
        "invalid_owned_glob_non_string",
        {"epics": [{"key": "e1", "title": "T", "owned_globs": [123]}]},
        False,
    ),
]


@pytest.mark.parametrize("case_name,payload,expected_valid", _PLAN_SCHEMA_CASES)
def test_check_plan_schema_parity(
    disjoint_bin: Path,
    tmp_path: Path,
    case_name: str,
    payload: Any,
    expected_valid: bool,
) -> None:
    py_errs = _GH_BOARD.validate_wave_plan(payload)
    assert (len(py_errs) == 0) is expected_valid, f"Python oracle mismatch on {case_name}: {py_errs}"

    proc, data = _check_plan_both_modes(disjoint_bin, tmp_path, f"schema_{case_name}", payload)
    assert data["valid"] is expected_valid, f"Blood valid mismatch on {case_name}: {data}"
    if expected_valid:
        assert proc.returncode == 0
        assert data["ok"] is True
        assert data["errors"] == []
    else:
        assert proc.returncode == 1
        assert data["ok"] is False
        assert len(data["errors"]) >= 1


# ---------------------------------------------------------------------------
# 5. Brace Expansion Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "glob_a,glob_b,expected",
    [
        ("src/{.,lib}/a.py", "src/a.py", True),
        ("src/a.py", "src/{.,lib}/a.py", True),
        ("src/{.,lib}/a.py", "src/lib/a.py", True),
        ("src/{.,lib}/a.py", "src/vendor/a.py", False),
        ("src/{a,b}.py", "src/b.py", True),
        ("src/{a,b}.py", "src/{c,d}.py", False),
        ("src/{a,b}.py", "src/*.py", True),
        ("src/foo{,.bak}", "src/foo", True),
        ("src/foo{,.bak}", "src/foo.bak", True),
        ("src/foo{,.bak}", "src/baz", False),
    ],
)
def test_brace_expansion_globs_overlap(
    disjoint_bin: Path,
    glob_a: str,
    glob_b: str,
    expected: bool,
) -> None:
    proc = _run_bin(disjoint_bin, ["globs-overlap", glob_a, glob_b])
    assert proc.returncode == 0, f"Unexpected rc={proc.returncode}: {proc.stdout!r} {proc.stderr!r}"
    data = _parse_json_stdout(proc)
    assert data.get("overlap") is expected, f"Brace mismatch for ({glob_a!r}, {glob_b!r}): {data}"


def test_brace_expansion_check_plan_disjoint_and_overlap(disjoint_bin: Path, tmp_path: Path) -> None:
    disjoint_plan = {
        "epics": [
            {"key": "e1", "title": "E1", "owned_globs": ["src/{a,b}.py"]},
            {"key": "e2", "title": "E2", "owned_globs": ["src/{c,d}.py"]},
        ]
    }
    proc_ok, data_ok = _check_plan_both_modes(disjoint_bin, tmp_path, "brace_disjoint", disjoint_plan)
    assert proc_ok.returncode == 0
    assert data_ok["ok"] is True
    assert data_ok["valid"] is True
    assert data_ok["overlaps"] == []

    overlap_plan = {
        "epics": [
            {"key": "e1", "title": "E1", "owned_globs": ["src/{a,b}.py"]},
            {"key": "e2", "title": "E2", "owned_globs": ["src/{b,e}.py"]},
        ]
    }
    proc_ov, data_ov = _check_plan_both_modes(disjoint_bin, tmp_path, "brace_overlap", overlap_plan)
    assert proc_ov.returncode == 1
    assert data_ov["ok"] is False
    assert data_ov["valid"] is True
    assert len(data_ov["overlaps"]) >= 1
    assert data_ov["overlaps"][0]["epic_a"] == "e1"
    assert data_ov["overlaps"][0]["epic_b"] == "e2"


@pytest.mark.parametrize(
    "bad_glob",
    [
        "src/{a,..}/b",
        "{..,a}/b",
        "src/{a,..}",
        "{a,{b,..}}/c",
        "{C:,src}/a",
        "{,.}",
        "{,}",
        "{a,}",
    ],
)
def test_brace_expansion_invalid_glob_rejected(disjoint_bin: Path, bad_glob: str) -> None:
    proc = _run_bin(disjoint_bin, ["globs-overlap", bad_glob, "src/ok.py"])
    assert proc.returncode == 1, f"Expected exit 1 for invalid brace glob {bad_glob!r}, got {proc.returncode}"
    data = _parse_json_stdout(proc)
    assert data.get("ok") is False, f"Expected ok=false for {bad_glob!r}, got {data}"
    assert isinstance(data.get("error"), str) and data["error"], f"Expected non-empty error for {bad_glob!r}, got {data}"


def test_brace_expansion_traversal_rejected_in_check_plan_and_manifest(
    disjoint_bin: Path,
    tmp_path: Path,
) -> None:
    plan = {
        "epics": [
            {"key": "e1", "title": "E1", "owned_globs": ["src/{a,..}/b"]},
        ]
    }
    proc_plan, data_plan = _check_plan_both_modes(disjoint_bin, tmp_path, "brace_traversal_plan", plan)
    assert proc_plan.returncode == 1
    assert data_plan["ok"] is False
    assert data_plan["valid"] is False
    assert len(data_plan["errors"]) >= 1

    manifest = {
        "conversations": [
            {"slot": "s1", "owned_globs": ["src/{a,..}/b"]},
        ]
    }
    proc_manifest, data_manifest = _check_manifest_both_modes(
        disjoint_bin, tmp_path, "brace_traversal_manifest", manifest
    )
    assert proc_manifest.returncode == 1
    assert data_manifest["ok"] is False
    assert data_manifest["valid"] is False
    assert len(data_manifest["errors"]) >= 1


# ---------------------------------------------------------------------------
# 6. Manifest Slot Tests (check-manifest)
# ---------------------------------------------------------------------------


def _check_manifest_both_modes(
    disjoint_bin: Path,
    tmp_path: Path,
    name: str,
    payload: Any,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    raw = json.dumps(payload)
    manifest_file = tmp_path / f"{name}.json"
    manifest_file.write_text(raw, encoding="utf-8")

    proc_file = _run_bin(disjoint_bin, ["check-manifest", "--file", str(manifest_file)])
    data_file = _parse_json_stdout(proc_file)

    proc_stdin = _run_bin(disjoint_bin, ["check-manifest", "--stdin"], stdin_text=raw)
    data_stdin = _parse_json_stdout(proc_stdin)

    assert proc_file.returncode == proc_stdin.returncode
    assert data_file["ok"] == data_stdin["ok"]
    assert data_file["valid"] == data_stdin["valid"]
    assert data_file["errors"] == data_stdin["errors"]
    assert data_file["overlaps"] == data_stdin["overlaps"]
    return proc_file, data_file


def test_check_manifest_disjoint(disjoint_bin: Path, tmp_path: Path) -> None:
    manifest = {
        "conversations": [
            {"slot": "slot-1", "owned_globs": ["src/a/**/*.py"]},
            {"slot": "slot-2", "owned_globs": ["src/b/**/*.py"]},
        ]
    }
    proc, data = _check_manifest_both_modes(disjoint_bin, tmp_path, "manifest_disjoint", manifest)
    assert proc.returncode == 0
    assert data["ok"] is True
    assert data["valid"] is True
    assert data["overlaps"] == []


def test_check_manifest_overlap_file_and_stdin(disjoint_bin: Path, tmp_path: Path) -> None:
    manifest = {
        "conversations": [
            {"slot": "slot-alpha", "owned_globs": ["scripts/org_*.py"]},
            {"slot": "slot-beta", "owned_globs": ["scripts/org_bus.py"]},
        ]
    }
    proc, data = _check_manifest_both_modes(disjoint_bin, tmp_path, "manifest_overlap", manifest)
    assert proc.returncode == 1
    assert data["ok"] is False
    assert data["valid"] is True
    assert data["overlaps"] == [
        {
            "slot_a": "slot-alpha",
            "glob_a": "scripts/org_*.py",
            "slot_b": "slot-beta",
            "glob_b": "scripts/org_bus.py",
        }
    ]


def test_check_manifest_read_only_exempt(disjoint_bin: Path, tmp_path: Path) -> None:
    manifest = {
        "conversations": [
            {"slot": "writer", "owned_globs": ["src/core/**"]},
            {"slot": "observer-bool", "read_only": True, "owned_globs": ["src/core/**"]},
            {"slot": "observer-mode", "mode": "read_only", "owned_globs": ["src/core/x.py"]},
        ]
    }
    proc, data = _check_manifest_both_modes(disjoint_bin, tmp_path, "manifest_ro", manifest)
    assert proc.returncode == 0
    assert data["ok"] is True
    assert data["valid"] is True
    assert data["overlaps"] == []


@pytest.mark.parametrize(
    "case_name,manifest",
    [
        (
            "duplicate_slot",
            {
                "conversations": [
                    {"slot": "dup", "owned_globs": ["src/a.py"]},
                    {"slot": "dup", "owned_globs": ["src/b.py"]},
                ]
            },
        ),
        ("missing_conversations", {"other": []}),
        (
            "invalid_glob",
            {"conversations": [{"slot": "s1", "owned_globs": ["../escape.py"]}]},
        ),
    ],
)
def test_check_manifest_errors(
    disjoint_bin: Path,
    tmp_path: Path,
    case_name: str,
    manifest: Any,
) -> None:
    proc, data = _check_manifest_both_modes(disjoint_bin, tmp_path, f"manifest_err_{case_name}", manifest)
    assert proc.returncode == 1
    assert data["ok"] is False
    assert data["valid"] is False
    assert len(data["errors"]) >= 1


# ---------------------------------------------------------------------------
# 7. Performance Benchmark (<2ms)
# ---------------------------------------------------------------------------


def _build_20_lane_plan() -> dict[str, Any]:
    epics: list[dict[str, Any]] = []
    for i in range(20):
        lane = f"lane_{i:02d}"
        epics.append(
            {
                "key": f"epic-{i:02d}",
                "title": f"Lane {i:02d} Epic",
                "status": "ready",
                "owned_globs": [
                    f"src/{lane}/**/*.py",
                    f"src/{lane}/config.json",
                ],
                "sub_issues": [
                    {
                        "key": f"epic-{i:02d}-impl",
                        "title": f"Lane {i:02d} Implementation",
                        "owned_globs": [f"src/{lane}/mod_*.py"],
                    },
                    {
                        "key": f"epic-{i:02d}-tests",
                        "title": f"Lane {i:02d} Tests",
                        "owned_globs": [f"tests/{lane}/test_*.py"],
                    },
                ],
            }
        )
    return {"epics": epics}


def test_benchmark_20_lane_plan_under_2ms(disjoint_bin: Path, tmp_path: Path) -> None:
    plan = _build_20_lane_plan()
    plan_file = tmp_path / "bench_20_lane.json"
    plan_file.write_text(json.dumps(plan), encoding="utf-8")

    # Warmup
    warm = _run_bin(disjoint_bin, ["check-plan", "--file", str(plan_file)])
    warm_data = _parse_json_stdout(warm)
    assert warm.returncode == 0
    assert warm_data["ok"] is True
    assert warm_data["valid"] is True

    blood_elapsed_us: list[float] = []
    for _ in range(5):
        proc = _run_bin(disjoint_bin, ["check-plan", "--file", str(plan_file)])
        data = _parse_json_stdout(proc)
        assert proc.returncode == 0
        assert data["ok"] is True
        assert data["valid"] is True
        assert data["overlaps"] == []
        blood_elapsed_us.append(float(data["elapsed_us"]))

    blood_median_us = statistics.median(blood_elapsed_us)
    blood_min_us = min(blood_elapsed_us)

    # Time Python oracle on the exact same plan
    py_samples_us: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter_ns()
        errs = _GH_BOARD.validate_wave_plan(plan)
        ovs = _GH_BOARD.find_epic_glob_overlaps(plan)
        t1 = time.perf_counter_ns()
        assert errs == []
        assert ovs == []
        py_samples_us.append((t1 - t0) / 1000.0)

    py_median_us = statistics.median(py_samples_us)
    speedup = py_median_us / blood_median_us if blood_median_us > 0 else float("inf")
    print(
        f"\n[BENCH 20-lane / 80-glob] "
        f"blood_median={blood_median_us:.1f}us (min={blood_min_us:.1f}us) | "
        f"python_median={py_median_us:.1f}us | "
        f"speedup={speedup:.2f}x"
    )
    assert blood_median_us < 2000.0, f"Expected Blood elapsed_us < 2000, got median={blood_median_us:.1f}us (samples={blood_elapsed_us})"
