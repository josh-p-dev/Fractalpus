"""Rust polyglot cone verification for the Phase 4 semantic gate."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Sequence

from ._shared import (
    _RS_FN_DECL_RE,
    _RS_ITEM_DECL_RE,
    _RS_MOD_DECL_RE,
    SemanticViolation,
)
from .cone_discovery import (
    _extract_rs_use_targets,
    _resolve_rs_mod_path,
)
from .syntax_scanners import (
    _check_conflict_markers,
    _find_matching_delim,
    _scan_balanced_delimiters,
    _split_top_level_commas,
    _strip_comments_and_strings,
)


def _verify_rust_cone(
    repo_root: Path,
    rs_cone_files: Sequence[str],
    all_file_set: set[str],
) -> tuple[list[SemanticViolation], list[SemanticViolation]]:
    stage1: list[SemanticViolation] = []
    stage2: list[SemanticViolation] = []

    pub_symbols: dict[str, set[str]] = {}
    fn_arities: dict[str, dict[str, tuple[int, int]]] = {}  # file -> {fn_name: (arity, line)}
    sources: dict[str, str] = {}
    stripped_sources: dict[str, str] = {}

    files_to_scan: set[str] = set(rs_cone_files)
    queue: list[str] = list(rs_cone_files)
    seen: set[str] = set()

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
        stripped_src = _strip_comments_and_strings(src, lang="rust")
        stripped_sources[rel] = stripped_src
        if rel in files_to_scan:
            cm_viols = _check_conflict_markers(rel, src)
            if cm_viols:
                stage1.extend(cm_viols)
                continue
            delim_viols = _scan_balanced_delimiters(rel, src, lang="rust")
            if delim_viols:
                stage1.extend(delim_viols)
                continue

        pubs: set[str] = set()
        arities: dict[str, tuple[int, int]] = {}
        seen_top: dict[str, int] = {}
        brace_depth = 0
        for lineno, (orig_line, clean_line) in enumerate(
            zip(src.splitlines(), stripped_src.splitlines()), start=1
        ):
            if brace_depth == 0:
                m_fn = _RS_FN_DECL_RE.match(orig_line)
                if m_fn:
                    fname = m_fn.group(1)
                    params = [
                        p.strip()
                        for p in _split_top_level_commas(m_fn.group(2))
                        if p.strip()
                        and not re.match(r"^(?:&(?:'[A-Za-z_]+\s+)?(?:mut\s+)?)?self\b", p.strip())
                    ]
                    if fname in seen_top and rel in files_to_scan:
                        stage1.append(
                            SemanticViolation(
                                stage="symbol_binding",
                                severity="ERROR",
                                file_path=rel,
                                symbol=fname,
                                message=f"Duplicate top-level Rust fn '{fname}' (first at line {seen_top[fname]})",
                                line=lineno,
                            )
                        )
                    seen_top[fname] = lineno
                    arities[fname] = (len(params), lineno)
                    if orig_line.startswith("pub"):
                        pubs.add(fname)
                else:
                    m_item = _RS_ITEM_DECL_RE.match(orig_line)
                    if m_item:
                        iname = m_item.group(2)
                        if iname in seen_top and rel in files_to_scan:
                            stage1.append(
                                SemanticViolation(
                                    stage="symbol_binding",
                                    severity="ERROR",
                                    file_path=rel,
                                    symbol=iname,
                                    message=f"Duplicate top-level Rust item '{iname}' (first at line {seen_top[iname]})",
                                    line=lineno,
                                )
                            )
                        seen_top[iname] = lineno
                        if orig_line.startswith("pub"):
                            pubs.add(iname)
            brace_depth += clean_line.count("{") - clean_line.count("}")
            if brace_depth < 0:
                brace_depth = 0

        pub_symbols[rel] = pubs
        fn_arities[rel] = arities

        # Enqueue direct forward internal imports (use crate::... and mod ...;)
        if rel in files_to_scan:
            for m_use in re.finditer(r"(?:^|\n)\s*(?:pub(?:\([^)]*\))?\s+)?use\s+([^;]+);", stripped_src):
                use_deps, _ = _extract_rs_use_targets(rel, m_use.group(1), all_file_set)
                for tgt in use_deps:
                    if tgt not in seen:
                        queue.append(tgt)
            for clean_line in stripped_src.splitlines():
                m_mod = _RS_MOD_DECL_RE.match(clean_line)
                if m_mod:
                    tgt = _resolve_rs_mod_path(rel, [m_mod.group(1)], all_file_set)
                    if tgt and tgt not in seen:
                        queue.append(tgt)

    # Check use crate::... imports and call-site arities in cone files
    for rel in rs_cone_files:
        if rel not in fn_arities:
            continue
        src = sources[rel]
        stripped_src = stripped_sources[rel]
        bound_arities: dict[str, tuple[str, str, int, int]] = {
            fname: (rel, fname, arity, decl_line)
            for fname, (arity, decl_line) in fn_arities[rel].items()
        }
        mod_aliases: dict[str, str] = {}  # local module alias -> target file

        for m_use in re.finditer(r"(?:^|\n)\s*(?:pub(?:\([^)]*\))?\s+)?use\s+([^;]+);", stripped_src):
            lineno = stripped_src[: m_use.start()].count("\n") + 1
            if m_use.group(0).startswith("\n"):
                lineno += 1
            _deps, items = _extract_rs_use_targets(rel, m_use.group(1), all_file_set)
            for tgt, orig_sym, local_name in items:
                if orig_sym == "":
                    mod_aliases[local_name] = tgt
                    continue
                if tgt in pub_symbols:
                    if orig_sym not in pub_symbols[tgt]:
                        stage2.append(
                            SemanticViolation(
                                stage="cross_file_imports",
                                severity="ERROR",
                                file_path=rel,
                                symbol=orig_sym,
                                message=f"Broken Rust import: '{orig_sym}' is not pub in '{tgt}'",
                                line=lineno,
                            )
                        )
                    elif orig_sym in fn_arities.get(tgt, {}):
                        a, dl = fn_arities[tgt][orig_sym]
                        bound_arities[local_name] = (tgt, orig_sym, a, dl)

        def _check_rs_call(decl_file: str, orig_name: str, expected_arity: int, decl_line: int, m_end: int, lineno: int) -> None:
            if rel == decl_file and lineno == decl_line:
                return
            close_pos = _find_matching_delim(stripped_src, m_end - 1, "(", ")")
            if close_pos == -1:
                return
            args = _split_top_level_commas(src[m_end:close_pos])
            if len(args) != expected_arity:
                stage1.append(
                    SemanticViolation(
                        stage="signature_contract",
                        severity="ERROR",
                        file_path=rel,
                        symbol=orig_name,
                        message=(
                            f"Rust call to '{orig_name}' passes {len(args)} arg(s), "
                            f"expected {expected_arity}"
                        ),
                        line=lineno,
                    )
                )

        # Qualified calls: mod::fn(...) and crate::mod::fn(...)
        for m_qual in re.finditer(r"\b(crate::)?([A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)*)::([A-Za-z_][A-Za-z0-9_]*)\s*\(", stripped_src):
            is_crate = bool(m_qual.group(1))
            mod_path = m_qual.group(2)
            sym = m_qual.group(3)
            lineno = stripped_src[: m_qual.start()].count("\n") + 1
            tgt: str | None = None
            if is_crate:
                tgt = _resolve_rs_mod_path(rel, mod_path.split("::"), all_file_set)
            elif mod_path in mod_aliases:
                tgt = mod_aliases[mod_path]
            else:
                tgt = _resolve_rs_mod_path(rel, mod_path.split("::"), all_file_set)
            if tgt and tgt in pub_symbols:
                if sym not in pub_symbols[tgt]:
                    stage1.append(
                        SemanticViolation(
                            stage="deleted_callee",
                            severity="ERROR",
                            file_path=rel,
                            symbol=sym,
                            message=f"Rust call to deleted/missing symbol '{mod_path}::{sym}' (not pub in '{tgt}')",
                            line=lineno,
                        )
                    )
                elif sym in fn_arities.get(tgt, {}):
                    a, dl = fn_arities[tgt][sym]
                    _check_rs_call(tgt, sym, a, dl, m_qual.end(), lineno)

        # Unqualified bound calls (ignoring comments/strings and qualified calls `::fn(`)
        for local_name, (decl_file, orig_name, expected_arity, decl_line) in bound_arities.items():
            call_re = re.compile(rf"(?<!fn\s)(?<!\.)(?<!::)\b{re.escape(local_name)}\s*\(")
            for m in call_re.finditer(stripped_src):
                lineno = stripped_src[: m.start()].count("\n") + 1
                _check_rs_call(decl_file, orig_name, expected_arity, decl_line, m.end(), lineno)

    return stage1, stage2


__all__ = [
    "_verify_rust_cone",
]
