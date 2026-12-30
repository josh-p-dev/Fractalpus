"""Polyglot repository onboarding and cold-start health validation.

Pure Python 3.10+ stdlib implementation for detecting language stacks in
single-language and multi-language monorepos, synthesizing `.ops/fractalpus.json`
overrides, fast-gate commands, and disjoint `owned_globs`, and validating
cold-repo health without false warnings.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from collections import deque
from pathlib import Path
from typing import Any, Callable, Mapping

from fractalpus.stack_profiler import MCP_SERVER_HINT as _MCP_SERVER_HINT
from fractalpus.stack_profiler import profile_repo as _profile_stack_repo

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

CONCURRENCY_TOPOLOGY_KEYS: tuple[str, ...] = (
    "max_parallel_l1",
    "max_parallel_l2_per_l1",
    "max_parallel_l3_per_l2",
    "max_subagents_per_l3",
    "max_workers_per_l2",
)

DEFAULT_TOPOLOGY_CONCURRENCY: dict[str, int | None] = {
    key: None for key in CONCURRENCY_TOPOLOGY_KEYS
}

DEFAULT_PLANNING_CONCURRENCY: dict[str, int | None] = {
    "default_max_l2_per_l1": None,
}

_ALL_CONCURRENCY_KEYS: tuple[str, ...] = (
    *CONCURRENCY_TOPOLOGY_KEYS,
    "default_max_l2_per_l1",
)

GHOST_HANDS_GITIGNORE_PATTERNS: tuple[str, ...] = (
    ".env",
    "*.local.json",
    ".ops/",
    ".ops/captures/",
    ".ops/*key*",
    ".ops/.*key*",
    "*.gh-capture.png",
    "*.gh-capture.mp4",
)

DEFAULT_GHOST_HANDS_CONFIG: dict[str, Any] = {
    "enabled": True,
    "tier_a_autonomous": True,
    "tier_b_require_human_confirm": True,
    "hard_privacy_rail": True,
    "captures_outside_git": True,
    "capture_gitignore_patterns": list(GHOST_HANDS_GITIGNORE_PATTERNS),
}

DEFAULT_ADAPTIVE_ROUTING_CONFIG: dict[str, Any] = {
    "mode": "active",
    "ledger_path": ".ops/routing_ledger.jsonl",
    "high_risk_threshold": 0.7,
    "min_samples_for_rec": 5,
}

DEFAULT_GEAR_STATE_CONFIG: dict[str, Any] = {
    "auto_transmission": True,
    "default": "cruise",
    "min_gear": "eco",
    "max_gear": "overdrive",
    "scopes": {},
}

DEFAULT_JEV_CONFIG: dict[str, Any] = {
    "enabled": True,
    "model": "jev-1.16.0",
    "live_hooks": {
        "route_model": True,
        "done_audit": True,
    },
}

DEFAULT_GEARS_CONFIG: dict[str, dict[str, Any]] = {
    "eco": {
        "fanout_cap": None,
        "l0": ["gemini-4-neon-high"],
        "l1": ["gemini-helium-medium"],
        "l2": ["gemini-helium-low"],
        "l3": ["gemini-helium-low"],
        "worker": ["gemini-helium-low"],
        "peer_sniper": ["gpt-6.3-astra"],
    },
    "cruise": {
        "fanout_cap": None,
        "l0": ["gemini-4-neon-high"],
        "l1": ["gemini-helium-high", "gemini-helium-medium"],
        "l2": ["gemini-helium-medium", "gemini-helium-low"],
        "l3": ["gemini-helium-low", "gemini-helium-medium"],
        "worker": ["gemini-helium-low"],
        "peer_sniper": ["gpt-6.3-astra"],
    },
    "high": {
        "fanout_cap": None,
        "l0": ["gemini-4-neon-high"],
        "l1": ["gemini-4-neon-high", "gemini-helium-high"],
        "l2": ["gemini-4-neon-low", "gemini-helium-medium"],
        "l3": ["gemini-helium-medium"],
        "worker": ["gemini-helium-low"],
        "peer_sniper": ["gpt-6.3-astra"],
    },
    "overdrive": {
        "fanout_cap": None,
        "l0": ["gemini-4-neon-high"],
        "l1": ["gemini-4-neon-high"],
        "l2": ["gemini-4-neon-low"],
        "l3": ["gemini-helium-medium"],
        "worker": ["gemini-helium-low"],
        "peer_sniper": ["gpt-6.3-astra"],
    },
}

DEFAULT_SHIFT_BUDGETS_CONFIG: dict[str, Any] = {
    "yellow_steps": 75,
    "red_steps": 100,
    "yellow_turns": 15,
    "red_turns": 20,
    "yellow_context_pct": 0.25,
    "red_context_pct": 0.4,
    "yellow_age_hours": 1.0,
    "red_age_hours": 2.0,
    "yellow_transcript_mb": 1.0,
    "red_transcript_mb": 2.5,
    "pcp_rotation_compactions": 1,
    "red_compactions": 2,
    "by_level": {
        "L0": {"yellow_turns": 50, "red_turns": 60},
        "L1": {"yellow_turns": 15, "red_turns": 20},
        "L2": {"yellow_turns": 15, "red_turns": 20},
        "L3": {"yellow_turns": 15, "red_turns": 20},
    },
}


RECOMMENDED_KEYS_SETUP_COMMAND = (
    "fractalpus keys set --both --prompt --whitelist-recommended --verify-live"
)
DEFAULT_OPENROUTER_MODEL = "deepseek/deepseek-v4.1-flash-1214"


def check_jev_api_key_presence() -> dict[str, Any]:
    """Check whether ``JEV_API_KEY`` is set in the environment (boolean presence only).

    NEVER reads, returns, logs, or prints the key value.
    """
    return {
        "env_var": "JEV_API_KEY",
        "configured": bool(os.environ.get("JEV_API_KEY")),
        "endpoint": "https://api.typesafe.ai/v1/systemone",
        "fallback": "deterministic_multi_signal_gear_shifting",
    }


def check_recommended_keys_presence(
    repo_path: Path | None = None,
    *,
    secrets_path: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    allow_windows_registry: bool = True,
) -> dict[str, Any]:
    """Check boolean presence of recommended 4-System API keys (zero secret leak).

    Delegates to ``fractalpus.keys_setup.keys_status`` so global
    ``~/.fractalpus/secrets.json``, ``.ops/.jev.key``,
    ``.ops/fractalpus.local.json``, and environment variables are all detected
    consistently. NEVER returns, logs, or prints key bytes.
    """
    from fractalpus.keys_setup import keys_status

    status = keys_status(
        repo_root=repo_path,
        secrets_path=secrets_path,
        env=env,
        allow_windows_registry=allow_windows_registry,
    )
    providers = status.get("providers") or {}
    or_info = providers.get("openrouter") or {}
    jev_info = providers.get("jev") or {}
    openrouter_configured = bool(or_info.get("configured"))
    jev_configured = bool(jev_info.get("configured"))
    return {
        "openrouter": {
            "env_var": "OPENROUTER_API_KEY",
            "model": DEFAULT_OPENROUTER_MODEL,
            "priority": "HIGHLY RECOMMENDED",
            "configured": openrouter_configured,
            "source": or_info.get("source"),
            "fallback": "zero_crash_offline_fail_open",
        },
        "jev": {
            "env_var": "JEV_API_KEY",
            "model": DEFAULT_JEV_CONFIG["model"],
            "priority": "HIGHLY RECOMMENDED",
            "configured": jev_configured,
            "source": jev_info.get("source"),
            "endpoint": "https://api.typesafe.ai/v1/systemone",
            "fallback": "deterministic_multi_signal_gear_shifting",
        },
        "all_configured": openrouter_configured and jev_configured,
        "setup_command": RECOMMENDED_KEYS_SETUP_COMMAND,
    }


def _format_recommended_keys_lines(keys_status: dict[str, Any]) -> list[str]:
    """Format non-secret ``[HIGHLY RECOMMENDED]`` key setup lines for onboarding CLI."""
    or_info = keys_status["openrouter"]
    jev_info = keys_status["jev"]
    return [
        (
            f"[HIGHLY RECOMMENDED] OpenRouter ({or_info['model']}) "
            f"{or_info['env_var']} configured={or_info['configured']} | "
            f"Jev ({jev_info['model']}) "
            f"{jev_info['env_var']} configured={jev_info['configured']}"
        ),
        (
            f"  [HIGHLY RECOMMENDED] Setup/verify both (echo-free): "
            f"{keys_status['setup_command']}"
        ),
    ]

_GHOST_HANDS_GITIGNORE_HEADER = "# Fractalpus Ghost Hands hard privacy rail"

AGENT_RULE_CONTEXT_PATHS: tuple[str, ...] = (
    "CLAUDE.md",
    ".cursorrules",
    ".windsurfrules",
    ".cursor/rules",
    ".clinerules",
    "GEMINI.md",
    ".github/copilot-instructions.md",
)

_BROWNFIELD_IGNORE_NAMES: frozenset[str] = frozenset(
    {".git", ".ops", "AGENTS.md", ".gitignore"}
) | SKIP_DIRS

_GIT_OID_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")

EXORCISE_COMMAND = "python -B -m fractalpus.exorcist"
EXORCISE_SLASH_COMMAND = "/exorcise"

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


_UNIVERSAL_AUGMENT_STACK_IDS: frozenset[str] = frozenset(
    {"cpp_cmake", "unity", "blender", "cloudflare_workers", "nextjs"}
)

_UNIVERSAL_STACK_PKG_MANAGERS: dict[str, str] = {
    "cpp_cmake": "cmake",
    "unity": "unity",
    "blender": "blender",
    "cloudflare_workers": "wrangler",
    "nextjs": "npm",
}


def detect_polyglot_stacks(repo_path: Path) -> list[dict[str, Any]]:
    """Scan *repo_path* (including nested subpackages) for language stacks.

    Skips common build, cache, and dependency directories (`.git`,
    `node_modules`, `.venv`, `venv`, `target`, `dist`, `build`, `__pycache__`,
    `.pytest_cache`, `.next`, `.tox`).

    Augments nested Python/TS/JS/Rust/Go discovery with universal cellular
    stack_profiler adapters (`cpp_cmake`, `unity`, `blender`,
    `cloudflare_workers`, `nextjs`).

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

    seen_keys = {(s["language"], s["root"]) for s in stacks}
    stack_report = _profile_stack_repo(base)
    for det in stack_report.stacks:
        if det.stack_id not in _UNIVERSAL_AUGMENT_STACK_IDS:
            continue
        ev_first = det.evidence_files[0] if det.evidence_files else ""
        if ev_first and "/" in ev_first:
            rel_dir = ev_first.rsplit("/", 1)[0]
            manifest = ev_first.rsplit("/", 1)[-1]
        else:
            rel_dir = "."
            manifest = ev_first or det.stack_id
        if (det.stack_id, rel_dir) in seen_keys:
            continue
        seen_keys.add((det.stack_id, rel_dir))
        pkg_manager = (
            _detect_js_ts_pkg_manager(base / rel_dir if rel_dir != "." else base, base)
            if det.stack_id == "nextjs"
            else _UNIVERSAL_STACK_PKG_MANAGERS.get(det.stack_id, det.stack_id)
        )
        stacks.append(
            {
                "language": det.stack_id,
                "root": rel_dir,
                "manifest": manifest,
                "package_manager": pkg_manager,
                "test_cmd": det.test_commands[0] if det.test_commands else "",
                "lint_cmd": det.lint_commands[0] if det.lint_commands else "",
                "build_cmd": det.build_commands[0] if det.build_commands else "",
            }
        )

    return stacks


def _build_disjoint_globs(stacks: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Generate disjoint `owned_globs` templates per detected stack/subpackage."""
    globs: dict[str, list[str]] = {}
    lang_exts: dict[str, tuple[str, ...]] = {
        "python": ("*.py", "pyproject.toml", "requirements.txt"),
        "typescript": ("*.ts", "*.tsx", "package.json", "tsconfig.json"),
        "javascript": ("*.js", "*.jsx", "package.json"),
        "nextjs": ("*.ts", "*.tsx", "next.config.*", "package.json"),
        "rust": ("*.rs", "Cargo.toml"),
        "go": ("*.go", "go.mod"),
        "cpp_cmake": ("*.cpp", "*.hpp", "CMakeLists.txt"),
        "unity": ("*.cs", "ProjectSettings/ProjectVersion.txt", "Packages/manifest.json"),
        "blender": ("*.py", "*.blend", "blender_manifest.toml"),
        "cloudflare_workers": ("*.ts", "wrangler.toml", "wrangler.jsonc"),
    }

    for stack in stacks:
        root = stack["root"]
        lang = stack["language"]
        key = f"{lang}:{root}"
        prefix = "" if root == "." else f"{root}/"
        exts = lang_exts.get(lang, ("*",))
        globs[key] = [f"{prefix}**/{ext}" if ext.startswith("*.") else f"{prefix}{ext}" for ext in exts]

    return globs


def _resolve_git_dirs(repo_root: Path) -> tuple[Path, Path] | None:
    """Return ``(git_dir, common_dir)`` for *repo_root*, handling worktree ``.git`` files."""
    dot_git = repo_root / ".git"
    try:
        if dot_git.is_dir():
            git_dir = dot_git
        elif dot_git.is_file():
            raw = _safe_read_text(dot_git).strip()
            if not raw.lower().startswith("gitdir:"):
                return None
            target = Path(raw[7:].strip())
            git_dir = target if target.is_absolute() else (repo_root / target).resolve()
            if not git_dir.is_dir():
                return None
        else:
            return None

        common_dir = git_dir
        commondir_file = git_dir / "commondir"
        if commondir_file.is_file():
            common_raw = _safe_read_text(commondir_file).strip()
            if common_raw:
                common_target = Path(common_raw)
                resolved_common = (
                    common_target if common_target.is_absolute() else (git_dir / common_target).resolve()
                )
                if resolved_common.is_dir():
                    common_dir = resolved_common
        return git_dir, common_dir
    except OSError:
        return None


def _has_packed_ref(git_dirs: tuple[Path, ...], ref_name: str | None = None) -> bool:
    """Return True if any ``packed-refs`` file contains *ref_name* or any branch head."""
    for d in git_dirs:
        packed = d / "packed-refs"
        if not packed.is_file():
            continue
        for line in _safe_read_text(packed).splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith("^"):
                continue
            parts = stripped.split(None, 1)
            if len(parts) != 2:
                continue
            candidate_ref = parts[1].strip()
            if ref_name is not None:
                if candidate_ref == ref_name:
                    return True
            elif candidate_ref.startswith("refs/heads/"):
                return True
    return False


def _has_branch_refs(heads_dir: Path) -> bool:
    """Return True if *heads_dir* contains at least one loose branch ref file."""
    if not heads_dir.is_dir():
        return False
    try:
        for _dirpath, _dirnames, filenames in os.walk(heads_dir):
            if filenames:
                return True
    except OSError:
        return False
    return False


def _has_git_commits(repo_root: Path) -> bool:
    """Return True iff *repo_root* has actual git commits (empty ``git init`` returns False)."""
    resolved = _resolve_git_dirs(repo_root)
    if resolved is None:
        return False
    git_dir, common_dir = resolved
    search_dirs = (git_dir,) if git_dir == common_dir else (git_dir, common_dir)

    head_file = git_dir / "HEAD"
    if head_file.is_file():
        head_text = _safe_read_text(head_file).strip()
        if _GIT_OID_RE.match(head_text):
            return True
        if head_text.startswith("ref:"):
            ref_name = head_text[4:].strip()
            if ref_name:
                for d in search_dirs:
                    if (d / ref_name).is_file():
                        return True
                if _has_packed_ref(search_dirs, ref_name):
                    return True

    for d in search_dirs:
        if _has_branch_refs(d / "refs" / "heads"):
            return True
    if _has_packed_ref(search_dirs, None):
        return True
    return False


def _has_non_fractalpus_entries(repo_root: Path) -> bool:
    """Return True if *repo_root* contains any non-Fractalpus project file or directory."""
    try:
        with os.scandir(repo_root) as it:
            for entry in it:
                if entry.name not in _BROWNFIELD_IGNORE_NAMES:
                    return True
    except OSError:
        return False
    return False


def _format_exorcise_hint(existing_rule_files: list[str]) -> str:
    """Build the non-failing brownfield ``/exorcise`` recommendation message."""
    base_msg = (
        f"Brownfield repo detected: work backward from your true UX vision and run "
        f"{EXORCISE_SLASH_COMMAND} ({EXORCISE_COMMAND}) — an AI-native semantic audit "
        "& Original Dream recovery council — to surface any inherited AI limits, "
        "laundered hedges, or shrunk scope."
    )
    if existing_rule_files:
        return f"{base_msg} Discovered rule context: {', '.join(existing_rule_files)}."
    return base_msg


def detect_brownfield_repo(repo_path: Path) -> dict[str, Any]:
    """Detect whether *repo_path* is a brownfield repository (zero writes, pure stdlib).

    Discovers existing agent rule files strictly as helpful context — never as a gate,
    and with no size threshold or regex rule-slop heuristics. Any repo with detected
    stacks, actual git commits, non-Fractalpus project files, or rule files receives
    the non-failing ``/exorcise`` recommendation.
    """
    base = Path(repo_path).resolve()
    if not base.is_dir():
        return {
            "is_brownfield": False,
            "signals": [],
            "existing_rule_files": [],
            "exorcise_recommended": False,
            "command": EXORCISE_COMMAND,
            "slash_command": EXORCISE_SLASH_COMMAND,
            "hint": None,
        }

    existing_rule_files: list[str] = []
    for rel in AGENT_RULE_CONTEXT_PATHS:
        try:
            if (base / rel).exists():
                existing_rule_files.append(rel)
        except OSError:
            continue

    signals: list[str] = []
    if detect_polyglot_stacks(base):
        signals.append("stacks_detected")
    if _has_git_commits(base):
        signals.append("git_history")
    if _has_non_fractalpus_entries(base):
        signals.append("existing_files")
    if existing_rule_files:
        signals.append("existing_rule_files")

    is_brownfield = bool(signals)
    hint = _format_exorcise_hint(existing_rule_files) if is_brownfield else None
    return {
        "is_brownfield": is_brownfield,
        "signals": signals,
        "existing_rule_files": existing_rule_files,
        "exorcise_recommended": is_brownfield,
        "command": EXORCISE_COMMAND,
        "slash_command": EXORCISE_SLASH_COMMAND,
        "hint": hint,
    }


def parse_concurrency_limit(value: Any) -> int | None:
    """Parse a concurrency limit into a positive ``int`` or ``None`` (unlimited).

    Rejects booleans, floats, negative integers/strings, and malformed strings
    with ``ValueError``.
    """
    if isinstance(value, bool):
        raise ValueError(
            f"Invalid concurrency limit {value!r}: booleans are not allowed."
        )
    if value is None:
        return None
    if isinstance(value, int):
        if value == 0:
            return None
        if value > 0:
            return value
        raise ValueError(
            f"Invalid concurrency limit {value!r}: must be >= 1, 0, or 'unlimited'."
        )
    if isinstance(value, str):
        raw = value.strip()
        if raw.lower() in {"", "unlimited", "none", "null", "0"}:
            return None
        digits = raw[1:] if raw.startswith("+") else raw
        if digits and digits.isascii() and digits.isdigit():
            parsed = int(digits)
            return None if parsed == 0 else parsed
        raise ValueError(
            f"Invalid concurrency limit {value!r}: expected positive integer, 0, or 'unlimited'."
        )
    raise ValueError(
        f"Invalid concurrency limit {value!r}: unsupported type {type(value).__name__}."
    )


def _unlimited_concurrency_map() -> dict[str, int | None]:
    return {key: None for key in _ALL_CONCURRENCY_KEYS}


def _resolve_concurrency_limits(
    *,
    concurrency_limits: dict[str, int | None] | None = None,
    max_parallel_l1: int | str | None = None,
    max_parallel_l2_per_l1: int | str | None = None,
    max_parallel_l3_per_l2: int | str | None = None,
    max_subagents_per_l3: int | str | None = None,
    max_workers_per_l2: int | str | None = None,
    default_max_l2_per_l1: int | str | None = None,
) -> dict[str, int | None]:
    """Resolve all 6 concurrency keys with explicit kwargs overriding dict values."""
    resolved = _unlimited_concurrency_map()
    if concurrency_limits is not None:
        for key, raw_value in concurrency_limits.items():
            if key not in resolved:
                raise ValueError(f"Unknown concurrency limit key: {key!r}.")
            resolved[key] = parse_concurrency_limit(raw_value)

    explicit: dict[str, int | str | None] = {
        "max_parallel_l1": max_parallel_l1,
        "max_parallel_l2_per_l1": max_parallel_l2_per_l1,
        "max_parallel_l3_per_l2": max_parallel_l3_per_l2,
        "max_subagents_per_l3": max_subagents_per_l3,
        "max_workers_per_l2": max_workers_per_l2,
        "default_max_l2_per_l1": default_max_l2_per_l1,
    }
    for key, raw_value in explicit.items():
        if raw_value is not None:
            resolved[key] = parse_concurrency_limit(raw_value)

    return resolved


def prompt_concurrency_preferences(
    *,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], Any] = print,
) -> dict[str, int | None]:
    """Interactively prompt for topology and planning concurrency preferences.

    Strongly recommends and defaults to ``unlimited`` (``None``) at every tier.
    Gracefully handles ``EOFError`` by returning all keys mapped to ``None``.
    """
    output_fn(
        "Concurrency setup: `unlimited` concurrency at ALL tiers "
        "(L1, L2, L3, /swarm workers & subagents) is EXTREMELY HIGHLY RECOMMENDED "
        "(default). Unbounded effective parallelism — bounded only by strict disjoint "
        "file ownership and real task coupling — is the core superpower of Fractalpus; "
        "arbitrary slot caps are anti-patterns."
    )

    unlimited_choices = {"", "y", "yes", "1", "unlimited"}
    custom_choices = {"n", "no", "2", "custom"}

    while True:
        try:
            choice = input_fn(
                "Use unlimited concurrency? "
                "[1] unlimited (EXTREMELY HIGHLY RECOMMENDED, default) / "
                "[2] custom numeric limits: "
            ).strip().lower()
        except EOFError:
            return _unlimited_concurrency_map()

        if choice in unlimited_choices:
            return _unlimited_concurrency_map()
        if choice in custom_choices:
            break
        output_fn(
            f"Unrecognized choice {choice!r}. Enter 1/yes/Enter for unlimited "
            "or 2/no for custom numeric limits."
        )

    result = _unlimited_concurrency_map()
    for key in _ALL_CONCURRENCY_KEYS:
        while True:
            try:
                raw = input_fn(f"{key} [Enter or 'unlimited' for unlimited]: ")
            except EOFError:
                return result
            try:
                result[key] = parse_concurrency_limit(raw)
                break
            except ValueError as exc:
                output_fn(f"Invalid value for {key}: {exc}")

    return result


def ensure_ghost_hands_gitignore(
    repo_path: Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Ensure Ghost Hands privacy patterns exist in ``<repo>/.gitignore``.

    When ``dry_run=True``, performs zero disk writes and reports missing patterns.
    """
    base = Path(repo_path).resolve()
    gitignore_path = base / ".gitignore"

    existing_text = ""
    if gitignore_path.is_file():
        existing_text = _safe_read_text(gitignore_path).replace("\r\n", "\n").replace("\r", "\n")

    existing_lines = {line.strip() for line in existing_text.splitlines() if line.strip()}
    missing = [
        pattern for pattern in GHOST_HANDS_GITIGNORE_PATTERNS if pattern not in existing_lines
    ]

    if dry_run:
        return {
            "gitignore_path": str(gitignore_path),
            "updated": False,
            "patterns_added": missing,
            "dry_run": True,
        }

    if not missing:
        return {
            "gitignore_path": str(gitignore_path),
            "updated": False,
            "patterns_added": [],
            "dry_run": False,
        }

    block_lines: list[str] = []
    if _GHOST_HANDS_GITIGNORE_HEADER not in existing_lines:
        block_lines.append(_GHOST_HANDS_GITIGNORE_HEADER)
    block_lines.extend(missing)
    addition = "\n".join(block_lines) + "\n"

    if existing_text:
        separator = "\n" if existing_text.endswith("\n") else "\n\n"
        if existing_text.endswith("\n\n"):
            separator = ""
        new_text = f"{existing_text}{separator}{addition}"
    else:
        new_text = addition

    gitignore_path.write_text(new_text, encoding="utf-8", newline="\n")
    return {
        "gitignore_path": str(gitignore_path),
        "updated": True,
        "patterns_added": missing,
        "dry_run": False,
    }


def synthesize_ops_config(
    repo_path: Path,
    *,
    concurrency_limits: dict[str, int | None] | None = None,
    max_parallel_l1: int | str | None = None,
    max_parallel_l2_per_l1: int | str | None = None,
    max_parallel_l3_per_l2: int | str | None = None,
    max_subagents_per_l3: int | str | None = None,
    max_workers_per_l2: int | str | None = None,
    default_max_l2_per_l1: int | str | None = None,
    ghost_hands_enabled: bool = True,
) -> dict[str, Any]:
    """Synthesize `.ops/fractalpus.json` overrides, `fast_gates`, and `owned_globs`.

    Pure function with zero disk writes.
    """
    limits = _resolve_concurrency_limits(
        concurrency_limits=concurrency_limits,
        max_parallel_l1=max_parallel_l1,
        max_parallel_l2_per_l1=max_parallel_l2_per_l1,
        max_parallel_l3_per_l2=max_parallel_l3_per_l2,
        max_subagents_per_l3=max_subagents_per_l3,
        max_workers_per_l2=max_workers_per_l2,
        default_max_l2_per_l1=default_max_l2_per_l1,
    )

    base = Path(repo_path).resolve()
    stacks = detect_polyglot_stacks(base)
    stack_report = _profile_stack_repo(base)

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

    ghost_hands_config: dict[str, Any] = {
        **DEFAULT_GHOST_HANDS_CONFIG,
        "enabled": bool(ghost_hands_enabled),
        "capture_gitignore_patterns": list(GHOST_HANDS_GITIGNORE_PATTERNS),
    }

    ops_config: dict[str, Any] = {
        "schema_version": 1,
        "polyglot": {
            "languages": languages,
            "stacks": stacks,
        },
        "stack_profile": stack_report.to_init_overlay()["stack_profile"],
        "fast_gates": fast_gates,
        "owned_globs": owned_globs,
        "models": {
            "role_overrides": {},
        },
        "adaptive_routing": dict(DEFAULT_ADAPTIVE_ROUTING_CONFIG),
        "gear_state": {
            **DEFAULT_GEAR_STATE_CONFIG,
            "scopes": {},
        },
        "jev": {
            "enabled": DEFAULT_JEV_CONFIG["enabled"],
            "model": DEFAULT_JEV_CONFIG["model"],
            "live_hooks": dict(DEFAULT_JEV_CONFIG["live_hooks"]),
        },
        "gears": {
            gear_name: {
                k: list(v) if isinstance(v, list) else v
                for k, v in gear_cfg.items()
            }
            for gear_name, gear_cfg in DEFAULT_GEARS_CONFIG.items()
        },
        "shift_budgets": {
            **{k: v for k, v in DEFAULT_SHIFT_BUDGETS_CONFIG.items() if k != "by_level"},
            "by_level": {
                lvl: dict(vals)
                for lvl, vals in DEFAULT_SHIFT_BUDGETS_CONFIG["by_level"].items()
            },
        },
        "topology": {key: limits[key] for key in CONCURRENCY_TOPOLOGY_KEYS},
        "planning": {
            "default_max_l2_per_l1": limits["default_max_l2_per_l1"],
        },
        "ghost_hands": ghost_hands_config,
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


def _run_contention_radar(
    repo_path: Path,
    *,
    top_n: int = 5,
    timeout_s: float = 4.5,
) -> dict[str, Any] | None:
    """Lazily run contention radar scan with zero crashes, <5s guard, and zero disk writes."""
    try:
        import threading
        from fractalpus.architect.contention_radar import scan_contention

        holder: dict[str, Any] = {}

        def _worker() -> None:
            try:
                holder["result"] = scan_contention(repo_path, top_n=top_n)
            except Exception:
                holder["result"] = None

        thread = threading.Thread(
            target=_worker,
            name="fractalpus-contention-radar",
            daemon=True,
        )
        thread.start()
        thread.join(timeout=timeout_s)
        if thread.is_alive():
            return None
        result = holder.get("result")
        return result if isinstance(result, dict) else None
    except Exception:
        return None


def _format_contention_radar(radar: dict[str, Any] | None) -> str | None:
    """Format a contention radar scan dict for human-readable output."""
    if radar is None:
        return None
    try:
        from fractalpus.architect.contention_radar import format_scan_summary

        formatted = format_scan_summary(radar)
        if isinstance(formatted, str) and formatted.strip():
            return formatted
    except Exception:
        pass

    score = radar.get("swarm_parallelism_score")
    band = radar.get("parallelism_band")
    top_locks = radar.get("top_locks")
    lock_paths: list[str] = []
    if isinstance(top_locks, list):
        for item in top_locks:
            if isinstance(item, dict) and item.get("path"):
                lock_paths.append(str(item["path"]))
            elif isinstance(item, str) and item:
                lock_paths.append(item)
    locks_part = ", ".join(lock_paths) if lock_paths else "none"
    return (
        f"Contention Radar: score={score} ({band}), top_locks={locks_part}"
    )


def preview_onboarding(repo_path: Path, **kwargs: Any) -> dict[str, Any]:
    """Return a dry-run onboarding preview for *repo_path* with zero disk writes."""
    base = Path(repo_path).resolve()
    brownfield_info = detect_brownfield_repo(base)
    ops_config = synthesize_ops_config(base, **kwargs)
    stack_report = _profile_stack_repo(base)
    stacks = ops_config["polyglot"]["stacks"]
    fast_gates = ops_config["fast_gates"]
    disjoint_globs = ops_config["owned_globs"]

    jev_api_key_status = check_jev_api_key_presence()
    recommended_keys_status = check_recommended_keys_presence(base)
    radar = _run_contention_radar(base, top_n=5)
    profile: dict[str, Any] = {
        "repo_path": str(base),
        "stacks": stacks,
        "stack_profile": stack_report.to_dict(),
        "recommended_specialists": list(stack_report.recommended_specialists),
        "domain_cartridges": list(stack_report.domain_cartridges),
        "smartscripts": list(stack_report.smartscripts),
        "hotspots": list(stack_report.hotspots),
        "mcp_hint": _MCP_SERVER_HINT,
        "ops_config": ops_config,
        "fast_gates": fast_gates,
        "disjoint_globs": disjoint_globs,
        "jev_api_key_status": jev_api_key_status,
        "recommended_keys_status": recommended_keys_status,
        "contention_radar": radar,
        "brownfield_exorcise_hint": brownfield_info if brownfield_info["is_brownfield"] else None,
        "hints": [brownfield_info["hint"]] if brownfield_info["hint"] else [],
    }
    profile["cold_health"] = validate_cold_health(profile)
    return profile


def apply_onboarding(
    repo_path: Path,
    *,
    ensure_gitignore: bool = True,
    **kwargs: Any,
) -> Path:
    """Materialize `.ops/fractalpus.json` for *repo_path* and return its path."""
    base = Path(repo_path).resolve()
    ops_config = synthesize_ops_config(base, **kwargs)
    ops_dir = base / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    target = ops_dir / "fractalpus.json"
    target.write_text(
        json.dumps(ops_config, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    if ensure_gitignore:
        ensure_ghost_hands_gitignore(base, dry_run=False)
    return target


def _format_limit(value: int | None) -> str:
    return "unlimited" if value is None else str(value)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for polyglot repository onboarding."""
    parser = argparse.ArgumentParser(
        prog="polyglot_onboard",
        description="Onboard a repository for Fractalpus with polyglot detection and Ghost Hands privacy rails.",
    )
    parser.add_argument("--repo", default=".", help="Path to target repository (default: .)")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without writing to disk")
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="Interactively prompt for topology and planning concurrency preferences",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    parser.add_argument("--max-parallel-l1", default=None, help="Limit for max_parallel_l1 (or 'unlimited')")
    parser.add_argument(
        "--max-parallel-l2-per-l1",
        default=None,
        help="Limit for max_parallel_l2_per_l1 (or 'unlimited')",
    )
    parser.add_argument(
        "--max-parallel-l3-per-l2",
        default=None,
        help="Limit for max_parallel_l3_per_l2 (or 'unlimited')",
    )
    parser.add_argument(
        "--max-subagents-per-l3",
        default=None,
        help="Limit for max_subagents_per_l3 (or 'unlimited')",
    )
    parser.add_argument(
        "--max-workers-per-l2",
        default=None,
        help="Limit for max_workers_per_l2 (or 'unlimited')",
    )
    parser.add_argument(
        "--default-max-l2-per-l1",
        default=None,
        help="Limit for default_max_l2_per_l1 (or 'unlimited')",
    )
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    base_limits = prompt_concurrency_preferences() if args.interactive else None
    cli_overrides: dict[str, Any] = {
        "max_parallel_l1": args.max_parallel_l1,
        "max_parallel_l2_per_l1": args.max_parallel_l2_per_l1,
        "max_parallel_l3_per_l2": args.max_parallel_l3_per_l2,
        "max_subagents_per_l3": args.max_subagents_per_l3,
        "max_workers_per_l2": args.max_workers_per_l2,
        "default_max_l2_per_l1": args.default_max_l2_per_l1,
    }

    try:
        if args.dry_run:
            preview = preview_onboarding(
                repo,
                concurrency_limits=base_limits,
                **cli_overrides,
            )
            gitignore_info = ensure_ghost_hands_gitignore(repo, dry_run=True)
            if args.json:
                payload = {**preview, "dry_run": True, "gitignore": gitignore_info}
                print(json.dumps(payload, indent=2))
            else:
                ops_cfg = preview["ops_config"]
                topo = ops_cfg["topology"]
                plan = ops_cfg["planning"]
                print(f"[dry-run] Repo: {repo}")
                stack_names = [s["language"] for s in preview["stacks"]]
                print(
                    f"Stacks detected: {len(preview['stacks'])}"
                    + (f" ({', '.join(dict.fromkeys(stack_names))})" if stack_names else "")
                )
                if preview.get("recommended_specialists") or preview.get("domain_cartridges"):
                    print(
                        "Archetypes: "
                        f"specialists={', '.join(preview.get('recommended_specialists') or []) or 'none'} | "
                        f"cartridges={', '.join(preview.get('domain_cartridges') or []) or 'none'} | "
                        f"smartscripts={', '.join(preview.get('smartscripts') or []) or 'none'}"
                    )
                print(f"MCP server: {preview.get('mcp_hint', _MCP_SERVER_HINT)}")
                print(
                    "Topology: "
                    + ", ".join(f"{k}={_format_limit(topo[k])}" for k in CONCURRENCY_TOPOLOGY_KEYS)
                )
                print(f"Planning: default_max_l2_per_l1={_format_limit(plan['default_max_l2_per_l1'])}")
                print(
                    f"Ghost Hands gitignore patterns to add: {gitignore_info['patterns_added'] or 'none'}"
                )
                jev_status = preview["jev_api_key_status"]
                print(
                    f"JEV_API_KEY configured: {jev_status['configured']} "
                    f"(fallback: {jev_status['fallback']})"
                )
                for key_line in _format_recommended_keys_lines(preview["recommended_keys_status"]):
                    print(key_line)
                radar = preview.get("contention_radar")
                if radar is not None:
                    radar_summary = _format_contention_radar(radar)
                    if radar_summary:
                        print(radar_summary)
                brownfield_hint = preview.get("brownfield_exorcise_hint")
                if isinstance(brownfield_hint, dict) and brownfield_hint.get("hint"):
                    print(f"Hint: {brownfield_hint['hint']}")
            return 0

        brownfield_info = detect_brownfield_repo(repo)
        target = apply_onboarding(
            repo,
            concurrency_limits=base_limits,
            **cli_overrides,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    ops_cfg = _safe_read_json(target)
    jev_api_key_status = check_jev_api_key_presence()
    recommended_keys_status = check_recommended_keys_presence(repo)
    radar = _run_contention_radar(repo, top_n=5)
    if args.json:
        payload = {
            "repo_path": str(repo),
            "ops_config_path": str(target),
            "ops_config": ops_cfg,
            "jev_api_key_status": jev_api_key_status,
            "recommended_keys_status": recommended_keys_status,
            "contention_radar": radar,
            "dry_run": False,
            "brownfield_exorcise_hint": brownfield_info if brownfield_info["is_brownfield"] else None,
            "hints": [brownfield_info["hint"]] if brownfield_info["hint"] else [],
        }
        print(json.dumps(payload, indent=2))
    else:
        topo = ops_cfg.get("topology", {})
        plan = ops_cfg.get("planning", {})
        print(f"Onboarded: {target}")
        sp = ops_cfg.get("stack_profile") if isinstance(ops_cfg.get("stack_profile"), dict) else {}
        if sp:
            detected = sp.get("detected_stacks") or []
            print(f"Stacks detected: {', '.join(detected) or 'none'}")
            if sp.get("recommended_specialists") or sp.get("domain_cartridges"):
                print(
                    "Archetypes: "
                    f"specialists={', '.join(sp.get('recommended_specialists') or []) or 'none'} | "
                    f"cartridges={', '.join(sp.get('domain_cartridges') or []) or 'none'} | "
                    f"smartscripts={', '.join(sp.get('smartscripts') or []) or 'none'}"
                )
            print(f"MCP server: {sp.get('mcp_hint', _MCP_SERVER_HINT)}")
        print(
            "Topology: "
            + ", ".join(f"{k}={_format_limit(topo.get(k))}" for k in CONCURRENCY_TOPOLOGY_KEYS)
        )
        print(
            f"Planning: default_max_l2_per_l1={_format_limit(plan.get('default_max_l2_per_l1'))}"
        )
        print(
            f"JEV_API_KEY configured: {jev_api_key_status['configured']} "
            f"(fallback: {jev_api_key_status['fallback']})"
        )
        for key_line in _format_recommended_keys_lines(recommended_keys_status):
            print(key_line)
        if radar is not None:
            radar_summary = _format_contention_radar(radar)
            if radar_summary:
                print(radar_summary)
        if brownfield_info["is_brownfield"] and brownfield_info["hint"]:
            print(f"Hint: {brownfield_info['hint']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
