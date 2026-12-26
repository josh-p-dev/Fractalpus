"""Go package cone semantic verification for Phase 4 semantic gate."""

from __future__ import annotations

import posixpath
import re
from pathlib import Path
from typing import Sequence

from ._shared import (
    _GO_FUNC_DECL_RE,
    _GO_TYPE_DECL_RE,
    _GO_VAR_CONST_RE,
    SemanticViolation,
)
from .cone_discovery import (
    _extract_go_imports_from_source,
    _read_go_module_prefix,
    _resolve_go_import_dir,
)
from .syntax_scanners import (
    _check_conflict_markers,
    _find_matching_delim,
    _scan_balanced_delimiters,
    _split_top_level_commas,
    _strip_comments_and_strings,
)


def _parse_go_param_arity(params_raw: str) -> tuple[int, int | None]:
    parts = _split_top_level_commas(params_raw)
    if not parts:
        return 0, 0
    is_variadic = any("..." in p for p in parts)
    count = len(parts)
    min_args = max(0, count - 1) if is_variadic else count
    max_args = None if is_variadic else count
    return min_args, max_args


def _verify_go_cone(
    repo_root: Path,
    go_cone_files: Sequence[str],
    all_file_set: set[str] | None = None,
) -> tuple[list[SemanticViolation], list[SemanticViolation]]:
    stage1: list[SemanticViolation] = []
    stage2: list[SemanticViolation] = []

    go_mod_prefix = _read_go_module_prefix(repo_root)
    sources: dict[str, str] = {}
    stripped_sources: dict[str, str] = {}
    pkg_funcs: dict[str, dict[str, tuple[str, int, int | None, int]]] = {}
    pkg_symbols: dict[str, set[str]] = {}
    pkg_seen: dict[str, dict[str, tuple[str, int]]] = {}

    files_to_scan: set[str] = set(go_cone_files)
    queue: list[str] = list(go_cone_files)
    seen: set[str] = set()
    known_files = set(all_file_set) if all_file_set is not None else set(go_cone_files)

    while queue:
        rel = queue.pop(0)
        if rel in seen:
            continue
        seen.add(rel)
        full = repo_root / rel
        if not full.is_file():
            continue
        src = full.read_text(encoding="utf-8", errors="replace")
        sources[rel] = src
        stripped_src = _strip_comments_and_strings(src, lang="go")
        stripped_sources[rel] = stripped_src
        if rel in files_to_scan:
            cm_viols = _check_conflict_markers(rel, src)
            if cm_viols:
                stage1.extend(cm_viols)
                continue
            delim_viols = _scan_balanced_delimiters(rel, src, lang="go")
            if delim_viols:
                stage1.extend(delim_viols)
                continue

        pkg_dir = posixpath.dirname(rel)
        seen_map = pkg_seen.setdefault(pkg_dir, {})
        func_map = pkg_funcs.setdefault(pkg_dir, {})
        sym_set = pkg_symbols.setdefault(pkg_dir, set())

        lines = src.splitlines()
        in_const_var_block = False
        for lineno, line in enumerate(lines, start=1):
            stripped_line = line.strip()
            if in_const_var_block:
                if stripped_line.startswith(")"):
                    in_const_var_block = False
                    continue
                if stripped_line and not stripped_line.startswith("//"):
                    m_blk = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\b", stripped_line)
                    if m_blk:
                        vname = m_blk.group(1)
                        if vname != "_":
                            sym_set.add(vname)
                            if vname in seen_map and rel in files_to_scan:
                                prev_file, prev_line = seen_map[vname]
                                stage1.append(
                                    SemanticViolation(
                                        stage="symbol_binding",
                                        severity="ERROR",
                                        file_path=rel,
                                        symbol=vname,
                                        message=f"Duplicate Go const/var '{vname}' (first in {prev_file}:{prev_line})",
                                        line=lineno,
                                    )
                                )
                            seen_map[vname] = (rel, lineno)
                continue
            if not line or line[0].isspace():
                continue
            if re.match(r"^(?:const|var)\s*\(", stripped_line):
                if ")" not in stripped_line:
                    in_const_var_block = True
                continue
            m_fn = _GO_FUNC_DECL_RE.match(line)
            if m_fn:
                fname = m_fn.group(1)
                if fname != "_":
                    sym_set.add(fname)
                if fname != "init" and fname != "_" and fname in seen_map and rel in files_to_scan:
                    prev_file, prev_line = seen_map[fname]
                    stage1.append(
                        SemanticViolation(
                            stage="symbol_binding",
                            severity="ERROR",
                            file_path=rel,
                            symbol=fname,
                            message=f"Duplicate Go func '{fname}' (first in {prev_file}:{prev_line})",
                            line=lineno,
                        )
                    )
                if fname != "init" and fname != "_":
                    seen_map[fname] = (rel, lineno)
                min_a, max_a = _parse_go_param_arity(m_fn.group(2))
                func_map[fname] = (rel, min_a, max_a, lineno)
                continue
            m_type = _GO_TYPE_DECL_RE.match(line)
            if m_type:
                tname = m_type.group(1)
                sym_set.add(tname)
                if tname in seen_map and rel in files_to_scan:
                    prev_file, prev_line = seen_map[tname]
                    stage1.append(
                        SemanticViolation(
                            stage="symbol_binding",
                            severity="ERROR",
                            file_path=rel,
                            symbol=tname,
                            message=f"Duplicate Go type '{tname}' (first in {prev_file}:{prev_line})",
                            line=lineno,
                        )
                    )
                seen_map[tname] = (rel, lineno)
                continue
            m_vc = _GO_VAR_CONST_RE.match(line)
            if m_vc:
                vname = m_vc.group(1)
                if vname != "_":
                    sym_set.add(vname)
                    if vname in seen_map and rel in files_to_scan:
                        prev_file, prev_line = seen_map[vname]
                        stage1.append(
                            SemanticViolation(
                                stage="symbol_binding",
                                severity="ERROR",
                                file_path=rel,
                                symbol=vname,
                                message=f"Duplicate Go const/var '{vname}' (first in {prev_file}:{prev_line})",
                                line=lineno,
                            )
                        )
                    seen_map[vname] = (rel, lineno)

        # Enqueue imported internal Go package files
        if rel in files_to_scan and go_mod_prefix:
            for _alias, imp_path in _extract_go_imports_from_source(src):
                imp_dir = _resolve_go_import_dir(imp_path, go_mod_prefix)
                if imp_dir is not None:
                    for other in known_files:
                        if other.endswith(".go") and posixpath.dirname(other) == imp_dir and other not in seen:
                            queue.append(other)

    # Check call-site arity & deleted callee within same Go package AND imported internal packages
    for rel in go_cone_files:
        src = sources.get(rel)
        stripped_src = stripped_sources.get(rel)
        if src is None or stripped_src is None:
            continue
        pkg_dir = posixpath.dirname(rel)
        func_map = pkg_funcs.get(pkg_dir, {})

        def _check_go_call(fname: str, decl_file: str, min_a: int, max_a: int | None, decl_line: int, m_end: int, lineno: int) -> None:
            if rel == decl_file and lineno == decl_line:
                return
            close_pos = _find_matching_delim(stripped_src, m_end - 1, "(", ")")
            if close_pos == -1:
                return
            args = _split_top_level_commas(src[m_end:close_pos])
            if len(args) < min_a or (max_a is not None and len(args) > max_a):
                stage1.append(
                    SemanticViolation(
                        stage="signature_contract",
                        severity="ERROR",
                        file_path=rel,
                        symbol=fname,
                        message=(
                            f"Go call to '{fname}' passes {len(args)} arg(s), "
                            f"expected {min_a}"
                            + (f"..{max_a}" if max_a != min_a else "")
                        ),
                        line=lineno,
                    )
                )

        # Same-package bare calls (ignoring comments/strings)
        for fname, (decl_file, min_a, max_a, decl_line) in func_map.items():
            call_re = re.compile(rf"(?<!func\s)(?<!\.)\b{re.escape(fname)}\s*\(")
            for m in call_re.finditer(stripped_src):
                lineno = stripped_src[: m.start()].count("\n") + 1
                _check_go_call(fname, decl_file, min_a, max_a, decl_line, m.end(), lineno)

        # Imported-package qualified calls: pkg.Foo(...)
        if go_mod_prefix:
            pkg_aliases: dict[str, str] = {}
            for alias, imp_path in _extract_go_imports_from_source(src):
                imp_dir = _resolve_go_import_dir(imp_path, go_mod_prefix)
                if imp_dir is None or alias == "_":
                    continue
                local_pkg = alias if alias and alias != "." else posixpath.basename(imp_path)
                if local_pkg:
                    pkg_aliases[local_pkg] = imp_dir
            for local_pkg, target_dir in pkg_aliases.items():
                if target_dir not in pkg_symbols:
                    continue
                q_re = re.compile(rf"\b{re.escape(local_pkg)}\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(")
                for m in q_re.finditer(stripped_src):
                    sym = m.group(1)
                    lineno = stripped_src[: m.start()].count("\n") + 1
                    if sym not in pkg_symbols[target_dir]:
                        stage1.append(
                            SemanticViolation(
                                stage="deleted_callee",
                                severity="ERROR",
                                file_path=rel,
                                symbol=sym,
                                message=(
                                    f"Go call to deleted/missing symbol '{local_pkg}.{sym}' "
                                    f"(not defined in package '{target_dir}')"
                                ),
                                line=lineno,
                            )
                        )
                    elif sym in pkg_funcs.get(target_dir, {}):
                        decl_file, min_a, max_a, decl_line = pkg_funcs[target_dir][sym]
                        _check_go_call(sym, decl_file, min_a, max_a, decl_line, m.end(), lineno)

    return stage1, stage2


__all__ = [
    "_parse_go_param_arity",
    "_verify_go_cone",
]
