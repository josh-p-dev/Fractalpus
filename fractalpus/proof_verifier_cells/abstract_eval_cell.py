"""Interval abstract interpreter and safety obligation checks.

Extracted from ``fractalpus.proof_verifier`` (SING-38B strangler-fig decomposition).
Zero external dependencies; ``python -I`` compatible.
"""

from __future__ import annotations

import ast
import math
from collections.abc import Mapping
from typing import Any

from fractalpus.invention_synthesizer import (
    MAX_EVAL_STEPS,
    ASTNode,
)
from fractalpus.proof_verifier_cells.schema_parse_cell import (
    AbstractEvalReport,
    CounterexampleWitness,
    Interval,
    ProofObligationResult,
)
from fractalpus.rsi.policy_mutator import (
    PolicyProgram,
    extract_evolve_block,
    validate_policy_ast,
)
from fractalpus.strangler_cells.verifier_and_ci_helpers import (
    _count_ast_steps,
    _sample_point,
)


def _abstract_eval_ast(
    node: ASTNode,
    domains: Mapping[str, Interval],
    zero_div_witnesses: list[CounterexampleWitness],
) -> Interval:
    op = node.op
    if op == "CONST":
        val = float(int(node.args[0]))
        return Interval(val, val)
    if op == "VAR":
        name = str(node.args[0])
        if name not in domains:
            return Interval(float("-inf"), float("inf"))
        return domains[name]
    if op == "NOT":
        _abstract_eval_ast(node.args[0], domains, zero_div_witnesses)
        return Interval(0.0, 1.0)
    if op in ("EQ", "NE", "LT", "LE", "GT", "GE", "AND", "OR"):
        _abstract_eval_ast(node.args[0], domains, zero_div_witnesses)
        _abstract_eval_ast(node.args[1], domains, zero_div_witnesses)
        return Interval(0.0, 1.0)
    if op == "ADD":
        return _abstract_eval_ast(node.args[0], domains, zero_div_witnesses).add(
            _abstract_eval_ast(node.args[1], domains, zero_div_witnesses)
        )
    if op == "SUB":
        return _abstract_eval_ast(node.args[0], domains, zero_div_witnesses).sub(
            _abstract_eval_ast(node.args[1], domains, zero_div_witnesses)
        )
    if op == "MUL":
        return _abstract_eval_ast(node.args[0], domains, zero_div_witnesses).mul(
            _abstract_eval_ast(node.args[1], domains, zero_div_witnesses)
        )
    if op == "MOD":
        lhs = _abstract_eval_ast(node.args[0], domains, zero_div_witnesses)
        rhs = _abstract_eval_ast(node.args[1], domains, zero_div_witnesses)
        if rhs.overlaps_zero():
            sample_inputs = {k: _sample_point(v) for k, v in domains.items()}
            zero_div_witnesses.append(
                CounterexampleWitness(
                    kind="modulo_by_zero",
                    inputs=sample_inputs,
                    detail=f"MOD divisor interval {rhs.to_dict()} overlaps zero",
                    expected="divisor != 0",
                    observed=rhs.to_dict(),
                )
            )
        return lhs.mod(rhs)
    if op == "IF":
        _abstract_eval_ast(node.args[0], domains, zero_div_witnesses)
        t_iv = _abstract_eval_ast(node.args[1], domains, zero_div_witnesses)
        e_iv = _abstract_eval_ast(node.args[2], domains, zero_div_witnesses)
        return t_iv.join(e_iv)
    return Interval(float("-inf"), float("inf"))


def verify_ast_node_safety(
    node: ASTNode,
    input_domains: Mapping[str, Interval],
    *,
    max_steps: int = MAX_EVAL_STEPS,
) -> AbstractEvalReport:
    """Verify bounded steps, zero div/mod-by-zero, and bounded output on an ASTNode."""
    worst_steps = _count_ast_steps(node)
    obligations: list[ProofObligationResult] = []
    witnesses: list[CounterexampleWitness] = []

    steps_ok = worst_steps <= max_steps
    if not steps_ok:
        w = CounterexampleWitness(
            kind="step_bound_exceeded",
            inputs={},
            detail=f"worst_case_steps={worst_steps} exceeds max_steps={max_steps}",
            expected=f"<= {max_steps}",
            observed=worst_steps,
        )
        witnesses.append(w)
        obligations.append(
            ProofObligationResult("bounded_steps", False, w.detail, witness=w)
        )
    else:
        obligations.append(
            ProofObligationResult(
                "bounded_steps",
                True,
                f"worst_case_steps={worst_steps} <= max_steps={max_steps}",
            )
        )

    div_witnesses: list[CounterexampleWitness] = []
    out_iv = _abstract_eval_ast(node, input_domains, div_witnesses)
    if div_witnesses:
        witnesses.extend(div_witnesses)
        obligations.append(
            ProofObligationResult(
                "zero_div_mod_by_zero",
                False,
                div_witnesses[0].detail,
                witness=div_witnesses[0],
            )
        )
    else:
        obligations.append(
            ProofObligationResult(
                "zero_div_mod_by_zero",
                True,
                "No division or modulo by zero reachable on input_domains",
            )
        )

    bounded_ok = (
        not out_iv.is_bottom()
        and math.isfinite(out_iv.lo)
        and math.isfinite(out_iv.hi)
    )
    if not bounded_ok:
        w = CounterexampleWitness(
            kind="unbounded_output",
            inputs={k: _sample_point(v) for k, v in input_domains.items()},
            detail=f"Output interval {out_iv.to_dict()} is unbounded or empty",
            expected="finite [lo, hi]",
            observed=out_iv.to_dict(),
        )
        witnesses.append(w)
        obligations.append(
            ProofObligationResult("bounded_output", False, w.detail, witness=w)
        )
    else:
        obligations.append(
            ProofObligationResult(
                "bounded_output",
                True,
                f"Output interval [{out_iv.lo}, {out_iv.hi}] is finite",
            )
        )

    proved = all(o.proved for o in obligations)
    return AbstractEvalReport(
        proved=proved,
        worst_case_steps=worst_steps,
        output_interval=out_iv,
        obligations=tuple(obligations),
        witnesses=tuple(witnesses),
    )


def _eval_py_expr_interval(
    expr: ast.AST,
    env: Mapping[str, Interval],
    div_witnesses: list[CounterexampleWitness],
) -> Interval:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, (int, float)) and not isinstance(expr.value, bool):
        v = float(expr.value)
        return Interval(v, v)
    if isinstance(expr, ast.Name):
        return env.get(expr.id, Interval(float("-inf"), float("inf")))
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.USub):
        iv = _eval_py_expr_interval(expr.operand, env, div_witnesses)
        return Interval(-iv.hi, -iv.lo) if not iv.is_bottom() else Interval.bottom()
    if isinstance(expr, ast.BinOp):
        lhs = _eval_py_expr_interval(expr.left, env, div_witnesses)
        rhs = _eval_py_expr_interval(expr.right, env, div_witnesses)
        if isinstance(expr.op, ast.Add):
            return lhs.add(rhs)
        if isinstance(expr.op, ast.Sub):
            return lhs.sub(rhs)
        if isinstance(expr.op, ast.Mult):
            return lhs.mul(rhs)
        if isinstance(expr.op, (ast.Div, ast.FloorDiv, ast.Mod)):
            if rhs.overlaps_zero():
                div_witnesses.append(
                    CounterexampleWitness(
                        kind="div_mod_by_zero",
                        inputs={k: _sample_point(v) for k, v in env.items()},
                        detail=f"Divisor interval {rhs.to_dict()} overlaps zero",
                        expected="divisor != 0",
                        observed=rhs.to_dict(),
                    )
                )
                return Interval(float("-inf"), float("inf"))
            if isinstance(expr.op, ast.Mod):
                return lhs.mod(rhs)
            inv_candidates = (1.0 / rhs.lo, 1.0 / rhs.hi)
            inv = Interval(min(inv_candidates), max(inv_candidates))
            return lhs.mul(inv)
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
        args_iv = [_eval_py_expr_interval(a, env, div_witnesses) for a in expr.args]
        if expr.func.id == "min" and args_iv:
            return Interval(min(a.lo for a in args_iv), min(a.hi for a in args_iv))
        if expr.func.id == "max" and args_iv:
            return Interval(max(a.lo for a in args_iv), max(a.hi for a in args_iv))
    if isinstance(expr, ast.IfExp):
        t_iv = _eval_py_expr_interval(expr.body, env, div_witnesses)
        e_iv = _eval_py_expr_interval(expr.orelse, env, div_witnesses)
        return t_iv.join(e_iv)
    return Interval(float("-inf"), float("inf"))


def _compile_policy_callable(program: PolicyProgram) -> Any:
    namespace: dict[str, Any] = {"min": min, "max": max, "abs": abs, "int": int, "float": float}
    exec(compile(program.source_code, "<policy>", "exec"), {"__builtins__": {}}, namespace)  # noqa: S102
    return namespace[program.function_name]


def verify_policy_safety(
    program: PolicyProgram,
    *,
    input_domains: Mapping[str, Interval] | None = None,
    bounds: tuple[float, float] | None = None,
    monotonic_var: str | None = None,
    max_steps: int = 250,
) -> AbstractEvalReport:
    """Verify termination, zero div/mod-by-zero, output bounds, and monotonicity for a PolicyProgram."""
    obligations: list[ProofObligationResult] = []
    witnesses: list[CounterexampleWitness] = []
    domains = dict(input_domains or {})

    try:
        _ = extract_evolve_block(program.source_code)
    except Exception as exc:  # noqa: BLE001
        w = CounterexampleWitness("invalid_evolve_block", {}, str(exc))
        return AbstractEvalReport(
            proved=False,
            worst_case_steps=0,
            output_interval=None,
            obligations=(ProofObligationResult("evolve_block_valid", False, str(exc), w),),
            witnesses=(w,),
        )

    ok_ast, reason_ast, node_count = validate_policy_ast(program.source_code, program.function_name)
    if not ok_ast or node_count > max_steps:
        detail = reason_ast if not ok_ast else f"ast_node_count={node_count} > max_steps={max_steps}"
        w = CounterexampleWitness("ast_termination_bound", {}, detail, expected=f"<= {max_steps}", observed=node_count)
        witnesses.append(w)
        obligations.append(ProofObligationResult("bounded_steps", False, detail, w))
        return AbstractEvalReport(False, node_count, None, tuple(obligations), tuple(witnesses))

    obligations.append(
        ProofObligationResult("bounded_steps", True, f"Pure loop-free AST with {node_count} <= {max_steps} nodes")
    )

    tree = ast.parse(program.source_code)
    fn_def = next(n for n in tree.body if isinstance(n, ast.FunctionDef))
    arg_names = [a.arg for a in fn_def.args.args]
    for name in arg_names:
        if name not in domains:
            domains[name] = Interval(0.0, 10.0)

    env = dict(domains)
    div_witnesses: list[CounterexampleWitness] = []
    out_iv: Interval | None = None
    for stmt in fn_def.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            env[stmt.targets[0].id] = _eval_py_expr_interval(stmt.value, env, div_witnesses)
        elif isinstance(stmt, ast.Return) and stmt.value is not None:
            ret_iv = _eval_py_expr_interval(stmt.value, env, div_witnesses)
            out_iv = ret_iv if out_iv is None else out_iv.join(ret_iv)

    if div_witnesses:
        witnesses.extend(div_witnesses)
        obligations.append(
            ProofObligationResult("zero_div_mod_by_zero", False, div_witnesses[0].detail, div_witnesses[0])
        )
    else:
        obligations.append(
            ProofObligationResult("zero_div_mod_by_zero", True, "No div/mod by zero reachable")
        )

    if bounds is not None and out_iv is not None:
        lo_b, hi_b = bounds
        in_bounds = (not out_iv.is_bottom()) and out_iv.lo >= lo_b - 1e-9 and out_iv.hi <= hi_b + 1e-9
        if not in_bounds:
            w = CounterexampleWitness(
                kind="bounds_violation",
                inputs={k: _sample_point(v) for k, v in domains.items()},
                detail=f"Output interval {out_iv.to_dict()} exceeds bounds [{lo_b}, {hi_b}]",
                expected=[lo_b, hi_b],
                observed=out_iv.to_dict(),
            )
            witnesses.append(w)
            obligations.append(ProofObligationResult("output_bounds", False, w.detail, w))
        else:
            obligations.append(
                ProofObligationResult("output_bounds", True, f"Output [{out_iv.lo}, {out_iv.hi}] within [{lo_b}, {hi_b}]")
            )

    if monotonic_var is not None and monotonic_var in domains:
        fn = _compile_policy_callable(program)
        m_iv = domains[monotonic_var]
        base_kwargs = {k: _sample_point(v) for k, v in domains.items()}
        steps = 10
        grid = [m_iv.lo + (m_iv.hi - m_iv.lo) * i / steps for i in range(steps + 1)]
        mono_ok = True
        prev_val: float | None = None
        prev_x: float | None = None
        for x in grid:
            kw = dict(base_kwargs)
            kw[monotonic_var] = x
            y = float(fn(**kw))
            if prev_val is not None and y < prev_val - 1e-9:
                mono_ok = False
                w = CounterexampleWitness(
                    kind="monotonicity_violation",
                    inputs={monotonic_var: (prev_x, x), **base_kwargs},
                    detail=f"Non-monotonic in {monotonic_var}: f({prev_x})={prev_val} > f({x})={y}",
                    expected=f">= {prev_val}",
                    observed=y,
                )
                witnesses.append(w)
                obligations.append(ProofObligationResult("monotonicity", False, w.detail, w))
                break
            prev_val = y
            prev_x = x
        if mono_ok:
            obligations.append(
                ProofObligationResult("monotonicity", True, f"Non-decreasing in {monotonic_var} over [{m_iv.lo}, {m_iv.hi}]")
            )

    return AbstractEvalReport(
        proved=all(o.proved for o in obligations),
        worst_case_steps=node_count,
        output_interval=out_iv,
        obligations=tuple(obligations),
        witnesses=tuple(witnesses),
    )
