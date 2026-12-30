"""Clean-room end-to-end 60-second onboarding crucible tests (#4608)."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.doctor_cells import hooks_canary

REPO_ROOT = Path(__file__).resolve().parents[1]
_FAILING_STATUSES = frozenset({"FAIL", "ERROR", "TIMED_OUT", "TIMEOUT"})
_REQUIRED_INIT_FILES = (
    ".ops/fractalpus.json",
    "AGENTS.md",
    ".ops/MISSION.json",
    ".ops/CURRENT.md",
    ".ops/fractalpus.lock.json",
)


def _clean_env() -> dict[str, str]:
    """Return a clean subprocess environment rooted at this checkout."""
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _write_stack_files(repo: Path, stack: str) -> None:
    """Populate a fresh repository directory with minimal real files for *stack*."""
    if stack == "python":
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "crucible-py"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n',
            encoding="utf-8",
        )
        (repo / "app.py").write_text(
            '"""Minimal Python app."""\n\n\ndef add(a: int, b: int) -> int:\n    return a + b\n',
            encoding="utf-8",
        )
        tests_dir = repo / "tests"
        tests_dir.mkdir(parents=True, exist_ok=True)
        (tests_dir / "test_app.py").write_text(
            "from app import add\n\n\ndef test_add() -> None:\n    assert add(1, 2) == 3\n",
            encoding="utf-8",
        )
    elif stack == "typescript":
        (repo / "package.json").write_text(
            json.dumps(
                {
                    "name": "crucible-ts",
                    "version": "0.1.0",
                    "private": True,
                    "type": "module",
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        (repo / "tsconfig.json").write_text(
            json.dumps(
                {
                    "compilerOptions": {
                        "target": "ES2022",
                        "module": "ESNext",
                        "strict": True,
                    },
                    "include": ["src"],
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        src_dir = repo / "src"
        src_dir.mkdir(parents=True, exist_ok=True)
        (src_dir / "index.ts").write_text(
            "export function add(a: number, b: number): number {\n  return a + b;\n}\n",
            encoding="utf-8",
        )
    elif stack == "rust":
        (repo / "Cargo.toml").write_text(
            '[package]\nname = "crucible-rs"\nversion = "0.1.0"\nedition = "2021"\n',
            encoding="utf-8",
        )
        src_dir = repo / "src"
        src_dir.mkdir(parents=True, exist_ok=True)
        (src_dir / "main.rs").write_text(
            'fn main() {\n    println!("ok");\n}\n',
            encoding="utf-8",
        )
    else:
        raise ValueError(f"Unsupported stack: {stack}")


def _init_git_repo(repo: Path, env: dict[str, str]) -> None:
    """Initialize a real git repository on ``main`` with an initial commit."""
    commands = (
        ["git", "init", "-b", "main"],
        ["git", "config", "user.email", "crucible@example.com"],
        ["git", "config", "user.name", "Crucible Runner"],
        ["git", "add", "."],
        ["git", "commit", "-m", "initial"],
    )
    for cmd in commands:
        proc = subprocess.run(
            cmd,
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, (
            f"Git command failed ({cmd}): stdout={proc.stdout!r} stderr={proc.stderr!r}"
        )


def _run_cli(args: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Execute ``python -m fractalpus <args>`` as a real subprocess."""
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )


def _extract_default_check_timeouts(doctor_cmd_path: Path) -> list[float]:
    """Extract numeric default values assigned to ``os.environ['FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S']``."""
    tree = ast.parse(doctor_cmd_path.read_text(encoding="utf-8"), filename=str(doctor_cmd_path))
    values: list[float] = []

    def _collect_floats(node: ast.AST) -> None:
        if isinstance(node, ast.Constant) and (
            isinstance(node.value, str)
            or (isinstance(node.value, (int, float)) and not isinstance(node.value, bool))
        ):
            values.append(float(node.value))
        elif isinstance(node, ast.IfExp):
            _collect_floats(node.body)
            _collect_floats(node.orelse)

    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Attribute)
                and isinstance(target.value.value, ast.Name)
                and target.value.value.id == "os"
                and target.value.attr == "environ"
                and isinstance(target.slice, ast.Constant)
                and target.slice.value == "FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S"
            ):
                _collect_floats(node.value)
    return values


@pytest.mark.parametrize("stack", ["python", "typescript", "rust"])
def test_onboarding_60s_crucible_clean_room(tmp_path: Path, stack: str) -> None:
    """Verify init, doctor, and status complete cleanly in under 60s for a fresh repo."""
    repo = tmp_path / f"repo-{stack}"
    repo.mkdir()
    plugins_dir = tmp_path / f"empty-plugins-{stack}"
    plugins_dir.mkdir()

    env = _clean_env()
    _write_stack_files(repo, stack)
    _init_git_repo(repo, env)

    t0 = time.perf_counter()

    init_proc = _run_cli(["init", str(repo), "-y"], cwd=repo, env=env)
    assert init_proc.returncode == 0, (
        f"init failed for {stack}: stdout={init_proc.stdout!r} stderr={init_proc.stderr!r}"
    )
    for rel_path in _REQUIRED_INIT_FILES:
        assert (repo / rel_path).exists(), f"Missing {rel_path} after init for {stack}"

    doctor_proc = _run_cli(
        ["doctor", "--repo", str(repo), "--plugins-dir", str(plugins_dir), "--json"],
        cwd=repo,
        env=env,
    )
    assert doctor_proc.returncode == 0, (
        f"doctor failed for {stack}: stdout={doctor_proc.stdout!r} stderr={doctor_proc.stderr!r}"
    )
    payload: dict[str, Any] = json.loads(doctor_proc.stdout)
    assert payload.get("ok") is True, f"doctor ok is not True for {stack}: {payload!r}"
    checks = payload.get("checks")
    assert isinstance(checks, list) and len(checks) > 0, (
        f"doctor returned no checks for {stack}: {payload!r}"
    )
    bad_checks = [
        c
        for c in checks
        if isinstance(c, dict)
        and (str(c.get("status", "")).upper() in _FAILING_STATUSES or c.get("timed_out") is True)
    ]
    assert not bad_checks, f"doctor reported failing/timed-out checks for {stack}: {bad_checks!r}"

    status_proc = _run_cli(["status", "--repo", str(repo)], cwd=repo, env=env)
    assert status_proc.returncode == 0, (
        f"status failed for {stack}: stdout={status_proc.stdout!r} stderr={status_proc.stderr!r}"
    )

    elapsed = time.perf_counter() - t0
    assert elapsed < 60.0, f"Onboarding crucible for {stack} took {elapsed:.2f}s (limit < 60.0s)"


def test_doctor_default_check_timeout_covers_hooks_canary_floor() -> None:
    """Verify doctor_cmd's default check timeout covers hooks_canary's internal floor."""
    floor = float(hooks_canary._STRIPPED_PATH_CANARY_TIMEOUT_FLOOR)
    doctor_cmd_path = REPO_ROOT / "fractalpus" / "commands" / "doctor_cmd.py"
    defaults = _extract_default_check_timeouts(doctor_cmd_path)
    assert defaults, (
        f"No default assignment for FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S found in {doctor_cmd_path}"
    )
    for timeout_s in defaults:
        assert timeout_s >= floor, (
            f"FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S default {timeout_s}s is below "
            f"hooks_canary._STRIPPED_PATH_CANARY_TIMEOUT_FLOOR ({floor}s)"
        )
