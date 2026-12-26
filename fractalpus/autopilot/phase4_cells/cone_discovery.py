"""Repo source discovery and 1-hop reverse-dependency cone (``Cone_1(delta)``)."""

from __future__ import annotations

import ast
import os
from pathlib import Path
import posixpath
import re
from typing import Sequence

from fractalpus.autopilot.phase4_cells._shared import (
    _ALL_EXTS,
    _GO_MOD_MODULE_RE,
    _RS_MOD_DECL_RE,
    _SKIP_DIRS,
    _TS_EXT_ORDER,
    _TS_IMPORT_FROM_RE,
    _TS_REEXPORT_FROM_RE,
    _detect_lang,
    _facade_attr,
    _norm_rel,
)
from fractalpus.autopilot.phase4_cells.syntax_scanners import (
    _split_top_level_commas,
    _strip_comments_and_strings,
)


def _walk_repo_source_files(repo_root: Path) -> list[str]:
    files: list[str] = []
    if not repo_root.is_dir():
        return files
    root_str = str(repo_root)
    for dirpath, dirnames, filenames in os.walk(root_str, topdown=True):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for fname in sorted(filenames):
            ext = os.path.splitext(fname)[1].lower()
            if ext not in _ALL_EXTS:
                continue
            abs_p = Path(dirpath) / fname
            rel = os.path.relpath(str(abs_p), root_str).replace("\\", "/")
            files.append(rel)
    return files


def _build_py_module_index(file_set: set[str]) -> dict[str, str]:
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


def _resolve_py_import(
    importing_file: str,
    module: str | None,
    level: int,
    py_index: dict[str, str],
) -> str | None:
    if level > 0:
        parts = importing_file.split("/")
        pkg_parts = parts[:-1]
        up = level - 1
        if up > len(pkg_parts):
            return None
        base_parts = pkg_parts[: len(pkg_parts) - up] if up > 0 else pkg_parts
        full_mod = ".".join(base_parts + module.split(".")) if module else ".".join(base_parts)
        return py_index.get(full_mod)
    if not module:
        return None
    return py_index.get(module)


def _resolve_ts_specifier(importing_file: str, specifier: str, file_set: set[str]) -> str | None:
    if not specifier.startswith("."):
        return None
    base_dir = posixpath.dirname(importing_file)
    joined = posixpath.normpath(posixpath.join(base_dir, specifier))
    if joined in file_set:
        return joined
    # Handle .js -> .ts ESM mapping
    stem, ext = posixpath.splitext(joined)
    if ext in (".js", ".mjs", ".cjs"):
        for cand_ext in _TS_EXT_ORDER:
            cand = stem + cand_ext
            if cand in file_set:
                return cand
    for cand_ext in _TS_EXT_ORDER:
        cand = joined + cand_ext
        if cand in file_set:
            return cand
    for cand_ext in _TS_EXT_ORDER:
        cand = posixpath.join(joined, "index" + cand_ext)
        if cand in file_set:
            return cand
    return None


def _resolve_rs_mod_path(importing_file: str, mod_segments: Sequence[str], file_set: set[str]) -> str | None:
    if not mod_segments:
        return None
    parts = list(mod_segments)
    base_prefix = "src" if any(f.startswith("src/") for f in file_set if f.endswith(".rs")) else ""
    candidates: list[str] = []
    if base_prefix:
        rel_join = "/".join([base_prefix, *parts])
        candidates.extend([f"{rel_join}.rs", f"{rel_join}/mod.rs"])
    rel_join_root = "/".join(parts)
    candidates.extend([f"{rel_join_root}.rs", f"{rel_join_root}/mod.rs"])
    # Relative to importing file's directory
    imp_dir = posixpath.dirname(importing_file)
    if imp_dir:
        rel_dir = posixpath.join(imp_dir, *parts)
        candidates.extend([f"{rel_dir}.rs", f"{rel_dir}/mod.rs"])
    for cand in candidates:
        norm = posixpath.normpath(cand)
        if norm in file_set:
            return norm
    return None


def _read_go_module_prefix(repo_root: Path) -> str | None:
    go_mod = repo_root / "go.mod"
    if not go_mod.is_file():
        return None
    try:
        text = go_mod.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = _GO_MOD_MODULE_RE.search(text)
    return m.group(1).strip().strip('"') if m else None


def _extract_go_imports_from_source(source: str) -> list[tuple[str, str]]:
    """Return list of ``(alias, import_path)`` tuples from Go source."""
    results: list[tuple[str, str]] = []
    lines = source.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("//"):
            i += 1
            continue
        m_single = re.match(r'^import\s+(?:([A-Za-z_.][A-Za-z0-9_]*)\s+)?"([^"]+)"', stripped)
        if m_single:
            results.append((m_single.group(1) or "", m_single.group(2)))
            i += 1
            continue
        if re.match(r"^import\s*\(", stripped):
            i += 1
            while i < len(lines):
                inner = lines[i].strip()
                if inner.startswith(")"):
                    break
                if not inner or inner.startswith("//"):
                    i += 1
                    continue
                m_item = re.match(r'^(?:([A-Za-z_.][A-Za-z0-9_]*)\s+)?"([^"]+)"', inner)
                if m_item:
                    results.append((m_item.group(1) or "", m_item.group(2)))
                i += 1
        i += 1
    return results


def _resolve_go_import_dir(import_path: str, go_mod_prefix: str | None) -> str | None:
    if not go_mod_prefix:
        return None
    prefix = go_mod_prefix.rstrip("/")
    if import_path == prefix:
        return ""
    if import_path.startswith(prefix + "/"):
        return import_path[len(prefix) + 1 :].strip("/")
    return None


def _extract_rs_use_targets(
    rel_path: str, expr: str, file_set: set[str]
) -> tuple[set[str], list[tuple[str, str, str]]]:
    """Parse a Rust ``use`` expression into target files and ``(mod_alias_or_file, sym, local)`` tuples."""
    deps: set[str] = set()
    items: list[tuple[str, str, str]] = []  # (target_file, orig_sym, local_name)
    cleaned = re.sub(r"\s+", " ", expr.strip())
    if not cleaned.startswith("crate::"):
        return deps, items
    rest = cleaned[len("crate::") :].strip()
    if "{" in rest and rest.endswith("}"):
        prefix_part, brace_part = rest.split("{", 1)
        prefix_segs = [s.strip() for s in prefix_part.rstrip(":").split("::") if s.strip()]
        inner = brace_part[:-1]
        tgt = _resolve_rs_mod_path(rel_path, prefix_segs, file_set) if prefix_segs else None
        if tgt:
            deps.add(tgt)
        for part in _split_top_level_commas(inner):
            p = part.strip()
            if not p or p == "*" or "{" in p:
                continue
            if " as " in p:
                orig, alias = [x.strip() for x in p.split(" as ", 1)]
            else:
                orig = alias = p
            if orig == "self" and prefix_segs:
                if tgt:
                    items.append((tgt, "", alias if alias != "self" else prefix_segs[-1]))
            elif tgt and "::" not in orig:
                items.append((tgt, orig, alias))
            elif "::" in orig:
                sub_segs = prefix_segs + [s.strip() for s in orig.split("::") if s.strip()]
                if len(sub_segs) >= 2:
                    sub_tgt = _resolve_rs_mod_path(rel_path, sub_segs[:-1], file_set)
                    if sub_tgt:
                        deps.add(sub_tgt)
                        items.append((sub_tgt, sub_segs[-1], alias))
    else:
        if " as " in rest:
            path_part, alias = [x.strip() for x in rest.split(" as ", 1)]
        else:
            path_part, alias = rest, ""
        segs = [s.strip() for s in path_part.split("::") if s.strip()]
        if len(segs) >= 1:
            # First check if the full path is itself a module (e.g. `use crate::math;`)
            mod_tgt = _resolve_rs_mod_path(rel_path, segs, file_set)
            if mod_tgt:
                deps.add(mod_tgt)
                items.append((mod_tgt, "", alias or segs[-1]))
            elif len(segs) >= 2:
                tgt = _resolve_rs_mod_path(rel_path, segs[:-1], file_set)
                if tgt:
                    deps.add(tgt)
                    sym = segs[-1]
                    if sym != "*":
                        items.append((tgt, sym, alias or sym))
    return deps, items


def _extract_file_imports(
    rel_path: str,
    source: str,
    file_set: set[str],
    py_index: dict[str, str],
    go_mod_prefix: str | None = None,
) -> set[str]:
    lang = _detect_lang(rel_path)
    deps: set[str] = set()
    if lang == "python":
        try:
            tree = ast.parse(source, filename=rel_path)
        except SyntaxError:
            return deps
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    tgt = py_index.get(alias.name)
                    if tgt:
                        deps.add(tgt)
            elif isinstance(node, ast.ImportFrom):
                tgt = _resolve_py_import(rel_path, node.module, node.level, py_index)
                if tgt:
                    deps.add(tgt)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    sub_mod = f"{node.module}.{alias.name}" if node.module else alias.name
                    sub_tgt = _resolve_py_import(rel_path, sub_mod, node.level, py_index)
                    if sub_tgt:
                        deps.add(sub_tgt)
    elif lang == "typescript":
        for m in _TS_IMPORT_FROM_RE.finditer(source):
            tgt = _resolve_ts_specifier(rel_path, m.group(2), file_set)
            if tgt:
                deps.add(tgt)
        for m in _TS_REEXPORT_FROM_RE.finditer(source):
            tgt = _resolve_ts_specifier(rel_path, m.group(2), file_set)
            if tgt:
                deps.add(tgt)
    elif lang == "rust":
        stripped_src = _strip_comments_and_strings(source, lang="rust")
        for m_use in re.finditer(r"(?:^|\n)\s*(?:pub(?:\([^)]*\))?\s+)?use\s+([^;]+);", stripped_src):
            use_deps, _ = _extract_rs_use_targets(rel_path, m_use.group(1), file_set)
            deps.update(use_deps)
        for line in stripped_src.splitlines():
            m_mod = _RS_MOD_DECL_RE.match(line)
            if m_mod:
                tgt = _resolve_rs_mod_path(rel_path, [m_mod.group(1)], file_set)
                if tgt:
                    deps.add(tgt)
    elif lang == "go":
        # Same-directory Go files share package scope
        my_dir = posixpath.dirname(rel_path)
        for other in file_set:
            if other != rel_path and other.endswith(".go") and posixpath.dirname(other) == my_dir:
                deps.add(other)
        # Cross-package internal Go imports via go.mod module prefix
        if go_mod_prefix:
            for _alias, imp_path in _extract_go_imports_from_source(source):
                imp_dir = _resolve_go_import_dir(imp_path, go_mod_prefix)
                if imp_dir is not None:
                    for other in file_set:
                        if other.endswith(".go") and posixpath.dirname(other) == imp_dir:
                            deps.add(other)
    deps.discard(rel_path)
    return deps


def discover_cone_1(repo_root: Path, changed_files: Sequence[str]) -> tuple[list[str], dict[str, set[str]]]:
    """Compute ``Cone_1(delta)``: changed files plus 1-hop reverse-dependency importers."""
    norm_changed = sorted({_norm_rel(f) for f in changed_files if _norm_rel(f)})
    walk_fn = _facade_attr("_walk_repo_source_files", _walk_repo_source_files)
    extract_fn = _facade_attr("_extract_file_imports", _extract_file_imports)
    all_files = walk_fn(repo_root)
    file_set = set(all_files) | set(norm_changed)
    py_index = _build_py_module_index(file_set)
    go_mod_prefix = _read_go_module_prefix(repo_root)

    forward: dict[str, set[str]] = {}
    reverse: dict[str, set[str]] = {}

    for rel in all_files:
        full = repo_root / rel
        try:
            src = full.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        deps = extract_fn(rel, src, file_set, py_index, go_mod_prefix=go_mod_prefix)
        forward[rel] = deps
        for dep in deps:
            reverse.setdefault(dep, set()).add(rel)

    cone: set[str] = set(norm_changed)
    for f in norm_changed:
        cone.update(reverse.get(f, ()))
        # Go same-package peers
        if f.endswith(".go"):
            f_dir = posixpath.dirname(f)
            for other in all_files:
                if other.endswith(".go") and posixpath.dirname(other) == f_dir:
                    cone.add(other)

    return sorted(cone), forward


__all__ = [
    "_build_py_module_index",
    "_extract_file_imports",
    "_extract_go_imports_from_source",
    "_extract_rs_use_targets",
    "_read_go_module_prefix",
    "_resolve_go_import_dir",
    "_resolve_py_import",
    "_resolve_rs_mod_path",
    "_resolve_ts_specifier",
    "_walk_repo_source_files",
    "discover_cone_1",
]
