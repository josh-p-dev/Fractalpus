"""Polyglot repository onboarding and cold-start health validation.

Pure Python 3.10+ stdlib implementation for detecting language stacks in
single-language and multi-language monorepos, synthesizing `.ops/fractalpus.json`
overrides, fast-gate commands, and disjoint `owned_globs`, and validating
cold-repo health without false warnings.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from collections import deque
from pathlib import Path
from typing import Any, Callable

SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "target",
        "dist",
        "build",
        "__pycache__",
        ".pytest_cache",
        ".next",
        ".tox",
    }
)

_PYTHON_MANIFESTS: tuple[str, ...] = (
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "requirements.txt",
)


def _rel_root(root: Path, repo_path: Path) -> str:
    """Return POSIX-style relative path from repo_path, or '.' for the root."""
    rel = root.relative_to(repo_path)
    return "." if rel == Path(".") else rel.as_posix()


def _safe_read_text(path: Path) -> str:
    """Read UTF-8 text from *path*, returning empty string on failure."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _safe_read_json(path: Path) -> dict[str, Any]:
    """Parse JSON object from *path*, returning empty dict on failure."""
    text = _safe_read_text(path)
    if not text:
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


_PYTEST_IMPORT_RE = re.compile(
    r"^\s*(?:import\s+pytest\b|from\s+pytest\b)",
    re.MULTILINE,
)


def _is_python_test_filename(name: str) -> bool:
    return name.endswith(".py") and (
        name.startswith("test_") or name.endswith("_test.py")
    )


def _scan_python_tests(
    directory: Path,
    *,
    max_depth: int = 3,
    max_entries: int = 200,
) -> tuple[bool, bool]:
    """Return ``(has_python_tests, imports_pytest)`` for *directory* (bounded scan)."""
    has_tests = False
    imports_pytest = False
    visited = 0

    try:
        with os.scandir(directory) as it:
            for entry in it:
                visited += 1
                if visited > max_entries:
                    return has_tests, imports_pytest
                name = entry.name
                try:
                    if entry.is_file(follow_symlinks=False) and _is_python_test_filename(name):
                        has_tests = True
                        if _PYTEST_IMPORT_RE.search(_safe_read_text(Path(entry.path))[:8192]):
                            return True, True
                except OSError:
                    continue
    except OSError:
        pass

    tests_dir = directory / "tests"
    if not tests_dir.is_dir():
        return has_tests, imports_pytest

    queue: deque[tuple[Path, int]] = deque([(tests_dir, 0)])
    while queue and visited < max_entries:
        current, depth = queue.popleft()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    visited += 1
                    if visited > max_entries:
                        return has_tests, imports_pytest
                    name = entry.name
                    try:
                        if entry.is_file(follow_symlinks=False) and name.endswith(".py"):
                            if _is_python_test_filename(name) or name == "conftest.py":
                                has_tests = True
                            elif name != "__init__.py":
                                has_tests = True
                            if _PYTEST_IMPORT_RE.search(_safe_read_text(Path(entry.path))[:8192]):
                                return True, True
                        elif depth < max_depth and name not in SKIP_DIRS:
                            if entry.is_dir(follow_symlinks=False):
                                queue.append((Path(entry.path), depth + 1))
                    except OSError:
                        continue
        except OSError:
            continue

    return has_tests, imports_pytest


def _python_manifests_mention_pytest(directory: Path) -> bool:
    """Return True if any Python manifest/requirements file mentions pytest."""
    candidates: list[Path] = [
        directory / "pyproject.toml",
        directory / "setup.cfg",
        directory / "setup.py",
    ]
    try:
        candidates.extend(sorted(p for p in directory.glob("requirements*.txt") if p.is_file()))
    except OSError:
        pass
    for path in candidates:
        if path.is_file() and "pytest" in _safe_read_text(path).lower():
            return True
    return False


def detect_python_test_command(
    directory: Path,
    repo_path: Path | None = None,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> str:
    """Detect the preferred Python test command for *directory*.

    Prefers ``"python -m pytest"`` over ``"python -m unittest discover"`` when:
    1. ``"pytest"`` appears in ``pyproject.toml``, ``requirements*.txt``,
       ``setup.cfg``, or ``setup.py``.
    2. ``pytest.ini``, ``conftest.py``, or ``tests/conftest.py`` exists in
       *directory* (or *repo_path*).
    3. Any Python test file under ``tests/`` or root ``test_*.py`` / ``*_test.py``
       (bounded scan) imports ``pytest``.
    4. ``which_fn("pytest")`` is truthy AND Python test files exist.
    """
    base = Path(directory)
    if _python_manifests_mention_pytest(base):
        return "python -m pytest"

    marker_roots: list[Path] = [base]
    if repo_path is not None:
        rp = Path(repo_path)
        if rp != base:
            marker_roots.append(rp)
    for root in marker_roots:
        if (
            (root / "pytest.ini").is_file()
            or (root / "conftest.py").is_file()
            or (root / "tests" / "conftest.py").is_file()
        ):
            return "python -m pytest"

    has_tests, imports_pytest = _scan_python_tests(base)
    if imports_pytest:
        return "python -m pytest"
    if has_tests and which_fn("pytest"):
        return "python -m pytest"
    return "python -m unittest discover"


def _detect_python_stack(directory: Path, repo_path: Path) -> dict[str, Any] | None:
    """Detect a Python stack in *directory* if any Python manifest exists."""
    manifest_name: str | None = None
    for candidate in _PYTHON_MANIFESTS:
        if (directory / candidate).is_file():
            manifest_name = candidate
            break
    if manifest_name is None:
        return None

    pyproject_text = _safe_read_text(directory / "pyproject.toml").lower()
    req_text = _safe_read_text(directory / "requirements.txt").lower()
    combined = f"{pyproject_text}\n{req_text}"

    if (directory / "uv.lock").is_file() or "uv" in pyproject_text:
        pkg_manager = "uv"
    elif (directory / "poetry.lock").is_file() or "[tool.poetry]" in pyproject_text:
        pkg_manager = "poetry"
    else:
        pkg_manager = "pip"

    test_cmd = detect_python_test_command(directory, repo_path)

    if "ruff" in combined or (directory / "ruff.toml").is_file():
        lint_cmd = "ruff check ."
    elif "mypy" in combined or (directory / "mypy.ini").is_file():
        lint_cmd = "mypy ."
    else:
        lint_cmd = "python -m py_compile"

    build_cmd = "python -m build" if manifest_name == "pyproject.toml" else "python setup.py check"

    return {
        "language": "python",
        "root": _rel_root(directory, repo_path),
        "manifest": manifest_name,
        "package_manager": pkg_manager,
        "test_cmd": test_cmd,
        "lint_cmd": lint_cmd,
        "build_cmd": build_cmd,
    }


def _detect_js_ts_pkg_manager(directory: Path, repo_path: Path) -> str:
    """Infer Node/JS package manager from lockfiles in *directory* or *repo_path*."""
    lockfiles: tuple[tuple[str, str], ...] = (
        ("pnpm-lock.yaml", "pnpm"),
        ("yarn.lock", "yarn"),
        ("bun.lockb", "bun"),
        ("bun.lock", "bun"),
        ("package-lock.json", "npm"),
    )
    for search_dir in (directory, repo_path):
        for filename, manager in lockfiles:
            if (search_dir / filename).is_file():
                return manager
    return "npm"


def _detect_js_ts_stack(directory: Path, repo_path: Path) -> dict[str, Any] | None:
    """Detect a TypeScript or JavaScript stack in *directory*."""
    pkg_path = directory / "package.json"
    has_tsconfig = (directory / "tsconfig.json").is_file()
    if not pkg_path.is_file() and not has_tsconfig:
        return None

    pkg_data = _safe_read_json(pkg_path) if pkg_path.is_file() else {}
    scripts = pkg_data.get("scripts")
    scripts_dict = scripts if isinstance(scripts, dict) else {}

    deps: dict[str, Any] = {}
    for key in ("dependencies", "devDependencies", "peerDependencies"):
        section = pkg_data.get(key)
        if isinstance(section, dict):
            deps.update(section)

    is_ts = has_tsconfig or "typescript" in deps
    language = "typescript" if is_ts else "javascript"
    manifest = "package.json" if pkg_path.is_file() else "tsconfig.json"
    pkg_manager = _detect_js_ts_pkg_manager(directory, repo_path)
    run_prefix = f"{pkg_manager} run" if pkg_manager == "npm" else pkg_manager

    if "test" in scripts_dict:
        test_cmd = f"{pkg_manager} test"
    elif "vitest" in deps:
        test_cmd = f"{run_prefix} vitest run" if pkg_manager != "npm" else "npx vitest run"
    elif "jest" in deps:
        test_cmd = f"{run_prefix} jest" if pkg_manager != "npm" else "npx jest"
    else:
        test_cmd = f"{pkg_manager} test"

    if "lint" in scripts_dict:
        lint_cmd = f"{run_prefix} lint"
    elif is_ts:
        lint_cmd = "npx tsc --noEmit"
    else:
        lint_cmd = f"{run_prefix} lint"

    build_cmd = f"{run_prefix} build" if "build" in scripts_dict else ("npx tsc --noEmit" if is_ts else "")

    return {
        "language": language,
        "root": _rel_root(directory, repo_path),
        "manifest": manifest,
        "package_manager": pkg_manager,
        "test_cmd": test_cmd,
        "lint_cmd": lint_cmd,
        "build_cmd": build_cmd,
    }


def _detect_rust_stack(directory: Path, repo_path: Path) -> dict[str, Any] | None:
    """Detect a Rust stack in *directory*."""
    if not (directory / "Cargo.toml").is_file():
        return None
    return {
        "language": "rust",
        "root": _rel_root(directory, repo_path),
        "manifest": "Cargo.toml",
        "package_manager": "cargo",
        "test_cmd": "cargo test",
        "lint_cmd": "cargo clippy --all-targets",
        "build_cmd": "cargo build",
    }


def _detect_go_stack(directory: Path, repo_path: Path) -> dict[str, Any] | None:
    """Detect a Go stack in *directory*."""
    if not (directory / "go.mod").is_file():
        return None
    return {
        "language": "go",
        "root": _rel_root(directory, repo_path),
        "manifest": "go.mod",
        "package_manager": "go",
        "test_cmd": "go test ./...",
        "lint_cmd": "go vet ./...",
        "build_cmd": "go build ./...",
    }


def detect_polyglot_stacks(repo_path: Path) -> list[dict[str, Any]]:
    """Scan *repo_path* (including nested subpackages) for language stacks.

    Skips common build, cache, and dependency directories (`.git`,
    `node_modules`, `.venv`, `venv`, `target`, `dist`, `build`, `__pycache__`,
    `.pytest_cache`, `.next`, `.tox`).

    Returns one entry per detected stack/subpackage with keys:
    `language`, `root`, `manifest`, `package_manager`, `test_cmd`, `lint_cmd`,
    and `build_cmd`.
    """
    base = Path(repo_path).resolve()
    if not base.is_dir():
        return []

    stacks: list[dict[str, Any]] = []
    detectors = (
        _detect_python_stack,
        _detect_js_ts_stack,
        _detect_rust_stack,
        _detect_go_stack,
    )

    for dirpath, dirnames, _filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        current = Path(dirpath)
        for detector in detectors:
            entry = detector(current, base)
            if entry is not None:
                stacks.append(entry)

    return stacks


def _build_disjoint_globs(stacks: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Generate disjoint `owned_globs` templates per detected stack/subpackage."""
    globs: dict[str, list[str]] = {}
    lang_exts: dict[str, tuple[str, ...]] = {
        "python": ("*.py", "pyproject.toml", "requirements.txt"),
        "typescript": ("*.ts", "*.tsx", "package.json", "tsconfig.json"),
        "javascript": ("*.js", "*.jsx", "package.json"),
        "rust": ("*.rs", "Cargo.toml"),
        "go": ("*.go", "go.mod"),
    }

    for stack in stacks:
        root = stack["root"]
        lang = stack["language"]
        key = f"{lang}:{root}"
        prefix = "" if root == "." else f"{root}/"
        exts = lang_exts.get(lang, ("*",))
        globs[key] = [f"{prefix}**/{ext}" if ext.startswith("*.") else f"{prefix}{ext}" for ext in exts]

    return globs


def synthesize_ops_config(repo_path: Path) -> dict[str, Any]:
    """Synthesize `.ops/fractalpus.json` overrides, `fast_gates`, and `owned_globs`.

    Pure function with zero disk writes.
    """
    base = Path(repo_path).resolve()
    stacks = detect_polyglot_stacks(base)

    fast_gates: list[dict[str, str]] = []
    for stack in stacks:
        fast_gates.append(
            {
                "language": stack["language"],
                "root": stack["root"],
                "test": stack["test_cmd"],
                "lint": stack["lint_cmd"],
                "build": stack["build_cmd"],
            }
        )

    owned_globs = _build_disjoint_globs(stacks)
    languages = sorted({s["language"] for s in stacks})

    ops_config: dict[str, Any] = {
        "schema_version": 1,
        "polyglot": {
            "languages": languages,
            "stacks": stacks,
        },
        "fast_gates": fast_gates,
        "owned_globs": owned_globs,
    }
    return ops_config


def validate_cold_health(profile: dict[str, Any]) -> dict[str, Any]:
    """Validate a cold-repo onboarding profile with zero false WARNs.

    Clean cold repos (even when `.ops/` or `AGENTS.md` do not yet exist)
    return `{"ok": True, "warn_count": 0, "checks": [...]}`.
    """
    checks: list[dict[str, str]] = []
    warn_count = 0

    stacks = profile.get("stacks")
    if isinstance(stacks, list) and len(stacks) > 0:
        checks.append(
            {
                "name": "stacks_detected",
                "status": "PASS",
                "detail": f"Detected {len(stacks)} stack(s).",
            }
        )
    else:
        checks.append(
            {
                "name": "stacks_detected",
                "status": "PASS",
                "detail": "Cold repo with no language manifests yet (clean).",
            }
        )

    fast_gates = profile.get("fast_gates")
    if isinstance(fast_gates, list):
        checks.append(
            {
                "name": "fast_gates_synthesized",
                "status": "PASS",
                "detail": f"Synthesized {len(fast_gates)} fast-gate entry(s).",
            }
        )
    else:
        warn_count += 1
        checks.append(
            {
                "name": "fast_gates_synthesized",
                "status": "WARN",
                "detail": "Missing fast_gates list in profile.",
            }
        )

    disjoint_globs = profile.get("disjoint_globs")
    if isinstance(disjoint_globs, dict):
        checks.append(
            {
                "name": "disjoint_globs",
                "status": "PASS",
                "detail": f"Generated {len(disjoint_globs)} disjoint glob group(s).",
            }
        )
    else:
        warn_count += 1
        checks.append(
            {
                "name": "disjoint_globs",
                "status": "WARN",
                "detail": "Missing disjoint_globs mapping in profile.",
            }
        )

    return {
        "ok": warn_count == 0,
        "warn_count": warn_count,
        "checks": checks,
    }


def preview_onboarding(repo_path: Path) -> dict[str, Any]:
    """Return a dry-run onboarding preview for *repo_path* with zero disk writes."""
    base = Path(repo_path).resolve()
    ops_config = synthesize_ops_config(base)
    stacks = ops_config["polyglot"]["stacks"]
    fast_gates = ops_config["fast_gates"]
    disjoint_globs = ops_config["owned_globs"]

    profile: dict[str, Any] = {
        "repo_path": str(base),
        "stacks": stacks,
        "ops_config": ops_config,
        "fast_gates": fast_gates,
        "disjoint_globs": disjoint_globs,
    }
    profile["cold_health"] = validate_cold_health(profile)
    return profile


def apply_onboarding(repo_path: Path) -> Path:
    """Materialize `.ops/fractalpus.json` for *repo_path* and return its path."""
    base = Path(repo_path).resolve()
    ops_dir = base / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    target = ops_dir / "fractalpus.json"
    ops_config = synthesize_ops_config(base)
    target.write_text(json.dumps(ops_config, indent=2) + "\n", encoding="utf-8")
    return target
