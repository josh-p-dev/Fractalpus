"""Polyglot ecosystem detection and package-scoped test command routing."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ci_router_cells.rules_and_discovery import _normalize_repo_path

_EXT_TO_ECOSYSTEM: dict[str, str] = {
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".rs": "rust",
    ".go": "go",
    ".java": "java",
    ".kt": "java",
    ".kts": "java",
    ".c": "cpp",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".h": "cpp",
    ".hpp": "cpp",
}
_MANIFEST_TO_ECOSYSTEM: dict[str, str] = {
    "package.json": "javascript",
    "package-lock.json": "javascript",
    "pnpm-lock.yaml": "javascript",
    "pnpm-workspace.yaml": "javascript",
    "yarn.lock": "javascript",
    "bun.lock": "javascript",
    "bun.lockb": "javascript",
    "tsconfig.json": "typescript",
    "Cargo.toml": "rust",
    "Cargo.lock": "rust",
    "go.mod": "go",
    "go.sum": "go",
    "go.work": "go",
    "pom.xml": "java",
    "build.gradle": "java",
    "build.gradle.kts": "java",
    "CMakeLists.txt": "cpp",
}
_ECOSYSTEM_DEFAULT_TEST_CMD: dict[str, str] = {
    "typescript": "npm test",
    "javascript": "npm test",
    "rust": "cargo test",
    "go": "go test ./...",
    "java": "mvn -B test",
    "cpp": "ctest --test-dir build --output-on-failure",
}
_ECOSYSTEM_CMD_TOKENS: dict[str, tuple[str, ...]] = {
    "typescript": ("npm", "pnpm", "yarn", "bun", "vitest", "jest", "tsc"),
    "javascript": ("npm", "pnpm", "yarn", "bun", "vitest", "jest", "node --test"),
    "rust": ("cargo",),
    "go": ("go ", "go\t"),
    "java": ("mvn", "gradle", "./gradlew"),
    "cpp": ("ctest", "cmake"),
}


def _detect_file_ecosystem(posix_path: str) -> str | None:
    basename = posix_path.rsplit("/", 1)[-1]
    if basename in _MANIFEST_TO_ECOSYSTEM:
        return _MANIFEST_TO_ECOSYSTEM[basename]
    if basename.startswith("tsconfig.") and basename.endswith(".json"):
        return "typescript"
    suffix = Path(basename).suffix.lower()
    return _EXT_TO_ECOSYSTEM.get(suffix)


def _match_package_for_path(posix_path: str, packages: list[dict[str, Any]]) -> dict[str, Any] | None:
    best: dict[str, Any] | None = None
    best_len = -1
    for pkg in packages:
        raw_pkg_path = pkg.get("path")
        if not isinstance(raw_pkg_path, str):
            continue
        pkg_path = _normalize_repo_path(raw_pkg_path).rstrip("/")
        if not pkg_path:
            continue
        if (posix_path == pkg_path or posix_path.startswith(f"{pkg_path}/")) and len(pkg_path) > best_len:
            best = pkg
            best_len = len(pkg_path)
    return best


def _route_polyglot_changes(
    normalized_files: list[str],
    repo_config: dict[str, Any],
) -> tuple[list[str], list[str], list[str], dict[str, list[str]], bool]:
    """Analyze changed files for non-Python ecosystems and package-scoped checks.

    Returns ``(ecosystems, impacted_packages, polyglot_commands, ecosystem_checks, has_python_changes)``.
    """
    repo_profile = repo_config.get("repo_profile") if isinstance(repo_config.get("repo_profile"), dict) else {}
    raw_packages = repo_profile.get("packages") if isinstance(repo_profile.get("packages"), list) else []
    packages = [p for p in raw_packages if isinstance(p, dict)]
    cmds_section = repo_profile.get("commands") if isinstance(repo_profile.get("commands"), dict) else {}
    profile_test_cmds = [
        c.strip() for c in (cmds_section.get("test") or []) if isinstance(c, str) and c.strip()
    ]

    non_py_ecosystems: set[str] = set()
    impacted_packages: set[str] = set()
    polyglot_commands: set[str] = set()
    ecosystem_checks: dict[str, set[str]] = {}
    covered_unmatched_ecosystems: set[str] = set()
    has_python_changes = False

    for path_str in normalized_files:
        basename = path_str.rsplit("/", 1)[-1]
        is_py_file = path_str.endswith(".py") or basename == "pyproject.toml"
        if is_py_file:
            has_python_changes = True

        file_eco = _detect_file_ecosystem(path_str)
        pkg = _match_package_for_path(path_str, packages)
        if pkg is not None:
            pkg_path = _normalize_repo_path(str(pkg.get("path") or "")).rstrip("/")
            pkg_lang = str(pkg.get("language") or "").strip().lower()
            pkg_test_cmd = str(pkg.get("test_cmd") or "").strip()
            eco = file_eco or pkg_lang
            if eco and eco != "python":
                # Prefer the package's declared language (e.g. typescript over generic package.json -> javascript)
                if pkg_lang and pkg_lang != "python" and (file_eco in (None, "javascript")):
                    eco = pkg_lang
                non_py_ecosystems.add(eco)
                if pkg_path:
                    impacted_packages.add(pkg_path)
                if pkg_test_cmd:
                    polyglot_commands.add(pkg_test_cmd)
                    ecosystem_checks.setdefault(eco, set()).add(pkg_test_cmd)
                    covered_unmatched_ecosystems.add(eco)
            elif pkg_lang == "python" and is_py_file and pkg_path:
                impacted_packages.add(pkg_path)
                if pkg_test_cmd:
                    ecosystem_checks.setdefault("python", set()).add(pkg_test_cmd)
            continue

        if file_eco is not None:
            non_py_ecosystems.add(file_eco)

    # For non-Python ecosystems without a matched package test_cmd, fall back to
    # repo_profile.commands.test entries matching that ecosystem, else a standard default.
    for eco in sorted(non_py_ecosystems):
        if eco in ecosystem_checks:
            continue
        tokens = _ECOSYSTEM_CMD_TOKENS.get(eco, ())
        matched_cmds = [c for c in profile_test_cmds if any(tok in c.lower() for tok in tokens)]
        if matched_cmds:
            for cmd in matched_cmds:
                polyglot_commands.add(cmd)
                ecosystem_checks.setdefault(eco, set()).add(cmd)
        elif eco in _ECOSYSTEM_DEFAULT_TEST_CMD and eco not in covered_unmatched_ecosystems:
            default_cmd = _ECOSYSTEM_DEFAULT_TEST_CMD[eco]
            polyglot_commands.add(default_cmd)
            ecosystem_checks.setdefault(eco, set()).add(default_cmd)

    # If mixed Python + non-Python changes occurred and Python had package-scoped commands,
    # include them in polyglot_commands so callers receive the complete cross-ecosystem list.
    if non_py_ecosystems and has_python_changes:
        for cmd in ecosystem_checks.get("python", set()):
            polyglot_commands.add(cmd)

    sorted_eco_checks = {eco: sorted(cmds) for eco, cmds in sorted(ecosystem_checks.items())}
    return (
        sorted(non_py_ecosystems),
        sorted(impacted_packages),
        sorted(polyglot_commands),
        sorted_eco_checks,
        has_python_changes,
    )
