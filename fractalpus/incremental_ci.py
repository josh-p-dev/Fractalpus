"""Incremental AST-based CI test selector (v2.0).

Pure Python 3.10+ stdlib, ``python -I`` compatible.
"""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import json
import os
import subprocess
import sys
from collections import deque
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCAN_DIRS = ("fractalpus", "scripts", "hooks", "tests")
SKIP_TOP_DIRS = frozenset({
    ".git",
    "__pycache__",
    "dist",
    "build",
    ".ops",
    ".venv",
    "venv",
    "node_modules",
    "target",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
    "htmlcov",
})

FAIL_CLOSED_FILES = (
    "pyproject.toml",
    "plugin.json",
    "pytest.ini",
    "setup.cfg",
    "hooks.json",
    "fractalpus.config.json",
    "fractalpus.config.schema.json",
    "AGENTS.md",
)
FAIL_CLOSED_PREFIXES = (
    "hooks/",
    "schemas/",
    ".github/workflows/",
    ".ops/fractalpus.json",
    "rules/",
)

CORE_ENTRYPOINT_FILES = frozenset({
    "fractalpus/__init__.py",
    "fractalpus/cli.py",
    "fractalpus/_paths.py",
    "fractalpus/config_loader.py",
    "fractalpus/incremental_ci.py",
    "fractalpus/ci_local.py",
    "scripts/config_loader.py",
    "scripts/fractalpus_cli.py",
    "scripts/live_activation_verify.py",
})
CORE_ENTRYPOINT_PREFIXES = ("scripts/org_bus",)

PCP_REGRESSION_TESTS = (
    "tests/test_research_and_planning.py",
    "tests/test_wave6_l3_config_pcp.py",
)
PRE_PR_FAST_INVARIANT_TESTS: tuple[str, ...] = (
    "tests/test_no_sys_path_mutations.py",
    "tests/test_no_bare_scripts_import.py",
)
ALWAYS_ON_INVARIANT_TESTS: tuple[str, ...] = (
    *PRE_PR_FAST_INVARIANT_TESTS,
    "tests/test_packaging_and_hygiene.py",
)
DOCS_ASSET_TESTS = (
    "tests/test_svg_readme_showcase.py",
    "tests/test_packaging_and_hygiene.py",
    "tests/test_wave4_onboarding_hygiene.py",
)
DOCS_ASSET_FILES = frozenset({"README.md", "CHANGELOG.md", "llms.txt"})
DOCS_ASSET_PREFIXES = ("docs/", "assets/")
PACKAGING_HYGIENE_TEST = "tests/test_packaging_and_hygiene.py"
PACKAGING_HYGIENE_TRIGGER_FILES = frozenset({
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "MANIFEST.in",
    "plugin.json",
    "mcp_config.json",
    "LICENSE",
    "fractalpus.config.json",
    "fractalpus.config.schema.json",
    "fractalpus/_build_backend.py",
    "hooks.json",
    "AGENTS.md",
    *DOCS_ASSET_FILES,
    "scripts/check_public_hygiene.py",
    "scripts/sync_living_docs.py",
    PACKAGING_HYGIENE_TEST,
    "fractalpus/commands/upgrade_cmd.py",
})
PACKAGING_HYGIENE_TRIGGER_PREFIXES = (
    "skills/",
    "pcp/",
    "rules/",
    "examples/",
    "templates/",
    "hooks/",
    "scripts/",
    "fractalpus/cockpit/",
    "web/",
    "cockpit/",
    "ui/",
    "dashboard/",
    "frontend/",
    "static/",
    *DOCS_ASSET_PREFIXES,
    "fractalpus/upgrade/",
    "fractalpus/_upgrade",
    "fractalpus/commands/cli_cells/upgrade",
)
_PACKAGING_HYGIENE_UI_EXTENSIONS = frozenset({
    ".html",
    ".htm",
    ".css",
    ".scss",
    ".sass",
    ".less",
    ".jsx",
    ".tsx",
    ".svelte",
    ".vue",
})
NATIVE_BLOOD_DIR = "fractalpus-native"
NATIVE_BLOOD_PREFIX = f"{NATIVE_BLOOD_DIR}/"
NATIVE_BLOOD_EXTENSIONS = frozenset({".blood"})
NATIVE_BLOOD_FFI_EXTENSIONS = frozenset({".c", ".h"})
NATIVE_BLOOD_FILENAMES = frozenset({
    "package.blood",
    "workspace.blood",
    "blood-lint.json",
    "package.lock",
})

CORE_FANOUT_THRESHOLD = 15
BLAST_RADIUS_MAX_TESTS = 20
BLAST_RADIUS_MAX_PCT = 40

_SUBPROCESS_FUNCS = frozenset({"run", "call", "check_call", "check_output", "Popen"})
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_KNOWN_CLI_SUBCOMMANDS = frozenset({
    "ci-local",
    "bus",
    "board",
    "doctor",
    "train",
    "init",
    "models",
    "audit",
    "borax",
    "eval",
    "status",
    "pcp",
    "shift",
})

# In-memory cache keyed by (resolved_repo_root, graph_hash, extra_scan_dirs) to avoid polluting temp repos.
_GRAPH_CACHE: dict[tuple[str, str, tuple[str, ...]], dict[str, Any]] = {}


def normalize_repo_path(path_str: str, *, strip_whitespace: bool = True) -> str:
    """Normalize a repo-relative path to POSIX format without stripping dotfiles."""
    norm = path_str.strip() if strip_whitespace else path_str
    norm = norm.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    return norm


_normalize_path = normalize_repo_path


def is_full_suite_env_enabled(env: Mapping[str, str] | None = None) -> tuple[bool, str | None]:
    """Check whether FRACTALPUS_CI_FULL kill switch is enabled in ``env``."""
    source = os.environ if env is None else env
    raw = source.get("FRACTALPUS_CI_FULL")
    if raw is None:
        return False, None
    val = str(raw).strip()
    if val.lower() in _TRUTHY_ENV_VALUES:
        return True, f"env_override:FRACTALPUS_CI_FULL={val}"
    return False, None


def discover_changed_files_checked(
    repo_root: Path,
    base_ref: str = "origin/main",
) -> tuple[list[str], str | None]:
    """Return ``(sorted_changed_files, error_reason_or_none)`` from git diff/status."""
    commands = [
        ["git", "diff", "-z", "--no-renames", "--name-only", f"{base_ref}...HEAD"],
        ["git", "diff", "-z", "--no-renames", "--cached", "--name-only"],
        ["git", "diff", "-z", "--no-renames", "--name-only"],
        ["git", "ls-files", "-z", "--others", "--exclude-standard"],
    ]
    changed: set[str] = set()
    for cmd in commands:
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        except OSError as exc:
            return sorted(changed), f"git_os_error:{' '.join(cmd)}:{exc}"
        if proc.returncode != 0:
            stderr = (proc.stderr or "").strip()
            detail = stderr.splitlines()[0] if stderr else f"exit={proc.returncode}"
            return sorted(changed), f"git_diff_error:{' '.join(cmd)}:{detail}"
        stdout = proc.stdout or ""
        is_nul = "\0" in stdout
        raw_items = stdout.split("\0") if is_nul else stdout.splitlines()
        for raw_line in raw_items:
            norm = normalize_repo_path(raw_line, strip_whitespace=not is_nul)
            if norm:
                changed.add(norm)
    return sorted(changed), None


def discover_changed_files(
    repo_root: Path,
    base_ref: str = "origin/main",
    *,
    raise_on_error: bool = False,
) -> list[str]:
    """Return sorted, deduplicated repo-relative POSIX paths changed in git."""
    changed, error = discover_changed_files_checked(repo_root, base_ref=base_ref)
    if error and raise_on_error:
        raise RuntimeError(error)
    return changed


def _is_fixture_path(rel_path: str) -> bool:
    return rel_path.startswith("tests/fixtures/")


def _is_test_file(rel_path: str) -> bool:
    return (
        rel_path.startswith("tests/")
        and rel_path.endswith(".py")
        and not _is_fixture_path(rel_path)
    )


def _is_conftest(rel_path: str) -> bool:
    return rel_path == "conftest.py" or rel_path.endswith("/conftest.py")


def _classify_native_blood_asset(rel_path: str) -> str | None:
    """Classify known native Blood and C-FFI assets under ``fractalpus-native/``."""
    if not rel_path.startswith(NATIVE_BLOOD_PREFIX):
        return None
    name = rel_path.rsplit("/", 1)[-1]
    ext = os.path.splitext(name)[1].lower()
    if ext in NATIVE_BLOOD_FFI_EXTENSIONS:
        return "native_blood_ffi"
    if ext in NATIVE_BLOOD_EXTENSIONS or name in NATIVE_BLOOD_FILENAMES:
        return "native_blood"
    return None


def _is_fail_closed_file(rel_path: str) -> bool:
    if rel_path in FAIL_CLOSED_FILES:
        return True
    if any(rel_path.startswith(p) for p in FAIL_CLOSED_PREFIXES):
        return True
    if _classify_native_blood_asset(rel_path) is not None:
        return False
    name = rel_path.rsplit("/", 1)[-1]
    if name.endswith(".lock") or fnmatch.fnmatch(name, "requirements*.txt"):
        return True
    return False


def _is_core_entrypoint(rel_path: str) -> bool:
    return rel_path in CORE_ENTRYPOINT_FILES or any(
        rel_path.startswith(p) for p in CORE_ENTRYPOINT_PREFIXES
    )


def _triggers_packaging_hygiene(rel_path: str) -> bool:
    """Return True if changing ``rel_path`` requires packaging and hygiene verification."""
    lower = rel_path.lower()
    if os.path.splitext(lower)[1] in _PACKAGING_HYGIENE_UI_EXTENSIONS:
        return True
    return rel_path in PACKAGING_HYGIENE_TRIGGER_FILES or any(
        rel_path.startswith(prefix) or lower.startswith(prefix)
        for prefix in PACKAGING_HYGIENE_TRIGGER_PREFIXES
    )


def should_run_packaging_hygiene(changed_files: Sequence[str]) -> bool:
    """Return True if any changed repo-relative path triggers packaging/hygiene tests."""
    return any(
        _triggers_packaging_hygiene(norm)
        for raw in changed_files
        if (norm := normalize_repo_path(str(raw)))
    )


def _normalize_extra_scan_dirs(extra_scan_dirs: Sequence[str]) -> tuple[str, ...]:
    cleaned: set[str] = set()
    for raw in extra_scan_dirs:
        norm = normalize_repo_path(str(raw)).rstrip("/")
        if not norm:
            continue
        top = norm.split("/", 1)[0]
        if not top or top in SKIP_TOP_DIRS or top.startswith(".") or top in SCAN_DIRS:
            continue
        cleaned.add(top)
    return tuple(sorted(cleaned))


def _derive_extra_scan_dirs(repo_root: Path, changed_files: Sequence[str]) -> tuple[str, ...]:
    extras: set[str] = set()
    for raw in changed_files:
        norm = normalize_repo_path(raw)
        if "/" not in norm:
            continue
        top = norm.split("/", 1)[0]
        if not top or top in SCAN_DIRS or top in SKIP_TOP_DIRS or top.startswith("."):
            continue
        if (repo_root / top).is_dir():
            extras.add(top)
    return tuple(sorted(extras))


def _iter_py_files(repo_root: Path, *, extra_scan_dirs: Sequence[str] = ()) -> list[str]:
    rel_paths: set[str] = set()
    scan_dirs: list[str] = list(SCAN_DIRS)
    if (repo_root / "src").is_dir() and "src" not in scan_dirs:
        scan_dirs.append("src")
    for extra in _normalize_extra_scan_dirs(extra_scan_dirs):
        if extra not in scan_dirs:
            scan_dirs.append(extra)

    for scan_dir in scan_dirs:
        base = repo_root / scan_dir
        if not base.is_dir():
            continue
        for py_file in base.rglob("*.py"):
            if "__pycache__" in py_file.parts:
                continue
            rel = py_file.relative_to(repo_root).as_posix()
            rel_paths.add(rel)

    if repo_root.is_dir():
        for entry in repo_root.iterdir():
            if entry.is_file() and entry.suffix == ".py":
                rel_paths.add(entry.name)
            elif entry.is_dir() and entry.name in SKIP_TOP_DIRS:
                continue
    return sorted(rel_paths)


def _module_lookup(rel_paths: list[str]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for rel in rel_paths:
        if rel.endswith("/__init__.py"):
            mod = rel[: -len("/__init__.py")].replace("/", ".")
            if mod:
                lookup[mod] = rel
        elif rel.endswith(".py"):
            mod = rel[: -len(".py")].replace("/", ".")
            if mod:
                lookup[mod] = rel
    # Register stripped src-layout module names (e.g. src/calc.py -> calc)
    # via setdefault so top-level modules win on collision.
    for rel in rel_paths:
        if not rel.startswith("src/"):
            continue
        if rel == "src/__init__.py":
            continue
        if rel.endswith("/__init__.py"):
            stripped_mod = rel[len("src/") : -len("/__init__.py")].replace("/", ".")
        elif rel.endswith(".py"):
            stripped_mod = rel[len("src/") : -len(".py")].replace("/", ".")
        else:
            continue
        if stripped_mod:
            lookup.setdefault(stripped_mod, rel)
    return lookup


def _module_package(rel_path: str) -> str:
    if rel_path.endswith("/__init__.py"):
        return rel_path[: -len("/__init__.py")].replace("/", ".")
    parts = rel_path.split("/")
    if len(parts) <= 1:
        return ""
    return ".".join(parts[:-1])


def _resolve_import_from(
    node: ast.ImportFrom,
    current_rel: str,
    lookup: dict[str, str],
) -> tuple[set[str], bool]:
    resolved: set[str] = set()
    has_wildcard = False
    if node.level > 0:
        pkg = _module_package(current_rel)
        pkg_parts = pkg.split(".") if pkg else []
        up = node.level - 1
        if up > len(pkg_parts):
            return resolved, False
        base_parts = pkg_parts[: len(pkg_parts) - up] if up > 0 else pkg_parts
        if node.module:
            base_mod = ".".join(base_parts + node.module.split("."))
        else:
            base_mod = ".".join(base_parts)
    else:
        base_mod = node.module or ""

    if base_mod and base_mod in lookup:
        resolved.add(lookup[base_mod])

    for alias in node.names:
        if alias.name == "*":
            has_wildcard = True
            continue
        candidate = f"{base_mod}.{alias.name}" if base_mod else alias.name
        if candidate in lookup:
            resolved.add(lookup[candidate])

    return resolved, has_wildcard


def _fold_path_expr(node: ast.AST) -> str | None:
    """Statically fold simple path expressions into a POSIX-like string."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.replace("\\", "/")
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = _fold_path_expr(node.left)
        right = _fold_path_expr(node.right)
        if left and right:
            return f"{left.rstrip('/')}/{right.lstrip('/')}"
        if right:
            return right
        return left
    if isinstance(node, ast.Call):
        func_name = _call_func_name(node.func)
        if func_name in ("Path", "PurePath", "PurePosixPath", "PosixPath", "join"):
            parts: list[str] = []
            for arg in node.args:
                folded = _fold_path_expr(arg)
                if folded:
                    parts.append(folded.strip("/"))
            if parts:
                return "/".join(parts)
    return None


def _call_func_name(func: ast.AST) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _call_dotted_name(func: ast.AST) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        parent = _call_dotted_name(func.value)
        return f"{parent}.{func.attr}" if parent else func.attr
    return ""


def _match_known_py_target(text: str, rel_set: set[str]) -> set[str]:
    norm = normalize_repo_path(text)
    matches: set[str] = set()
    if norm in rel_set:
        matches.add(norm)
        return matches
    for prefix in ("scripts/", "hooks/", "fractalpus/"):
        idx = norm.find(prefix)
        if idx >= 0:
            candidate = norm[idx:]
            if candidate in rel_set:
                matches.add(candidate)
    return matches


def _extract_string_literals(node: ast.AST) -> list[str]:
    out: list[str] = []
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        out.append(node.value)
    elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        for elt in node.elts:
            out.extend(_extract_string_literals(elt))
    else:
        folded = _fold_path_expr(node)
        if folded:
            out.append(folded)
    return out


def _compute_graph_hash(
    repo_root: Path,
    rel_paths: list[str],
    *,
    extra_scan_dirs: Sequence[str] = (),
) -> str:
    h = hashlib.sha256()
    norm_extra = _normalize_extra_scan_dirs(extra_scan_dirs)
    src_present = (repo_root / "src").is_dir()
    h.update(f"__src_present__:{int(src_present)}\n".encode("utf-8"))
    h.update(f"__extra_scan_dirs__:{','.join(norm_extra)}\n".encode("utf-8"))
    for rel in sorted(rel_paths):
        full = repo_root / rel
        try:
            file_hash = hashlib.sha256(full.read_bytes()).hexdigest()
        except OSError:
            file_hash = "missing"
        h.update(f"{rel}:{file_hash}\n".encode("utf-8"))
    return f"sha256:{h.hexdigest()}"


def _make_cache_key(graph_hash: str, extra_scan_dirs: Sequence[str] = ()) -> str:
    digest = graph_hash[7:19] if graph_hash.startswith("sha256:") else graph_hash[:12]
    norm_extra = _normalize_extra_scan_dirs(extra_scan_dirs)
    extra_tag = (
        hashlib.sha256(",".join(norm_extra).encode("utf-8")).hexdigest()[:8]
        if norm_extra
        else "default"
    )
    return f"ast-graph-v2-py{sys.version_info.major}{sys.version_info.minor}-{extra_tag}-{digest}"


def _analyze_repo_graph(
    repo_root: Path,
    *,
    use_cache: bool = True,
    extra_scan_dirs: Sequence[str] = (),
) -> dict[str, Any]:
    norm_extra = _normalize_extra_scan_dirs(extra_scan_dirs)
    rel_paths = _iter_py_files(repo_root, extra_scan_dirs=norm_extra)
    rel_set = set(rel_paths)
    lookup = _module_lookup(rel_paths)
    graph_hash = _compute_graph_hash(repo_root, rel_paths, extra_scan_dirs=norm_extra)
    cache_key = _make_cache_key(graph_hash, extra_scan_dirs=norm_extra)
    cache_id = (str(repo_root.resolve()), graph_hash, norm_extra)

    if use_cache and cache_id in _GRAPH_CACHE:
        cached = dict(_GRAPH_CACHE[cache_id])
        cached["cache_hit"] = True
        return cached

    cache_file = repo_root / ".ops" / "cache" / "ci_graph.json"
    if use_cache and cache_file.is_file():
        try:
            raw = json.loads(cache_file.read_text(encoding="utf-8"))
            if (
                isinstance(raw, dict)
                and raw.get("cache_key") == cache_key
                and isinstance(raw.get("graph"), dict)
                and isinstance(raw.get("edge_reasons"), dict)
                and isinstance(raw.get("parse_errors", {}), dict)
                and isinstance(raw.get("dynamic_import_files", {}), dict)
                and all(
                    isinstance(k, str) and isinstance(v, list) and all(isinstance(item, str) for item in v)
                    for k, v in raw["graph"].items()
                )
            ):
                graph = {k: set(v) for k, v in raw["graph"].items()}
                edge_reasons = {
                    (k.split("\0", 1)[0], k.split("\0", 1)[1]): str(v)
                    for k, v in raw["edge_reasons"].items()
                    if isinstance(k, str) and "\0" in k
                }
                result = {
                    "rel_paths": rel_paths,
                    "graph": graph,
                    "edge_reasons": edge_reasons,
                    "parse_errors": dict(raw.get("parse_errors") or {}),
                    "dynamic_import_files": dict(raw.get("dynamic_import_files") or {}),
                    "graph_hash": graph_hash,
                    "cache_key": cache_key,
                    "cache_hit": True,
                }
                _GRAPH_CACHE[cache_id] = result
                return result
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            pass

    scripts_bare_lookup: dict[str, str] = {}
    hooks_bare_lookup: dict[str, str] = {}
    for rel in rel_paths:
        parts = rel.split("/")
        if len(parts) == 2 and parts[1].endswith(".py") and parts[1] != "__init__.py":
            stem = parts[1][:-3]
            if parts[0] == "scripts":
                scripts_bare_lookup[stem] = rel
            elif parts[0] == "hooks":
                hooks_bare_lookup[stem] = rel

    graph: dict[str, set[str]] = {rel: set() for rel in rel_paths}
    edge_reasons: dict[tuple[str, str], str] = {}
    parse_errors: dict[str, str] = {}
    dynamic_import_files: dict[str, str] = {}

    for rel in rel_paths:
        full_path = repo_root / rel
        try:
            source = full_path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel)
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            parse_errors[rel] = f"{type(exc).__name__}: {exc}"
            continue

        is_test = _is_test_file(rel)
        imports: set[str] = set()
        local_bare_lookup: dict[str, str] = {}
        if "scripts" in source:
            local_bare_lookup.update(scripts_bare_lookup)
        if "hooks" in source:
            local_bare_lookup.update(hooks_bare_lookup)

        def _add_edge(target: str, tag: str) -> None:
            if target == rel or target not in rel_set:
                return
            imports.add(target)
            edge_reasons.setdefault((rel, target), tag)

        for node in ast.walk(tree):
            # 1. Direct AST imports (including TYPE_CHECKING / try-except)
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = alias.name
                    if name in lookup:
                        _add_edge(lookup[name], f"direct_import:{lookup[name]}")
                    elif name in local_bare_lookup:
                        _add_edge(local_bare_lookup[name], f"direct_import:{local_bare_lookup[name]}")
                    parts = name.split(".")
                    for i in range(1, len(parts)):
                        parent = ".".join(parts[:i])
                        if parent in lookup:
                            _add_edge(lookup[parent], f"direct_import:{lookup[parent]}")
            elif isinstance(node, ast.ImportFrom):
                resolved, has_wildcard = _resolve_import_from(node, rel, lookup)
                for tgt in resolved:
                    _add_edge(tgt, f"direct_import:{tgt}")
                if node.level == 0 and node.module:
                    top_mod = node.module.split(".")[0]
                    if top_mod in local_bare_lookup:
                        _add_edge(local_bare_lookup[top_mod], f"direct_import:{local_bare_lookup[top_mod]}")
                if has_wildcard and not is_test:
                    dynamic_import_files.setdefault(rel, f"wildcard_import:{node.module or '.'}")

            # 2 & 3. Loader refs, subprocess/CLI literals, and dynamic import checks
            elif isinstance(node, ast.Call):
                dotted = _call_dotted_name(node.func)
                name = _call_func_name(node.func)

                # Dynamic import / eval / exec detection in non-test code
                if not is_test:
                    if dotted in ("importlib.import_module", "import_module") and node.args:
                        if not (isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
                            dynamic_import_files.setdefault(rel, "dynamic_import:import_module")
                    elif name == "__import__" and node.args:
                        if not (isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
                            dynamic_import_files.setdefault(rel, "dynamic_import:__import__")
                    elif name in ("exec", "eval"):
                        dynamic_import_files.setdefault(rel, f"dynamic_exec:{name}")

                # Loader extractor: spec_from_file_location(..., <expr>)
                if name == "spec_from_file_location" and len(node.args) >= 2:
                    folded = _fold_path_expr(node.args[1])
                    if folded:
                        for tgt in _match_known_py_target(folded, rel_set):
                            _add_edge(tgt, f"spec_from_file_location:{tgt}")

                # Loader extractor: load_sibling_module("<mod>", ...)
                if name == "load_sibling_module" and node.args:
                    if isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                        mod_name = node.args[0].value.strip().replace(".py", "")
                        for prefix in ("scripts/", "hooks/", "fractalpus/"):
                            candidate = f"{prefix}{mod_name}.py"
                            if candidate in rel_set:
                                _add_edge(candidate, f"spec_from_file_location:{candidate}")

                # Subprocess / CLI literal extractor
                if (dotted.startswith("subprocess.") and name in _SUBPROCESS_FUNCS) or name in _SUBPROCESS_FUNCS:
                    if node.args:
                        lits = _extract_string_literals(node.args[0])
                        for i, lit in enumerate(lits):
                            for tgt in _match_known_py_target(lit, rel_set):
                                _add_edge(tgt, f"subprocess_cli:{tgt}")
                            if lit == "-m" and i + 1 < len(lits):
                                mod_lit = lits[i + 1].strip()
                                if mod_lit in lookup:
                                    _add_edge(lookup[mod_lit], f"subprocess_cli:{lookup[mod_lit]}")
                            if lit == "fractalpus" and i + 1 < len(lits):
                                subcmd = lits[i + 1].strip()
                                if subcmd in _KNOWN_CLI_SUBCOMMANDS:
                                    if "fractalpus/cli.py" in rel_set:
                                        _add_edge("fractalpus/cli.py", "subprocess_cli:fractalpus/cli.py")
                                    sub_mod = f"fractalpus/{subcmd.replace('-', '_')}.py"
                                    if sub_mod in rel_set:
                                        _add_edge(sub_mod, f"subprocess_cli:{sub_mod}")

        imports.discard(rel)
        graph[rel] = imports

    result = {
        "rel_paths": rel_paths,
        "graph": graph,
        "edge_reasons": edge_reasons,
        "parse_errors": parse_errors,
        "dynamic_import_files": dynamic_import_files,
        "graph_hash": graph_hash,
        "cache_key": cache_key,
        "cache_hit": False,
    }

    if use_cache:
        _GRAPH_CACHE[cache_id] = result
        cache_dir = repo_root / ".ops" / "cache"
        if cache_dir.is_dir():
            try:
                serializable = {
                    "cache_key": cache_key,
                    "graph_hash": graph_hash,
                    "graph": {k: sorted(v) for k, v in sorted(graph.items())},
                    "edge_reasons": {
                        f"{s}\0{t}": r for (s, t), r in sorted(edge_reasons.items())
                    },
                    "parse_errors": dict(sorted(parse_errors.items())),
                    "dynamic_import_files": dict(sorted(dynamic_import_files.items())),
                }
                tmp_path = cache_dir / "ci_graph.json.tmp"
                tmp_path.write_text(json.dumps(serializable, sort_keys=True), encoding="utf-8")
                tmp_path.replace(cache_file)
            except OSError:
                pass

    return result


def build_import_graph(
    repo_root: Path,
    *,
    extra_scan_dirs: Sequence[str] = (),
) -> dict[str, set[str]]:
    """Build a mapping of ``rel_path -> set_of_imported_rel_paths`` across SCAN_DIRS."""
    return _analyze_repo_graph(repo_root, extra_scan_dirs=extra_scan_dirs)["graph"]


def _discover_all_tests(repo_root: Path) -> list[str]:
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return []
    result: set[str] = set()
    for pattern in ("test_*.py", "*_test.py"):
        for py_file in tests_dir.rglob(pattern):
            if "__pycache__" in py_file.parts:
                continue
            rel = py_file.relative_to(repo_root).as_posix()
            if _is_fixture_path(rel):
                continue
            result.add(rel)
    return sorted(result)


def _parent_init_path(rel_path: str) -> str | None:
    parts = rel_path.split("/")
    if len(parts) <= 1:
        return None
    return "/".join(parts[:-1]) + "/__init__.py"


def _bfs_reverse(seeds: set[str], reverse_graph: dict[str, set[str]]) -> set[str]:
    visited = set(seeds)
    queue: deque[str] = deque(seeds)
    while queue:
        cur = queue.popleft()
        for importer in reverse_graph.get(cur, ()):
            if importer not in visited:
                visited.add(importer)
                queue.append(importer)
    return visited


def _load_ci_thresholds(
    repo_root: Path,
    max_tests: int | None,
    max_pct: int | None,
) -> tuple[int, int]:
    resolved_tests = BLAST_RADIUS_MAX_TESTS
    resolved_pct = BLAST_RADIUS_MAX_PCT
    cfg_path = repo_root / "fractalpus.config.json"
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            ci_cfg = raw.get("ci") if isinstance(raw, dict) else None
            if isinstance(ci_cfg, dict):
                if isinstance(ci_cfg.get("blast_radius_max_tests"), int):
                    resolved_tests = ci_cfg["blast_radius_max_tests"]
                if isinstance(ci_cfg.get("blast_radius_max_pct"), int):
                    resolved_pct = ci_cfg["blast_radius_max_pct"]
        except (OSError, json.JSONDecodeError):
            pass
    if max_tests is not None:
        resolved_tests = max_tests
    if max_pct is not None:
        resolved_pct = max_pct
    return resolved_tests, resolved_pct


def _tests_referencing_substring(repo_root: Path, all_tests: list[str], needles: tuple[str, ...]) -> list[str]:
    matched: list[str] = []
    for rel in all_tests:
        try:
            content = (repo_root / rel).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if any(needle in content for needle in needles):
            matched.append(rel)
    return matched


def _make_receipt(
    *,
    norm_changed: list[str],
    selected_tests: list[str],
    all_tests: list[str],
    fallback_full_suite: bool,
    fail_closed_reason: str | None,
    kill_switch_active: bool,
    selection_reasons: dict[str, list[str]],
    graph_hash: str,
    cache_key: str,
    cache_hit: bool,
    deleted_tests: list[str],
    rationale: str,
) -> dict[str, Any]:
    sorted_selected = sorted(selected_tests)
    sorted_reasons = {
        k: sorted(set(v))
        for k, v in sorted(selection_reasons.items())
    }
    total = len(all_tests)
    ratio = round(len(sorted_selected) / total, 4) if total else 0.0
    return {
        "schema_version": "2.0",
        "mode": "select_only",
        "changed_files": norm_changed,
        "selected_tests": sorted_selected,
        "total_tests": total,
        "selection_ratio": ratio,
        "fallback_full_suite": fallback_full_suite,
        "full_suite": fallback_full_suite,
        "fail_closed_reason": fail_closed_reason,
        "kill_switch_active": kill_switch_active,
        "selection_reasons": sorted_reasons,
        "graph_hash": graph_hash,
        "cache_key": cache_key,
        "cache_hit": cache_hit,
        "deleted_tests": sorted(deleted_tests),
        "rationale": rationale,
    }


def _full_suite_receipt(
    *,
    norm_changed: list[str],
    all_tests: list[str],
    reason_tag: str,
    rationale: str,
    kill_switch_active: bool = False,
    graph_hash: str = "",
    cache_key: str = "",
    cache_hit: bool = False,
    deleted_tests: list[str] | None = None,
) -> dict[str, Any]:
    return _make_receipt(
        norm_changed=norm_changed,
        selected_tests=all_tests,
        all_tests=all_tests,
        fallback_full_suite=True,
        fail_closed_reason=reason_tag,
        kill_switch_active=kill_switch_active,
        selection_reasons={t: [f"fail_closed:{reason_tag}"] for t in all_tests},
        graph_hash=graph_hash,
        cache_key=cache_key,
        cache_hit=cache_hit,
        deleted_tests=deleted_tests or [],
        rationale=rationale,
    )


def select_affected_tests(
    repo_root: Path,
    changed_files: list[str],
    force_all: bool = False,
    *,
    base_ref_error: str | None = None,
    is_pr_mode: bool = False,
    env: Mapping[str, str] | None = None,
    max_tests: int | None = None,
    max_pct: int | None = None,
    use_cache: bool = True,
    extra_scan_dirs: Sequence[str] = (),
) -> dict[str, Any]:
    """Select affected test files for ``changed_files`` with fail-closed v2.0 receipts."""
    norm_changed = sorted({normalize_repo_path(f) for f in changed_files if normalize_repo_path(f)})
    all_tests = _discover_all_tests(repo_root)
    all_tests_set = set(all_tests)

    # 1. Kill switch: env var or --all / force_all=True
    env_full, env_reason = is_full_suite_env_enabled(env)
    if env_full or force_all:
        reason_tag = env_reason if env_full else "force_all"
        rationale = (
            f"Full suite forced by {env_reason}."
            if env_full
            else "Full suite requested (--all / force_all=True)."
        )
        return _full_suite_receipt(
            norm_changed=norm_changed,
            all_tests=all_tests,
            reason_tag=reason_tag or "force_all",
            rationale=rationale,
            kill_switch_active=True,
        )

    # 2. Base ref / git diff error
    if base_ref_error:
        return _full_suite_receipt(
            norm_changed=norm_changed,
            all_tests=all_tests,
            reason_tag=f"base_ref_error:{base_ref_error}",
            rationale=f"Fail-closed fallback triggered by git/base_ref error: {base_ref_error}.",
        )

    # 3. PR mode with empty changed files
    if is_pr_mode and not norm_changed:
        return _full_suite_receipt(
            norm_changed=norm_changed,
            all_tests=all_tests,
            reason_tag="empty_diff_pr_mode",
            rationale="Fail-closed fallback triggered by empty diff in PR mode.",
        )

    # 4. conftest.py anywhere
    conftest_hits = [f for f in norm_changed if _is_conftest(f)]
    if conftest_hits:
        return _full_suite_receipt(
            norm_changed=norm_changed,
            all_tests=all_tests,
            reason_tag=f"conftest:{conftest_hits[0]}",
            rationale=f"Fail-closed fallback triggered by pytest conftest.py change: {', '.join(conftest_hits)}.",
        )

    # 5. Fail-closed config / workflow / schema files & prefixes
    triggers = [f for f in norm_changed if _is_fail_closed_file(f)]
    if triggers:
        return _full_suite_receipt(
            norm_changed=norm_changed,
            all_tests=all_tests,
            reason_tag=f"fail_closed_file:{triggers[0]}",
            rationale=f"Fail-closed fallback triggered by: {', '.join(triggers)}.",
        )

    # 6. Core shared entrypoints
    core_hits = [f for f in norm_changed if _is_core_entrypoint(f)]
    if core_hits:
        return _full_suite_receipt(
            norm_changed=norm_changed,
            all_tests=all_tests,
            reason_tag=f"core_entrypoint:{core_hits[0]}",
            rationale=f"Fail-closed fallback triggered by core entrypoint change: {', '.join(core_hits)}.",
        )

    # 7. Analyze 3-extractor graph + cache metadata
    derived_extras = _derive_extra_scan_dirs(repo_root, norm_changed)
    effective_extras = _normalize_extra_scan_dirs((*derived_extras, *extra_scan_dirs))
    analysis = _analyze_repo_graph(
        repo_root,
        use_cache=use_cache,
        extra_scan_dirs=effective_extras,
    )
    graph: dict[str, set[str]] = analysis["graph"]
    edge_reasons: dict[tuple[str, str], str] = analysis["edge_reasons"]
    parse_errors: dict[str, str] = analysis["parse_errors"]
    dynamic_import_files: dict[str, str] = analysis["dynamic_import_files"]
    graph_hash: str = analysis["graph_hash"]
    cache_key: str = analysis["cache_key"]
    cache_hit: bool = analysis["cache_hit"]

    # Any AST parse error fails closed
    if parse_errors:
        first_err = sorted(parse_errors)[0]
        return _full_suite_receipt(
            norm_changed=norm_changed,
            all_tests=all_tests,
            reason_tag=f"ast_parse_error:{first_err}",
            rationale=f"Fail-closed fallback triggered by AST parse error in {first_err}: {parse_errors[first_err]}.",
            graph_hash=graph_hash,
            cache_key=cache_key,
            cache_hit=cache_hit,
        )

    reverse_graph: dict[str, set[str]] = {}
    for src, targets in graph.items():
        for tgt in targets:
            reverse_graph.setdefault(tgt, set()).add(src)

    changed_py = [f for f in norm_changed if f.endswith(".py") and not _is_fixture_path(f)]
    changed_non_py = [f for f in norm_changed if f not in changed_py]

    existing_py: list[str] = []
    deleted_non_test_py: list[str] = []
    deleted_tests: list[str] = []
    for f in changed_py:
        if (repo_root / f).exists():
            existing_py.append(f)
        elif _is_test_file(f):
            deleted_tests.append(f)
        else:
            deleted_non_test_py.append(f)

    # Unresolvable dynamic/wildcard imports in changed non-test Python files
    for f in existing_py:
        if not _is_test_file(f) and f in dynamic_import_files:
            dyn_tag = dynamic_import_files[f]
            return _full_suite_receipt(
                norm_changed=norm_changed,
                all_tests=all_tests,
                reason_tag=f"{dyn_tag}:{f}",
                rationale=f"Fail-closed fallback triggered by dynamic/wildcard import ({dyn_tag}) in {f}.",
                graph_hash=graph_hash,
                cache_key=cache_key,
                cache_hit=cache_hit,
                deleted_tests=deleted_tests,
            )

    seed_files: set[str] = set(existing_py)
    unresolvable_deleted: list[str] = []
    for f in deleted_non_test_py:
        parent_init = _parent_init_path(f)
        if parent_init and parent_init in graph and reverse_graph.get(parent_init):
            seed_files.add(parent_init)
        else:
            unresolvable_deleted.append(f)

    if unresolvable_deleted:
        return _full_suite_receipt(
            norm_changed=norm_changed,
            all_tests=all_tests,
            reason_tag=f"deleted_module:{unresolvable_deleted[0]}",
            rationale=(
                "Fail-closed fallback triggered by deleted Python module(s) "
                f"without provable package dependents: {', '.join(unresolvable_deleted)}."
            ),
            graph_hash=graph_hash,
            cache_key=cache_key,
            cache_hit=cache_hit,
            deleted_tests=deleted_tests,
        )

    selection_reasons: dict[str, list[str]] = {}

    def _add_reason(test_path: str, reason: str) -> None:
        reasons = selection_reasons.setdefault(test_path, [])
        if reason not in reasons:
            reasons.append(reason)

    selected_tests: set[str] = set()

    # Single-pass reverse BFS tracking hop depth & edge tag
    for f in existing_py:
        if _is_test_file(f) and f in all_tests_set:
            selected_tests.add(f)
            _add_reason(f, "direct_test_edit")

    non_test_changed_py = [f for f in seed_files if not _is_test_file(f)]
    queue: deque[tuple[str, int, str]] = deque()
    visited_depth: dict[str, int] = {}
    for src in sorted(non_test_changed_py):
        visited_depth[src] = 0
        queue.append((src, 0, f"direct_import:{src}"))

    while queue:
        cur, depth, origin_tag = queue.popleft()
        for importer in sorted(reverse_graph.get(cur, ())):
            raw_edge_tag = edge_reasons.get((importer, cur), f"direct_import:{cur}")
            if raw_edge_tag.startswith(("spec_from_file_location:", "subprocess_cli:")):
                next_tag = raw_edge_tag
            elif depth == 0:
                next_tag = f"direct_import:{cur}"
            else:
                next_tag = f"transitive_import:{cur}"

            if importer in all_tests_set:
                selected_tests.add(importer)
                _add_reason(importer, next_tag)

            if importer not in visited_depth:
                visited_depth[importer] = depth + 1
                queue.append((importer, depth + 1, next_tag))

    # Non-Python asset mapping table
    for asset in changed_non_py:
        if asset in DOCS_ASSET_FILES or any(asset.startswith(p) for p in DOCS_ASSET_PREFIXES):
            for t in DOCS_ASSET_TESTS:
                if t in all_tests_set:
                    selected_tests.add(t)
                    _add_reason(t, f"asset_rule:docs:{asset}")
        elif asset.startswith("pcp/") and asset.endswith(".md"):
            for t in PCP_REGRESSION_TESTS:
                if t in all_tests_set:
                    selected_tests.add(t)
                    _add_reason(t, f"asset_rule:pcp:{asset}")
            for t in _tests_referencing_substring(repo_root, all_tests, ("pcp/",)):
                selected_tests.add(t)
                _add_reason(t, f"asset_rule:pcp:{asset}")
        elif asset.startswith("templates/"):
            for t in _tests_referencing_substring(repo_root, all_tests, ("templates/",)):
                selected_tests.add(t)
                _add_reason(t, f"asset_rule:templates:{asset}")
            for t in ("tests/test_packaging_and_hygiene.py", "tests/test_wave4_onboarding_hygiene.py"):
                if t in all_tests_set:
                    selected_tests.add(t)
                    _add_reason(t, f"asset_rule:templates:{asset}")
        elif _is_fixture_path(asset):
            fixture_name = asset.rsplit("/", 1)[-1]
            for t in _tests_referencing_substring(repo_root, all_tests, (asset, fixture_name)):
                selected_tests.add(t)
                _add_reason(t, f"asset_rule:fixture:{asset}")
        elif (native_kind := _classify_native_blood_asset(asset)) is not None:
            native_tests = _tests_referencing_substring(repo_root, all_tests, (NATIVE_BLOOD_DIR,))
            if not native_tests:
                return _full_suite_receipt(
                    norm_changed=norm_changed,
                    all_tests=all_tests,
                    reason_tag=f"native_unmatched:{asset}",
                    rationale=(
                        f"Fail-closed fallback: no tests reference '{NATIVE_BLOOD_DIR}' "
                        f"for native asset {asset}."
                    ),
                    graph_hash=graph_hash,
                    cache_key=cache_key,
                    cache_hit=cache_hit,
                    deleted_tests=deleted_tests,
                )
            for t in native_tests:
                selected_tests.add(t)
                _add_reason(t, f"asset_rule:{native_kind}:{asset}")
        else:
            return _full_suite_receipt(
                norm_changed=norm_changed,
                all_tests=all_tests,
                reason_tag=f"unknown_asset:{asset}",
                rationale=f"Fail-closed fallback triggered by unmapped non-Python asset: {asset}.",
                graph_hash=graph_hash,
                cache_key=cache_key,
                cache_hit=cache_hit,
                deleted_tests=deleted_tests,
            )

    # Explicit diff-scoped packaging/hygiene verification rule (replaces unconditional always-on scan)
    if PACKAGING_HYGIENE_TEST in all_tests_set:
        for rel_path in norm_changed:
            if _triggers_packaging_hygiene(rel_path):
                selected_tests.add(PACKAGING_HYGIENE_TEST)
                _add_reason(PACKAGING_HYGIENE_TEST, f"asset_rule:packaging_hygiene:{rel_path}")

    # Blast-radius ceiling (max_tests and max_pct)
    resolved_max_tests, resolved_max_pct = _load_ci_thresholds(repo_root, max_tests, max_pct)
    for src in non_test_changed_py:
        reachable = _bfs_reverse({src}, reverse_graph)
        reached_tests = {f for f in reachable if f in all_tests_set}
        if len(reached_tests) > resolved_max_tests:
            return _full_suite_receipt(
                norm_changed=norm_changed,
                all_tests=all_tests,
                reason_tag=f"blast_radius_tests:{src}:{len(reached_tests)}",
                rationale=(
                    f"Core module fan-out fallback: {src} reaches "
                    f"{len(reached_tests)} test files (threshold {resolved_max_tests})."
                ),
                graph_hash=graph_hash,
                cache_key=cache_key,
                cache_hit=cache_hit,
                deleted_tests=deleted_tests,
            )

    if (
        non_test_changed_py
        and all_tests
        and len(selected_tests) > 1
        and len(all_tests) >= 5
    ):
        pct = (len(selected_tests) / len(all_tests)) * 100.0
        if pct > resolved_max_pct:
            return _full_suite_receipt(
                norm_changed=norm_changed,
                all_tests=all_tests,
                reason_tag=f"blast_radius_pct:{round(pct, 1)}",
                rationale=(
                    f"Aggregate fan-out fallback: {len(selected_tests)} of "
                    f"{len(all_tests)} test files selected ({pct:.1f}% > {resolved_max_pct}%)."
                ),
                graph_hash=graph_hash,
                cache_key=cache_key,
                cache_hit=cache_hit,
                deleted_tests=deleted_tests,
            )

    if not changed_py and not changed_non_py:
        rationale = "No changed files; 0 affected tests selected."
    elif not changed_py:
        rationale = f"Selected {len(selected_tests)} affected test file(s) from {len(changed_non_py)} non-Python asset(s)."
    else:
        rationale = (
            f"Selected {len(selected_tests)} affected test file(s) from "
            f"{len(changed_py)} changed Python file(s) via AST import graph."
        )

    return _make_receipt(
        norm_changed=norm_changed,
        selected_tests=sorted(selected_tests),
        all_tests=all_tests,
        fallback_full_suite=False,
        fail_closed_reason=None,
        kill_switch_active=False,
        selection_reasons=selection_reasons,
        graph_hash=graph_hash,
        cache_key=cache_key,
        cache_hit=cache_hit,
        deleted_tests=deleted_tests,
        rationale=rationale,
    )


def select_pre_pr_impacted_tests(
    repo_root: Path,
    base_ref: str = "origin/main",
    *,
    include_invariants: bool = True,
    include_packaging_invariants: bool = False,
) -> dict[str, Any]:
    """Select impacted tests for pre-PR checks with fast always-on invariant tests first."""
    changed_files, base_ref_error = discover_changed_files_checked(repo_root, base_ref=base_ref)
    inv_pool = (
        ALWAYS_ON_INVARIANT_TESTS
        if include_packaging_invariants
        else PRE_PR_FAST_INVARIANT_TESTS
    )
    existing_invariants = (
        [t for t in inv_pool if (repo_root / t).is_file()]
        if include_invariants
        else []
    )

    if not changed_files and not base_ref_error:
        all_tests = _discover_all_tests(repo_root)
        return {
            "schema_version": "2.0",
            "mode": "pre_pr",
            "base_ref": base_ref,
            "changed_files": [],
            "invariants": list(existing_invariants),
            "selected_tests": list(existing_invariants),
            "total_tests": len(all_tests),
            "selection_ratio": round(len(existing_invariants) / len(all_tests), 4) if all_tests else 0.0,
            "fallback_full_suite": False,
            "full_suite": False,
            "fail_closed_reason": None,
            "kill_switch_active": False,
            "selection_reasons": {t: ["always_on_invariant"] for t in existing_invariants},
            "deleted_tests": [],
            "rationale": "No changed files; running always-on invariant tests only.",
        }

    selection = select_affected_tests(repo_root, changed_files, base_ref_error=base_ref_error)
    inv_set = set(existing_invariants)
    impacted = sorted({t for t in selection.get("selected_tests") or [] if t not in inv_set})
    merged = list(existing_invariants) + impacted

    selection["mode"] = "pre_pr"
    selection["selected_tests"] = merged
    selection["invariants"] = list(existing_invariants)
    selection["base_ref"] = base_ref
    total = int(selection.get("total_tests") or 0)
    selection["selection_ratio"] = round(len(merged) / total, 4) if total else 0.0

    reasons = dict(selection.get("selection_reasons") or {})
    for inv in existing_invariants:
        inv_reasons = list(reasons.get(inv) or [])
        if "always_on_invariant" not in inv_reasons:
            inv_reasons.append("always_on_invariant")
        reasons[inv] = inv_reasons
    selection["selection_reasons"] = reasons
    return selection


def check_private_repo_ci_billing(
    repo_root: Path,
    *,
    visibility: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Delegate private-repo GitHub-hosted CI billing check to the doctor cell."""
    from fractalpus.doctor_cells.private_ci_shield import (
        scan_private_cloud_ci_billing_risk,
    )

    return scan_private_cloud_ci_billing_risk(
        repo_root,
        visibility=visibility,
        env=env,
    )


def setup_local_ci_runner(
    repo_root: Path,
    *,
    mode: str = "workflow-dispatch",
    dry_run: bool = False,
    force: bool = False,
    visibility: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Wire $0 self-hosted runner / workflow_dispatch + pre-push local-CI setup."""
    from fractalpus.doctor_cells.private_ci_shield import setup_local_runner

    return setup_local_runner(
        repo_root,
        mode=mode,
        dry_run=dry_run,
        force=force,
        visibility=visibility,
        env=env,
    )

