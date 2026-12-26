"""Python cone semantic verification cell for Phase 4 semantic gate."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Sequence

from ._shared import SemanticViolation, _facade_attr, _PyFuncSig
from .cone_discovery import _resolve_py_import
from .syntax_scanners import _check_conflict_markers
from .verify_python_ast import (
    _check_py_unresolved_calls,
    _extract_py_exported_names,
    _extract_py_func_sig,
    _is_overload_or_accessor,
)


def _verify_python_cone(
    repo_root: Path,
    py_cone_files: Sequence[str],
    all_file_set: set[str],
    py_index: dict[str, str],
) -> tuple[list[SemanticViolation], list[SemanticViolation]]:
    """Return ``(stage1_violations, stage2_import_violations)`` for Python files."""
    resolve_py_import = _facade_attr("_resolve_py_import", _resolve_py_import)
    extract_py_exported_names = _facade_attr(
        "_extract_py_exported_names", _extract_py_exported_names
    )
    extract_py_func_sig = _facade_attr("_extract_py_func_sig", _extract_py_func_sig)
    check_py_unresolved_calls = _facade_attr(
        "_check_py_unresolved_calls", _check_py_unresolved_calls
    )

    stage1: list[SemanticViolation] = []
    stage2: list[SemanticViolation] = []

    parsed_trees: dict[str, ast.Module] = {}
    sigs_by_file: dict[str, dict[str, _PyFuncSig]] = {}
    exports_by_file: dict[str, set[str]] = {}

    # Parse all Python files in cone + their direct internal targets
    files_to_parse: set[str] = set(py_cone_files)
    queue: list[str] = list(py_cone_files)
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
        if rel in files_to_parse:
            cm_viols = _check_conflict_markers(rel, src)
            if cm_viols:
                stage1.extend(cm_viols)
                continue
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError as exc:
            if rel in files_to_parse:
                stage1.append(
                    SemanticViolation(
                        stage="ast_parse",
                        severity="ERROR",
                        file_path=rel,
                        symbol=None,
                        message=f"Python SyntaxError: {exc.msg}",
                        line=exc.lineno,
                    )
                )
            continue

        parsed_trees[rel] = tree
        exports_by_file[rel] = extract_py_exported_names(tree)
        file_sigs: dict[str, _PyFuncSig] = {}
        seen_defs: dict[str, int] = {}

        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not _is_overload_or_accessor(node):
                    if node.name in seen_defs and rel in files_to_parse:
                        stage1.append(
                            SemanticViolation(
                                stage="symbol_binding",
                                severity="ERROR",
                                file_path=rel,
                                symbol=node.name,
                                message=(
                                    f"Duplicate top-level definition '{node.name}' "
                                    f"(first defined at line {seen_defs[node.name]})"
                                ),
                                line=node.lineno,
                            )
                        )
                    seen_defs[node.name] = node.lineno
                    file_sigs[node.name] = extract_py_func_sig(node, rel)
            elif isinstance(node, ast.ClassDef):
                if node.name in seen_defs and rel in files_to_parse:
                    stage1.append(
                        SemanticViolation(
                            stage="symbol_binding",
                            severity="ERROR",
                            file_path=rel,
                            symbol=node.name,
                            message=(
                                f"Duplicate top-level class '{node.name}' "
                                f"(first defined at line {seen_defs[node.name]})"
                            ),
                            line=node.lineno,
                        )
                    )
                seen_defs[node.name] = node.lineno

        sigs_by_file[rel] = file_sigs

        # Discover direct internal imports to inspect their exports & signatures
        if rel in files_to_parse:
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        tgt = py_index.get(alias.name)
                        if tgt and tgt not in seen:
                            queue.append(tgt)
                elif isinstance(node, ast.ImportFrom):
                    tgt = resolve_py_import(rel, node.module, node.level, py_index)
                    if tgt and tgt not in seen:
                        queue.append(tgt)

    # Verify cross-file imports & call-site signature contracts in cone files
    for rel in py_cone_files:
        tree = parsed_trees.get(rel)
        if tree is None:
            continue

        # Local symbol binding map: local_name -> (target_file, target_symbol)
        func_bindings: dict[str, tuple[str, str]] = {
            name: (rel, name) for name in sigs_by_file.get(rel, {})
        }
        mod_bindings: dict[str, str] = {}

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    tgt = py_index.get(alias.name)
                    if tgt:
                        local_mod = alias.asname or alias.name.split(".")[0]
                        if alias.asname or "." not in alias.name:
                            mod_bindings[local_mod] = tgt
            elif isinstance(node, ast.ImportFrom):
                tgt = resolve_py_import(rel, node.module, node.level, py_index)
                if not tgt:
                    continue
                tgt_exports = exports_by_file.get(tgt, set())
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    local_name = alias.asname or alias.name
                    # Check if importing a submodule of a package
                    sub_mod = f"{node.module}.{alias.name}" if node.module else alias.name
                    sub_tgt = resolve_py_import(rel, sub_mod, node.level, py_index)
                    if sub_tgt is not None:
                        mod_bindings[local_name] = sub_tgt
                        continue
                    if tgt in parsed_trees and alias.name not in tgt_exports:
                        stage2.append(
                            SemanticViolation(
                                stage="cross_file_imports",
                                severity="ERROR",
                                file_path=rel,
                                symbol=alias.name,
                                message=(
                                    f"Broken import: '{alias.name}' is not defined/exported in '{tgt}'"
                                ),
                                line=node.lineno,
                            )
                        )
                    elif alias.name in sigs_by_file.get(tgt, {}):
                        func_bindings[local_name] = (tgt, alias.name)

        # Check all call sites in this file
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            target_sig: _PyFuncSig | None = None
            if isinstance(node.func, ast.Name):
                binding = func_bindings.get(node.func.id)
                if binding is not None:
                    target_sig = sigs_by_file.get(binding[0], {}).get(binding[1])
            elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                mod_file = mod_bindings.get(node.func.value.id)
                if mod_file is not None:
                    target_sig = sigs_by_file.get(mod_file, {}).get(node.func.attr)

            if target_sig is None:
                continue

            has_starred = any(isinstance(a, ast.Starred) for a in node.args)
            has_double_star = any(kw.arg is None for kw in node.keywords)
            n_pos = len(node.args)
            passed_kw_names = [kw.arg for kw in node.keywords if kw.arg is not None]

            # 1. Unknown keyword argument check
            if not target_sig.has_kwarg:
                for kw_name in passed_kw_names:
                    if kw_name not in target_sig.valid_kw_names:
                        stage1.append(
                            SemanticViolation(
                                stage="signature_contract",
                                severity="ERROR",
                                file_path=rel,
                                symbol=target_sig.name,
                                message=(
                                    f"Call to '{target_sig.name}' (defined in {target_sig.file_path}) "
                                    f"passes unknown keyword argument '{kw_name}'; "
                                    f"valid params: {sorted(target_sig.valid_kw_names)}"
                                ),
                                line=node.lineno,
                            )
                        )

            # 2. Duplicate positional + keyword argument check
            if not has_starred:
                all_pos_names = target_sig.posonly_names + target_sig.arg_names
                supplied_pos = set(all_pos_names[:n_pos])
                for kw_name in passed_kw_names:
                    if kw_name in supplied_pos:
                        stage1.append(
                            SemanticViolation(
                                stage="signature_contract",
                                severity="ERROR",
                                file_path=rel,
                                symbol=target_sig.name,
                                message=(
                                    f"Call to '{target_sig.name}' passes multiple values "
                                    f"for argument '{kw_name}'"
                                ),
                                line=node.lineno,
                            )
                        )

            # 3. Too many positional arguments
            if not has_starred and target_sig.max_pos_count is not None:
                if n_pos > target_sig.max_pos_count:
                    stage1.append(
                        SemanticViolation(
                            stage="signature_contract",
                            severity="ERROR",
                            file_path=rel,
                            symbol=target_sig.name,
                            message=(
                                f"Call to '{target_sig.name}' passes {n_pos} positional args, "
                                f"but signature accepts at most {target_sig.max_pos_count}"
                            ),
                            line=node.lineno,
                        )
                    )

            # 4. Missing required positional or keyword-only arguments
            if not has_starred and not has_double_star:
                all_pos_names = target_sig.posonly_names + target_sig.arg_names
                req_pos_names = all_pos_names[: target_sig.required_pos_count]
                passed_kw_set = set(passed_kw_names)
                missing_pos = [
                    p
                    for idx, p in enumerate(req_pos_names)
                    if idx >= n_pos and p not in passed_kw_set
                ]
                missing_kwonly = sorted(target_sig.required_kwonly - passed_kw_set)
                if missing_pos or missing_kwonly:
                    missing_all = missing_pos + missing_kwonly
                    stage1.append(
                        SemanticViolation(
                            stage="signature_contract",
                            severity="ERROR",
                            file_path=rel,
                            symbol=target_sig.name,
                            message=(
                                f"Call to '{target_sig.name}' is missing required argument(s): "
                                f"{', '.join(missing_all)}"
                            ),
                            line=node.lineno,
                        )
                    )

        # Static unresolved/deleted callee check (same-file bare & mod.attr calls)
        stage1.extend(
            check_py_unresolved_calls(rel, tree, mod_bindings, exports_by_file, parsed_trees)
        )

    return stage1, stage2


__all__ = [
    "_verify_python_cone",
]
