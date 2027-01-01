"""Polyglot symbol-level AST conflict cone predictor (Issue #2079).

Pure Python 3.10+ stdlib analyzer that extracts per-file exported symbols and
import/usage graphs across Python, TypeScript/JavaScript, Rust, and Go, then
computes transitive reverse-dependency conflict cones across parallel swarm
lanes to catch hidden semantic collisions even when file globs are disjoint.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import subprocess
import sys
import threading
import time
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Any

from fractalpus.architect._source_paths import _path_within_root
from fractalpus.architect.contention_radar import (
    EXT_TO_LANG,
    MAX_FILE_BYTES,
    SCHEMA_VERSION,
    SKIP_DIRS,
    TEST_DIRS,
    TEST_FILE_PATTERNS,
)
from fractalpus.native_cutover.blood_s0_fastpath import (
    CANONICAL_SKIP_DIRS,
    is_canonical_skip_dir,
    load_ops_cache_json,
    save_ops_cache_json,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

# Defensive merge so GDScript/TSCN/Blood work even if contention_radar.py lags.
_EFFECTIVE_EXT_TO_LANG: dict[str, str] = {
    **EXT_TO_LANG,
    ".gd": "gdscript",
    ".tscn": "gdscript",
    ".blood": "blood",
}
_EFFECTIVE_SKIP_DIRS: set[str] = set(SKIP_DIRS) | set(CANONICAL_SKIP_DIRS)

_GRAPH_CACHE_LOCK = threading.Lock()
_GRAPH_MEM_CACHE: dict[str, tuple[str, dict[str, Any]]] = {}
_GRAPH_CACHE_FILENAME = "ast_conflict_cones_graph_cache.json"

# ---------------------------------------------------------------------------
# Linear regexes for polyglot extraction (no catastrophic backtracking)
# ---------------------------------------------------------------------------

_PY_FALLBACK_DEF_RE = re.compile(
    r"^(?:(async\s+def)|def|class)\s+([A-Za-z_][A-Za-z0-9_]*)\b"
)
_PY_FALLBACK_FROM_RE = re.compile(
    r"^from\s+(\.*[A-Za-z0-9_.]*)\s+import\s+(.+)$"
)
_PY_FALLBACK_IMPORT_RE = re.compile(r"^import\s+([A-Za-z0-9_.,\s]+)$")
_PY_FAST_FROM_RE = re.compile(
    r"^[ \t]*from[ \t]+(\.*[A-Za-z0-9_.]*)[ \t]+import[ \t]+(\([^)]*\)|[^\r\n#]+)",
    re.MULTILINE,
)
_PY_FAST_IMPORT_RE = re.compile(
    r"^[ \t]*import[ \t]+([A-Za-z0-9_., \t]+)",
    re.MULTILINE,
)
_PY_INDENTED_IMPORT_RE = re.compile(
    r"^[ \t]+(?:from[ \t]+\S+[ \t]+import|import[ \t]+)",
    re.MULTILINE,
)

_TS_EXPORT_DECL_RE = re.compile(
    r"^export\s+(?:default\s+)?(?:async\s+)?"
    r"(function\*?|class|interface|type|enum|const|let|var)\s+"
    r"([A-Za-z_$][A-Za-z0-9_$]*)\b"
)
_TS_EXPORT_NAMED_RE = re.compile(r"^export\s+\{([^}]+)\}")
_TS_EXPORT_DEFAULT_IDENT_RE = re.compile(
    r"^export\s+default\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*;?$"
)
_TS_IMPORT_FROM_RE = re.compile(
    r"""^\s*import\s+(?:type\s+)?(.+?)\s+from\s+['"]([^'"]+)['"]"""
)
_TS_IMPORT_SIDE_RE = re.compile(r"""^\s*import\s+['"]([^'"]+)['"]""")
_TS_REQUIRE_RE = re.compile(
    r"""(?:(?:const|let|var)\s+(\{[^}]+\}|[A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*)?require\(\s*['"]([^'"]+)['"]\s*\)"""
)

_RS_PUB_DEF_RE = re.compile(
    r"^pub(?:\([^)]*\))?\s+(?:async\s+|unsafe\s+|const\s+)*"
    r"(fn|struct|enum|trait|type|const|mod)\s+([A-Za-z_][A-Za-z0-9_]*)\b"
)
_RS_USE_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?use\s+([^;]+);")
_RS_MOD_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_][A-Za-z0-9_]*)\s*;")

_GO_PKG_RE = re.compile(r"^package\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GO_FUNC_RE = re.compile(
    r"^func\s+(?:\([^)]*\)\s*)?([A-Z][A-Za-z0-9_]*)\s*\(([^)]*)\)"
)
_GO_TYPE_RE = re.compile(r"^type\s+([A-Z][A-Za-z0-9_]*)\s+([A-Za-z_][A-Za-z0-9_]*)?")
_GO_CONST_VAR_RE = re.compile(r"^(const|var)\s+([A-Z][A-Za-z0-9_]*)\b")
_GO_SINGLE_IMPORT_RE = re.compile(
    r'^import\s+(?:([A-Za-z_.][A-Za-z0-9_]*)\s+)?"([^"]+)"'
)
_GO_BLOCK_ITEM_RE = re.compile(
    r'^\s*(?:([A-Za-z_.][A-Za-z0-9_]*)\s+)?"([^"]+)"'
)

_IDENT_RE = re.compile(r"\b([A-Za-z_$][A-Za-z0-9_$]*)\b")
_QUALIFIED_RE = re.compile(r"\b([A-Za-z_$][A-Za-z0-9_$]*)\.([A-Za-z_$][A-Za-z0-9_$]*)\b")

# GDScript (.gd) & Godot scene (.tscn) linear regexes
_GD_CLASS_NAME_RE = re.compile(r"^\s*class_name\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GD_EXTENDS_PATH_RE = re.compile(r"""^\s*extends\s+["'](res://[^"']+)["']""")
_GD_EXTENDS_CLASS_RE = re.compile(r"^\s*extends\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GD_FUNC_RE = re.compile(r"^(static\s+)?func\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*)\)")
_GD_SIGNAL_RE = re.compile(r"^signal\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GD_ENUM_RE = re.compile(r"^enum\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GD_CONST_RE = re.compile(r"^const\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GD_INNER_CLASS_RE = re.compile(r"^class\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_GD_PRELOAD_RE = re.compile(r"""\b(preload|load)\(\s*["'](res://[^"']+)["']\s*\)""")
_GD_TYPE_REF_RE = re.compile(r"(?::|->|\bis|\bas)\s+([A-Z][A-Za-z0-9_]*)\b")
_GD_NEW_CALL_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*)\.new\s*\(")

_TSCN_EXT_RES_RE = re.compile(r"^\[ext_resource\s+([^\]]+)\]")
_TSCN_NODE_RE = re.compile(r"^\[node\s+([^\]]+)\]")
_TSCN_ATTR_PATH_RE = re.compile(r"""\bpath\s*=\s*["'](res://[^"']+)["']""")
_TSCN_ATTR_ID_RE = re.compile(r"""\bid\s*=\s*["']?([^"'\s\]]+)["']?""")
_TSCN_ATTR_NAME_RE = re.compile(r"""\bname\s*=\s*["']([^"']+)["']""")
_TSCN_SCRIPT_EXT_REF_RE = re.compile(
    r"""\bscript\s*=\s*ExtResource\(\s*["']?([^"'\s)]+)["']?\s*\)"""
)

# Blood (.blood, package.blood) linear regexes
_BLOOD_DECL_RE = re.compile(
    r"^\s*(?:(pub|priv)(?:\([^)]*\))?\s+)?(?:shareable\s+)?(?:async\s+)?"
    r"(service|effect|handler|layer|struct|enum|trait|type|mod|const|namespace|fn)\s+"
    r"([A-Za-z_][A-Za-z0-9_.]*)\b"
)
_BLOOD_USE_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?use\s+([^;\r\n]+)")
_BLOOD_IMPORT_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?import\s+([^;\r\n]+)")
_BLOOD_MOD_DECL_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:;|$)"
)
_BLOOD_NEEDS_BLOCK_RE = re.compile(r"\bneeds\s*\{([^}]*)\}")
_BLOOD_NEEDS_SINGLE_RE = re.compile(r"\bneeds\s+([A-Za-z_][A-Za-z0-9_.:]*)")
_BLOOD_DOTTED_REF_RE = re.compile(
    r"\b([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+)\.([A-Za-z_][A-Za-z0-9_]*)\b"
)
_BLOOD_PKG_NAME_RE = re.compile(r"""^\s*name\s*:\s*["']([^"']+)["']""")
_BLOOD_PKG_ENTRY_RE = re.compile(r"""^\s*entry\s*:\s*["']([^"']+)["']""")
_BLOOD_PKG_FIELD_RE = re.compile(r"^\s*(modules|deps|dependencies)\s*:\s*(.*)$")
_BLOOD_QUOTED_RE = re.compile(r"""["']([^"']+)["']""")

_TS_EXTENSIONS: tuple[str, ...] = (
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
)


def _is_test_file(filename: str) -> bool:
    lower = filename.lower()
    return any(fnmatch.fnmatch(lower, pat) for pat in TEST_FILE_PATTERNS)


def _walk_source_files_with_stats(
    root: Path,
    exclude_tests: bool,
) -> tuple[list[tuple[str, Path, str]], dict[str, tuple[int, int]]]:
    """Return sorted ``(posix_rel_path, abs_path, language)`` list and cached ``(mtime_ns, size)`` stats.

    Uses ``os.scandir`` to avoid per-file NTFS ``Path.resolve()`` overhead on non-symlink
    entries while preserving strict symlink containment via ``_path_within_root``.
    """
    results: list[tuple[str, Path, str]] = []
    stats: dict[str, tuple[int, int]] = {}
    root_str = str(root)
    stack: list[tuple[str, str]] = [(root_str, "")]
    skip_dirs = _EFFECTIVE_SKIP_DIRS
    ext_map = _EFFECTIVE_EXT_TO_LANG
    while stack:
        dirpath, rel_dir = stack.pop()
        try:
            with os.scandir(dirpath) as it:
                for entry in it:
                    name = entry.name
                    if entry.is_symlink():
                        abs_p = Path(entry.path)
                        if not _path_within_root(root, abs_p):
                            continue
                        try:
                            is_dir = entry.is_dir(follow_symlinks=True)
                        except OSError:
                            continue
                        if is_dir:
                            if (
                                name in skip_dirs
                                or is_canonical_skip_dir(name)
                                or (exclude_tests and name in TEST_DIRS)
                            ):
                                continue
                            sub_rel = f"{rel_dir}/{name}" if rel_dir else name
                            stack.append((entry.path, sub_rel))
                        else:
                            if exclude_tests and _is_test_file(name):
                                continue
                            dot = name.rfind(".")
                            if dot < 0:
                                continue
                            lang = ext_map.get(name[dot:].lower())
                            if lang is None:
                                continue
                            sub_rel = f"{rel_dir}/{name}" if rel_dir else name
                            results.append((sub_rel, abs_p, lang))
                            try:
                                st = entry.stat(follow_symlinks=True)
                                stats[sub_rel] = (st.st_mtime_ns, st.st_size)
                            except OSError:
                                stats[sub_rel] = (-1, -1)
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if (
                            name in skip_dirs
                            or is_canonical_skip_dir(name)
                            or (exclude_tests and name in TEST_DIRS)
                        ):
                            continue
                        sub_rel = f"{rel_dir}/{name}" if rel_dir else name
                        stack.append((entry.path, sub_rel))
                    elif entry.is_file(follow_symlinks=False):
                        if exclude_tests and _is_test_file(name):
                            continue
                        dot = name.rfind(".")
                        if dot < 0:
                            continue
                        lang = ext_map.get(name[dot:].lower())
                        if lang is None:
                            continue
                        sub_rel = f"{rel_dir}/{name}" if rel_dir else name
                        abs_p = Path(entry.path)
                        results.append((sub_rel, abs_p, lang))
                        try:
                            st = entry.stat(follow_symlinks=False)
                            stats[sub_rel] = (st.st_mtime_ns, st.st_size)
                        except OSError:
                            stats[sub_rel] = (-1, -1)
        except OSError:
            continue
    results.sort(key=lambda item: item[0])
    return results, stats


def _walk_source_files(root: Path, exclude_tests: bool) -> list[tuple[str, Path, str]]:
    """Return sorted list of (posix_rel_path, abs_path, language)."""
    results, _ = _walk_source_files_with_stats(root, exclude_tests=exclude_tests)
    return results


def _read_bounded_text(path: Path) -> str:
    try:
        with open(path, "rb") as fh:
            raw = fh.read(MAX_FILE_BYTES)
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return ""


# ---------------------------------------------------------------------------
# Module/file resolution indices
# ---------------------------------------------------------------------------


def _build_python_module_index(file_set: set[str]) -> dict[str, str]:
    """Map dotted Python module names to repo-relative POSIX file paths."""
    index: dict[str, str] = {}
    for rel in file_set:
        if not rel.endswith(".py"):
            continue
        if rel.endswith("/__init__.py"):
            mod = rel[: -len("/__init__.py")].replace("/", ".")
            if mod:
                index[mod] = rel
        elif rel == "__init__.py":
            continue
        else:
            mod = rel[:-3].replace("/", ".")
            index[mod] = rel
    return index


def _resolve_python_module(
    importing_file: str,
    module: str | None,
    level: int,
    py_index: dict[str, str],
) -> str | None:
    """Resolve an absolute or relative Python import to a repo-relative file."""
    if level > 0:
        parts = importing_file.split("/")
        # Package directory parts of importing_file
        pkg_parts = parts[:-1]
        up = level - 1
        if up > len(pkg_parts):
            return None
        base_parts = pkg_parts[: len(pkg_parts) - up] if up > 0 else pkg_parts
        if module:
            full_mod = ".".join(base_parts + module.split("."))
        else:
            full_mod = ".".join(base_parts)
        return py_index.get(full_mod)
    if not module:
        return None
    if module in py_index:
        return py_index[module]
    return None


def _resolve_ts_import(
    importing_file: str,
    specifier: str,
    file_set: set[str],
) -> str | None:
    """Resolve a relative TS/JS import specifier to a repo-relative file."""
    if not specifier.startswith("."):
        return None
    base_dir = posixpath.dirname(importing_file)
    joined = posixpath.normpath(posixpath.join(base_dir, specifier))
    if joined in file_set:
        return joined
    for ext in _TS_EXTENSIONS:
        cand = joined + ext
        if cand in file_set:
            return cand
    for ext in _TS_EXTENSIONS:
        cand = posixpath.join(joined, "index" + ext)
        if cand in file_set:
            return cand
    return None


def _resolve_rust_path(
    importing_file: str,
    segments: list[str],
    file_set: set[str],
) -> str | None:
    """Resolve Rust crate::/super::/self:: or mod path segments to a repo file."""
    if not segments:
        return None
    base_dir = posixpath.dirname(importing_file)

    def _try_candidates(prefix_parts: list[str], mod_parts: list[str]) -> str | None:
        # Try longest module prefix first (last segment may be a symbol)
        for length in range(len(mod_parts), 0, -1):
            sub = prefix_parts + mod_parts[:length]
            rel_rs = "/".join(sub) + ".rs"
            if rel_rs in file_set:
                return rel_rs
            rel_mod = "/".join(sub) + "/mod.rs"
            if rel_mod in file_set:
                return rel_mod
        return None

    head = segments[0]
    rest = segments[1:]
    if head == "crate":
        # Try src/<rest> and <rest>
        src_dir = "src"
        if importing_file.startswith("src/"):
            res = _try_candidates([src_dir], rest)
            if res:
                return res
        # Find nearest ancestor containing src/
        parts = base_dir.split("/") if base_dir else []
        for idx in range(len(parts), -1, -1):
            prefix = parts[:idx] + ["src"] if idx > 0 else ["src"]
            res = _try_candidates(prefix, rest)
            if res:
                return res
        return _try_candidates([], rest)
    if head == "self":
        prefix = base_dir.split("/") if base_dir else []
        return _try_candidates(prefix, rest)
    if head == "super":
        prefix = base_dir.split("/")[:-1] if base_dir else []
        return _try_candidates(prefix, rest)
    # Bare `mod foo;`
    prefix = base_dir.split("/") if base_dir else []
    return _try_candidates(prefix, segments)


def _build_go_dir_index(file_set: set[str]) -> dict[str, list[str]]:
    """Map repo-relative POSIX directory paths to sorted lists of .go files."""
    dirs: dict[str, list[str]] = defaultdict(list)
    for rel in sorted(file_set):
        if rel.endswith(".go"):
            d = posixpath.dirname(rel)
            dirs[d].append(rel)
    return dict(dirs)


def _resolve_go_import_dir(
    importing_file: str,
    import_path: str,
    go_dirs: dict[str, list[str]],
) -> list[str]:
    """Resolve a Go import path to repo .go files in the matching directory."""
    if import_path.startswith("."):
        base_dir = posixpath.dirname(importing_file)
        joined = posixpath.normpath(posixpath.join(base_dir, import_path))
        return go_dirs.get(joined, [])
    if import_path in go_dirs:
        return go_dirs[import_path]
    # Match suffix against repo directories (e.g. github.com/org/repo/pkg/foo -> pkg/foo)
    best_match: list[str] = []
    best_len = 0
    for d, files in go_dirs.items():
        if not d:
            continue
        if import_path == d or import_path.endswith("/" + d):
            if len(d) > best_len:
                best_len = len(d)
                best_match = files
    return best_match


# ---------------------------------------------------------------------------
# Per-language extractors
# ---------------------------------------------------------------------------


def _iter_python_import_nodes(
    stmts: list[ast.stmt],
    *,
    descend_defs: bool,
) -> list[ast.Import | ast.ImportFrom]:
    """Collect Import/ImportFrom nodes by walking only statement containers (never expressions)."""
    found: list[ast.Import | ast.ImportFrom] = []
    stack: list[list[ast.stmt]] = [stmts]
    while stack:
        body = stack.pop()
        for node in body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                found.append(node)
            elif isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While)):
                if node.orelse:
                    stack.append(node.orelse)
                if node.body:
                    stack.append(node.body)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                if node.body:
                    stack.append(node.body)
            elif isinstance(node, ast.Try) or (
                hasattr(ast, "TryStar") and isinstance(node, ast.TryStar)
            ):
                if node.finalbody:
                    stack.append(node.finalbody)
                if node.orelse:
                    stack.append(node.orelse)
                for handler in node.handlers:
                    if handler.body:
                        stack.append(handler.body)
                if node.body:
                    stack.append(node.body)
            elif hasattr(ast, "Match") and isinstance(node, ast.Match):
                for case in node.cases:
                    if case.body:
                        stack.append(case.body)
            elif descend_defs and isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                if node.body:
                    stack.append(node.body)
    return found


def _extract_python_imports_fast(
    rel: str,
    text: str,
    py_index: dict[str, str],
) -> dict[str, Any]:
    """Fast Stage-1 linear import extractor for Python files (no ast.parse)."""
    imports: list[dict[str, Any]] = []
    if "import" not in text:
        return {
            "language": "python",
            "symbols": [],
            "exports": [],
            "imports": imports,
            "referenced_symbols": [],
        }

    lines = text.splitlines()
    n_lines = len(lines)
    i = 0
    while i < n_lines:
        line = lines[i]
        i += 1
        if "import" not in line:
            continue
        stripped = line.lstrip(" \t")
        if stripped.startswith("from ") or stripped.startswith("from\t"):
            # Handle parenthesized multi-line `from x import (\n ... \n)`
            stmt = stripped
            if "(" in stmt and ")" not in stmt:
                parts = [stmt]
                while i < n_lines:
                    nxt = lines[i]
                    i += 1
                    parts.append(nxt)
                    if ")" in nxt:
                        break
                stmt = "\n".join(parts)
            m_from = _PY_FAST_FROM_RE.match(stmt)
            if not m_from:
                continue
            raw_mod = m_from.group(1)
            level = len(raw_mod) - len(raw_mod.lstrip("."))
            mod = raw_mod.lstrip(".") or None
            base_target = _resolve_python_module(rel, mod, level, py_index)
            raw_clause = m_from.group(2).strip()
            if raw_clause.startswith("(") and raw_clause.endswith(")"):
                raw_clause = raw_clause[1:-1]
            imported_syms: list[str] = []
            for item in raw_clause.split(","):
                part = item.split("#", 1)[0].strip()
                if not part:
                    continue
                orig = part.split(" as ", 1)[0].strip()
                if not orig:
                    continue
                if orig == "*":
                    if base_target and base_target != rel:
                        imports.append(
                            {
                                "target_file": base_target,
                                "raw_module": mod or ".",
                                "symbols": ["*"],
                                "alias": "",
                                "import_type": "wildcard_import",
                            }
                        )
                    continue
                sub_mod = f"{mod}.{orig}" if mod else orig
                sub_target = _resolve_python_module(rel, sub_mod, level, py_index)
                if sub_target and sub_target != rel and sub_target != base_target:
                    imports.append(
                        {
                            "target_file": sub_target,
                            "raw_module": sub_mod,
                            "symbols": [],
                            "alias": orig,
                            "import_type": "submodule_import",
                        }
                    )
                elif base_target and base_target != rel:
                    imported_syms.append(orig)
            if base_target and base_target != rel and imported_syms:
                imports.append(
                    {
                        "target_file": base_target,
                        "raw_module": mod or ".",
                        "symbols": sorted(set(imported_syms)),
                        "alias": "",
                        "import_type": "symbol_import",
                    }
                )
        elif stripped.startswith("import ") or stripped.startswith("import\t"):
            m_imp = _PY_FAST_IMPORT_RE.match(stripped)
            if not m_imp:
                continue
            for item in m_imp.group(1).split(","):
                part = item.strip()
                if not part:
                    continue
                mod = part.split(" as ", 1)[0].strip()
                target = _resolve_python_module(rel, mod, 0, py_index)
                if target and target != rel:
                    imports.append(
                        {
                            "target_file": target,
                            "raw_module": mod,
                            "symbols": [],
                            "alias": mod.split(".")[0],
                            "import_type": "module_import",
                        }
                    )

    return {
        "language": "python",
        "symbols": [],
        "exports": [],
        "imports": imports,
        "referenced_symbols": [],
    }


def _extract_python_file(
    rel: str,
    text: str,
    py_index: dict[str, str],
) -> dict[str, Any]:
    symbols: list[dict[str, Any]] = []
    exports: list[str] = []
    imports: list[dict[str, Any]] = []
    referenced: set[str] = set()

    try:
        tree = ast.parse(text, filename=rel)
    except SyntaxError:
        return _extract_python_fallback(rel, text, py_index)

    all_exports: list[str] = []
    # Map local alias -> (target_file, original_symbol)
    local_sym_map: dict[str, tuple[str, str]] = {}
    local_mod_map: dict[str, str] = {}

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = [a.arg for a in node.args.args]
            symbols.append(
                {
                    "name": node.name,
                    "kind": "async_function"
                    if isinstance(node, ast.AsyncFunctionDef)
                    else "function",
                    "line": node.lineno,
                    "signature": f"({', '.join(args)})",
                }
            )
            if not node.name.startswith("_"):
                exports.append(node.name)
        elif isinstance(node, ast.ClassDef):
            bases = [
                ast.unparse(b) if hasattr(ast, "unparse") else ""
                for b in node.bases
            ]
            symbols.append(
                {
                    "name": node.name,
                    "kind": "class",
                    "line": node.lineno,
                    "signature": f"({', '.join(b for b in bases if b)})",
                }
            )
            if not node.name.startswith("_"):
                exports.append(node.name)
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    if tgt.id == "__all__" and isinstance(
                        node.value, (ast.List, ast.Tuple, ast.Set)
                    ):
                        for elt in node.value.elts:
                            if isinstance(elt, ast.Constant) and isinstance(
                                elt.value, str
                            ):
                                all_exports.append(elt.value)
                    elif not tgt.id.startswith("_"):
                        kind = "const" if tgt.id.isupper() else "var"
                        symbols.append(
                            {
                                "name": tgt.id,
                                "kind": kind,
                                "line": node.lineno,
                                "signature": "",
                            }
                        )
                        exports.append(tgt.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            name = node.target.id
            if not name.startswith("_"):
                kind = "const" if name.isupper() else "var"
                symbols.append(
                    {
                        "name": name,
                        "kind": kind,
                        "line": node.lineno,
                        "signature": "",
                    }
                )
                exports.append(name)

    # Collect imports from statement blocks only (avoids full-tree ast.walk)
    descend_defs = bool(_PY_INDENTED_IMPORT_RE.search(text))
    for node in _iter_python_import_nodes(tree.body, descend_defs=descend_defs):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod_name = alias.name
                as_name = alias.asname or mod_name.split(".")[0]
                target = _resolve_python_module(rel, mod_name, 0, py_index)
                if target and target != rel:
                    local_mod_map[as_name] = target
                    imports.append(
                        {
                            "target_file": target,
                            "raw_module": mod_name,
                            "symbols": [],
                            "alias": as_name,
                            "import_type": "module_import",
                        }
                    )
        elif isinstance(node, ast.ImportFrom):
            mod_name = node.module
            level = node.level or 0
            base_target = _resolve_python_module(rel, mod_name, level, py_index)
            imported_syms: list[str] = []
            for alias in node.names:
                orig = alias.name
                as_name = alias.asname or orig
                if orig == "*":
                    if base_target and base_target != rel:
                        imports.append(
                            {
                                "target_file": base_target,
                                "raw_module": mod_name or ".",
                                "symbols": ["*"],
                                "alias": "",
                                "import_type": "wildcard_import",
                            }
                        )
                    continue
                sub_mod = f"{mod_name}.{orig}" if mod_name else orig
                sub_target = _resolve_python_module(rel, sub_mod, level, py_index)
                if sub_target and sub_target != rel and sub_target != base_target:
                    local_mod_map[as_name] = sub_target
                    imports.append(
                        {
                            "target_file": sub_target,
                            "raw_module": sub_mod,
                            "symbols": [],
                            "alias": as_name,
                            "import_type": "submodule_import",
                        }
                    )
                elif base_target and base_target != rel:
                    imported_syms.append(orig)
                    local_sym_map[as_name] = (base_target, orig)
            if base_target and base_target != rel and imported_syms:
                imports.append(
                    {
                        "target_file": base_target,
                        "raw_module": mod_name or ".",
                        "symbols": sorted(set(imported_syms)),
                        "alias": "",
                        "import_type": "symbol_import",
                    }
                )

    # Linear text scan for referenced symbols & module attributes (no ast.walk)
    attr_refs_by_target: dict[str, set[str]] = defaultdict(set)
    if local_sym_map:
        idents = set(_IDENT_RE.findall(text))
        for local_name, (_tgt, orig) in local_sym_map.items():
            if local_name in idents:
                referenced.add(orig)
    if local_mod_map:
        alias_pat = "|".join(re.escape(a) for a in local_mod_map)
        mod_attr_re = re.compile(rf"\b({alias_pat})\.([A-Za-z_][A-Za-z0-9_]*)\b")
        for mod_alias, attr in mod_attr_re.findall(text):
            tgt = local_mod_map[mod_alias]
            attr_refs_by_target[tgt].add(attr)
            referenced.add(attr)

    # Attach attribute references to module imports
    if attr_refs_by_target:
        for imp in imports:
            tgt = imp["target_file"]
            if tgt in attr_refs_by_target and imp["import_type"] in (
                "module_import",
                "submodule_import",
            ):
                merged = sorted(set(imp["symbols"]) | attr_refs_by_target[tgt])
                imp["symbols"] = merged

    final_exports = sorted(set(all_exports) | set(exports))
    return {
        "language": "python",
        "symbols": symbols,
        "exports": final_exports,
        "imports": imports,
        "referenced_symbols": sorted(referenced),
    }


def _extract_python_fallback(
    rel: str,
    text: str,
    py_index: dict[str, str],
) -> dict[str, Any]:
    symbols: list[dict[str, Any]] = []
    exports: list[str] = []
    imports: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        m_def = _PY_FALLBACK_DEF_RE.match(line)
        if m_def:
            name = m_def.group(2)
            kind = "async_function" if m_def.group(1) else ("class" if line.startswith("class ") else "function")
            symbols.append({"name": name, "kind": kind, "line": lineno, "signature": ""})
            if not name.startswith("_"):
                exports.append(name)
            continue
        m_from = _PY_FALLBACK_FROM_RE.match(line.strip())
        if m_from:
            raw_mod = m_from.group(1)
            level = len(raw_mod) - len(raw_mod.lstrip("."))
            mod = raw_mod.lstrip(".") or None
            target = _resolve_python_module(rel, mod, level, py_index)
            if target and target != rel:
                raw_syms = [
                    s.strip().split(" as ")[0].strip()
                    for s in m_from.group(2).split(",")
                    if s.strip()
                ]
                imports.append(
                    {
                        "target_file": target,
                        "raw_module": raw_mod,
                        "symbols": sorted(set(raw_syms)),
                        "alias": "",
                        "import_type": "symbol_import",
                    }
                )
            continue
        m_imp = _PY_FALLBACK_IMPORT_RE.match(line.strip())
        if m_imp:
            for item in m_imp.group(1).split(","):
                mod = item.strip().split(" as ")[0].strip()
                target = _resolve_python_module(rel, mod, 0, py_index)
                if target and target != rel:
                    imports.append(
                        {
                            "target_file": target,
                            "raw_module": mod,
                            "symbols": [],
                            "alias": mod.split(".")[0],
                            "import_type": "module_import",
                        }
                    )
    return {
        "language": "python",
        "symbols": symbols,
        "exports": sorted(set(exports)),
        "imports": imports,
        "referenced_symbols": [],
    }


def _extract_ts_js_file(
    rel: str,
    text: str,
    language: str,
    file_set: set[str],
) -> dict[str, Any]:
    symbols: list[dict[str, Any]] = []
    exports: list[str] = []
    imports: list[dict[str, Any]] = []
    imported_local_to_orig: dict[str, str] = {}
    ns_aliases: dict[str, str] = {}
    non_import_lines: list[str] = []

    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        m_exp = _TS_EXPORT_DECL_RE.match(stripped)
        if m_exp:
            kind = m_exp.group(1).rstrip("*")
            name = m_exp.group(2)
            symbols.append({"name": name, "kind": kind, "line": lineno, "signature": ""})
            exports.append(name)
        else:
            m_named = _TS_EXPORT_NAMED_RE.match(stripped)
            if m_named:
                for item in m_named.group(1).split(","):
                    part = item.strip()
                    if not part:
                        continue
                    name = part.split(" as ")[-1].strip()
                    if name:
                        exports.append(name)
            else:
                m_def = _TS_EXPORT_DEFAULT_IDENT_RE.match(stripped)
                if m_def:
                    exports.append(m_def.group(1))

        m_imp = _TS_IMPORT_FROM_RE.match(line)
        if m_imp:
            clause = m_imp.group(1).strip()
            spec = m_imp.group(2)
            target = _resolve_ts_import(rel, spec, file_set)
            if target and target != rel:
                syms: list[str] = []
                alias = ""
                imp_type = "symbol_import"
                if "* as " in clause:
                    ns = clause.split("* as ", 1)[1].strip().split()[0]
                    alias = ns
                    ns_aliases[ns] = target
                    imp_type = "namespace_import"
                if "{" in clause and "}" in clause:
                    inner = clause[clause.index("{") + 1 : clause.index("}")]
                    for item in inner.split(","):
                        part = item.strip()
                        if not part:
                            continue
                        if " as " in part:
                            orig, local = [p.strip() for p in part.split(" as ", 1)]
                        else:
                            orig = local = part
                        syms.append(orig)
                        imported_local_to_orig[local] = orig
                # Default import before `{` or standalone
                before_brace = clause.split("{", 1)[0].strip().rstrip(",").strip()
                if before_brace and not before_brace.startswith("*"):
                    syms.append(before_brace)
                    imported_local_to_orig[before_brace] = before_brace
                imports.append(
                    {
                        "target_file": target,
                        "raw_module": spec,
                        "symbols": sorted(set(syms)),
                        "alias": alias,
                        "import_type": imp_type,
                    }
                )
            continue

        m_side = _TS_IMPORT_SIDE_RE.match(line)
        if m_side:
            spec = m_side.group(1)
            target = _resolve_ts_import(rel, spec, file_set)
            if target and target != rel:
                imports.append(
                    {
                        "target_file": target,
                        "raw_module": spec,
                        "symbols": [],
                        "alias": "",
                        "import_type": "side_effect_import",
                    }
                )
            continue

        m_req = _TS_REQUIRE_RE.search(line)
        if m_req:
            lhs = (m_req.group(1) or "").strip()
            spec = m_req.group(2)
            target = _resolve_ts_import(rel, spec, file_set)
            if target and target != rel:
                syms = []
                alias = ""
                if lhs.startswith("{") and lhs.endswith("}"):
                    for item in lhs[1:-1].split(","):
                        part = item.strip()
                        if part:
                            orig = part.split(":")[0].strip()
                            local = part.split(":")[-1].strip()
                            syms.append(orig)
                            imported_local_to_orig[local] = orig
                elif lhs:
                    alias = lhs
                    ns_aliases[lhs] = target
                imports.append(
                    {
                        "target_file": target,
                        "raw_module": spec,
                        "symbols": sorted(set(syms)),
                        "alias": alias,
                        "import_type": "require_import",
                    }
                )
            continue

        non_import_lines.append(line)

    body = "\n".join(non_import_lines)
    referenced: set[str] = set()
    if imported_local_to_orig:
        idents = set(_IDENT_RE.findall(body))
        for local, orig in imported_local_to_orig.items():
            if local in idents:
                referenced.add(orig)
    if ns_aliases:
        ns_refs: dict[str, set[str]] = defaultdict(set)
        for qual_ns, attr in _QUALIFIED_RE.findall(body):
            if qual_ns in ns_aliases:
                ns_refs[ns_aliases[qual_ns]].add(attr)
                referenced.add(attr)
        for imp in imports:
            tgt = imp["target_file"]
            if tgt in ns_refs:
                imp["symbols"] = sorted(set(imp["symbols"]) | ns_refs[tgt])

    return {
        "language": language,
        "symbols": symbols,
        "exports": sorted(set(exports)),
        "imports": imports,
        "referenced_symbols": sorted(referenced),
    }


def _extract_rust_file(
    rel: str,
    text: str,
    file_set: set[str],
) -> dict[str, Any]:
    symbols: list[dict[str, Any]] = []
    exports: list[str] = []
    imports: list[dict[str, Any]] = []
    imported_syms: set[str] = set()
    non_import_lines: list[str] = []

    for lineno, line in enumerate(text.splitlines(), start=1):
        if "pub" not in line and "use " not in line and "mod " not in line:
            non_import_lines.append(line)
            continue
        stripped = line.strip()
        m_def = _RS_PUB_DEF_RE.match(stripped)
        if m_def:
            kind, name = m_def.group(1), m_def.group(2)
            symbols.append({"name": name, "kind": kind, "line": lineno, "signature": ""})
            exports.append(name)

        m_use = _RS_USE_RE.match(line)
        if m_use:
            raw = m_use.group(1).strip()
            syms: list[str] = []
            if "{" in raw and "}" in raw:
                prefix_str = raw[: raw.index("{")].rstrip(":")
                inner = raw[raw.index("{") + 1 : raw.index("}")]
                segments = [s.strip() for s in prefix_str.split("::") if s.strip()]
                for item in inner.split(","):
                    part = item.strip()
                    if not part or part == "self":
                        continue
                    sym = part.split(" as ")[0].strip()
                    if sym:
                        syms.append(sym)
                        imported_syms.add(sym)
            else:
                clean = raw.split(" as ")[0].strip()
                segments = [s.strip() for s in clean.split("::") if s.strip()]
                if segments:
                    last = segments[-1]
                    if last != "*":
                        syms.append(last)
                        imported_syms.add(last)
            target = _resolve_rust_path(rel, segments, file_set)
            if target and target != rel:
                imports.append(
                    {
                        "target_file": target,
                        "raw_module": raw,
                        "symbols": sorted(set(syms)),
                        "alias": "",
                        "import_type": "use_import",
                    }
                )
            continue

        m_mod = _RS_MOD_RE.match(line)
        if m_mod:
            mod_name = m_mod.group(1)
            target = _resolve_rust_path(rel, [mod_name], file_set)
            if target and target != rel:
                imports.append(
                    {
                        "target_file": target,
                        "raw_module": mod_name,
                        "symbols": [],
                        "alias": mod_name,
                        "import_type": "mod_decl",
                    }
                )
            continue

        non_import_lines.append(line)

    body = "\n".join(non_import_lines)
    referenced: set[str] = set()
    if imported_syms:
        idents = set(_IDENT_RE.findall(body))
        referenced = imported_syms & idents

    return {
        "language": "rust",
        "symbols": symbols,
        "exports": sorted(set(exports)),
        "imports": imports,
        "referenced_symbols": sorted(referenced),
    }


def _extract_go_file(
    rel: str,
    text: str,
    go_dirs: dict[str, list[str]],
) -> dict[str, Any]:
    symbols: list[dict[str, Any]] = []
    exports: list[str] = []
    imports: list[dict[str, Any]] = []
    pkg_aliases: dict[str, list[str]] = {}
    in_import_block = False
    non_import_lines: list[str] = []

    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if in_import_block:
            if stripped.startswith(")"):
                in_import_block = False
                continue
            m_item = _GO_BLOCK_ITEM_RE.match(line)
            if m_item:
                alias = m_item.group(1) or ""
                imp_path = m_item.group(2)
                targets = _resolve_go_import_dir(rel, imp_path, go_dirs)
                pkg_name = alias if alias and alias not in (".", "_") else imp_path.rstrip("/").split("/")[-1]
                if targets:
                    pkg_aliases[pkg_name] = [t for t in targets if t != rel]
            continue

        if stripped.startswith("import (") or stripped == "import(":
            in_import_block = True
            continue

        m_single = _GO_SINGLE_IMPORT_RE.match(stripped)
        if m_single:
            alias = m_single.group(1) or ""
            imp_path = m_single.group(2)
            targets = _resolve_go_import_dir(rel, imp_path, go_dirs)
            pkg_name = alias if alias and alias not in (".", "_") else imp_path.rstrip("/").split("/")[-1]
            if targets:
                pkg_aliases[pkg_name] = [t for t in targets if t != rel]
            continue

        m_fn = _GO_FUNC_RE.match(line)
        if m_fn:
            name = m_fn.group(1)
            sig = f"({m_fn.group(2).strip()})"
            symbols.append({"name": name, "kind": "func", "line": lineno, "signature": sig})
            exports.append(name)
        else:
            m_ty = _GO_TYPE_RE.match(line)
            if m_ty:
                name = m_ty.group(1)
                kind = m_ty.group(2) or "type"
                symbols.append({"name": name, "kind": kind, "line": lineno, "signature": ""})
                exports.append(name)
            else:
                m_cv = _GO_CONST_VAR_RE.match(line)
                if m_cv:
                    kind, name = m_cv.group(1), m_cv.group(2)
                    symbols.append({"name": name, "kind": kind, "line": lineno, "signature": ""})
                    exports.append(name)

        non_import_lines.append(line)

    body = "\n".join(non_import_lines)
    referenced: set[str] = set()
    pkg_used_syms: dict[str, set[str]] = defaultdict(set)
    if pkg_aliases:
        for qual_pkg, sym in _QUALIFIED_RE.findall(body):
            if qual_pkg in pkg_aliases and sym and sym[0].isupper():
                pkg_used_syms[qual_pkg].add(sym)
                referenced.add(sym)
        for pkg_name, targets in pkg_aliases.items():
            syms = sorted(pkg_used_syms.get(pkg_name, set()))
            for tgt in targets:
                imports.append(
                    {
                        "target_file": tgt,
                        "raw_module": pkg_name,
                        "symbols": syms,
                        "alias": pkg_name,
                        "import_type": "go_package_import",
                    }
                )

    return {
        "language": "go",
        "symbols": symbols,
        "exports": sorted(set(exports)),
        "imports": imports,
        "referenced_symbols": sorted(referenced),
    }


# ---------------------------------------------------------------------------
# GDScript (.gd), Godot Scene (.tscn), and Blood (.blood) support
# ---------------------------------------------------------------------------


def _detect_godot_roots(root: Path) -> list[str]:
    """Return sorted POSIX relative dirs containing ``project.godot``."""
    roots: list[str] = []
    root_str = str(root)
    for dirpath, dirnames, filenames in os.walk(root_str, topdown=True):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _EFFECTIVE_SKIP_DIRS and _path_within_root(root, Path(dirpath) / d)
        )
        if "project.godot" in filenames:
            rel_dir = os.path.relpath(dirpath, root_str).replace("\\", "/")
            roots.append("" if rel_dir == "." else rel_dir)
    # Longest first so nested Godot projects match before outer roots.
    roots.sort(key=lambda r: (-len(r), r))
    return roots


def _resolve_res_path(
    importing_file: str,
    res_path: str,
    file_set: set[str],
    godot_roots: list[str],
) -> str | None:
    """Resolve a Godot ``res://...`` path against enclosing or known project roots."""
    if not res_path.startswith("res://"):
        return None
    sub = posixpath.normpath(res_path[len("res://") :].lstrip("/"))
    if not sub or sub == ".":
        return None

    ordered_roots: list[str] = []
    # Prefer the deepest godot root enclosing importing_file.
    for g_root in godot_roots:
        if g_root == "" or importing_file.startswith(g_root + "/"):
            ordered_roots.append(g_root)
    for g_root in godot_roots:
        if g_root not in ordered_roots:
            ordered_roots.append(g_root)
    if "" not in ordered_roots:
        ordered_roots.append("")

    for g_root in ordered_roots:
        cand = f"{g_root}/{sub}" if g_root else sub
        cand = posixpath.normpath(cand)
        if cand in file_set:
            return cand
    return None


def _build_gd_class_index(
    gd_texts: dict[str, str],
) -> dict[str, str]:
    """Map GDScript ``class_name`` declarations to repo-relative ``.gd`` paths."""
    index: dict[str, str] = {}
    for rel in sorted(gd_texts):
        if not rel.endswith(".gd"):
            continue
        for line in gd_texts[rel].splitlines():
            m = _GD_CLASS_NAME_RE.match(line)
            if m:
                index[m.group(1)] = rel
                break
    return index


def _strip_hash_comment(line: str) -> str:
    """Strip ``#`` comments outside single/double quotes (linear scan)."""
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_quote:
            if ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
            elif ch == "#":
                return line[:idx]
    return line


def _strip_slash_comment(line: str) -> str:
    """Strip ``//`` line comments outside single/double quotes (linear scan)."""
    in_quote: str | None = None
    escaped = False
    n = len(line)
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_quote:
            if ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
            elif ch == "/" and idx + 1 < n and line[idx + 1] == "/":
                return line[:idx]
    return line


def _extract_gdscript_file(
    rel: str,
    text: str,
    file_set: set[str],
    godot_roots: list[str],
    gd_class_index: dict[str, str],
) -> dict[str, Any]:
    symbols: list[dict[str, Any]] = []
    exports: list[str] = []
    imports: list[dict[str, Any]] = []
    referenced: set[str] = set()
    self_class: str | None = None

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = _strip_hash_comment(raw_line)
        stripped = line.strip()
        if not stripped:
            continue

        m_cn = _GD_CLASS_NAME_RE.match(line)
        if m_cn:
            name = m_cn.group(1)
            self_class = name
            symbols.append({"name": name, "kind": "class_name", "line": lineno, "signature": ""})
            exports.append(name)
            continue

        m_ep = _GD_EXTENDS_PATH_RE.match(line)
        if m_ep:
            res_path = m_ep.group(1)
            target = _resolve_res_path(rel, res_path, file_set, godot_roots)
            if target and target != rel:
                imports.append(
                    {
                        "target_file": target,
                        "raw_module": res_path,
                        "symbols": [],
                        "alias": "",
                        "import_type": "gd_extends",
                        "kind": "extends",
                    }
                )
            continue

        m_ec = _GD_EXTENDS_CLASS_RE.match(line)
        if m_ec:
            cls_name = m_ec.group(1)
            referenced.add(cls_name)
            target = gd_class_index.get(cls_name)
            if target and target != rel:
                imports.append(
                    {
                        "target_file": target,
                        "raw_module": cls_name,
                        "symbols": [cls_name],
                        "alias": "",
                        "import_type": "gd_extends",
                        "kind": "extends",
                    }
                )
            continue

        m_fn = _GD_FUNC_RE.match(line)
        if m_fn:
            is_static = bool(m_fn.group(1))
            name = m_fn.group(2)
            sig = f"({m_fn.group(3).strip()})"
            kind = "static_func" if is_static else "function"
            symbols.append({"name": name, "kind": kind, "line": lineno, "signature": sig})
            if not name.startswith("_"):
                exports.append(name)
        elif (m_sig := _GD_SIGNAL_RE.match(line)) is not None:
            name = m_sig.group(1)
            symbols.append({"name": name, "kind": "signal", "line": lineno, "signature": ""})
            exports.append(name)
        elif (m_enum := _GD_ENUM_RE.match(line)) is not None:
            name = m_enum.group(1)
            symbols.append({"name": name, "kind": "enum", "line": lineno, "signature": ""})
            exports.append(name)
        elif (m_const := _GD_CONST_RE.match(line)) is not None:
            name = m_const.group(1)
            symbols.append({"name": name, "kind": "const", "line": lineno, "signature": ""})
            exports.append(name)
        elif (m_cls := _GD_INNER_CLASS_RE.match(line)) is not None:
            name = m_cls.group(1)
            symbols.append({"name": name, "kind": "class", "line": lineno, "signature": ""})
            exports.append(name)

        # preload("res://...") / load("res://...")
        for loader, res_path in _GD_PRELOAD_RE.findall(line):
            target = _resolve_res_path(rel, res_path, file_set, godot_roots)
            if target and target != rel:
                imports.append(
                    {
                        "target_file": target,
                        "raw_module": res_path,
                        "symbols": [],
                        "alias": "",
                        "import_type": f"gd_{loader}",
                        "kind": loader,
                    }
                )

        # Type annotations & class refs (: ClassName, -> ClassName, is/as ClassName, ClassName.new())
        for cls_ref in _GD_TYPE_REF_RE.findall(line):
            if cls_ref == self_class:
                continue
            referenced.add(cls_ref)
            target = gd_class_index.get(cls_ref)
            if target and target != rel:
                imports.append(
                    {
                        "target_file": target,
                        "raw_module": cls_ref,
                        "symbols": [cls_ref],
                        "alias": "",
                        "import_type": "gd_class_ref",
                        "kind": "class_ref",
                    }
                )
        for cls_ref in _GD_NEW_CALL_RE.findall(line):
            if cls_ref == self_class:
                continue
            referenced.add(cls_ref)
            target = gd_class_index.get(cls_ref)
            if target and target != rel:
                imports.append(
                    {
                        "target_file": target,
                        "raw_module": cls_ref,
                        "symbols": [cls_ref],
                        "alias": "",
                        "import_type": "gd_class_ref",
                        "kind": "class_ref",
                    }
                )

    return {
        "language": "gdscript",
        "symbols": symbols,
        "exports": sorted(set(exports)),
        "imports": imports,
        "referenced_symbols": sorted(referenced),
    }


def _extract_tscn_file(
    rel: str,
    text: str,
    file_set: set[str],
    godot_roots: list[str],
) -> dict[str, Any]:
    symbols: list[dict[str, Any]] = []
    exports: list[str] = []
    imports: list[dict[str, Any]] = []
    referenced: set[str] = set()

    ext_resources: dict[str, tuple[str, str]] = {}  # id -> (res_path, target_file)
    script_ids: set[str] = set()

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue

        m_ext = _TSCN_EXT_RES_RE.match(line)
        if m_ext:
            attrs = m_ext.group(1)
            m_path = _TSCN_ATTR_PATH_RE.search(attrs)
            m_id = _TSCN_ATTR_ID_RE.search(attrs)
            if m_path:
                res_path = m_path.group(1)
                res_id = m_id.group(1) if m_id else ""
                target = _resolve_res_path(rel, res_path, file_set, godot_roots)
                if target and target != rel:
                    ext_resources[res_id or res_path] = (res_path, target)
            continue

        m_node = _TSCN_NODE_RE.match(line)
        if m_node:
            m_name = _TSCN_ATTR_NAME_RE.search(m_node.group(1))
            if m_name:
                node_name = m_name.group(1)
                symbols.append({"name": node_name, "kind": "node", "line": lineno, "signature": ""})
                exports.append(node_name)
            continue

        m_scr = _TSCN_SCRIPT_EXT_REF_RE.search(line)
        if m_scr:
            script_ids.add(m_scr.group(1))
            referenced.add(m_scr.group(1))

    for res_id, (res_path, target) in ext_resources.items():
        syms = [res_id] if res_id in script_ids else []
        imports.append(
            {
                "target_file": target,
                "raw_module": res_path,
                "symbols": syms,
                "alias": res_id,
                "import_type": "tscn_ext_resource",
                "kind": "ext_resource",
            }
        )
        referenced.add(posixpath.basename(target))

    return {
        "language": "gdscript",
        "symbols": symbols,
        "exports": sorted(set(exports)),
        "imports": imports,
        "referenced_symbols": sorted(referenced),
    }


def _build_blood_symbol_index(
    blood_texts: dict[str, str],
) -> dict[str, list[str]]:
    """Map Blood service, effect, handler/layer, package, namespace, mod names to file paths."""
    index: dict[str, set[str]] = defaultdict(set)
    indexed_kinds = {"service", "effect", "handler", "layer", "namespace", "mod"}
    for rel in sorted(blood_texts):
        if not rel.endswith(".blood"):
            continue
        text = blood_texts[rel]
        is_pkg = rel == "package.blood" or rel.endswith("/package.blood")
        for raw_line in text.splitlines():
            line = _strip_slash_comment(raw_line)
            if not line.strip():
                continue
            if is_pkg:
                m_pn = _BLOOD_PKG_NAME_RE.match(line)
                if m_pn:
                    index[m_pn.group(1)].add(rel)
                continue
            m_decl = _BLOOD_DECL_RE.match(line)
            if m_decl:
                kind = m_decl.group(2)
                name = m_decl.group(3)
                if kind in indexed_kinds:
                    index[name].add(rel)
    return {k: sorted(v) for k, v in index.items()}


def _resolve_blood_module_path(
    importing_file: str,
    raw_path: str,
    file_set: set[str],
    blood_symbol_index: dict[str, list[str]],
) -> list[str]:
    """Resolve a Blood module/use/import/package path to repo-relative ``.blood`` file(s)."""
    cleaned = raw_path.strip()
    if not cleaned:
        return []

    base_dir = posixpath.dirname(importing_file)
    base_parts = base_dir.split("/") if base_dir else []

    # Relative path: ./foo, ../bar
    if cleaned.startswith("./") or cleaned.startswith("../"):
        joined = posixpath.normpath(posixpath.join(base_dir, cleaned))
        for cand in (joined, f"{joined}.blood", f"{joined}/mod.blood"):
            if cand in file_set and cand != importing_file:
                return [cand]
        return []

    # Normalize crate:: / pkg:: / :: / .
    norm = cleaned.replace("::", ".")
    if norm.startswith("crate."):
        norm = norm[len("crate.") :]
    elif norm.startswith("pkg."):
        norm = norm[len("pkg.") :]
    elif norm.startswith("self."):
        norm = norm[len("self.") :]

    segments = [s.strip() for s in norm.split(".") if s.strip() and s.strip() != "*"]
    if not segments:
        return []

    # Try full module path down to prefix (trailing segment may be a symbol name).
    for length in range(len(segments), 0, -1):
        sub = segments[:length]
        dotted = "/".join(sub)
        dotted_key = ".".join(sub)

        # Check direct index match on dotted namespace (e.g. bus_comms.envelope)
        if dotted_key in blood_symbol_index:
            hits = [p for p in blood_symbol_index[dotted_key] if p != importing_file]
            if hits:
                return hits

        # Build candidate directory prefixes: sibling, ancestor dirs, src/, repo root.
        candidate_prefixes: list[str] = [base_dir, "", "src"]
        for idx in range(len(base_parts), 0, -1):
            anc = "/".join(base_parts[:idx])
            candidate_prefixes.append(anc)
            candidate_prefixes.append(f"{anc}/src")

        seen_pref: set[str] = set()
        for pref in candidate_prefixes:
            if pref in seen_pref:
                continue
            seen_pref.add(pref)
            full = f"{pref}/{dotted}" if pref else dotted
            for cand in (f"{full}.blood", f"{full}/mod.blood"):
                norm_cand = posixpath.normpath(cand)
                if norm_cand in file_set and norm_cand != importing_file:
                    return [norm_cand]

    # Final fallback: leaf symbol/module lookup in blood_symbol_index
    leaf = segments[-1]
    if leaf in blood_symbol_index:
        return [p for p in blood_symbol_index[leaf] if p != importing_file]
    return []


def _extract_blood_file(
    rel: str,
    text: str,
    file_set: set[str],
    blood_symbol_index: dict[str, list[str]],
) -> dict[str, Any]:
    symbols: list[dict[str, Any]] = []
    exports: list[str] = []
    imports: list[dict[str, Any]] = []
    referenced: set[str] = set()
    self_defined: set[str] = set()
    is_pkg = rel == "package.blood" or rel.endswith("/package.blood")

    in_pkg_list_field: str | None = None
    body_lines: list[str] = []

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = _strip_slash_comment(raw_line)
        stripped = line.strip()
        if not stripped:
            continue

        if is_pkg:
            if in_pkg_list_field is not None:
                imp_type = (
                    "blood_package_module"
                    if in_pkg_list_field == "modules"
                    else "blood_package_dep"
                )
                kind = "package_module" if in_pkg_list_field == "modules" else "package_dep"
                for val in _BLOOD_QUOTED_RE.findall(stripped):
                    for tgt in _resolve_blood_module_path(rel, val, file_set, blood_symbol_index):
                        imports.append(
                            {
                                "target_file": tgt,
                                "raw_module": val,
                                "symbols": [],
                                "alias": "",
                                "import_type": imp_type,
                                "kind": kind,
                            }
                        )
                        referenced.add(val)
                if "]" in stripped:
                    in_pkg_list_field = None
                continue

            m_pn = _BLOOD_PKG_NAME_RE.match(line)
            if m_pn:
                name = m_pn.group(1)
                symbols.append({"name": name, "kind": "package", "line": lineno, "signature": ""})
                exports.append(name)
                self_defined.add(name)
                continue

            m_pe = _BLOOD_PKG_ENTRY_RE.match(line)
            if m_pe:
                entry = m_pe.group(1)
                for tgt in _resolve_blood_module_path(rel, entry, file_set, blood_symbol_index):
                    imports.append(
                        {
                            "target_file": tgt,
                            "raw_module": entry,
                            "symbols": [],
                            "alias": "",
                            "import_type": "blood_package_entry",
                            "kind": "package_entry",
                        }
                    )
                    referenced.add(entry)
                continue

            m_pf = _BLOOD_PKG_FIELD_RE.match(line)
            if m_pf:
                field = m_pf.group(1)
                rest = m_pf.group(2)
                imp_type = "blood_package_module" if field == "modules" else "blood_package_dep"
                kind = "package_module" if field == "modules" else "package_dep"
                for val in _BLOOD_QUOTED_RE.findall(rest):
                    for tgt in _resolve_blood_module_path(rel, val, file_set, blood_symbol_index):
                        imports.append(
                            {
                                "target_file": tgt,
                                "raw_module": val,
                                "symbols": [],
                                "alias": "",
                                "import_type": imp_type,
                                "kind": kind,
                            }
                        )
                        referenced.add(val)
                if "[" in rest and "]" not in rest:
                    in_pkg_list_field = field
                continue

            continue

        # Declarations (fn, service, effect, handler, layer, struct, enum, trait, type, mod, const, namespace)
        m_decl = _BLOOD_DECL_RE.match(line)
        if m_decl:
            vis = m_decl.group(1)
            kind = m_decl.group(2)
            name = m_decl.group(3)
            symbols.append({"name": name, "kind": kind, "line": lineno, "signature": ""})
            self_defined.add(name)
            if vis != "priv":
                exports.append(name)

        # `use <path>`
        m_use = _BLOOD_USE_RE.match(line)
        if m_use:
            raw = m_use.group(1).strip()
            syms: list[str] = []
            mod_part = raw
            if "{" in raw and "}" in raw:
                mod_part = raw[: raw.index("{")].rstrip(":.").strip()
                inner = raw[raw.index("{") + 1 : raw.index("}")]
                for item in inner.split(","):
                    part = item.strip()
                    if not part or part == "self":
                        continue
                    sym = part.split(" as ", 1)[0].strip()
                    if sym:
                        syms.append(sym)
                        referenced.add(sym)
            else:
                clean = raw.split(" as ", 1)[0].strip()
                mod_part = clean
                sep = "::" if "::" in clean else "."
                segs = [s.strip() for s in clean.split(sep) if s.strip()]
                if segs and segs[-1] != "*":
                    syms.append(segs[-1])
                    referenced.add(segs[-1])
            for tgt in _resolve_blood_module_path(rel, mod_part, file_set, blood_symbol_index):
                imports.append(
                    {
                        "target_file": tgt,
                        "raw_module": raw,
                        "symbols": sorted(set(syms)),
                        "alias": "",
                        "import_type": "blood_use",
                        "kind": "use",
                    }
                )
            continue

        # `import <path>`
        m_imp = _BLOOD_IMPORT_RE.match(line)
        if m_imp:
            raw = m_imp.group(1).strip()
            clean = raw.split(" as ", 1)[0].strip().strip('"').strip("'")
            for tgt in _resolve_blood_module_path(rel, clean, file_set, blood_symbol_index):
                imports.append(
                    {
                        "target_file": tgt,
                        "raw_module": raw,
                        "symbols": [],
                        "alias": "",
                        "import_type": "blood_import",
                        "kind": "import",
                    }
                )
                referenced.add(clean.split(".")[-1].split("::")[-1])
            continue

        # `mod <name>` (standalone module declaration without `{`)
        m_mod = _BLOOD_MOD_DECL_RE.match(line)
        if m_mod and "{" not in line:
            mod_name = m_mod.group(1)
            for tgt in _resolve_blood_module_path(rel, mod_name, file_set, blood_symbol_index):
                imports.append(
                    {
                        "target_file": tgt,
                        "raw_module": mod_name,
                        "symbols": [],
                        "alias": mod_name,
                        "import_type": "blood_mod",
                        "kind": "mod",
                    }
                )
                referenced.add(mod_name)

        # `needs { Eff1, Eff2 }`
        for blk in _BLOOD_NEEDS_BLOCK_RE.findall(line):
            for item in blk.split(","):
                eff = item.strip()
                if not eff or eff.startswith("std."):
                    continue
                referenced.add(eff)
                leaf = eff.replace("::", ".").split(".")[-1]
                targets = blood_symbol_index.get(eff) or blood_symbol_index.get(leaf) or []
                for tgt in targets:
                    if tgt != rel:
                        imports.append(
                            {
                                "target_file": tgt,
                                "raw_module": eff,
                                "symbols": [leaf],
                                "alias": "",
                                "import_type": "blood_needs",
                                "kind": "needs",
                            }
                        )

        # `needs Effect` (non-block form)
        if "needs" in line and "{" not in line:
            for eff in _BLOOD_NEEDS_SINGLE_RE.findall(line):
                if eff.startswith("std."):
                    continue
                referenced.add(eff)
                leaf = eff.replace("::", ".").split(".")[-1]
                targets = blood_symbol_index.get(eff) or blood_symbol_index.get(leaf) or []
                for tgt in targets:
                    if tgt != rel:
                        imports.append(
                            {
                                "target_file": tgt,
                                "raw_module": eff,
                                "symbols": [leaf],
                                "alias": "",
                                "import_type": "blood_needs",
                                "kind": "needs",
                            }
                        )

        body_lines.append(line)

    if not is_pkg and body_lines:
        body = "\n".join(body_lines)
        # Dotted namespace references (e.g. bus_comms.envelope.JsonVal)
        for ns_prefix, sym in _BLOOD_DOTTED_REF_RE.findall(body):
            if ns_prefix.startswith("std.") or ns_prefix == "std":
                continue
            targets = blood_symbol_index.get(ns_prefix)
            if not targets:
                parts = ns_prefix.split(".")
                for length in range(len(parts) - 1, 0, -1):
                    sub = ".".join(parts[:length])
                    if sub in blood_symbol_index:
                        targets = blood_symbol_index[sub]
                        break
            if targets:
                referenced.add(sym)
                for tgt in targets:
                    if tgt != rel:
                        imports.append(
                            {
                                "target_file": tgt,
                                "raw_module": ns_prefix,
                                "symbols": [sym],
                                "alias": "",
                                "import_type": "blood_ns_ref",
                                "kind": "ns_ref",
                            }
                        )

        # PascalCase service/effect/layer/handler references in blood_symbol_index
        for ident in set(_IDENT_RE.findall(body)):
            if not ident or not ident[0].isupper() or ident in self_defined:
                continue
            targets = blood_symbol_index.get(ident)
            if targets:
                referenced.add(ident)
                for tgt in targets:
                    if tgt != rel:
                        imports.append(
                            {
                                "target_file": tgt,
                                "raw_module": ident,
                                "symbols": [ident],
                                "alias": "",
                                "import_type": "blood_symbol_ref",
                                "kind": "symbol_ref",
                            }
                        )

    return {
        "language": "blood",
        "symbols": symbols,
        "exports": sorted(set(exports)),
        "imports": imports,
        "referenced_symbols": sorted(referenced),
    }


# ---------------------------------------------------------------------------
# DecisionEffectV1 telemetry helper (fail-open, respects FRACTALPUS_OPS_DIR)
# ---------------------------------------------------------------------------


def _emit_architect_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if detail and detail.get("dry_run"):
        return None
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR")
    if env_ops:
        eff_ops: Path | str = env_ops
    elif ops_dir is not None and Path(ops_dir).is_dir():
        eff_ops = ops_dir
    else:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.architect.ast_conflict_cones"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"architect:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Public API 1: build_symbol_graph
# ---------------------------------------------------------------------------


def build_symbol_graph(
    repo_path: str | Path,
    *,
    exclude_tests: bool = True,
    focus_files: set[str] | None = None,
    max_depth: int = 3,
    _walked: list[tuple[str, Path, str]] | None = None,
    _file_stats: dict[str, tuple[int, int]] | None = None,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Extract polyglot symbol definitions and import/usage edges for a repo.

    When ``focus_files`` is provided, uses 2-stage demand-driven AST parsing:
    Stage 1 extracts lightweight import edges across all files via linear regex,
    and Stage 2 runs full Python ``ast.parse`` only on ``focus_files`` plus
    Python files reachable within ``max_depth`` hops in the forward or reverse
    dependency graph.
    """
    t0 = time.perf_counter()
    root = Path(repo_path).resolve()
    if _walked is not None:
        walked = _walked
        file_stats = _file_stats
    else:
        walked, file_stats = _walk_source_files_with_stats(root, exclude_tests=exclude_tests)
    if file_stats is None:
        file_stats = {}
        for rel, abs_p, _lang in walked:
            try:
                st = os.stat(abs_p)
                file_stats[rel] = (st.st_mtime_ns, st.st_size)
            except OSError:
                file_stats[rel] = (-1, -1)
    focus_sig = ",".join(sorted(focus_files)) if focus_files is not None else "*"
    cache_key = f"{root}|{SCHEMA_VERSION}|{int(exclude_tests)}|{focus_sig}|{max_depth}"
    tree_hasher = hashlib.sha256()
    for rel, _abs_p, lang in walked:
        mtime_ns, size = file_stats.get(rel, (-1, -1))
        if mtime_ns < 0:
            tree_hasher.update(f"{rel}\0{lang}\0missing\n".encode("utf-8", errors="replace"))
        else:
            tree_hasher.update(f"{rel}\0{lang}\0{mtime_ns}\0{size}\n".encode("utf-8", errors="replace"))
    tree_sig = tree_hasher.hexdigest()[:24]

    with _GRAPH_CACHE_LOCK:
        mem_hit = _GRAPH_MEM_CACHE.get(cache_key)
    if mem_hit is not None and mem_hit[0] == tree_sig:
        cached = dict(mem_hit[1])
        cached["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        return cached

    disk_cache = load_ops_cache_json(root, _GRAPH_CACHE_FILENAME)
    if (
        isinstance(disk_cache, dict)
        and disk_cache.get("cache_key") == cache_key
        and disk_cache.get("tree_sig") == tree_sig
        and isinstance(disk_cache.get("graph"), dict)
    ):
        graph_payload = dict(disk_cache["graph"])
        with _GRAPH_CACHE_LOCK:
            _GRAPH_MEM_CACHE[cache_key] = (tree_sig, graph_payload)
        out = dict(graph_payload)
        out["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        return out

    cached_file_entries: dict[str, dict[str, Any]] = {}
    if isinstance(disk_cache, dict) and isinstance(disk_cache.get("file_entries"), dict):
        cached_file_entries = disk_cache["file_entries"]

    file_set = {rel for rel, _, _ in walked}
    py_index = _build_python_module_index(file_set)
    go_dirs = _build_go_dir_index(file_set)

    has_gd = any(lang == "gdscript" for _, _, lang in walked)
    has_blood = any(lang == "blood" for _, _, lang in walked)
    godot_roots = _detect_godot_roots(root) if has_gd else []

    pre_read_texts: dict[str, str] = {}
    if has_gd or has_blood:
        for rel, abs_p, lang in walked:
            if (has_gd and lang == "gdscript") or (has_blood and lang == "blood"):
                mtime_ns, size = file_stats[rel]
                ce = cached_file_entries.get(rel)
                if (
                    isinstance(ce, dict)
                    and ce.get("mtime_ns") == mtime_ns
                    and ce.get("size") == size
                    and ce.get("lang") == lang
                    and isinstance(ce.get("info"), dict)
                ):
                    continue
                pre_read_texts[rel] = _read_bounded_text(abs_p)

    gd_class_index = _build_gd_class_index(pre_read_texts) if (has_gd and pre_read_texts) else {}
    blood_symbol_index = _build_blood_symbol_index(pre_read_texts) if (has_blood and pre_read_texts) else {}

    files_data: dict[str, dict[str, Any]] = {}
    lang_counts: Counter[str] = Counter()
    py_texts: dict[str, str] = {}
    py_abs_paths: dict[str, Path] = {}
    new_file_entries: dict[str, dict[str, Any]] = {}

    # Stage 1: reuse per-file mtime+size cache; only read/parse changed files
    for rel, abs_p, lang in walked:
        lang_counts[lang] += 1
        mtime_ns, size = file_stats[rel]
        ce = cached_file_entries.get(rel)
        need_full_py = lang == "python" and focus_files is None
        if (
            isinstance(ce, dict)
            and ce.get("mtime_ns") == mtime_ns
            and ce.get("size") == size
            and ce.get("lang") == lang
            and isinstance(ce.get("info"), dict)
            and (not need_full_py or bool(ce.get("full")))
        ):
            files_data[rel] = ce["info"]
            new_file_entries[rel] = ce
            if lang == "python":
                py_abs_paths[rel] = abs_p
            continue

        text = pre_read_texts.get(rel)
        if text is None:
            text = _read_bounded_text(abs_p)
        is_full = True
        if lang == "python":
            py_abs_paths[rel] = abs_p
            if focus_files is not None:
                py_texts[rel] = text
                info = _extract_python_imports_fast(rel, text, py_index)
                is_full = False
            else:
                info = _extract_python_file(rel, text, py_index)
        elif lang in ("typescript", "javascript"):
            info = _extract_ts_js_file(rel, text, lang, file_set)
        elif lang == "rust":
            info = _extract_rust_file(rel, text, file_set)
        elif lang == "go":
            info = _extract_go_file(rel, text, go_dirs)
        elif lang == "gdscript":
            if rel.endswith(".tscn"):
                info = _extract_tscn_file(rel, text, file_set, godot_roots)
            else:
                info = _extract_gdscript_file(rel, text, file_set, godot_roots, gd_class_index)
        elif lang == "blood":
            info = _extract_blood_file(rel, text, file_set, blood_symbol_index)
        else:
            continue
        files_data[rel] = info
        new_file_entries[rel] = {
            "mtime_ns": mtime_ns,
            "size": size,
            "lang": lang,
            "full": is_full,
            "info": info,
        }

    # Stage 2: demand-driven full ast.parse on focus_files (+ reverse-cone
    # files that use module_import/submodule_import and need attribute resolution)
    if focus_files is not None and py_abs_paths:
        rev_adj: dict[str, set[str]] = defaultdict(set)
        for src, info in files_data.items():
            for imp in info["imports"]:
                tgt = imp["target_file"]
                if tgt in files_data and tgt != src:
                    rev_adj[tgt].add(src)

        ast_targets: set[str] = {f for f in focus_files if f in files_data}
        # BFS reverse-dependency cone (imported-by) up to max_depth
        rev_visited: dict[str, int] = {f: 0 for f in ast_targets}
        q: deque[tuple[str, int]] = deque((f, 0) for f in ast_targets)
        while q:
            curr, depth = q.popleft()
            if depth >= max_depth:
                continue
            for nxt in rev_adj.get(curr, ()):
                if nxt not in rev_visited:
                    rev_visited[nxt] = depth + 1
                    q.append((nxt, depth + 1))
                    # Only need full AST on reverse-cone files if they have
                    # module/submodule imports (to resolve mod.attr references)
                    nxt_info = files_data.get(nxt)
                    if nxt_info and any(
                        imp["import_type"] in ("module_import", "submodule_import")
                        and imp["target_file"] == curr
                        for imp in nxt_info["imports"]
                    ):
                        ast_targets.add(nxt)

        for rel in ast_targets:
            ce = new_file_entries.get(rel)
            if isinstance(ce, dict) and ce.get("full") is True:
                continue
            text = py_texts.get(rel)
            if text is None and rel in py_abs_paths:
                text = _read_bounded_text(py_abs_paths[rel])
            if text is not None:
                full_info = _extract_python_file(rel, text, py_index)
                files_data[rel] = full_info
                mtime_ns, size = file_stats[rel]
                new_file_entries[rel] = {
                    "mtime_ns": mtime_ns,
                    "size": size,
                    "lang": "python",
                    "full": True,
                    "info": full_info,
                }

    # Refine Go package imports to attach symbols only to files that export them
    for rel, info in files_data.items():
        if info["language"] != "go":
            continue
        refined: list[dict[str, Any]] = []
        for imp in info["imports"]:
            tgt = imp["target_file"]
            tgt_exports = set(files_data.get(tgt, {}).get("exports", []))
            if imp["symbols"] and tgt_exports:
                matched = sorted(set(imp["symbols"]) & tgt_exports)
                if matched:
                    refined.append({**imp, "symbols": matched})
                # If the package has multiple files, skip files that don't export any used symbol
            else:
                refined.append(imp)
        info["imports"] = refined

    forward_edges: dict[str, list[dict[str, Any]]] = defaultdict(list)
    reverse_edges: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for src, info in files_data.items():
        # Merge multiple imports from src -> tgt
        merged_by_tgt: dict[str, dict[str, Any]] = {}
        for imp in info["imports"]:
            tgt = imp["target_file"]
            if tgt not in files_data or tgt == src:
                continue
            entry = merged_by_tgt.get(tgt)
            if entry is None:
                merged_by_tgt[tgt] = {
                    "target_file": tgt,
                    "symbols": set(imp["symbols"]),
                    "edge_type": imp["import_type"],
                }
            else:
                entry["symbols"].update(imp["symbols"])
        for tgt, entry in sorted(merged_by_tgt.items()):
            syms = sorted(entry["symbols"])
            forward_edges[src].append(
                {
                    "target_file": tgt,
                    "symbols": syms,
                    "edge_type": entry["edge_type"],
                }
            )
            reverse_edges[tgt].append(
                {
                    "source_file": src,
                    "symbols": syms,
                    "edge_type": entry["edge_type"],
                }
            )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    if emit_ledger and _walked is None:
        focus_label = len(focus_files) if focus_files is not None else "all"
        _emit_architect_decision_effect(
            action="build_symbol_graph",
            consumer_id="fractalpus.architect.ast_conflict_cones.analyze_conflict_cones",
            activation_mechanism="fractalpus.architect.ast_conflict_cones:build_symbol_graph",
            before=f"unindexed_repo:focus={focus_label}",
            after=(
                f"symbol_graph_built:files={len(files_data)},"
                f"fwd_edges={len(forward_edges)},rev_edges={len(reverse_edges)}"
            ),
            receipt_id=f"symbol_graph:{root.name}:files={len(files_data)}",
            effective=True,
            ops_dir=root / ".ops",
            detail={
                "files_indexed": len(files_data),
                "forward_edge_sources": len(forward_edges),
                "reverse_edge_targets": len(reverse_edges),
                "languages": dict(sorted(lang_counts.items())),
            },
        )
    result_graph = {
        "schema_version": SCHEMA_VERSION,
        "repo_root": str(root),
        "elapsed_ms": elapsed_ms,
        "files_indexed": len(files_data),
        "languages": dict(sorted(lang_counts.items())),
        "files": files_data,
        "forward_edges": dict(forward_edges),
        "reverse_edges": dict(reverse_edges),
    }
    with _GRAPH_CACHE_LOCK:
        _GRAPH_MEM_CACHE[cache_key] = (tree_sig, result_graph)
    save_ops_cache_json(
        root,
        _GRAPH_CACHE_FILENAME,
        {
            "cache_key": cache_key,
            "tree_sig": tree_sig,
            "graph": result_graph,
            "file_entries": new_file_entries,
        },
    )
    return result_graph


# ---------------------------------------------------------------------------
# Glob matching & risk scoring helpers
# ---------------------------------------------------------------------------


def _match_glob(rel_path: str, pattern: str) -> bool:
    """Match a POSIX relative path against a glob, exact path, or dir prefix."""
    pat = pattern.replace("\\", "/").strip()
    if pat.startswith("./"):
        pat = pat[2:]
    if not pat:
        return False
    if rel_path == pat:
        return True
    if pat.endswith("/") and rel_path.startswith(pat):
        return True
    if "/" not in pat and "*" not in pat and "?" not in pat and "[" not in pat:
        if rel_path.startswith(pat + "/"):
            return True
    if "*" not in pat and "?" not in pat and "[" not in pat:
        if rel_path.startswith(pat + "/"):
            return True
    # Convert `**` glob to regex for accurate recursive matching
    if "**" in pat:
        regex_parts: list[str] = ["^"]
        i = 0
        n = len(pat)
        while i < n:
            if pat[i : i + 3] == "**/":
                regex_parts.append("(?:.*/)?")
                i += 3
            elif pat[i : i + 2] == "**":
                regex_parts.append(".*")
                i += 2
            elif pat[i] == "*":
                regex_parts.append("[^/]*")
                i += 1
            elif pat[i] == "?":
                regex_parts.append("[^/]")
                i += 1
            else:
                regex_parts.append(re.escape(pat[i]))
                i += 1
        regex_parts.append("$")
        return re.match("".join(regex_parts), rel_path) is not None
    return fnmatch.fnmatch(rel_path, pat)


def _risk_band(score: float) -> str:
    if score >= 80.0:
        return "critical"
    if score >= 55.0:
        return "high"
    if score >= 25.0:
        return "moderate"
    return "low"


def _normalize_lanes(lanes: list[dict[str, Any]]) -> list[tuple[str, list[str]]]:
    normalized: list[tuple[str, list[str]]] = []
    for idx, item in enumerate(lanes):
        if not isinstance(item, dict):
            continue
        name = str(
            item.get("lane")
            or item.get("slot")
            or item.get("name")
            or f"lane-{idx + 1}"
        )
        raw_globs = item.get("owned_globs")
        if raw_globs is None:
            raw_globs = item.get("globs") or []
        globs = [str(g) for g in raw_globs if str(g).strip()]
        normalized.append((name, globs))
    return normalized


# ---------------------------------------------------------------------------
# Blood S0 native fast-path: conflict_cone_s0
# ---------------------------------------------------------------------------


def resolve_conflict_cone_s0_binary(repo_root: str | Path | None = None) -> Path | None:
    """Resolve the compiled Blood S0 ``conflict_cone_s0`` binary if present."""
    env_bin = str(os.environ.get("FRACTALPUS_CONFLICT_CONE_S0_BIN") or "").strip()
    if env_bin:
        candidate = Path(env_bin)
        if candidate.is_file():
            return candidate

    exe_names = (
        ("conflict_cone_s0.exe", "conflict_cone_s0")
        if os.name == "nt"
        else ("conflict_cone_s0", "conflict_cone_s0.exe")
    )

    search_roots: list[Path] = []
    if repo_root is not None:
        search_roots.append(Path(repo_root).resolve())
    pkg_root = Path(__file__).resolve().parents[2]
    if pkg_root not in search_roots:
        search_roots.append(pkg_root)

    for root in search_roots:
        crate_dir = root / "fractalpus-native" / "conflict_cone_s0"
        for base_dir in (crate_dir / "build", crate_dir):
            for name in exe_names:
                candidate = base_dir / name
                if candidate.is_file():
                    return candidate
    return None


def _invoke_conflict_cone_s0(
    payload: dict[str, Any],
    repo_root: Path | None = None,
    timeout_s: float = 5.0,
) -> dict[str, Any] | None:
    """Invoke the ``conflict_cone_s0`` Blood S0 binary over stdin/stdout JSON."""
    if os.environ.get("FRACTALPUS_CONFLICT_CONE_S0_DISABLE") == "1":
        return None
    binary = resolve_conflict_cone_s0_binary(repo_root)
    if binary is None:
        return None
    try:
        proc = subprocess.run(
            [str(binary)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    stdout = (proc.stdout or "").strip()
    if not stdout:
        return None
    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


# ---------------------------------------------------------------------------
# Public API 2: analyze_conflict_cones
# ---------------------------------------------------------------------------


def analyze_conflict_cones(
    repo_path: str | Path,
    lanes: list[dict[str, Any]],
    *,
    exclude_tests: bool = True,
    max_depth: int = 3,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Compute per-lane transitive AST conflict cones and cross-lane edges."""
    t0 = time.perf_counter()
    root = Path(repo_path).resolve()
    walked, file_stats = _walk_source_files_with_stats(root, exclude_tests=exclude_tests)
    all_walked_files = [rel for rel, _, _ in walked]

    norm_lanes = _normalize_lanes(lanes)
    lane_files: dict[str, set[str]] = {}
    file_to_lanes: dict[str, list[str]] = defaultdict(list)
    focus_files: set[str] = set()

    for lane_name, globs in norm_lanes:
        matched = {f for f in all_walked_files if any(_match_glob(f, g) for g in globs)}
        lane_files[lane_name] = matched
        focus_files.update(matched)
        for f in matched:
            file_to_lanes[f].append(lane_name)

    graph = build_symbol_graph(
        root,
        exclude_tests=exclude_tests,
        focus_files=focus_files,
        max_depth=max_depth,
        _walked=walked,
        _file_stats=file_stats,
        emit_ledger=False,
    )
    files_data: dict[str, dict[str, Any]] = graph["files"]
    reverse_edges: dict[str, list[dict[str, Any]]] = graph["reverse_edges"]

    native_result: dict[str, Any] | None = None
    if os.environ.get("FRACTALPUS_CONFLICT_CONE_S0_DISABLE") != "1":
        native_lanes = [
            {"lane": lane_name, "files": sorted(lane_files[lane_name])}
            for lane_name, _globs in norm_lanes
        ]
        native_reverse_edges = [
            {
                "target_file": target_file,
                "source_file": rev["source_file"],
                "symbols": list(rev.get("symbols", [])),
                "edge_type": rev.get("edge_type", "import"),
            }
            for target_file, revs in sorted(reverse_edges.items())
            for rev in revs
        ]
        native_result = _invoke_conflict_cone_s0(
            {
                "op": "conflict_cones",
                "lanes": native_lanes,
                "reverse_edges": native_reverse_edges,
                "max_depth": max_depth,
            },
            repo_root=root,
        )

    if (
        native_result is not None
        and native_result.get("ok") is True
        and isinstance(native_result.get("direct_glob_overlaps"), list)
        and isinstance(native_result.get("cross_lane_symbol_edges"), list)
        and isinstance(native_result.get("conflict_pairs"), list)
        and isinstance(native_result.get("cones"), list)
    ):
        direct_glob_overlaps = native_result["direct_glob_overlaps"]
        global_edges = native_result["cross_lane_symbol_edges"]
        conflict_pairs = native_result["conflict_pairs"]
        raw_cones_by_name = {
            c.get("lane"): c for c in native_result["cones"] if isinstance(c, dict)
        }
        cones = []
        for lane_name, globs in norm_lanes:
            owned = lane_files[lane_name]
            nc = raw_cones_by_name.get(lane_name, {})
            exported_symbols = []
            for f in sorted(owned):
                finfo = files_data[f]
                sym_kind_map = {s["name"]: s["kind"] for s in finfo["symbols"]}
                for sym_name in finfo["exports"]:
                    exported_symbols.append(
                        {
                            "file": f,
                            "symbol": sym_name,
                            "kind": sym_kind_map.get(sym_name, "export"),
                            "language": finfo["language"],
                        }
                    )
            score = round(float(nc.get("risk_score", 0.0)), 2)
            cones.append(
                {
                    "lane": lane_name,
                    "owned_globs": globs,
                    "matched_files": sorted(owned),
                    "exported_symbols": exported_symbols,
                    "imported_by_files": list(nc.get("imported_by_files", [])),
                    "transitive_cone_files": list(nc.get("transitive_cone_files", [])),
                    "cross_lane_symbol_edges": list(nc.get("cross_lane_symbol_edges", [])),
                    "risk_score": score,
                    "risk_band": nc.get("risk_band", _risk_band(score)),
                    "recommended_split_or_facade": nc.get(
                        "recommended_split_or_facade",
                        "Disjoint: safe for parallel dispatch",
                    ),
                }
            )
        max_risk = round(
            float(
                native_result.get(
                    "max_risk_score",
                    max((c["risk_score"] for c in cones), default=0.0),
                )
            ),
            2,
        )
        overall_band = native_result.get("overall_risk_band", _risk_band(max_risk))
        safe = bool(
            native_result.get(
                "safe_for_parallel_dispatch",
                len(direct_glob_overlaps) == 0 and len(global_edges) == 0,
            )
        )
    else:
        direct_glob_overlaps: list[dict[str, Any]] = [
            {"file": f, "lanes": sorted(set(owners))}
            for f, owners in sorted(file_to_lanes.items())
            if len(set(owners)) >= 2
        ]

        # BFS reverse-dependency cone per lane
        global_edges: list[dict[str, Any]] = []
        seen_global_edge_keys: set[tuple[str, str, str, str, int]] = set()
        lane_cones_raw: dict[str, dict[str, Any]] = {}

        for lane_name, globs in norm_lanes:
            owned = lane_files[lane_name]
            # BFS over reverse_edges starting from owned files
            # Queue items: (current_file, depth, origin_owned_file, first_hop_symbols, edge_type)
            visited_depth: dict[str, int] = {}
            queue: deque[tuple[str, int, str, list[str], str]] = deque()

            for f in sorted(owned):
                for rev in reverse_edges.get(f, []):
                    src = rev["source_file"]
                    if src in owned:
                        continue
                    if src not in visited_depth or visited_depth[src] > 1:
                        visited_depth[src] = 1
                        queue.append((src, 1, f, list(rev["symbols"]), rev["edge_type"]))

            imported_by: set[str] = set()
            transitive_cone: set[str] = set()
            lane_outgoing_edges: list[dict[str, Any]] = []

            while queue:
                curr, depth, origin_file, syms, etype = queue.popleft()
                imported_by.add(curr)
                transitive_cone.add(curr)

                # Check if curr belongs to another lane
                for other_lane in file_to_lanes.get(curr, []):
                    if other_lane == lane_name:
                        continue
                    key = (lane_name, other_lane, curr, origin_file, depth)
                    edge = {
                        "from_lane": lane_name,
                        "to_lane": other_lane,
                        "source_file": curr,
                        "target_file": origin_file,
                        "symbols": sorted(set(syms)),
                        "edge_type": etype if depth == 1 else f"transitive_{etype}",
                        "depth": depth,
                    }
                    lane_outgoing_edges.append(edge)
                    if key not in seen_global_edge_keys:
                        seen_global_edge_keys.add(key)
                        global_edges.append(edge)

                if depth < max_depth:
                    for rev in reverse_edges.get(curr, []):
                        nxt = rev["source_file"]
                        if nxt in owned:
                            continue
                        next_depth = depth + 1
                        if nxt not in visited_depth or visited_depth[nxt] > next_depth:
                            visited_depth[nxt] = next_depth
                            queue.append((nxt, next_depth, origin_file, syms, etype))

            exported_symbols: list[dict[str, Any]] = []
            for f in sorted(owned):
                finfo = files_data[f]
                sym_kind_map = {s["name"]: s["kind"] for s in finfo["symbols"]}
                for sym_name in finfo["exports"]:
                    exported_symbols.append(
                        {
                            "file": f,
                            "symbol": sym_name,
                            "kind": sym_kind_map.get(sym_name, "export"),
                            "language": finfo["language"],
                        }
                    )

            lane_cones_raw[lane_name] = {
                "lane": lane_name,
                "owned_globs": globs,
                "matched_files": sorted(owned),
                "exported_symbols": exported_symbols,
                "imported_by_files": sorted(imported_by),
                "transitive_cone_files": sorted(transitive_cone),
                "outgoing_edges": lane_outgoing_edges,
            }

        # Attach incoming + outgoing cross-lane edges to each lane and score risk
        cones: list[dict[str, Any]] = []
        pair_map: dict[tuple[str, str], dict[str, Any]] = {}

        for ov in direct_glob_overlaps:
            owners = ov["lanes"]
            for i in range(len(owners)):
                for j in range(i + 1, len(owners)):
                    pair_key = (owners[i], owners[j])
                    p = pair_map.setdefault(
                        pair_key,
                        {
                            "lane_a": owners[i],
                            "lane_b": owners[j],
                            "direct_overlaps": [],
                            "symbol_edges": [],
                            "max_depth_seen": 0,
                            "risk_score": 0.0,
                        },
                    )
                    p["direct_overlaps"].append(ov["file"])

        for edge in global_edges:
            pair_key = tuple(sorted((edge["from_lane"], edge["to_lane"])))
            p = pair_map.setdefault(
                pair_key,  # type: ignore[arg-type]
                {
                    "lane_a": pair_key[0],
                    "lane_b": pair_key[1],
                    "direct_overlaps": [],
                    "symbol_edges": [],
                    "max_depth_seen": 0,
                    "risk_score": 0.0,
                },
            )
            p["symbol_edges"].append(edge)
            p["max_depth_seen"] = max(p["max_depth_seen"], edge["depth"])

        for p in pair_map.values():
            score = 50.0 * len(p["direct_overlaps"])
            for e in p["symbol_edges"]:
                if e["depth"] == 1:
                    score += 25.0 + 3.0 * min(len(e["symbols"]), 5)
                else:
                    score += 15.0 / max(e["depth"], 1)
            p["risk_score"] = round(min(100.0, score), 2)

        for lane_name, _globs in norm_lanes:
            raw = lane_cones_raw[lane_name]
            lane_overlaps = [
                ov["file"] for ov in direct_glob_overlaps if lane_name in ov["lanes"]
            ]
            lane_edges = [
                e
                for e in global_edges
                if e["from_lane"] == lane_name or e["to_lane"] == lane_name
            ]

            score = 0.0
            score += 50.0 * len(lane_overlaps)
            for e in lane_edges:
                if e["depth"] == 1:
                    score += 25.0 + 3.0 * min(len(e["symbols"]), 5)
                else:
                    score += 15.0 / max(e["depth"], 1)
            if score > 0.0 and raw["imported_by_files"]:
                score += min(10.0, 0.5 * len(raw["imported_by_files"]))
            score = round(min(100.0, score), 2)

            if lane_overlaps:
                rec = (
                    f"Split overlapping files {lane_overlaps[:3]} into disjoint lane globs "
                    f"or merge coupled lanes"
                )
            elif lane_edges:
                d1_edges = [e for e in lane_edges if e["depth"] == 1]
                if d1_edges:
                    top = d1_edges[0]
                    syms_preview = top["symbols"][:4] or ["<module>"]
                    rec = (
                        f"Freeze compatibility facade on {top['target_file']} for symbols "
                        f"{syms_preview} or sequence {top['from_lane']} before {top['to_lane']}"
                    )
                else:
                    top = lane_edges[0]
                    rec = (
                        f"Sequence {top['from_lane']} before {top['to_lane']} or stabilize "
                        f"transitive contract between {top['target_file']} and {top['source_file']}"
                    )
            else:
                rec = "Disjoint: safe for parallel dispatch"

            cones.append(
                {
                    "lane": lane_name,
                    "owned_globs": raw["owned_globs"],
                    "matched_files": raw["matched_files"],
                    "exported_symbols": raw["exported_symbols"],
                    "imported_by_files": raw["imported_by_files"],
                    "transitive_cone_files": raw["transitive_cone_files"],
                    "cross_lane_symbol_edges": lane_edges,
                    "risk_score": score,
                    "risk_band": _risk_band(score),
                    "recommended_split_or_facade": rec,
                }
            )

        conflict_pairs = sorted(
            pair_map.values(),
            key=lambda p: (-p["risk_score"], p["lane_a"], p["lane_b"]),
        )
        max_risk = max((c["risk_score"] for c in cones), default=0.0)
        overall_band = _risk_band(max_risk)
        safe = len(direct_glob_overlaps) == 0 and len(global_edges) == 0
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    if safe:
        summary = (
            f"Safe for parallel dispatch: {len(cones)} lanes analyzed across "
            f"{graph['files_indexed']} files with 0 glob overlaps and 0 cross-lane symbol edges."
        )
    else:
        summary = (
            f"Conflict risk={overall_band.upper()} (max={max_risk}): "
            f"{len(direct_glob_overlaps)} direct glob overlap(s), "
            f"{len(global_edges)} cross-lane symbol edge(s) across {len(cones)} lanes."
        )

    if emit_ledger:
        _emit_architect_decision_effect(
            action="analyze_conflict_cones",
            consumer_id="org_bus.pre_dispatch_safety_gate",
            activation_mechanism="fractalpus.architect.ast_conflict_cones:analyze_conflict_cones",
            before=f"unchecked_lanes:count={len(cones)}",
            after=(
                f"cones_analyzed:safe={safe},risk={overall_band},"
                f"max_risk={max_risk},overlaps={len(direct_glob_overlaps)},edges={len(global_edges)}"
            ),
            receipt_id=f"conflict_cones:{root.name}:lanes={len(cones)}:risk={max_risk}",
            effective=True,
            ops_dir=root / ".ops",
            detail={
                "lanes_analyzed": len(cones),
                "files_indexed": graph["files_indexed"],
                "direct_glob_overlaps": len(direct_glob_overlaps),
                "cross_lane_symbol_edges": len(global_edges),
                "max_risk_score": max_risk,
                "overall_risk_band": overall_band,
                "safe_for_parallel_dispatch": safe,
            },
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "repo_root": graph["repo_root"],
        "elapsed_ms": elapsed_ms,
        "files_indexed": graph["files_indexed"],
        "languages": graph["languages"],
        "lanes_analyzed": len(cones),
        "direct_glob_overlaps": direct_glob_overlaps,
        "cross_lane_symbol_edges": global_edges,
        "conflict_pairs": conflict_pairs,
        "max_risk_score": max_risk,
        "overall_risk_band": overall_band,
        "safe_for_parallel_dispatch": safe,
        "cones": cones,
        "summary": summary,
    }


compute_conflict_cones = analyze_conflict_cones


# ---------------------------------------------------------------------------
# Public API 3: Formatter & CLI
# ---------------------------------------------------------------------------


def format_conflict_cones_summary(report: dict[str, Any]) -> str:
    """Format a human-readable summary of the AST conflict cone report."""
    lines = [
        f"AST Conflict Cones ({report['files_indexed']} files, {report['elapsed_ms']} ms)",
        f"  Status: {'SAFE' if report['safe_for_parallel_dispatch'] else 'CONFLICT'} "
        f"| Risk: {report['overall_risk_band'].upper()} ({report['max_risk_score']})",
        f"  Direct overlaps: {len(report['direct_glob_overlaps'])} "
        f"| Cross-lane symbol edges: {len(report['cross_lane_symbol_edges'])}",
    ]
    for cone in report.get("cones", []):
        lines.append(
            f"  - Lane [{cone['lane']}]: files={len(cone['matched_files'])}, "
            f"exports={len(cone['exported_symbols'])}, "
            f"cone={len(cone['transitive_cone_files'])}, "
            f"risk={cone['risk_score']} ({cone['risk_band']})"
        )
        lines.append(f"      -> {cone['recommended_split_or_facade']}")
    return "\n".join(lines)


def _load_lanes_arg(raw_arg: str) -> list[dict[str, Any]]:
    """Parse --lanes from inline JSON or a JSON file path."""
    text = raw_arg.strip()
    data: Any
    if text.startswith("[") or text.startswith("{"):
        data = json.loads(text)
    else:
        p = Path(text)
        data = json.loads(p.read_text(encoding="utf-8"))

    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        if isinstance(data.get("lanes"), list):
            return data["lanes"]
        if isinstance(data.get("conversations"), list):
            return data["conversations"]
    raise ValueError(
        "Lanes JSON must be a list of lane objects, or a dict with 'lanes' or 'conversations'."
    )


_MISNAMED_GLOB_KEYS: tuple[str, ...] = ("files", "paths", "globs")


def _validate_lanes_schema(lanes: list[dict[str, Any]]) -> str | None:
    """Validate lane dicts for misnamed glob keys (e.g. 'files', 'paths', 'globs')."""
    for idx, item in enumerate(lanes):
        if not isinstance(item, dict):
            continue
        slot = str(
            item.get("lane")
            or item.get("slot")
            or item.get("name")
            or f"lane-{idx + 1}"
        )
        for bad_key in _MISNAMED_GLOB_KEYS:
            if bad_key in item:
                return (
                    f"Invalid lane '{slot}': unknown key '{bad_key}' — "
                    f"use 'owned_globs' instead."
                )
    return None


def main(argv: list[str] | None = None, prog: str | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog=prog or "python -m fractalpus.architect.ast_conflict_cones",
        description="Polyglot symbol-level AST conflict cone predictor.",
    )
    parser.add_argument("--repo", default=".", help="Repository root path (default: .)")
    parser.add_argument(
        "--lanes",
        required=True,
        help="Inline JSON or path to JSON file defining lanes/conversations.",
    )
    parser.add_argument(
        "--max-depth",
        type=int,
        default=3,
        help="Maximum transitive reverse-dependency depth (default: 3).",
    )
    parser.add_argument(
        "--include-tests",
        action="store_true",
        help="Include test directories and test files in the symbol graph.",
    )
    parser.add_argument(
        "--allow-empty-lanes",
        action="store_true",
        help="Allow non-read-only lanes whose owned_globs match 0 files (e.g. brand-new file creation).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit full JSON report to stdout.",
    )
    parser.add_argument(
        "--fail-on-risk",
        type=float,
        default=None,
        help="Exit with code 2 if max_risk_score >= threshold or direct overlaps exist.",
    )
    args = parser.parse_args(argv)

    try:
        lanes = _load_lanes_arg(args.lanes)
    except Exception as exc:
        print(f"error: invalid --lanes input: {exc}", file=sys.stderr)
        return 1

    schema_err = _validate_lanes_schema(lanes)
    if schema_err is not None:
        print(f"error: {schema_err}", file=sys.stderr)
        return 2

    report = analyze_conflict_cones(
        args.repo,
        lanes,
        exclude_tests=not args.include_tests,
        max_depth=max(1, args.max_depth),
    )

    if not args.allow_empty_lanes:
        read_only_by_slot: dict[str, bool] = {}
        for idx, item in enumerate(lanes):
            if not isinstance(item, dict):
                continue
            slot = str(
                item.get("lane")
                or item.get("slot")
                or item.get("name")
                or f"lane-{idx + 1}"
            )
            read_only_by_slot[slot] = bool(item.get("read_only"))
        for cone in report.get("cones", []):
            slot = str(cone.get("lane") or "")
            if read_only_by_slot.get(slot, False):
                continue
            if not cone.get("matched_files"):
                print(
                    f"error: Lane '{slot}' matched 0 files for owned_globs={cone.get('owned_globs', [])} "
                    "(pass --allow-empty-lanes if creating brand-new files).",
                    file=sys.stderr,
                )
                return 2

    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_conflict_cones_summary(report))

    if args.fail_on_risk is not None:
        if report["max_risk_score"] >= args.fail_on_risk or report["direct_glob_overlaps"]:
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
