"""Core source-walker and Python/TS/JS/Rust/Go AST extractors (Strangler-Fig of ast_conflict_cones)."""

from __future__ import annotations

import ast
import fnmatch
import os
import posixpath
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from fractalpus.architect._source_paths import _path_within_root
from fractalpus.architect.contention_radar import (
    EXT_TO_LANG,
    MAX_FILE_BYTES,
    SKIP_DIRS,
    TEST_DIRS,
    TEST_FILE_PATTERNS,
)
from fractalpus.native_cutover.blood_s0_fastpath import (
    CANONICAL_SKIP_DIRS,
    is_canonical_skip_dir,
)

# Defensive merge so GDScript/TSCN/Blood work even if contention_radar.py lags.
_EFFECTIVE_EXT_TO_LANG: dict[str, str] = {
    **EXT_TO_LANG,
    ".gd": "gdscript",
    ".tscn": "gdscript",
    ".blood": "blood",
}
_EFFECTIVE_SKIP_DIRS: set[str] = set(SKIP_DIRS) | set(CANONICAL_SKIP_DIRS)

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
        if (import_path == d or import_path.endswith("/" + d)) and len(d) > best_len:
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
            ) and node.body:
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
        if stripped.startswith(("from ", "from\t")):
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
        elif stripped.startswith(("import ", "import\t")):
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


