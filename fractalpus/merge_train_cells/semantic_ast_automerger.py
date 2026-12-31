"""Semantic 3-way AST auto-merger for Python modules (WN2-05).

Pure Python 3.10+ stdlib module reusing ``ast_surface`` signature helpers.
Performs deterministic, fail-closed 3-way merges at the Python AST level:
- Preserves original base top-level execution order
- Disjoint top-level functions, classes, and line-adjacent symbols
- Disjoint ``import`` / ``from ... import`` statements (preserving
  ``from __future__ import ...``, relative levels, and aliases)
- Disjoint ``__all__`` string-literal entries and container type (list/tuple)
- Cross-category bound-name collision and shared-line statement rejection
- Semantic call-graph hazard detection (method/init/base signature changes,
  deleted globals/imports/defs referenced by the other side's edits)
- Mandatory post-merge ``ast.parse`` verification
- Fail-open ``DecisionContractV1`` + ``DecisionEffectV1`` telemetry
"""

from __future__ import annotations

import ast
import os
from pathlib import Path
from typing import Any

from ._semantic_ast_assemble import (
    _assemble_module_source,
    _check_order_preservation,
    _merge_module_level_stmts,
    _merge_top_level_defs,
)
from ._semantic_ast_hazards import (
    _detect_call_graph_hazards,
    _detect_cross_category_collisions,
)
from ._semantic_ast_imports import _merge_dunder_all, _merge_imports
from ._semantic_ast_types import SemanticMergeResult, _parse_module

ORGAN_ID = "fractalpus.merge_train_cells.semantic_ast_automerger"


def _emit_merge_decision_effect(
    *,
    file_path: str,
    merged: bool,
    strategy: str,
    resolved_symbols: tuple[str, ...],
    conflicts: tuple[str, ...],
    ops_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """Fail-open ``DecisionContractV1`` + ``DecisionEffectV1`` telemetry emitter."""
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR")
    if env_ops:
        eff_ops: Path | str = env_ops
    elif ops_dir is not None and Path(ops_dir).is_dir():
        eff_ops = ops_dir
    else:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:  # noqa: BLE001
        return None
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": "fractalpus.merge_train_cells:semantic_ast_merge_python",
        "activation_mechanism": f"{ORGAN_ID}:semantic_ast_merge_python",
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE" if merged else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0,
        "behavioral_delta": {
            "changed": bool(merged),
            "before": f"conflicts={len(conflicts)}",
            "after": f"merged={merged}:resolved={len(resolved_symbols)}",
            "receipt_id": f"semantic_ast_merge:{strategy}:{file_path}",
        },
    }
    try:
        return record_organ_activation(
            ORGAN_ID,
            phase="merge_train:semantic_ast_merge",
            invoked=True,
            effective=bool(merged),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={
                "file_path": file_path,
                "strategy": strategy,
                "merged": merged,
                "resolved_symbol_count": len(resolved_symbols),
                "conflict_count": len(conflicts),
            },
            ops_dir=eff_ops,
        )
    except Exception:  # noqa: BLE001
        return None


def _finalize_result(
    result: SemanticMergeResult,
    *,
    file_path: str,
    ops_dir: str | Path | None,
    emit_telemetry: bool,
) -> SemanticMergeResult:
    if not emit_telemetry:
        return result
    receipt = _emit_merge_decision_effect(
        file_path=file_path,
        merged=result.merged,
        strategy=result.strategy,
        resolved_symbols=result.resolved_symbols,
        conflicts=result.conflicts,
        ops_dir=ops_dir,
    )
    if receipt is None:
        return result
    return SemanticMergeResult(
        merged=result.merged,
        merged_source=result.merged_source,
        conflicts=result.conflicts,
        resolved_symbols=result.resolved_symbols,
        telemetry_emitted=True,
        merged_imports=result.merged_imports,
        merged_dunder_all=result.merged_dunder_all,
        strategy=result.strategy,
    )


def _fail_result(
    conflicts: tuple[str, ...],
    *,
    file_path: str,
    ops_dir: str | Path | None,
    emit_telemetry: bool,
    merged_imports: tuple[str, ...] = (),
    merged_dunder_all: tuple[str, ...] = (),
) -> SemanticMergeResult:
    return _finalize_result(
        SemanticMergeResult(
            merged=False,
            merged_source=None,
            conflicts=conflicts,
            resolved_symbols=(),
            merged_imports=merged_imports,
            merged_dunder_all=merged_dunder_all,
            strategy="ast_3way",
        ),
        file_path=file_path,
        ops_dir=ops_dir,
        emit_telemetry=emit_telemetry,
    )


def semantic_ast_merge_python(
    base: str,
    ours: str,
    theirs: str,
    *,
    file_path: str = "<memory>",
    ops_dir: str | Path | None = None,
    emit_telemetry: bool = True,
) -> SemanticMergeResult:
    """Perform a deterministic, fail-closed 3-way semantic Python AST merge."""
    type_errors = tuple(
        f"invalid_input_type:{label}:{type(src).__name__}"
        for label, src in (("base", base), ("ours", ours), ("theirs", theirs))
        if not isinstance(src, str)
    )
    if type_errors:
        return _fail_result(type_errors, file_path=file_path, ops_dir=ops_dir, emit_telemetry=emit_telemetry)

    parsed_base, err_b = _parse_module("base", base, file_path)
    parsed_ours, err_o = _parse_module("ours", ours, file_path)
    parsed_theirs, err_t = _parse_module("theirs", theirs, file_path)

    syntax_errors = tuple(e for e in (err_b, err_o, err_t) if e is not None)
    if syntax_errors or parsed_base is None or parsed_ours is None or parsed_theirs is None:
        return _fail_result(syntax_errors, file_path=file_path, ops_dir=ops_dir, emit_telemetry=emit_telemetry)

    # Fast paths (syntax already validated on all three versions).
    if ours == theirs:
        return _finalize_result(
            SemanticMergeResult(True, ours, (), (), strategy="identical_sides"),
            file_path=file_path, ops_dir=ops_dir, emit_telemetry=emit_telemetry,
        )
    if ours == base:
        return _finalize_result(
            SemanticMergeResult(True, theirs, (), (), strategy="fast_forward_theirs"),
            file_path=file_path, ops_dir=ops_dir, emit_telemetry=emit_telemetry,
        )
    if theirs == base:
        return _finalize_result(
            SemanticMergeResult(True, ours, (), (), strategy="fast_forward_ours"),
            file_path=file_path, ops_dir=ops_dir, emit_telemetry=emit_telemetry,
        )

    conflicts: list[str] = []
    for mod in (parsed_base, parsed_ours, parsed_theirs):
        if mod.shared_line_detail is not None:
            conflicts.append(f"shared_line_statements:{mod.label}:{mod.shared_line_detail}")
        for dup in mod.duplicate_defs:
            conflicts.append(f"duplicate_symbol:{mod.label}:{dup}")
    if conflicts:
        return _fail_result(tuple(conflicts), file_path=file_path, ops_dir=ops_dir, emit_telemetry=emit_telemetry)

    conflicts.extend(_detect_cross_category_collisions(parsed_base, parsed_ours, parsed_theirs))

    # 1. Module docstring 3-way merge.
    b_doc, o_doc, t_doc = parsed_base.docstring_slice, parsed_ours.docstring_slice, parsed_theirs.docstring_slice
    if o_doc == t_doc:
        merged_doc = o_doc
    elif o_doc == b_doc:
        merged_doc = t_doc
    elif t_doc == b_doc:
        merged_doc = o_doc
    else:
        merged_doc = None
        conflicts.append("module_docstring:conflicting_edits")

    # 2. Future & regular imports 3-way merge.
    merged_future, future_conflicts = _merge_imports(
        parsed_base.future_imports, parsed_ours.future_imports, parsed_theirs.future_imports, kind_label="future_import"
    )
    conflicts.extend(future_conflicts)
    merged_regular_imports, import_conflicts = _merge_imports(
        parsed_base.imports, parsed_ours.imports, parsed_theirs.imports, kind_label="import"
    )
    conflicts.extend(import_conflicts)
    merged_imports_tuple = tuple(it.format_stmt() for it in (*merged_future, *merged_regular_imports))

    # 3. __all__ 3-way merge (entries + container type).
    merged_all_src, merged_all_entries, _all_pos, all_conflicts = _merge_dunder_all(
        parsed_base, parsed_ours, parsed_theirs
    )
    conflicts.extend(all_conflicts)

    # 4. Module-level statements and top-level definitions.
    merged_items_by_key: dict[str, tuple[str, str]] = {}
    if merged_all_src is not None:
        merged_items_by_key["dunder_all"] = ("dunder_all", merged_all_src)

    ours_mod_nodes, theirs_mod_nodes, mod_conflicts = _merge_module_level_stmts(
        parsed_base, parsed_ours, parsed_theirs, merged_items_by_key
    )
    conflicts.extend(mod_conflicts)

    (
        resolved_symbols,
        ours_mod_or_add,
        theirs_mod_or_add,
        ours_hazards,
        theirs_hazards,
        def_conflicts,
    ) = _merge_top_level_defs(parsed_base, parsed_ours, parsed_theirs, merged_items_by_key)
    conflicts.extend(def_conflicts)

    # 5. Semantic call-graph / deleted-global hazards and execution order check.
    conflicts.extend(
        _detect_call_graph_hazards(
            parsed_base,
            parsed_ours,
            parsed_theirs,
            ours_hazards,
            theirs_hazards,
            ours_mod_or_add,
            theirs_mod_or_add,
            ours_mod_nodes,
            theirs_mod_nodes,
        )
    )
    conflicts.extend(_check_order_preservation(parsed_base, parsed_ours, parsed_theirs))

    if conflicts:
        return _fail_result(
            tuple(conflicts),
            file_path=file_path,
            ops_dir=ops_dir,
            emit_telemetry=emit_telemetry,
            merged_imports=merged_imports_tuple,
            merged_dunder_all=merged_all_entries,
        )

    merged_source = _assemble_module_source(
        merged_doc=merged_doc,
        merged_future=merged_future,
        merged_regular_imports=merged_regular_imports,
        parsed_base=parsed_base,
        parsed_ours=parsed_ours,
        parsed_theirs=parsed_theirs,
        merged_items_by_key=merged_items_by_key,
    )

    # Mandatory post-merge AST verification.
    try:
        ast.parse(merged_source, filename=file_path)
    except (SyntaxError, ValueError) as exc:
        return _fail_result(
            (f"post_merge_syntax_error:{exc}",),
            file_path=file_path,
            ops_dir=ops_dir,
            emit_telemetry=emit_telemetry,
            merged_imports=merged_imports_tuple,
            merged_dunder_all=merged_all_entries,
        )

    return _finalize_result(
        SemanticMergeResult(
            merged=True,
            merged_source=merged_source,
            conflicts=(),
            resolved_symbols=tuple(resolved_symbols),
            merged_imports=merged_imports_tuple,
            merged_dunder_all=merged_all_entries,
            strategy="ast_3way",
        ),
        file_path=file_path,
        ops_dir=ops_dir,
        emit_telemetry=emit_telemetry,
    )


__all__ = ["SemanticMergeResult", "semantic_ast_merge_python"]
