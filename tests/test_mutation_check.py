"""Tests for benchmarks/mutation_check.py (Wave 9 / Epic I / Issue #197)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "benchmarks" / "mutation_check.py"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _invoke_mutation_check(
    target_file: Path,
    find_text: str,
    replace_text: str,
    cmd: str,
    *,
    replace_all: bool = False,
    cwd: Path | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict]:
    args = [
        sys.executable,
        str(SCRIPT_PATH),
        "--file",
        str(target_file),
        "--find",
        find_text,
        "--replace",
        replace_text,
        "--cmd",
        cmd,
        "--json",
    ]
    if replace_all:
        args.append("--replace-all")
    if cwd is not None:
        args.extend(["--cwd", str(cwd)])

    proc = subprocess.run(args, capture_output=True, text=True)
    payload = json.loads(proc.stdout)
    return proc, payload


def test_silent_fallback_survives_and_fails(tmp_path: Path) -> None:
    """Test passes when a silent fallback masks a broken function -> survived=true, rc!=0."""
    src = tmp_path / "service.py"
    src.write_text(
        "def compute_score(x: int) -> int:\n"
        "    try:\n"
        "        return x * 2\n"
        "    except Exception:\n"
        "        return 0\n",
        encoding="utf-8",
    )
    test_file = tmp_path / "test_service.py"
    test_file.write_text(
        "from service import compute_score\n"
        "def test_score_is_int():\n"
        "    assert isinstance(compute_score(5), int)\n",
        encoding="utf-8",
    )
    sha_orig = _sha256(src)
    cmd = f'"{sys.executable}" -m pytest "{test_file}" -q'

    proc, data = _invoke_mutation_check(
        src,
        "return x * 2",
        "raise RuntimeError('boom')",
        cmd,
        cwd=tmp_path,
    )

    assert proc.returncode != 0
    assert data["baseline_rc"] == 0
    assert data["mutated_rc"] == 0
    assert data["killed"] is False
    assert data["survived"] is True
    assert data["restored"] is True
    assert data["sha256_before"] == sha_orig
    assert data["sha256_after"] == sha_orig
    assert _sha256(src) == sha_orig


def test_swallowed_assertion_error_survives_and_fails(tmp_path: Path) -> None:
    """Mock raises AssertionError inside `except Exception` -> survived=true, rc!=0."""
    src = tmp_path / "guard.py"
    src.write_text(
        "def run_with_guard(fn):\n"
        "    try:\n"
        "        return fn()\n"
        "    except Exception:\n"
        "        return 'fallback'\n",
        encoding="utf-8",
    )
    test_file = tmp_path / "test_guard.py"
    test_file.write_text(
        "from guard import run_with_guard\n"
        "def fake_fn():\n"
        "    raise AssertionError('contract violated')\n"
        "def test_guard_returns_something():\n"
        "    result = run_with_guard(fake_fn)\n"
        "    assert result is not None\n",
        encoding="utf-8",
    )
    sha_orig = _sha256(src)
    cmd = f'"{sys.executable}" -m pytest "{test_file}" -q'

    proc, data = _invoke_mutation_check(
        src,
        "return fn()",
        "raise AssertionError('mutated contract violated')",
        cmd,
        cwd=tmp_path,
    )

    assert proc.returncode != 0
    assert data["baseline_rc"] == 0
    assert data["mutated_rc"] == 0
    assert data["killed"] is False
    assert data["survived"] is True
    assert data["restored"] is True
    assert data["sha256_before"] == sha_orig
    assert data["sha256_after"] == sha_orig
    assert _sha256(src) == sha_orig


def test_good_test_kills_mutation_and_restores(tmp_path: Path) -> None:
    """Strict test kills mutation -> killed=true, rc=0, original SHA-256 restored."""
    src = tmp_path / "math_ops.py"
    src.write_text(
        "def add(a: int, b: int) -> int:\n"
        "    return a + b\n",
        encoding="utf-8",
    )
    test_file = tmp_path / "test_math_ops.py"
    test_file.write_text(
        "from math_ops import add\n"
        "def test_add():\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    sha_orig = _sha256(src)
    cmd = f'"{sys.executable}" -m pytest "{test_file}" -q'

    proc, data = _invoke_mutation_check(
        src,
        "return a + b",
        "return a - b",
        cmd,
        cwd=tmp_path,
    )

    assert proc.returncode == 0
    assert data["baseline_rc"] == 0
    assert data["mutated_rc"] != 0
    assert data["killed"] is True
    assert data["survived"] is False
    assert data["restored"] is True
    assert data["sha256_before"] == sha_orig
    assert data["sha256_after"] == sha_orig
    assert _sha256(src) == sha_orig


def test_missing_pattern_exits_nonzero_and_leaves_file_unchanged(tmp_path: Path) -> None:
    """Missing --find pattern fails cleanly without modifying the target file."""
    src = tmp_path / "sample.py"
    src.write_text("VALUE = 1\n", encoding="utf-8")
    sha_orig = _sha256(src)
    cmd = f'"{sys.executable}" -c "import sys; sys.exit(0)"'

    proc, data = _invoke_mutation_check(
        src,
        "DOES_NOT_EXIST",
        "MUTATED",
        cmd,
        cwd=tmp_path,
    )

    assert proc.returncode != 0
    assert data["status"] == "pattern_not_found"
    assert data["restored"] is True
    assert data["sha256_before"] == sha_orig
    assert data["sha256_after"] == sha_orig
    assert _sha256(src) == sha_orig


def test_baseline_failure_aborts_without_mutation(tmp_path: Path) -> None:
    """If baseline command exits non-zero, abort cleanly without mutating file."""
    src = tmp_path / "sample.py"
    src.write_text("VALUE = 1\n", encoding="utf-8")
    sha_orig = _sha256(src)
    cmd = f'"{sys.executable}" -c "import sys; sys.exit(7)"'

    proc, data = _invoke_mutation_check(
        src,
        "VALUE = 1",
        "VALUE = 2",
        cmd,
        cwd=tmp_path,
    )

    assert proc.returncode != 0
    assert data["status"] == "baseline_failed"
    assert data["baseline_rc"] == 7
    assert data["mutated_rc"] is None
    assert data["restored"] is True
    assert data["sha256_before"] == sha_orig
    assert data["sha256_after"] == sha_orig
    assert _sha256(src) == sha_orig


def test_summary_text_mode_killed(tmp_path: Path) -> None:
    """--summary emits a single compact line with key stats and no sha256 verbosity."""
    src = tmp_path / "math_ops.py"
    src.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    test_file = tmp_path / "test_math_ops.py"
    test_file.write_text(
        "from math_ops import add\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    cmd = f'"{sys.executable}" -m pytest "{test_file}" -q'

    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--file",
            str(src),
            "--find",
            "return a + b",
            "--replace",
            "return a - b",
            "--cmd",
            cmd,
            "--cwd",
            str(tmp_path),
            "--summary",
        ],
        capture_output=True,
        text=True,
    )

    assert proc.returncode == 0
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 1
    line = lines[0]
    assert "[mutation_check] status=killed" in line
    assert "file=math_ops.py" in line
    assert "killed=True" in line
    assert "survived=False" in line
    assert "restored=True" in line
    assert "baseline_rc=0" in line
    assert "mutated_rc=1" in line
    assert "sha256_before" not in line
    assert "sha256_after" not in line


def test_summary_json_mode_and_error(tmp_path: Path) -> None:
    """--summary --json emits compact single-line JSON with exact subset of keys."""
    src = tmp_path / "sample.py"
    src.write_text("VALUE = 1\n", encoding="utf-8")
    cmd = f'"{sys.executable}" -c "import sys; sys.exit(0)"'

    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--file",
            str(src),
            "--find",
            "DOES_NOT_EXIST",
            "--replace",
            "MUTATED",
            "--cmd",
            cmd,
            "--cwd",
            str(tmp_path),
            "--summary",
            "--json",
        ],
        capture_output=True,
        text=True,
    )

    assert proc.returncode != 0
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 1
    raw = lines[0]
    assert "\n" not in raw
    data = json.loads(raw)
    assert set(data.keys()) == {
        "status",
        "file",
        "killed",
        "survived",
        "restored",
        "baseline_rc",
        "mutated_rc",
        "error",
    }
    assert data["status"] == "pattern_not_found"
    assert "sha256_before" not in data
    assert "sha256_after" not in data
    assert data["error"]


def test_default_output_unchanged(tmp_path: Path) -> None:
    """Default text and --json outputs remain unchanged without --summary."""
    src = tmp_path / "sample.py"
    src.write_text("VALUE = 1\n", encoding="utf-8")
    cmd = f'"{sys.executable}" -c "import sys; sys.exit(7)"'

    proc_text = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--file",
            str(src),
            "--find",
            "VALUE = 1",
            "--replace",
            "VALUE = 2",
            "--cmd",
            cmd,
            "--cwd",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
    )
    assert proc_text.returncode != 0
    assert "[mutation_check] status=baseline_failed" in proc_text.stdout
    assert "sha256_before=" in proc_text.stdout
    assert "sha256_after=" in proc_text.stdout
    assert "error=" in proc_text.stdout

    proc_json, data = _invoke_mutation_check(
        src,
        "VALUE = 1",
        "VALUE = 2",
        cmd,
        cwd=tmp_path,
    )
    assert proc_json.returncode != 0
    assert "sha256_before" in data
    assert "sha256_after" in data
    assert "occurrences_found" in data
    assert data["status"] == "baseline_failed"


def test_generate_ast_mutants_covers_all_fault_classes() -> None:
    """AST generator produces comparison, boolop, bool_const, arithmetic, return, and branch mutants."""
    if str(SCRIPT_PATH.parent.parent) not in sys.path:
        sys.path.insert(0, str(SCRIPT_PATH.parent.parent))
    from benchmarks import mutation_check

    src = (
        "def check(a, b):\n"
        '    """Docstring."""\n'
        "    if a == b and True:\n"
        "        return a + b\n"
        "    return False\n"
    )
    mutants = mutation_check.generate_ast_mutants(src)
    kinds = {m["kind"] for m in mutants}
    assert "comparison" in kinds
    assert "boolop" in kinds
    assert "bool_const" in kinds
    assert "arithmetic" in kinds
    assert "return" in kinds
    assert "branch" in kinds


def test_comment_or_docstring_only_mutation_skipped(tmp_path: Path) -> None:
    """Comment/docstring-only edits are AST-equivalent and never counted as killed."""
    src = tmp_path / "doc_mod.py"
    src.write_text(
        'def f(x):\n    """Original doc."""\n    return x + 1\n',
        encoding="utf-8",
    )
    sha_orig = _sha256(src)
    cmd = f'"{sys.executable}" -c "import sys; sys.exit(0)"'

    proc, data = _invoke_mutation_check(
        src,
        "Original doc.",
        "Changed doc.",
        cmd,
        cwd=tmp_path,
    )

    assert proc.returncode == 2
    assert data["status"] == "equivalent_mutant"
    assert data["killed"] is False
    assert data["survived"] is False
    assert data["restored"] is True
    assert _sha256(src) == sha_orig


def test_syntax_error_is_never_counted_as_killed(tmp_path: Path) -> None:
    """A mutant introducing SyntaxError is rejected as invalid_syntax, never killed."""
    src = tmp_path / "calc.py"
    src.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    sha_orig = _sha256(src)
    cmd = f'"{sys.executable}" -c "import sys; sys.exit(0)"'

    proc, data = _invoke_mutation_check(
        src,
        "return a + b",
        "return a + (",
        cmd,
        cwd=tmp_path,
    )

    assert proc.returncode == 2
    assert data["status"] == "invalid_syntax"
    assert data["killed"] is False
    assert data["survived"] is False
    assert data["restored"] is True
    assert _sha256(src) == sha_orig


def test_timeout_kills_process_tree_and_restores(tmp_path: Path) -> None:
    """Timed-out test command kills the process tree, restores file, and returns timeout."""
    src = tmp_path / "slow.py"
    src.write_text("def val():\n    return 1\n", encoding="utf-8")
    sha_orig = _sha256(src)
    cmd = f'"{sys.executable}" -c "import time; time.sleep(30)"'

    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--file",
            str(src),
            "--find",
            "return 1",
            "--replace",
            "return 2",
            "--cmd",
            cmd,
            "--timeout",
            "0.5",
            "--cwd",
            str(tmp_path),
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )

    data = json.loads(proc.stdout)
    assert proc.returncode == 2
    assert data["status"] == "timeout"
    assert data["killed"] is False
    assert data["survived"] is False
    assert data["restored"] is True
    assert _sha256(src) == sha_orig


def test_ast_cli_mode_kills_mutants(tmp_path: Path) -> None:
    """--ast mode runs AST fault mutants, kills them, and restores the source file."""
    src = tmp_path / "ops.py"
    src.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    test_file = tmp_path / "test_ops.py"
    test_file.write_text(
        "from ops import add\n"
        "def test_add():\n"
        "    assert add(2, 3) == 5\n"
        "    assert add(1, 0) == 1\n",
        encoding="utf-8",
    )
    sha_orig = _sha256(src)
    cmd = f'"{sys.executable}" -m pytest "{test_file}" -q'

    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--file",
            str(src),
            "--ast",
            "--max-mutants",
            "3",
            "--cmd",
            cmd,
            "--cwd",
            str(tmp_path),
            "--json",
        ],
        capture_output=True,
        text=True,
    )

    data = json.loads(proc.stdout)
    assert proc.returncode == 0
    assert data["status"] == "killed"
    assert data["killed"] is True
    assert data["killed_count"] == 3
    assert data["restored"] is True
    assert _sha256(src) == sha_orig
