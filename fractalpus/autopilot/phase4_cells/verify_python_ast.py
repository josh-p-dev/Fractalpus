"""Python AST extraction and unresolved-call verification helpers for Phase 4."""

from __future__ import annotations

import ast
from collections.abc import Sequence

from ._shared import (
    _PY_BUILTINS,
    _PY_OVERLOAD_DECORATORS,
    _PyFuncSig,
    SemanticViolation,
)


def _decorator_name(dec: ast.expr) -> str:
    if isinstance(dec, ast.Name):
        return dec.id
    if isinstance(dec, ast.Attribute):
        parent = _decorator_name(dec.value)
        return f"{parent}.{dec.attr}" if parent else dec.attr
    if isinstance(dec, ast.Call):
        return _decorator_name(dec.func)
    return ""


def _is_overload_or_accessor(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in node.decorator_list:
        dname = _decorator_name(dec)
        if dname in _PY_OVERLOAD_DECORATORS or dname.endswith(".overload"):
            return True
        if dname.endswith(".setter") or dname.endswith(".deleter") or dname.endswith(".getter"):
            return True
    return False


def _extract_py_func_sig(node: ast.FunctionDef | ast.AsyncFunctionDef, rel_path: str) -> _PyFuncSig:
    args = node.args
    posonly = tuple(a.arg for a in args.posonlyargs)
    regular = tuple(a.arg for a in args.args)
    kwonly = tuple(a.arg for a in args.kwonlyargs)
    total_pos = len(posonly) + len(regular)
    num_defaults = len(args.defaults)
    required_pos = max(0, total_pos - num_defaults)
    has_vararg = args.vararg is not None
    has_kwarg = args.kwarg is not None
    max_pos = None if has_vararg else total_pos
    req_kwonly = frozenset(
        a.arg for a, d in zip(args.kwonlyargs, args.kw_defaults) if d is None
    )
    return _PyFuncSig(
        name=node.name,
        file_path=rel_path,
        line=node.lineno,
        posonly_names=posonly,
        arg_names=regular,
        kwonly_names=kwonly,
        required_pos_count=required_pos,
        max_pos_count=max_pos,
        valid_kw_names=frozenset(regular) | frozenset(kwonly),
        required_kwonly=req_kwonly,
        has_vararg=has_vararg,
        has_kwarg=has_kwarg,
    )


def _extract_py_exported_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    names.add(tgt.id)
                elif isinstance(tgt, (ast.Tuple, ast.List)):
                    for elt in tgt.elts:
                        if isinstance(elt, ast.Name):
                            names.add(elt.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    names.add(alias.asname or alias.name)
    return names


def _collect_py_target_names(target: ast.AST, out: set[str]) -> None:
    if isinstance(target, ast.Name):
        out.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _collect_py_target_names(elt, out)
    elif isinstance(target, ast.Starred):
        _collect_py_target_names(target.value, out)


def _collect_py_block_locals(stmts: Sequence[ast.stmt]) -> set[str]:
    """Collect names bound directly in a scope body (not descending into nested defs/classes)."""
    names: set[str] = set()
    stack: list[ast.AST] = list(stmts)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            continue
        if isinstance(node, ast.Lambda):
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
            continue
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    names.add(alias.asname or alias.name)
            continue
        if isinstance(node, ast.Assign):
            for t in node.targets:
                _collect_py_target_names(t, names)
        elif isinstance(node, ast.AnnAssign):
            _collect_py_target_names(node.target, names)
        elif isinstance(node, ast.AugAssign):
            _collect_py_target_names(node.target, names)
        elif isinstance(node, ast.NamedExpr):
            names.add(node.target.id)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            _collect_py_target_names(node.target, names)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    _collect_py_target_names(item.optional_vars, names)
        elif isinstance(node, ast.ExceptHandler):
            if node.name:
                names.add(node.name)
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                stack.append(child)
    return names


def _check_py_unresolved_calls(
    rel_path: str,
    tree: ast.Module,
    mod_bindings: dict[str, str],
    exports_by_file: dict[str, set[str]],
    parsed_trees: dict[str, ast.Module],
) -> list[SemanticViolation]:
    violations: list[SemanticViolation] = []
    has_star_import = any(
        isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names)
        for n in ast.walk(tree)
    )

    def _visit_node(node: ast.AST, scopes: list[set[str]], in_class: bool = False) -> None:
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and not has_star_import:
                fname = node.func.id
                if fname not in _PY_BUILTINS and not any(fname in sc for sc in scopes):
                    violations.append(
                        SemanticViolation(
                            stage="deleted_callee",
                            severity="ERROR",
                            file_path=rel_path,
                            symbol=fname,
                            message=(
                                f"Unresolved/deleted callee '{fname}' called at line {node.lineno}"
                            ),
                            line=node.lineno,
                        )
                    )
            elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                mod_file = mod_bindings.get(node.func.value.id)
                if mod_file is not None and mod_file in parsed_trees:
                    if node.func.attr not in exports_by_file.get(mod_file, set()):
                        violations.append(
                            SemanticViolation(
                                stage="deleted_callee",
                                severity="ERROR",
                                file_path=rel_path,
                                symbol=node.func.attr,
                                message=(
                                    f"Unresolved/deleted callee '{node.func.value.id}.{node.func.attr}' "
                                    f"is not defined/exported in '{mod_file}'"
                                ),
                                line=node.lineno,
                            )
                        )
            for child in ast.iter_child_nodes(node):
                _visit_node(child, scopes, in_class=in_class)
            return

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                _visit_node(dec, scopes, in_class=in_class)
            for default in node.args.defaults:
                _visit_node(default, scopes, in_class=in_class)
            for kw_default in node.args.kw_defaults:
                if kw_default is not None:
                    _visit_node(kw_default, scopes, in_class=in_class)
            local_scope: set[str] = set()
            for a in (
                *node.args.posonlyargs,
                *node.args.args,
                *node.args.kwonlyargs,
            ):
                local_scope.add(a.arg)
            if node.args.vararg:
                local_scope.add(node.args.vararg.arg)
            if node.args.kwarg:
                local_scope.add(node.args.kwarg.arg)
            local_scope.update(_collect_py_block_locals(node.body))
            new_scopes = scopes + [local_scope]
            for stmt in node.body:
                _visit_node(stmt, new_scopes, in_class=False)
            return

        if isinstance(node, ast.ClassDef):
            for dec in node.decorator_list:
                _visit_node(dec, scopes, in_class=in_class)
            for base in node.bases:
                _visit_node(base, scopes, in_class=in_class)
            for kw in node.keywords:
                _visit_node(kw, scopes, in_class=in_class)
            cls_scope = _collect_py_block_locals(node.body)
            new_scopes = scopes + [cls_scope]
            for stmt in node.body:
                _visit_node(stmt, new_scopes, in_class=True)
            return

        if isinstance(node, ast.Lambda):
            for default in node.args.defaults:
                _visit_node(default, scopes, in_class=in_class)
            lam_scope = {a.arg for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)}
            if node.args.vararg:
                lam_scope.add(node.args.vararg.arg)
            if node.args.kwarg:
                lam_scope.add(node.args.kwarg.arg)
            _visit_node(node.body, scopes + [lam_scope], in_class=False)
            return

        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            comp_scope: set[str] = set()
            for gen in node.generators:
                _visit_node(gen.iter, scopes + [comp_scope], in_class=in_class)
                _collect_py_target_names(gen.target, comp_scope)
                for if_clause in gen.ifs:
                    _visit_node(if_clause, scopes + [comp_scope], in_class=in_class)
            if isinstance(node, ast.DictComp):
                _visit_node(node.key, scopes + [comp_scope], in_class=in_class)
                _visit_node(node.value, scopes + [comp_scope], in_class=in_class)
            else:
                _visit_node(node.elt, scopes + [comp_scope], in_class=in_class)
            return

        if isinstance(node, ast.AnnAssign) and node.annotation is not None:
            if node.value is not None:
                _visit_node(node.value, scopes, in_class=in_class)
            return

        for child in ast.iter_child_nodes(node):
            _visit_node(child, scopes, in_class=in_class)

    module_scope = _collect_py_block_locals(tree.body)
    for stmt in tree.body:
        _visit_node(stmt, [module_scope], in_class=False)
    return violations


__all__ = [
    "_check_py_unresolved_calls",
    "_collect_py_block_locals",
    "_collect_py_target_names",
    "_decorator_name",
    "_extract_py_exported_names",
    "_extract_py_func_sig",
    "_is_overload_or_accessor",
]
