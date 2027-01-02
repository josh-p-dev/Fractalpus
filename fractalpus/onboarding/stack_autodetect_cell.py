"""Dynamic multi-stack repository auto-detection cell.

Inspects root and immediate/workspace sub-package manifests without hardcoded
repository names and returns a normalized, JSON-serializable ``StackProfile``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tomllib

# Directories skipped when scanning immediate sub-packages for polyglot layouts.
_IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "target",
        "dist",
        "build",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".tox",
        ".worktrees",
        ".wrangler",
    }
)

# Relative priority tie-breaker when multiple stacks share the same manifest depth.
_STACK_PRIORITY: dict[str, int] = {
    "python": 10,
    "rust": 20,
    "go": 30,
    "node": 40,
    "blood": 50,
    "cloudflare_workers": 60,
}

# Declarative manifest definitions: (stack_name, filenames, default_test_cmds, default_lint_cmds).
_STACK_MANIFESTS: tuple[tuple[str, tuple[str, ...], tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "python",
        ("pyproject.toml", "setup.py", "requirements.txt"),
        ("pytest",),
        ("ruff check",),
    ),
    (
        "node",
        ("package.json", "tsconfig.json"),
        ("npm test",),
        ("npm run lint",),
    ),
    (
        "rust",
        ("Cargo.toml",),
        ("cargo test",),
        ("cargo clippy",),
    ),
    (
        "go",
        ("go.mod",),
        ("go test ./...",),
        ("go vet ./...",),
    ),
    (
        "blood",
        ("workspace.blood", "package.blood"),
        ("blood test",),
        (),
    ),
    (
        "cloudflare_workers",
        ("wrangler.toml", "wrangler.jsonc", "wrangler.json"),
        ("npx wrangler deploy --dry-run",),
        ("npx wrangler types",),
    ),
)


@dataclass(frozen=True)
class StackProfile:
    """Normalized, JSON-serializable summary of detected repository stacks."""

    stacks: list[str] = field(default_factory=list)
    primary_stack: str | None = None
    manifest_paths: list[str] = field(default_factory=list)
    recommended_test_commands: list[str] = field(default_factory=list)
    recommended_lint_commands: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "stacks": list(self.stacks),
            "primary_stack": self.primary_stack,
            "manifest_paths": list(self.manifest_paths),
            "recommended_test_commands": list(self.recommended_test_commands),
            "recommended_lint_commands": list(self.recommended_lint_commands),
            "warnings": list(self.warnings),
        }


def _dedupe(items: list[str]) -> list[str]:
    """Preserve order while removing duplicates."""
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _rel_posix(root: Path, path: Path) -> str:
    """Return a relative POSIX path with no machine-local absolute prefix."""
    return path.relative_to(root).as_posix()


def _strip_jsonc_comments(raw: str) -> str:
    """Strip // line comments and /* */ block comments outside quoted strings."""
    pattern = re.compile(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', re.DOTALL)
    return pattern.sub(lambda m: m.group(1) if m.group(1) is not None else "", raw)


def _parse_package_json(path: Path, rel_path: str, warnings: list[str]) -> tuple[list[str], list[str]]:
    """Extract test/lint scripts from package.json, degrading gracefully on corrupt JSON."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        warnings.append(f"Failed to parse {rel_path}: {exc}")
        return [], []

    if not isinstance(data, dict):
        warnings.append(f"Unexpected root type in {rel_path}: expected JSON object")
        return [], []

    scripts = data.get("scripts")
    if not isinstance(scripts, dict):
        return [], []

    test_cmds: list[str] = []
    lint_cmds: list[str] = []
    if "test" in scripts and isinstance(scripts["test"], str) and scripts["test"].strip():
        test_cmds.append("npm test")
    if "lint" in scripts and isinstance(scripts["lint"], str) and scripts["lint"].strip():
        lint_cmds.append("npm run lint")
    elif "check" in scripts and isinstance(scripts["check"], str) and scripts["check"].strip():
        lint_cmds.append("npm run check")
    return test_cmds, lint_cmds


def _parse_pyproject_toml(path: Path, rel_path: str, warnings: list[str]) -> tuple[list[str], list[str]]:
    """Validate pyproject.toml syntax and inspect optional tool hints."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        warnings.append(f"Failed to parse {rel_path}: {exc}")
        return [], []

    tool = data.get("tool")
    if not isinstance(tool, dict):
        return [], []

    test_cmds: list[str] = []
    lint_cmds: list[str] = []
    if "pytest" in tool:
        test_cmds.append("pytest")
    if "ruff" in tool:
        lint_cmds.append("ruff check")
    return test_cmds, lint_cmds


def _parse_wrangler_manifest(path: Path, rel_path: str, warnings: list[str]) -> None:
    """Validate wrangler.toml / wrangler.json / wrangler.jsonc syntax."""
    try:
        raw = path.read_text(encoding="utf-8")
        if path.suffix == ".toml":
            tomllib.loads(raw)
        elif path.suffix == ".jsonc":
            json.loads(_strip_jsonc_comments(raw))
        else:
            json.loads(raw)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, json.JSONDecodeError) as exc:
        warnings.append(f"Failed to parse {rel_path}: {exc}")


def _candidate_dirs(root: Path) -> list[tuple[Path, int]]:
    """Return root (depth=0) plus immediate non-ignored subdirectories (depth=1)."""
    dirs: list[tuple[Path, int]] = [(root, 0)]
    try:
        children = sorted(root.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return dirs

    for child in children:
        if not child.is_dir():
            continue
        if child.name in _IGNORED_DIRS or child.name.startswith("."):
            continue
        dirs.append((child, 1))
    return dirs


def detect_stacks(repo_root: str | Path) -> StackProfile:
    """Inspect ``repo_root`` and return a normalized ``StackProfile``.

    Supports single-stack repositories and polyglot monorepos (root plus
    immediate sub-packages). Corrupt manifests produce diagnostic warnings
    instead of raising exceptions.
    """
    root = Path(repo_root)
    if not root.exists() or not root.is_dir():
        return StackProfile(warnings=[f"Repository root is not a directory: {root.name}"])

    # Track best (lowest) depth and manifest count per stack for ranking.
    stack_best_depth: dict[str, int] = {}
    stack_manifest_count: dict[str, int] = {}
    manifest_paths: list[str] = []
    test_commands: list[str] = []
    lint_commands: list[str] = []
    warnings: list[str] = []

    for scan_dir, depth in _candidate_dirs(root):
        for stack_name, filenames, default_tests, default_lints in _STACK_MANIFESTS:
            found_for_stack = False
            parsed_tests: list[str] = []
            parsed_lints: list[str] = []

            for filename in filenames:
                candidate = scan_dir / filename
                if not candidate.is_file():
                    continue
                found_for_stack = True
                rel = _rel_posix(root, candidate)
                manifest_paths.append(rel)
                stack_manifest_count[stack_name] = stack_manifest_count.get(stack_name, 0) + 1

                if filename == "package.json":
                    t_cmds, l_cmds = _parse_package_json(candidate, rel, warnings)
                    parsed_tests.extend(t_cmds)
                    parsed_lints.extend(l_cmds)
                elif filename == "pyproject.toml":
                    t_cmds, l_cmds = _parse_pyproject_toml(candidate, rel, warnings)
                    parsed_tests.extend(t_cmds)
                    parsed_lints.extend(l_cmds)
                elif filename in ("wrangler.toml", "wrangler.jsonc", "wrangler.json"):
                    _parse_wrangler_manifest(candidate, rel, warnings)

            if found_for_stack:
                prev_depth = stack_best_depth.get(stack_name)
                if prev_depth is None or depth < prev_depth:
                    stack_best_depth[stack_name] = depth

                test_commands.extend(parsed_tests or default_tests)
                lint_commands.extend(parsed_lints or default_lints)

    ranked_stacks = sorted(
        stack_best_depth.keys(),
        key=lambda s: (
            stack_best_depth[s],
            -stack_manifest_count.get(s, 0),
            _STACK_PRIORITY.get(s, 999),
        ),
    )

    return StackProfile(
        stacks=ranked_stacks,
        primary_stack=ranked_stacks[0] if ranked_stacks else None,
        manifest_paths=_dedupe(manifest_paths),
        recommended_test_commands=_dedupe(test_commands),
        recommended_lint_commands=_dedupe(lint_commands),
        warnings=warnings,
    )
