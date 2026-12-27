"""Lifecycle consumption auditor for Fractalpus organs.

Classifies every organ module under ``fractalpus/**/*.py`` into:
- ``TRUE_LIFECYCLE_CONSUMED``: imported directly or (when ``include_transitive=True``)
  reachable transitively through non-test runtime imports from active lifecycle roots.
- ``CLI_WRAPPER_ONLY``: not lifecycle-consumed, but imported by standalone CLI wrappers
  under ``fractalpus/commands/*_cmd.py``.
- ``UNREALIZED_POTENTIAL``: neither lifecycle-consumed nor wired to a CLI wrapper.

Rev 62 Pillar-4 Hard Law:
- Zero lifecycle invocation is never evidence of negative utility.
- Every record and integration backlog entry sets ``compost_eligible=False``.
- ``UNREALIZED_POTENTIAL`` entries always carry ``recommended_action="wire_into_lifecycle"``.
"""

from __future__ import annotations

import ast
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
from typing import Any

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

_SCHEMA_VERSION = "1.0"
_SCAN_ROOTS: tuple[str, ...] = ("fractalpus", "hooks", "scripts", "tests")
_PRODUCER_ID = "fractalpus.auditor_cells.lifecycle_consumption_auditor"
_CONSUMER_ID = "fractalpus.organ_activation_audit"
_ACTIVATION_MECHANISM = "auditor_cells.scan_lifecycle_consumption"

_DECISION_MARKERS: frozenset[str] = frozenset(
    {
        "DecisionContractV1",
        "DecisionEffectV1",
        "record_organ_activation",
        "DECISION_CONTRACT_SCHEMA",
        "DECISION_EFFECT_SCHEMA",
    }
)

_SURFACE_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("hook", "guard", "gate", "policy", "watchdog", "shield", "safety", "firewall"),
        "hooks/",
    ),
    (("mcp", "rpc", "server", "bridge"), "mcp_server/"),
    (
        ("ship", "release", "merge", "deploy", "git", "branch", "commit", "pr_"),
        "ship/",
    ),
    (
        (
            "consolidat",
            "digest",
            "memory",
            "ledger",
            "rsi",
            "audit",
            "report",
            "census",
            "retro",
            "summary",
            "reflect",
            "effective_work",
        ),
        "consolidation/",
    ),
    (
        (
            "supervis",
            "daemon",
            "monitor",
            "health",
            "recovery",
            "sentinel",
            "scheduler",
            "heartbeat",
            "retry",
            "watch",
        ),
        "supervisor/",
    ),
    (
        (
            "cli",
            "cmd",
            "command",
            "format",
            "render",
            "display",
            "onboard",
            "doctor",
            "status",
        ),
        "commands/cli_cells/",
    ),
    (
        (
            "bus",
            "swarm",
            "dispatch",
            "route",
            "lane",
            "queue",
            "worker",
            "wave",
            "handoff",
            "mission",
            "task",
            "orchestr",
            "agent",
        ),
        "bus_cells/",
    ),
)


@dataclass(frozen=True)
class OrganConsumptionRecord:
    organ_id: str
    rel_path: str
    subpackage: str
    classification: str
    imported_by: tuple[str, ...]
    invoked_by: tuple[str, ...]
    lifecycle_callers: tuple[str, ...]
    transitive_lifecycle_callers: tuple[str, ...]
    cli_wrapper_callers: tuple[str, ...]
    test_callers: tuple[str, ...]
    other_callers: tuple[str, ...]
    is_direct_lifecycle: bool
    is_transitive_lifecycle: bool
    public_symbols: tuple[str, ...]
    has_decision_instrumentation: bool
    loc: int
    stmt_count: int
    compost_eligible: bool
    recommended_action: str
    suggested_target_surface: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "organ_id": self.organ_id,
            "rel_path": self.rel_path,
            "subpackage": self.subpackage,
            "classification": self.classification,
            "imported_by": list(self.imported_by),
            "invoked_by": list(self.invoked_by),
            "lifecycle_callers": list(self.lifecycle_callers),
            "transitive_lifecycle_callers": list(self.transitive_lifecycle_callers),
            "cli_wrapper_callers": list(self.cli_wrapper_callers),
            "test_callers": list(self.test_callers),
            "other_callers": list(self.other_callers),
            "is_direct_lifecycle": self.is_direct_lifecycle,
            "is_transitive_lifecycle": self.is_transitive_lifecycle,
            "public_symbols": list(self.public_symbols),
            "has_decision_instrumentation": self.has_decision_instrumentation,
            "loc": self.loc,
            "stmt_count": self.stmt_count,
            "compost_eligible": self.compost_eligible,
            "recommended_action": self.recommended_action,
            "suggested_target_surface": self.suggested_target_surface,
        }


@dataclass(frozen=True)
class IntegrationBacklogEntry:
    organ_id: str
    rel_path: str
    classification: str
    leverage_score: float
    score_breakdown: dict[str, float]
    suggested_target_surface: str
    cli_wrapper_callers: tuple[str, ...]
    test_caller_count: int
    public_symbol_count: int
    has_decision_instrumentation: bool
    loc: int
    stmt_count: int
    compost_eligible: bool
    recommended_action: str
    rank: int
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "organ_id": self.organ_id,
            "rel_path": self.rel_path,
            "classification": self.classification,
            "leverage_score": self.leverage_score,
            "score_breakdown": dict(self.score_breakdown),
            "suggested_target_surface": self.suggested_target_surface,
            "cli_wrapper_callers": list(self.cli_wrapper_callers),
            "test_caller_count": self.test_caller_count,
            "public_symbol_count": self.public_symbol_count,
            "has_decision_instrumentation": self.has_decision_instrumentation,
            "loc": self.loc,
            "stmt_count": self.stmt_count,
            "compost_eligible": self.compost_eligible,
            "recommended_action": self.recommended_action,
            "rank": self.rank,
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class LifecycleConsumptionReport:
    schema_version: str
    repo_root: str
    generated_at_utc: str
    include_transitive: bool
    lifecycle_caller_prefixes: tuple[str, ...]
    total_organs: int
    counts: dict[str, int]
    records: tuple[OrganConsumptionRecord, ...]
    command_wrappers: tuple[str, ...]
    highest_leverage_unconsumed: tuple[IntegrationBacklogEntry, ...]
    parse_errors: tuple[dict[str, str], ...]
    graph_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repo_root": self.repo_root,
            "generated_at_utc": self.generated_at_utc,
            "include_transitive": self.include_transitive,
            "lifecycle_caller_prefixes": list(self.lifecycle_caller_prefixes),
            "total_organs": self.total_organs,
            "counts": dict(self.counts),
            "records": [record.to_dict() for record in self.records],
            "command_wrappers": list(self.command_wrappers),
            "highest_leverage_unconsumed": [
                entry.to_dict() for entry in self.highest_leverage_unconsumed
            ],
            "parse_errors": [dict(err) for err in self.parse_errors],
            "graph_digest": self.graph_digest,
        }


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


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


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
    if not parts or parts[0] != "fractalpus":
        return False
    if "__pycache__" in parts:
        return False
    filename = parts[-1]
    if filename in {"__init__.py", "__main__.py"}:
        return False
    if filename.startswith("_"):
        return False
    if _is_cli_wrapper(rel_path):
        return False
    return filename.endswith(".py")


def _module_identity(rel_path: str) -> tuple[str, str]:
    no_ext = rel_path[:-3] if rel_path.endswith(".py") else rel_path
    parts = no_ext.split("/")
    if parts[-1] == "__init__":
        pkg_parts = parts[:-1]
        mod_name = ".".join(pkg_parts)
        return mod_name, mod_name
    mod_name = ".".join(parts)
    enclosing_pkg = ".".join(parts[:-1])
    return mod_name, enclosing_pkg


def _organ_id_from_rel(rel_path: str) -> str:
    return rel_path[:-3].replace("/", ".") if rel_path.endswith(".py") else rel_path.replace("/", ".")


def _subpackage_from_rel(rel_path: str) -> str:
    parts = rel_path.split("/")
    if len(parts) >= 3:
        return parts[1]
    return "fractalpus"


def _extract_string_elements(expr: ast.expr) -> list[str]:
    if not isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return []
    values: list[str] = []
    for elt in expr.elts:
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
            values.append(elt.value)
    return values


def _extract_public_symbols(tree: ast.Module) -> tuple[str, ...]:
    has_dunder_all = False
    exported: list[str] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "__all__" for t in stmt.targets):
                has_dunder_all = True
                exported = _extract_string_elements(stmt.value)
        elif isinstance(stmt, ast.AnnAssign):
            if isinstance(stmt.target, ast.Name) and stmt.target.id == "__all__":
                if stmt.value is not None:
                    has_dunder_all = True
                    exported = _extract_string_elements(stmt.value)
        elif isinstance(stmt, ast.AugAssign):
            if (
                isinstance(stmt.target, ast.Name)
                and stmt.target.id == "__all__"
                and isinstance(stmt.op, ast.Add)
            ):
                has_dunder_all = True
                exported.extend(_extract_string_elements(stmt.value))
    if has_dunder_all:
        return tuple(sorted(set(exported)))

    names: list[str] = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not stmt.name.startswith("_"):
                names.append(stmt.name)
    return tuple(sorted(set(names)))


def _detect_decision_instrumentation(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in _DECISION_MARKERS:
            return True
        if isinstance(node, ast.Attribute) and node.attr in _DECISION_MARKERS:
            return True
        if isinstance(node, ast.alias) and node.name in _DECISION_MARKERS:
            return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in _DECISION_MARKERS:
                return True
    return False


def _count_loc(source: str) -> int:
    count = 0
    for line in source.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            count += 1
    return count


def _count_stmts(tree: ast.Module) -> int:
    return sum(1 for node in ast.walk(tree) if isinstance(node, ast.stmt))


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
    is_import_call = False
    if callee in import_module_aliases:
        is_import_call = True
    else:
        for mod_alias in importlib_aliases:
            if callee == f"{mod_alias}.import_module":
                is_import_call = True
                break
    if not is_import_call:
        return None

    arg_node: ast.expr | None = None
    if call.args:
        arg_node = call.args[0]
    else:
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


_TYPING_MODULES: frozenset[str] = frozenset({"typing", "typing_extensions"})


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
        children = list(ast.iter_child_nodes(node))
        stack.extend(reversed(children))
    return result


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
                node.value,
                import_module_aliases,
                importlib_aliases,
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
                node.value,
                import_module_aliases,
                importlib_aliases,
            )
            if dyn_target:
                module_aliases[node.target.id] = dyn_target

    # Pass 3: dynamic imports and invocation sites.
    for node in live_nodes:
        if not isinstance(node, ast.Call):
            continue
        dyn_target = _dynamic_import_target(
            node,
            import_module_aliases,
            importlib_aliases,
        )
        if dyn_target:
            dyn_path = module_to_path.get(dyn_target)
            if dyn_path and dyn_path != parsed.rel_path:
                imported_paths.add(dyn_path)
            continue

        if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Call):
            chained_target = _dynamic_import_target(
                node.func.value,
                import_module_aliases,
                importlib_aliases,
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
            continue

        dotted = _dotted_name(node.func)
        if not dotted:
            continue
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
            if target_path and target_path != parsed.rel_path:
                invoked_paths.add(target_path)

    return imported_paths, invoked_paths


def _infer_target_surface(subpackage: str, organ_id: str) -> str:
    sub_lower = subpackage.lower()
    organ_lower = organ_id.lower()
    for haystack in (sub_lower, organ_lower):
        for keywords, surface in _SURFACE_RULES:
            if any(kw in haystack for kw in keywords):
                return surface
    return "consolidation/"


def _compute_transitive_lifecycle_callers(
    all_paths: Sequence[str],
    non_test_imports: dict[str, set[str]],
    direct_lifecycle_map: dict[str, set[str]],
) -> dict[str, tuple[str, ...]]:
    lifecycle_roots = sorted(p for p in all_paths if _is_lifecycle_caller(p))
    root_index = {path: idx for idx, path in enumerate(lifecycle_roots)}

    # Bitmask of lifecycle roots that can reach each node in >= 1 hop.
    # For a root R, root_bit[R] is (1 << root_index[R]); propagating
    # (reach_mask[u] | root_bit[u]) along non-test edges u -> v records:
    # - 1-hop direct root callers in direct_mask[v]
    # - 2+-hop indirect root callers in reach_mask[v] & ~direct_mask[v]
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


def _compute_graph_digest(records: Sequence[OrganConsumptionRecord]) -> str:
    payload = [
        [
            rec.organ_id,
            rec.classification,
            list(rec.imported_by),
            list(rec.invoked_by),
        ]
        for rec in sorted(records, key=lambda r: r.organ_id)
    ]
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def build_highest_leverage_backlog(
    records: Sequence[OrganConsumptionRecord],
    *,
    limit: int | None = None,
) -> list[IntegrationBacklogEntry]:
    """Rank all unconsumed organs by deterministic integration leverage.

    Follows Rev 62 Pillar-4: every entry has ``compost_eligible=False`` and
    prescribes wiring into an active lifecycle surface.
    """
    candidates = [
        rec
        for rec in records
        if rec.classification in (CLI_WRAPPER_ONLY, UNREALIZED_POTENTIAL)
    ]
    scored: list[tuple[float, OrganConsumptionRecord, dict[str, float]]] = []
    for rec in candidates:
        breakdown: dict[str, float] = {
            "cli_wrapper_readiness": 30.0 if rec.cli_wrapper_callers else 0.0,
            "public_api_richness": round(6.0 * math.log1p(len(rec.public_symbols)), 4),
            "decision_instrumentation": 15.0 if rec.has_decision_instrumentation else 0.0,
            "test_coverage": round(8.0 * math.log1p(len(rec.test_callers)), 4),
            "substantive_size": round(4.0 * math.log1p(rec.loc), 4),
            "target_surface_clarity": 5.0 if rec.suggested_target_surface else 0.0,
        }
        total = round(sum(breakdown.values()), 4)
        scored.append((total, rec, breakdown))

    scored.sort(key=lambda item: (-item[0], item[1].organ_id))
    if limit is not None:
        if limit <= 0:
            return []
        scored = scored[:limit]

    entries: list[IntegrationBacklogEntry] = []
    for rank, (score, rec, breakdown) in enumerate(scored, start=1):
        action = (
            "wire_cli_into_lifecycle"
            if rec.classification == CLI_WRAPPER_ONLY
            else "wire_into_lifecycle"
        )
        parts: list[str] = []
        if rec.cli_wrapper_callers:
            parts.append(f"already wrapped by {len(rec.cli_wrapper_callers)} CLI command(s)")
        else:
            parts.append("unrealized integration potential")
        parts.append(f"{len(rec.public_symbols)} public symbol(s)")
        parts.append(f"{len(rec.test_callers)} test caller(s)")
        if rec.has_decision_instrumentation:
            parts.append("decision-instrumented")
        parts.append(f"target surface {rec.suggested_target_surface}")
        rationale = (
            f"Candidate for lifecycle integration ({'; '.join(parts)})."
        )
        entries.append(
            IntegrationBacklogEntry(
                organ_id=rec.organ_id,
                rel_path=rec.rel_path,
                classification=rec.classification,
                leverage_score=score,
                score_breakdown=breakdown,
                suggested_target_surface=rec.suggested_target_surface,
                cli_wrapper_callers=rec.cli_wrapper_callers,
                test_caller_count=len(rec.test_callers),
                public_symbol_count=len(rec.public_symbols),
                has_decision_instrumentation=rec.has_decision_instrumentation,
                loc=rec.loc,
                stmt_count=rec.stmt_count,
                compost_eligible=False,
                recommended_action=action,
                rank=rank,
                rationale=rationale,
            )
        )
    return entries


def scan_lifecycle_consumption(
    repo_root: str | Path,
    *,
    include_transitive: bool = True,
) -> LifecycleConsumptionReport:
    """Scan ``repo_root`` and classify lifecycle consumption of every Fractalpus organ."""
    root = Path(repo_root).resolve()
    parse_errors: list[dict[str, str]] = []
    parsed_modules: dict[str, _ParsedModule] = {}
    module_to_path: dict[str, str] = {}
    command_wrappers: list[str] = []
    target_organs: list[str] = []

    py_files: list[Path] = []
    for scan_dir_name in _SCAN_ROOTS:
        scan_dir = root / scan_dir_name
        if not scan_dir.is_dir():
            continue
        for py_path in sorted(scan_dir.rglob("*.py")):
            if "__pycache__" in py_path.parts:
                continue
            py_files.append(py_path)

    for py_path in py_files:
        try:
            rel_path = py_path.relative_to(root).as_posix()
        except ValueError:
            continue

        if _is_cli_wrapper(rel_path):
            command_wrappers.append(rel_path)
        if _is_target_organ(rel_path):
            target_organs.append(rel_path)

        try:
            raw_bytes = py_path.read_bytes()
            source = raw_bytes.decode("utf-8")
            tree = ast.parse(source, filename=rel_path)
        except (OSError, UnicodeDecodeError, SyntaxError, ValueError) as exc:
            parse_errors.append(
                {
                    "path": rel_path,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            continue

        mod_name, enclosing_pkg = _module_identity(rel_path)
        if mod_name:
            module_to_path[mod_name] = rel_path
        parsed_modules[rel_path] = _ParsedModule(
            rel_path=rel_path,
            module_name=mod_name,
            enclosing_package=enclosing_pkg,
            tree=tree,
            loc=_count_loc(source),
            stmt_count=_count_stmts(tree),
            public_symbols=_extract_public_symbols(tree),
            has_decision_instrumentation=_detect_decision_instrumentation(tree),
        )

    all_parsed_paths = sorted(parsed_modules)
    imported_by: dict[str, set[str]] = {p: set() for p in all_parsed_paths}
    invoked_by: dict[str, set[str]] = {p: set() for p in all_parsed_paths}
    non_test_imports: dict[str, set[str]] = {}

    for rel_path in all_parsed_paths:
        parsed = parsed_modules[rel_path]
        imp_targets, inv_targets = _extract_edges(parsed, module_to_path)
        if not rel_path.startswith("tests/"):
            non_test_imports[rel_path] = imp_targets
        for tgt in imp_targets:
            imported_by.setdefault(tgt, set()).add(rel_path)
        for tgt in inv_targets:
            invoked_by.setdefault(tgt, set()).add(rel_path)

    direct_lifecycle_map: dict[str, set[str]] = {
        p: {c for c in callers if _is_lifecycle_caller(c)}
        for p, callers in imported_by.items()
    }
    transitive_map = _compute_transitive_lifecycle_callers(
        all_parsed_paths,
        non_test_imports,
        direct_lifecycle_map,
    )

    records: list[OrganConsumptionRecord] = []
    counts: dict[str, int] = {
        TRUE_LIFECYCLE_CONSUMED: 0,
        CLI_WRAPPER_ONLY: 0,
        UNREALIZED_POTENTIAL: 0,
    }

    for rel_path in sorted(set(target_organs)):
        parsed = parsed_modules.get(rel_path)
        if parsed is None:
            continue
        organ_id = _organ_id_from_rel(rel_path)
        subpackage = _subpackage_from_rel(rel_path)
        all_importers = tuple(sorted(imported_by.get(rel_path, ())))
        all_invokers = tuple(sorted(invoked_by.get(rel_path, ())))

        lc_callers = tuple(sorted(c for c in all_importers if _is_lifecycle_caller(c)))
        trans_lc_callers = transitive_map.get(rel_path, ())
        cli_callers = tuple(sorted(c for c in all_importers if _is_cli_wrapper(c)))
        test_callers = tuple(sorted(c for c in all_importers if c.startswith("tests/")))
        other_callers = tuple(
            sorted(
                c
                for c in all_importers
                if not _is_lifecycle_caller(c)
                and not _is_cli_wrapper(c)
                and not c.startswith("tests/")
            )
        )

        is_direct = bool(lc_callers)
        is_trans = bool(trans_lc_callers)
        if is_direct or (include_transitive and is_trans):
            classification = TRUE_LIFECYCLE_CONSUMED
            recommended_action = "keep_active"
            suggested_surface = ""
        elif cli_callers:
            classification = CLI_WRAPPER_ONLY
            recommended_action = "wire_cli_into_lifecycle"
            suggested_surface = _infer_target_surface(subpackage, organ_id)
        else:
            classification = UNREALIZED_POTENTIAL
            recommended_action = "wire_into_lifecycle"
            suggested_surface = _infer_target_surface(subpackage, organ_id)

        counts[classification] += 1
        records.append(
            OrganConsumptionRecord(
                organ_id=organ_id,
                rel_path=rel_path,
                subpackage=subpackage,
                classification=classification,
                imported_by=all_importers,
                invoked_by=all_invokers,
                lifecycle_callers=lc_callers,
                transitive_lifecycle_callers=trans_lc_callers,
                cli_wrapper_callers=cli_callers,
                test_callers=test_callers,
                other_callers=other_callers,
                is_direct_lifecycle=is_direct,
                is_transitive_lifecycle=is_trans,
                public_symbols=parsed.public_symbols,
                has_decision_instrumentation=parsed.has_decision_instrumentation,
                loc=parsed.loc,
                stmt_count=parsed.stmt_count,
                compost_eligible=False,
                recommended_action=recommended_action,
                suggested_target_surface=suggested_surface,
            )
        )

    backlog = build_highest_leverage_backlog(records, limit=None)
    digest = _compute_graph_digest(records)

    return LifecycleConsumptionReport(
        schema_version=_SCHEMA_VERSION,
        repo_root=str(root),
        generated_at_utc=_utc_now_iso(),
        include_transitive=include_transitive,
        lifecycle_caller_prefixes=LIFECYCLE_CALLER_PREFIXES,
        total_organs=len(records),
        counts=counts,
        records=tuple(records),
        command_wrappers=tuple(sorted(set(command_wrappers))),
        highest_leverage_unconsumed=tuple(backlog),
        parse_errors=tuple(parse_errors),
        graph_digest=digest,
    )


def find_cli_wrapper_only_organs(
    repo_root: str | Path,
    *,
    include_transitive: bool = True,
) -> list[OrganConsumptionRecord]:
    """Return all organs classified as ``CLI_WRAPPER_ONLY``."""
    report = scan_lifecycle_consumption(repo_root, include_transitive=include_transitive)
    return [rec for rec in report.records if rec.classification == CLI_WRAPPER_ONLY]


def build_audit_decision_receipts(
    report: LifecycleConsumptionReport,
    *,
    dry_run: bool = False,
    emit: bool = False,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Build DecisionContractV1 + DecisionEffectV1 receipts for an audit report."""
    contract_schema = "DecisionContractV1"
    effect_schema = "DecisionEffectV1"
    try:
        from fractalpus.effective_work import (
            DECISION_CONTRACT_SCHEMA,
            DECISION_EFFECT_SCHEMA,
        )

        contract_schema = DECISION_CONTRACT_SCHEMA
        effect_schema = DECISION_EFFECT_SCHEMA
    except Exception:
        pass

    provenance = "dry_run" if dry_run else "live_execution"
    changed = (not dry_run) and (report.total_organs > 0)
    decision_contract: dict[str, Any] = {
        "schema_version": contract_schema,
        "producer_id": _PRODUCER_ID,
        "identified_consumer": _CONSUMER_ID,
        "activation_mechanism": _ACTIVATION_MECHANISM,
        "default_on": True,
    }
    decision_effect: dict[str, Any] = {
        "schema_version": effect_schema,
        "producer_id": _PRODUCER_ID,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": provenance,
        "crash_count": 0,
        "behavioral_delta": {
            "changed": changed,
            "certified_by": _CONSUMER_ID,
            "counts": dict(report.counts),
            "backlog_count": len(report.highest_leverage_unconsumed),
            "graph_digest": report.graph_digest,
        },
    }
    digest_payload = json.dumps(
        {
            "decision_contract": decision_contract,
            "decision_effect": decision_effect,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    receipt_digest = hashlib.sha256(digest_payload).hexdigest()[:16]

    emitted = False
    emitted_record: dict[str, Any] | None = None
    if emit and not dry_run:
        try:
            from fractalpus.octopus_ledger.emitter import record_organ_activation

            emitted_record = record_organ_activation(
                _PRODUCER_ID,
                phase="audit",
                invoked=True,
                effective=changed,
                ops_dir=ops_dir,
                provenance=provenance,
                decision_contract=decision_contract,
                decision_effect=decision_effect,
                detail={
                    "receipt_digest": receipt_digest,
                    "graph_digest": report.graph_digest,
                    "total_organs": report.total_organs,
                    "counts": dict(report.counts),
                },
            )
            emitted = emitted_record is not None
        except Exception:
            emitted = False
            emitted_record = None

    return {
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
        "receipt_digest": receipt_digest,
        "provenance": provenance,
        "dry_run": bool(dry_run),
        "emitted": emitted,
        "emitted_record": emitted_record,
    }


def format_consumption_summary(report: LifecycleConsumptionReport) -> str:
    """Render a concise, deterministic plain-text summary of the audit report."""
    lines: list[str] = [
        f"Lifecycle Consumption Audit (schema v{report.schema_version})",
        f"repo_root: {report.repo_root}",
        f"include_transitive: {report.include_transitive} | graph_digest: {report.graph_digest}",
        (
            f"total_organs: {report.total_organs} | "
            f"{TRUE_LIFECYCLE_CONSUMED}: {report.counts.get(TRUE_LIFECYCLE_CONSUMED, 0)} | "
            f"{CLI_WRAPPER_ONLY}: {report.counts.get(CLI_WRAPPER_ONLY, 0)} | "
            f"{UNREALIZED_POTENTIAL}: {report.counts.get(UNREALIZED_POTENTIAL, 0)}"
        ),
        (
            f"command_wrappers: {len(report.command_wrappers)} | "
            f"parse_errors: {len(report.parse_errors)}"
        ),
    ]
    backlog = report.highest_leverage_unconsumed
    if backlog:
        shown = backlog[:10]
        lines.append(
            f"Top unconsumed integration leverage ({len(shown)} of {len(backlog)}):"
        )
        for entry in shown:
            lines.append(
                f"  #{entry.rank} [{entry.classification}] {entry.organ_id} "
                f"score={entry.leverage_score:.2f} -> {entry.suggested_target_surface} "
                f"({entry.recommended_action})"
            )
    else:
        lines.append("Top unconsumed integration leverage: none")
    lines.append(
        "Rev 62 Pillar-4: Zero lifecycle callers indicate unrealized integration potential "
        "(compost_eligible=False; wire into lifecycle surfaces, no deletion or Borax composting)."
    )
    return "\n".join(lines)


__all__ = [
    "TRUE_LIFECYCLE_CONSUMED",
    "CLI_WRAPPER_ONLY",
    "UNREALIZED_POTENTIAL",
    "LIFECYCLE_CALLER_PREFIXES",
    "OrganConsumptionRecord",
    "IntegrationBacklogEntry",
    "LifecycleConsumptionReport",
    "scan_lifecycle_consumption",
    "find_cli_wrapper_only_organs",
    "build_highest_leverage_backlog",
    "build_audit_decision_receipts",
    "format_consumption_summary",
]
