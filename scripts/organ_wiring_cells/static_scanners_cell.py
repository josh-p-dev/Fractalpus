"""Layer 1 cell: RULE 2 (sys.modules dead wiring) and RULE 4 (ledger provenance) scanners."""

from __future__ import annotations

import ast
from typing import Any

from .consumption_analysis_cell import _walk_scope_nodes
from .policy_constants_cell import (
    _LEDGER_CALL_NAMES,
    _LEDGER_WRITER_MARKERS,
    CANONICAL_PROVENANCES,
    _norm_path,
)


def _is_sys_modules_attr(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "modules"
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
    )


def scan_sys_modules_dead_wiring(
    source: str,
    rel_path: str,
    *,
    tree: ast.Module | None = None,
) -> list[dict[str, Any]]:
    """RULE 2: Reject ``sys.modules.get('fractalpus.*')`` without a real import fallback."""
    if source.isascii() and ("sys" not in source or "modules" not in source):
        return []
    parsed_tree = tree if tree is not None else ast.parse(source, filename=rel_path)
    findings: list[dict[str, Any]] = []

    # Collect module-level real imports as valid fallbacks too.
    module_imports: set[str] = set()
    for stmt in parsed_tree.body:
        if isinstance(stmt, ast.Import):
            for a in stmt.names:
                module_imports.add(a.name)
        elif isinstance(stmt, ast.ImportFrom) and stmt.module:
            module_imports.add(stmt.module)
            for a in stmt.names:
                module_imports.add(f"{stmt.module}.{a.name}")

    scopes: list[ast.AST] = [parsed_tree]
    for node in ast.walk(parsed_tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scopes.append(node)

    for scope in scopes:
        if isinstance(scope, ast.FunctionDef) and scope.name == "get_facade_module":
            continue
        lookups: list[tuple[int, str]] = []
        scope_imports: set[str] = set(module_imports)
        dyn_literal_targets: set[str] = set()
        has_var_dynamic_loader = False

        for node in _walk_scope_nodes(scope):
            if isinstance(node, ast.Import):
                for a in node.names:
                    scope_imports.add(a.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                scope_imports.add(stmt_mod := node.module)
                for a in node.names:
                    scope_imports.add(f"{stmt_mod}.{a.name}")
            elif isinstance(node, ast.Call):
                func = node.func
                fname = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else None)
                if fname in {"import_module", "spec_from_file_location", "__import__"}:
                    if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                        dyn_literal_targets.add(node.args[0].value.strip())
                    else:
                        has_var_dynamic_loader = True
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr == "get"
                    and _is_sys_modules_attr(func.value)
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                    and node.args[0].value.startswith("fractalpus")
                ):
                    lookups.append((getattr(node, "lineno", 1), node.args[0].value))

        if has_var_dynamic_loader:
            continue
        for lineno, target in lookups:
            if any(
                imp == target or imp.startswith(target + ".")
                for imp in (*scope_imports, *dyn_literal_targets)
            ):
                continue
            findings.append(
                {
                    "rule": "sys_modules_dead_wiring",
                    "file": _norm_path(rel_path),
                    "line": lineno,
                    "organ_id": target,
                    "classification": "INTEGRATION_GAP",
                    "message": (
                        f"Dead sys.modules-only wiring: sys.modules.get({target!r}) has no real "
                        "import / importlib fallback in scope."
                    ),
                    "remediation": f"Import {target} directly (or via importlib.import_module) when absent from sys.modules.",
                }
            )
    return findings


def _is_bad_provenance_expr(node: ast.AST) -> str | None:
    if isinstance(node, ast.Dict):
        return "dict literal"
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return f"{type(node).__name__.lower()} literal"
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
        return "dict(...) call"
    if isinstance(node, ast.IfExp):
        return _is_bad_provenance_expr(node.body) or _is_bad_provenance_expr(node.orelse)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, str):
            if node.value not in CANONICAL_PROVENANCES:
                return f"non-canonical string {node.value!r}"
            return None
        return f"non-string constant {node.value!r}"
    return None


def scan_ledger_provenance(
    source: str,
    rel_path: str,
    *,
    tree: ast.Module | None = None,
) -> list[dict[str, Any]]:
    """RULE 4: Enforce canonical string provenance on all capability_ledger.jsonl writes."""
    if not any(marker in source for marker in _LEDGER_WRITER_MARKERS):
        return []
    parsed_tree = tree if tree is not None else ast.parse(source, filename=rel_path)
    findings: list[dict[str, Any]] = []
    seen: set[int] = set()

    for node in ast.walk(parsed_tree):
        if isinstance(node, ast.Dict):
            for key, val in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value == "provenance" and val is not None:
                    bad = _is_bad_provenance_expr(val)
                    lineno = getattr(val, "lineno", getattr(node, "lineno", 1))
                    if bad and lineno not in seen:
                        seen.add(lineno)
                        findings.append(
                            {
                                "rule": "invalid_ledger_provenance",
                                "file": _norm_path(rel_path),
                                "line": lineno,
                                "message": (
                                    f"capability_ledger.jsonl record sets 'provenance' to {bad}; "
                                    f"must be one of {sorted(CANONICAL_PROVENANCES)}."
                                ),
                                "remediation": "Pass canonical string provenance ('live_execution' | 'dry_run' | 'synthetic_test') and move metadata into 'detail'.",
                            }
                        )
        elif isinstance(node, ast.Call):
            func = node.func
            fname = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else None)
            if fname in _LEDGER_CALL_NAMES:
                for kw in node.keywords:
                    if kw.arg == "provenance":
                        bad = _is_bad_provenance_expr(kw.value)
                        lineno = getattr(kw.value, "lineno", getattr(node, "lineno", 1))
                        if bad and lineno not in seen:
                            seen.add(lineno)
                            findings.append(
                                {
                                    "rule": "invalid_ledger_provenance",
                                    "file": _norm_path(rel_path),
                                    "line": lineno,
                                    "message": (
                                        f"{fname}(..., provenance=...) passes {bad}; "
                                        f"must be one of {sorted(CANONICAL_PROVENANCES)}."
                                    ),
                                    "remediation": "Pass canonical string provenance ('live_execution' | 'dry_run' | 'synthetic_test').",
                                }
                            )
    return findings
