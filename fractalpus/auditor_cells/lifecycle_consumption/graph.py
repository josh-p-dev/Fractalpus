"""AST import/invocation graph and transitive lifecycle reachability helpers."""

from __future__ import annotations

import ast
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass

TRUE_LIFECYCLE_CONSUMED = "TRUE_LIFECYCLE_CONSUMED"
CLI_WRAPPER_ONLY = "CLI_WRAPPER_ONLY"
UNREALIZED_POTENTIAL = "UNREALIZED_POTENTIAL"

LIFECYCLE_CALLER_PREFIXES: tuple[str, ...] = (
    "hooks/",
    "fractalpus/bus_cells/",
    "fractalpus/bus/",
    "fractalpus/consolidation/",
    "fractalpus/ship/",
    "fractalpus/supervisor/",
    "fractalpus/mcp_server/",
    "fractalpus/commands/cli_cells/",
)

_TYPING_MODULES: frozenset[str] = frozenset({"typing", "typing_extensions"})


@dataclass
class _ParsedModule:
    rel_path: str
    module_name: str
    enclosing_package: str
    tree: ast.Module
    loc: int
    stmt_count: int
    public_symbols: tuple[str, ...]
    has_decision_instrumentation: bool


def _is_lifecycle_caller(rel_path: str) -> bool:
    return any(rel_path.startswith(prefix) for prefix in LIFECYCLE_CALLER_PREFIXES)


def _is_cli_wrapper(rel_path: str) -> bool:
    parts = rel_path.split("/")
    return (
        len(parts) == 3
        and parts[0] == "fractalpus"
        and parts[1] == "commands"
        and parts[2].endswith("_cmd.py")
    )


def _is_target_organ(rel_path: str) -> bool:
    parts = rel_path.split("/")
    if not parts or parts[0] != "fractalpus" or "__pycache__" in parts:
        return False
    filename = parts[-1]
    if filename in {"__init__.py", "__main__.py"} or filename.startswith("_"):
        return False
    if _is_cli_wrapper(rel_path):
        return False
    return filename.endswith(".py")


def _module_identity(rel_path: str) -> tuple[str, str]:
    no_ext = rel_path[:-3] if rel_path.endswith(".py") else rel_path
    parts = no_ext.split("/")
    if parts[-1] == "__init__":
        mod_name = ".".join(parts[:-1])
        return mod_name, mod_name
    return ".".join(parts), ".".join(parts[:-1])


def _organ_id_from_rel(rel_path: str) -> str:
    stripped = rel_path[:-3] if rel_path.endswith(".py") else rel_path
    return stripped.replace("/", ".")


def _subpackage_from_rel(rel_path: str) -> str:
    parts = rel_path.split("/")
    return parts[1] if len(parts) >= 3 else "fractalpus"


def _extract_string_elements(expr: ast.expr) -> list[str]:
    if not isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return []
    return [
        elt.value
        for elt in expr.elts
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
    ]


def _dotted_name(node: ast.expr) -> str | None:
    parts: list[str] = []
    cur: ast.expr = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        parts.reverse()
        return ".".join(parts)
    return None


def _dynamic_import_target(
    call: ast.Call,
    import_module_aliases: set[str],
    importlib_aliases: set[str],
) -> str | None:
    callee = _dotted_name(call.func)
    if callee is None:
        return None
    is_import_call = callee in import_module_aliases or any(
        callee == f"{mod_alias}.import_module" for mod_alias in importlib_aliases
    )
    if not is_import_call:
        return None
    arg_node: ast.expr | None = call.args[0] if call.args else None
    if arg_node is None:
        for kw in call.keywords:
            if kw.arg == "name":
                arg_node = kw.value
                break
    if isinstance(arg_node, ast.Constant) and isinstance(arg_node.value, str):
        target = arg_node.value.strip()
        if target == "fractalpus" or target.startswith("fractalpus."):
            return target
    return None


def _resolve_import_from_base(
    enclosing_package: str,
    level: int,
    module: str | None,
) -> str | None:
    if level <= 0:
        return module or None
    pkg_parts = enclosing_package.split(".") if enclosing_package else []
    trim = level - 1
    if trim > len(pkg_parts):
        return None
    anchor = pkg_parts[: len(pkg_parts) - trim] if trim else list(pkg_parts)
    if module:
        anchor.extend(module.split("."))
    return ".".join(anchor) if anchor else None


def _longest_known_module(dotted: str, module_to_path: dict[str, str]) -> str | None:
    parts = dotted.split(".")
    for end in range(len(parts), 0, -1):
        candidate = ".".join(parts[:end])
        if candidate in module_to_path:
            return candidate
    return None


def _collect_typing_aliases(tree: ast.Module) -> tuple[set[str], set[str]]:
    typing_aliases: set[str] = set(_TYPING_MODULES)
    tc_aliases: set[str] = {"TYPE_CHECKING"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in _TYPING_MODULES:
                    typing_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module in _TYPING_MODULES:
                for alias in node.names:
                    if alias.name == "TYPE_CHECKING":
                        tc_aliases.add(alias.asname or alias.name)
    return typing_aliases, tc_aliases


def _static_branch_value(
    test: ast.expr,
    typing_aliases: set[str],
    tc_aliases: set[str],
) -> bool | None:
    if isinstance(test, ast.Constant):
        return bool(test.value)
    if isinstance(test, ast.Name) and test.id in tc_aliases:
        return False
    if (
        isinstance(test, ast.Attribute)
        and test.attr == "TYPE_CHECKING"
        and isinstance(test.value, ast.Name)
        and test.value.id in typing_aliases
    ):
        return False
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        inner = _static_branch_value(test.operand, typing_aliases, tc_aliases)
        return None if inner is None else (not inner)
    if isinstance(test, ast.BoolOp):
        values = [
            _static_branch_value(v, typing_aliases, tc_aliases) for v in test.values
        ]
        if isinstance(test.op, ast.And):
            if any(v is False for v in values):
                return False
            if values and all(v is True for v in values):
                return True
        elif isinstance(test.op, ast.Or):
            if any(v is True for v in values):
                return True
            if values and all(v is False for v in values):
                return False
    return None


def _iter_live_ast_nodes(
    root: ast.AST,
    typing_aliases: set[str],
    tc_aliases: set[str],
) -> list[ast.AST]:
    """Yield AST nodes while skipping statically dead ``if`` / ``if-else`` branches."""
    result: list[ast.AST] = []
    stack: list[ast.AST] = [root]
    while stack:
        node = stack.pop()
        result.append(node)
        if isinstance(node, ast.If):
            branch = _static_branch_value(node.test, typing_aliases, tc_aliases)
            if branch is False:
                stack.extend(reversed(node.orelse))
                continue
            if branch is True:
                stack.extend(reversed(node.body))
                continue
        elif isinstance(node, ast.IfExp):
            branch = _static_branch_value(node.test, typing_aliases, tc_aliases)
            if branch is False:
                stack.append(node.orelse)
                continue
            if branch is True:
                stack.append(node.body)
                continue
        stack.extend(reversed(list(ast.iter_child_nodes(node))))
    return result


def _resolve_ref_path(
    expr: ast.expr,
    rel_path: str,
    symbol_aliases: dict[str, str],
    module_aliases: dict[str, str],
    module_to_path: dict[str, str],
) -> str | None:
    """Resolve a Name or Attribute reference to an invoked module path."""
    if isinstance(expr, ast.Name):
        mod_name = symbol_aliases.get(expr.id)
        if mod_name:
            target_path = module_to_path.get(mod_name)
            if target_path and target_path != rel_path:
                return target_path
        return None
    if not isinstance(expr, ast.Attribute):
        return None
    dotted = _dotted_name(expr)
    if not dotted:
        return None
    parts = dotted.split(".")
    first = parts[0]
    resolved_mod: str | None = None
    if len(parts) > 1 and first in module_aliases:
        expanded = ".".join([module_aliases[first], *parts[1:-1]])
        resolved_mod = _longest_known_module(expanded, module_to_path)
        if resolved_mod is None and module_aliases[first] in module_to_path:
            resolved_mod = module_aliases[first]
    if resolved_mod is None and first in symbol_aliases:
        sym_mod = symbol_aliases[first]
        if sym_mod in module_to_path:
            resolved_mod = sym_mod
    if resolved_mod is None and len(parts) > 1:
        resolved_mod = _longest_known_module(".".join(parts[:-1]), module_to_path)
    if resolved_mod:
        target_path = module_to_path.get(resolved_mod)
        if target_path and target_path != rel_path:
            return target_path
    return None


def _extract_edges(
    parsed: _ParsedModule,
    module_to_path: dict[str, str],
) -> tuple[set[str], set[str]]:
    imported_paths: set[str] = set()
    invoked_paths: set[str] = set()
    module_aliases: dict[str, str] = {}
    symbol_aliases: dict[str, str] = {}
    importlib_aliases: set[str] = {"importlib"}
    import_module_aliases: set[str] = {"import_module"}

    typing_aliases, tc_aliases = _collect_typing_aliases(parsed.tree)
    live_nodes = _iter_live_ast_nodes(parsed.tree, typing_aliases, tc_aliases)

    # Pass 1: static imports and alias maps (skipping statically dead branches).
    for node in live_nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod_name = alias.name
                bound = alias.asname or alias.name
                if mod_name == "importlib":
                    importlib_aliases.add(bound)
                if alias.asname is not None:
                    module_aliases[alias.asname] = mod_name
                else:
                    top = mod_name.split(".", 1)[0]
                    module_aliases.setdefault(top, top)
                    module_aliases[mod_name] = mod_name
                target_path = module_to_path.get(mod_name)
                if target_path and target_path != parsed.rel_path:
                    imported_paths.add(target_path)
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_import_from_base(
                parsed.enclosing_package,
                node.level,
                node.module,
            )
            if not base:
                continue
            base_path = module_to_path.get(base)
            for alias in node.names:
                if alias.name == "*":
                    if base_path and base_path != parsed.rel_path:
                        imported_paths.add(base_path)
                    continue
                bound = alias.asname or alias.name
                if base == "importlib" and alias.name == "import_module":
                    import_module_aliases.add(bound)
                submod = f"{base}.{alias.name}"
                submod_path = module_to_path.get(submod)
                if submod_path and submod_path != parsed.rel_path:
                    imported_paths.add(submod_path)
                    module_aliases[bound] = submod
                else:
                    symbol_aliases[bound] = base
                if base_path and base_path != parsed.rel_path:
                    imported_paths.add(base_path)

    # Pass 2: dynamic import_module(...) bindings (e.g. `mod = import_module("fractalpus.x")`).
    for node in live_nodes:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            dyn_target = _dynamic_import_target(
                node.value, import_module_aliases, importlib_aliases
            )
            if dyn_target:
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        module_aliases[tgt.id] = dyn_target
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and isinstance(node.value, ast.Call)
        ):
            dyn_target = _dynamic_import_target(
                node.value, import_module_aliases, importlib_aliases
            )
            if dyn_target:
                module_aliases[node.target.id] = dyn_target

    # Pass 3: dynamic imports, decorators, callbacks, and call sites.
    for node in live_nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for dec in node.decorator_list:
                if isinstance(dec, (ast.Name, ast.Attribute)):
                    dec_path = _resolve_ref_path(
                        dec,
                        parsed.rel_path,
                        symbol_aliases,
                        module_aliases,
                        module_to_path,
                    )
                    if dec_path:
                        invoked_paths.add(dec_path)
            continue
        if not isinstance(node, ast.Call):
            continue
        dyn_target = _dynamic_import_target(
            node, import_module_aliases, importlib_aliases
        )
        if dyn_target:
            dyn_path = module_to_path.get(dyn_target)
            if dyn_path and dyn_path != parsed.rel_path:
                imported_paths.add(dyn_path)
            continue
        if isinstance(node.func, ast.Attribute) and isinstance(
            node.func.value, ast.Call
        ):
            chained_target = _dynamic_import_target(
                node.func.value, import_module_aliases, importlib_aliases
            )
            if chained_target:
                chained_path = module_to_path.get(chained_target)
                if chained_path and chained_path != parsed.rel_path:
                    imported_paths.add(chained_path)
                    invoked_paths.add(chained_path)
                continue
        if isinstance(node.func, ast.Name):
            name = node.func.id
            mod_name = symbol_aliases.get(name) or module_aliases.get(name)
            if mod_name:
                target_path = module_to_path.get(mod_name)
                if target_path and target_path != parsed.rel_path:
                    invoked_paths.add(target_path)
        else:
            ref_path = _resolve_ref_path(
                node.func,
                parsed.rel_path,
                symbol_aliases,
                module_aliases,
                module_to_path,
            )
            if ref_path:
                invoked_paths.add(ref_path)

        for arg in node.args:
            if isinstance(arg, (ast.Name, ast.Attribute)):
                cb_path = _resolve_ref_path(
                    arg,
                    parsed.rel_path,
                    symbol_aliases,
                    module_aliases,
                    module_to_path,
                )
                if cb_path:
                    invoked_paths.add(cb_path)
        for kw in node.keywords:
            if isinstance(kw.value, (ast.Name, ast.Attribute)):
                cb_path = _resolve_ref_path(
                    kw.value,
                    parsed.rel_path,
                    symbol_aliases,
                    module_aliases,
                    module_to_path,
                )
                if cb_path:
                    invoked_paths.add(cb_path)

    return imported_paths, invoked_paths


def _compute_transitive_lifecycle_callers(
    all_paths: Sequence[str],
    non_test_imports: dict[str, set[str]],
    direct_lifecycle_map: dict[str, set[str]],
) -> dict[str, tuple[str, ...]]:
    lifecycle_roots = sorted(p for p in all_paths if _is_lifecycle_caller(p))
    root_index = {path: idx for idx, path in enumerate(lifecycle_roots)}

    # Bitmask of lifecycle roots that can reach each node in >= 1 hop:
    # 1-hop direct root callers in direct_mask[v]; 2+-hop indirect in reach & ~direct.
    reach_mask: dict[str, int] = {p: 0 for p in all_paths}
    direct_mask: dict[str, int] = {p: 0 for p in all_paths}
    transitive_mask: dict[str, int] = {p: 0 for p in all_paths}

    queue: deque[str] = deque()
    in_queue: set[str] = set()
    for root in lifecycle_roots:
        bit = 1 << root_index[root]
        for target in non_test_imports.get(root, ()):
            if target == root:
                continue
            direct_mask[target] |= bit
            if not (reach_mask[target] & bit):
                reach_mask[target] |= bit
                if target not in in_queue:
                    in_queue.add(target)
                    queue.append(target)

    while queue:
        src = queue.popleft()
        in_queue.discard(src)
        outgoing_indirect = reach_mask[src]
        if not outgoing_indirect:
            continue
        for target in non_test_imports.get(src, ()):
            if target == src:
                continue
            new_trans = outgoing_indirect & ~transitive_mask[target]
            if new_trans:
                transitive_mask[target] |= new_trans
            new_reach = outgoing_indirect & ~reach_mask[target]
            if new_reach:
                reach_mask[target] |= new_reach
                if target not in in_queue:
                    in_queue.add(target)
                    queue.append(target)

    result: dict[str, tuple[str, ...]] = {}
    for path in all_paths:
        direct_bits = 0
        for caller in direct_lifecycle_map.get(path, ()):
            idx = root_index.get(caller)
            if idx is not None:
                direct_bits |= 1 << idx
        self_idx = root_index.get(path)
        self_bit = (1 << self_idx) if self_idx is not None else 0
        indirect_bits = transitive_mask[path] & ~direct_bits & ~self_bit
        if not indirect_bits:
            result[path] = ()
            continue
        callers: list[str] = []
        bits = indirect_bits
        while bits:
            lsb = bits & -bits
            idx = lsb.bit_length() - 1
            callers.append(lifecycle_roots[idx])
            bits ^= lsb
        callers.sort()
        result[path] = tuple(callers)
    return result
