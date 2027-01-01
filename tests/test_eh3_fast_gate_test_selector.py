"""Tests for scripts/fast_gate_test_selector.py (EH-3 #8759)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "fast_gate_test_selector.py"

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import fast_gate_test_selector as selector


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _run_cli(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=False,
    )


def test_ast_import_variants(tmp_path: Path) -> None:
    _write(tmp_path / "pkg" / "__init__.py", "")
    _write(tmp_path / "pkg" / "sub" / "__init__.py", "")
    _write(tmp_path / "pkg" / "sub" / "mod.py", "def fn(): pass\n")
    _write(tmp_path / "scripts" / "tool.py", "def run(): pass\n")

    _write(tmp_path / "tests" / "test_import_dotted.py", "import pkg.sub.mod\n")
    _write(tmp_path / "tests" / "test_from_import_symbol.py", "from pkg.sub.mod import fn\n")
    _write(tmp_path / "tests" / "test_from_parent_import.py", "from pkg.sub import mod\n")
    _write(tmp_path / "tests" / "test_script_short.py", "import tool\n")
    _write(tmp_path / "tests" / "test_script_full.py", "from scripts.tool import run\n")
    _write(tmp_path / "tests" / "nested" / "test_rel_import.py", "from .. import helper\n")
    _write(tmp_path / "tests" / "helper.py", "X = 1\n")

    res_mod = selector.select_tests(tmp_path, ["pkg/sub/mod.py"])
    assert res_mod["tests"] == [
        "tests/test_from_import_symbol.py",
        "tests/test_from_parent_import.py",
        "tests/test_import_dotted.py",
    ]

    res_init = selector.select_tests(tmp_path, ["pkg/sub/__init__.py"])
    assert "tests/test_from_parent_import.py" in res_init["tests"]

    res_script = selector.select_tests(tmp_path, ["scripts/tool.py"])
    assert res_script["tests"] == [
        "tests/test_script_full.py",
        "tests/test_script_short.py",
    ]

    res_rel = selector.select_tests(tmp_path, ["tests/helper.py"])
    assert res_rel["tests"] == ["tests/nested/test_rel_import.py"]


def test_comments_and_docstrings_ignored(tmp_path: Path) -> None:
    _write(tmp_path / "pkg" / "secret_mod.py", "X = 1\n")
    _write(
        tmp_path / "tests" / "test_mentions_only.py",
        '''"""This docstring mentions pkg.secret_mod and import pkg.secret_mod."""
# import pkg.secret_mod
# from pkg import secret_mod
def test_ok():
    s = "from pkg.secret_mod import X"
    assert s
''',
    )
    res = selector.select_tests(tmp_path, ["pkg/secret_mod.py"])
    assert res["tests"] == []


def test_path_normalization_and_direct_test_inclusion(tmp_path: Path) -> None:
    _write(tmp_path / "tests" / "sub" / "test_direct.py", "def test_a(): pass\n")
    _write(tmp_path / "tests" / "test_other.py", "def test_b(): pass\n")

    win_path = ".\\tests\\sub\\test_direct.py"
    dot_path = "./tests/test_other.py"
    dup_path = "tests/test_other.py"
    res = selector.select_tests(tmp_path, [win_path, dot_path, dup_path])
    assert res["tests"] == [
        "tests/sub/test_direct.py",
        "tests/test_other.py",
    ]
    assert res["changed_files"] == [
        "tests/sub/test_direct.py",
        "tests/test_other.py",
    ]


def test_cache_hits_misses_and_invalidation(tmp_path: Path) -> None:
    _write(tmp_path / "alpha.py", "VALUE = 1\n")
    test_file = _write(tmp_path / "tests" / "test_alpha.py", "def test_noop(): pass\n")

    first = selector.select_tests(tmp_path, ["alpha.py"])
    assert first["cache_misses"] == 1
    assert first["cache_hits"] == 0
    assert first["tests"] == []

    second = selector.select_tests(tmp_path, ["alpha.py"])
    assert second["cache_misses"] == 0
    assert second["cache_hits"] == 1
    assert second["tests"] == []

    # Modify the test file with a different content & mtime so cache invalidates
    new_content = "import alpha\ndef test_val(): assert alpha.VALUE == 1\n"
    test_file.write_text(new_content, encoding="utf-8")
    st = test_file.stat()
    os.utime(test_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    third = selector.select_tests(tmp_path, ["alpha.py"])
    assert third["cache_misses"] == 1
    assert third["cache_hits"] == 0
    assert third["tests"] == ["tests/test_alpha.py"]


def test_cli_changed_files_repeatable_and_space_separated(tmp_path: Path) -> None:
    _write(tmp_path / "m1.py", "")
    _write(tmp_path / "m2.py", "")
    _write(tmp_path / "tests" / "test_m1.py", "import m1\n")
    _write(tmp_path / "tests" / "test_m2.py", "import m2\n")
    _write(tmp_path / "tests" / "test_m3.py", "def test_x(): pass\n")

    proc = _run_cli(
        [
            "--repo-root",
            str(tmp_path),
            "--changed-files",
            "m1.py",
            "m2.py",
            "--changed-files",
            "tests/test_m3.py",
            "--json",
        ]
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["tests"] == [
        "tests/test_m1.py",
        "tests/test_m2.py",
        "tests/test_m3.py",
    ]
    assert {
        "tests",
        "changed_files",
        "elapsed_ms",
        "cache_hits",
        "cache_misses",
    } <= set(payload.keys())

    plain = _run_cli(["--repo-root", str(tmp_path), "--changed-files", "m1.py"])
    assert plain.returncode == 0, plain.stderr
    assert plain.stdout.strip().splitlines() == ["tests/test_m1.py"]


def test_cli_git_diff(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=str(tmp_path), check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=str(tmp_path),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=str(tmp_path),
        check=True,
        capture_output=True,
    )
    _write(tmp_path / "mod.py", "X = 1\n")
    _write(tmp_path / "tests" / "test_mod.py", "import mod\n")
    subprocess.run(["git", "add", "."], cwd=str(tmp_path), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=str(tmp_path), check=True, capture_output=True
    )

    _write(tmp_path / "mod.py", "X = 2\n")

    proc = _run_cli(
        [
            "--repo-root",
            str(tmp_path),
            "--git-diff",
            "HEAD",
            "--json",
        ]
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["changed_files"] == ["mod.py"]
    assert payload["tests"] == ["tests/test_mod.py"]
