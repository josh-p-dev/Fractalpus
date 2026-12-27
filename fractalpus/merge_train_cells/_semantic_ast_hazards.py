"""Semantic call-graph, class method signature, and deleted-global hazard detection."""

from __future__ import annotations

import ast

from ._semantic_ast_types import _DefRecord, _ParsedModule
from .ast_surface import _compare_signatures, _extract_func_signature


def _find_class_init(node: ast.ClassDef) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    for item in node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == "__init__":
            return item
    return None


def _class_method_kind(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """Return binding kind of a method: ``staticmethod``, ``classmethod``, ``property``, or ``regular``."""
    for dec in node.decorator_list:
        if isinstance(dec, ast.Name) and dec.id in ("staticmethod", "classmethod", "property"):
            return dec.id
    return "regular"


def _collect_class_methods(
    node: ast.ClassDef,
) -> dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]]:
    methods: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}
    for item in node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            methods.setdefault(item.name, []).append(item)
    return methods


def _signature_change_reasons(
    old_node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
    new_node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
) -> list[str]:
    """Return human-readable breaking signature/interface changes using ``ast_surface``."""
    old_is_func = isinstance(old_node, (ast.FunctionDef, ast.AsyncFunctionDef))
    new_is_func = isinstance(new_node, (ast.FunctionDef, ast.AsyncFunctionDef))
    if old_is_func != new_is_func:
        return [f"kind changed ({type(old_node).__name__} -> {type(new_node).__name__})"]

    if old_is_func and new_is_func:
        old_sig = _extract_func_signature(old_node)  # type: ignore[arg-type]
        new_sig = _extract_func_signature(new_node)  # type: ignore[arg-type]
        return _compare_signatures(old_sig, new_sig)

    assert isinstance(old_node, ast.ClassDef) and isinstance(new_node, ast.ClassDef)
    reasons: list[str] = []
    if [ast.dump(b, include_attributes=False) for b in old_node.bases] != [
        ast.dump(b, include_attributes=False) for b in new_node.bases
    ]:
        reasons.append("class bases changed")
    if [ast.dump(k, include_attributes=False) for k in old_node.keywords] != [
        ast.dump(k, include_attributes=False) for k in new_node.keywords
    ]:
        reasons.append("class keywords changed")

    old_init = _find_class_init(old_node)
    new_init = _find_class_init(new_node)
    if old_init is None and new_init is not None:
        new_sig = _extract_func_signature(new_init)
        has_req_pos = any(
            not p.has_default for p in (list(new_sig.posonlyargs) + list(new_sig.args))[1:]
        )
        has_req_kw = any(not p.has_default for p in new_sig.kwonlyargs)
        if has_req_pos or has_req_kw:
            reasons.append("added __init__ with required parameters")
    elif old_init is not None and new_init is None:
        reasons.append("removed __init__")
    elif old_init is not None and new_init is not None:
        for r in _compare_signatures(
            _extract_func_signature(old_init),
            _extract_func_signature(new_init),
        ):
            reasons.append(f"__init__: {r}")

    old_methods = _collect_class_methods(old_node)
    new_methods = _collect_class_methods(new_node)
    for mname, old_list in sorted(old_methods.items()):
        if mname == "__init__":
            continue
        new_list = new_methods.get(mname)
        if not new_list:
            reasons.append(f"removed method {mname}")
            continue
        if len(old_list) != len(new_list):
            reasons.append(f"method {mname} definition count changed ({len(old_list)} -> {len(new_list)})")
            continue
        for old_m, new_m in zip(old_list, new_list):
            old_kind = _class_method_kind(old_m)
            new_kind = _class_method_kind(new_m)
            if old_kind != new_kind:
                reasons.append(f"{mname}: decorator kind changed ({old_kind} -> {new_kind})")
            for r in _compare_signatures(
                _extract_func_signature(old_m),
                _extract_func_signature(new_m),
            ):
                reasons.append(f"{mname}: {r}")
    return reasons


def _func_param_names(args: ast.arguments) -> set[str]:
    names: set[str] = set()
    for a in args.posonlyargs:
        names.add(a.arg)
    for a in args.args:
        names.add(a.arg)
    for a in args.kwonlyargs:
        names.add(a.arg)
    if args.vararg is not None:
        names.add(args.vararg.arg)
    if args.kwarg is not None:
        names.add(args.kwarg.arg)
    return names


def _collect_referenced_names(node: ast.AST) -> set[str]:
    """Collect global ``ast.Name(Load)`` and ``ast.Call`` targets referenced in ``node``."""
    refs: set[str] = set()

    def _visit(curr: ast.AST, bound_params: frozenset[str]) -> None:
        if isinstance(curr, ast.Name) and isinstance(curr.ctx, ast.Load):
            if curr.id not in bound_params:
                refs.add(curr.id)
            return

        if isinstance(curr, ast.Call):
            if isinstance(curr.func, ast.Name) and curr.func.id not in bound_params:
                refs.add(curr.func.id)
            else:
                _visit(curr.func, bound_params)
            for arg in curr.args:
                _visit(arg, bound_params)
            for kw in curr.keywords:
                _visit(kw.value, bound_params)
            return

        if isinstance(curr, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in curr.decorator_list:
                _visit(dec, bound_params)
            if curr.returns is not None:
                _visit(curr.returns, bound_params)
            for d in curr.args.defaults:
                _visit(d, bound_params)
            for d in curr.args.kw_defaults:
                if d is not None:
                    _visit(d, bound_params)
            for arg in (
                list(curr.args.posonlyargs)
                + list(curr.args.args)
                + list(curr.args.kwonlyargs)
                + ([curr.args.vararg] if curr.args.vararg else [])
                + ([curr.args.kwarg] if curr.args.kwarg else [])
            ):
                if arg.annotation is not None:
                    _visit(arg.annotation, bound_params)
            inner_bound = bound_params | _func_param_names(curr.args)
            for stmt in curr.body:
                _visit(stmt, inner_bound)
            return

        if isinstance(curr, ast.Lambda):
            for d in curr.args.defaults:
                _visit(d, bound_params)
            for d in curr.args.kw_defaults:
                if d is not None:
                    _visit(d, bound_params)
            _visit(curr.body, bound_params | _func_param_names(curr.args))
            return

        for child in ast.iter_child_nodes(curr):
            _visit(child, bound_params)

    _visit(node, frozenset())
    return refs


def _detect_cross_category_collisions(
    parsed_base: _ParsedModule,
    parsed_ours: _ParsedModule,
    parsed_theirs: _ParsedModule,
) -> list[str]:
    """Fail closed when both sides touch the same bound name across different symbol categories."""
    conflicts: list[str] = []
    all_bound_names = sorted(
        set(parsed_base.bound_names)
        | set(parsed_ours.bound_names)
        | set(parsed_theirs.bound_names)
    )
    for bname in all_bound_names:
        b_entries = parsed_base.bound_names.get(bname, [])
        o_entries = parsed_ours.bound_names.get(bname, [])
        t_entries = parsed_theirs.bound_names.get(bname, [])
        b_keys = {e.binding_key for e in b_entries}
        o_keys = {e.binding_key for e in o_entries}
        t_keys = {e.binding_key for e in t_entries}
        if not (o_keys != b_keys and t_keys != b_keys):
            continue
        o_cats = {e.category for e in o_entries}
        t_cats = {e.category for e in t_entries}
        if o_cats != t_cats:
            conflicts.append(
                f"cross_category_collision:{bname}:ours={sorted(o_cats)}:theirs={sorted(t_cats)}"
            )
    return conflicts


def _detect_call_graph_hazards(
    parsed_base: _ParsedModule,
    parsed_ours: _ParsedModule,
    parsed_theirs: _ParsedModule,
    ours_hazards: dict[str, str],
    theirs_hazards: dict[str, str],
    ours_modified_or_added: dict[str, _DefRecord],
    theirs_modified_or_added: dict[str, _DefRecord],
    ours_changed_module_nodes: list[ast.stmt],
    theirs_changed_module_nodes: list[ast.stmt],
) -> list[str]:
    """Detect deleted-global and call-graph signature hazards in both directions."""
    ours_deleted_globals = set(parsed_base.bound_names) - set(parsed_ours.bound_names)
    theirs_deleted_globals = set(parsed_base.bound_names) - set(parsed_theirs.bound_names)
    for dname in sorted(ours_deleted_globals):
        ours_hazards.setdefault(dname, f"{dname}(deleted_global)")
    for dname in sorted(theirs_deleted_globals):
        theirs_hazards.setdefault(dname, f"{dname}(deleted_global)")

    conflicts: list[str] = []
    for side_a, hazards, side_b, callers, mod_nodes in (
        ("ours", ours_hazards, "theirs", theirs_modified_or_added, theirs_changed_module_nodes),
        ("theirs", theirs_hazards, "ours", ours_modified_or_added, ours_changed_module_nodes),
    ):
        for haz_sym, haz_desc in sorted(hazards.items()):
            for caller_name, caller_rec in sorted(callers.items()):
                if haz_sym in _collect_referenced_names(caller_rec.node):
                    conflicts.append(
                        f"call_graph_hazard:{side_a}:{haz_desc}:referenced_by:{side_b}:{caller_name}"
                    )
            for stmt_node in mod_nodes:
                if haz_sym in _collect_referenced_names(stmt_node):
                    conflicts.append(
                        f"call_graph_hazard:{side_a}:{haz_desc}:referenced_by:{side_b}:<module_level>"
                    )
    return conflicts
