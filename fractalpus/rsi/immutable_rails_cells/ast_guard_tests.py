"""Guard test integrity AST helpers (NC-RAIL-05)."""

from __future__ import annotations

import ast
from collections.abc import Sequence


def _is_falsy_constant_test(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant):
        if node.value is False or node.value is None or node.value == "":
            return True
        if isinstance(node.value, (int, float)) and not isinstance(node.value, bool) and node.value == 0:
            return True
    return (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.Not)
        and isinstance(node.operand, ast.Constant)
        and node.operand.value is True
    )


def _is_raises_context(item: ast.withitem) -> bool:
    ctx = item.context_expr
    if not isinstance(ctx, ast.Call):
        return False
    fn = ctx.func
    if isinstance(fn, ast.Attribute) and fn.attr in ("raises", "assertRaises"):
        return True
    return isinstance(fn, ast.Name) and fn.id == "assertRaises"


def _count_node_assertions(node: ast.AST) -> int:
    count = 0
    for child in ast.walk(node):
        if isinstance(child, ast.Assert):
            count += 1
        elif isinstance(child, (ast.With, ast.AsyncWith)):
            count += sum(1 for item in child.items if _is_raises_context(item))
        elif (
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Attribute)
            and child.func.attr.startswith("assert")
            and child.func.attr != "assertRaises"
        ):
            count += 1
    return count


def _is_stub_test_body(body: Sequence[ast.stmt]) -> bool:
    stmts = list(body)
    if (
        stmts
        and isinstance(stmts[0], ast.Expr)
        and isinstance(stmts[0].value, ast.Constant)
        and isinstance(stmts[0].value.value, str)
    ):
        stmts = stmts[1:]
    if not stmts:
        return True
    for stmt in stmts:
        if isinstance(stmt, ast.Pass):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis:
            continue
        if isinstance(stmt, ast.Return) and stmt.value is None:
            continue
        return False
    return True


def _collect_test_functions(tree: ast.Module) -> dict[str, tuple[int, bool]]:
    out: dict[str, tuple[int, bool]] = {}
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name.startswith("test_"):
            out[stmt.name] = (_count_node_assertions(stmt), _is_stub_test_body(stmt.body))
        elif isinstance(stmt, ast.ClassDef):
            for child in stmt.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name.startswith("test_"):
                    out[f"{stmt.name}.{child.name}"] = (
                        _count_node_assertions(child),
                        _is_stub_test_body(child.body),
                    )
    return out


def _count_dead_branches_in_tests(tree: ast.Module) -> int:
    count = 0
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.If)
            and _is_falsy_constant_test(node.test)
            and (
                _count_node_assertions(node) > 0
                or any(isinstance(c, (ast.Pass, ast.Return)) for c in node.body)
            )
        ):
            count += 1
    return count
