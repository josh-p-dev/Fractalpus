"""Automated Strangler-Fig Refactoring Engine for Fractalpus Architect (#2080).

Pure Python 3.10+ stdlib implementation (zero external dependencies).
Consumes ``plan_strangler_split`` and ``scan_contention`` to execute safe,
non-destructive Strangler-Fig cellular extraction with automatic verification
and atomic byte-for-byte rollback on failure.
"""

from __future__ import annotations

import argparse
import ast
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import py_compile
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

from .contention_radar import SCHEMA_VERSION, scan_contention
from .strangler_planner import plan_strangler_split

_GO_PACKAGE_RE = re.compile(r"^\s*package\s+([A-Za-z_][A-Za-z0-9_]*)\b", re.MULTILINE)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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
    organ_id = "fractalpus.architect.strangler_applier"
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


def _split_verify_cmd(cmd: str) -> list[str]:
    """Split a verification command safely on both POSIX and Windows."""
    tokens = shlex.split(cmd, posix=(os.name != "nt"))
    if os.name == "nt":
        cleaned: list[str] = []
        for tok in tokens:
            if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
                cleaned.append(tok[1:-1])
            else:
                cleaned.append(tok)
        return cleaned
    return tokens


def _pascal_case(name: str) -> str:
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", name) if p]
    return "".join(p[:1].upper() + p[1:] for p in parts) or "Cell"


def _node_span(node: ast.AST, total_lines: int) -> tuple[int, int]:
    """Return 1-indexed inclusive (start_line, end_line) including leading decorators."""
    start = int(getattr(node, "lineno", 1))
    decorators = getattr(node, "decorator_list", None) or []
    if decorators:
        start = min(start, *(int(getattr(d, "lineno", start)) for d in decorators))
    end = int(getattr(node, "end_lineno", start))
    return max(1, start), min(max(end, start), total_lines)


def _slice_lines(lines: list[str], start: int, end: int) -> str:
    return "\n".join(lines[start - 1 : end])


def _is_future_import(node: ast.stmt) -> bool:
    return isinstance(node, ast.ImportFrom) and node.module == "__future__"


def _is_main_guard(node: ast.stmt) -> bool:
    if not isinstance(node, ast.If):
        return False
    test = node.test
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return False
    if not isinstance(test.ops[0], ast.Eq):
        return False
    left, right = test.left, test.comparators[0]
    pair = (left, right)
    has_name = any(isinstance(x, ast.Name) and x.id == "__name__" for x in pair)
    has_main = any(isinstance(x, ast.Constant) and x.value == "__main__" for x in pair)
    return has_name and has_main


def _is_all_assignment(node: ast.stmt) -> bool:
    if isinstance(node, ast.Assign):
        return any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets)
    if isinstance(node, ast.AnnAssign):
        return isinstance(node.target, ast.Name) and node.target.id == "__all__"
    return False


def _collect_bound_names(stmt: ast.stmt) -> list[str]:
    """Collect top-level names bound by a Python statement."""
    names: list[str] = []
    if isinstance(stmt, ast.Import):
        for alias in stmt.names:
            names.append(alias.asname or alias.name.split(".")[0])
    elif isinstance(stmt, ast.ImportFrom):
        for alias in stmt.names:
            if alias.name != "*":
                names.append(alias.asname or alias.name)
    elif isinstance(stmt, ast.Assign):
        for target in stmt.targets:
            for sub in ast.walk(target):
                if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                    names.append(sub.id)
    elif isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
        for sub in ast.walk(stmt.target):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                names.append(sub.id)
    elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        names.append(stmt.name)
    return names


def _adjust_relative_import_text(stmt: ast.stmt, raw_text: str) -> str:
    """Increment relative import dot level by +1 when moving into a child package."""
    if not isinstance(stmt, ast.ImportFrom) or not stmt.level:
        return raw_text
    # Replace the first `from <dots>` with one extra dot.
    return re.sub(r"^(\s*from\s+)(\.+)", r"\1.\2", raw_text, count=1)


def _collect_loaded_names(nodes: list[ast.AST]) -> set[str]:
    loaded: set[str] = set()
    for node in nodes:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                loaded.add(sub.id)
    return loaded


def _find_cyclic_edges(graph: dict[str, set[str]]) -> set[tuple[str, str]]:
    """Return edges (u, v) where v can reach u (part of a cycle)."""
    cyclic: set[tuple[str, str]] = set()

    def _can_reach(src: str, dst: str) -> bool:
        visited: set[str] = set()
        stack = [src]
        while stack:
            cur = stack.pop()
            if cur == dst:
                return True
            if cur in visited:
                continue
            visited.add(cur)
            stack.extend(graph.get(cur, ()))
        return False

    for u, neighbors in graph.items():
        for v in neighbors:
            if _can_reach(v, u):
                cyclic.add((u, v))
    return cyclic


def _compute_cells_import_prefix(
    target_path: Path,
    cells_dir_path: Path,
    repo_root: Path,
) -> tuple[str, bool]:
    """Return (import_prefix, is_package_relative) for the rewritten Python facade."""
    in_package = (target_path.parent / "__init__.py").exists()
    if cells_dir_path.parent == target_path.parent:
        if in_package:
            return f".{cells_dir_path.name}", True
        return cells_dir_path.name, False
    rel_from_repo = cells_dir_path.relative_to(repo_root).as_posix()
    return ".".join(rel_from_repo.split("/")), False


def _generate_python_files(
    *,
    text: str,
    plan: dict[str, Any],
    target_path: Path,
    cells_dir_path: Path,
    repo_root: Path,
) -> tuple[dict[Path, str], str, list[str]]:
    """Generate all Python cell files, _shared.py, __init__.py, and facade content.

    Returns (files_to_write_map, facade_content, exported_symbols).
    """
    lines = text.splitlines()
    total_lines = max(1, len(lines))
    tree = ast.parse(text)

    cells_plan: list[dict[str, Any]] = list(plan.get("cells", []))
    all_planned_syms = [s for c in cells_plan for s in c.get("symbols", [])]

    # Detect single-class monolith mode (all symbols are ClassName.method).
    single_class_name: str | None = None
    if all_planned_syms and all("." in s for s in all_planned_syms):
        prefixes = {s.split(".", 1)[0] for s in all_planned_syms}
        if len(prefixes) == 1:
            candidate = next(iter(prefixes))
            if any(isinstance(n, ast.ClassDef) and n.name == candidate for n in tree.body):
                single_class_name = candidate

    docstring_stmt: ast.stmt | None = None
    if (
        tree.body
        and isinstance(tree.body[0], ast.Expr)
        and isinstance(tree.body[0].value, ast.Constant)
        and isinstance(tree.body[0].value.value, str)
    ):
        docstring_stmt = tree.body[0]

    future_stmts: list[ast.stmt] = []
    main_guard_stmts: list[ast.stmt] = []
    all_assign_stmts: list[ast.stmt] = []
    shared_stmts: list[ast.stmt] = []
    extracted_top_nodes: dict[str, ast.stmt] = {}
    planned_top_set = set(all_planned_syms) if single_class_name is None else {single_class_name}

    for stmt in tree.body:
        if stmt is docstring_stmt:
            continue
        if _is_future_import(stmt):
            future_stmts.append(stmt)
            continue
        if _is_main_guard(stmt):
            main_guard_stmts.append(stmt)
            continue
        if _is_all_assignment(stmt):
            all_assign_stmts.append(stmt)
            continue
        if (
            isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and stmt.name in planned_top_set
        ):
            extracted_top_nodes[stmt.name] = stmt
            continue
        shared_stmts.append(stmt)

    doc_text = (
        _slice_lines(lines, *_node_span(docstring_stmt, total_lines))
        if docstring_stmt is not None
        else ""
    )
    future_text = "\n".join(
        _slice_lines(lines, *_node_span(s, total_lines)) for s in future_stmts
    )

    # Build _shared.py if there are shared statements.
    shared_names: list[str] = []
    shared_has_star_import = False
    shared_blocks: list[str] = []
    for stmt in shared_stmts:
        raw = _slice_lines(lines, *_node_span(stmt, total_lines))
        raw = _adjust_relative_import_text(stmt, raw)
        shared_blocks.append(raw)
        if isinstance(stmt, ast.ImportFrom) and any(a.name == "*" for a in stmt.names):
            shared_has_star_import = True
        for name in _collect_bound_names(stmt):
            if name not in shared_names:
                shared_names.append(name)

    files_map: dict[Path, str] = {}
    has_shared = bool(shared_blocks)
    if has_shared:
        shared_parts = ['"""Shared imports and module bindings extracted by Strangler-Fig."""']
        if future_text:
            shared_parts.append(future_text)
        shared_parts.append("\n\n".join(shared_blocks))
        files_map[cells_dir_path / "_shared.py"] = "\n\n".join(p for p in shared_parts if p) + "\n"

    shared_name_set = set(shared_names)
    import_prefix, _ = _compute_cells_import_prefix(target_path, cells_dir_path, repo_root)

    # --- Branch A: Single-class monolith (Mixin split) ---
    if single_class_name is not None:
        cls_node = extracted_top_nodes[single_class_name]
        assert isinstance(cls_node, ast.ClassDef)
        method_nodes: dict[str, ast.stmt] = {}
        preserved_class_items: list[ast.stmt] = []
        planned_methods = {s.split(".", 1)[1] for s in all_planned_syms}

        for item in cls_node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name in planned_methods:
                method_nodes[item.name] = item
            else:
                preserved_class_items.append(item)

        mixin_names: list[str] = []
        init_imports: list[str] = []
        for cell in cells_plan:
            cell_name = cell["cell_name"]
            mixin_name = f"_{_pascal_case(cell_name)}Mixin"
            mixin_names.append(mixin_name)
            cell_methods = [
                method_nodes[s.split(".", 1)[1]]
                for s in cell.get("symbols", [])
                if s.split(".", 1)[1] in method_nodes
            ]
            loaded = _collect_loaded_names(cell_methods)
            needed_shared = sorted(loaded & shared_name_set)

            cell_parts = [f'"""Extracted mixin cell `{cell_name}` for `{single_class_name}`."""']
            if future_text:
                cell_parts.append(future_text)
            if has_shared:
                if shared_has_star_import:
                    cell_parts.append("from ._shared import *  # noqa: F401,F403")
                elif needed_shared:
                    cell_parts.append(f"from ._shared import {', '.join(needed_shared)}")

            method_srcs = []
            for m in cell_methods:
                raw_m = _slice_lines(lines, *_node_span(m, total_lines))
                dedented = textwrap.dedent(raw_m)
                method_srcs.append(textwrap.indent(dedented, "    "))
            body_src = "\n\n".join(method_srcs) if method_srcs else "    pass"
            cell_parts.append(f"class {mixin_name}:\n{body_src}")
            files_map[cells_dir_path / f"{cell_name}.py"] = "\n\n".join(cell_parts) + "\n"
            init_imports.append(f"from .{cell_name} import {mixin_name}")

        init_lines = [
            f'"""Cellular mixin package for `{target_path.name}`."""',
            "",
            *init_imports,
            "",
            f"__all__ = {mixin_names!r}",
        ]
        files_map[cells_dir_path / "__init__.py"] = "\n".join(init_lines) + "\n"

        # Build thin facade class preserving decorators, bases, and non-extracted class body.
        cls_header_lines: list[str] = []
        for dec in cls_node.decorator_list:
            cls_header_lines.append(_slice_lines(lines, *_node_span(dec, total_lines)))
        orig_bases = [ast.unparse(b) for b in cls_node.bases]
        for kw in cls_node.keywords:
            if kw.arg is None:
                orig_bases.append(f"**{ast.unparse(kw.value)}")
            else:
                orig_bases.append(f"{kw.arg}={ast.unparse(kw.value)}")
        all_bases = mixin_names + orig_bases
        cls_header_lines.append(f"class {single_class_name}({', '.join(all_bases)}):")

        preserved_srcs = []
        for item in preserved_class_items:
            raw_item = _slice_lines(lines, *_node_span(item, total_lines))
            preserved_srcs.append(textwrap.indent(textwrap.dedent(raw_item), "    "))
        cls_body = "\n\n".join(preserved_srcs) if preserved_srcs else "    pass"
        cls_def_text = "\n".join(cls_header_lines) + "\n" + cls_body

        facade_parts: list[str] = []
        if doc_text:
            facade_parts.append(doc_text)
        if future_text:
            facade_parts.append(future_text)
        if has_shared:
            if shared_has_star_import:
                facade_parts.append(f"from {import_prefix}._shared import *  # noqa: F401,F403")
            if shared_names:
                facade_parts.append(f"from {import_prefix}._shared import {', '.join(shared_names)}")
        facade_parts.append(f"from {import_prefix} import {', '.join(mixin_names)}")
        facade_parts.append(cls_def_text)

        exported = list(dict.fromkeys([single_class_name, *shared_names]))
        if all_assign_stmts:
            for stmt in all_assign_stmts:
                facade_parts.append(_slice_lines(lines, *_node_span(stmt, total_lines)))
        else:
            public_syms = [s for s in exported if not s.startswith("_")]
            facade_parts.append(f"__all__ = {public_syms!r}")
        for stmt in main_guard_stmts:
            facade_parts.append(_slice_lines(lines, *_node_span(stmt, total_lines)))

        facade_content = "\n\n".join(p for p in facade_parts if p) + "\n"
        return files_map, facade_content, exported

    # --- Branch B: Standard top-level function/class monolith ---
    sym_to_cell: dict[str, str] = {}
    cell_nodes_map: dict[str, list[ast.stmt]] = {}
    cell_syms_map: dict[str, list[str]] = {}
    for cell in cells_plan:
        cname = cell["cell_name"]
        syms = [s for s in cell.get("symbols", []) if s in extracted_top_nodes]
        cell_syms_map[cname] = syms
        cell_nodes_map[cname] = [extracted_top_nodes[s] for s in syms]
        for s in syms:
            sym_to_cell[s] = cname

    # Analyze cross-cell dependencies.
    dep_graph: dict[str, set[str]] = {c["cell_name"]: set() for c in cells_plan}
    cell_sibling_syms: dict[str, dict[str, list[str]]] = {}
    for cell in cells_plan:
        cname = cell["cell_name"]
        loaded = _collect_loaded_names(cell_nodes_map[cname])
        own_syms = set(cell_syms_map[cname])
        sib_map: dict[str, list[str]] = {}
        for name in sorted(loaded - own_syms):
            owner = sym_to_cell.get(name)
            if owner and owner != cname:
                dep_graph[cname].add(owner)
                sib_map.setdefault(owner, []).append(name)
        cell_sibling_syms[cname] = sib_map

    cyclic_edges = _find_cyclic_edges(dep_graph)

    # Generate each cell module.
    init_imports = []
    all_cell_exports: list[str] = []
    for cell in cells_plan:
        cname = cell["cell_name"]
        nodes = cell_nodes_map[cname]
        syms = cell_syms_map[cname]
        loaded = _collect_loaded_names(nodes)
        needed_shared = sorted((loaded & shared_name_set) - set(syms))

        top_imports: list[str] = []
        bottom_imports: list[str] = []
        if has_shared:
            if shared_has_star_import:
                top_imports.append("from ._shared import *  # noqa: F401,F403")
            elif needed_shared:
                top_imports.append(f"from ._shared import {', '.join(needed_shared)}")

        for owner, owner_syms in sorted(cell_sibling_syms[cname].items()):
            imp_line = f"from .{owner} import {', '.join(owner_syms)}"
            if (cname, owner) in cyclic_edges:
                bottom_imports.append(imp_line)
            else:
                top_imports.append(imp_line)

        body_blocks = [_slice_lines(lines, *_node_span(n, total_lines)) for n in nodes]
        cell_parts = [f'"""Extracted cell `{cname}` from `{target_path.name}`."""']
        if future_text:
            cell_parts.append(future_text)
        if top_imports:
            cell_parts.append("\n".join(top_imports))
        if body_blocks:
            cell_parts.append("\n\n".join(body_blocks))
        if bottom_imports:
            cell_parts.append("\n".join(bottom_imports))
        if syms:
            cell_parts.append(f"__all__ = {syms!r}")

        files_map[cells_dir_path / f"{cname}.py"] = "\n\n".join(p for p in cell_parts if p) + "\n"
        if syms:
            init_imports.append(f"from .{cname} import {', '.join(syms)}")
            all_cell_exports.extend(syms)

    init_parts = [
        f'"""Cellular package extracted from `{target_path.name}`."""',
        *init_imports,
        f"__all__ = {all_cell_exports!r}",
    ]
    files_map[cells_dir_path / "__init__.py"] = "\n\n".join(p for p in init_parts if p) + "\n"

    # Build thin compatibility facade.
    facade_parts = []
    if doc_text:
        facade_parts.append(doc_text)
    if future_text:
        facade_parts.append(future_text)
    if has_shared:
        if shared_has_star_import:
            facade_parts.append(f"from {import_prefix}._shared import *  # noqa: F401,F403")
        if shared_names:
            facade_parts.append(f"from {import_prefix}._shared import {', '.join(shared_names)}")
    if all_cell_exports:
        facade_parts.append(f"from {import_prefix} import {', '.join(all_cell_exports)}")

    exported = list(dict.fromkeys([*all_cell_exports, *shared_names]))
    if all_assign_stmts:
        for stmt in all_assign_stmts:
            facade_parts.append(_slice_lines(lines, *_node_span(stmt, total_lines)))
    else:
        public_syms = [s for s in exported if not s.startswith("_")]
        facade_parts.append(f"__all__ = {public_syms!r}")
    for stmt in main_guard_stmts:
        facade_parts.append(_slice_lines(lines, *_node_span(stmt, total_lines)))

    facade_content = "\n\n".join(p for p in facade_parts if p) + "\n"
    return files_map, facade_content, exported


def _generate_polyglot_files(
    *,
    text: str,
    plan: dict[str, Any],
    target_path: Path,
    cells_dir_path: Path,
) -> tuple[dict[Path, str], str, list[str]]:
    """Generate polyglot (TS/JS/Rust/Go) cell scaffolding, barrel/registry, and thin facade."""
    language = str(plan.get("language", ""))
    lines = text.splitlines()
    cells_plan: list[dict[str, Any]] = list(plan.get("cells", []))
    cells_dir_name = cells_dir_path.name
    files_map: dict[Path, str] = {}
    exported = list(plan.get("facade_exports", []))

    if language in ("typescript", "javascript"):
        ext = ".ts" if language == "typescript" else ".js"
        suffix = "" if language == "typescript" else ".js"
        barrel_lines: list[str] = []
        for cell in cells_plan:
            cname = cell["cell_name"]
            start = max(1, int(cell.get("start_line", 1)))
            end = min(len(lines), int(cell.get("end_line", len(lines))))
            body = _slice_lines(lines, start, end)
            files_map[cells_dir_path / f"{cname}{ext}"] = (
                f"// Extracted cell `{cname}` from `{target_path.name}`\n{body}\n"
            )
            barrel_lines.append(f"export * from './{cname}{suffix}';")
        files_map[cells_dir_path / f"index{ext}"] = "\n".join(barrel_lines) + "\n"
        facade = (
            f"// Strangler-Fig compatibility facade for `{target_path.name}`\n"
            f"export * from './{cells_dir_name}/index{suffix}';\n"
        )
        return files_map, facade, exported

    if language == "rust":
        mod_lines: list[str] = []
        for cell in cells_plan:
            cname = cell["cell_name"]
            start = max(1, int(cell.get("start_line", 1)))
            end = min(len(lines), int(cell.get("end_line", len(lines))))
            body = _slice_lines(lines, start, end)
            files_map[cells_dir_path / f"{cname}.rs"] = (
                f"// Extracted cell `{cname}` from `{target_path.name}`\n{body}\n"
            )
            mod_lines.append(f"pub mod {cname};\npub use {cname}::*;")
        files_map[cells_dir_path / "mod.rs"] = "\n".join(mod_lines) + "\n"
        facade = (
            f"// Strangler-Fig compatibility facade for `{target_path.name}`\n"
            f"pub mod {cells_dir_name};\n"
            f"pub use {cells_dir_name}::*;\n"
        )
        return files_map, facade, exported

    # Go
    pkg_match = _GO_PACKAGE_RE.search(text)
    pkg_name = pkg_match.group(1) if pkg_match else "main"
    cells_pkg = re.sub(r"[^a-zA-Z0-9_]", "_", cells_dir_name).lower()
    for cell in cells_plan:
        cname = cell["cell_name"]
        start = max(1, int(cell.get("start_line", 1)))
        end = min(len(lines), int(cell.get("end_line", len(lines))))
        body = _slice_lines(lines, start, end)
        files_map[cells_dir_path / f"{cname}.go"] = (
            f"// Extracted cell `{cname}` from `{target_path.name}`\n"
            f"package {cells_pkg}\n\n{body}\n"
        )
    files_map[cells_dir_path / "doc.go"] = (
        f"// Package {cells_pkg} holds Strangler-Fig cells extracted from `{target_path.name}`.\n"
        f"package {cells_pkg}\n"
    )
    facade = (
        f"// Strangler-Fig compatibility facade for `{target_path.name}`\n"
        f"package {pkg_name}\n"
    )
    return files_map, facade, exported


def _verify_python_apply(
    *,
    repo_root: Path,
    target_path: Path,
    written_py_files: list[Path],
    exported_symbols: list[str],
) -> tuple[bool, dict[str, Any]]:
    """Run py_compile on all written Python files + isolated subprocess import check."""
    compiled: list[str] = []
    for py_path in written_py_files:
        try:
            py_compile.compile(str(py_path), doraise=True)
            compiled.append(py_path.relative_to(repo_root).as_posix())
        except py_compile.PyCompileError as exc:
            return False, {
                "stage": "py_compile",
                "ok": False,
                "error": str(exc),
                "compiled_files": compiled,
            }

    # Determine importable module name & sys.path roots.
    in_pkg = (target_path.parent / "__init__.py").exists()
    if in_pkg:
        rel_parts = list(target_path.relative_to(repo_root).with_suffix("").parts)
        mod_name = ".".join(rel_parts)
        extra_paths = [str(repo_root)]
    else:
        mod_name = target_path.stem
        extra_paths = [str(target_path.parent), str(repo_root)]

    probe_code = (
        "import importlib, json, sys\n"
        f"for p in {extra_paths!r}:\n"
        "    if p not in sys.path:\n"
        "        sys.path.insert(0, p)\n"
        f"mod = importlib.import_module({mod_name!r})\n"
        f"expected = {exported_symbols!r}\n"
        "missing = [s for s in expected if not hasattr(mod, s)]\n"
        "print(json.dumps({'module': mod.__name__, 'missing': missing}))\n"
        "sys.exit(0 if not missing else 1)\n"
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-B", "-c", probe_code],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=30,
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, {
            "stage": "import_check",
            "ok": False,
            "error": str(exc),
            "compiled_files": compiled,
        }

    if proc.returncode != 0:
        return False, {
            "stage": "import_check",
            "ok": False,
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "compiled_files": compiled,
        }

    return True, {
        "stage": "python_verify",
        "ok": True,
        "compiled_files": compiled,
        "import_stdout": proc.stdout.strip(),
    }


def _atomic_rollback(
    *,
    target_path: Path,
    original_bytes: bytes,
    original_sha256: str,
    created_files: list[Path],
    created_dirs: list[Path],
) -> tuple[bool, str]:
    """Restore original file byte-for-byte and remove all newly created files/dirs."""
    target_path.write_bytes(original_bytes)
    for path in reversed(created_files):
        try:
            if path.is_file() or path.is_symlink():
                path.unlink(missing_ok=True)
        except OSError:
            pass
    for directory in reversed(created_dirs):
        try:
            pycache = directory / "__pycache__"
            if pycache.exists() and pycache.is_dir():
                shutil.rmtree(pycache, ignore_errors=True)
            if directory.exists() and directory.is_dir():
                directory.rmdir()
        except OSError:
            pass
    restored_sha256 = _sha256_bytes(target_path.read_bytes())
    return restored_sha256 == original_sha256, restored_sha256


def _validate_contained_path(path: Path, repo_root: Path, label: str) -> None:
    """Fail-closed check ensuring resolved path stays strictly inside repo_root."""
    resolved = path.resolve()
    try:
        resolved.relative_to(repo_root)
    except ValueError as exc:
        raise ValueError(f"{label} escapes repo_root: {path}") from exc


def _validate_cell_name(cell: Any) -> str:
    """Fail-closed validation for a cell entry's cell_name (no path traversal)."""
    if not isinstance(cell, dict):
        raise ValueError(f"cell plan entry must be a mapping, got {type(cell).__name__}")
    cname = cell.get("cell_name")
    if not isinstance(cname, str) or not cname.strip():
        raise ValueError(f"cell_name must be a non-empty string, got {cname!r}")
    if "/" in cname or "\\" in cname or ".." in cname or cname in (".", ""):
        raise ValueError(f"cell_name contains unsafe path characters: {cname!r}")
    return cname


def apply_strangler_split(
    target_file: str | Path,
    *,
    repo_path: str | Path = ".",
    cells_dir: str | Path | None = None,
    dry_run: bool = True,
    verify_cmd: str | None = None,
    backup_dir: str | Path | None = None,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Execute a safe, non-destructive Strangler-Fig cellular extraction."""
    repo_root = Path(repo_path).resolve()
    plan = plan_strangler_split(target_file, repo_path=repo_root, cells_dir=cells_dir, emit_ledger=False)
    if not isinstance(plan, dict):
        raise ValueError(f"plan_strangler_split must return a mapping, got {type(plan).__name__}")

    target_rel = str(plan["target_file"])
    cells_dir_rel = str(plan["cells_dir"])
    language = str(plan["language"])
    target_path = (repo_root / target_rel).resolve()
    cells_dir_path = (repo_root / cells_dir_rel).resolve()

    _validate_contained_path(target_path, repo_root, "target_file")
    _validate_contained_path(cells_dir_path, repo_root, "cells_dir")
    if cells_dir_path == repo_root:
        raise ValueError("cells_dir must be a subdirectory inside repo_root")
    if not target_path.is_file():
        raise ValueError(f"target_file does not exist or is not a file: {target_path}")
    raw_cells = plan.get("cells")
    if not isinstance(raw_cells, list) or not raw_cells:
        raise ValueError("plan['cells'] must be a non-empty list")
    for cell in raw_cells:
        _validate_cell_name(cell)

    original_bytes = target_path.read_bytes()
    original_sha256 = _sha256_bytes(original_bytes)
    text = original_bytes.decode("utf-8", errors="replace")
    original_lines = len(text.splitlines())

    if language == "python":
        files_map, facade_content, exported_symbols = _generate_python_files(
            text=text,
            plan=plan,
            target_path=target_path,
            cells_dir_path=cells_dir_path,
            repo_root=repo_root,
        )
    else:
        files_map, facade_content, exported_symbols = _generate_polyglot_files(
            text=text,
            plan=plan,
            target_path=target_path,
            cells_dir_path=cells_dir_path,
        )

    facade_lines = len(facade_content.splitlines())
    planned_files = sorted(p.relative_to(repo_root).as_posix() for p in files_map) + [target_rel]

    if dry_run:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "dry_run": True,
            "target_file": target_rel,
            "language": language,
            "cells_dir": cells_dir_rel,
            "original_lines": original_lines,
            "facade_lines": facade_lines,
            "original_sha256": original_sha256,
            "planned_files": planned_files,
            "facade_preview": facade_content,
            "plan": plan,
            "created_files": [],
            "modified_files": [],
            "exported_symbols": exported_symbols,
            "verification_result": None,
            "rolled_back": False,
            "rollback_verified_sha256": False,
            "error": None,
            "summary": (
                f"[DRY-RUN] Planned Strangler-Fig split of {target_rel} ({original_lines} LOC -> "
                f"{facade_lines} LOC facade + {len(files_map)} cell files in {cells_dir_rel}/)."
            ),
        }

    # Optional backup before mutation.
    if backup_dir is not None:
        backup_root = Path(backup_dir).resolve()
        backup_root.mkdir(parents=True, exist_ok=True)
        dst = backup_root / target_rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(original_bytes)
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "target_file": target_rel,
            "original_sha256": original_sha256,
            "backup_path": str(dst),
        }
        (backup_root / "backup_manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )

    created_dirs: list[Path] = []
    created_files: list[Path] = []

    def _ensure_dir(d: Path) -> None:
        missing: list[Path] = []
        cur = d
        while not cur.exists() and cur != repo_root and cur != cur.parent:
            missing.append(cur)
            cur = cur.parent
        for part in reversed(missing):
            part.mkdir(exist_ok=True)
            created_dirs.append(part)

    try:
        _ensure_dir(cells_dir_path)
        for path, content in files_map.items():
            _ensure_dir(path.parent)
            existed = path.exists()
            path.write_text(content, encoding="utf-8")
            if not existed:
                created_files.append(path)

        target_path.write_text(facade_content, encoding="utf-8")

        verification_result: dict[str, Any] = {"ok": True}
        if language == "python":
            py_files = [target_path, *[p for p in files_map if p.suffix == ".py"]]
            py_ok, py_res = _verify_python_apply(
                repo_root=repo_root,
                target_path=target_path,
                written_py_files=py_files,
                exported_symbols=exported_symbols,
            )
            verification_result["python"] = py_res
            if not py_ok:
                verification_result["ok"] = False
                verified_rb, restored_sha = _atomic_rollback(
                    target_path=target_path,
                    original_bytes=original_bytes,
                    original_sha256=original_sha256,
                    created_files=created_files,
                    created_dirs=created_dirs,
                )
                if emit_ledger:
                    _emit_architect_decision_effect(
                        action="apply_strangler_split",
                        consumer_id="architect.cli.apply",
                        activation_mechanism="fractalpus/architect/strangler_applier.py:apply_strangler_split",
                        before=f"monolith:{original_sha256[:12]}",
                        after=f"rolled_back:python_verify_failed:verified={verified_rb}",
                        receipt_id=f"apply_rollback:{target_rel}:{original_sha256[:12]}",
                        effective=False,
                        ops_dir=repo_root / ".ops",
                        detail={
                            "dry_run": False,
                            "target_file": target_rel,
                            "language": language,
                            "rolled_back": True,
                            "reason": "python_verification_failed",
                        },
                    )
                return {
                    "schema_version": SCHEMA_VERSION,
                    "ok": False,
                    "dry_run": False,
                    "target_file": target_rel,
                    "language": language,
                    "cells_dir": cells_dir_rel,
                    "original_lines": original_lines,
                    "facade_lines": facade_lines,
                    "original_sha256": original_sha256,
                    "restored_sha256": restored_sha,
                    "created_files": [],
                    "modified_files": [],
                    "exported_symbols": exported_symbols,
                    "verification_result": verification_result,
                    "rolled_back": True,
                    "rollback_verified_sha256": verified_rb,
                    "error": f"Python verification failed: {py_res.get('error') or py_res.get('stderr')}",
                    "summary": f"[ROLLED BACK] Python verification failed for {target_rel}.",
                }

        if verify_cmd:
            cmd_parts = _split_verify_cmd(verify_cmd)
            try:
                proc = subprocess.run(
                    cmd_parts,
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    timeout=120,
                    shell=False,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                cmd_res = {
                    "command": verify_cmd,
                    "returncode": proc.returncode,
                    "stdout": proc.stdout,
                    "stderr": proc.stderr,
                    "ok": proc.returncode == 0,
                }
            except (OSError, subprocess.TimeoutExpired) as exc:
                cmd_res = {
                    "command": verify_cmd,
                    "returncode": -1,
                    "stdout": "",
                    "stderr": str(exc),
                    "ok": False,
                }
            verification_result["verify_cmd"] = cmd_res
            if not cmd_res["ok"]:
                verification_result["ok"] = False
                verified_rb, restored_sha = _atomic_rollback(
                    target_path=target_path,
                    original_bytes=original_bytes,
                    original_sha256=original_sha256,
                    created_files=created_files,
                    created_dirs=created_dirs,
                )
                if emit_ledger:
                    _emit_architect_decision_effect(
                        action="apply_strangler_split",
                        consumer_id="architect.cli.apply",
                        activation_mechanism="fractalpus/architect/strangler_applier.py:apply_strangler_split",
                        before=f"monolith:{original_sha256[:12]}",
                        after=f"rolled_back:verify_cmd_failed:exit={cmd_res['returncode']}",
                        receipt_id=f"apply_rollback:{target_rel}:{original_sha256[:12]}",
                        effective=False,
                        ops_dir=repo_root / ".ops",
                        detail={
                            "dry_run": False,
                            "target_file": target_rel,
                            "language": language,
                            "rolled_back": True,
                            "reason": "verify_cmd_failed",
                        },
                    )
                return {
                    "schema_version": SCHEMA_VERSION,
                    "ok": False,
                    "dry_run": False,
                    "target_file": target_rel,
                    "language": language,
                    "cells_dir": cells_dir_rel,
                    "original_lines": original_lines,
                    "facade_lines": facade_lines,
                    "original_sha256": original_sha256,
                    "restored_sha256": restored_sha,
                    "created_files": [],
                    "modified_files": [],
                    "exported_symbols": exported_symbols,
                    "verification_result": verification_result,
                    "rolled_back": True,
                    "rollback_verified_sha256": verified_rb,
                    "error": f"verify_cmd failed (exit {cmd_res['returncode']}): {cmd_res['stderr'].strip()}",
                    "summary": f"[ROLLED BACK] verify_cmd failed for {target_rel}.",
                }

        created_rel = sorted(p.relative_to(repo_root).as_posix() for p in created_files)
        if emit_ledger:
            _emit_architect_decision_effect(
                action="apply_strangler_split",
                consumer_id="architect.cli.apply",
                activation_mechanism="fractalpus/architect/strangler_applier.py:apply_strangler_split",
                before=f"monolith:{original_lines}_loc",
                after=f"split_facade:{facade_lines}_loc:created={len(created_rel)}",
                receipt_id=f"apply:{target_rel}:{original_sha256[:12]}",
                effective=True,
                ops_dir=repo_root / ".ops",
                detail={
                    "dry_run": False,
                    "target_file": target_rel,
                    "language": language,
                    "created_files": len(created_rel),
                    "rolled_back": False,
                },
            )
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "dry_run": False,
            "target_file": target_rel,
            "language": language,
            "cells_dir": cells_dir_rel,
            "original_lines": original_lines,
            "facade_lines": facade_lines,
            "original_sha256": original_sha256,
            "created_files": created_rel,
            "modified_files": [target_rel],
            "exported_symbols": exported_symbols,
            "verification_result": verification_result,
            "rolled_back": False,
            "rollback_verified_sha256": False,
            "error": None,
            "summary": (
                f"[APPLIED] Split {target_rel} ({original_lines} LOC -> {facade_lines} LOC facade) "
                f"into {len(created_rel)} cell files under {cells_dir_rel}/."
            ),
        }
    except Exception as exc:  # noqa: BLE001
        verified_rb, restored_sha = _atomic_rollback(
            target_path=target_path,
            original_bytes=original_bytes,
            original_sha256=original_sha256,
            created_files=created_files,
            created_dirs=created_dirs,
        )
        if emit_ledger:
            _emit_architect_decision_effect(
                action="apply_strangler_split",
                consumer_id="architect.cli.apply",
                activation_mechanism="fractalpus/architect/strangler_applier.py:apply_strangler_split",
                before=f"monolith:{original_sha256[:12]}",
                after=f"rolled_back:exception:{type(exc).__name__}",
                receipt_id=f"apply_rollback:{target_rel}:{original_sha256[:12]}",
                effective=False,
                ops_dir=repo_root / ".ops",
                detail={
                    "dry_run": False,
                    "target_file": target_rel,
                    "language": language,
                    "rolled_back": True,
                    "reason": type(exc).__name__,
                },
            )
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": False,
            "dry_run": False,
            "target_file": target_rel,
            "language": language,
            "cells_dir": cells_dir_rel,
            "original_lines": original_lines,
            "facade_lines": facade_lines,
            "original_sha256": original_sha256,
            "restored_sha256": restored_sha,
            "created_files": [],
            "modified_files": [],
            "exported_symbols": exported_symbols,
            "verification_result": {"ok": False, "error": str(exc)},
            "rolled_back": True,
            "rollback_verified_sha256": verified_rb,
            "error": str(exc),
            "summary": f"[ROLLED BACK] Exception during apply for {target_rel}: {exc}",
        }


def format_apply_summary(result: dict[str, Any]) -> str:
    """Format a human-readable summary of ``apply_strangler_split`` output."""
    status = "OK" if result.get("ok") else "FAILED"
    mode = "DRY-RUN" if result.get("dry_run") else "APPLY"
    lines = [
        f"Fractalpus Architect Strangler Apply [{mode}: {status}]",
        f"  Target:      {result.get('target_file', '')} ({result.get('language', '')})",
        f"  Cells dir:   {result.get('cells_dir', '')}",
        f"  Lines:       {result.get('original_lines', 0)} -> {result.get('facade_lines', 0)} (facade)",
        f"  Exports:     {len(result.get('exported_symbols', []))} symbols",
    ]
    if result.get("dry_run"):
        lines.append(f"  Planned:     {len(result.get('planned_files', []))} files")
    else:
        lines.append(f"  Created:     {len(result.get('created_files', []))} files")
    if result.get("rolled_back"):
        lines.append(
            f"  Rollback:    YES (sha256 verified={result.get('rollback_verified_sha256')})"
        )
    if result.get("error"):
        lines.append(f"  Error:       {result['error']}")
    return "\n".join(lines) + "\n"


def _build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog or "fractalpus architect apply",
        description="Automated Strangler-Fig cellular refactoring engine with atomic rollback.",
    )
    parser.add_argument(
        "target_file",
        nargs="?",
        default=None,
        help="Target monolith file to split (defaults to top contention lock).",
    )
    parser.add_argument(
        "--repo",
        default=".",
        help="Path to the repository (default: .).",
    )
    parser.add_argument(
        "--cells-dir",
        default=None,
        help="Optional directory for extracted cell modules.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview planned changes without writing files (default unless --apply).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply Strangler-Fig refactoring to disk with verification & atomic rollback.",
    )
    parser.add_argument(
        "--verify-cmd",
        default=None,
        help="Optional shell-free verification command to run after apply.",
    )
    parser.add_argument(
        "--backup-dir",
        default=None,
        help="Optional backup directory for original file snapshot.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON receipt to stdout.",
    )
    return parser


def main(argv: list[str] | None = None, prog: str | None = None) -> int:
    parser = _build_parser(prog=prog)
    args = parser.parse_args(argv)

    dry_run = True if args.dry_run or not args.apply else False
    target_file = args.target_file
    if not target_file:
        radar = scan_contention(repo_path=args.repo, top_n=1, emit_ledger=False)
        top_locks = radar.get("top_locks", []) if isinstance(radar, dict) else []
        if not top_locks or not isinstance(top_locks[0], dict) or not top_locks[0].get("path"):
            err = {"ok": False, "error": "No contention targets found in repository."}
            if args.json:
                print(json.dumps(err, indent=2))
            else:
                print(err["error"], file=sys.stderr)
            return 2
        target_file = str(top_locks[0]["path"])

    try:
        result = apply_strangler_split(
            target_file,
            repo_path=args.repo,
            cells_dir=args.cells_dir,
            dry_run=dry_run,
            verify_cmd=args.verify_cmd,
            backup_dir=args.backup_dir,
            emit_ledger=(not dry_run),
        )
    except (FileNotFoundError, ValueError) as exc:
        err = {"ok": False, "error": str(exc)}
        if args.json:
            print(json.dumps(err, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(format_apply_summary(result), end="")
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
