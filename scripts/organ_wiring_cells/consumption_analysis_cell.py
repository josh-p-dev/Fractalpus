"""Layer 1 cell: AST consumption analysis, alias maps, and scope traversal."""

from __future__ import annotations

import ast
from collections import Counter, defaultdict
from collections.abc import Iterable

from .policy_constants_cell import (
    _collect_binding_refs,
    _collect_loaded_names,
    _collect_loaded_names_single,
    _extract_dynamic_import_literal,
    _is_all_assignment,
    _is_silent_except_handler,
    _is_type_checking_if,
    _iter_runtime_nodes,
    _refs_match_binding,
    _resolve_relative_import,
    _resolve_target_module,
)


def _scope_has_real_consumption(
    stmts: list[ast.stmt],
    binding_list: list[tuple[str, str | None]],
    *,
    in_silent_try: bool = False,
    outer_loaded_names: frozenset[str] = frozenset(),
) -> bool:
    """Return True if any statement in ``stmts`` genuinely consumes an imported binding."""
    # Lazy scope-level loaded-name occurrence counter (O(N) instead of O(N^2) per Assign).
    name_stmt_count: Counter[str] | None = None
    stmt_loaded_cache: dict[int, set[str]] | None = None

    def _ensure_loaded_cache() -> tuple[Counter[str], dict[int, set[str]]]:
        nonlocal name_stmt_count, stmt_loaded_cache
        if name_stmt_count is None or stmt_loaded_cache is None:
            name_stmt_count = Counter()
            stmt_loaded_cache = {}
            for i, s in enumerate(stmts):
                loaded = _collect_loaded_names_single(s)
                stmt_loaded_cache[i] = loaded
                name_stmt_count.update(loaded)
        return name_stmt_count, stmt_loaded_cache

    def _loaded_elsewhere_intersects(assigned_names: set[str], skip_idx: int) -> bool:
        counts, cache = _ensure_loaded_cache()
        skip_loaded = cache.get(skip_idx, set())
        return any(
            counts[n] > (1 if n in skip_loaded else 0)
            for n in assigned_names
        )

    def _outer_names_for_child(skip_idx: int) -> frozenset[str]:
        counts, cache = _ensure_loaded_cache()
        skip_loaded = cache.get(skip_idx, set())
        elsewhere = {n for n, c in counts.items() if c > (1 if n in skip_loaded else 0)}
        return outer_loaded_names | elsewhere

    for idx, stmt in enumerate(stmts):
        if isinstance(stmt, (ast.Import, ast.ImportFrom)) or _is_all_assignment(stmt):
            continue
        if isinstance(stmt, ast.If) and _is_type_checking_if(stmt):
            child_outer = _outer_names_for_child(idx)
            if _scope_has_real_consumption(
                stmt.orelse,
                binding_list,
                in_silent_try=in_silent_try,
                outer_loaded_names=child_outer,
            ):
                return True
            continue
        if isinstance(stmt, ast.Try):
            silent = bool(stmt.handlers) and all(_is_silent_except_handler(h) for h in stmt.handlers)
            child_outer = _outer_names_for_child(idx)
            if _scope_has_real_consumption(
                stmt.body,
                binding_list,
                in_silent_try=in_silent_try or silent,
                outer_loaded_names=child_outer,
            ):
                return True
            if _scope_has_real_consumption(
                stmt.orelse,
                binding_list,
                in_silent_try=in_silent_try,
                outer_loaded_names=child_outer,
            ):
                return True
            if _scope_has_real_consumption(
                stmt.finalbody,
                binding_list,
                in_silent_try=in_silent_try,
                outer_loaded_names=child_outer,
            ):
                return True
            for h in stmt.handlers:
                if _scope_has_real_consumption(
                    h.body,
                    binding_list,
                    in_silent_try=in_silent_try,
                    outer_loaded_names=child_outer,
                ):
                    return True
            continue
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if stmt.decorator_list:
                for d in stmt.decorator_list:
                    ln, ac = _collect_binding_refs(d)
                    if _refs_match_binding(ln, ac, binding_list):
                        return True
            if _scope_has_real_consumption(stmt.body, binding_list, in_silent_try=False):
                return True
            continue
        if isinstance(stmt, ast.ClassDef):
            for b in (*stmt.bases, *stmt.decorator_list):
                ln, ac = _collect_binding_refs(b)
                if _refs_match_binding(ln, ac, binding_list):
                    return True
            if _scope_has_real_consumption(stmt.body, binding_list, in_silent_try=False):
                return True
            continue
        if isinstance(stmt, (ast.If, ast.While, ast.For, ast.AsyncFor, ast.With, ast.AsyncWith)):
            header_nodes: list[ast.AST] = []
            if isinstance(stmt, (ast.If, ast.While)):
                header_nodes.append(stmt.test)
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                header_nodes.append(stmt.iter)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                header_nodes.extend(item.context_expr for item in stmt.items)
            for h in header_nodes:
                ln, ac = _collect_binding_refs(h)
                if _refs_match_binding(ln, ac, binding_list):
                    return True
            child_outer = _outer_names_for_child(idx)
            if _scope_has_real_consumption(
                stmt.body,
                binding_list,
                in_silent_try=in_silent_try,
                outer_loaded_names=child_outer,
            ):
                return True
            orelse = getattr(stmt, "orelse", [])
            if orelse and _scope_has_real_consumption(
                orelse,
                binding_list,
                in_silent_try=in_silent_try,
                outer_loaded_names=child_outer,
            ):
                return True
            continue

        # Leaf statements: Assign, AnnAssign, AugAssign, Return, Yield, Assert, Raise, Expr
        if isinstance(stmt, (ast.Return, ast.Assert, ast.Raise)):
            ln, ac = _collect_binding_refs(stmt)
            if _refs_match_binding(ln, ac, binding_list):
                return True
            continue
        if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            value = stmt.value
            if value is None:
                continue
            ln, ac = _collect_binding_refs(value)
            if not _refs_match_binding(ln, ac, binding_list):
                continue
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            # Assigning into an attribute/subscript mutates downstream state directly.
            if any(isinstance(t, (ast.Attribute, ast.Subscript)) for t in targets):
                return True
            assigned_names = {
                sub.id
                for t in targets
                for sub in ast.walk(t)
                if isinstance(sub, ast.Name) and sub.id != "_"
            }
            if not assigned_names:
                continue
            if _loaded_elsewhere_intersects(assigned_names, idx):
                return True
            if not in_silent_try and (assigned_names & outer_loaded_names):
                return True
            # Module-level constant/spec exports used by callers (e.g. COMMAND_SPEC = ...)
            if any(n.isupper() for n in assigned_names):
                return True
            continue
        if isinstance(stmt, ast.Expr):
            val = stmt.value
            if isinstance(val, ast.Call):
                # Passing the imported symbol/result as an argument to another call consumes it.
                arg_nodes = [*val.args, *(kw.value for kw in val.keywords)]
                matched_arg = False
                for arg in arg_nodes:
                    ln, ac = _collect_binding_refs(arg)
                    if _refs_match_binding(ln, ac, binding_list):
                        matched_arg = True
                        break
                if matched_arg:
                    return True
                # Direct call `mod.fn(...)` as bare Expr: reject if swallowed in silent try
                # OR zero-arg discarded ping; allow state-mutating calls with non-literal state args
                # outside silent try.
                fn_ln, fn_ac = _collect_binding_refs(val.func)
                if _refs_match_binding(fn_ln, fn_ac, binding_list):
                    if in_silent_try:
                        continue
                    has_state_arg = any(
                        not isinstance(a, ast.Constant) for a in arg_nodes
                    )
                    if has_state_arg:
                        return True
            else:
                ln, ac = _collect_binding_refs(val)
                if _refs_match_binding(ln, ac, binding_list):
                    # Bare attribute/name expression does not consume anything.
                    continue

    return False


def _dynamic_import_consumed(tree: ast.Module, target_mod: str) -> bool:
    """Return True only if ``import_module(target_mod)`` / ``__import__(target_mod)`` is consumed."""
    def _matches_target(call: ast.Call) -> bool:
        dyn = _extract_dynamic_import_literal(call)
        return bool(dyn and (dyn == target_mod or dyn.startswith(target_mod + ".")))

    def _stmts_consume(stmts: list[ast.stmt]) -> bool:
        for stmt in stmts:
            if isinstance(stmt, ast.If) and _is_type_checking_if(stmt):
                if _stmts_consume(stmt.orelse):
                    return True
                continue
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if _stmts_consume(stmt.body):
                    return True
                continue
            if isinstance(stmt, (ast.If, ast.While, ast.For, ast.AsyncFor, ast.With, ast.AsyncWith, ast.Try)):
                for branch_name in ("body", "orelse", "finalbody"):
                    branch = getattr(stmt, branch_name, None)
                    if branch and _stmts_consume(branch):
                        return True
                for h in getattr(stmt, "handlers", ()):
                    if _stmts_consume(h.body):
                        return True
                continue
            if isinstance(stmt, (ast.Return, ast.Assert, ast.Raise)):
                if any(isinstance(sub, ast.Call) and _matches_target(sub) for sub in ast.walk(stmt)):
                    return True
                continue
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                val = stmt.value
                if val is None or not any(
                    isinstance(sub, ast.Call) and _matches_target(sub) for sub in ast.walk(val)
                ):
                    continue
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                if any(isinstance(t, (ast.Attribute, ast.Subscript)) for t in targets):
                    return True
                assigned = {
                    sub.id
                    for t in targets
                    for sub in ast.walk(t)
                    if isinstance(sub, ast.Name) and not sub.id.startswith("_")
                }
                if assigned and (assigned & _collect_loaded_names(stmts, skip_node=stmt)):
                    return True
                continue
            if isinstance(stmt, ast.Expr):
                for sub in ast.walk(stmt.value):
                    if (
                        isinstance(sub, ast.Attribute)
                        and isinstance(sub.value, ast.Call)
                        and _matches_target(sub.value)
                    ):
                        return True
                    if isinstance(sub, ast.Call) and not _matches_target(sub):
                        args = [*sub.args, *(kw.value for kw in sub.keywords)]
                        if any(
                            isinstance(a, ast.Call) and _matches_target(a)
                            for arg in args
                            for a in ast.walk(arg)
                        ):
                            return True
        return False

    return _stmts_consume(tree.body)


def _consumer_uses_target(
    tree: ast.Module,
    target_mod: str,
    bindings_by_target: dict[str, list[tuple[str, str | None]]],
) -> bool:
    binding_list = bindings_by_target.get(target_mod)
    if not binding_list:
        return False
    non_dyn = [(n, t) for n, t in binding_list if n != "__dynamic__"]
    if non_dyn and _scope_has_real_consumption(tree.body, non_dyn):
        return True
    if any(name == "__dynamic__" for name, _ in binding_list):
        return _dynamic_import_consumed(tree, target_mod)
    return False


def _extract_import_alias_map(
    tree: ast.Module,
    *,
    package: str,
    known_modules: set[str],
) -> dict[tuple[str, str], str]:
    """Map ``(resolved_target_mod, local_name) -> original_exported_name`` for ``from ... import a as b``."""
    alias_map: dict[tuple[str, str], str] = {}
    for node in _iter_runtime_nodes(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        base = (
            _resolve_relative_import(package, node.level, node.module)
            if node.level > 0
            else node.module
        )
        if not base:
            continue
        resolved_base = _resolve_target_module(base, known_modules)
        if not resolved_base:
            continue
        for alias in node.names:
            if alias.name == "*" or not alias.asname or alias.asname == alias.name:
                continue
            sub = f"{base}.{alias.name}"
            if sub in known_modules:
                continue
            alias_map[(resolved_base, alias.asname)] = alias.name
    return alias_map


def _consumed_symbols_for_target(
    tree: ast.Module,
    target_mod: str,
    bindings_by_target: dict[str, list[tuple[str, str | None]]],
    all_loaded: set[str],
    all_attr_chains: set[str],
    *,
    required_symbols: set[str] | None = None,
    import_alias_map: dict[tuple[str, str], str] | None = None,
) -> set[str]:
    """Return the subset of symbols from ``target_mod`` genuinely consumed by ``tree``.

    Supports both direct symbol imports (``from facade import sym`` and
    ``from facade import orig as alias``) and module-attribute accesses
    (``from pkg import facade; facade.sym()`` or ``import facade as f; f.sym()``).
    """
    binding_list = bindings_by_target.get(target_mod)
    if not binding_list:
        return set()
    consumed: set[str] = set()
    target_leaf = target_mod.rsplit(".", 1)[-1]
    attr_prefix_map: dict[str, list[str]] = defaultdict(list)
    for chain in all_attr_chains:
        parts = chain.split(".")
        if len(parts) >= 2:
            parent_chain = ".".join(parts[:-1])
            attr_prefix_map[parent_chain].append(parts[-1])

    for local_name, attr_tail in binding_list:
        if local_name in {"*", "__dynamic__"}:
            if local_name == "__dynamic__":
                if _dynamic_import_consumed(tree, target_mod):
                    consumed.add(local_name)
            elif _scope_has_real_consumption(tree.body, [(local_name, attr_tail)]):
                consumed.add(local_name)
            continue
        if local_name not in all_loaded:
            continue
        # Direct symbol import (e.g. `from facade import orig as alias`): resolve exported name.
        exported_name = (
            import_alias_map.get((target_mod, local_name), local_name)
            if import_alias_map is not None
            else local_name
        )
        if (
            (required_symbols is None or exported_name in required_symbols)
            and _scope_has_real_consumption(tree.body, [(local_name, attr_tail)])
        ):
            consumed.add(exported_name)
        # Module/facade binding (e.g. `from pkg import facade; facade.sym()`): check attrs.
        base_chain = f"{local_name}.{attr_tail}" if attr_tail else local_name
        attrs = attr_prefix_map.get(base_chain)
        if attrs and (attr_tail is not None or local_name == target_leaf or local_name in all_loaded):
            for attr in set(attrs):
                if required_symbols is not None and attr not in required_symbols:
                    continue
                if attr in consumed:
                    continue
                full_tail = f"{attr_tail}.{attr}" if attr_tail else attr
                if _scope_has_real_consumption(tree.body, [(local_name, full_tail)]):
                    consumed.add(attr)
    return consumed


def _extract_consumed_symbols_map(
    tree: ast.Module,
    bindings_by_target: dict[str, list[tuple[str, str | None]]],
    mod_id: str,
    *,
    import_alias_map: dict[tuple[str, str], str] | None = None,
) -> tuple[set[str], dict[str, set[str]]]:
    """Compute ``(consumed_targets, {target: set_of_consumed_symbols})`` in one ref pass."""
    all_loaded, all_attr_chains = _collect_binding_refs(tree)
    consumed_targets: set[str] = set()
    consumed_symbols: dict[str, set[str]] = {}
    for tgt in bindings_by_target:
        if tgt == mod_id:
            continue
        syms = _consumed_symbols_for_target(
            tree,
            tgt,
            bindings_by_target,
            all_loaded,
            all_attr_chains,
            import_alias_map=import_alias_map,
        )
        if syms:
            consumed_targets.add(tgt)
            consumed_symbols[tgt] = syms
    return consumed_targets, consumed_symbols


def _walk_scope_nodes(scope: ast.AST) -> Iterable[ast.AST]:
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        current = stack.pop()
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield current
        stack.extend(ast.iter_child_nodes(current))
