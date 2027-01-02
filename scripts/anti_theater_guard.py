#!/usr/bin/env python3
"""Pure-stdlib AST static scanner for anti-theater, cement-test, and SSOT-shadow bugs.

Scans ``scripts/``, ``benchmarks/``, ``fractalpus/``, and ``hooks/`` (plus
``tests/`` for cement-test rules) under ``--repo-root`` for:

1. ``sys_modules_clobber``: calling ``spec_from_file_location(...)`` and
   assigning ``sys.modules[...] = ...`` in the same scope without guarding
   with ``sys.modules.get(...)`` or ``... in sys.modules``.
2. ``hardcoded_ablation_stub``: an ``*ablat*`` function returning a literal
   dict with ``"passed": False`` and ``"score": 0`` / ``0.0`` without calling
   a subprocess or callable.
3. ``hardcoded_zero_safety_metric``: dict literals hardcoding
   ``"focus_theft_events": 0`` or ``"token_savings_pct": 100`` / ``100.0``
   in non-test production scripts.
4. Cement-test rules: ``cement_wave_snapshot_name``,
   ``cement_workflow_yaml_grep``, ``cement_exact_registry_eq``, and
   diff-scoped ``cement_exact_count_snapshot``,
   ``cement_hardcoded_inventory_tuple``, and ``cement_doc_prose_snapshot``.
5. Diff-scoped hygiene rules: ``ssot_shadow_literal`` (duplicated Jev URLs,
   pricing constants, model slugs, or SemVer strings outside SSOT) and
   ``hand_rolled_file_list`` (>6 repo-relative Python path literals).
6. Optional embedded checks: ``--include-tests`` (TDD slop guard) and the
   Must-Be-Wired gate (skipped via ``--skip-organ-wiring`` or incremental mode).

Usage:
    python scripts/anti_theater_guard.py
        [--repo-root . | --repo .] [--format json|text | --json] [--strict]
        [--diff-base REF] [--include-tests] [--skip-organ-wiring]
        [--files PATH ...] [--changed-files PATH ...] [--git-diff] [--base REF]
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

try:
    from scripts import _gate_cli, _quality_gate_cli
except ImportError:
    import importlib.util as _importlib_util

    _SCRIPTS_DIR = Path(__file__).resolve().parent

    def _load_local_script(mod_name: str):
        cached = sys.modules.get(mod_name)
        if cached is not None:
            return cached
        spec = _importlib_util.spec_from_file_location(mod_name, _SCRIPTS_DIR / f"{mod_name}.py")
        if spec is None or spec.loader is None:
            raise ImportError(f"Unable to load {mod_name} from {_SCRIPTS_DIR}")
        mod = _importlib_util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        return mod

    _gate_cli = _load_local_script("_gate_cli")  # type: ignore[assignment]
    _quality_gate_cli = _load_local_script("_quality_gate_cli")  # type: ignore[assignment]

SCAN_DIRS = ("scripts", "benchmarks", "fractalpus", "hooks")

_WAVE_SNAPSHOT_RE = re.compile(r"^test_(?:w\d+|wave\d+|s\d+)_", re.IGNORECASE)
_WORKFLOW_REF_RE = re.compile(r"(?:\.github/workflows/|ci\.yml|release\.yml)", re.IGNORECASE)
_STRING_ESCAPE_RE = re.compile(r"\\(?:x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|N\{)")
_CACHE_SCHEMA_VERSION = 1
_CACHE_REL_PATH = Path(".ops") / "cache" / "anti_theater_guard_cache.json"

_DIFF_HEADER_RE = re.compile(r"^\+\+\+ b/(.+)$")
_DIFF_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")

_JEV_SSOT_PREFIXES = (
    "fractalpus/budget/ledger.py",
    "scripts/jev_adapter.py",
    "fractalpus.config.json",
    "docs/",
)
_JEV_SHADOW_RE = re.compile(r"api\.typesafe\.ai", re.IGNORECASE)
_JEV_PRICING_SSOT_FILE = "fractalpus/budget/ledger.py"
_JEV_PRICING_SHADOW_RE = re.compile(
    r"^\s*[A-Za-z_]*TYPESAFE_STD_2027_[A-Za-z0-9_]*\s*(?::\s*[^=\n]+)?=\s*(?!=)",
    re.IGNORECASE,
)

_MODEL_SSOT_FILES = {
    "fractalpus.config.json",
    ".ops/fractalpus.json",
    "scripts/config_loader.py",
    "fractalpus/auto_transmission.py",
    "fractalpus/gear_shifting.py",
}
_MODEL_SLUG_RE = re.compile(
    r"(?:gemini-4-neon-|gemini-helium-|gemini-2\.|gemini-3\.)",
    re.IGNORECASE,
)

_VERSION_SSOT_FILES = {
    "pyproject.toml",
    "plugin.json",
    "CHANGELOG.md",
    "README.md",
    "llms.txt",
    "docs/AGENT-SETUP.md",
}
_VERSION_SHADOW_RE = re.compile(
    r"(?:fractalpus[^\n\r]{0,24}\b\d+\.\d+\.\d+\b|\bVERSION\s*=\s*['\"]\d+\.\d+\.\d+['\"])",
    re.IGNORECASE,
)

_REPO_PATH_LITERAL_RE = re.compile(
    r"^(?:tests/test_[^/]+\.py|scripts/[^/]+\.py|fractalpus/.+\.py)$"
)

_INVENTORY_NAME_RE = re.compile(
    r"(?:pcp_roles|cli_commands|pcp_levels|skills|roles|commands|levels|hooks|workflows|subcommands)",
    re.IGNORECASE,
)
_EXPECTED_INVENTORY_NAME_RE = re.compile(
    r"^EXPECTED_(?:SKILLS|COMMANDS|ROLES|FILES|WORKFLOWS)\b",
    re.IGNORECASE,
)
_INVENTORY_FILENAME_RE = re.compile(r"\.(?:py|md|json|ya?ml)$", re.IGNORECASE)
_REPO_ROOT_VAR_RE = re.compile(r"^(?:repo_?root|project_?root|root|base_?dir)$", re.IGNORECASE)
_REPO_DOC_FILES = {"readme.md", "agents.md", "changelog.md", "llms.txt"}

_SHA_HEX_DIGEST_LENGTHS: frozenset[int] = frozenset({64, 96, 128})
_SHA_DIGEST_NAME_RE = re.compile(
    r"(?:sha(?:256|384|512)|digest|hash|hexdigest|hmac)",
    re.IGNORECASE,
)
_LEN_EQ_INT_RE = re.compile(
    r"len\(\s*([^)]+)\s*\)\s*==\s*(\d+)\b|\b(\d+)\s*==\s*len\(\s*([^)]+)\s*\)"
)


def _is_sha_hex_digest_length_exemption(finding: dict[str, Any]) -> bool:
    """Return True if a HARDCODED_COUNT_PROSE_SLOP finding checks a SHA-256/384/512 hex-digest length."""
    if str(finding.get("rule", "")) != "HARDCODED_COUNT_PROSE_SLOP":
        return False
    evidence = str(finding.get("evidence", ""))
    if not evidence:
        return False
    matches = list(_LEN_EQ_INT_RE.finditer(evidence))
    if not matches:
        return False
    for match in matches:
        expr = (match.group(1) or match.group(4) or "").strip()
        num_str = (match.group(2) or match.group(3) or "").strip()
        try:
            length = int(num_str)
        except ValueError:
            return False
        if length not in _SHA_HEX_DIGEST_LENGTHS:
            return False
        if not _SHA_DIGEST_NAME_RE.search(expr):
            return False
    return True


def windows_silent_subprocess_kwargs() -> dict[str, Any]:
    """Return pure-stdlib subprocess kwargs that prevent console popups on Windows."""
    if sys.platform != "win32":
        return {}
    kwargs: dict[str, Any] = {
        "creationflags": int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)),
    }
    if hasattr(subprocess, "STARTUPINFO"):
        si = subprocess.STARTUPINFO()
        si.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
        si.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
        kwargs["startupinfo"] = si
    return kwargs


_SKIP_DIRS = frozenset({
    ".git",
    "__pycache__",
    ".worktrees",
    "worktrees",
    ".ops",
    "build",
    "dist",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".venv",
    "venv",
    "target",
})


def _is_test_path(path: Path) -> bool:
    name = path.name.lower()
    if name.startswith("test_") or name.endswith("_test.py"):
        return True
    return any(part.lower() in {"test", "tests", "__pycache__"} for part in path.parts)


def _iter_target_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    for subdir in SCAN_DIRS:
        base = repo_root / subdir
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base, topdown=True, followlinks=False):
            dirnames[:] = sorted(
                d for d in dirnames if d not in _SKIP_DIRS and not d.endswith(".egg-info")
            )
            parent = Path(dirpath)
            for fname in sorted(filenames):
                if not fname.endswith(".py"):
                    continue
                py_file = parent / fname
                rel = py_file.relative_to(repo_root)
                if _is_skipped_worktree_path(rel) or _is_test_path(rel):
                    continue
                files.append(py_file)
    return files


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _is_sys_modules_attr(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "modules"
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
    )


def _is_sys_modules_subscript(node: ast.AST) -> bool:
    return isinstance(node, ast.Subscript) and _is_sys_modules_attr(node.value)


def _is_sys_modules_get_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and _is_sys_modules_attr(node.func.value)
    )


def _is_in_sys_modules_compare(node: ast.AST) -> bool:
    if not isinstance(node, ast.Compare):
        return False
    if not any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops):
        return False
    return any(_is_sys_modules_attr(comp) for comp in node.comparators)


def _is_spec_from_file_location_call(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and _call_name(node) == "spec_from_file_location"


def _is_zero_number(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and not isinstance(node.value, bool)
        and isinstance(node.value, (int, float))
        and node.value == 0
    )


def _is_hundred_number(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and not isinstance(node.value, bool)
        and isinstance(node.value, (int, float))
        and node.value == 100
    )


def _is_false_bool(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is False


def _dict_items(node: ast.Dict) -> dict[str, ast.AST]:
    items: dict[str, ast.AST] = {}
    for key, value in zip(node.keys, node.values):
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            items[key.value] = value
    return items


def _walk_scope_nodes(scope: ast.AST) -> Iterable[ast.AST]:
    """Yield nodes belonging directly to ``scope`` without descending into nested defs/classes."""
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        current = stack.pop()
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield current
        stack.extend(ast.iter_child_nodes(current))


def _check_sys_modules_clobber(scope: ast.AST, rel_path: str) -> list[dict[str, Any]]:
    has_spec_call = False
    has_guard = False
    clobber_lines: list[int] = []

    for node in _walk_scope_nodes(scope):
        if _is_spec_from_file_location_call(node):
            has_spec_call = True
        elif _is_sys_modules_get_call(node) or _is_in_sys_modules_compare(node):
            has_guard = True
        elif isinstance(node, ast.Assign):
            if any(_is_sys_modules_subscript(t) for t in node.targets):
                clobber_lines.append(getattr(node, "lineno", 1))
        elif isinstance(node, ast.AnnAssign) and _is_sys_modules_subscript(node.target):
            clobber_lines.append(getattr(node, "lineno", 1))

    if has_spec_call and clobber_lines and not has_guard:
        scope_name = getattr(scope, "name", "<module>")
        return [
            {
                "rule": "sys_modules_clobber",
                "file": rel_path,
                "line": clobber_lines[0],
                "message": (
                    f"{scope_name}: spec_from_file_location() paired with "
                    "sys.modules[...] assignment without checking sys.modules.get(...) "
                    "or `... in sys.modules` first."
                ),
            }
        ]
    return []


def _check_hardcoded_ablation_stub(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    rel_path: str,
) -> list[dict[str, Any]]:
    if "ablat" not in func.name.lower():
        return []

    has_call = False
    stub_returns: list[int] = []
    for node in _walk_scope_nodes(func):
        if isinstance(node, ast.Call):
            has_call = True
        elif isinstance(node, ast.Return) and isinstance(node.value, ast.Dict):
            items = _dict_items(node.value)
            if (
                "passed" in items
                and "score" in items
                and _is_false_bool(items["passed"])
                and _is_zero_number(items["score"])
            ):
                stub_returns.append(getattr(node, "lineno", func.lineno))

    if stub_returns and not has_call:
        return [
            {
                "rule": "hardcoded_ablation_stub",
                "file": rel_path,
                "line": stub_returns[0],
                "message": (
                    f"{func.name}: ablation function returns literal "
                    "{'passed': False, 'score': 0.0} without executing a subprocess or callable."
                ),
            }
        ]
    return []


def _check_hardcoded_zero_safety_metric(tree: ast.AST, rel_path: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        items = _dict_items(node)
        if "focus_theft_events" in items and _is_zero_number(items["focus_theft_events"]):
            # Skip unverified initializers like {"ok": False, "focus_theft_events": 0, "focus_theft_verified": False}.
            is_unverified_init = (
                ("ok" in items and _is_false_bool(items["ok"]))
                or ("focus_theft_verified" in items and _is_false_bool(items["focus_theft_verified"]))
            )
            if not is_unverified_init:
                findings.append(
                    {
                        "rule": "hardcoded_zero_safety_metric",
                        "file": rel_path,
                        "line": getattr(node, "lineno", 1),
                        "message": "Hardcoded dict literal 'focus_theft_events': 0 in non-test script.",
                    }
                )
        if "token_savings_pct" in items and _is_hundred_number(items["token_savings_pct"]):
            findings.append(
                {
                    "rule": "hardcoded_zero_safety_metric",
                    "file": rel_path,
                    "line": getattr(node, "lineno", 1),
                    "message": "Hardcoded dict literal 'token_savings_pct': 100 in non-test script.",
                }
            )
    return findings


def _iter_test_files(repo_root: Path) -> list[Path]:
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return []
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(tests_dir, topdown=True, followlinks=False):
        parent = Path(dirpath)
        is_tests_root = parent == tests_dir
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d.lower() != "__pycache__" and not (is_tests_root and d.lower() == "fixtures")
        )
        for fname in sorted(filenames):
            if not fname.endswith(".py"):
                continue
            name_lower = fname.lower()
            if not (name_lower.startswith("test_") or name_lower.endswith("_test.py")):
                continue
            files.append(parent / fname)
    return files


def _expr_references_registry(node: ast.AST) -> bool:
    """Return True if expression references ``.__all__`` or ``.keys()`` (even wrapped)."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute) and sub.attr == "__all__":
            return True
        if (
            isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Attribute)
            and sub.func.attr == "keys"
        ):
            return True
    return False


def _check_cement_wave_snapshot_name(rel_path: str) -> list[dict[str, Any]]:
    basename = Path(rel_path).name
    if _WAVE_SNAPSHOT_RE.match(basename):
        return [
            {
                "rule": "cement_wave_snapshot_name",
                "file": rel_path,
                "line": 1,
                "message": (
                    f"Test filename '{basename}' matches wave-snapshot pattern "
                    "(^test_(w\\d+|wave\\d+|s\\d+)_). Name tests by behavior, not wave."
                ),
            }
        ]
    return []


def _iter_scope_nodes(scope_stmts: list[ast.stmt]) -> list[ast.AST]:
    """Yield AST nodes within statements without descending into nested defs."""
    nodes: list[ast.AST] = []
    stack: list[ast.AST] = list(scope_stmts)
    while stack:
        current = stack.pop()
        nodes.append(current)
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        stack.extend(ast.iter_child_nodes(current))
    return nodes


def _check_cement_workflow_yaml_grep(tree: ast.AST, rel_path: str) -> list[dict[str, Any]]:
    scopes: list[list[ast.stmt]] = []
    if isinstance(tree, ast.Module):
        scopes.append(tree.body)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scopes.append(node.body)

    findings: list[dict[str, Any]] = []
    for scope_stmts in scopes:
        scope_nodes = _iter_scope_nodes(scope_stmts)
        has_workflow_ref = any(
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and _WORKFLOW_REF_RE.search(node.value)
            for node in scope_nodes
        )
        if not has_workflow_ref:
            continue

        for node in scope_nodes:
            if not isinstance(node, ast.Assert):
                continue
            hit = False
            for sub in ast.walk(node.test):
                if (
                    isinstance(sub, ast.Compare)
                    and any(isinstance(op, (ast.In, ast.NotIn)) for op in sub.ops)
                    and isinstance(sub.left, ast.Constant)
                    and isinstance(sub.left.value, str)
                    and len(sub.left.value) >= 2
                ):
                    findings.append(
                        {
                            "rule": "cement_workflow_yaml_grep",
                            "file": rel_path,
                            "line": getattr(node, "lineno", 1),
                            "message": (
                                "Test references workflow YAML and asserts literal string "
                                f"membership ({sub.left.value!r}). Parse YAML or test behavior instead."
                            ),
                        }
                    )
                    hit = True
                    break
            if hit:
                break
    return findings


def _check_cement_exact_registry_eq(tree: ast.AST, rel_path: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert) and isinstance(node.test, ast.Compare):
            if any(isinstance(op, ast.Eq) for op in node.test.ops):
                sides = [node.test.left, *node.test.comparators]
                if any(_expr_references_registry(side) for side in sides):
                    findings.append(
                        {
                            "rule": "cement_exact_registry_eq",
                            "file": rel_path,
                            "line": getattr(node, "lineno", 1),
                            "message": (
                                "Test asserts exact equality against '.__all__' or '.keys()'. "
                                "Assert required subset/membership instead of exact registry freeze."
                            ),
                        }
                    )
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "assertEqual"
            and len(node.args) >= 2
            and (_expr_references_registry(node.args[0]) or _expr_references_registry(node.args[1]))
        ):
            findings.append(
                {
                    "rule": "cement_exact_registry_eq",
                    "file": rel_path,
                    "line": getattr(node, "lineno", 1),
                    "message": (
                        "Test calls assertEqual against '.__all__' or '.keys()'. "
                        "Assert required subset/membership instead of exact registry freeze."
                    ),
                }
            )
    return findings


_LEGACY_PYYAML_TEST_ALLOWLIST: frozenset[str] = frozenset(
    {
        # Reason: pre-existing tests prior to CG-1 #8361; Expiry: remove each entry once migrated to stdlib YAML parsing.
        "tests/test_awakening_a4_crucible_and_chaos.py",
        "tests/test_ci_docs_only_pip_cache_guard.py",
        "tests/test_feedback_skills_and_submitter.py",
        "tests/test_fractalpus_action_pr_bot.py",
        "tests/test_github_action_and_replay_cards.py",
        "tests/test_release_workflow_latency_and_reuse.py",
    }
)


def _check_test_pyyaml_import(tree: ast.AST, rel_path: str) -> list[dict[str, Any]]:
    """Flag AST ``import yaml`` / ``from yaml import`` inside ``tests/``.

    GitHub Fast gate runs pure-stdlib Python without PyYAML. Because this is
    AST-based, docstrings and comments mentioning ``import yaml`` are ignored.
    """
    norm = rel_path.replace("\\", "/")
    if not (norm.startswith("tests/") or "/tests/" in norm):
        return []
    if norm in _LEGACY_PYYAML_TEST_ALLOWLIST:
        return []
    findings: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "yaml" or alias.name.startswith("yaml."):
                    findings.append(
                        {
                            "rule": "test_pyyaml_import",
                            "file": rel_path,
                            "line": int(getattr(node, "lineno", 1)),
                            "message": (
                                "Test imports PyYAML ('import yaml'), which is unavailable "
                                "in pure-stdlib Fast gate CI. Use stdlib parsing instead."
                            ),
                        }
                    )
        elif (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module
            and (node.module == "yaml" or node.module.startswith("yaml."))
        ):
            findings.append(
                {
                    "rule": "test_pyyaml_import",
                    "file": rel_path,
                    "line": int(getattr(node, "lineno", 1)),
                    "message": (
                        "Test imports from PyYAML ('from yaml import ...'), which is "
                        "unavailable in pure-stdlib Fast gate CI. Use stdlib parsing instead."
                    ),
                }
            )
    return findings


def _test_rule_flags(source: str) -> tuple[bool, bool, bool]:
    """Return lossless (check_workflow, check_registry, check_yaml_import) flags."""
    has_escape = "\\" in source and bool(_STRING_ESCAPE_RE.search(source))
    check_workflow = has_escape or bool(_WORKFLOW_REF_RE.search(source))
    check_registry = ("__all__" in source) or (".keys" in source)
    check_yaml = "yaml" in source
    return check_workflow, check_registry, check_yaml


def scan_test_source(source: str, rel_path: str = "<memory>") -> list[dict[str, Any]]:
    """Scan a test file source for cement-test anti-patterns."""
    check_workflow, check_registry, check_yaml = _test_rule_flags(source)
    tree = ast.parse(source, filename=rel_path)
    findings: list[dict[str, Any]] = []
    findings.extend(_check_cement_wave_snapshot_name(rel_path))
    if check_workflow:
        findings.extend(_check_cement_workflow_yaml_grep(tree, rel_path))
    if check_registry:
        findings.extend(_check_cement_exact_registry_eq(tree, rel_path))
    if check_yaml:
        findings.extend(_check_test_pyyaml_import(tree, rel_path))
    findings.sort(key=lambda item: (item["file"], item["line"], item["rule"]))
    return findings


def _parse_unified_diff_added_lines(diff_text: str) -> dict[str, dict[int, str]]:
    """Return mapping of repo-relative path -> {new_lineno: added_line_text}."""
    added_by_file: dict[str, dict[int, str]] = {}
    current_file: str | None = None
    new_lineno = 0

    for raw_line in diff_text.splitlines():
        if raw_line.startswith("+++ "):
            match = _DIFF_HEADER_RE.match(raw_line)
            if match:
                current_file = match.group(1).strip()
                added_by_file.setdefault(current_file, {})
            else:
                current_file = None
            continue
        hunk_match = _DIFF_HUNK_RE.match(raw_line)
        if hunk_match:
            new_lineno = int(hunk_match.group(1))
            continue
        if current_file is None:
            continue
        if raw_line.startswith("+") and not raw_line.startswith("+++"):
            added_by_file[current_file][new_lineno] = raw_line[1:]
            new_lineno += 1
        elif raw_line.startswith(" "):
            new_lineno += 1

    return added_by_file


def _is_in_ssot_prefixes(rel_path: str, prefixes: tuple[str, ...]) -> bool:
    return any(
        rel_path == prefix or rel_path.startswith(prefix)
        for prefix in prefixes
    )


_AUTOGEN_START_RE = re.compile(
    r"<!--\s*FRACTALPUS:AUTOGEN(?::([A-Z0-9_]+))?:START\s*-->",
    re.IGNORECASE,
)
_AUTOGEN_END_RE = re.compile(
    r"<!--\s*FRACTALPUS:AUTOGEN(?::([A-Z0-9_]+))?:END\s*-->",
    re.IGNORECASE,
)
_AUTOGEN_DOC_SUFFIXES = (".md", ".markdown", ".txt", ".rst")


def _autogen_block_line_numbers(repo_root: Path, rel_path: str) -> set[int]:
    """Return 1-indexed line numbers inside properly closed FRACTALPUS:AUTOGEN blocks.

    Fail-closed: an unclosed START marker does not exempt any lines below it.
    """
    norm = rel_path.replace("\\", "/")
    if not norm.lower().endswith(_AUTOGEN_DOC_SUFFIXES):
        return set()
    target = repo_root / norm
    if not target.is_file():
        return set()
    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return set()

    exempt: set[int] = set()
    open_tag: str | None = None
    pending: list[int] = []
    for lineno, line in enumerate(lines, start=1):
        start_match = _AUTOGEN_START_RE.search(line)
        end_match = _AUTOGEN_END_RE.search(line)
        if open_tag is None:
            if start_match and not end_match:
                open_tag = (start_match.group(1) or "").upper()
                pending = [lineno]
            elif start_match and end_match:
                s_tag = (start_match.group(1) or "").upper()
                e_tag = (end_match.group(1) or "").upper()
                if s_tag == e_tag:
                    exempt.add(lineno)
        else:
            pending.append(lineno)
            if end_match and (end_match.group(1) or "").upper() == open_tag:
                exempt.update(pending)
                open_tag = None
                pending = []
            elif start_match and not end_match:
                open_tag = (start_match.group(1) or "").upper()
                pending = [lineno]
    return exempt


def _check_diff_ssot_shadows(
    rel_path: str,
    added_lines: dict[int, str],
    *,
    exempt_lines: set[int] | None = None,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    norm = rel_path.replace("\\", "/")

    for lineno in sorted(added_lines):
        if exempt_lines and lineno in exempt_lines:
            continue
        text = added_lines[lineno]
        if not _is_in_ssot_prefixes(norm, _JEV_SSOT_PREFIXES) and _JEV_SHADOW_RE.search(text):
            findings.append(
                {
                    "rule": "ssot_shadow_literal",
                    "file": norm,
                    "line": lineno,
                    "message": "Added line duplicates Jev API URL literal ('api.typesafe.ai') outside canonical SSOT.",
                    "remediation": "Import Jev endpoint/pricing constants from scripts/jev_adapter.py or fractalpus/budget/ledger.py.",
                }
            )
        if (
            norm != _JEV_PRICING_SSOT_FILE
            and not norm.startswith("tests/")
            and _JEV_PRICING_SHADOW_RE.search(text)
        ):
            findings.append(
                {
                    "rule": "ssot_shadow_literal",
                    "file": norm,
                    "line": lineno,
                    "message": "Added line duplicates TypeSafe 2027 hosted Jev pricing constant outside canonical SSOT.",
                    "remediation": "Import from fractalpus.budget.ledger instead of duplicating SSOT pricing literals.",
                }
            )
        if norm not in _MODEL_SSOT_FILES and _MODEL_SLUG_RE.search(text):
            findings.append(
                {
                    "rule": "ssot_shadow_literal",
                    "file": norm,
                    "line": lineno,
                    "message": "Added line hardcodes a Gemini model slug outside canonical config.",
                    "remediation": "Read model slugs from fractalpus.config.json / .ops/fractalpus.json via scripts/config_loader.py.",
                }
            )
        if (
            norm not in _VERSION_SSOT_FILES
            and not norm.startswith("tests/")
            and _VERSION_SHADOW_RE.search(text)
        ):
            findings.append(
                {
                    "rule": "ssot_shadow_literal",
                    "file": norm,
                    "line": lineno,
                    "message": "Added line hardcodes a Fractalpus SemVer version string outside canonical release metadata.",
                    "remediation": "Read the version dynamically from pyproject.toml / plugin.json instead of hardcoding it.",
                }
            )
    return findings


def _extract_literal_collection_elts(node: ast.AST) -> list[ast.expr] | None:
    """Return element list for literal list/tuple/set/frozenset nodes."""
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return node.elts
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "frozenset"
        and node.args
        and isinstance(node.args[0], (ast.List, ast.Tuple, ast.Set))
    ):
        return node.args[0].elts
    return None


def _is_int_constant(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int)
        and not isinstance(node.value, bool)
    )


def _expr_references_inventory_name(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and _INVENTORY_NAME_RE.search(sub.id):
            return True
        if isinstance(sub, ast.Attribute) and _INVENTORY_NAME_RE.search(sub.attr):
            return True
        if (
            isinstance(sub, ast.Constant)
            and isinstance(sub.value, str)
            and _INVENTORY_NAME_RE.search(sub.value)
        ):
            return True
    return False


def _is_inventory_len_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "len"
        and len(node.args) == 1
        and _expr_references_inventory_name(node.args[0])
    )


def _is_node_touched(node: ast.AST, added_set: set[int]) -> bool:
    start_line = getattr(node, "lineno", 0)
    end_line = getattr(node, "end_lineno", start_line)
    return any(ln in added_set for ln in range(start_line, end_line + 1))


def _check_diff_hand_rolled_file_lists(
    repo_root: Path,
    rel_path: str,
    added_lines: dict[int, str],
) -> tuple[list[dict[str, Any]], set[int]]:
    norm = rel_path.replace("\\", "/")
    if not norm.endswith(".py"):
        return [], set()
    full_path = repo_root / norm
    if not full_path.is_file():
        return [], set()
    try:
        tree = ast.parse(full_path.read_text(encoding="utf-8"), filename=norm)
    except (OSError, SyntaxError, UnicodeDecodeError):
        return [], set()

    added_set = set(added_lines)
    findings: list[dict[str, Any]] = []
    seen_lines: set[int] = set()

    for node in ast.walk(tree):
        elts = _extract_literal_collection_elts(node)
        if not elts or len(elts) <= 6:
            continue

        start_line = getattr(node, "lineno", 0)
        if not _is_node_touched(node, added_set):
            continue
        if start_line in seen_lines:
            continue

        matching = sum(
            1
            for elt in elts
            if isinstance(elt, ast.Constant)
            and isinstance(elt.value, str)
            and _REPO_PATH_LITERAL_RE.match(elt.value.strip())
        )
        if matching > 6:
            seen_lines.add(start_line)
            findings.append(
                {
                    "rule": "hand_rolled_file_list",
                    "file": norm,
                    "line": start_line,
                    "message": (
                        f"Added literal collection lists {matching} repo-relative Python file paths (>6)."
                    ),
                    "remediation": (
                        "Use dynamic discovery (e.g. Path.glob/rglob or pkgutil) instead of hardcoding sibling file lists."
                    ),
                }
            )
    return findings, seen_lines


def _extract_path_div_parts(node: ast.AST) -> tuple[str | None, list[str]]:
    """Decompose ``ROOT / 'docs' / 'a.md'`` into ``('ROOT', ['docs', 'a.md'])``."""
    parts: list[str] = []
    cur: ast.AST = node
    while True:
        if isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Div):
            if isinstance(cur.right, ast.Constant) and isinstance(cur.right.value, str):
                parts.append(cur.right.value)
                cur = cur.left
                continue
            return None, []
        if (
            isinstance(cur, ast.Call)
            and isinstance(cur.func, ast.Attribute)
            and cur.func.attr == "joinpath"
            and all(isinstance(a, ast.Constant) and isinstance(a.value, str) for a in cur.args)
        ):
            for arg in reversed(cur.args):
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    parts.append(arg.value)
            cur = cur.func.value
            continue
        break
    parts.reverse()
    if isinstance(cur, ast.Name):
        return cur.id, parts
    if isinstance(cur, ast.Attribute):
        return cur.attr, parts
    return None, []


def _is_repo_doc_expr(node: ast.AST) -> bool:
    base_name, raw_parts = _extract_path_div_parts(node)
    if not base_name or not raw_parts:
        return False
    if not _REPO_ROOT_VAR_RE.match(base_name):
        return False
    joined = "/".join(p.strip("/\\").replace("\\", "/") for p in raw_parts if p).lower()
    if joined in _REPO_DOC_FILES:
        return True
    return bool(joined.startswith("docs/") and joined.endswith(".md"))


def _check_diff_cement_exact_count_snapshot(
    tree: ast.AST,
    norm: str,
    added_set: set[int],
) -> list[dict[str, Any]]:
    if not (norm.startswith("tests/") and norm.endswith(".py")):
        return []
    findings: list[dict[str, Any]] = []
    seen_lines: set[int] = set()
    remediation = "Assert >= 1 or required subset/membership instead of freezing exact repo counts."

    for node in ast.walk(tree):
        start_line = getattr(node, "lineno", 0)
        if start_line in seen_lines or not _is_node_touched(node, added_set):
            continue
        if isinstance(node, ast.Assert) and isinstance(node.test, ast.Compare):
            operands = [node.test.left, *node.test.comparators]
            for left, op, right in zip(operands, node.test.ops, operands[1:]):
                if not isinstance(op, ast.Eq):
                    continue
                if (_is_inventory_len_call(left) and _is_int_constant(right)) or (
                    _is_int_constant(left) and _is_inventory_len_call(right)
                ):
                    seen_lines.add(start_line)
                    findings.append(
                        {
                            "rule": "cement_exact_count_snapshot",
                            "file": norm,
                            "line": start_line,
                            "message": (
                                "Test asserts exact equality between len(...) of a repo-inventory "
                                "name and an integer literal."
                            ),
                            "remediation": remediation,
                        }
                    )
                    break
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "assertEqual"
            and len(node.args) >= 2
        ):
            first, second = node.args[0], node.args[1]
            if (_is_inventory_len_call(first) and _is_int_constant(second)) or (
                _is_int_constant(first) and _is_inventory_len_call(second)
            ):
                seen_lines.add(start_line)
                findings.append(
                    {
                        "rule": "cement_exact_count_snapshot",
                        "file": norm,
                        "line": start_line,
                        "message": (
                            "Test calls assertEqual comparing len(...) of a repo-inventory "
                            "name against an integer literal."
                        ),
                        "remediation": remediation,
                    }
                )
    return findings


def _check_diff_cement_hardcoded_inventory_tuple(
    tree: ast.AST,
    norm: str,
    added_set: set[int],
    hand_rolled_lines: set[int],
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    seen_lines: set[int] = set()
    remediation = (
        "Derive inventory dynamically via Path.glob/rglob/pkgutil or assert required "
        "subset membership instead of hardcoding snapshot tuples."
    )

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and node.value is not None:
            targets: list[ast.expr] = node.targets
            value: ast.expr = node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
            value = node.value
        else:
            continue
        elts = _extract_literal_collection_elts(value)
        if not elts:
            continue
        start_line = getattr(node, "lineno", 0)
        if start_line in seen_lines or not _is_node_touched(node, added_set):
            continue
        matched_name: str | None = None
        for tgt in targets:
            name = (
                tgt.id
                if isinstance(tgt, ast.Name)
                else tgt.attr if isinstance(tgt, ast.Attribute) else None
            )
            if name and _EXPECTED_INVENTORY_NAME_RE.match(name):
                matched_name = name
                break
        if matched_name is not None:
            seen_lines.add(start_line)
            findings.append(
                {
                    "rule": "cement_hardcoded_inventory_tuple",
                    "file": norm,
                    "line": start_line,
                    "message": (
                        f"Added hardcoded inventory collection assigned to '{matched_name}'."
                    ),
                    "remediation": remediation,
                }
            )

    for node in ast.walk(tree):
        elts = _extract_literal_collection_elts(node)
        if not elts or len(elts) <= 6:
            continue
        start_line = getattr(node, "lineno", 0)
        if start_line in seen_lines or start_line in hand_rolled_lines:
            continue
        if not _is_node_touched(node, added_set):
            continue
        matching = sum(
            1
            for elt in elts
            if isinstance(elt, ast.Constant)
            and isinstance(elt.value, str)
            and _INVENTORY_FILENAME_RE.search(elt.value.strip())
        )
        if matching > 6:
            seen_lines.add(start_line)
            findings.append(
                {
                    "rule": "cement_hardcoded_inventory_tuple",
                    "file": norm,
                    "line": start_line,
                    "message": (
                        f"Added literal collection lists {matching} filename literals (>6)."
                    ),
                    "remediation": remediation,
                }
            )
    return findings


def _check_diff_cement_doc_prose_snapshot(
    tree: ast.AST,
    norm: str,
    added_set: set[int],
) -> list[dict[str, Any]]:
    if not (norm.startswith("tests/") and norm.endswith(".py")):
        return []
    scopes: list[list[ast.stmt]] = []
    if isinstance(tree, ast.Module):
        scopes.append(tree.body)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scopes.append(node.body)

    findings: list[dict[str, Any]] = []
    seen_lines: set[int] = set()
    remediation = (
        "Test behavioral contracts or structured metadata/temp-dir fixtures instead "
        "of freezing real repo doc prose."
    )

    for scope_stmts in scopes:
        scope_nodes = _iter_scope_nodes(scope_stmts)
        if not any(_is_repo_doc_expr(n) for n in scope_nodes):
            continue
        for node in scope_nodes:
            start_line = getattr(node, "lineno", 0)
            if start_line in seen_lines or not _is_node_touched(node, added_set):
                continue
            if isinstance(node, ast.Assert):
                for sub in ast.walk(node.test):
                    if (
                        isinstance(sub, ast.Compare)
                        and any(isinstance(op, (ast.In, ast.NotIn)) for op in sub.ops)
                        and isinstance(sub.left, ast.Constant)
                        and isinstance(sub.left.value, str)
                        and len(sub.left.value) >= 2
                    ):
                        seen_lines.add(start_line)
                        findings.append(
                            {
                                "rule": "cement_doc_prose_snapshot",
                                "file": norm,
                                "line": start_line,
                                "message": (
                                    "Test reads real repo doc and asserts literal prose substring "
                                    f"({sub.left.value!r})."
                                ),
                                "remediation": remediation,
                            }
                        )
                        break
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"assertIn", "assertNotIn"}
                and len(node.args) >= 2
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and len(node.args[0].value) >= 2
            ):
                seen_lines.add(start_line)
                findings.append(
                    {
                        "rule": "cement_doc_prose_snapshot",
                        "file": norm,
                        "line": start_line,
                        "message": (
                            "Test reads real repo doc and asserts literal prose substring "
                            f"({node.args[0].value!r})."
                        ),
                        "remediation": remediation,
                    }
                )
    return findings


def _check_diff_cement_rules(
    repo_root: Path,
    rel_path: str,
    added_lines: dict[int, str],
    hand_rolled_lines: set[int],
) -> list[dict[str, Any]]:
    norm = rel_path.replace("\\", "/")
    if not norm.endswith(".py"):
        return []
    full_path = repo_root / norm
    if not full_path.is_file():
        return []
    try:
        tree = ast.parse(full_path.read_text(encoding="utf-8"), filename=norm)
    except (OSError, SyntaxError, UnicodeDecodeError):
        return []
    added_set = set(added_lines)
    findings: list[dict[str, Any]] = []
    findings.extend(_check_diff_cement_exact_count_snapshot(tree, norm, added_set))
    findings.extend(
        _check_diff_cement_hardcoded_inventory_tuple(tree, norm, added_set, hand_rolled_lines)
    )
    findings.extend(_check_diff_cement_doc_prose_snapshot(tree, norm, added_set))
    return findings


def scan_diff(repo_root: Path, diff_base: str) -> dict[str, Any]:
    """Scan added lines in ``git diff --unified=0 <diff_base>...HEAD``."""
    repo_root = repo_root.resolve()
    try:
        proc = subprocess.run(
            ["git", "diff", "--unified=0", f"{diff_base}...HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "diff_base": diff_base,
            "skipped": True,
            "warning": f"git diff unavailable: {exc}",
            "findings": [],
        }

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        msg = detail[0] if detail else f"git diff exited {proc.returncode}"
        return {
            "diff_base": diff_base,
            "skipped": True,
            "warning": f"git diff skipped for ref '{diff_base}': {msg}",
            "findings": [],
        }

    added_by_file = _parse_unified_diff_added_lines(proc.stdout)
    findings: list[dict[str, Any]] = []
    for rel_path, added_lines in sorted(added_by_file.items()):
        if not added_lines:
            continue
        exempt_lines = _autogen_block_line_numbers(repo_root, rel_path)
        findings.extend(
            _check_diff_ssot_shadows(rel_path, added_lines, exempt_lines=exempt_lines)
        )
        hr_findings, hr_lines = _check_diff_hand_rolled_file_lists(repo_root, rel_path, added_lines)
        findings.extend(hr_findings)
        findings.extend(_check_diff_cement_rules(repo_root, rel_path, added_lines, hr_lines))

    findings.sort(key=lambda item: (item["file"], item["line"], item["rule"]))
    return {
        "diff_base": diff_base,
        "skipped": False,
        "scanned_diff_files": len(added_by_file),
        "findings": findings,
    }


def _prod_rule_flags(source: str) -> tuple[bool, bool, bool]:
    """Return lossless (check_sys_modules, check_ablation, check_safety_metric) flags."""
    has_escape = "\\" in source and bool(_STRING_ESCAPE_RE.search(source))
    check_sys = ("spec_from_file_location" in source) and ("modules" in source)
    check_ablat = has_escape or (
        ("ablat" in source.lower()) and ("passed" in source) and ("score" in source)
    )
    check_safety = has_escape or (
        ("focus_theft_events" in source) or ("token_savings_pct" in source)
    )
    return check_sys, check_ablat, check_safety


def scan_source(source: str, rel_path: str = "<memory>") -> list[dict[str, Any]]:
    """Scan Python source text and return a list of finding dictionaries."""
    check_sys, check_ablat, check_safety = _prod_rule_flags(source)
    tree = ast.parse(source, filename=rel_path)
    if not (check_sys or check_ablat or check_safety):
        return []
    findings: list[dict[str, Any]] = []

    if check_sys:
        findings.extend(_check_sys_modules_clobber(tree, rel_path))
    if check_sys or check_ablat:
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if check_sys:
                    findings.extend(_check_sys_modules_clobber(node, rel_path))
                if check_ablat:
                    findings.extend(_check_hardcoded_ablation_stub(node, rel_path))
    if check_safety:
        findings.extend(_check_hardcoded_zero_safety_metric(tree, rel_path))

    findings.sort(key=lambda item: (item["file"], item["line"], item["rule"]))
    return findings


def _is_skipped_worktree_path(rel_path: str | Path) -> bool:
    """Return True if path lives inside a skipped worktree/build/dist directory."""
    parts = Path(rel_path).parts if isinstance(rel_path, Path) else Path(rel_path.replace("\\", "/")).parts
    if any(part in {"worktrees", ".worktrees", "build", "dist"} for part in parts):
        return True
    return any(parts[i : i + 2] == (".ops", "worktrees") for i in range(len(parts) - 1))


def _resolve_git_changed_files(repo_root: Path, base_ref: str = "origin/main") -> list[str]:
    """Return sorted deduplicated ``.py`` paths changed vs ``base_ref``, staged, or untracked.

    Note: ``git diff --name-only --diff-filter=ACMR <base_ref>`` compares the
    working tree against ``<base_ref>``, covering committed, staged, and
    unstaged tracked changes in a single subprocess. Running it in parallel with
    ``git ls-files --others --exclude-standard`` avoids sequential git spawns.
    """
    commands = (
        ["git", "diff", "--name-only", "--diff-filter=ACMR", base_ref],
        ["git", "ls-files", "--others", "--exclude-standard"],
    )

    results: list[list[str]] = [[] for _ in commands]

    def _run_git(idx: int, cmd: list[str]) -> None:
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            return
        if proc.returncode == 0:
            results[idx] = proc.stdout.splitlines()

    threads = [
        threading.Thread(target=_run_git, args=(idx, cmd), daemon=True)
        for idx, cmd in enumerate(commands)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=12)

    found: set[str] = set()
    for lines in results:
        for raw in lines:
            rel = raw.strip().replace("\\", "/")
            if not rel or not rel.endswith(".py"):
                continue
            if _is_skipped_worktree_path(rel):
                continue
            if (repo_root / rel).is_file():
                found.add(rel)
    return sorted(found)


def _normalize_scoped_files(
    repo_root: Path,
    files: Sequence[str],
) -> tuple[list[tuple[str, Path]], list[tuple[str, Path]]]:
    """Normalize explicit file paths under ``repo_root`` and partition into (prod, test)."""
    unique: dict[str, Path] = {}
    for raw in files:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = repo_root / candidate
        try:
            resolved = candidate.resolve()
            rel = resolved.relative_to(repo_root)
        except (OSError, ValueError):
            continue
        if not resolved.is_file() or resolved.suffix.lower() != ".py":
            continue
        rel_path = rel.as_posix()
        if _is_skipped_worktree_path(rel_path):
            continue
        unique[rel_path] = resolved

    prod_entries: list[tuple[str, Path]] = []
    test_entries: list[tuple[str, Path]] = []
    for rel_path in sorted(unique):
        resolved = unique[rel_path]
        if _is_test_path(Path(rel_path)):
            test_entries.append((rel_path, resolved))
        else:
            prod_entries.append((rel_path, resolved))
    return prod_entries, test_entries


def _scanner_signature() -> str:
    """Return a fast digest identifying this scanner script version and Python runtime."""
    script_path = Path(__file__).resolve()
    try:
        raw = script_path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()[:16]
    except OSError:
        digest = "unknown"
    return f"v{_CACHE_SCHEMA_VERSION}:{sys.version_info[0]}.{sys.version_info[1]}:{digest}"


def _cache_file_path(repo_root: Path) -> Path | None:
    """Return cache file path inside ``.ops/cache`` when ``.ops`` already exists."""
    ops_dir = repo_root / ".ops"
    if not ops_dir.is_dir():
        return None
    return repo_root / _CACHE_REL_PATH


def _load_scan_cache(cache_path: Path, signature: str) -> dict[str, list[Any]]:
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    if not isinstance(payload, dict) or payload.get("sig") != signature:
        return {}
    entries = payload.get("entries")
    return entries if isinstance(entries, dict) else {}


def _save_scan_cache(
    cache_path: Path,
    signature: str,
    entries: dict[str, list[Any]],
) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = cache_path.with_suffix(f".tmp.{os.getpid()}")
        payload = {"sig": signature, "entries": entries}
        tmp_path.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        tmp_path.replace(cache_path)
    except OSError:
        return


def _walk_target_entries(repo_root: Path) -> list[tuple[str, Path, int, int]]:
    """Collect ``(rel_posix, path, mtime_ns, size)`` via ``os.scandir`` (zero extra Windows stats)."""
    root_str = str(repo_root)
    prefix_len = len(root_str) + (0 if root_str.endswith(os.sep) else 1)
    entries: list[tuple[str, Path, int, int]] = []

    for subdir in SCAN_DIRS:
        base = repo_root / subdir
        if not base.is_dir():
            continue
        stack = [str(base)]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    children = list(it)
            except OSError:
                continue
            for entry in children:
                name = entry.name
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if name not in _SKIP_DIRS and not name.endswith(".egg-info"):
                            stack.append(entry.path)
                        continue
                    if not name.endswith(".py") or not entry.is_file(follow_symlinks=False):
                        continue
                    rel = entry.path[prefix_len:].replace("\\", "/")
                    lower_name = name.lower()
                    if lower_name.startswith("test_") or lower_name.endswith("_test.py"):
                        continue
                    if _is_skipped_worktree_path(rel):
                        continue
                    parts_lower = rel.lower().split("/")
                    if any(p in {"test", "tests", "__pycache__"} for p in parts_lower):
                        continue
                    st = entry.stat(follow_symlinks=False)
                    entries.append((rel, Path(entry.path), st.st_mtime_ns, st.st_size))
                except OSError:
                    continue
    entries.sort(key=lambda item: item[0])
    return entries


def _walk_test_entries(repo_root: Path) -> list[tuple[str, Path, int, int]]:
    """Collect test ``(rel_posix, path, mtime_ns, size)`` via ``os.scandir``."""
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return []
    root_str = str(repo_root)
    tests_str = str(tests_dir)
    prefix_len = len(root_str) + (0 if root_str.endswith(os.sep) else 1)
    entries: list[tuple[str, Path, int, int]] = []
    stack = [tests_str]

    while stack:
        current = stack.pop()
        is_tests_root = current == tests_str
        try:
            with os.scandir(current) as it:
                children = list(it)
        except OSError:
            continue
        for entry in children:
            name = entry.name
            lower_name = name.lower()
            try:
                if entry.is_dir(follow_symlinks=False):
                    if lower_name != "__pycache__" and not (is_tests_root and lower_name == "fixtures"):
                        stack.append(entry.path)
                    continue
                if not name.endswith(".py") or not entry.is_file(follow_symlinks=False):
                    continue
                if not (lower_name.startswith("test_") or lower_name.endswith("_test.py")):
                    continue
                rel = entry.path[prefix_len:].replace("\\", "/")
                st = entry.stat(follow_symlinks=False)
                entries.append((rel, Path(entry.path), st.st_mtime_ns, st.st_size))
            except OSError:
                continue
    entries.sort(key=lambda item: item[0])
    return entries


def _scan_entries(
    entries: list[tuple[str, Path, int, int]],
    *,
    kind: str,
    scanner: Any,
    cache_in: dict[str, list[Any]],
    cache_out: dict[str, list[Any]],
    use_cache: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Scan ``(rel_path, path, mtime_ns, size)`` entries with optional stat-keyed caching."""
    findings: list[dict[str, Any]] = []
    parse_errors: list[dict[str, Any]] = []
    dirty = False

    for rel_path, path, mtime_ns, size in entries:
        cache_key = f"{kind}:{rel_path}"
        if use_cache:
            if mtime_ns < 0:
                try:
                    st = path.stat()
                    mtime_ns = st.st_mtime_ns
                    size = st.st_size
                except OSError as exc:
                    parse_errors.append({"file": rel_path, "error": str(exc)})
                    dirty = True
                    continue
            cached = cache_in.get(cache_key)
            if (
                isinstance(cached, list)
                and len(cached) == 4
                and cached[0] == mtime_ns
                and cached[1] == size
            ):
                if cached[2]:
                    findings.extend(cached[2])
                if cached[3] is not None:
                    parse_errors.append({"file": rel_path, "error": cached[3]})
                cache_out[cache_key] = cached
                continue

        file_findings: list[dict[str, Any]] = []
        file_error: str | None = None
        try:
            source = path.read_text(encoding="utf-8")
            file_findings = scanner(source, rel_path=rel_path)
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            file_error = str(exc)

        if file_findings:
            findings.extend(file_findings)
        if file_error is not None:
            parse_errors.append({"file": rel_path, "error": file_error})
        if use_cache and mtime_ns >= 0:
            cache_out[cache_key] = [mtime_ns, size, file_findings, file_error]
            dirty = True

    return findings, parse_errors, dirty


def scan_repo(
    repo_root: Path,
    files: Sequence[str] | None = None,
    *,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Scan production dirs and ``tests/`` (cement-test rules) under ``repo_root``.

    When ``files`` is provided (not ``None``), only those explicit ``.py`` paths
    under ``repo_root`` are scanned without walking the repository.
    """
    repo_root = repo_root.resolve()
    scoped = files is not None
    if scoped:
        raw_prod, raw_test = _normalize_scoped_files(repo_root, files)
        prod_entries = [(rel, path, -1, -1) for rel, path in raw_prod]
        test_entries = [(rel, path, -1, -1) for rel, path in raw_test]
    else:
        prod_entries = _walk_target_entries(repo_root)
        test_entries = _walk_test_entries(repo_root)

    cache_path = _cache_file_path(repo_root) if use_cache else None
    active_cache = cache_path is not None
    sig = _scanner_signature() if active_cache else ""
    cache_in = _load_scan_cache(cache_path, sig) if active_cache and cache_path is not None else {}
    cache_out: dict[str, list[Any]] = dict(cache_in) if (scoped and active_cache) else {}

    prod_findings, prod_errors, prod_dirty = _scan_entries(
        prod_entries,
        kind="p",
        scanner=scan_source,
        cache_in=cache_in,
        cache_out=cache_out,
        use_cache=active_cache,
    )
    test_findings, test_errors, test_dirty = _scan_entries(
        test_entries,
        kind="t",
        scanner=scan_test_source,
        cache_in=cache_in,
        cache_out=cache_out,
        use_cache=active_cache,
    )

    if active_cache and cache_path is not None and (prod_dirty or test_dirty or len(cache_out) != len(cache_in)):
        _save_scan_cache(cache_path, sig, cache_out)

    findings = prod_findings + test_findings
    parse_errors = prod_errors + test_errors

    return {
        "repo_root": str(repo_root),
        "scoped": scoped,
        "scanned_files": len(prod_entries),
        "scanned_test_files": len(test_entries),
        "findings": findings,
        "finding_count": len(findings),
        "parse_errors": parse_errors,
    }


def _format_text(report: dict[str, Any]) -> str:
    findings = report["findings"]
    parse_errors = report["parse_errors"]
    test_count = report.get("scanned_test_files", 0)
    if not findings and not parse_errors:
        lines = [
            f"OK: scanned {report['scanned_files']} files (+{test_count} test files), 0 findings."
        ]
    else:
        lines = [
            (
                f"FAIL: scanned {report['scanned_files']} files (+{test_count} test files), "
                f"{len(findings)} finding(s), {len(parse_errors)} parse error(s):"
            ),
        ]
        for item in findings:
            rem = f" [remediation: {item['remediation']}]" if item.get("remediation") else ""
            lines.append(
                f"  [{item['rule']}] {item['file']}:{item['line']} - {item['message']}{rem}"
            )
        for err in parse_errors:
            lines.append(f"  [parse_error] {err['file']} - {err['error']}")

    if report.get("diff_warning"):
        lines.append(f"DIFF_WARNING: {report['diff_warning']}")

    tdd_report = report.get("tdd_slop_guard")
    if isinstance(tdd_report, dict):
        status = "PASS" if tdd_report.get("passed", False) else "FAIL"
        tdd_findings = tdd_report.get("findings", ())
        tdd_errors = tdd_report.get("parse_errors", ())
        lines.append(
            f"TDD_SLOP_GUARD: {status} ({len(tdd_findings)} finding(s), {len(tdd_errors)} parse error(s))"
        )
        for item in tdd_findings:
            path = item.get("path") or item.get("file") or "<unknown>"
            line_no = item.get("line", 0)
            rule_id = item.get("rule", "TDD_SLOP")
            msg = item.get("message", "")
            lines.append(f"  {path}:{line_no} {rule_id}: {msg}")
        for err in tdd_errors:
            err_path = err.get("path") or err.get("file") or "<unknown>"
            err_msg = err.get("error", "")
            lines.append(f"  {err_path}:0 parse_error: {err_msg}")
    wiring_report = report.get("organ_wiring_gate")
    if isinstance(wiring_report, dict):
        w_status = "PASS" if wiring_report.get("passed", False) else "FAIL"
        w_findings = len(wiring_report.get("findings", ()))
        w_base = wiring_report.get("diff_base", "n/a")
        lines.append(f"ORGAN_WIRING_GATE: {w_status} (base={w_base}, {w_findings} finding(s))")
    return "\n".join(lines)


def _load_organ_wiring_module() -> Any | None:
    """Load sibling scripts/check_organ_wiring.py (python -I / PYTHONPATH='' safe)."""
    mod_name = "_fractalpus_check_organ_wiring"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    gate_path = Path(__file__).resolve().with_name("check_organ_wiring.py")
    if not gate_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(mod_name, gate_path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def _is_git_repo(repo_root: Path) -> bool:
    """Return True if ``repo_root`` or any ancestor contains a ``.git`` entry."""
    cur = repo_root.resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return True
    return False


def _resolve_wiring_diff_base(repo_root: Path, requested_diff_base: str | None) -> str | None:
    """Resolve diff base for Must-Be-Wired gate; returns None when not inside a git repo.

    Falls back to ``HEAD`` only for single-commit root repositories (e.g. Day-1
    downstream repos without ``origin/main`` or ``main``); multi-commit repos
    without a resolvable base remain strictly fail-closed (return ``None``).
    """
    if requested_diff_base and requested_diff_base.strip():
        req = requested_diff_base.strip()
        try:
            proc = subprocess.run(
                ["git", "rev-parse", "--verify", "--quiet", req],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            return req if proc.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            return None
    candidates: list[str] = []
    gh_base = os.environ.get("GITHUB_BASE_REF", "").strip()
    if gh_base:
        candidates.append(f"origin/{gh_base}")
    candidates.extend(("origin/main", "main"))
    for ref in candidates:
        try:
            proc = subprocess.run(
                ["git", "rev-parse", "--verify", "--quiet", ref],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0:
                return ref
        except (OSError, subprocess.SubprocessError):
            return None
    try:
        count_proc = subprocess.run(
            ["git", "rev-list", "--count", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if count_proc.returncode == 0 and count_proc.stdout.strip() == "1":
            return "HEAD"
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="AST static guard for anti-theater stubs, cement tests, and dynamic-import clobbers."
    )
    _gate_cli.add_repo_root_args(parser)
    _gate_cli.add_output_format_args(parser)
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 when any finding or parse error is reported.",
    )
    parser.add_argument(
        "--diff-base",
        default=None,
        help="Optional git ref for diff-scoped SSOT-shadow and hand-rolled-list checks.",
    )
    parser.add_argument(
        "--include-tests",
        action="store_true",
        help="Also run fractalpus.anti_sandbag_auditor.scan_tdd_slop_guard on tests.",
    )
    parser.add_argument(
        "--skip-organ-wiring",
        action="store_true",
        help="Skip embedded Must-Be-Wired gate (used when caller runs check_organ_wiring.py directly).",
    )
    parser.add_argument(
        "--files",
        nargs="*",
        default=None,
        help="Explicit list of file paths to AST-scan instead of walking the repository.",
    )
    parser.add_argument(
        "--changed-only",
        nargs="?",
        const="origin/main",
        default=None,
        metavar="BASE_REF",
        help="Fast path: scan only .py files changed vs BASE_REF (defaults to origin/main), staged, or untracked.",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Disable the stat-keyed .ops/cache/anti_theater_guard_cache.json scan cache.",
    )
    _gate_cli.add_incremental_diff_args(parser)
    _quality_gate_cli.add_common_gate_args(parser)
    args = parser.parse_args(argv)
    output_format = _gate_cli.resolve_output_format(args)

    repo_path = Path(args.repo_root)
    explicit_files: list[str] | None = None
    if (
        args.files is not None
        or args.changed_files is not None
        or args.git_diff
        or args.changed_only is not None
    ):
        combined: list[str] = []
        if args.files:
            combined.extend(args.files)
        if args.changed_files:
            combined.extend(args.changed_files)
        if args.git_diff or args.changed_only is not None:
            git_base = (
                args.changed_only
                if args.changed_only is not None
                else (args.base or args.diff_base or "origin/main")
            )
            combined.extend(_resolve_git_changed_files(repo_path, base_ref=git_base))
        explicit_files = combined

    tdd_report: dict[str, Any] | None = None
    if args.include_tests:
        try:
            from fractalpus.anti_sandbag_auditor import scan_tdd_slop_guard
        except ImportError as exc:
            print(
                f"ERROR: --include-tests requires fractalpus.anti_sandbag_auditor "
                f"({exc}).",
                file=sys.stderr,
            )
            return 2
        tdd_report = scan_tdd_slop_guard(
            repo_path,
            target_paths=explicit_files,
            strict=args.strict,
        )
        if isinstance(tdd_report, dict) and isinstance(tdd_report.get("findings"), list):
            kept_findings = [
                f for f in tdd_report["findings"]
                if not _is_sha_hex_digest_length_exemption(f)
            ]
            if len(kept_findings) != len(tdd_report["findings"]):
                tdd_report = dict(tdd_report)
                tdd_report["findings"] = kept_findings
                tdd_report["finding_count"] = len(kept_findings)
                tdd_report["passed"] = not kept_findings and not tdd_report.get("parse_errors")
                if tdd_report["passed"] and tdd_report.get("exit_code") == 1:
                    tdd_report["exit_code"] = 0

    report = scan_repo(repo_path, files=explicit_files, use_cache=not args.no_cache)
    if args.diff_base:
        diff_report = scan_diff(repo_path, args.diff_base)
        report["diff_base"] = args.diff_base
        if diff_report.get("warning"):
            report["diff_warning"] = diff_report["warning"]
        if diff_report.get("findings"):
            report["findings"].extend(diff_report["findings"])
            report["finding_count"] = len(report["findings"])
    if tdd_report is not None:
        report["tdd_slop_guard"] = tdd_report

    incremental_only = (
        args.changed_files is not None
        or args.git_diff
        or args.changed_only is not None
    ) and not args.diff_base
    wiring_report: dict[str, Any] | None = None
    if (args.strict or args.diff_base) and not args.skip_organ_wiring and not incremental_only:
        must_enforce_wiring = bool(args.diff_base) or _is_git_repo(repo_path)
        if must_enforce_wiring:
            wiring_base = _resolve_wiring_diff_base(repo_path, args.diff_base)
            wiring_mod = _load_organ_wiring_module()
            if wiring_mod is None:
                finding = {
                    "rule": "organ_wiring_gate_unavailable",
                    "file": "scripts/check_organ_wiring.py",
                    "line": 1,
                    "message": "Fail-closed: scripts/check_organ_wiring.py could not be loaded under --strict.",
                }
                wiring_report = {"diff_base": wiring_base, "passed": False, "findings": [finding]}
                report["organ_wiring_gate"] = wiring_report
                report["findings"].append(finding)
                report["finding_count"] = len(report["findings"])
            elif wiring_base is None:
                finding = {
                    "rule": "organ_wiring_diff_base_unavailable",
                    "file": "",
                    "line": 0,
                    "message": "Fail-closed: unable to resolve git diff base for Must-Be-Wired gate inside git repository.",
                }
                wiring_report = {"diff_base": None, "passed": False, "findings": [finding]}
                report["organ_wiring_gate"] = wiring_report
                report["findings"].append(finding)
                report["finding_count"] = len(report["findings"])
            else:
                wiring_report = wiring_mod.audit_organ_wiring(
                    repo_path,
                    diff_base=wiring_base,
                    emit_ledger=True,
                )
                report["organ_wiring_gate"] = {
                    "diff_base": wiring_base,
                    "passed": wiring_report["passed"],
                    "counts": wiring_report["counts"],
                    "findings": wiring_report["findings"],
                }
                if wiring_report.get("findings"):
                    report["findings"].extend(wiring_report["findings"])
                    report["finding_count"] = len(report["findings"])
                if wiring_report.get("parse_errors"):
                    report["parse_errors"].extend(wiring_report["parse_errors"])

    if output_format == "json":
        print(json.dumps(report, indent=2))
    else:
        print(_format_text(report))

    if tdd_report is not None and tdd_report.get("exit_code") == 2:
        return 2
    if args.strict and (
        report["findings"]
        or report["parse_errors"]
        or (tdd_report is not None and not tdd_report.get("passed", False))
        or (wiring_report is not None and not wiring_report.get("passed", False))
    ):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
