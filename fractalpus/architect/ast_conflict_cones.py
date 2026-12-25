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
import json
import os
import posixpath
import re
import sys
import time
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Any

from fractalpus.architect.contention_radar import (
    EXT_TO_LANG,
    MAX_FILE_BYTES,
    SCHEMA_VERSION,
    SKIP_DIRS,
    TEST_DIRS,
    TEST_FILE_PATTERNS,
)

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


def _walk_source_files(root: Path, exclude_tests: bool) -> list[tuple[str, Path, str]]:
    """Return sorted list of (posix_rel_path, abs_path, language)."""
    results: list[tuple[str, Path, str]] = []
    root_str = str(root)
    for dirpath, dirnames, filenames in os.walk(root_str, topdown=True):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in SKIP_DIRS and (not exclude_tests or d not in TEST_DIRS)
        )
        for fname in sorted(filenames):
            if exclude_tests and _is_test_file(fname):
                continue
            ext = os.path.splitext(fname)[1].lower()
            lang = EXT_TO_LANG.get(ext)
            if lang is None:
                continue
            abs_p = Path(dirpath) / fname
            rel = os.path.relpath(str(abs_p), root_str).replace("\\", "/")
            results.append((rel, abs_p, lang))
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
# Public API 1: build_symbol_graph
# ---------------------------------------------------------------------------


def build_symbol_graph(
    repo_path: str | Path,
    *,
    exclude_tests: bool = True,
    focus_files: set[str] | None = None,
    max_depth: int = 3,
    _walked: list[tuple[str, Path, str]] | None = None,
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
    walked = (
        _walked
        if _walked is not None
        else _walk_source_files(root, exclude_tests=exclude_tests)
    )
    file_set = {rel for rel, _, _ in walked}
    py_index = _build_python_module_index(file_set)
    go_dirs = _build_go_dir_index(file_set)

    files_data: dict[str, dict[str, Any]] = {}
    lang_counts: Counter[str] = Counter()
    py_texts: dict[str, str] = {}

    # Stage 1: read all files once; use fast regex for Python when focus_files is set
    for rel, abs_p, lang in walked:
        lang_counts[lang] += 1
        text = _read_bounded_text(abs_p)
        if lang == "python":
            if focus_files is not None:
                py_texts[rel] = text
                info = _extract_python_imports_fast(rel, text, py_index)
            else:
                info = _extract_python_file(rel, text, py_index)
        elif lang in ("typescript", "javascript"):
            info = _extract_ts_js_file(rel, text, lang, file_set)
        elif lang == "rust":
            info = _extract_rust_file(rel, text, file_set)
        elif lang == "go":
            info = _extract_go_file(rel, text, go_dirs)
        else:
            continue
        files_data[rel] = info

    # Stage 2: demand-driven full ast.parse on focus_files (+ reverse-cone
    # files that use module_import/submodule_import and need attribute resolution)
    if focus_files is not None and py_texts:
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
            text = py_texts.get(rel)
            if text is not None:
                files_data[rel] = _extract_python_file(rel, text, py_index)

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
    return {
        "schema_version": SCHEMA_VERSION,
        "repo_root": str(root),
        "elapsed_ms": elapsed_ms,
        "files_indexed": len(files_data),
        "languages": dict(sorted(lang_counts.items())),
        "files": files_data,
        "forward_edges": dict(forward_edges),
        "reverse_edges": dict(reverse_edges),
    }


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
# Public API 2: analyze_conflict_cones
# ---------------------------------------------------------------------------


def analyze_conflict_cones(
    repo_path: str | Path,
    lanes: list[dict[str, Any]],
    *,
    exclude_tests: bool = True,
    max_depth: int = 3,
) -> dict[str, Any]:
    """Compute per-lane transitive AST conflict cones and cross-lane edges."""
    t0 = time.perf_counter()
    root = Path(repo_path).resolve()
    walked = _walk_source_files(root, exclude_tests=exclude_tests)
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
    )
    files_data: dict[str, dict[str, Any]] = graph["files"]
    reverse_edges: dict[str, list[dict[str, Any]]] = graph["reverse_edges"]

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

    report = analyze_conflict_cones(
        args.repo,
        lanes,
        exclude_tests=not args.include_tests,
        max_depth=max(1, args.max_depth),
    )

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
