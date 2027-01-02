"""Layer 3: Import target resolution and fast test AST reference scanning."""

from __future__ import annotations

import ast

from .ast_scanner_cell import _collect_scope_data_in_body, _iter_target_names
from .constants_cell import _RawEdge, _strip_leading_dot_slash


def _resolve_module_parts(
    from_rel: str,
    level: int,
    parts: list[str],
    file_set: set[str],
) -> str | None:
    """Resolve dotted module parts (with optional relative import level) to a rel_path."""
    if level > 0:
        from_parts = from_rel.split("/")
        # Base directory is parent of from_rel; level=1 stays in that directory.
        base_parts = from_parts[:-1]
        up = level - 1
        if up > len(base_parts):
            return None
        prefix_parts = base_parts[: len(base_parts) - up] if up > 0 else base_parts
        target_parts = prefix_parts + parts
    else:
        target_parts = parts

    if not target_parts:
        return None

    rel_py = "/".join(target_parts) + ".py"
    if rel_py in file_set:
        return rel_py
    rel_init = "/".join(target_parts) + "/__init__.py"
    if rel_init in file_set:
        return rel_init
    return None


def _resolve_import_target(
    from_rel: str,
    to_name: str,
    file_set: set[str],
    symbols_by_file: dict[str, dict[str, str]],
) -> str | None:
    """Resolve an import target string to a file rel_path or file::symbol qual_id."""
    if not to_name:
        return None
    direct_norm = _strip_leading_dot_slash(to_name)
    if direct_norm in file_set:
        return direct_norm

    stripped = to_name.lstrip(".")
    level = len(to_name) - len(stripped)
    parts = [p for p in stripped.split(".") if p]
    if not parts:
        return None

    # 1. Whole target is a module (e.g. import a.b, from pkg import submod, from . import b)
    mod_rel = _resolve_module_parts(from_rel, level, parts, file_set)
    if mod_rel is not None:
        return mod_rel

    # 2. Target is module.symbol (e.g. from pkg.mod import func, from .mod import Cls)
    if len(parts) >= 2:
        parent_mod = _resolve_module_parts(from_rel, level, parts[:-1], file_set)
        if parent_mod is not None:
            sym_name = parts[-1]
            sym_qual = symbols_by_file.get(parent_mod, {}).get(sym_name)
            if sym_qual is not None:
                return sym_qual
            return parent_mod
    elif level > 0:
        # e.g. from . import sym_name (defined in __init__.py)
        pkg_init = _resolve_module_parts(from_rel, level, [], file_set)
        if pkg_init is not None:
            sym_qual = symbols_by_file.get(pkg_init, {}).get(parts[0])
            if sym_qual is not None:
                return sym_qual

    # 3. Bare-stem fallback for scripts/ and hooks/ modules
    if level == 0 and parts:

        def _resolve_under_prefix(prefix: str) -> str | None:
            prefixed = _resolve_module_parts(from_rel, 0, [prefix, *parts], file_set)
            if prefixed is not None:
                return prefixed
            if len(parts) >= 2:
                parent_mod = _resolve_module_parts(
                    from_rel, 0, [prefix, *parts[:-1]], file_set
                )
                if parent_mod is not None:
                    sym_qual = symbols_by_file.get(parent_mod, {}).get(parts[-1])
                    return sym_qual if sym_qual is not None else parent_mod
            return None

        scripts_target = _resolve_under_prefix("scripts")
        hooks_target = _resolve_under_prefix("hooks")
        if scripts_target is not None and hooks_target is None:
            return scripts_target
        if hooks_target is not None and scripts_target is None:
            return hooks_target
        if scripts_target is not None and hooks_target is not None:
            if from_rel.startswith("hooks/"):
                return hooks_target
            if from_rel.startswith(("scripts/", "tests/")):
                return scripts_target
            return None

    return None


def _test_tree_references_targets(
    tree: ast.Module,
    rel: str,
    target_files: set[str],
    file_set: set[str],
    symbols_by_file: dict[str, dict[str, str]],
    unique_changed_symbols: dict[str, str],
) -> bool:
    """Return True iff any import/call/dynamic-loader edge in ``tree`` resolves to ``target_files``."""
    edges: list[_RawEdge] = []
    seen_edges: set[tuple[str, str, str, int]] = set()
    scoped_aliases: dict[str, dict[str, tuple[str, str]]] = {}
    test_defs: set[str] = set()
    module_qual = f"{rel}::<module>"

    mod_aliases, mod_path_bindings, mod_parent_depths = _collect_scope_data_in_body(
        tree.body, module_qual, rel, edges, seen_edges
    )
    if mod_aliases:
        scoped_aliases[module_qual] = mod_aliases

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            test_defs.add(node.name)
            qual_id = f"{rel}::{node.name}"
            fn_aliases, _, _ = _collect_scope_data_in_body(
                node.body,
                qual_id,
                rel,
                edges,
                seen_edges,
                mod_path_bindings,
                mod_parent_depths,
            )
            if fn_aliases:
                scoped_aliases[qual_id] = fn_aliases
        elif isinstance(node, ast.ClassDef):
            test_defs.add(node.name)
            cls_qual = f"{rel}::{node.name}"
            cls_aliases, cls_path_bindings, cls_parent_depths = _collect_scope_data_in_body(
                node.body,
                cls_qual,
                rel,
                edges,
                seen_edges,
                mod_path_bindings,
                mod_parent_depths,
            )
            if cls_aliases:
                scoped_aliases[cls_qual] = cls_aliases
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    m_qual = f"{rel}::{node.name}.{item.name}"
                    m_aliases, _, _ = _collect_scope_data_in_body(
                        item.body,
                        m_qual,
                        rel,
                        edges,
                        seen_edges,
                        cls_path_bindings,
                        cls_parent_depths,
                    )
                    if m_aliases:
                        scoped_aliases[m_qual] = m_aliases
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                for name in _iter_target_names(target):
                    if not (name.startswith("__") and name.endswith("__")):
                        test_defs.add(name)
        elif isinstance(node, ast.AnnAssign):
            for name in _iter_target_names(node.target):
                if not (name.startswith("__") and name.endswith("__")):
                    test_defs.add(name)

    def _hits_target(resolved: str | None) -> bool:
        return resolved is not None and resolved.split("::", 1)[0] in target_files

    module_aliases = scoped_aliases.get(module_qual, {})
    for edge in edges:
        if edge.kind == "import":
            if _hits_target(
                _resolve_import_target(rel, edge.to_name, file_set, symbols_by_file)
            ):
                return True
            continue

        parts = edge.to_name.split(".")
        first = parts[0]
        local_aliases = (
            scoped_aliases.get(edge.from_qual, {})
            if edge.from_qual != module_qual
            else {}
        )
        aliases = (
            {**module_aliases, **local_aliases} if local_aliases else module_aliases
        )
        alias_entry = aliases.get(first)
        if alias_entry is not None:
            raw_target, _alias_kind = alias_entry
            if len(parts) == 1:
                if _hits_target(
                    _resolve_import_target(rel, raw_target, file_set, symbols_by_file)
                ):
                    return True
            else:
                combined = f"{raw_target}.{'.'.join(parts[1:])}"
                if _hits_target(
                    _resolve_import_target(rel, combined, file_set, symbols_by_file)
                ):
                    return True
                if _hits_target(
                    _resolve_import_target(rel, raw_target, file_set, symbols_by_file)
                ):
                    return True
        elif (
            len(parts) == 1
            and first not in test_defs
            and _hits_target(unique_changed_symbols.get(first))
        ):
            return True

    return False
