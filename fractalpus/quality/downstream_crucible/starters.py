# cli-only-intentional: reason=p0-zero-flash-touched-legacy expiry=2027-06-30
"""Starter repository generators for the Downstream Transfer Crucible."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SUPPORTED_STACKS: tuple[str, ...] = ("python", "typescript", "rust")

GIT_ENV_STRIP_KEYS: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CEILING_DIRECTORIES",
    "GIT_PREFIX",
)

_STACK_FILES: dict[str, dict[str, str]] = {
    "python": {
        "pyproject.toml": (
            "[build-system]\n"
            'requires = ["setuptools>=68"]\n'
            'build-backend = "setuptools.build_meta"\n'
            "\n"
            "[project]\n"
            'name = "sample-pkg"\n'
            'version = "0.1.0"\n'
            'description = "Minimal Python starter package"\n'
            'requires-python = ">=3.10"\n'
        ),
        "src/sample_pkg/__init__.py": (
            '"""Minimal sample package."""\n'
            "\n"
            "from .math_ops import add, multiply\n"
            "\n"
            '__all__ = ["add", "multiply"]\n'
        ),
        "src/sample_pkg/math_ops.py": (
            '"""Basic arithmetic helpers."""\n'
            "\n"
            "from __future__ import annotations\n"
            "\n"
            "\n"
            "def add(a: int, b: int) -> int:\n"
            '    """Return the sum of two integers."""\n'
            "    return a + b\n"
            "\n"
            "\n"
            "def multiply(a: int, b: int) -> int:\n"
            '    """Return the product of two integers."""\n'
            "    return a * b\n"
        ),
        "tests/test_math_ops.py": (
            '"""Unit tests for sample_pkg.math_ops."""\n'
            "\n"
            "from __future__ import annotations\n"
            "\n"
            "import unittest\n"
            "\n"
            "from sample_pkg.math_ops import add, multiply\n"
            "\n"
            "\n"
            "class MathOpsTests(unittest.TestCase):\n"
            "    def test_add(self) -> None:\n"
            "        self.assertEqual(add(2, 3), 5)\n"
            "\n"
            "    def test_multiply(self) -> None:\n"
            "        self.assertEqual(multiply(3, 4), 12)\n"
            "\n"
            "\n"
            'if __name__ == "__main__":\n'
            "    unittest.main()\n"
        ),
        ".gitignore": (
            "__pycache__/\n"
            "*.py[cod]\n"
            ".pytest_cache/\n"
            "dist/\n"
            "build/\n"
            "*.egg-info/\n"
        ),
    },
    "typescript": {
        "package.json": (
            "{\n"
            '  "name": "sample-ts-app",\n'
            '  "version": "0.1.0",\n'
            '  "private": true,\n'
            '  "type": "module",\n'
            '  "scripts": {\n'
            '    "build": "tsc",\n'
            '    "test": "node --test"\n'
            "  }\n"
            "}\n"
        ),
        "tsconfig.json": (
            "{\n"
            '  "compilerOptions": {\n'
            '    "target": "ES2022",\n'
            '    "module": "NodeNext",\n'
            '    "moduleResolution": "NodeNext",\n'
            '    "strict": true,\n'
            '    "outDir": "dist",\n'
            '    "rootDir": "src"\n'
            "  },\n"
            '  "include": ["src/**/*.ts"]\n'
            "}\n"
        ),
        "src/index.ts": (
            "export function add(a: number, b: number): number {\n"
            "  return a + b;\n"
            "}\n"
            "\n"
            "export function multiply(a: number, b: number): number {\n"
            "  return a * b;\n"
            "}\n"
        ),
        "tests/index.test.ts": (
            'import assert from "node:assert/strict";\n'
            'import test from "node:test";\n'
            'import { add, multiply } from "../src/index.js";\n'
            "\n"
            'test("add returns sum", () => {\n'
            "  assert.equal(add(2, 3), 5);\n"
            "});\n"
            "\n"
            'test("multiply returns product", () => {\n'
            "  assert.equal(multiply(3, 4), 12);\n"
            "});\n"
        ),
        ".gitignore": (
            "node_modules/\n"
            "dist/\n"
            "*.log\n"
        ),
    },
    "rust": {
        "Cargo.toml": (
            "[package]\n"
            'name = "sample_rs"\n'
            'version = "0.1.0"\n'
            'edition = "2021"\n'
        ),
        "src/lib.rs": (
            "pub fn add(a: i64, b: i64) -> i64 {\n"
            "    a + b\n"
            "}\n"
            "\n"
            "pub fn multiply(a: i64, b: i64) -> i64 {\n"
            "    a * b\n"
            "}\n"
        ),
        "tests/integration_test.rs": (
            "use sample_rs::{add, multiply};\n"
            "\n"
            "#[test]\n"
            "fn test_add() {\n"
            "    assert_eq!(add(2, 3), 5);\n"
            "}\n"
            "\n"
            "#[test]\n"
            "fn test_multiply() {\n"
            "    assert_eq!(multiply(3, 4), 12);\n"
            "}\n"
        ),
        ".gitignore": (
            "/target/\n"
            "Cargo.lock\n"
        ),
    },
}

_PROBE_SPECS: dict[str, tuple[str, str, str]] = {
    "python": (
        "src/sample_pkg/crucible_probe.py",
        (
            '"""Probe module staged during crucible verification."""\n'
            "\n"
            "from __future__ import annotations\n"
            "\n"
            "\n"
            "def probe_status() -> str:\n"
            '    return "ok"\n'
        ),
        "tests/test_math_ops.py",
    ),
    "typescript": (
        "src/crucible_probe.ts",
        (
            "export function probeStatus(): string {\n"
            '  return "ok";\n'
            "}\n"
        ),
        "tests/index.test.ts",
    ),
    "rust": (
        "src/crucible_probe.rs",
        (
            "pub fn probe_status() -> &'static str {\n"
            '    "ok"\n'
            "}\n"
        ),
        "tests/integration_test.rs",
    ),
}


def normalize_stack_name(stack: str) -> str:
    """Normalize and validate a starter stack name."""
    norm = stack.strip().lower()
    if norm not in SUPPORTED_STACKS:
        supported = ", ".join(SUPPORTED_STACKS)
        raise ValueError(f"Unsupported stack {stack!r}; expected one of: {supported}")
    return norm


def _resolve_avoid_root(repo_root_to_avoid: Path | None) -> Path | None:
    if repo_root_to_avoid is not None:
        return Path(repo_root_to_avoid).resolve()
    candidate = Path(__file__).resolve().parents[3]
    if (candidate / "pyproject.toml").is_file() and (
        candidate / "fractalpus" / "_build_backend.py"
    ).is_file():
        return candidate
    return None


def _is_same_or_inside(path: Path, root: Path) -> bool:
    resolved_path = path.resolve()
    resolved_root = root.resolve()
    return resolved_path == resolved_root or resolved_path.is_relative_to(resolved_root)


def sanitize_git_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a copy of *env* with git location/override variables stripped."""
    source = os.environ if env is None else env
    strip_keys = {k.upper() for k in GIT_ENV_STRIP_KEYS}
    return {k: v for k, v in source.items() if k.upper() not in strip_keys}


def verify_git_toplevel_inside(
    cwd: Path, expected_root: Path, *, env: Mapping[str, str] | None = None
) -> Path:
    """Verify git's resolved toplevel for *cwd* stays inside *expected_root*."""
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=str(cwd),
        env=sanitize_git_env(env),
        check=True,
        capture_output=True,
        text=True,
        **windows_silent_subprocess_kwargs(),
    )
    raw = result.stdout.strip()
    if not raw:
        raise RuntimeError(
            f"Git toplevel {raw!r} escaped expected starter root {expected_root.resolve()}"
        )
    toplevel = Path(raw).resolve()
    if not _is_same_or_inside(toplevel, expected_root):
        raise RuntimeError(
            f"Git toplevel {toplevel} escaped expected starter root {expected_root.resolve()}"
        )
    return toplevel


def _run_git(
    cwd: Path, *args: str, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=sanitize_git_env(env),
        check=True,
        capture_output=True,
        text=True,
        **windows_silent_subprocess_kwargs(),
    )


def create_starter_repo(
    stack: str,
    *,
    base_dir: str | Path | None = None,
    repo_root_to_avoid: Path | None = None,
) -> Path:
    """Create an isolated temporary git repository for the requested stack."""
    norm = normalize_stack_name(stack)
    avoid_root = _resolve_avoid_root(repo_root_to_avoid)

    if (
        base_dir is not None
        and avoid_root is not None
        and _is_same_or_inside(Path(base_dir), avoid_root)
    ):
        raise RuntimeError(
            f"Refusing to create starter repo inside protected root: {avoid_root}"
        )

    starter_root = Path(
        tempfile.mkdtemp(
            prefix=f"fractalpus-crucible-{norm}-",
            dir=str(base_dir) if base_dir is not None else None,
        )
    )

    if avoid_root is not None and _is_same_or_inside(starter_root, avoid_root):
        shutil.rmtree(starter_root, ignore_errors=True)
        raise RuntimeError(
            f"Created starter repo unexpectedly landed inside protected root: {avoid_root}"
        )

    try:
        for rel_path, content in _STACK_FILES[norm].items():
            file_path = starter_root / rel_path
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_text(content, encoding="utf-8", newline="\n")

        git_env = sanitize_git_env()
        _run_git(starter_root, "init", "-b", "main", env=git_env)
        verify_git_toplevel_inside(starter_root, starter_root, env=git_env)
        _run_git(starter_root, "config", "core.autocrlf", "false", env=git_env)
        _run_git(starter_root, "config", "user.name", "Crucible Bot", env=git_env)
        _run_git(starter_root, "config", "user.email", "crucible@example.invalid", env=git_env)
        _run_git(starter_root, "add", "-A", env=git_env)
        _run_git(starter_root, "commit", "-m", "chore: initial starter repo", env=git_env)
    except Exception:
        shutil.rmtree(starter_root, ignore_errors=True)
        raise

    return starter_root


def stage_change_for_stack(
    starter_root: Path, stack: str
) -> tuple[str, list[list[str]]]:
    """Write a clean probe file for the stack and return its path and disjoint cones."""
    norm = normalize_stack_name(stack)
    rel_path, content, test_rel_path = _PROBE_SPECS[norm]
    probe_path = Path(starter_root) / rel_path
    probe_path.parent.mkdir(parents=True, exist_ok=True)
    probe_path.write_text(content, encoding="utf-8", newline="\n")
    return rel_path, [[rel_path], [test_rel_path]]
