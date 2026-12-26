"""Repair-packet assembly, 3-way deleted-callee checks, and semantic clobber detection."""

from __future__ import annotations

import ast
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from fractalpus.autopilot.phase4_cells._shared import (
    SemanticViolation,
    _detect_lang,
)
from fractalpus.autopilot.phase4_cells.container_split import (
    _extract_container_member_map,
    _extract_decl_map,
)
from fractalpus.autopilot.phase4_cells.segmentation import _segment_source
from fractalpus.autopilot.phase4_cells.syntax_scanners import _strip_comments_and_strings


def _build_repair_packet(
    *,
    verdict: str,
    changed_files: Sequence[str],
    cone_files: Sequence[str],
    stages: Mapping[str, dict[str, Any]],
    violations: Sequence[SemanticViolation],
    selected_tests: Sequence[str],
    error: str | None = None,
) -> dict[str, Any]:
    failed_stages = [name for name, info in stages.items() if not info.get("ok", False)]
    packet: dict[str, Any] = {
        "verdict": verdict,
        "changed_files": list(changed_files),
        "cone_files": list(cone_files),
        "failed_stages": failed_stages,
        "violation_count": len(violations),
        "violations": [v.to_dict() for v in violations],
        "selected_tests": list(selected_tests),
    }
    if error:
        packet["error"] = error
    return packet


def _extract_symbol_names_for_removal(rel_path: str, source: str) -> set[str]:
    """Extract top-level and container member symbol names for 3-way deleted-callee detection."""
    lang = _detect_lang(rel_path)
    names: set[str] = set()
    segs = _segment_source(rel_path, source)
    if segs is None:
        return names
    for seg in segs:
        if seg.kind != "decl":
            continue
        if ":" in seg.key:
            sym = seg.key.split(":", 1)[1]
            # Go receiver method `meth:Type.Method`
            if lang == "go" and "." in sym:
                sym = sym.split(".", 1)[1]
            if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", sym):
                names.add(sym)
        mmap = _extract_container_member_map(rel_path, seg.key, seg.text)
        if mmap:
            for mk in mmap:
                msym = mk.split(":", 1)[1] if ":" in mk else mk
                if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", msym):
                    names.add(msym)
    return names


_COMMON_METHOD_SKIP: frozenset[str] = frozenset({
    "get", "set", "keys", "values", "items", "pop", "append", "update",
    "strip", "split", "join", "format", "read", "write", "close", "open",
    "len", "str", "int", "float", "bool", "list", "dict", "map", "filter",
    "reduce", "push", "shift", "slice", "find", "match", "replace",
    "toString", "valueOf", "clone", "default", "new", "from", "into",
})


def _check_removed_symbols(
    repo_root: Path,
    changed_files: Sequence[str],
    cone_files: Sequence[str],
    base_snapshots: Mapping[str, str] | None,
) -> list[SemanticViolation]:
    """3-way removed-symbol check: flag any symbol removed since ``base`` still called in ``Cone_1``."""
    if not base_snapshots:
        return []
    violations: list[SemanticViolation] = []
    # Collect removed symbols across changed files
    removed: dict[str, set[str]] = {}  # removed_sym -> set of origin files that removed it
    for rel in changed_files:
        if rel not in base_snapshots:
            continue
        full = repo_root / rel
        if not full.is_file():
            continue
        base_src = base_snapshots[rel]
        merged_src = full.read_text(encoding="utf-8", errors="replace")
        base_syms = _extract_symbol_names_for_removal(rel, base_src)
        merged_syms = _extract_symbol_names_for_removal(rel, merged_src)
        for sym in sorted(base_syms - merged_syms):
            if sym in ("__init__", "init", "constructor", "main", "new"):
                continue
            removed.setdefault(sym, set()).add(rel)

    if not removed:
        return []

    for cfile in cone_files:
        full = repo_root / cfile
        if not full.is_file():
            continue
        lang = _detect_lang(cfile)
        if lang is None:
            continue
        src = full.read_text(encoding="utf-8", errors="replace")
        file_syms = _extract_symbol_names_for_removal(cfile, src)

        if lang == "python":
            try:
                tree = ast.parse(src, filename=cfile)
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                if isinstance(node.func, ast.Name) and node.func.id in removed:
                    sym = node.func.id
                    if sym in file_syms and cfile not in removed[sym]:
                        continue
                    origins = ", ".join(sorted(removed[sym]))
                    violations.append(
                        SemanticViolation(
                            stage="deleted_callee",
                            severity="ERROR",
                            file_path=cfile,
                            symbol=sym,
                            message=(
                                f"Removed/renamed symbol '{sym}' (deleted from {origins}) "
                                f"is still called at line {node.lineno}"
                            ),
                            line=node.lineno,
                        )
                    )
                elif isinstance(node.func, ast.Attribute) and node.func.attr in removed:
                    sym = node.func.attr
                    is_self = isinstance(node.func.value, ast.Name) and node.func.value.id == "self"
                    if not is_self and sym in _COMMON_METHOD_SKIP:
                        continue
                    if is_self and sym in file_syms:
                        continue
                    origins = ", ".join(sorted(removed[sym]))
                    if is_self or cfile in removed[sym] or sym not in file_syms:
                        if is_self or (isinstance(node.func.value, ast.Name) and sym not in file_syms):
                            violations.append(
                                SemanticViolation(
                                    stage="deleted_callee",
                                    severity="ERROR",
                                    file_path=cfile,
                                    symbol=sym,
                                    message=(
                                        f"Removed/renamed symbol '{sym}' (deleted from {origins}) "
                                        f"is still called at line {node.lineno}"
                                    ),
                                    line=node.lineno,
                                )
                            )
        else:
            stripped_src = _strip_comments_and_strings(src, lang=lang)
            for sym, origin_set in sorted(removed.items()):
                if sym in file_syms and cfile not in origin_set:
                    continue
                # Match bare `sym(`, qualified `mod.sym(` / `mod::sym(` (avoiding decl lines)
                pat = re.compile(rf"(?<!fn\s)(?<!func\s)(?<!function\s)\b{re.escape(sym)}\s*\(")
                for m in pat.finditer(stripped_src):
                    # Skip common method name when called via `.sym(` on an unrelated object
                    if sym in _COMMON_METHOD_SKIP and m.start() > 0 and stripped_src[m.start() - 1] == ".":
                        continue
                    lineno = stripped_src[: m.start()].count("\n") + 1
                    origins = ", ".join(sorted(origin_set))
                    violations.append(
                        SemanticViolation(
                            stage="deleted_callee",
                            severity="ERROR",
                            file_path=cfile,
                            symbol=sym,
                            message=(
                                f"Removed/renamed symbol '{sym}' (deleted from {origins}) "
                                f"is still called at line {lineno}"
                            ),
                            line=lineno,
                        )
                    )
    return violations


def _check_semantic_clobber(
    repo_root: Path,
    changed_files: Sequence[str],
    base_snapshots: Mapping[str, str] | None,
    ours_snapshots: Mapping[str, str] | None,
    theirs_snapshots: Mapping[str, str] | None,
) -> list[SemanticViolation]:
    if not (base_snapshots and ours_snapshots and theirs_snapshots):
        return []
    violations: list[SemanticViolation] = []
    for rel in changed_files:
        if rel not in base_snapshots or rel not in ours_snapshots or rel not in theirs_snapshots:
            continue
        full = repo_root / rel
        if not full.is_file():
            continue
        merged_src = full.read_text(encoding="utf-8", errors="replace")
        base_map = _extract_decl_map(rel, base_snapshots[rel])
        ours_map = _extract_decl_map(rel, ours_snapshots[rel])
        theirs_map = _extract_decl_map(rel, theirs_snapshots[rel])
        merged_map = _extract_decl_map(rel, merged_src)
        if base_map is None or ours_map is None or theirs_map is None or merged_map is None:
            continue

        all_keys = set(base_map) | set(ours_map) | set(theirs_map)
        ours_changed = {k for k in all_keys if ours_map.get(k) != base_map.get(k)}
        theirs_changed = {k for k in all_keys if theirs_map.get(k) != base_map.get(k)}

        # Disjoint edits from ours must survive
        for k in sorted(ours_changed - theirs_changed):
            expected = ours_map.get(k)
            actual = merged_map.get(k)
            if actual != expected:
                violations.append(
                    SemanticViolation(
                        stage="semantic_clobber",
                        severity="ERROR",
                        file_path=rel,
                        symbol=k,
                        message=(
                            f"Silent semantic clobber detected: 'ours' branch change to '{k}' "
                            f"was dropped or altered in merged output"
                        ),
                    )
                )

        # Disjoint edits from theirs must survive
        for k in sorted(theirs_changed - ours_changed):
            expected = theirs_map.get(k)
            actual = merged_map.get(k)
            if actual != expected:
                violations.append(
                    SemanticViolation(
                        stage="semantic_clobber",
                        severity="ERROR",
                        file_path=rel,
                        symbol=k,
                        message=(
                            f"Silent semantic clobber detected: 'theirs' branch change to '{k}' "
                            f"was dropped or altered in merged output"
                        ),
                    )
                )

        # Member-level check for containers modified on both branches
        for k in sorted(ours_changed & theirs_changed):
            b_txt = base_map.get(k)
            o_txt = ours_map.get(k)
            t_txt = theirs_map.get(k)
            m_txt = merged_map.get(k)
            if not (b_txt and o_txt and t_txt and m_txt):
                continue
            b_mem = _extract_container_member_map(rel, k, b_txt)
            o_mem = _extract_container_member_map(rel, k, o_txt)
            t_mem = _extract_container_member_map(rel, k, t_txt)
            m_mem = _extract_container_member_map(rel, k, m_txt)
            if b_mem is None or o_mem is None or t_mem is None or m_mem is None:
                continue
            mkeys = set(b_mem) | set(o_mem) | set(t_mem)
            o_mchg = {mk for mk in mkeys if o_mem.get(mk) != b_mem.get(mk)}
            t_mchg = {mk for mk in mkeys if t_mem.get(mk) != b_mem.get(mk)}
            for mk in sorted(o_mchg - t_mchg):
                if m_mem.get(mk) != o_mem.get(mk):
                    violations.append(
                        SemanticViolation(
                            stage="semantic_clobber",
                            severity="ERROR",
                            file_path=rel,
                            symbol=f"{k}.{mk}",
                            message=(
                                f"Silent semantic clobber detected: 'ours' branch change to "
                                f"member '{mk}' in '{k}' was dropped or altered"
                            ),
                        )
                    )
            for mk in sorted(t_mchg - o_mchg):
                if m_mem.get(mk) != t_mem.get(mk):
                    violations.append(
                        SemanticViolation(
                            stage="semantic_clobber",
                            severity="ERROR",
                            file_path=rel,
                            symbol=f"{k}.{mk}",
                            message=(
                                f"Silent semantic clobber detected: 'theirs' branch change to "
                                f"member '{mk}' in '{k}' was dropped or altered"
                            ),
                        )
                    )

    return violations


__all__ = [
    "_COMMON_METHOD_SKIP",
    "_build_repair_packet",
    "_check_removed_symbols",
    "_check_semantic_clobber",
    "_extract_symbol_names_for_removal",
]
