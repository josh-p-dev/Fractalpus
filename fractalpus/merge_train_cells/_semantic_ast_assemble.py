"""Statement merging, order preservation, and source assembly helpers."""

from __future__ import annotations

import ast

from ._semantic_ast_hazards import _signature_change_reasons
from ._semantic_ast_types import _DefRecord, _ImportItem, _ParsedModule


def _merge_module_level_stmts(
    parsed_base: _ParsedModule,
    parsed_ours: _ParsedModule,
    parsed_theirs: _ParsedModule,
    merged_items_by_key: dict[str, tuple[str, str]],
) -> tuple[list[ast.stmt], list[ast.stmt], list[str]]:
    """Merge top-level variable assignments and other module-level statements."""
    ours_changed: list[ast.stmt] = []
    theirs_changed: list[ast.stmt] = []
    conflicts: list[str] = []

    if parsed_base.duplicate_vars or parsed_ours.duplicate_vars or parsed_theirs.duplicate_vars:
        b_var_dumps = [v.ast_dump for v in parsed_base.all_var_stmts]
        o_var_dumps = [v.ast_dump for v in parsed_ours.all_var_stmts]
        t_var_dumps = [v.ast_dump for v in parsed_theirs.all_var_stmts]
        if o_var_dumps == t_var_dumps:
            for item in parsed_ours.body_items:
                if item.kind == "var":
                    merged_items_by_key[item.key] = ("var", item.source_slice)
        elif o_var_dumps == b_var_dumps:
            for item in parsed_theirs.body_items:
                if item.kind == "var":
                    merged_items_by_key[item.key] = ("var", item.source_slice)
            theirs_changed.extend(v.node for v in parsed_theirs.all_var_stmts)
        elif t_var_dumps == b_var_dumps:
            for item in parsed_ours.body_items:
                if item.kind == "var":
                    merged_items_by_key[item.key] = ("var", item.source_slice)
            ours_changed.extend(v.node for v in parsed_ours.all_var_stmts)
        else:
            conflicts.append("module_level_vars:ambiguous_duplicate_conflict")
    else:
        all_var_names = list(
            dict.fromkeys([*parsed_base.var_order, *parsed_ours.var_order, *parsed_theirs.var_order])
        )
        for vname in all_var_names:
            bv = parsed_base.vars.get(vname)
            ov = parsed_ours.vars.get(vname)
            tv = parsed_theirs.vars.get(vname)
            key = f"var:{vname}"
            if bv is not None and ov is not None and tv is not None:
                if ov.source_slice == bv.source_slice and tv.source_slice == bv.source_slice:
                    merged_items_by_key[key] = ("var", bv.source_slice)
                elif ov.source_slice == bv.source_slice:
                    merged_items_by_key[key] = ("var", tv.source_slice)
                    theirs_changed.append(tv.node)
                elif tv.source_slice == bv.source_slice:
                    merged_items_by_key[key] = ("var", ov.source_slice)
                    ours_changed.append(ov.node)
                elif ov.source_slice == tv.source_slice:
                    merged_items_by_key[key] = ("var", ov.source_slice)
                else:
                    conflicts.append(f"module_level_var_conflict:{vname}")
            elif bv is not None and ov is None and tv is not None:
                if tv.source_slice != bv.source_slice:
                    conflicts.append(f"module_level_var_delete_vs_modify:{vname}")
            elif bv is not None and ov is not None and tv is None:
                if ov.source_slice != bv.source_slice:
                    conflicts.append(f"module_level_var_delete_vs_modify:{vname}")
            elif bv is None and ov is not None and tv is None:
                merged_items_by_key[key] = ("var", ov.source_slice)
                ours_changed.append(ov.node)
            elif bv is None and ov is None and tv is not None:
                merged_items_by_key[key] = ("var", tv.source_slice)
                theirs_changed.append(tv.node)
            elif bv is None and ov is not None and tv is not None:
                if ov.source_slice == tv.source_slice:
                    merged_items_by_key[key] = ("var", ov.source_slice)
                else:
                    conflicts.append(f"module_level_var_duplicate_addition:{vname}")

    b_other_items = [it for it in parsed_base.body_items if it.kind == "other"]
    o_other_items = [it for it in parsed_ours.body_items if it.kind == "other"]
    t_other_items = [it for it in parsed_theirs.body_items if it.kind == "other"]
    b_other_keys = [it.key for it in b_other_items]
    o_other_keys = [it.key for it in o_other_items]
    t_other_keys = [it.key for it in t_other_items]
    b_other_key_set = set(b_other_keys)

    if o_other_keys == t_other_keys:
        for it in o_other_items:
            merged_items_by_key[it.key] = ("other", it.source_slice)
    elif o_other_keys == b_other_keys:
        for it in t_other_items:
            merged_items_by_key[it.key] = ("other", it.source_slice)
            if it.key not in b_other_key_set:
                theirs_changed.append(it.node)
    elif t_other_keys == b_other_keys:
        for it in o_other_items:
            merged_items_by_key[it.key] = ("other", it.source_slice)
            if it.key not in b_other_key_set:
                ours_changed.append(it.node)
    else:
        conflicts.append("module_level_statement_conflict")

    return ours_changed, theirs_changed, conflicts


def _merge_top_level_defs(
    parsed_base: _ParsedModule,
    parsed_ours: _ParsedModule,
    parsed_theirs: _ParsedModule,
    merged_items_by_key: dict[str, tuple[str, str]],
) -> tuple[
    list[str],
    dict[str, _DefRecord],
    dict[str, _DefRecord],
    dict[str, str],
    dict[str, str],
    list[str],
]:
    """Merge top-level functions, async functions, and classes."""
    all_def_names = list(
        dict.fromkeys([*parsed_base.def_order, *parsed_ours.def_order, *parsed_theirs.def_order])
    )
    resolved_symbols: list[str] = []
    ours_modified_or_added: dict[str, _DefRecord] = {}
    theirs_modified_or_added: dict[str, _DefRecord] = {}
    ours_hazards: dict[str, str] = {}
    theirs_hazards: dict[str, str] = {}
    conflicts: list[str] = []

    for name in all_def_names:
        bd = parsed_base.defs.get(name)
        od = parsed_ours.defs.get(name)
        td = parsed_theirs.defs.get(name)
        key = f"def:{name}"

        if bd is not None and od is not None and td is not None:
            if od.source_slice == bd.source_slice and td.source_slice == bd.source_slice:
                merged_items_by_key[key] = ("def", bd.source_slice)
            elif od.source_slice == bd.source_slice:
                merged_items_by_key[key] = ("def", td.source_slice)
                resolved_symbols.append(name)
                theirs_modified_or_added[name] = td
                reasons = _signature_change_reasons(bd.node, td.node)
                if reasons:
                    theirs_hazards[name] = f"{name}({'; '.join(reasons)})"
            elif td.source_slice == bd.source_slice:
                merged_items_by_key[key] = ("def", od.source_slice)
                resolved_symbols.append(name)
                ours_modified_or_added[name] = od
                reasons = _signature_change_reasons(bd.node, od.node)
                if reasons:
                    ours_hazards[name] = f"{name}({'; '.join(reasons)})"
            elif od.source_slice == td.source_slice:
                merged_items_by_key[key] = ("def", od.source_slice)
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
            merged_items_by_key[key] = ("def", od.source_slice)
            resolved_symbols.append(name)
            ours_modified_or_added[name] = od
        elif bd is None and od is None and td is not None:
            merged_items_by_key[key] = ("def", td.source_slice)
            resolved_symbols.append(name)
            theirs_modified_or_added[name] = td
        elif bd is None and od is not None and td is not None:
            if od.source_slice == td.source_slice:
                merged_items_by_key[key] = ("def", od.source_slice)
                resolved_symbols.append(name)
            else:
                conflicts.append(f"duplicate_addition:{name}")

    return (
        resolved_symbols,
        ours_modified_or_added,
        theirs_modified_or_added,
        ours_hazards,
        theirs_hazards,
        conflicts,
    )


def _check_order_preservation(
    parsed_base: _ParsedModule,
    parsed_ours: _ParsedModule,
    parsed_theirs: _ParsedModule,
) -> list[str]:
    """Fail closed if either side reorders surviving base top-level statements."""
    conflicts: list[str] = []
    base_item_keys = [it.key for it in parsed_base.body_items]
    for side_mod in (parsed_ours, parsed_theirs):
        side_keys = [it.key for it in side_mod.body_items]
        side_key_set = set(side_keys)
        surviving_in_base = [k for k in base_item_keys if k in side_key_set]
        surviving_set = set(surviving_in_base)
        surviving_in_side = [k for k in side_keys if k in surviving_set]
        if surviving_in_base != surviving_in_side:
            conflicts.append(f"statement_order_conflict:{side_mod.label}")
    return conflicts


def _assemble_module_source(
    *,
    merged_doc: str | None,
    merged_future: list[_ImportItem],
    merged_regular_imports: list[_ImportItem],
    parsed_base: _ParsedModule,
    parsed_ours: _ParsedModule,
    parsed_theirs: _ParsedModule,
    merged_items_by_key: dict[str, tuple[str, str]],
) -> str:
    """Assemble module source preserving base top-level statement execution order."""
    ordered_body: list[tuple[str, str, str]] = []
    emitted_keys: set[str] = set()

    for base_item in parsed_base.body_items:
        if base_item.key in merged_items_by_key and base_item.key not in emitted_keys:
            kind, src = merged_items_by_key[base_item.key]
            ordered_body.append((base_item.key, kind, src))
            emitted_keys.add(base_item.key)

    for side_mod in (parsed_ours, parsed_theirs):
        insert_pos = 0
        for item in side_mod.body_items:
            if item.key in emitted_keys:
                for idx, (ekey, _, _) in enumerate(ordered_body):
                    if ekey == item.key:
                        if idx + 1 > insert_pos:
                            insert_pos = idx + 1
                        break
            elif item.key in merged_items_by_key:
                kind, src = merged_items_by_key[item.key]
                ordered_body.insert(insert_pos, (item.key, kind, src))
                emitted_keys.add(item.key)
                insert_pos += 1

    if "dunder_all" in merged_items_by_key and "dunder_all" not in emitted_keys:
        kind, src = merged_items_by_key["dunder_all"]
        ordered_body.append(("dunder_all", kind, src))

    sections: list[str] = []
    if merged_doc is not None:
        sections.append(merged_doc)
    if merged_future:
        sections.append("\n".join(it.format_stmt() for it in merged_future))
    if merged_regular_imports:
        sections.append("\n".join(it.format_stmt() for it in merged_regular_imports))
    if ordered_body:
        body_parts: list[str] = []
        prev_kind: str | None = None
        for _, kind, src in ordered_body:
            if prev_kind is not None:
                body_parts.append("\n\n" if (prev_kind == "def" or kind == "def") else "\n")
            body_parts.append(src)
            prev_kind = kind
        sections.append("".join(body_parts))

    return ("\n\n".join(sections) + "\n") if sections else ""
