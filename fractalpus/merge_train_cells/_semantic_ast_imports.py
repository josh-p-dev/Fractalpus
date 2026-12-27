"""3-way import and ``__all__`` merge helpers for the semantic AST auto-merger."""

from __future__ import annotations

from ._semantic_ast_types import _DunderAllInfo, _ImportItem, _ParsedModule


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
    inner = ", ".join(repr(e) for e in entries)
    if container == "tuple":
        return f"__all__ = ({inner},)" if len(entries) == 1 else f"__all__ = ({inner})"
    return f"__all__ = [{inner}]"


def _merge_dunder_all_container(
    b: _DunderAllInfo,
    o: _DunderAllInfo,
    t: _DunderAllInfo,
) -> tuple[str, list[str]]:
    """Perform a 3-way merge of ``__all__``'s container type (``list`` vs ``tuple``)."""
    if not b.present:
        if o.present and t.present and o.container != t.container:
            return "list", ["dunder_all_container_conflict"]
        return (o.container if o.present else t.container), []
    o_changed = o.present and o.container != b.container
    t_changed = t.present and t.container != b.container
    if o_changed and t_changed:
        if o.container == t.container:
            return o.container, []
        return b.container, ["dunder_all_container_conflict"]
    if o_changed:
        return o.container, []
    if t_changed:
        return t.container, []
    return b.container, []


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
        if t.entries == b.entries and t.container == b.container:
            return None, (), position, []
        return None, (), position, ["dunder_all_delete_vs_modify"]
    if b.present and o.present and not t.present:
        if o.entries == b.entries and o.container == b.container:
            return None, (), position, []
        return None, (), position, ["dunder_all_delete_vs_modify"]

    container, container_conflicts = _merge_dunder_all_container(b, o, t)
    if container_conflicts:
        return None, (), position, container_conflicts

    b_list = list(b.entries)
    o_list = list(o.entries)
    t_list = list(t.entries)
    b_set = set(b_list)
    o_set = set(o_list)
    t_set = set(t_list)

    if o_list == t_list:
        deduped = tuple(dict.fromkeys(o_list))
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

    entries_tuple = tuple(merged)
    return _format_dunder_all(entries_tuple, container), entries_tuple, position, []
