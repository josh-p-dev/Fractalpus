"""Semantic 3-way AST auto-merger for Python modules (WN2-05).

Pure Python 3.10+ stdlib module reusing ``ast_surface`` signature helpers.
Performs deterministic, fail-closed 3-way merges at the Python AST level:
- Disjoint top-level functions and classes (including line-adjacent symbols)
- Disjoint new top-level definitions added at EOF / same insertion point
- Disjoint ``import`` / ``from ... import`` statements (preserving
  ``from __future__ import ...``, relative levels, and aliases)
- Disjoint ``__all__`` string-literal entries (preserving order & position)
- Semantic call-graph hazard detection (signature changes, deletions,
  class base/``__init__`` changes referenced by the other side's edits)
- Mandatory post-merge ``ast.parse`` verification
- Fail-open ``DecisionContractV1`` + ``DecisionEffectV1`` telemetry
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
import os
from pathlib import Path
from typing import Any

from .ast_surface import _compare_signatures, _extract_func_signature

ORGAN_ID = "fractalpus.merge_train_cells.semantic_ast_automerger"


@dataclass(frozen=True)
class SemanticMergeResult:
    """Immutable outcome of a 3-way semantic Python AST merge."""

    merged: bool
    merged_source: str | None
    conflicts: tuple[str, ...]
    resolved_symbols: tuple[str, ...]
    telemetry_emitted: bool = False
    merged_imports: tuple[str, ...] = ()
    merged_dunder_all: tuple[str, ...] = ()
    strategy: str = "ast_3way"


@dataclass(frozen=True)
class _DefRecord:
    name: str
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
    source_slice: str
    ast_dump: str


@dataclass(frozen=True)
class _ImportItem:
    kind: str  # "import" or "from"
    level: int
    module: str
    name: str
    asname: str | None

    @property
    def is_future(self) -> bool:
        return self.kind == "from" and self.level == 0 and self.module == "__future__"

    @property
    def local_name(self) -> str:
        if self.name == "*":
            return "*"
        if self.asname:
            return self.asname
        if self.kind == "import":
            return self.name.split(".", 1)[0]
        return self.name

    @property
    def is_dotted_bare_import(self) -> bool:
        return self.kind == "import" and self.asname is None and "." in self.name

    def format_stmt(self) -> str:
        if self.kind == "import":
            return f"import {self.name} as {self.asname}" if self.asname else f"import {self.name}"
        dots = "." * self.level
        target = f"{dots}{self.module}"
        if self.asname:
            return f"from {target} import {self.name} as {self.asname}"
        return f"from {target} import {self.name}"

    def sort_key(self) -> tuple[int, int, str, str, str]:
        return (
            0 if self.kind == "import" else 1,
            self.level,
            self.module,
            self.name,
            self.asname or "",
        )


@dataclass(frozen=True)
class _DunderAllInfo:
    present: bool
    is_literal: bool
    entries: tuple[str, ...]
    container: str  # "list" or "tuple"
    position: str  # "before_defs" or "after_defs"
    raw_dump: str
    raw_source: str


@dataclass(frozen=True)
class _VarStmt:
    name: str
    node: ast.stmt
    source_slice: str
    ast_dump: str


@dataclass
class _ParsedModule:
    label: str
    source: str
    lines: list[str]
    tree: ast.Module
    docstring_slice: str | None
    future_imports: list[_ImportItem]
    imports: list[_ImportItem]
    dunder_all: _DunderAllInfo
    dunder_all_count: int
    defs: dict[str, _DefRecord]
    def_order: list[str]
    duplicate_defs: list[str]
    vars: dict[str, _VarStmt]
    var_order: list[str]
    all_var_stmts: list[_VarStmt]
    duplicate_vars: list[str]
    other_stmts: list[tuple[ast.stmt, str, str]]  # (node, source_slice, ast_dump)


def _node_span(node: ast.stmt) -> tuple[int, int]:
    """Return 1-indexed inclusive ``(start_line, end_line)`` including decorators."""
    decorators = getattr(node, "decorator_list", ())
    start = min([node.lineno] + [d.lineno for d in decorators]) if decorators else node.lineno
    end = node.end_lineno if node.end_lineno is not None else node.lineno
    return start, end


def _slice_node(lines: list[str], node: ast.stmt) -> str:
    start, end = _node_span(node)
    return "\n".join(lines[start - 1 : end])


def _is_module_docstring(idx: int, node: ast.stmt) -> bool:
    return (
        idx == 0
        and isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _is_dunder_all_stmt(node: ast.stmt) -> ast.expr | None:
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        target = node.targets[0]
        if isinstance(target, ast.Name) and target.id == "__all__":
            return node.value
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        if node.target.id == "__all__" and node.value is not None:
            return node.value
    return None


def _is_single_name_var(node: ast.stmt) -> str | None:
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        target = node.targets[0]
        if isinstance(target, ast.Name) and target.id != "__all__":
            return target.id
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        if node.target.id != "__all__":
            return node.target.id
    return None


def _parse_module(label: str, source: str, file_path: str) -> tuple[_ParsedModule | None, str | None]:
    try:
        tree = ast.parse(source, filename=file_path)
    except (SyntaxError, ValueError) as exc:
        return None, f"syntax_error:{label}:{exc}"

    lines = source.splitlines()
    docstring_slice: str | None = None
    future_imports: list[_ImportItem] = []
    imports: list[_ImportItem] = []
    seen_def = False

    dunder_all_count = 0
    dunder_all_info = _DunderAllInfo(
        present=False,
        is_literal=True,
        entries=(),
        container="list",
        position="after_defs",
        raw_dump="",
        raw_source="",
    )

    defs: dict[str, _DefRecord] = {}
    def_order: list[str] = []
    duplicate_defs: list[str] = []

    vars_map: dict[str, _VarStmt] = {}
    var_order: list[str] = []
    all_var_stmts: list[_VarStmt] = []
    duplicate_vars: list[str] = []

    other_stmts: list[tuple[ast.stmt, str, str]] = []

    for idx, node in enumerate(tree.body):
        if _is_module_docstring(idx, node):
            docstring_slice = _slice_node(lines, node)
            continue

        if isinstance(node, ast.Import):
            for alias in node.names:
                item = _ImportItem(
                    kind="import",
                    level=0,
                    module=alias.name,
                    name=alias.name,
                    asname=alias.asname,
                )
                if item not in imports:
                    imports.append(item)
            continue

        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                item = _ImportItem(
                    kind="from",
                    level=node.level,
                    module=mod,
                    name=alias.name,
                    asname=alias.asname,
                )
                if item.is_future:
                    if item not in future_imports:
                        future_imports.append(item)
                else:
                    if item not in imports:
                        imports.append(item)
            continue

        all_val = _is_dunder_all_stmt(node)
        if all_val is not None:
            dunder_all_count += 1
            raw_source = _slice_node(lines, node)
            raw_dump = ast.dump(node, include_attributes=False)
            pos = "after_defs" if seen_def else "before_defs"
            if dunder_all_count == 1 and isinstance(all_val, (ast.List, ast.Tuple)):
                if all(isinstance(elt, ast.Constant) and isinstance(elt.value, str) for elt in all_val.elts):
                    entries = tuple(elt.value for elt in all_val.elts)  # type: ignore[union-attr]
                    container = "tuple" if isinstance(all_val, ast.Tuple) else "list"
                    dunder_all_info = _DunderAllInfo(
                        present=True,
                        is_literal=True,
                        entries=entries,
                        container=container,
                        position=pos,
                        raw_dump=raw_dump,
                        raw_source=raw_source,
                    )
                    continue
            dunder_all_info = _DunderAllInfo(
                present=True,
                is_literal=False,
                entries=(),
                container="list",
                position=pos,
                raw_dump=raw_dump,
                raw_source=raw_source,
            )
            continue

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            seen_def = True
            name = node.name
            if name in defs:
                duplicate_defs.append(name)
            else:
                defs[name] = _DefRecord(
                    name=name,
                    node=node,
                    source_slice=_slice_node(lines, node),
                    ast_dump=ast.dump(node, include_attributes=False),
                )
                def_order.append(name)
            continue

        var_name = _is_single_name_var(node)
        if var_name is not None:
            src_slice = _slice_node(lines, node)
            dump = ast.dump(node, include_attributes=False)
            stmt_rec = _VarStmt(
                name=var_name,
                node=node,
                source_slice=src_slice,
                ast_dump=dump,
            )
            all_var_stmts.append(stmt_rec)
            if var_name in vars_map:
                duplicate_vars.append(var_name)
            else:
                vars_map[var_name] = stmt_rec
                var_order.append(var_name)
            continue

        other_stmts.append((node, _slice_node(lines, node), ast.dump(node, include_attributes=False)))

    return (
        _ParsedModule(
            label=label,
            source=source,
            lines=lines,
            tree=tree,
            docstring_slice=docstring_slice,
            future_imports=future_imports,
            imports=imports,
            dunder_all=dunder_all_info,
            dunder_all_count=dunder_all_count,
            defs=defs,
            def_order=def_order,
            duplicate_defs=duplicate_defs,
            vars=vars_map,
            var_order=var_order,
            all_var_stmts=all_var_stmts,
            duplicate_vars=duplicate_vars,
            other_stmts=other_stmts,
        ),
        None,
    )


def _merge_imports(
    base_items: list[_ImportItem],
    ours_items: list[_ImportItem],
    theirs_items: list[_ImportItem],
    *,
    kind_label: str,
) -> tuple[list[_ImportItem], list[str]]:
    conflicts: list[str] = []
    base_set = set(base_items)
    ours_set = set(ours_items)
    theirs_set = set(theirs_items)

    if ours_set == theirs_set:
        return list(dict.fromkeys(ours_items)), []
    if ours_set == base_set:
        return list(dict.fromkeys(theirs_items)), []
    if theirs_set == base_set:
        return list(dict.fromkeys(ours_items)), []

    removed_by_ours = base_set - ours_set
    removed_by_theirs = base_set - theirs_set
    added_by_ours = ours_set - base_set
    added_by_theirs = theirs_set - base_set

    # Detect delete vs modify on the same local alias.
    for removed, added, r_side, a_side in (
        (removed_by_ours, added_by_theirs, "ours", "theirs"),
        (removed_by_theirs, added_by_ours, "theirs", "ours"),
    ):
        added_by_local: dict[str, list[_ImportItem]] = {}
        for item in added:
            if item.local_name != "*":
                added_by_local.setdefault(item.local_name, []).append(item)
        for rem in removed:
            if rem.local_name == "*":
                continue
            for cand in added_by_local.get(rem.local_name, ()):
                if cand != rem and not (rem.is_dotted_bare_import and cand.is_dotted_bare_import):
                    conflicts.append(
                        f"{kind_label}_delete_vs_modify:{rem.local_name}:"
                        f"{r_side}_removed={rem.format_stmt()!r}:"
                        f"{a_side}_added={cand.format_stmt()!r}"
                    )

    merged_set = (base_set - removed_by_ours - removed_by_theirs) | added_by_ours | added_by_theirs

    # Check conflicting local alias bindings across merged set.
    by_local: dict[str, list[_ImportItem]] = {}
    for item in merged_set:
        if item.local_name == "*":
            continue
        by_local.setdefault(item.local_name, []).append(item)

    for local_name, items in sorted(by_local.items()):
        unique_items = sorted(set(items), key=lambda it: it.sort_key())
        if len(unique_items) <= 1:
            continue
        # Multiple bare dotted imports under the same root package (e.g.
        # `import pkg.a` and `import pkg.b`) are compatible in Python.
        if all(it.is_dotted_bare_import for it in unique_items):
            continue
        formatted = ", ".join(it.format_stmt() for it in unique_items)
        conflicts.append(f"{kind_label}_alias_conflict:{local_name}:{formatted}")

    if conflicts:
        return [], conflicts

    # Deterministic order: surviving base entries, then sorted ours additions,
    # then sorted theirs additions (deduplicated).
    ordered: list[_ImportItem] = []
    seen: set[_ImportItem] = set()
    for item in base_items:
        if item in merged_set and item not in seen:
            ordered.append(item)
            seen.add(item)
    for item in sorted(added_by_ours, key=lambda it: it.sort_key()):
        if item in merged_set and item not in seen:
            ordered.append(item)
            seen.add(item)
    for item in sorted(added_by_theirs, key=lambda it: it.sort_key()):
        if item in merged_set and item not in seen:
            ordered.append(item)
            seen.add(item)
    return ordered, []


def _format_dunder_all(entries: tuple[str, ...], container: str) -> str:
    if not entries:
        return "__all__ = ()" if container == "tuple" else "__all__ = []"
    if container == "tuple":
        inner = ", ".join(repr(e) for e in entries)
        if len(entries) == 1:
            return f"__all__ = ({inner},)"
        return f"__all__ = ({inner})"
    inner = ", ".join(repr(e) for e in entries)
    return f"__all__ = [{inner}]"


def _merge_dunder_all(
    base: _ParsedModule,
    ours: _ParsedModule,
    theirs: _ParsedModule,
) -> tuple[str | None, tuple[str, ...], str, list[str]]:
    b = base.dunder_all
    o = ours.dunder_all
    t = theirs.dunder_all

    if not b.present and not o.present and not t.present:
        return None, (), "after_defs", []

    position = b.position if b.present else (o.position if o.present else t.position)

    # Non-literal or duplicate __all__ handling: fail closed on concurrent edits.
    if (
        (b.present and not b.is_literal)
        or (o.present and not o.is_literal)
        or (t.present and not t.is_literal)
        or base.dunder_all_count > 1
        or ours.dunder_all_count > 1
        or theirs.dunder_all_count > 1
    ):
        if o.raw_dump == t.raw_dump:
            return (o.raw_source if o.present else None), o.entries, position, []
        if o.raw_dump == b.raw_dump:
            return (t.raw_source if t.present else None), t.entries, position, []
        if t.raw_dump == b.raw_dump:
            return (o.raw_source if o.present else None), o.entries, position, []
        return None, (), position, ["dunder_all_non_literal_conflict"]

    # Explicit presence handling: clean delete or fail-closed delete-vs-modify.
    if b.present and not o.present and not t.present:
        return None, (), position, []
    if b.present and not o.present and t.present:
        if t.entries == b.entries:
            return None, (), position, []
        return None, (), position, ["dunder_all_delete_vs_modify"]
    if b.present and o.present and not t.present:
        if o.entries == b.entries:
            return None, (), position, []
        return None, (), position, ["dunder_all_delete_vs_modify"]

    b_list = list(b.entries)
    o_list = list(o.entries)
    t_list = list(t.entries)
    b_set = set(b_list)
    o_set = set(o_list)
    t_set = set(t_list)

    if o_list == t_list:
        deduped = tuple(dict.fromkeys(o_list))
        container = b.container if b.present else o.container
        src = _format_dunder_all(deduped, container) if (o.present or t.present) else None
        return src, deduped, position, []

    removed = (b_set - o_set) | (b_set - t_set)
    merged: list[str] = []
    seen: set[str] = set()

    for entry in b_list:
        if entry not in removed and entry not in seen:
            merged.append(entry)
            seen.add(entry)
    for entry in o_list:
        if entry not in b_set and entry not in seen:
            merged.append(entry)
            seen.add(entry)
    for entry in t_list:
        if entry not in b_set and entry not in seen:
            merged.append(entry)
            seen.add(entry)

    container = b.container if b.present else (o.container if o.present else t.container)
    entries_tuple = tuple(merged)
    return _format_dunder_all(entries_tuple, container), entries_tuple, position, []


def _find_class_init(node: ast.ClassDef) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    for item in node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == "__init__":
            return item
    return None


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
    old_bases = [ast.dump(b, include_attributes=False) for b in old_node.bases]
    new_bases = [ast.dump(b, include_attributes=False) for b in new_node.bases]
    if old_bases != new_bases:
        reasons.append("class bases changed")
    old_kw = [ast.dump(k, include_attributes=False) for k in old_node.keywords]
    new_kw = [ast.dump(k, include_attributes=False) for k in new_node.keywords]
    if old_kw != new_kw:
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
        init_reasons = _compare_signatures(
            _extract_func_signature(old_init),
            _extract_func_signature(new_init),
        )
        for r in init_reasons:
            reasons.append(f"__init__: {r}")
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
    """Collect global ``ast.Name(Load)`` and ``ast.Call`` targets referenced in ``node``.

    Excludes each function/lambda's own formal parameter names within its body scope.
    """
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
        "crash_count": 0 if merged else 1,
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
    parsed_base, err_b = _parse_module("base", base, file_path)
    parsed_ours, err_o = _parse_module("ours", ours, file_path)
    parsed_theirs, err_t = _parse_module("theirs", theirs, file_path)

    syntax_errors = tuple(e for e in (err_b, err_o, err_t) if e is not None)
    if syntax_errors or parsed_base is None or parsed_ours is None or parsed_theirs is None:
        return _finalize_result(
            SemanticMergeResult(
                merged=False,
                merged_source=None,
                conflicts=syntax_errors,
                resolved_symbols=(),
                strategy="ast_3way",
            ),
            file_path=file_path,
            ops_dir=ops_dir,
            emit_telemetry=emit_telemetry,
        )

    # Fast paths (syntax already validated on all three versions).
    if ours == theirs:
        return _finalize_result(
            SemanticMergeResult(
                merged=True,
                merged_source=ours,
                conflicts=(),
                resolved_symbols=(),
                strategy="identical_sides",
            ),
            file_path=file_path,
            ops_dir=ops_dir,
            emit_telemetry=emit_telemetry,
        )
    if ours == base:
        return _finalize_result(
            SemanticMergeResult(
                merged=True,
                merged_source=theirs,
                conflicts=(),
                resolved_symbols=(),
                strategy="fast_forward_theirs",
            ),
            file_path=file_path,
            ops_dir=ops_dir,
            emit_telemetry=emit_telemetry,
        )
    if theirs == base:
        return _finalize_result(
            SemanticMergeResult(
                merged=True,
                merged_source=ours,
                conflicts=(),
                resolved_symbols=(),
                strategy="fast_forward_ours",
            ),
            file_path=file_path,
            ops_dir=ops_dir,
            emit_telemetry=emit_telemetry,
        )

    conflicts: list[str] = []
    resolved_symbols: list[str] = []

    # Reject ambiguous duplicate top-level definitions inside any single version.
    for mod in (parsed_base, parsed_ours, parsed_theirs):
        for dup in mod.duplicate_defs:
            conflicts.append(f"duplicate_symbol:{mod.label}:{dup}")

    # 1. Module docstring 3-way merge.
    b_doc = parsed_base.docstring_slice
    o_doc = parsed_ours.docstring_slice
    t_doc = parsed_theirs.docstring_slice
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
        parsed_base.future_imports,
        parsed_ours.future_imports,
        parsed_theirs.future_imports,
        kind_label="future_import",
    )
    conflicts.extend(future_conflicts)

    merged_regular_imports, import_conflicts = _merge_imports(
        parsed_base.imports,
        parsed_ours.imports,
        parsed_theirs.imports,
        kind_label="import",
    )
    conflicts.extend(import_conflicts)

    merged_imports_tuple = tuple(
        it.format_stmt() for it in (*merged_future, *merged_regular_imports)
    )

    # 3. __all__ 3-way merge.
    merged_all_src, merged_all_entries, all_position, all_conflicts = _merge_dunder_all(
        parsed_base, parsed_ours, parsed_theirs
    )
    conflicts.extend(all_conflicts)

    # 4. Top-level variable assignments & other module-level statements.
    merged_module_stmts: list[str] = []
    ours_changed_module_nodes: list[ast.stmt] = []
    theirs_changed_module_nodes: list[ast.stmt] = []

    if parsed_base.duplicate_vars or parsed_ours.duplicate_vars or parsed_theirs.duplicate_vars:
        # Ambiguous repeated variable assignments at module level: compare full ordered lists
        # so duplicate assignments and their edits are never silently dropped.
        b_var_dumps = [v.ast_dump for v in parsed_base.all_var_stmts]
        o_var_dumps = [v.ast_dump for v in parsed_ours.all_var_stmts]
        t_var_dumps = [v.ast_dump for v in parsed_theirs.all_var_stmts]
        if o_var_dumps == t_var_dumps:
            merged_module_stmts.extend(v.source_slice for v in parsed_ours.all_var_stmts)
        elif o_var_dumps == b_var_dumps:
            merged_module_stmts.extend(v.source_slice for v in parsed_theirs.all_var_stmts)
            theirs_changed_module_nodes.extend(v.node for v in parsed_theirs.all_var_stmts)
        elif t_var_dumps == b_var_dumps:
            merged_module_stmts.extend(v.source_slice for v in parsed_ours.all_var_stmts)
            ours_changed_module_nodes.extend(v.node for v in parsed_ours.all_var_stmts)
        else:
            conflicts.append("module_level_vars:ambiguous_duplicate_conflict")
    else:
        all_var_names: list[str] = list(
            dict.fromkeys(
                [*parsed_base.var_order, *parsed_ours.var_order, *parsed_theirs.var_order]
            )
        )
        for vname in all_var_names:
            bv = parsed_base.vars.get(vname)
            ov = parsed_ours.vars.get(vname)
            tv = parsed_theirs.vars.get(vname)
            if bv is not None and ov is not None and tv is not None:
                if ov.source_slice == bv.source_slice and tv.source_slice == bv.source_slice:
                    merged_module_stmts.append(bv.source_slice)
                elif ov.source_slice == bv.source_slice:
                    merged_module_stmts.append(tv.source_slice)
                    theirs_changed_module_nodes.append(tv.node)
                elif tv.source_slice == bv.source_slice:
                    merged_module_stmts.append(ov.source_slice)
                    ours_changed_module_nodes.append(ov.node)
                elif ov.source_slice == tv.source_slice:
                    merged_module_stmts.append(ov.source_slice)
                else:
                    conflicts.append(f"module_level_var_conflict:{vname}")
            elif bv is not None and ov is None and tv is not None:
                if tv.source_slice != bv.source_slice:
                    conflicts.append(f"module_level_var_delete_vs_modify:{vname}")
            elif bv is not None and ov is not None and tv is None:
                if ov.source_slice != bv.source_slice:
                    conflicts.append(f"module_level_var_delete_vs_modify:{vname}")
            elif bv is None and ov is not None and tv is None:
                merged_module_stmts.append(ov.source_slice)
                ours_changed_module_nodes.append(ov.node)
            elif bv is None and ov is None and tv is not None:
                merged_module_stmts.append(tv.source_slice)
                theirs_changed_module_nodes.append(tv.node)
            elif bv is None and ov is not None and tv is not None:
                if ov.source_slice == tv.source_slice:
                    merged_module_stmts.append(ov.source_slice)
                else:
                    conflicts.append(f"module_level_var_duplicate_addition:{vname}")

    b_other_dumps = [d for _, _, d in parsed_base.other_stmts]
    o_other_dumps = [d for _, _, d in parsed_ours.other_stmts]
    t_other_dumps = [d for _, _, d in parsed_theirs.other_stmts]
    if o_other_dumps == t_other_dumps:
        merged_module_stmts.extend(s for _, s, _ in parsed_ours.other_stmts)
    elif o_other_dumps == b_other_dumps:
        merged_module_stmts.extend(s for _, s, _ in parsed_theirs.other_stmts)
        theirs_changed_module_nodes.extend(n for n, _, _ in parsed_theirs.other_stmts)
    elif t_other_dumps == b_other_dumps:
        merged_module_stmts.extend(s for _, s, _ in parsed_ours.other_stmts)
        ours_changed_module_nodes.extend(n for n, _, _ in parsed_ours.other_stmts)
    else:
        conflicts.append("module_level_statement_conflict")

    # 5. Top-level function/class 3-way merge.
    all_def_names: list[str] = list(
        dict.fromkeys(
            [*parsed_base.def_order, *parsed_ours.def_order, *parsed_theirs.def_order]
        )
    )
    merged_def_slices: list[str] = []
    ours_modified_or_added: dict[str, _DefRecord] = {}
    theirs_modified_or_added: dict[str, _DefRecord] = {}
    ours_hazards: dict[str, str] = {}
    theirs_hazards: dict[str, str] = {}

    for name in all_def_names:
        bd = parsed_base.defs.get(name)
        od = parsed_ours.defs.get(name)
        td = parsed_theirs.defs.get(name)

        if bd is not None and od is not None and td is not None:
            if od.source_slice == bd.source_slice and td.source_slice == bd.source_slice:
                merged_def_slices.append(bd.source_slice)
            elif od.source_slice == bd.source_slice:
                merged_def_slices.append(td.source_slice)
                resolved_symbols.append(name)
                theirs_modified_or_added[name] = td
                reasons = _signature_change_reasons(bd.node, td.node)
                if reasons:
                    theirs_hazards[name] = f"{name}({'; '.join(reasons)})"
            elif td.source_slice == bd.source_slice:
                merged_def_slices.append(od.source_slice)
                resolved_symbols.append(name)
                ours_modified_or_added[name] = od
                reasons = _signature_change_reasons(bd.node, od.node)
                if reasons:
                    ours_hazards[name] = f"{name}({'; '.join(reasons)})"
            elif od.source_slice == td.source_slice:
                merged_def_slices.append(od.source_slice)
                resolved_symbols.append(name)
            else:
                conflicts.append(f"symbol_overlap:{name}")
        elif bd is not None and od is None and td is not None:
            if td.source_slice == bd.source_slice:
                resolved_symbols.append(name)
                ours_hazards[name] = f"{name}(deleted)"
            else:
                conflicts.append(f"delete_vs_modify:{name}")
        elif bd is not None and od is not None and td is None:
            if od.source_slice == bd.source_slice:
                resolved_symbols.append(name)
                theirs_hazards[name] = f"{name}(deleted)"
            else:
                conflicts.append(f"delete_vs_modify:{name}")
        elif bd is not None and od is None and td is None:
            resolved_symbols.append(name)
        elif bd is None and od is not None and td is None:
            merged_def_slices.append(od.source_slice)
            resolved_symbols.append(name)
            ours_modified_or_added[name] = od
        elif bd is None and od is None and td is not None:
            merged_def_slices.append(td.source_slice)
            resolved_symbols.append(name)
            theirs_modified_or_added[name] = td
        elif bd is None and od is not None and td is not None:
            if od.source_slice == td.source_slice:
                merged_def_slices.append(od.source_slice)
                resolved_symbols.append(name)
            else:
                conflicts.append(f"duplicate_addition:{name}")

    # 6. Semantic call-graph hazard detection (both directions).
    for haz_sym, haz_desc in sorted(ours_hazards.items()):
        for caller_name, caller_rec in sorted(theirs_modified_or_added.items()):
            if haz_sym in _collect_referenced_names(caller_rec.node):
                conflicts.append(
                    f"call_graph_hazard:ours:{haz_desc}:referenced_by:theirs:{caller_name}"
                )
        for stmt_node in theirs_changed_module_nodes:
            if haz_sym in _collect_referenced_names(stmt_node):
                conflicts.append(
                    f"call_graph_hazard:ours:{haz_desc}:referenced_by:theirs:<module_level>"
                )

    for haz_sym, haz_desc in sorted(theirs_hazards.items()):
        for caller_name, caller_rec in sorted(ours_modified_or_added.items()):
            if haz_sym in _collect_referenced_names(caller_rec.node):
                conflicts.append(
                    f"call_graph_hazard:theirs:{haz_desc}:referenced_by:ours:{caller_name}"
                )
        for stmt_node in ours_changed_module_nodes:
            if haz_sym in _collect_referenced_names(stmt_node):
                conflicts.append(
                    f"call_graph_hazard:theirs:{haz_desc}:referenced_by:ours:<module_level>"
                )

    if conflicts:
        return _finalize_result(
            SemanticMergeResult(
                merged=False,
                merged_source=None,
                conflicts=tuple(conflicts),
                resolved_symbols=(),
                merged_imports=merged_imports_tuple,
                merged_dunder_all=merged_all_entries,
                strategy="ast_3way",
            ),
            file_path=file_path,
            ops_dir=ops_dir,
            emit_telemetry=emit_telemetry,
        )

    # 7. Assemble canonical module source.
    sections: list[str] = []
    if merged_doc is not None:
        sections.append(merged_doc)
    if merged_future:
        sections.append("\n".join(it.format_stmt() for it in merged_future))
    if merged_regular_imports:
        sections.append("\n".join(it.format_stmt() for it in merged_regular_imports))
    if merged_all_src is not None and all_position == "before_defs":
        sections.append(merged_all_src)
    if merged_module_stmts:
        sections.append("\n".join(merged_module_stmts))
    if merged_def_slices:
        sections.append("\n\n".join(merged_def_slices))
    if merged_all_src is not None and all_position == "after_defs":
        sections.append(merged_all_src)

    merged_source = ("\n\n".join(sections) + "\n") if sections else ""

    # 8. Mandatory post-merge AST verification.
    try:
        ast.parse(merged_source, filename=file_path)
    except (SyntaxError, ValueError) as exc:
        return _finalize_result(
            SemanticMergeResult(
                merged=False,
                merged_source=None,
                conflicts=(f"post_merge_syntax_error:{exc}",),
                resolved_symbols=(),
                merged_imports=merged_imports_tuple,
                merged_dunder_all=merged_all_entries,
                strategy="ast_3way",
            ),
            file_path=file_path,
            ops_dir=ops_dir,
            emit_telemetry=emit_telemetry,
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
