"""Pure stdlib AST import/binding & consumption helpers for ``scripts/check_organ_wiring.py``.

Extracted under HYP-7A (#9608) as a Strangler-Fig cell to keep the main wiring
auditor modular and maintainable while preserving 100% behavioral parity.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path


def _norm_path(raw: str) -> str:
    return raw.replace("\\", "/").lstrip("./")


def _path_to_module_id(rel_path: str) -> str:
    parts = list(Path(rel_path).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _is_test_rel_path(rel_path: str) -> bool:
    norm = _norm_path(rel_path)
    parts = Path(norm).parts
    lower_parts = [p.lower() for p in parts]
    if any(p in {"tests", "test", "__pycache__", "neg_compile_test", "negative_compile"} for p in lower_parts):
        return True
    name = Path(norm).name.lower()
    return (
        name.startswith("test_") or name.endswith(("_test.py", "_tests.blood", "_test.blood"))
    )


def _is_type_checking_if(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return bool(isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


def _iter_runtime_nodes(tree: ast.AST) -> Iterable[ast.AST]:
    """Walk AST skipping ``if TYPE_CHECKING:`` branches."""
    stack: list[ast.AST] = [tree]
    while stack:
        current = stack.pop()
        if isinstance(current, ast.If) and _is_type_checking_if(current):
            stack.extend(current.orelse)
            continue
        yield current
        stack.extend(ast.iter_child_nodes(current))


def _resolve_relative_import(package: str, level: int, module: str | None) -> str | None:
    pkg_parts = package.split(".") if package else []
    up = level - 1
    if up > len(pkg_parts):
        return None
    base_parts = pkg_parts[: len(pkg_parts) - up] if up > 0 else pkg_parts
    if module:
        base_parts = base_parts + module.split(".")
    resolved = ".".join(part for part in base_parts if part)
    return resolved or None


def _declares_cell_registration(tree: ast.Module, package: str) -> str | None:
    """Return parent registry package when module self-registers as a cell."""
    if package == "fractalpus.mcp_server.gen3_organs":
        has_meta = False
        has_handle = False
        for node in tree.body:
            if (
                isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "ORGAN_META" for t in node.targets)
            ) or (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == "ORGAN_META"
            ):
                has_meta = True
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "handle":
                has_handle = True
        if has_meta and has_handle:
            return package
    rules: dict[str, tuple[str, str, str]] = {
        "fractalpus.commands": ("COMMAND_SPEC", "CommandSpec", "register_command"),
        "fractalpus.bus": ("BUS_COMMAND_SPEC", "BusCommandSpec", "register_bus_command"),
        "fractalpus.organ_probes": ("ORGAN_PROBE", "OrganProbe", "register_organ_probe"),
    }
    for prefix, (spec_name, ctor_name, dec_name) in rules.items():
        if package != prefix and not package.startswith(prefix + "."):
            continue
        for node in tree.body:
            if (
                isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == spec_name for t in node.targets)
                and isinstance(node.value, ast.Call)
                and (
                    (isinstance(node.value.func, ast.Name) and node.value.func.id == ctor_name)
                    or (isinstance(node.value.func, ast.Attribute) and node.value.func.attr == ctor_name)
                )
            ):
                return prefix
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                isinstance(d, ast.Call)
                and (
                    (isinstance(d.func, ast.Name) and d.func.id == dec_name)
                    or (isinstance(d.func, ast.Attribute) and d.func.attr == dec_name)
                )
                for d in node.decorator_list
            ):
                return prefix
            if (
                isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Call)
                and (
                    (isinstance(node.value.func, ast.Name) and node.value.func.id == dec_name)
                    or (isinstance(node.value.func, ast.Attribute) and node.value.func.attr == dec_name)
                )
            ):
                return prefix
    return None


def _extract_dynamic_import_literal(node: ast.Call) -> str | None:
    func = node.func
    is_dyn = (isinstance(func, ast.Name) and func.id == "__import__") or (
        isinstance(func, ast.Attribute) and func.attr == "import_module"
    )
    if not is_dyn or not node.args:
        return None
    first = node.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        val = first.value.strip()
        if val.startswith("fractalpus"):
            return val
    return None


def _resolve_target_module(name: str, known_modules: set[str]) -> str | None:
    if name in known_modules:
        return name
    if name.startswith("fractalpus."):
        parts = name.split(".")
        for idx in range(len(parts) - 1, 0, -1):
            cand = ".".join(parts[:idx])
            if cand in known_modules:
                return cand
    return None


def _extract_excluded_module_names(tree: ast.Module) -> set[str]:
    """Extract literal module names assigned to ``_EXCLUDED_MODULES``."""
    excluded: set[str] = set()
    for node in tree.body:
        targets: list[ast.expr] = []
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            targets = node.targets
            value = node.value
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
            value = node.value
        if value is None or not any(
            isinstance(t, ast.Name) and t.id == "_EXCLUDED_MODULES" for t in targets
        ):
            continue
        seq: ast.expr | None = value
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id in {"frozenset", "set", "tuple", "list"}
            and value.args
        ):
            seq = value.args[0]
        if isinstance(seq, (ast.Set, ast.List, ast.Tuple)):
            for elt in seq.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    excluded.add(elt.value.strip())
    return excluded


def _extract_dynamic_hook_edges(
    tree: ast.Module,
    *,
    rel_path: str,
    package: str,
    known_modules: set[str],
    rel_paths: dict[str, str],
) -> set[str]:
    """Extract dynamic sibling/guard-cell loading edges in ``hooks/`` and ``pkgutil`` packages."""
    norm_rel = _norm_path(rel_path)
    is_hooks = norm_rel.startswith("hooks/")
    is_pkg_init = norm_rel.endswith("/__init__.py")
    if not is_hooks and not is_pkg_init:
        return set()

    edges: set[str] = set()
    has_iter_modules = False
    has_import_module = False
    has_py_glob = False

    for node in _iter_runtime_nodes(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        fname = (
            func.id
            if isinstance(func, ast.Name)
            else (func.attr if isinstance(func, ast.Attribute) else None)
        )
        if is_hooks and fname == "_load_sibling_module" and node.args:
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                target_name = first.value.strip()
                cand = f"{package}.{target_name}" if package else target_name
                if cand in known_modules:
                    edges.add(cand)
        elif is_hooks and fname == "_load_guard_cell" and node.args:
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                target_name = first.value.strip()
                cand = f"hooks.guards.{target_name}"
                if cand in known_modules:
                    edges.add(cand)
        elif is_pkg_init:
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "iter_modules"
                and isinstance(func.value, ast.Name)
                and func.value.id == "pkgutil"
            ):
                has_iter_modules = True
            elif (
                isinstance(func, ast.Attribute)
                and func.attr == "import_module"
                and isinstance(func.value, ast.Name)
                and func.value.id == "importlib"
            ) or (isinstance(func, ast.Name) and func.id == "import_module"):
                has_import_module = True
            elif (
                is_hooks
                and isinstance(func, ast.Attribute)
                and func.attr == "glob"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "*.py"
            ):
                has_py_glob = True

    should_link_siblings = (is_hooks and is_pkg_init and (has_iter_modules or has_py_glob)) or (
        is_pkg_init and has_iter_modules and has_import_module
    )
    if should_link_siblings:
        mod_id = _path_to_module_id(norm_rel)
        prefix = mod_id + "."
        excluded = _extract_excluded_module_names(tree)
        for sib_id in known_modules:
            if not sib_id.startswith(prefix) or "." in sib_id[len(prefix) :]:
                continue
            sib_rel = rel_paths.get(sib_id, "")
            sib_name = Path(sib_rel).name if sib_rel else sib_id.rsplit(".", 1)[-1]
            sib_stem = Path(sib_rel).stem if sib_rel else sib_name
            if sib_name.startswith("_") or sib_stem in excluded or _is_test_rel_path(sib_rel):
                continue
            edges.add(sib_id)

    return edges


def _extract_all_literal_names(tree: ast.Module) -> set[str]:
    """Extract literal string names declared in module-level ``__all__``."""
    names: set[str] = set()

    def _collect_seq(expr: ast.expr | None) -> None:
        if expr is None:
            return
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            for elt in expr.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    names.add(elt.value)
        elif (
            isinstance(expr, ast.BinOp)
            and isinstance(expr.op, ast.Add)
        ):
            _collect_seq(expr.left)
            _collect_seq(expr.right)

    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets
        ) or (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "__all__"
        ) or (
            isinstance(node, ast.AugAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "__all__"
            and isinstance(node.op, ast.Add)
        ):
            _collect_seq(node.value)
        elif (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and isinstance(node.value.func.value, ast.Name)
            and node.value.func.value.id == "__all__"
            and node.value.func.attr == "extend"
            and node.value.args
        ):
            _collect_seq(node.value.args[0])
    return names


def _iter_module_level_runtime_stmts(stmts: list[ast.stmt]) -> Iterable[ast.stmt]:
    """Yield runtime module-level statements, skipping ``TYPE_CHECKING`` and defs."""
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(stmt, ast.If) and _is_type_checking_if(stmt):
            yield from _iter_module_level_runtime_stmts(stmt.orelse)
            continue
        yield stmt
        if isinstance(stmt, (ast.If, ast.While, ast.For, ast.AsyncFor, ast.With, ast.AsyncWith, ast.Try)):
            for branch_name in ("body", "orelse", "finalbody"):
                branch = getattr(stmt, branch_name, None)
                if branch:
                    yield from _iter_module_level_runtime_stmts(branch)
            for h in getattr(stmt, "handlers", ()):
                yield from _iter_module_level_runtime_stmts(h.body)


def _extract_facade_getters(
    tree: ast.Module,
    *,
    mod_id: str,
    package: str,
    known_modules: set[str],
) -> dict[str, str]:
    """Return ``{f'{mod_id}.{fn_name}': target_mod}`` for simple module-returning getters.

    Matches top-level zero-arg functions whose body (ignoring docstring) imports a
    known module and immediately returns that imported local name — e.g.::

        def launch_facade():
            import fractalpus.bus.launch as _launch
            return _launch
    """
    getters: dict[str, str] = {}
    for stmt in tree.body:
        if not isinstance(stmt, ast.FunctionDef):
            continue
        if stmt.args.args or stmt.args.posonlyargs or stmt.args.kwonlyargs:
            continue
        body = list(stmt.body)
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            body = body[1:]
        if len(body) != 2:
            continue
        imp_stmt, ret_stmt = body
        if not (isinstance(ret_stmt, ast.Return) and isinstance(ret_stmt.value, ast.Name)):
            continue
        ret_name = ret_stmt.value.id
        target_mod: str | None = None
        if isinstance(imp_stmt, ast.Import) and len(imp_stmt.names) == 1:
            alias = imp_stmt.names[0]
            local = alias.asname or alias.name.split(".", 1)[0]
            if local == ret_name:
                target_mod = _resolve_target_module(alias.name, known_modules)
        elif isinstance(imp_stmt, ast.ImportFrom) and len(imp_stmt.names) == 1:
            alias = imp_stmt.names[0]
            local = alias.asname or alias.name
            if local == ret_name:
                base = (
                    _resolve_relative_import(package, imp_stmt.level, imp_stmt.module)
                    if imp_stmt.level > 0
                    else imp_stmt.module
                )
                if base:
                    sub = f"{base}.{alias.name}"
                    target_mod = sub if sub in known_modules else _resolve_target_module(base, known_modules)
        if target_mod:
            getters[f"{mod_id}.{stmt.name}"] = target_mod
    return getters


def _extract_facade_getter_call_attrs(
    tree: ast.Module,
    *,
    package: str,
    known_modules: set[str],
) -> dict[str, set[str]]:
    """Return ``{getter_fqn: set_of_attrs_accessed_on_result}`` for ``v = getter(); v.attr``."""
    imported_getters: dict[str, str] = {}
    for stmt in _iter_module_level_runtime_stmts(tree.body):
        if isinstance(stmt, ast.ImportFrom):
            base = (
                _resolve_relative_import(package, stmt.level, stmt.module)
                if stmt.level > 0
                else stmt.module
            )
            if not base or base not in known_modules:
                continue
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                imported_getters[local] = f"{base}.{alias.name}"

    if not imported_getters:
        return {}

    attrs_by_getter: dict[str, set[str]] = defaultdict(set)

    def _scan_scope(stmts: list[ast.stmt]) -> None:
        bound_vars: dict[str, str] = {}
        for node in stmts:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                _scan_scope(node.body)
                continue
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.Assign)
                    and len(sub.targets) == 1
                    and isinstance(sub.targets[0], ast.Name)
                    and isinstance(sub.value, ast.Call)
                    and isinstance(sub.value.func, ast.Name)
                    and not sub.value.args
                    and not sub.value.keywords
                    and sub.value.func.id in imported_getters
                ):
                    bound_vars[sub.targets[0].id] = imported_getters[sub.value.func.id]
        if not bound_vars:
            return
        for node in stmts:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.Attribute)
                    and isinstance(sub.value, ast.Name)
                    and sub.value.id in bound_vars
                ):
                    attrs_by_getter[bound_vars[sub.value.id]].add(sub.attr)

    _scan_scope(tree.body)
    return {k: set(v) for k, v in attrs_by_getter.items()}


def _extract_reexport_map(
    tree: ast.Module,
    *,
    package: str,
    known_modules: set[str],
) -> dict[str, set[str]]:
    """Return ``{target_mod: set_of_reexported_local_names}`` for explicit re-exports.

    A binding is considered re-exported if and only if:
      - it is listed in the module's literal ``__all__``, OR
      - it uses a PEP 484 redundant re-export alias (``from target import sym as sym``
        or ``import target as target``).
    """
    all_names = _extract_all_literal_names(tree)
    reexports: dict[str, set[str]] = defaultdict(set)

    for stmt in _iter_module_level_runtime_stmts(tree.body):
        if isinstance(stmt, ast.ImportFrom):
            base = (
                _resolve_relative_import(package, stmt.level, stmt.module)
                if stmt.level > 0
                else stmt.module
            )
            if not base:
                continue
            resolved_base = _resolve_target_module(base, known_modules)
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                sub = f"{base}.{alias.name}"
                local = alias.asname or alias.name
                target_mod = sub if sub in known_modules else resolved_base
                if not target_mod:
                    continue
                is_redundant_alias = alias.asname is not None and alias.asname == alias.name
                if is_redundant_alias or local in all_names:
                    reexports[target_mod].add(local)
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.asname is not None and alias.asname == alias.name:
                    resolved = _resolve_target_module(alias.name, known_modules)
                    if resolved:
                        reexports[resolved].add(alias.asname)

    return {k: set(v) for k, v in reexports.items()}


def _extract_runtime_import_bindings(
    tree: ast.Module,
    *,
    package: str,
    known_modules: set[str],
) -> tuple[set[str], dict[str, list[tuple[str, str | None]]]]:
    """Return (edge_targets, {target_module: [(local_name, attr_tail_or_None), ...]})."""
    edges: set[str] = set()
    bindings: dict[str, list[tuple[str, str | None]]] = defaultdict(list)

    for node in _iter_runtime_nodes(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                resolved = _resolve_target_module(alias.name, known_modules)
                if not resolved:
                    continue
                edges.add(resolved)
                if alias.asname:
                    bindings[resolved].append((alias.asname, None))
                else:
                    root_name = alias.name.split(".", 1)[0]
                    tail = alias.name.split(".", 1)[1] if "." in alias.name else None
                    bindings[resolved].append((root_name, tail))
        elif isinstance(node, ast.ImportFrom):
            base = (
                _resolve_relative_import(package, node.level, node.module)
                if node.level > 0
                else node.module
            )
            if not base:
                continue
            resolved_base = _resolve_target_module(base, known_modules)
            if resolved_base:
                edges.add(resolved_base)
            for alias in node.names:
                if alias.name == "*":
                    if resolved_base:
                        bindings[resolved_base].append(("*", None))
                    continue
                sub = f"{base}.{alias.name}"
                local = alias.asname or alias.name
                if sub in known_modules:
                    edges.add(sub)
                    bindings[sub].append((local, None))
                elif resolved_base:
                    bindings[resolved_base].append((local, None))
        elif isinstance(node, ast.Call):
            dyn = _extract_dynamic_import_literal(node)
            if not dyn:
                continue
            resolved = _resolve_target_module(dyn, known_modules)
            if resolved:
                edges.add(resolved)
                bindings[resolved].append(("__dynamic__", None))

    return edges, bindings


def _is_silent_except_handler(handler: ast.ExceptHandler) -> bool:
    if not handler.body:
        return True
    if len(handler.body) == 1:
        stmt = handler.body[0]
        if isinstance(stmt, ast.Pass):
            return True
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis:
            return True
        if isinstance(stmt, ast.Return) and (
            stmt.value is None
            or (isinstance(stmt.value, ast.Constant) and stmt.value.value in (None, False, 0))
        ):
            return True
    return False


def _collect_binding_refs(node: ast.AST) -> tuple[set[str], set[str]]:
    """Single-pass iterative collection of loaded variable names and dotted attr prefixes."""
    loaded_names: set[str] = set()
    attr_chains: set[str] = set()
    stack: list[ast.AST] = [node]
    while stack:
        sub = stack.pop()
        sub_type = type(sub)
        if sub_type is ast.Name:
            if isinstance(sub.ctx, ast.Load):
                loaded_names.add(sub.id)
            continue
        if sub_type is ast.Attribute:
            chain: list[str] = [sub.attr]
            cur: ast.AST = sub.value
            while type(cur) is ast.Attribute:
                chain.append(cur.attr)
                cur = cur.value
            if type(cur) is ast.Name:
                chain.reverse()
                acc = cur.id
                for part in chain:
                    acc = f"{acc}.{part}"
                    attr_chains.add(acc)
            # Still push inner expressions (e.g., call args inside `foo(bar).baz`)
            stack.append(cur)
            continue
        stack.extend(ast.iter_child_nodes(sub))
    return loaded_names, attr_chains


def _refs_match_binding(
    loaded_names: set[str],
    attr_chains: set[str],
    binding_list: list[tuple[str, str | None]],
) -> bool:
    for local_name, attr_tail in binding_list:
        if local_name in {"*", "__dynamic__"}:
            return True
        if not attr_tail:
            if local_name in loaded_names:
                return True
        elif f"{local_name}.{attr_tail}" in attr_chains:
            return True
    return False


def _node_references_binding(node: ast.AST, local_name: str, attr_tail: str | None) -> bool:
    if local_name in {"*", "__dynamic__"}:
        return True
    loaded_names, attr_chains = _collect_binding_refs(node)
    if not attr_tail:
        return local_name in loaded_names
    return f"{local_name}.{attr_tail}" in attr_chains


def _is_all_assignment(stmt: ast.stmt) -> bool:
    return isinstance(stmt, ast.Assign) and all(
        isinstance(t, ast.Name) and t.id == "__all__" for t in stmt.targets
    )


def _collect_loaded_names_single(stmt: ast.stmt) -> set[str]:
    names: set[str] = set()
    for sub in _iter_runtime_nodes(stmt):
        if type(sub) is ast.Name and isinstance(sub.ctx, ast.Load):
            names.add(sub.id)
    return names


def _collect_loaded_names(stmts: list[ast.stmt], skip_node: ast.AST) -> set[str]:
    names: set[str] = set()
    for stmt in stmts:
        if stmt is skip_node:
            continue
        names.update(_collect_loaded_names_single(stmt))
    return names
