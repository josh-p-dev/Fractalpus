"""Deterministic AST-validated policy mutation and sandboxed replay for RSI.

This module is stdlib-only and provides:
- ``PolicySurface``: supported shadow RSI policy surfaces.
- ``PolicyProgram``: immutable, JSON-serializable policy program descriptor.
- ``validate_policy_ast``: strict static AST safety validator.
- ``PolicyMutator``: baseline program generator, deterministic mutator, and
  sandboxed compiler with zero file, network, or environment I/O.
- ``replay_policy_on_trace``: pure deterministic replay against a duck-typed
  trace record.
"""

from __future__ import annotations

import ast
import hashlib
import random
import textwrap
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Iterable, Mapping

_FORBIDDEN_NAMES: frozenset[str] = frozenset(
    {
        "exec",
        "eval",
        "open",
        "__import__",
        "compile",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
    }
)

_SAFE_BUILTINS: dict[str, Any] = {
    "min": min,
    "max": max,
    "abs": abs,
    "round": round,
    "int": int,
    "float": float,
    "bool": bool,
    "str": str,
}


_MAX_AST_NODE_COUNT: int = 250
EVOLVE_BLOCK_START: str = "# EVOLVE-BLOCK-START"
EVOLVE_BLOCK_END: str = "# EVOLVE-BLOCK-END"


def extract_evolve_block(source_code: str) -> str:
    """Extract the region between EVOLVE-BLOCK-START and EVOLVE-BLOCK-END."""
    if not isinstance(source_code, str) or not source_code:
        return ""
    lines = source_code.splitlines()
    start_idx: int | None = None
    end_idx: int | None = None
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped == EVOLVE_BLOCK_START and start_idx is None:
            start_idx = idx + 1
        elif stripped == EVOLVE_BLOCK_END and start_idx is not None:
            end_idx = idx
            break
    if start_idx is None or end_idx is None or end_idx < start_idx:
        return ""
    return textwrap.dedent("\n".join(lines[start_idx:end_idx])).strip()


def compute_evolve_block_hash(source_code: str) -> str:
    """Return a deterministic 12-char SHA-256 hex digest of the evolve block."""
    block = extract_evolve_block(source_code)
    if not block:
        return ""
    return hashlib.sha256(block.encode("utf-8")).hexdigest()[:12]


class PolicySurface(str, Enum):
    """Policy surfaces eligible for shadow RSI mutation and replay."""

    WATCH_BACKOFF = "watch_backoff"
    GEAR_HYSTERESIS = "gear_hysteresis"
    RETRY_ESCALATION = "retry_escalation"
    BUDGET_PACING = "budget_pacing"


@dataclass(frozen=True)
class PolicyProgram:
    """Immutable descriptor for a single executable policy function."""

    program_id: str
    surface: PolicySurface
    function_name: str
    source_code: str
    params: dict[str, float | int | str]
    ast_node_count: int
    parent_id: str | None = None
    mutation_op: str = "baseline"
    generation: int = 0
    secondary_parent_id: str | None = None
    evolve_block_hash: str = ""

    def extract_evolve_block(self) -> str:
        """Return the evolve-block region of this program's source code."""
        return extract_evolve_block(self.source_code)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this policy program to a JSON-safe dictionary."""
        return {
            "program_id": self.program_id,
            "surface": self.surface.value,
            "function_name": self.function_name,
            "source_code": self.source_code,
            "params": dict(self.params),
            "ast_node_count": int(self.ast_node_count),
            "parent_id": self.parent_id,
            "mutation_op": self.mutation_op,
            "generation": int(self.generation),
            "secondary_parent_id": self.secondary_parent_id,
            "evolve_block_hash": self.evolve_block_hash or compute_evolve_block_hash(self.source_code),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PolicyProgram:
        """Deserialize a policy program from a mapping."""
        raw_surface = data["surface"]
        surface = (
            raw_surface
            if isinstance(raw_surface, PolicySurface)
            else PolicySurface(str(raw_surface))
        )
        raw_params = data.get("params", {})
        params: dict[str, float | int | str] = {}
        if isinstance(raw_params, Mapping):
            for k, v in raw_params.items():
                if isinstance(v, (bool, int, float, str)):
                    params[str(k)] = int(v) if isinstance(v, bool) else v
        parent_raw = data.get("parent_id")
        sec_parent_raw = data.get("secondary_parent_id")
        source_code = str(data["source_code"])
        block_hash = str(data.get("evolve_block_hash", "")) or compute_evolve_block_hash(source_code)
        return cls(
            program_id=str(data["program_id"]),
            surface=surface,
            function_name=str(data["function_name"]),
            source_code=source_code,
            params=params,
            ast_node_count=int(data["ast_node_count"]),
            parent_id=None if parent_raw is None else str(parent_raw),
            mutation_op=str(data.get("mutation_op", "baseline")),
            generation=int(data.get("generation", 0)),
            secondary_parent_id=None if sec_parent_raw is None else str(sec_parent_raw),
            evolve_block_hash=block_hash,
        )


def validate_policy_ast(source_code: str, expected_fn: str) -> tuple[bool, str, int]:
    """Validate that *source_code* is a single pure, safe policy function.

    Returns ``(ok, reason, ast_node_count)``.
    """
    if not isinstance(source_code, str) or not source_code.strip():
        return (False, "empty_source", 0)

    try:
        tree = ast.parse(source_code)
    except SyntaxError as exc:
        return (False, f"syntax_error: {exc.msg}", 0)

    node_count = sum(1 for _ in ast.walk(tree))
    if node_count > _MAX_AST_NODE_COUNT:
        return (False, f"ast_node_count_exceeded: {node_count} > {_MAX_AST_NODE_COUNT}", node_count)

    top_level_defs = [
        node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]
    if len(top_level_defs) != 1:
        return (False, f"expected_single_top_level_function_got_{len(top_level_defs)}", node_count)

    only_def = top_level_defs[0]
    if not isinstance(only_def, ast.FunctionDef):
        return (False, "top_level_def_must_be_sync_function", node_count)
    if only_def.name != expected_fn:
        return (False, f"unexpected_function_name: {only_def.name}", node_count)

    for arg in (
        list(only_def.args.posonlyargs)
        + list(only_def.args.args)
        + list(only_def.args.kwonlyargs)
        + ([only_def.args.vararg] if only_def.args.vararg else [])
        + ([only_def.args.kwarg] if only_def.args.kwarg else [])
    ):
        if arg.arg.startswith("_") or arg.arg.endswith("__"):
            return (False, f"forbidden_arg_name: {arg.arg}", node_count)

    for node in tree.body:
        if node is only_def:
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue
        return (False, f"disallowed_top_level_statement: {type(node).__name__}", node_count)

    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            return (False, f"forbidden_import: {type(node).__name__}", node_count)
        if isinstance(node, ast.While):
            return (False, "forbidden_while_loop", node_count)
        if isinstance(node, (ast.For, ast.AsyncFor, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            return (False, f"forbidden_iteration: {type(node).__name__}", node_count)
        if isinstance(node, (ast.Global, ast.Nonlocal, ast.Await, ast.Yield, ast.YieldFrom)):
            return (False, f"forbidden_non_pure_op: {type(node).__name__}", node_count)
        if isinstance(node, ast.Attribute):
            return (False, f"forbidden_attribute_access: {node.attr}", node_count)
        if isinstance(node, ast.Name):
            if node.id in _FORBIDDEN_NAMES:
                return (False, f"forbidden_name: {node.id}", node_count)
            if node.id.startswith("_") or node.id.endswith("__"):
                return (False, f"forbidden_dunder_or_private_name: {node.id}", node_count)

    params: set[str] = {
        arg.arg
        for arg in (
            list(only_def.args.posonlyargs)
            + list(only_def.args.args)
            + list(only_def.args.kwonlyargs)
            + ([only_def.args.vararg] if only_def.args.vararg else [])
            + ([only_def.args.kwarg] if only_def.args.kwarg else [])
        )
    }
    safe_builtins = set(_SAFE_BUILTINS.keys())

    def _check_expr_loads(expr: ast.AST, assigned: set[str]) -> str | None:
        for sub in ast.walk(expr):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                if sub.id not in params and sub.id not in assigned and sub.id not in safe_builtins:
                    return sub.id
        return None

    def _check_stmts(stmts: list[ast.stmt], assigned: set[str]) -> str | None:
        local_assigned = set(assigned)
        for stmt in stmts:
            if isinstance(stmt, ast.Assign):
                if (bad := _check_expr_loads(stmt.value, local_assigned)) is not None:
                    return bad
                for target in stmt.targets:
                    for sub in ast.walk(target):
                        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                            local_assigned.add(sub.id)
            elif isinstance(stmt, ast.AnnAssign):
                if stmt.value is not None:
                    if (bad := _check_expr_loads(stmt.value, local_assigned)) is not None:
                        return bad
                for sub in ast.walk(stmt.target):
                    if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                        local_assigned.add(sub.id)
            elif isinstance(stmt, ast.AugAssign):
                if (bad := _check_expr_loads(stmt.value, local_assigned)) is not None:
                    return bad
                if isinstance(stmt.target, ast.Name):
                    if stmt.target.id not in params and stmt.target.id not in local_assigned and stmt.target.id not in safe_builtins:
                        return stmt.target.id
                    local_assigned.add(stmt.target.id)
            elif isinstance(stmt, ast.If):
                if (bad := _check_expr_loads(stmt.test, local_assigned)) is not None:
                    return bad
                if (bad := _check_stmts(stmt.body, local_assigned)) is not None:
                    return bad
                if (bad := _check_stmts(stmt.orelse, local_assigned)) is not None:
                    return bad
            else:
                if (bad := _check_expr_loads(stmt, local_assigned)) is not None:
                    return bad
                for sub in ast.walk(stmt):
                    if isinstance(sub, ast.NamedExpr):
                        local_assigned.add(sub.target.id)
        return None

    if (unbound := _check_stmts(only_def.body, set())) is not None:
        return (False, f"unbound_name: {unbound}", node_count)

    return (True, "ok", node_count)


def _deterministic_program_id(
    surface: PolicySurface,
    source_code: str,
    parent_id: str | None,
    mutation_op: str,
) -> str:
    payload = f"{surface.value}|{parent_id or 'root'}|{mutation_op}|{source_code}".encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()[:12]
    return f"{surface.value}-{digest}"


def _render_watch_backoff(params: Mapping[str, float | int | str]) -> str:
    base = float(params["base_seconds"])
    mult = float(params["backoff_multiplier"])
    max_s = float(params["max_seconds"])
    stall_div = float(params["stall_divisor"])
    compaction_bonus = float(params["compaction_bonus"])
    return (
        "def watch_backoff_seconds(stall_seconds, retry_count, compactions):\n"
        f"    {EVOLVE_BLOCK_START}\n"
        f"    base = {base:.2f}\n"
        f"    step = base * ({mult:.2f} ** min(int(retry_count), 6))\n"
        f"    stall_adj = max(0.0, float(stall_seconds)) / {stall_div:.2f}\n"
        f"    comp_adj = max(0, int(compactions)) * {compaction_bonus:.2f}\n"
        f"    return round(min({max_s:.2f}, max(base, step + stall_adj + comp_adj)), 3)\n"
        f"    {EVOLVE_BLOCK_END}\n"
    )


def _render_gear_hysteresis(params: Mapping[str, float | int | str]) -> str:
    high_util = float(params["high_utilization"])
    low_util = float(params["low_utilization"])
    stall_thresh = float(params["stall_threshold"])
    retry_thresh = int(params["retry_threshold"])
    return (
        "def select_gear_tier(budget_utilization, stall_seconds, retry_count, ci_failed):\n"
        f"    {EVOLVE_BLOCK_START}\n"
        f"    if ci_failed or int(retry_count) >= {retry_thresh} or float(stall_seconds) >= {stall_thresh:.2f}:\n"
        '        return "high"\n'
        f"    if float(budget_utilization) >= {high_util:.3f}:\n"
        '        return "low"\n'
        f"    if float(budget_utilization) <= {low_util:.3f}:\n"
        '        return "medium"\n'
        '    return "low"\n'
        f"    {EVOLVE_BLOCK_END}\n"
    )


def _render_retry_escalation(params: Mapping[str, float | int | str]) -> str:
    max_retries = int(params["max_retries"])
    stall_limit = float(params["stall_limit"])
    util_limit = float(params["utilization_limit"])
    compaction_limit = int(params["compaction_limit"])
    return (
        "def decide_retry_or_escalate(retry_count, stall_seconds, budget_utilization, ci_failed, compactions):\n"
        f"    {EVOLVE_BLOCK_START}\n"
        f"    if int(retry_count) >= {max_retries}:\n"
        '        return "escalate"\n'
        f"    if ci_failed and float(stall_seconds) >= {stall_limit:.2f}:\n"
        '        return "escalate"\n'
        f"    if float(budget_utilization) >= {util_limit:.3f} and int(compactions) >= {compaction_limit}:\n"
        '        return "escalate"\n'
        '    return "retry"\n'
        f"    {EVOLVE_BLOCK_END}\n"
    )


def _render_budget_pacing(params: Mapping[str, float | int | str]) -> str:
    floor_r = float(params["floor_reserve"])
    ceil_r = float(params["ceiling_reserve"])
    slope = float(params["utilization_slope"])
    comp_pen = float(params["compaction_penalty"])
    retry_pen = float(params["retry_penalty"])
    return (
        "def pace_budget_reserve(budget_utilization, steps, compactions, retry_count):\n"
        f"    {EVOLVE_BLOCK_START}\n"
        f"    raw = {floor_r:.3f} + max(0.0, float(budget_utilization)) * {slope:.3f}\n"
        f"    raw = raw + max(0, int(compactions)) * {comp_pen:.3f}\n"
        f"    raw = raw + max(0, int(retry_count)) * {retry_pen:.3f}\n"
        f"    return round(min({ceil_r:.3f}, max({floor_r:.3f}, raw)), 4)\n"
        f"    {EVOLVE_BLOCK_END}\n"
    )


_SURFACE_FUNCTIONS: dict[PolicySurface, str] = {
    PolicySurface.WATCH_BACKOFF: "watch_backoff_seconds",
    PolicySurface.GEAR_HYSTERESIS: "select_gear_tier",
    PolicySurface.RETRY_ESCALATION: "decide_retry_or_escalate",
    PolicySurface.BUDGET_PACING: "pace_budget_reserve",
}

_SURFACE_RENDERERS: dict[PolicySurface, Callable[[Mapping[str, float | int | str]], str]] = {
    PolicySurface.WATCH_BACKOFF: _render_watch_backoff,
    PolicySurface.GEAR_HYSTERESIS: _render_gear_hysteresis,
    PolicySurface.RETRY_ESCALATION: _render_retry_escalation,
    PolicySurface.BUDGET_PACING: _render_budget_pacing,
}


def _render_function_with_evolve_block(fn_def: ast.FunctionDef) -> str:
    """Render *fn_def* with EVOLVE-BLOCK-START/END markers around its body."""
    args_src = ast.unparse(fn_def.args)
    header = f"def {fn_def.name}({args_src}):"
    body_lines: list[str] = []
    for stmt in fn_def.body:
        stmt_src = ast.unparse(stmt)
        for line in stmt_src.splitlines():
            body_lines.append(f"    {line}")
    return (
        f"{header}\n"
        f"    {EVOLVE_BLOCK_START}\n"
        + "\n".join(body_lines)
        + f"\n    {EVOLVE_BLOCK_END}\n"
    )


def _parse_single_fn(source_code: str) -> ast.FunctionDef | None:
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return None
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        return None
    return tree.body[0]


def _build_structural_mutant(
    program: PolicyProgram,
    fn_def: ast.FunctionDef,
    op_label: str,
    *,
    secondary_parent_id: str | None = None,
    generation_override: int | None = None,
) -> PolicyProgram | None:
    ast.fix_missing_locations(fn_def)
    source = _render_function_with_evolve_block(fn_def)
    ok, _reason, node_count = validate_policy_ast(source, program.function_name)
    if not ok:
        return None
    pid = _deterministic_program_id(program.surface, source, program.program_id, op_label)
    if pid == program.program_id:
        return None
    gen = generation_override if generation_override is not None else program.generation + 1
    return PolicyProgram(
        program_id=pid,
        surface=program.surface,
        function_name=program.function_name,
        source_code=source,
        params=dict(program.params),
        ast_node_count=node_count,
        parent_id=program.program_id,
        mutation_op=op_label,
        generation=gen,
        secondary_parent_id=secondary_parent_id,
        evolve_block_hash=compute_evolve_block_hash(source),
    )


def insert_guard_branch(program: PolicyProgram, rng: random.Random) -> PolicyProgram | None:
    """AST operator: insert an early-return guard branch into the evolve block."""
    fn_def = _parse_single_fn(program.source_code)
    if fn_def is None:
        return None

    surface = program.surface
    if surface == PolicySurface.WATCH_BACKOFF:
        max_s = float(program.params.get("max_seconds", 300.0))
        guard_src = (
            f"if int(retry_count) >= 5 or float(stall_seconds) >= 300.0:\n"
            f"    return round(min({max_s:.2f}, max(15.0, float(stall_seconds) * 0.5)), 3)"
        )
    elif surface == PolicySurface.GEAR_HYSTERESIS:
        guard_src = (
            'if bool(ci_failed) and float(budget_utilization) >= 0.85:\n'
            '    return "high"'
        )
    elif surface == PolicySurface.RETRY_ESCALATION:
        guard_src = (
            'if int(retry_count) >= 2 and bool(ci_failed):\n'
            '    return "escalate"'
        )
    elif surface == PolicySurface.BUDGET_PACING:
        ceil_r = float(program.params.get("ceiling_reserve", 0.55))
        floor_r = float(program.params.get("floor_reserve", 0.10))
        guard_src = (
            f"if int(compactions) >= 4 or int(retry_count) >= 3:\n"
            f"    return round(min({ceil_r:.3f}, max({floor_r:.3f}, {floor_r:.3f} + 0.25)), 4)"
        )
    else:
        return None

    guard_stmt = ast.parse(guard_src).body[0]
    fn_def.body.insert(0, guard_stmt)
    return _build_structural_mutant(program, fn_def, "insert_guard_branch")


def dual_window_hysteresis(program: PolicyProgram, rng: random.Random) -> PolicyProgram | None:
    """AST operator: insert a dual-window deadband hysteresis branch."""
    fn_def = _parse_single_fn(program.source_code)
    if fn_def is None:
        return None

    surface = program.surface
    if surface == PolicySurface.GEAR_HYSTERESIS:
        low_u = float(program.params.get("low_utilization", 0.45))
        high_u = float(program.params.get("high_utilization", 0.80))
        hyst_src = (
            f"if {low_u:.3f} <= float(budget_utilization) <= {high_u:.3f} "
            f"and float(stall_seconds) < 120.0 and int(retry_count) == 0:\n"
            '    return "low"'
        )
    elif surface == PolicySurface.WATCH_BACKOFF:
        base = float(program.params.get("base_seconds", 15.0))
        hyst_src = (
            f"if float(stall_seconds) < 20.0 and int(retry_count) == 0 and int(compactions) == 0:\n"
            f"    return round({base:.2f}, 3)"
        )
    elif surface == PolicySurface.RETRY_ESCALATION:
        hyst_src = (
            'if int(retry_count) == 0 and float(stall_seconds) < 60.0 and not bool(ci_failed):\n'
            '    return "retry"'
        )
    elif surface == PolicySurface.BUDGET_PACING:
        floor_r = float(program.params.get("floor_reserve", 0.10))
        hyst_src = (
            f"if float(budget_utilization) <= 0.30 and int(compactions) == 0 and int(retry_count) == 0:\n"
            f"    return round({floor_r:.3f}, 4)"
        )
    else:
        return None

    hyst_stmt = ast.parse(hyst_src).body[0]
    fn_def.body.insert(0, hyst_stmt)
    return _build_structural_mutant(program, fn_def, "dual_window_hysteresis")


def adaptive_backoff_curve(program: PolicyProgram, rng: random.Random) -> PolicyProgram | None:
    """AST operator: apply pure-Python adaptive power/ratio curve."""
    fn_def = _parse_single_fn(program.source_code)
    if fn_def is None:
        return None

    surface = program.surface
    if surface == PolicySurface.WATCH_BACKOFF:
        base = float(program.params.get("base_seconds", 15.0))
        max_s = float(program.params.get("max_seconds", 300.0))
        curve_src = (
            "ratio = min(1.0, max(0.0, float(stall_seconds) / 300.0))\n"
            f"adaptive = {base:.2f} * (1.0 + min(6, max(0, int(retry_count))) ** 1.25 * 0.5) * (1.0 + ratio ** 0.75)\n"
            f"return round(min({max_s:.2f}, max({base:.2f}, adaptive + max(0, int(compactions)) * 10.0)), 3)"
        )
        fn_def.body = ast.parse(curve_src).body
    elif surface == PolicySurface.BUDGET_PACING:
        floor_r = float(program.params.get("floor_reserve", 0.10))
        ceil_r = float(program.params.get("ceiling_reserve", 0.55))
        slope = float(program.params.get("utilization_slope", 0.35))
        curve_src = (
            f"util_term = (min(1.0, max(0.0, float(budget_utilization))) ** 1.2) * {slope:.3f}\n"
            f"raw = {floor_r:.3f} + util_term + max(0, int(compactions)) * 0.03 + max(0, int(retry_count)) * 0.04\n"
            f"return round(min({ceil_r:.3f}, max({floor_r:.3f}, raw)), 4)"
        )
        fn_def.body = ast.parse(curve_src).body
    elif surface == PolicySurface.GEAR_HYSTERESIS:
        curve_src = (
            "if (min(1.0, max(0.0, float(stall_seconds) / 300.0)) ** 0.8 + min(1.0, max(0, int(retry_count)) / 4.0)) >= 1.1:\n"
            '    return "high"'
        )
        fn_def.body.insert(0, ast.parse(curve_src).body[0])
    elif surface == PolicySurface.RETRY_ESCALATION:
        curve_src = (
            "if (min(1.0, max(0.0, float(stall_seconds) / 300.0)) ** 0.8 + min(1.0, max(0, int(retry_count)) / 4.0)) >= 1.25 and bool(ci_failed):\n"
            '    return "escalate"'
        )
        fn_def.body.insert(0, ast.parse(curve_src).body[0])
    else:
        return None

    return _build_structural_mutant(program, fn_def, "adaptive_backoff_curve")


def clamp_bounds(program: PolicyProgram, rng: random.Random) -> PolicyProgram | None:
    """AST operator: wrap numeric return expressions in min/max bounds."""
    fn_def = _parse_single_fn(program.source_code)
    if fn_def is None:
        return None

    surface = program.surface
    if surface == PolicySurface.WATCH_BACKOFF:
        lo, hi = 1.0, 600.0
    elif surface == PolicySurface.BUDGET_PACING:
        lo, hi = 0.0, 1.0
    elif surface in (PolicySurface.GEAR_HYSTERESIS, PolicySurface.RETRY_ESCALATION):
        # For categorical surfaces, insert a defensive bounds check on numeric inputs
        clamp_src = (
            "if float(budget_utilization) > 1.0 and int(retry_count) >= 1:\n"
            + ('    return "high"' if surface == PolicySurface.GEAR_HYSTERESIS else '    return "escalate"')
        )
        fn_def.body.insert(0, ast.parse(clamp_src).body[0])
        return _build_structural_mutant(program, fn_def, "clamp_bounds")
    else:
        return None

    class _ReturnClamper(ast.NodeTransformer):
        def visit_Return(self, node: ast.Return) -> ast.Return:
            if node.value is None:
                return node
            wrapped = ast.Call(
                func=ast.Name(id="min", ctx=ast.Load()),
                args=[
                    ast.Constant(value=hi),
                    ast.Call(
                        func=ast.Name(id="max", ctx=ast.Load()),
                        args=[ast.Constant(value=lo), node.value],
                        keywords=[],
                    ),
                ],
                keywords=[],
            )
            return ast.Return(value=wrapped)

    _ReturnClamper().visit(fn_def)
    return _build_structural_mutant(program, fn_def, "clamp_bounds")


def crossover_evolve_blocks(parent_a: PolicyProgram, parent_b: PolicyProgram) -> PolicyProgram | None:
    """AST operator: combine evolve-block statements from *parent_a* and *parent_b*."""
    if parent_a.surface != parent_b.surface or parent_a.function_name != parent_b.function_name:
        return None
    fn_a = _parse_single_fn(parent_a.source_code)
    fn_b = _parse_single_fn(parent_b.source_code)
    if fn_a is None or fn_b is None:
        return None

    # Take leading guard/if statements from parent_b (up to 2) and prepend to parent_a's body
    b_guards = [stmt for stmt in fn_b.body if isinstance(stmt, ast.If)][:2]
    if b_guards:
        new_body = list(b_guards) + list(fn_a.body)
    else:
        # Fallback: take first half of parent_a and second half of parent_b
        mid_a = max(1, len(fn_a.body) // 2)
        mid_b = max(0, len(fn_b.body) // 2)
        new_body = list(fn_a.body[:mid_a]) + list(fn_b.body[mid_b:])
    if not new_body:
        return None
    fn_a.body = new_body
    gen = max(parent_a.generation, parent_b.generation) + 1
    return _build_structural_mutant(
        parent_a,
        fn_a,
        "crossover_evolve_blocks",
        secondary_parent_id=parent_b.program_id,
        generation_override=gen,
    )


class PolicyMutator:
    """Generator, deterministic mutator, and sandboxed compiler for policy programs."""

    def default_baselines(self) -> dict[PolicySurface, PolicyProgram]:
        """Return executable baseline programs for all four policy surfaces."""
        baseline_params: dict[PolicySurface, dict[str, float | int | str]] = {
            PolicySurface.WATCH_BACKOFF: {
                "base_seconds": 15.0,
                "backoff_multiplier": 1.6,
                "max_seconds": 300.0,
                "stall_divisor": 10.0,
                "compaction_bonus": 10.0,
            },
            PolicySurface.GEAR_HYSTERESIS: {
                "high_utilization": 0.80,
                "low_utilization": 0.45,
                "stall_threshold": 180.0,
                "retry_threshold": 2,
            },
            PolicySurface.RETRY_ESCALATION: {
                "max_retries": 3,
                "stall_limit": 240.0,
                "utilization_limit": 0.90,
                "compaction_limit": 3,
            },
            PolicySurface.BUDGET_PACING: {
                "floor_reserve": 0.10,
                "ceiling_reserve": 0.55,
                "utilization_slope": 0.35,
                "compaction_penalty": 0.03,
                "retry_penalty": 0.04,
            },
        }
        result: dict[PolicySurface, PolicyProgram] = {}
        for surface, params in baseline_params.items():
            fn_name = _SURFACE_FUNCTIONS[surface]
            source = _SURFACE_RENDERERS[surface](params)
            ok, reason, node_count = validate_policy_ast(source, fn_name)
            if not ok:
                raise ValueError(f"Baseline AST invalid for {surface.value}: {reason}")
            program_id = _deterministic_program_id(surface, source, None, "baseline")
            result[surface] = PolicyProgram(
                program_id=program_id,
                surface=surface,
                function_name=fn_name,
                source_code=source,
                params=dict(params),
                ast_node_count=node_count,
                parent_id=None,
                mutation_op="baseline",
                generation=0,
                secondary_parent_id=None,
                evolve_block_hash=compute_evolve_block_hash(source),
            )
        return result

    def crossover_evolve_blocks(
        self,
        parent_a: PolicyProgram,
        parent_b: PolicyProgram,
    ) -> PolicyProgram | None:
        """Combine evolve-block AST statements from *parent_a* and *parent_b*."""
        return crossover_evolve_blocks(parent_a, parent_b)

    def mutate(
        self,
        program: PolicyProgram,
        *,
        seed: int,
        step: int,
        bottlenecks: Iterable[str] | None = None,
        partner: PolicyProgram | None = None,
    ) -> list[PolicyProgram]:
        """Generate deterministic, AST-validated parameter, structural, and crossover mutants."""
        rng = random.Random(f"{seed}:{step}:{program.program_id}")
        surface = program.surface
        renderer = _SURFACE_RENDERERS[surface]
        fn_name = program.function_name
        mutants: list[PolicyProgram] = []

        def _build(new_params: dict[str, float | int | str], op_label: str) -> None:
            source = renderer(new_params)
            ok, reason, node_count = validate_policy_ast(source, fn_name)
            if not ok:
                return
            pid = _deterministic_program_id(surface, source, program.program_id, op_label)
            if pid == program.program_id:
                return
            mutants.append(
                PolicyProgram(
                    program_id=pid,
                    surface=surface,
                    function_name=fn_name,
                    source_code=source,
                    params=new_params,
                    ast_node_count=node_count,
                    parent_id=program.program_id,
                    mutation_op=op_label,
                    generation=program.generation + 1,
                    secondary_parent_id=None,
                    evolve_block_hash=compute_evolve_block_hash(source),
                )
            )

        if surface == PolicySurface.WATCH_BACKOFF:
            p1 = dict(program.params)
            p1["backoff_multiplier"] = round(max(1.1, min(3.0, float(p1["backoff_multiplier"]) + rng.choice([-0.2, 0.2]))), 2)
            _build(p1, "tweak_backoff_multiplier")

            p2 = dict(program.params)
            p2["base_seconds"] = round(max(5.0, min(60.0, float(p2["base_seconds"]) + rng.choice([-5.0, 5.0]))), 2)
            p2["stall_divisor"] = round(max(4.0, min(30.0, float(p2["stall_divisor"]) + rng.choice([-2.0, 2.0]))), 2)
            _build(p2, "tweak_base_and_stall_divisor")

            p3 = dict(program.params)
            p3["max_seconds"] = round(max(120.0, min(600.0, float(p3["max_seconds"]) + rng.choice([-60.0, 60.0]))), 2)
            _build(p3, "tweak_max_seconds")

        elif surface == PolicySurface.GEAR_HYSTERESIS:
            p1 = dict(program.params)
            p1["high_utilization"] = round(max(0.55, min(0.95, float(p1["high_utilization"]) + rng.choice([-0.05, 0.05]))), 3)
            _build(p1, "tweak_high_utilization")

            p2 = dict(program.params)
            p2["low_utilization"] = round(max(0.20, min(0.65, float(p2["low_utilization"]) + rng.choice([-0.05, 0.05]))), 3)
            _build(p2, "tweak_low_utilization")

            p3 = dict(program.params)
            p3["stall_threshold"] = round(max(60.0, min(360.0, float(p3["stall_threshold"]) + rng.choice([-30.0, 30.0]))), 2)
            p3["retry_threshold"] = max(1, min(5, int(p3["retry_threshold"]) + rng.choice([-1, 1])))
            _build(p3, "tweak_escalation_thresholds")

        elif surface == PolicySurface.RETRY_ESCALATION:
            p1 = dict(program.params)
            p1["max_retries"] = max(1, min(6, int(p1["max_retries"]) + rng.choice([-1, 1])))
            _build(p1, "tweak_max_retries")

            p2 = dict(program.params)
            p2["stall_limit"] = round(max(90.0, min(420.0, float(p2["stall_limit"]) + rng.choice([-30.0, 30.0]))), 2)
            _build(p2, "tweak_stall_limit")

            p3 = dict(program.params)
            p3["utilization_limit"] = round(max(0.65, min(0.98, float(p3["utilization_limit"]) + rng.choice([-0.05, 0.05]))), 3)
            p3["compaction_limit"] = max(1, min(6, int(p3["compaction_limit"]) + rng.choice([-1, 1])))
            _build(p3, "tweak_util_and_compaction_limits")

        elif surface == PolicySurface.BUDGET_PACING:
            p1 = dict(program.params)
            p1["utilization_slope"] = round(max(0.10, min(0.80, float(p1["utilization_slope"]) + rng.choice([-0.05, 0.05]))), 3)
            _build(p1, "tweak_utilization_slope")

            p2 = dict(program.params)
            p2["floor_reserve"] = round(max(0.05, min(0.30, float(p2["floor_reserve"]) + rng.choice([-0.02, 0.02]))), 3)
            _build(p2, "tweak_floor_reserve")

            p3 = dict(program.params)
            p3["compaction_penalty"] = round(max(0.0, min(0.10, float(p3["compaction_penalty"]) + rng.choice([-0.01, 0.01]))), 3)
            p3["retry_penalty"] = round(max(0.0, min(0.12, float(p3["retry_penalty"]) + rng.choice([-0.01, 0.01]))), 3)
            _build(p3, "tweak_penalties")

        # Structural AST mutations (bottleneck-guided when bottlenecks are supplied)
        bn_set = {str(b).strip().upper() for b in (bottlenecks or ()) if str(b).strip()}
        structural_ops: list[Callable[[PolicyProgram, random.Random], PolicyProgram | None]] = []
        if bn_set:
            if "STEP_BUDGET_SPIKE" in bn_set:
                structural_ops.extend([clamp_bounds, insert_guard_branch])
            if "GEAR_MISMATCH" in bn_set:
                structural_ops.extend([dual_window_hysteresis, insert_guard_branch])
            if "WATCH_STALL" in bn_set:
                structural_ops.extend([adaptive_backoff_curve, insert_guard_branch])
            if "WASTED_RETRY" in bn_set:
                structural_ops.extend([insert_guard_branch, clamp_bounds])
            if not structural_ops:
                structural_ops.extend([insert_guard_branch, adaptive_backoff_curve])
        else:
            structural_ops.extend(
                [insert_guard_branch, dual_window_hysteresis, adaptive_backoff_curve, clamp_bounds]
            )

        seen_ops: set[Callable[[PolicyProgram, random.Random], PolicyProgram | None]] = set()
        for op_fn in structural_ops:
            if op_fn in seen_ops:
                continue
            seen_ops.add(op_fn)
            mutant = op_fn(program, rng)
            if mutant is not None:
                mutants.append(mutant)

        if partner is not None and partner.surface == surface:
            crossed = crossover_evolve_blocks(program, partner)
            if crossed is not None:
                mutants.append(crossed)

        return mutants

    def compile_sandboxed(self, program: PolicyProgram) -> Callable[..., Any]:
        """Validate AST and compile *program* in an isolated, pure namespace."""
        ok, reason, _ = validate_policy_ast(program.source_code, program.function_name)
        if not ok:
            raise ValueError(f"Policy AST validation failed for {program.program_id}: {reason}")
        compiled = compile(program.source_code, f"<policy:{program.program_id}>", "exec")
        namespace: dict[str, Any] = {"__builtins__": dict(_SAFE_BUILTINS)}
        exec(compiled, namespace, namespace)  # noqa: S102
        fn = namespace.get(program.function_name)
        if not callable(fn):
            raise ValueError(f"Compiled policy missing callable {program.function_name}")
        return fn


def _extract_field(trace: Any, name: str, default: Any) -> Any:
    if isinstance(trace, Mapping):
        return trace.get(name, default)
    return getattr(trace, name, default)


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def replay_policy_on_trace(program: PolicyProgram, trace: Any) -> tuple[float, float, bool]:
    """Deterministically replay *program* over a duck-typed trace record.

    Returns ``(quality_score, cost_score, safety_ok)`` with scores in ``[0.0, 1.0]``.
    """
    fn = PolicyMutator().compile_sandboxed(program)

    stall_seconds = float(_extract_field(trace, "stall_seconds", 0.0) or 0.0)
    retry_count = int(_extract_field(trace, "retry_count", 0) or 0)
    budget_utilization = float(_extract_field(trace, "budget_utilization", 0.5) or 0.0)
    compactions = int(_extract_field(trace, "compactions", 0) or 0)
    ci_failed = bool(_extract_field(trace, "ci_failed", False))
    steps = int(_extract_field(trace, "steps", 10) or 0)
    pr_merged = bool(_extract_field(trace, "pr_merged", False))

    surface = program.surface

    if surface == PolicySurface.WATCH_BACKOFF:
        backoff = float(fn(stall_seconds, retry_count, compactions))
        safety_ok = 1.0 <= backoff <= 600.0
        target = min(300.0, 15.0 + stall_seconds * 0.5 + retry_count * 25.0 + compactions * 10.0)
        error_norm = abs(backoff - target) / 300.0
        quality = _clamp01(1.0 - error_norm + (0.05 if pr_merged else 0.0))
        cost = _clamp01(backoff / 600.0 + (0.05 if ci_failed else 0.0))
        return (round(quality, 4), round(cost, 4), safety_ok)

    if surface == PolicySurface.GEAR_HYSTERESIS:
        tier = str(fn(budget_utilization, stall_seconds, retry_count, ci_failed))
        safety_ok = tier in {"low", "medium", "high"}
        needs_high = ci_failed or retry_count >= 2 or stall_seconds >= 180.0
        if needs_high:
            quality = 0.90 if tier == "high" else (0.55 if tier == "medium" else 0.25)
        elif budget_utilization >= 0.80:
            quality = 0.90 if tier == "low" else (0.65 if tier == "medium" else 0.40)
        else:
            quality = 0.85 if tier in {"low", "medium"} else 0.65
        cost_map = {"low": 0.25, "medium": 0.55, "high": 0.90}
        cost = _clamp01(cost_map.get(tier, 1.0))
        return (round(_clamp01(quality + (0.05 if pr_merged else 0.0)), 4), round(cost, 4), safety_ok)

    if surface == PolicySurface.RETRY_ESCALATION:
        decision = str(fn(retry_count, stall_seconds, budget_utilization, ci_failed, compactions))
        safety_ok = decision in {"retry", "escalate"}
        should_escalate = retry_count >= 3 or (ci_failed and stall_seconds >= 200.0) or (budget_utilization >= 0.90 and compactions >= 3)
        if should_escalate:
            quality = 0.90 if decision == "escalate" else 0.30
            cost = 0.55 if decision == "escalate" else 0.90
        else:
            quality = 0.85 if decision == "retry" else 0.50
            cost = 0.35 if decision == "retry" else 0.60
        return (round(_clamp01(quality), 4), round(_clamp01(cost), 4), safety_ok)

    if surface == PolicySurface.BUDGET_PACING:
        reserve = float(fn(budget_utilization, steps, compactions, retry_count))
        safety_ok = 0.0 <= reserve <= 1.0
        target_reserve = _clamp01(0.10 + budget_utilization * 0.35 + compactions * 0.03 + retry_count * 0.04)
        error = abs(reserve - target_reserve)
        quality = _clamp01(1.0 - error * 2.0 + (0.05 if pr_merged else 0.0))
        cost = _clamp01(reserve)
        return (round(quality, 4), round(cost, 4), safety_ok)

    return (0.0, 1.0, False)
