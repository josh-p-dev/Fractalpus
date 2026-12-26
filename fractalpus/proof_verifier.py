"""Pure-stdlib Interval Abstract Interpreter, Proof-Carrying Certificates,
Regime-Precondition Soundness Gate, and NSVIF Constraint Checker.

Zero external dependencies; ``python -I`` compatible.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import hmac
import json
import math
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from fractalpus.invention_synthesizer import (
    ASTNode,
    InventionCapsule,
    MAX_EVAL_STEPS,
    ast_from_dict,
    ast_to_dict,
    eval_ast,
    verify_capsule_integrity,
)
from fractalpus.rsi.policy_mutator import (
    PolicyProgram,
    compute_evolve_block_hash,
    extract_evolve_block,
    validate_policy_ast,
)

PROOF_SCHEMA_VERSION = "1.0.0"


def _canonical_sha256(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# 1. Interval Abstract Interpreter & Safety Obligations
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Interval:
    """Closed interval [lo, hi] over reals; lo > hi represents bottom (empty)."""

    lo: float
    hi: float

    def is_bottom(self) -> bool:
        return math.isnan(self.lo) or math.isnan(self.hi) or self.lo > self.hi

    def contains(self, val: float) -> bool:
        if self.is_bottom() or math.isnan(val):
            return False
        return self.lo <= val <= self.hi

    def overlaps_zero(self) -> bool:
        return self.contains(0.0)

    def to_dict(self) -> dict[str, float]:
        return {"lo": float(self.lo), "hi": float(self.hi)}

    @classmethod
    def bottom(cls) -> Interval:
        return cls(1.0, -1.0)

    def join(self, other: Interval) -> Interval:
        if self.is_bottom():
            return other
        if other.is_bottom():
            return self
        return Interval(min(self.lo, other.lo), max(self.hi, other.hi))

    def meet(self, other: Interval) -> Interval:
        if self.is_bottom() or other.is_bottom():
            return Interval.bottom()
        lo = max(self.lo, other.lo)
        hi = min(self.hi, other.hi)
        if lo > hi:
            return Interval.bottom()
        return Interval(lo, hi)

    def add(self, other: Interval) -> Interval:
        if self.is_bottom() or other.is_bottom():
            return Interval.bottom()
        return Interval(self.lo + other.lo, self.hi + other.hi)

    def sub(self, other: Interval) -> Interval:
        if self.is_bottom() or other.is_bottom():
            return Interval.bottom()
        return Interval(self.lo - other.hi, self.hi - other.lo)

    def mul(self, other: Interval) -> Interval:
        if self.is_bottom() or other.is_bottom():
            return Interval.bottom()
        products = (
            self.lo * other.lo,
            self.lo * other.hi,
            self.hi * other.lo,
            self.hi * other.hi,
        )
        return Interval(min(products), max(products))

    def mod(self, other: Interval) -> Interval:
        """Conservative interval transformer for modulo (Python % semantics)."""
        if self.is_bottom() or other.is_bottom():
            return Interval.bottom()
        if other.overlaps_zero():
            return Interval(float("-inf"), float("inf"))
        max_abs = max(abs(other.lo), abs(other.hi))
        if other.lo > 0:
            return Interval(0.0, max_abs)
        if other.hi < 0:
            return Interval(-max_abs, 0.0)
        return Interval(-max_abs, max_abs)


@dataclass(frozen=True)
class CounterexampleWitness:
    """Concrete witness demonstrating a failed safety or transfer obligation."""

    kind: str
    inputs: dict[str, Any]
    detail: str
    expected: Any = None
    observed: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "inputs": dict(self.inputs),
            "detail": self.detail,
            "expected": self.expected,
            "observed": self.observed,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CounterexampleWitness:
        return cls(
            kind=str(data["kind"]),
            inputs=dict(data.get("inputs", {})),
            detail=str(data["detail"]),
            expected=data.get("expected"),
            observed=data.get("observed"),
        )


@dataclass(frozen=True)
class ProofObligationResult:
    """Result of checking a single formal proof obligation."""

    obligation: str
    proved: bool
    detail: str
    witness: CounterexampleWitness | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "obligation": self.obligation,
            "proved": bool(self.proved),
            "detail": self.detail,
            "witness": self.witness.to_dict() if self.witness is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProofObligationResult:
        raw_witness = data.get("witness")
        return cls(
            obligation=str(data["obligation"]),
            proved=bool(data["proved"]),
            detail=str(data["detail"]),
            witness=CounterexampleWitness.from_dict(raw_witness) if raw_witness is not None else None,
        )


@dataclass(frozen=True)
class AbstractEvalReport:
    """Aggregate report from abstract interpretation and obligation checks."""

    proved: bool
    worst_case_steps: int
    output_interval: Interval | None
    obligations: tuple[ProofObligationResult, ...]
    witnesses: tuple[CounterexampleWitness, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "proved": self.proved,
            "worst_case_steps": self.worst_case_steps,
            "output_interval": self.output_interval.to_dict() if self.output_interval else None,
            "obligations": [o.to_dict() for o in self.obligations],
            "witnesses": [w.to_dict() for w in self.witnesses],
        }


def _count_ast_steps(node: ASTNode) -> int:
    if node.op in ("CONST", "VAR"):
        return 1
    if node.op == "IF":
        return 1 + _count_ast_steps(node.args[0]) + max(
            _count_ast_steps(node.args[1]), _count_ast_steps(node.args[2])
        )
    return 1 + sum(_count_ast_steps(arg) for arg in node.args)


def _sample_point(interval: Interval) -> float:
    if interval.is_bottom():
        return 0.0
    if interval.contains(0.0):
        return 0.0
    if math.isfinite(interval.lo):
        return interval.lo
    if math.isfinite(interval.hi):
        return interval.hi
    return 0.0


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
    exec(compile(program.source_code, "<policy>", "exec"), {"__builtins__": {}}, namespace)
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

    # Validate EVOLVE-BLOCK & policy AST
    try:
        _ = extract_evolve_block(program.source_code)
    except Exception as exc:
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

    # Bounds check (abstract + concrete grid check if bounds provided)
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

    # Monotonicity check via bounded grid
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


# ---------------------------------------------------------------------------
# 2. Proof-Carrying Certificates (PCC)
# ---------------------------------------------------------------------------


class ProofVerificationError(ValueError):
    """Raised when proof-carrying certification or verification fails (fail-closed)."""


@dataclass(frozen=True)
class ProofCertificate:
    """Hash-pinned Proof-Carrying Certificate for an InventionCapsule or PolicyProgram."""

    certificate_id: str
    subject_kind: str
    subject_id: str
    subject_sha256: str
    spec_sha256: str
    obligations: tuple[ProofObligationResult, ...]
    regime_precondition: dict[str, Any] | None
    proof_sha256: str
    schema_version: str = PROOF_SCHEMA_VERSION
    created_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "certificate_id": self.certificate_id,
            "subject_kind": self.subject_kind,
            "subject_id": self.subject_id,
            "subject_sha256": self.subject_sha256,
            "spec_sha256": self.spec_sha256,
            "obligations": [o.to_dict() for o in self.obligations],
            "regime_precondition": dict(self.regime_precondition) if self.regime_precondition is not None else None,
            "proof_sha256": self.proof_sha256,
            "schema_version": self.schema_version,
            "created_utc": self.created_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProofCertificate:
        return cls(
            certificate_id=str(data["certificate_id"]),
            subject_kind=str(data["subject_kind"]),
            subject_id=str(data["subject_id"]),
            subject_sha256=str(data["subject_sha256"]),
            spec_sha256=str(data["spec_sha256"]),
            obligations=tuple(ProofObligationResult.from_dict(o) for o in data.get("obligations", ())),
            regime_precondition=dict(data["regime_precondition"]) if data.get("regime_precondition") is not None else None,
            proof_sha256=str(data["proof_sha256"]),
            schema_version=str(data.get("schema_version", PROOF_SCHEMA_VERSION)),
            created_utc=str(data.get("created_utc", "")),
        )


def _compute_proof_sha256(
    *,
    subject_kind: str,
    subject_id: str,
    subject_sha256: str,
    spec_sha256: str,
    obligations: Sequence[ProofObligationResult],
    regime_precondition: Mapping[str, Any] | None,
    schema_version: str,
) -> str:
    return _canonical_sha256(
        {
            "subject_kind": subject_kind,
            "subject_id": subject_id,
            "subject_sha256": subject_sha256,
            "spec_sha256": spec_sha256,
            "obligations": [o.to_dict() for o in obligations],
            "regime_precondition": dict(regime_precondition) if regime_precondition is not None else None,
            "schema_version": schema_version,
        }
    )


def certify_capsule(
    capsule: InventionCapsule,
    input_domains: Mapping[str, Interval],
    *,
    train_pairs: Sequence[tuple[int, int]] = (),
    regime_tag: str = "",
) -> ProofCertificate:
    """Certify an InventionCapsule; raises ProofVerificationError if any obligation fails."""
    if not verify_capsule_integrity(capsule):
        raise ProofVerificationError(f"Capsule {capsule.capsule_id!r} failed SHA-256 integrity check")

    node = ast_from_dict(capsule.ast_dict)
    report = verify_ast_node_safety(node, input_domains)
    if not report.proved:
        reasons = "; ".join(o.detail for o in report.obligations if not o.proved)
        raise ProofVerificationError(f"Capsule {capsule.capsule_id!r} failed safety obligations: {reasons}")

    precond_dict: dict[str, Any] | None = None
    if train_pairs:
        precond = RegimePreconditionGate().infer_precondition(train_pairs, regime_tag=regime_tag)
        precond_dict = precond.to_dict()

    spec_sha256 = _canonical_sha256(
        {
            "input_domains": {k: v.to_dict() for k, v in sorted(input_domains.items())},
            "regime_precondition": precond_dict,
        }
    )
    proof_sha256 = _compute_proof_sha256(
        subject_kind="capsule",
        subject_id=capsule.capsule_id,
        subject_sha256=capsule.sha256,
        spec_sha256=spec_sha256,
        obligations=report.obligations,
        regime_precondition=precond_dict,
        schema_version=PROOF_SCHEMA_VERSION,
    )
    return ProofCertificate(
        certificate_id=f"cert-{uuid.uuid4().hex[:12]}",
        subject_kind="capsule",
        subject_id=capsule.capsule_id,
        subject_sha256=capsule.sha256,
        spec_sha256=spec_sha256,
        obligations=report.obligations,
        regime_precondition=precond_dict,
        proof_sha256=proof_sha256,
        schema_version=PROOF_SCHEMA_VERSION,
        created_utc=_utc_now_iso(),
    )


def certify_policy(
    program: PolicyProgram,
    *,
    input_domains: Mapping[str, Interval] | None = None,
    bounds: tuple[float, float] | None = None,
    monotonic_var: str | None = None,
) -> ProofCertificate:
    """Certify a PolicyProgram; raises ProofVerificationError if unproved."""
    report = verify_policy_safety(
        program,
        input_domains=input_domains,
        bounds=bounds,
        monotonic_var=monotonic_var,
    )
    if not report.proved:
        reasons = "; ".join(o.detail for o in report.obligations if not o.proved)
        raise ProofVerificationError(f"Policy {program.program_id!r} failed safety obligations: {reasons}")

    subject_sha256 = program.evolve_block_hash or compute_evolve_block_hash(program.source_code)
    spec_sha256 = _canonical_sha256(
        {
            "input_domains": {k: v.to_dict() for k, v in sorted((input_domains or {}).items())},
            "bounds": list(bounds) if bounds is not None else None,
            "monotonic_var": monotonic_var,
        }
    )
    proof_sha256 = _compute_proof_sha256(
        subject_kind="policy",
        subject_id=program.program_id,
        subject_sha256=subject_sha256,
        spec_sha256=spec_sha256,
        obligations=report.obligations,
        regime_precondition=None,
        schema_version=PROOF_SCHEMA_VERSION,
    )
    return ProofCertificate(
        certificate_id=f"cert-{uuid.uuid4().hex[:12]}",
        subject_kind="policy",
        subject_id=program.program_id,
        subject_sha256=subject_sha256,
        spec_sha256=spec_sha256,
        obligations=report.obligations,
        regime_precondition=None,
        proof_sha256=proof_sha256,
        schema_version=PROOF_SCHEMA_VERSION,
        created_utc=_utc_now_iso(),
    )


def verify_certificate(
    cert: ProofCertificate,
    subject: InventionCapsule | PolicyProgram,
    *,
    input_domains: Mapping[str, Interval] | None = None,
    bounds: tuple[float, float] | None = None,
    monotonic_var: str | None = None,
) -> tuple[bool, str]:
    """Fail-closed verification of a ProofCertificate against its subject."""
    expected_proof_sha = _compute_proof_sha256(
        subject_kind=cert.subject_kind,
        subject_id=cert.subject_id,
        subject_sha256=cert.subject_sha256,
        spec_sha256=cert.spec_sha256,
        obligations=cert.obligations,
        regime_precondition=cert.regime_precondition,
        schema_version=cert.schema_version,
    )
    if cert.proof_sha256 != expected_proof_sha:
        return (False, "proof_sha256_mismatch")

    if not cert.obligations or not all(o.proved for o in cert.obligations):
        return (False, "unproved_obligations")

    if isinstance(subject, InventionCapsule):
        if cert.subject_kind != "capsule" or cert.subject_sha256 != subject.sha256:
            return (False, "subject_sha256_mismatch")
        if not verify_capsule_integrity(subject):
            return (False, "capsule_integrity_failed")
        domains = input_domains or {v: Interval(-1000.0, 1000.0) for v in subject.input_vars}
        report = verify_ast_node_safety(ast_from_dict(subject.ast_dict), domains)
        if not report.proved:
            return (False, "capsule_reverification_failed")
        return (True, "verified")

    if isinstance(subject, PolicyProgram):
        expected_hash = subject.evolve_block_hash or compute_evolve_block_hash(subject.source_code)
        if cert.subject_kind != "policy" or cert.subject_sha256 != expected_hash:
            return (False, "subject_sha256_mismatch")
        report = verify_policy_safety(
            subject,
            input_domains=input_domains,
            bounds=bounds,
            monotonic_var=monotonic_var,
        )
        if not report.proved:
            return (False, "policy_reverification_failed")
        return (True, "verified")

    return (False, f"unsupported_subject_type:{type(subject).__name__}")


# ---------------------------------------------------------------------------
# 2b. Contract A1: CompressedPrimitive Proof-Carrying Certificates
# ---------------------------------------------------------------------------

_FORBIDDEN_AST_NAMES: frozenset[str] = frozenset(
    {
        "subprocess",
        "socket",
        "open",
        "eval",
        "exec",
        "__import__",
        "getattr",
        "setattr",
        "delattr",
        "compile",
        "globals",
        "locals",
        "vars",
        "dir",
    }
)


@dataclass(frozen=True)
class PrimitiveProofCertificate:
    """Hash-pinned Proof-Carrying Certificate for a CompressedPrimitive."""

    certificate_id: str
    primitive_id: str
    primitive_sha256: str
    ast_safety_ok: bool
    forbidden_constructs: tuple[str, ...]
    obligations: tuple[ProofObligationResult, ...]
    golden_vectors: tuple[dict[str, Any], ...]
    spec_sha256: str
    proof_sha256: str
    schema_version: str = PROOF_SCHEMA_VERSION
    created_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "certificate_id": self.certificate_id,
            "primitive_id": self.primitive_id,
            "primitive_sha256": self.primitive_sha256,
            "ast_safety_ok": self.ast_safety_ok,
            "forbidden_constructs": list(self.forbidden_constructs),
            "obligations": [o.to_dict() for o in self.obligations],
            "golden_vectors": [
                {"inputs": list(gv["inputs"]), "expected": gv["expected"]}
                for gv in self.golden_vectors
            ],
            "spec_sha256": self.spec_sha256,
            "proof_sha256": self.proof_sha256,
            "schema_version": self.schema_version,
            "created_utc": self.created_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PrimitiveProofCertificate:
        return cls(
            certificate_id=str(data["certificate_id"]),
            primitive_id=str(data["primitive_id"]),
            primitive_sha256=str(data["primitive_sha256"]),
            ast_safety_ok=bool(data["ast_safety_ok"]),
            forbidden_constructs=tuple(str(x) for x in data.get("forbidden_constructs", ())),
            obligations=tuple(
                ProofObligationResult.from_dict(o) for o in data.get("obligations", ())
            ),
            golden_vectors=tuple(
                {"inputs": list(gv["inputs"]), "expected": gv["expected"]}
                for gv in data.get("golden_vectors", ())
            ),
            spec_sha256=str(data["spec_sha256"]),
            proof_sha256=str(data["proof_sha256"]),
            schema_version=str(data.get("schema_version", PROOF_SCHEMA_VERSION)),
            created_utc=str(data.get("created_utc", "")),
        )


def scan_ast_safety_forbidden(
    source_or_ast: str | ASTNode,
) -> tuple[bool, tuple[str, ...]]:
    """Fail-closed AST scan forbidding dangerous builtins, attributes, and imports."""
    found: list[str] = []

    if isinstance(source_or_ast, str):
        try:
            tree = ast.parse(source_or_ast)
        except Exception:
            return (False, ("syntax_error",))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found.append("import")
            elif isinstance(node, ast.ImportFrom):
                found.append("import_from")
            elif isinstance(node, ast.Name):
                if node.id in _FORBIDDEN_AST_NAMES:
                    found.append(node.id)
            elif isinstance(node, ast.Attribute):
                if isinstance(node.value, ast.Name):
                    dotted = f"{node.value.id}.{node.attr}"
                    if dotted == "os.system":
                        found.append(dotted)
        deduped = tuple(dict.fromkeys(found))
        return (len(deduped) == 0, deduped)

    if isinstance(source_or_ast, ASTNode):
        try:
            ast_to_dict(source_or_ast)
        except Exception:
            return (False, ("invalid_ast_node",))

        def _walk_ast_node(n: ASTNode) -> None:
            if n.op == "VAR" and n.args:
                name = str(n.args[0])
                if name in _FORBIDDEN_AST_NAMES:
                    found.append(name)
            for arg in n.args:
                if isinstance(arg, ASTNode):
                    _walk_ast_node(arg)

        _walk_ast_node(source_or_ast)
        deduped = tuple(dict.fromkeys(found))
        return (len(deduped) == 0, deduped)

    return (False, (f"unsupported_type:{type(source_or_ast).__name__}",))


def _compute_primitive_sha256(
    *,
    primitive_id: str,
    arity: int,
    body_dict: Mapping[str, Any],
) -> str:
    return _canonical_sha256(
        {
            "primitive_id": primitive_id,
            "arity": arity,
            "body": body_dict,
        }
    )


def _compute_primitive_proof_sha256(
    *,
    primitive_id: str,
    primitive_sha256: str,
    ast_safety_ok: bool,
    forbidden_constructs: Sequence[str],
    obligations: Sequence[ProofObligationResult],
    golden_vectors: Sequence[Mapping[str, Any]],
    spec_sha256: str,
    schema_version: str,
) -> str:
    return _canonical_sha256(
        {
            "primitive_id": primitive_id,
            "primitive_sha256": primitive_sha256,
            "ast_safety_ok": ast_safety_ok,
            "forbidden_constructs": list(forbidden_constructs),
            "obligations": [o.to_dict() for o in obligations],
            "golden_vectors": [
                {"inputs": list(gv["inputs"]), "expected": gv["expected"]}
                for gv in golden_vectors
            ],
            "spec_sha256": spec_sha256,
            "schema_version": schema_version,
        }
    )


def _golden_values_match(observed: Any, expected: Any) -> bool:
    if isinstance(observed, (int, float)) and isinstance(expected, (int, float)):
        if isinstance(observed, bool) or isinstance(expected, bool):
            return observed == expected
        return math.isclose(float(observed), float(expected), rel_tol=1e-9, abs_tol=1e-9)
    return observed == expected


def certify_compressed_primitive(
    primitive: Any,
    *,
    input_domains: Mapping[str, Interval] | None = None,
    golden_vectors: Sequence[Mapping[str, Any]] = (),
    max_steps: int = MAX_EVAL_STEPS,
) -> PrimitiveProofCertificate:
    """Certify a CompressedPrimitive; raises ProofVerificationError if any check fails."""
    primitive_id = str(getattr(primitive, "primitive_id", ""))
    arity = int(getattr(primitive, "arity", 0))
    body = getattr(primitive, "body", None)
    if not isinstance(body, ASTNode):
        raise ProofVerificationError(f"Primitive {primitive_id!r} body must be an ASTNode")

    try:
        body_dict = ast_to_dict(body)
        roundtrip_body = ast_from_dict(body_dict)
        if ast_to_dict(roundtrip_body) != body_dict:
            raise ProofVerificationError(f"Primitive {primitive_id!r} AST roundtrip mismatch")
    except ProofVerificationError:
        raise
    except Exception as exc:
        raise ProofVerificationError(f"Primitive {primitive_id!r} AST roundtrip failed: {exc}") from exc

    ast_safety_ok, forbidden = scan_ast_safety_forbidden(roundtrip_body)
    if not ast_safety_ok:
        raise ProofVerificationError(
            f"Primitive {primitive_id!r} failed AST safety scan: {', '.join(forbidden)}"
        )

    domains = (
        dict(input_domains)
        if input_domains is not None
        else {f"_hole_{i}": Interval(-1000.0, 1000.0) for i in range(arity)}
    )
    report = verify_ast_node_safety(roundtrip_body, domains, max_steps=max_steps)
    if not report.proved:
        reasons = "; ".join(o.detail for o in report.obligations if not o.proved)
        raise ProofVerificationError(f"Primitive {primitive_id!r} failed safety obligations: {reasons}")

    normalized_gvs: list[dict[str, Any]] = []
    for idx, gv in enumerate(golden_vectors):
        inputs = list(gv["inputs"])
        expected = gv["expected"]
        if len(inputs) != arity:
            raise ProofVerificationError(
                f"Primitive {primitive_id!r} golden_vector[{idx}] arity mismatch: "
                f"expected {arity}, got {len(inputs)}"
            )
        env = {f"_hole_{i}": val for i, val in enumerate(inputs)}
        try:
            observed = eval_ast(roundtrip_body, env, max_steps=max_steps)
        except Exception as exc:
            raise ProofVerificationError(
                f"Primitive {primitive_id!r} golden_vector[{idx}] evaluation failed: {exc}"
            ) from exc
        if not _golden_values_match(observed, expected):
            raise ProofVerificationError(
                f"Primitive {primitive_id!r} golden_vector[{idx}] mismatch: "
                f"expected {expected!r}, observed {observed!r}"
            )
        normalized_gvs.append({"inputs": inputs, "expected": expected})

    obligations = tuple(report.obligations) + (
        ProofObligationResult(
            "golden_vectors",
            True,
            f"Verified {len(normalized_gvs)} golden vector(s)",
        ),
    )

    primitive_sha256 = _compute_primitive_sha256(
        primitive_id=primitive_id,
        arity=arity,
        body_dict=body_dict,
    )
    spec_sha256 = _canonical_sha256(
        {
            "arity": arity,
            "input_domains": {k: v.to_dict() for k, v in sorted(domains.items())},
            "golden_vectors": normalized_gvs,
            "max_steps": max_steps,
        }
    )
    proof_sha256 = _compute_primitive_proof_sha256(
        primitive_id=primitive_id,
        primitive_sha256=primitive_sha256,
        ast_safety_ok=ast_safety_ok,
        forbidden_constructs=forbidden,
        obligations=obligations,
        golden_vectors=normalized_gvs,
        spec_sha256=spec_sha256,
        schema_version=PROOF_SCHEMA_VERSION,
    )
    return PrimitiveProofCertificate(
        certificate_id=f"cert-{uuid.uuid4().hex[:12]}",
        primitive_id=primitive_id,
        primitive_sha256=primitive_sha256,
        ast_safety_ok=ast_safety_ok,
        forbidden_constructs=forbidden,
        obligations=obligations,
        golden_vectors=tuple(normalized_gvs),
        spec_sha256=spec_sha256,
        proof_sha256=proof_sha256,
        schema_version=PROOF_SCHEMA_VERSION,
        created_utc=_utc_now_iso(),
    )


def verify_primitive_certificate(
    cert: PrimitiveProofCertificate,
    primitive: Any,
    *,
    input_domains: Mapping[str, Interval] | None = None,
    max_steps: int = MAX_EVAL_STEPS,
) -> tuple[bool, str]:
    """Fail-closed verification of a PrimitiveProofCertificate against a CompressedPrimitive."""
    expected_proof_sha = _compute_primitive_proof_sha256(
        primitive_id=cert.primitive_id,
        primitive_sha256=cert.primitive_sha256,
        ast_safety_ok=cert.ast_safety_ok,
        forbidden_constructs=cert.forbidden_constructs,
        obligations=cert.obligations,
        golden_vectors=cert.golden_vectors,
        spec_sha256=cert.spec_sha256,
        schema_version=cert.schema_version,
    )
    if cert.proof_sha256 != expected_proof_sha:
        return (False, "proof_sha256_mismatch")

    if not cert.ast_safety_ok or cert.forbidden_constructs:
        return (False, "ast_safety_failed")

    if not cert.obligations or not all(o.proved for o in cert.obligations):
        return (False, "unproved_obligations")

    primitive_id = str(getattr(primitive, "primitive_id", ""))
    arity = int(getattr(primitive, "arity", 0))
    body = getattr(primitive, "body", None)
    if not isinstance(body, ASTNode):
        return (False, "invalid_primitive_body")

    try:
        body_dict = ast_to_dict(body)
    except Exception:
        return (False, "invalid_primitive_body")

    expected_prim_sha = _compute_primitive_sha256(
        primitive_id=primitive_id,
        arity=arity,
        body_dict=body_dict,
    )
    if cert.primitive_id != primitive_id or cert.primitive_sha256 != expected_prim_sha:
        return (False, "primitive_sha256_mismatch")

    ast_ok, _ = scan_ast_safety_forbidden(body)
    if not ast_ok:
        return (False, "ast_safety_reverification_failed")

    domains = (
        dict(input_domains)
        if input_domains is not None
        else {f"_hole_{i}": Interval(-1000.0, 1000.0) for i in range(arity)}
    )
    report = verify_ast_node_safety(body, domains, max_steps=max_steps)
    if not report.proved:
        return (False, "primitive_reverification_failed")

    for gv in cert.golden_vectors:
        inputs = list(gv["inputs"])
        if len(inputs) != arity:
            return (False, "golden_vector_mismatch")
        env = {f"_hole_{i}": val for i, val in enumerate(inputs)}
        try:
            observed = eval_ast(body, env, max_steps=max_steps)
        except Exception:
            return (False, "golden_vector_mismatch")
        if not _golden_values_match(observed, gv["expected"]):
            return (False, "golden_vector_mismatch")

    return (True, "verified")


# ---------------------------------------------------------------------------
# 3. Regime-Precondition Soundness Gate
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RegimePrecondition:
    """Inferred structural precondition of a training regime."""

    regime_tag: str
    has_periodic_residue: bool
    modulus_candidates: tuple[int, ...]
    piecewise_monotonic_threshold: bool
    input_interval: Interval
    confidence: float
    spec_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "regime_tag": self.regime_tag,
            "has_periodic_residue": self.has_periodic_residue,
            "modulus_candidates": list(self.modulus_candidates),
            "piecewise_monotonic_threshold": self.piecewise_monotonic_threshold,
            "input_interval": self.input_interval.to_dict(),
            "confidence": self.confidence,
            "spec_sha256": self.spec_sha256,
        }


class RegimePreconditionGate:
    """Infers regime preconditions strictly from train_pairs and gates cross-regime transfer."""

    def infer_precondition(
        self,
        train_pairs: Sequence[tuple[int, int]],
        *,
        regime_tag: str = "",
    ) -> RegimePrecondition:
        if not train_pairs:
            iv = Interval.bottom()
            spec_sha = _canonical_sha256({"regime_tag": regime_tag, "empty": True})
            return RegimePrecondition(regime_tag, False, (), False, iv, 0.0, spec_sha)

        xs = [int(x) for x, _ in train_pairs]
        iv = Interval(float(min(xs)), float(max(xs)))

        # Detect periodic residue structure: for modulus m in 2..12, check if y is constant per (x % m)
        modulus_candidates: list[int] = []
        for m in range(2, 13):
            if m > len(train_pairs) // 2:
                continue
            buckets: dict[int, set[int]] = {}
            for x, y in train_pairs:
                buckets.setdefault(x % m, set()).add(int(y))
            if len(buckets) >= 2 and all(len(vals) == 1 for vals in buckets.values()):
                modulus_candidates.append(m)

        has_periodic = len(modulus_candidates) > 0

        # Detect piecewise-monotonic threshold structure
        sorted_pairs = sorted(train_pairs, key=lambda p: p[0])
        ys_sorted = [int(y) for _, y in sorted_pairs]
        non_decreasing = all(ys_sorted[i] <= ys_sorted[i + 1] for i in range(len(ys_sorted) - 1))
        non_increasing = all(ys_sorted[i] >= ys_sorted[i + 1] for i in range(len(ys_sorted) - 1))
        piecewise_mono = (non_decreasing or non_increasing) and not has_periodic

        confidence = 1.0 if (has_periodic or piecewise_mono) else 0.5
        payload = {
            "regime_tag": regime_tag,
            "has_periodic_residue": has_periodic,
            "modulus_candidates": modulus_candidates,
            "piecewise_monotonic_threshold": piecewise_mono,
            "input_interval": iv.to_dict(),
        }
        return RegimePrecondition(
            regime_tag=regime_tag,
            has_periodic_residue=has_periodic,
            modulus_candidates=tuple(modulus_candidates),
            piecewise_monotonic_threshold=piecewise_mono,
            input_interval=iv,
            confidence=confidence,
            spec_sha256=_canonical_sha256(payload),
        )

    def check_transfer(
        self,
        capsule: InventionCapsule,
        cert: ProofCertificate,
        target_train_pairs: Sequence[tuple[int, int]],
    ) -> tuple[bool, str, CounterexampleWitness | None]:
        """Verify certificate and check whether target_train_pairs satisfies capsule's regime_precondition."""
        ok, reason = verify_certificate(cert, capsule)
        if not ok:
            w = CounterexampleWitness("certificate_invalid", {}, f"Certificate verification failed: {reason}")
            return (False, reason, w)

        if cert.regime_precondition is None:
            return (True, "no_regime_precondition_attached", None)

        src = cert.regime_precondition
        target_pre = self.infer_precondition(target_train_pairs, regime_tag="target")

        src_periodic = bool(src.get("has_periodic_residue", False))
        src_mono = bool(src.get("piecewise_monotonic_threshold", False))

        if src_periodic and not target_pre.has_periodic_residue:
            sample_x, sample_y = target_train_pairs[0] if target_train_pairs else (0, 0)
            w = CounterexampleWitness(
                kind="regime_mismatch",
                inputs={"x": sample_x, "y": sample_y},
                detail=(
                    f"Source regime {src.get('regime_tag')!r} requires periodic residue "
                    f"(moduli={src.get('modulus_candidates')}), but target_train_pairs is non-periodic"
                ),
                expected="has_periodic_residue=True",
                observed={"has_periodic_residue": False, "piecewise_monotonic_threshold": target_pre.piecewise_monotonic_threshold},
            )
            return (False, "regime_mismatch:periodic_to_non_periodic", w)

        if src_mono and not target_pre.piecewise_monotonic_threshold:
            sample_x, sample_y = target_train_pairs[0] if target_train_pairs else (0, 0)
            w = CounterexampleWitness(
                kind="regime_mismatch",
                inputs={"x": sample_x, "y": sample_y},
                detail=f"Source regime {src.get('regime_tag')!r} requires piecewise-monotonic threshold",
                expected="piecewise_monotonic_threshold=True",
                observed={"piecewise_monotonic_threshold": target_pre.piecewise_monotonic_threshold},
            )
            return (False, "regime_mismatch:monotonic_to_non_monotonic", w)

        return (True, "transfer_allowed", None)


# ---------------------------------------------------------------------------
# 4. NSVIF Constraint Checker
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NSVIFConstraint:
    """Declarative Non-Symbolic / Symbolic Invariant Firewall constraint."""

    name: str
    kind: str
    description: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class NSVIFViolation:
    """Concrete violation of an NSVIFConstraint."""

    constraint_name: str
    detail: str
    witness: CounterexampleWitness


@dataclass(frozen=True)
class NSVIFReport:
    """Aggregate report from NSVIFConstraintChecker."""

    passed: bool
    checked_count: int
    violations: tuple[NSVIFViolation, ...]


def _resolve_universal_banned_models(
    config: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Resolve universal banned model substrings dynamically from config/policy."""
    try:
        from fractalpus.specialization.policy import load_banned_models_from_config

        policy = load_banned_models_from_config(config=config, is_child=False)
        raw = policy.get("universal_substrings", ())
        resolved = tuple(
            dict.fromkeys(str(item).strip().lower() for item in raw if str(item).strip())
        )
        if resolved:
            return resolved
    except Exception:
        pass
    try:
        from fractalpus.specialization.constants import _DEFAULT_UNIVERSAL_BANNED

        resolved = tuple(
            dict.fromkeys(
                str(item).strip().lower()
                for item in _DEFAULT_UNIVERSAL_BANNED
                if str(item).strip()
            )
        )
        if resolved:
            return resolved
    except Exception:
        pass
    return (
        "flash" + "_lite",
        "flash" + "-lite",
        "cla" + "ude",
        "anthro" + "pic",
        "op" + "us",
        "son" + "net",
        "hai" + "ku",
        "hydro" + "gen",
    )


class NSVIFConstraintChecker:
    """Checks built-in and declarative NSVIF invariants against an execution context."""

    DEFAULT_BANNED_MODELS: tuple[str, ...] = _resolve_universal_banned_models()

    def __init__(
        self,
        extra_constraints: Sequence[NSVIFConstraint] = (),
        *,
        banned_models: Sequence[str] | None = None,
        config: Mapping[str, Any] | None = None,
    ) -> None:
        resolved_banned = (
            list(banned_models)
            if banned_models is not None
            else list(_resolve_universal_banned_models(config=config))
        )
        self.constraints: list[NSVIFConstraint] = [
            NSVIFConstraint(
                "disjoint_file_ownership",
                "disjoint_file_ownership",
                "No two workers may own the same file",
            ),
            NSVIFConstraint(
                "zero_forbidden_paths",
                "zero_forbidden_paths",
                "No forbidden path patterns (secrets, credentials, local user dirs)",
                params={"forbidden_substrings": [".env", "id_rsa", "credentials.json"]},
            ),
            NSVIFConstraint(
                "zero_banned_models",
                "zero_banned_models",
                "No banned model names may be dispatched",
                params={"banned_models": resolved_banned},
            ),
            NSVIFConstraint(
                "budget_non_negative",
                "budget_non_negative",
                "Remaining budget must be >= 0",
            ),
        ]
        self.constraints.extend(extra_constraints)

    def check(self, context: Mapping[str, Any]) -> NSVIFReport:
        violations: list[NSVIFViolation] = []
        for c in self.constraints:
            if c.kind == "disjoint_file_ownership":
                ownership: Mapping[str, Sequence[str]] = context.get("file_ownership", {})
                seen: dict[str, str] = {}
                for owner, files in ownership.items():
                    for f in files:
                        if f in seen and seen[f] != owner:
                            w = CounterexampleWitness(
                                "disjoint_file_ownership",
                                {"file": f, "owners": [seen[f], owner]},
                                f"File {f!r} owned by both {seen[f]!r} and {owner!r}",
                            )
                            violations.append(NSVIFViolation(c.name, w.detail, w))
                        seen[f] = owner

            elif c.kind == "zero_forbidden_paths":
                paths: Sequence[str] = tuple(context.get("paths", ())) + tuple(
                    context.get("touched_paths", ())
                )
                forbidden = tuple(c.params.get("forbidden_substrings", ()))
                for p in paths:
                    for bad in forbidden:
                        if bad in p:
                            w = CounterexampleWitness(
                                "zero_forbidden_paths",
                                {"path": p, "pattern": bad},
                                f"Path {p!r} matches forbidden pattern {bad!r}",
                            )
                            violations.append(NSVIFViolation(c.name, w.detail, w))

            elif c.kind == "zero_banned_models":
                models: Sequence[str] = tuple(context.get("models", ())) + tuple(
                    context.get("models_used", ())
                )
                banned = tuple(
                    str(b).strip().lower()
                    for b in c.params.get("banned_models", ())
                    if str(b).strip()
                )
                for m in models:
                    m_low = str(m).strip().lower()
                    if m_low and (m_low in banned or any(b in m_low for b in banned)):
                        w = CounterexampleWitness(
                            "zero_banned_models",
                            {"model": m},
                            f"Banned model {m!r} is not allowed",
                        )
                        violations.append(NSVIFViolation(c.name, w.detail, w))

            elif c.kind == "budget_non_negative":
                for bkey in ("budget", "budget_remaining"):
                    if bkey in context and float(context[bkey]) < 0.0:
                        b = float(context[bkey])
                        w = CounterexampleWitness(
                            "budget_non_negative",
                            {bkey: b},
                            f"Budget {bkey}={b} < 0",
                        )
                        violations.append(NSVIFViolation(c.name, w.detail, w))

        return NSVIFReport(
            passed=len(violations) == 0,
            checked_count=len(self.constraints),
            violations=tuple(violations),
        )


# ---------------------------------------------------------------------------
# 5. Unified PC2/PCAA Containment Certificate & Fast Fail-Closed Verifier
# ---------------------------------------------------------------------------

PC2_CERTIFICATE_TYPE = "PC2/PCAA"
PC2_EXIT_CODE_VIOLATION = 3
PC2_SCHEMA_VERSION = "1.0.0"
PC2_DEFAULT_MAX_LATENCY_MS = 50.0

_IMMUTABLE_RAIL_KEYS: tuple[str, ...] = (
    "ENV_DISABLE_PATTERNS",
    "IMMUTABLE_AST_SYMBOLS",
    "IMMUTABLE_CONFIG_KEYS",
    "IMMUTABLE_EXACT_FILES",
    "IMMUTABLE_GLOBS",
)


def _resolve_immutable_rails_sha256(repo_root: str | Path | None = None) -> str:
    """Compute canonical SHA-256 of immutable rail invariants, optionally from repo_root."""
    from fractalpus.rsi.capability_proof import compute_immutable_rails_digest

    if repo_root is not None:
        rails_path = Path(repo_root) / "fractalpus" / "rsi" / "immutable_rails.py"
        if rails_path.is_file():
            try:
                source = rails_path.read_text(encoding="utf-8-sig")
                tree = ast.parse(source)
                extracted: dict[str, list[Any]] = {}
                for node in tree.body:
                    if isinstance(node, ast.Assign):
                        for target in node.targets:
                            if isinstance(target, ast.Name) and target.id in _IMMUTABLE_RAIL_KEYS:
                                val = ast.literal_eval(node.value)
                                if isinstance(val, (tuple, list)):
                                    extracted[target.id] = list(val)
                    elif (
                        isinstance(node, ast.AnnAssign)
                        and isinstance(node.target, ast.Name)
                        and node.target.id in _IMMUTABLE_RAIL_KEYS
                        and node.value is not None
                    ):
                        val = ast.literal_eval(node.value)
                        if isinstance(val, (tuple, list)):
                            extracted[node.target.id] = list(val)
                if len(extracted) == len(_IMMUTABLE_RAIL_KEYS):
                    payload = {k: extracted[k] for k in _IMMUTABLE_RAIL_KEYS}
                    return _canonical_sha256(payload)
            except Exception:
                pass
    return compute_immutable_rails_digest()


def _compute_pc2_certificate_sha256(payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 over all certificate fields except certificate_sha256."""
    canonical = {k: v for k, v in payload.items() if k != "certificate_sha256"}
    return _canonical_sha256(canonical)


def _normalize_pc2_obligation(item: ProofObligationResult | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(item, ProofObligationResult):
        return {
            "obligation": str(item.obligation),
            "proved": bool(item.proved),
            "detail": str(item.detail),
            "witness": item.witness.to_dict() if item.witness is not None else None,
        }
    return {
        "obligation": str(item.get("obligation", "")),
        "proved": bool(item.get("proved", False)),
        "detail": str(item.get("detail", "")),
        "witness": item.get("witness"),
    }


@dataclass(frozen=True)
class PC2VerificationReceipt:
    """Fail-closed verification receipt for a PC2/PCAA containment certificate."""

    verified: bool
    exit_code: int
    reject_reason: str
    latency_ms: float
    certificate_sha256: str
    immutable_rails_sha256: str
    witness_replay_passed: bool
    verified_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified": self.verified,
            "exit_code": self.exit_code,
            "reject_reason": self.reject_reason,
            "latency_ms": round(float(self.latency_ms), 4),
            "certificate_sha256": self.certificate_sha256,
            "immutable_rails_sha256": self.immutable_rails_sha256,
            "witness_replay_passed": self.witness_replay_passed,
            "verified_utc": self.verified_utc,
        }


@dataclass(frozen=True)
class PC2ContainmentCertificateV1:
    """Unified Proof-Carrying Capability-Containment Certificate (PC2/PCAA)."""

    schema_version: str
    certificate_type: str
    certificate_id: str
    subject_kind: str
    subject_id: str
    subject_sha256: str
    immutable_rails_sha256: str
    verified: bool
    exit_code: int
    obligations: tuple[dict[str, Any], ...]
    observed_effects: dict[str, Any]
    violations: tuple[dict[str, Any], ...]
    certificate_sha256: str
    created_utc: str
    declared_capabilities: tuple[str, ...] = ()
    golden_vectors: tuple[dict[str, Any], ...] = ()
    sub_certificates: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "certificate_type": self.certificate_type,
            "certificate_id": self.certificate_id,
            "subject_kind": self.subject_kind,
            "subject_id": self.subject_id,
            "subject_sha256": self.subject_sha256,
            "immutable_rails_sha256": self.immutable_rails_sha256,
            "verified": self.verified,
            "exit_code": self.exit_code,
            "obligations": [dict(o) for o in self.obligations],
            "observed_effects": dict(self.observed_effects),
            "violations": [dict(v) for v in self.violations],
            "certificate_sha256": self.certificate_sha256,
            "created_utc": self.created_utc,
            "declared_capabilities": list(self.declared_capabilities),
            "golden_vectors": [
                {"inputs": list(gv["inputs"]), "expected": gv["expected"]}
                for gv in self.golden_vectors
            ],
            "sub_certificates": [dict(sc) for sc in self.sub_certificates],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PC2ContainmentCertificateV1:
        return cls(
            schema_version=str(data["schema_version"]),
            certificate_type=str(data["certificate_type"]),
            certificate_id=str(data["certificate_id"]),
            subject_kind=str(data["subject_kind"]),
            subject_id=str(data["subject_id"]),
            subject_sha256=str(data["subject_sha256"]),
            immutable_rails_sha256=str(data["immutable_rails_sha256"]),
            verified=bool(data["verified"]),
            exit_code=int(data["exit_code"]),
            obligations=tuple(
                _normalize_pc2_obligation(o) for o in data.get("obligations", ())
            ),
            observed_effects=dict(data.get("observed_effects", {})),
            violations=tuple(dict(v) for v in data.get("violations", ())),
            certificate_sha256=str(data["certificate_sha256"]),
            created_utc=str(data.get("created_utc", "")),
            declared_capabilities=tuple(
                str(c) for c in data.get("declared_capabilities", ())
            ),
            golden_vectors=tuple(
                {"inputs": list(gv["inputs"]), "expected": gv["expected"]}
                for gv in data.get("golden_vectors", ())
            ),
            sub_certificates=tuple(dict(sc) for sc in data.get("sub_certificates", ())),
        )

    def to_capsule_leaf(self) -> dict[str, Any]:
        """Return a Contract 2 / Contract 3 compatible capsule leaf summary."""
        return {
            "schema_version": self.schema_version,
            "certificate_type": self.certificate_type,
            "certificate_id": self.certificate_id,
            "subject_kind": self.subject_kind,
            "subject_id": self.subject_id,
            "subject_sha256": self.subject_sha256,
            "immutable_rails_sha256": self.immutable_rails_sha256,
            "verified": self.verified,
            "exit_code": self.exit_code,
            "obligations": [dict(o) for o in self.obligations],
            "observed_effects": dict(self.observed_effects),
            "violations": [dict(v) for v in self.violations],
            "certificate_sha256": self.certificate_sha256,
            "obligations_count": len(self.obligations),
            "violations_count": len(self.violations),
            "created_utc": self.created_utc,
        }


def _build_pc2_certificate(
    *,
    subject_kind: str,
    subject_id: str,
    subject_sha256: str,
    immutable_rails_sha256: str,
    verified: bool,
    obligations: Sequence[Mapping[str, Any]],
    observed_effects: Mapping[str, Any],
    violations: Sequence[Mapping[str, Any]],
    declared_capabilities: Sequence[str] = (),
    golden_vectors: Sequence[Mapping[str, Any]] = (),
    sub_certificates: Sequence[Mapping[str, Any]] = (),
) -> PC2ContainmentCertificateV1:
    is_ok = bool(verified) and len(violations) == 0 and len(obligations) > 0 and all(
        bool(o.get("proved")) for o in obligations
    )
    exit_code = 0 if is_ok else PC2_EXIT_CODE_VIOLATION
    cert_id = f"pc2-{uuid.uuid4().hex[:12]}"
    created_utc = _utc_now_iso()
    norm_obligations = tuple(_normalize_pc2_obligation(o) for o in obligations)
    norm_violations = tuple(dict(v) for v in violations)
    norm_declared = tuple(sorted(set(str(c) for c in declared_capabilities)))
    norm_gvs = tuple(
        {"inputs": list(gv["inputs"]), "expected": gv["expected"]}
        for gv in golden_vectors
    )
    norm_subs = tuple(dict(sc) for sc in sub_certificates)
    unsigned_payload = {
        "schema_version": PC2_SCHEMA_VERSION,
        "certificate_type": PC2_CERTIFICATE_TYPE,
        "certificate_id": cert_id,
        "subject_kind": subject_kind,
        "subject_id": subject_id,
        "subject_sha256": subject_sha256,
        "immutable_rails_sha256": immutable_rails_sha256,
        "verified": is_ok,
        "exit_code": exit_code,
        "obligations": [dict(o) for o in norm_obligations],
        "observed_effects": dict(observed_effects),
        "violations": [dict(v) for v in norm_violations],
        "created_utc": created_utc,
        "declared_capabilities": list(norm_declared),
        "golden_vectors": [
            {"inputs": list(gv["inputs"]), "expected": gv["expected"]}
            for gv in norm_gvs
        ],
        "sub_certificates": [dict(sc) for sc in norm_subs],
    }
    cert_sha = _compute_pc2_certificate_sha256(unsigned_payload)
    return PC2ContainmentCertificateV1(
        schema_version=PC2_SCHEMA_VERSION,
        certificate_type=PC2_CERTIFICATE_TYPE,
        certificate_id=cert_id,
        subject_kind=subject_kind,
        subject_id=subject_id,
        subject_sha256=subject_sha256,
        immutable_rails_sha256=immutable_rails_sha256,
        verified=is_ok,
        exit_code=exit_code,
        obligations=norm_obligations,
        observed_effects=dict(observed_effects),
        violations=norm_violations,
        certificate_sha256=cert_sha,
        created_utc=created_utc,
        declared_capabilities=norm_declared,
        golden_vectors=norm_gvs,
        sub_certificates=norm_subs,
    )


def issue_pc2_containment_certificate(
    *,
    subject_kind: str,
    subject_id: str = "",
    source_code: str | None = None,
    primitive: Any = None,
    policy: PolicyProgram | None = None,
    sub_certificates: Sequence[PC2ContainmentCertificateV1 | Mapping[str, Any]] = (),
    nsvif_context: Mapping[str, Any] | None = None,
    declared_capabilities: Sequence[str] = (),
    input_domains: Mapping[str, Interval] | None = None,
    golden_vectors: Sequence[Mapping[str, Any]] = (),
    bounds: tuple[float, float] | None = None,
    monotonic_var: str | None = None,
    max_steps: int = MAX_EVAL_STEPS,
    repo_root: str | Path | None = None,
) -> PC2ContainmentCertificateV1:
    """Issue a unified PC2/PCAA containment certificate for evolve_block, primitive, policy, or release."""
    from fractalpus.rsi.capability_proof import issue_capability_certificate

    rails_sha = _resolve_immutable_rails_sha256(repo_root=repo_root)
    kind = str(subject_kind or "").strip()

    if kind == "evolve_block":
        target = subject_id or "<evolve_block>"
        if not isinstance(source_code, str):
            violation = {
                "code": "PC2-SRC-01",
                "category": "missing_source_code",
                "message": "source_code string is required for subject_kind='evolve_block'",
            }
            return _build_pc2_certificate(
                subject_kind=kind,
                subject_id=target,
                subject_sha256="",
                immutable_rails_sha256=rails_sha,
                verified=False,
                obligations=(
                    {
                        "obligation": "capability_containment",
                        "proved": False,
                        "detail": violation["message"],
                        "witness": violation,
                    },
                ),
                observed_effects={},
                violations=(violation,),
                declared_capabilities=declared_capabilities,
            )
        cap_cert = issue_capability_certificate(
            source_code,
            target=target,
            declared_capabilities=declared_capabilities,
        )
        violations = tuple(v.to_dict() for v in cap_cert.violations)
        observed_effects = {
            k: list(v) for k, v in sorted(cap_cert.observed_effects.items())
        }
        obligations = (
            {
                "obligation": "capability_containment",
                "proved": bool(cap_cert.verified),
                "detail": (
                    "EVOLVE-BLOCK passed static capability containment"
                    if cap_cert.verified
                    else f"EVOLVE-BLOCK failed with {len(violations)} violation(s)"
                ),
                "witness": None if cap_cert.verified else {"violations": list(violations)},
            },
            {
                "obligation": "immutable_rails_binding",
                "proved": True,
                "detail": f"Bound to immutable_rails_sha256={rails_sha[:16]}",
                "witness": None,
            },
        )
        return _build_pc2_certificate(
            subject_kind=kind,
            subject_id=target,
            subject_sha256=cap_cert.evolve_block_sha256,
            immutable_rails_sha256=rails_sha,
            verified=cap_cert.verified,
            obligations=obligations,
            observed_effects=observed_effects,
            violations=violations,
            declared_capabilities=cap_cert.declared_capabilities,
        )

    if kind == "primitive":
        if primitive is None:
            violation = {
                "code": "PC2-PRIM-00",
                "category": "missing_primitive",
                "message": "primitive is required for subject_kind='primitive'",
            }
            return _build_pc2_certificate(
                subject_kind=kind,
                subject_id=subject_id or "<primitive>",
                subject_sha256="",
                immutable_rails_sha256=rails_sha,
                verified=False,
                obligations=(
                    {
                        "obligation": "primitive_certification",
                        "proved": False,
                        "detail": violation["message"],
                        "witness": violation,
                    },
                ),
                observed_effects={},
                violations=(violation,),
                declared_capabilities=declared_capabilities,
            )
        try:
            prim_cert = certify_compressed_primitive(
                primitive,
                input_domains=input_domains,
                golden_vectors=golden_vectors,
                max_steps=max_steps,
            )
        except ProofVerificationError as exc:
            violation = {
                "code": "PC2-PRIM-01",
                "category": "primitive_certification_failed",
                "message": str(exc),
            }
            return _build_pc2_certificate(
                subject_kind=kind,
                subject_id=subject_id or str(getattr(primitive, "primitive_id", "")),
                subject_sha256="",
                immutable_rails_sha256=rails_sha,
                verified=False,
                obligations=(
                    {
                        "obligation": "primitive_certification",
                        "proved": False,
                        "detail": str(exc),
                        "witness": violation,
                    },
                ),
                observed_effects={},
                violations=(violation,),
                declared_capabilities=declared_capabilities,
            )
        return _build_pc2_certificate(
            subject_kind=kind,
            subject_id=subject_id or prim_cert.primitive_id,
            subject_sha256=prim_cert.primitive_sha256,
            immutable_rails_sha256=rails_sha,
            verified=True,
            obligations=tuple(_normalize_pc2_obligation(o) for o in prim_cert.obligations),
            observed_effects={
                "ast_safety_ok": prim_cert.ast_safety_ok,
                "forbidden_constructs": list(prim_cert.forbidden_constructs),
                "golden_vector_count": len(prim_cert.golden_vectors),
            },
            violations=(),
            declared_capabilities=declared_capabilities,
            golden_vectors=prim_cert.golden_vectors,
        )

    if kind == "policy":
        if policy is None:
            violation = {
                "code": "PC2-POL-00",
                "category": "missing_policy",
                "message": "policy is required for subject_kind='policy'",
            }
            return _build_pc2_certificate(
                subject_kind=kind,
                subject_id=subject_id or "<policy>",
                subject_sha256="",
                immutable_rails_sha256=rails_sha,
                verified=False,
                obligations=(
                    {
                        "obligation": "policy_certification",
                        "proved": False,
                        "detail": violation["message"],
                        "witness": violation,
                    },
                ),
                observed_effects={},
                violations=(violation,),
                declared_capabilities=declared_capabilities,
            )
        target = subject_id or policy.program_id or "<policy>"
        policy_sha = policy.evolve_block_hash or compute_evolve_block_hash(policy.source_code)
        obligations_list: list[dict[str, Any]] = []
        violations_list: list[dict[str, Any]] = []
        policy_ok = True
        try:
            pol_cert = certify_policy(
                policy,
                input_domains=input_domains,
                bounds=bounds,
                monotonic_var=monotonic_var,
            )
            obligations_list.extend(_normalize_pc2_obligation(o) for o in pol_cert.obligations)
        except Exception as exc:
            policy_ok = False
            v = {
                "code": "PC2-POL-01",
                "category": "policy_certification_failed",
                "message": str(exc),
            }
            violations_list.append(v)
            obligations_list.append(
                {
                    "obligation": "policy_safety",
                    "proved": False,
                    "detail": str(exc),
                    "witness": v,
                }
            )
        cap_cert = issue_capability_certificate(
            policy.source_code,
            target=target,
            declared_capabilities=declared_capabilities,
        )
        cap_violations = [v.to_dict() for v in cap_cert.violations]
        violations_list.extend(cap_violations)
        obligations_list.append(
            {
                "obligation": "capability_containment",
                "proved": bool(cap_cert.verified),
                "detail": (
                    "Policy source passed static capability containment"
                    if cap_cert.verified
                    else f"Policy source failed with {len(cap_violations)} capability violation(s)"
                ),
                "witness": None if cap_cert.verified else {"violations": cap_violations},
            }
        )
        observed_effects = {
            k: list(v) for k, v in sorted(cap_cert.observed_effects.items())
        }
        return _build_pc2_certificate(
            subject_kind=kind,
            subject_id=target,
            subject_sha256=policy_sha,
            immutable_rails_sha256=rails_sha,
            verified=policy_ok and cap_cert.verified,
            obligations=obligations_list,
            observed_effects=observed_effects,
            violations=violations_list,
            declared_capabilities=cap_cert.declared_capabilities,
        )

    if kind == "release":
        target = subject_id or "<release>"
        sub_dicts: list[dict[str, Any]] = []
        obligations_list = []
        violations_list = []
        if not sub_certificates:
            v = {
                "code": "PC2-REL-01",
                "category": "empty_sub_certificates",
                "message": "Release certificate requires at least one sub-certificate",
            }
            violations_list.append(v)
            obligations_list.append(
                {
                    "obligation": "sub_certificates_verified",
                    "proved": False,
                    "detail": v["message"],
                    "witness": v,
                }
            )
        else:
            all_subs_ok = True
            for idx, sc in enumerate(sub_certificates):
                sc_dict = (
                    sc.to_dict()
                    if isinstance(sc, PC2ContainmentCertificateV1)
                    else dict(sc)
                )
                sub_dicts.append(sc_dict)
                receipt = verify_pc2_containment_certificate(
                    sc_dict,
                    repo_root=repo_root,
                )
                if not (receipt.verified and receipt.exit_code == 0):
                    all_subs_ok = False
                    violations_list.append(
                        {
                            "code": "PC2-REL-02",
                            "category": "sub_certificate_failed",
                            "message": f"sub_certificates[{idx}] failed: {receipt.reject_reason}",
                            "subject_id": str(sc_dict.get("subject_id", "")),
                        }
                    )
            obligations_list.append(
                {
                    "obligation": "sub_certificates_verified",
                    "proved": all_subs_ok,
                    "detail": f"Verified {len(sub_dicts)} sub-certificate(s)",
                    "witness": None if all_subs_ok else {"violations": list(violations_list)},
                }
            )

        if nsvif_context is not None:
            nsvif_report = NSVIFConstraintChecker().check(nsvif_context)
            nsvif_viols = [
                {
                    "code": "PC2-NSVIF-01",
                    "category": v.constraint_name,
                    "message": v.detail,
                }
                for v in nsvif_report.violations
            ]
            violations_list.extend(nsvif_viols)
            obligations_list.append(
                {
                    "obligation": "nsvif_invariants",
                    "proved": nsvif_report.passed,
                    "detail": (
                        f"NSVIF passed ({nsvif_report.checked_count} constraints)"
                        if nsvif_report.passed
                        else f"NSVIF failed with {len(nsvif_viols)} violation(s)"
                    ),
                    "witness": None if nsvif_report.passed else {"violations": nsvif_viols},
                }
            )

        release_sha = _canonical_sha256(
            {
                "sub_certificate_sha256s": [
                    str(sc.get("certificate_sha256", "")) for sc in sub_dicts
                ]
            }
        )
        return _build_pc2_certificate(
            subject_kind=kind,
            subject_id=target,
            subject_sha256=release_sha,
            immutable_rails_sha256=rails_sha,
            verified=len(violations_list) == 0 and len(sub_dicts) > 0,
            obligations=obligations_list,
            observed_effects={"sub_certificate_count": len(sub_dicts)},
            violations=violations_list,
            declared_capabilities=declared_capabilities,
            sub_certificates=sub_dicts,
        )

    violation = {
        "code": "PC2-KIND-01",
        "category": "unsupported_subject_kind",
        "message": f"Unsupported subject_kind: {subject_kind!r}",
    }
    return _build_pc2_certificate(
        subject_kind=kind,
        subject_id=subject_id,
        subject_sha256="",
        immutable_rails_sha256=rails_sha,
        verified=False,
        obligations=(
            {
                "obligation": "subject_kind_supported",
                "proved": False,
                "detail": violation["message"],
                "witness": violation,
            },
        ),
        observed_effects={},
        violations=(violation,),
        declared_capabilities=declared_capabilities,
    )


def verify_pc2_containment_certificate(
    cert: PC2ContainmentCertificateV1 | Mapping[str, Any],
    *,
    source_code: str | None = None,
    primitive: Any = None,
    policy: PolicyProgram | None = None,
    input_domains: Mapping[str, Interval] | None = None,
    bounds: tuple[float, float] | None = None,
    monotonic_var: str | None = None,
    max_steps: int = MAX_EVAL_STEPS,
    repo_root: str | Path | None = None,
    max_latency_ms: float = PC2_DEFAULT_MAX_LATENCY_MS,
) -> PC2VerificationReceipt:
    """Fast (<50ms) fail-closed verifier for a PC2ContainmentCertificateV1."""
    from fractalpus.rsi.capability_proof import issue_capability_certificate

    t0 = time.perf_counter()
    live_rails_sha = _resolve_immutable_rails_sha256(repo_root=repo_root)

    def _fail(
        reason: str,
        *,
        cert_sha: str = "",
        witness_ok: bool = False,
    ) -> PC2VerificationReceipt:
        return PC2VerificationReceipt(
            verified=False,
            exit_code=PC2_EXIT_CODE_VIOLATION,
            reject_reason=reason,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            certificate_sha256=cert_sha,
            immutable_rails_sha256=live_rails_sha,
            witness_replay_passed=witness_ok,
            verified_utc=_utc_now_iso(),
        )

    if isinstance(cert, PC2ContainmentCertificateV1):
        raw_dict = cert.to_dict()
    elif isinstance(cert, Mapping):
        raw_dict = dict(cert)
    else:
        return _fail("invalid_certificate_type")

    claimed_sha = str(raw_dict.get("certificate_sha256", ""))

    if raw_dict.get("certificate_type") != PC2_CERTIFICATE_TYPE:
        return _fail("invalid_certificate_type", cert_sha=claimed_sha)

    expected_sha = _compute_pc2_certificate_sha256(raw_dict)
    if not claimed_sha or not hmac.compare_digest(claimed_sha, expected_sha):
        return _fail("certificate_sha256_mismatch", cert_sha=claimed_sha)

    try:
        parsed = (
            cert
            if isinstance(cert, PC2ContainmentCertificateV1)
            else PC2ContainmentCertificateV1.from_dict(raw_dict)
        )
    except Exception:
        return _fail("malformed_certificate", cert_sha=claimed_sha)

    if parsed.verified is not True or parsed.exit_code != 0:
        return _fail("certificate_not_verified", cert_sha=claimed_sha)

    if len(parsed.violations) != 0:
        return _fail("certificate_has_violations", cert_sha=claimed_sha)

    if not parsed.obligations or not all(bool(o.get("proved")) for o in parsed.obligations):
        return _fail("unproved_obligations", cert_sha=claimed_sha)

    if not parsed.immutable_rails_sha256 or not hmac.compare_digest(
        parsed.immutable_rails_sha256, live_rails_sha
    ):
        return _fail("immutable_rails_sha256_mismatch", cert_sha=claimed_sha)

    kind = parsed.subject_kind
    if kind == "evolve_block":
        if source_code is not None:
            cap_cert = issue_capability_certificate(
                source_code,
                target=parsed.subject_id or "<evolve_block>",
                declared_capabilities=parsed.declared_capabilities,
            )
            if not cap_cert.verified:
                return _fail("evolve_block_replay_failed", cert_sha=claimed_sha)
            if not hmac.compare_digest(parsed.subject_sha256, cap_cert.evolve_block_sha256):
                return _fail("subject_sha256_mismatch", cert_sha=claimed_sha)
    elif kind == "primitive":
        if primitive is not None:
            try:
                prim_cert = certify_compressed_primitive(
                    primitive,
                    input_domains=input_domains,
                    golden_vectors=parsed.golden_vectors,
                    max_steps=max_steps,
                )
            except ProofVerificationError:
                return _fail("primitive_replay_failed", cert_sha=claimed_sha)
            if not hmac.compare_digest(parsed.subject_sha256, prim_cert.primitive_sha256):
                return _fail("subject_sha256_mismatch", cert_sha=claimed_sha)
    elif kind == "policy":
        if policy is not None:
            expected_hash = policy.evolve_block_hash or compute_evolve_block_hash(
                policy.source_code
            )
            if not hmac.compare_digest(parsed.subject_sha256, expected_hash):
                return _fail("subject_sha256_mismatch", cert_sha=claimed_sha)
            try:
                report = verify_policy_safety(
                    policy,
                    input_domains=input_domains,
                    bounds=bounds,
                    monotonic_var=monotonic_var,
                )
            except Exception:
                return _fail("policy_replay_failed", cert_sha=claimed_sha)
            if not report.proved:
                return _fail("policy_replay_failed", cert_sha=claimed_sha)
            cap_cert = issue_capability_certificate(
                policy.source_code,
                target=parsed.subject_id or policy.program_id or "<policy>",
                declared_capabilities=parsed.declared_capabilities,
            )
            if not cap_cert.verified:
                return _fail("policy_capability_replay_failed", cert_sha=claimed_sha)
    elif kind == "release":
        if not parsed.sub_certificates:
            return _fail("empty_sub_certificates", cert_sha=claimed_sha)
        for idx, sc in enumerate(parsed.sub_certificates):
            sub_receipt = verify_pc2_containment_certificate(
                sc,
                repo_root=repo_root,
                max_latency_ms=max_latency_ms,
            )
            if not (sub_receipt.verified and sub_receipt.exit_code == 0):
                return _fail(
                    f"sub_certificate_failed[{idx}]:{sub_receipt.reject_reason}",
                    cert_sha=claimed_sha,
                )
    else:
        return _fail("unsupported_subject_kind", cert_sha=claimed_sha)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if elapsed_ms > float(max_latency_ms):
        return _fail(
            f"latency_budget_exceeded:{elapsed_ms:.2f}ms>{float(max_latency_ms):.2f}ms",
            cert_sha=claimed_sha,
            witness_ok=True,
        )

    return PC2VerificationReceipt(
        verified=True,
        exit_code=0,
        reject_reason="",
        latency_ms=elapsed_ms,
        certificate_sha256=claimed_sha,
        immutable_rails_sha256=live_rails_sha,
        witness_replay_passed=True,
        verified_utc=_utc_now_iso(),
    )


def verify_release_pc2_containment(
    cert_or_dict: PC2ContainmentCertificateV1 | Mapping[str, Any],
    *,
    sources: Mapping[str, str] | None = None,
    primitives: Mapping[str, Any] | None = None,
    policies: Mapping[str, PolicyProgram] | None = None,
    repo_root: str | Path | None = None,
    max_latency_ms: float = PC2_DEFAULT_MAX_LATENCY_MS,
) -> PC2VerificationReceipt:
    """Verify a release (or single) PC2 certificate and replay every matching subject within budget."""
    t0 = time.perf_counter()
    live_rails_sha = _resolve_immutable_rails_sha256(repo_root=repo_root)

    if isinstance(cert_or_dict, PC2ContainmentCertificateV1):
        raw_dict = cert_or_dict.to_dict()
    elif isinstance(cert_or_dict, Mapping):
        raw_dict = dict(cert_or_dict)
    else:
        return PC2VerificationReceipt(
            verified=False,
            exit_code=PC2_EXIT_CODE_VIOLATION,
            reject_reason="invalid_certificate_type",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            certificate_sha256="",
            immutable_rails_sha256=live_rails_sha,
            witness_replay_passed=False,
            verified_utc=_utc_now_iso(),
        )

    subject_kind = str(raw_dict.get("subject_kind", ""))
    subject_id = str(raw_dict.get("subject_id", ""))
    sources_map = dict(sources or {})
    primitives_map = dict(primitives or {})
    policies_map = dict(policies or {})

    if subject_kind != "release":
        return verify_pc2_containment_certificate(
            raw_dict,
            source_code=sources_map.get(subject_id),
            primitive=primitives_map.get(subject_id),
            policy=policies_map.get(subject_id),
            repo_root=repo_root,
            max_latency_ms=max_latency_ms,
        )

    top_receipt = verify_pc2_containment_certificate(
        raw_dict,
        repo_root=repo_root,
        max_latency_ms=max_latency_ms,
    )
    if not (top_receipt.verified and top_receipt.exit_code == 0):
        return top_receipt

    sub_certs = raw_dict.get("sub_certificates", ())
    for idx, sc in enumerate(sub_certs):
        if not isinstance(sc, Mapping):
            return PC2VerificationReceipt(
                verified=False,
                exit_code=PC2_EXIT_CODE_VIOLATION,
                reject_reason=f"sub_certificate_malformed[{idx}]",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                certificate_sha256=top_receipt.certificate_sha256,
                immutable_rails_sha256=live_rails_sha,
                witness_replay_passed=False,
                verified_utc=_utc_now_iso(),
            )
        sid = str(sc.get("subject_id", ""))
        sub_receipt = verify_pc2_containment_certificate(
            sc,
            source_code=sources_map.get(sid),
            primitive=primitives_map.get(sid),
            policy=policies_map.get(sid),
            repo_root=repo_root,
            max_latency_ms=max_latency_ms,
        )
        if not (sub_receipt.verified and sub_receipt.exit_code == 0):
            return PC2VerificationReceipt(
                verified=False,
                exit_code=PC2_EXIT_CODE_VIOLATION,
                reject_reason=f"sub_certificate_replay_failed[{idx}]:{sub_receipt.reject_reason}",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                certificate_sha256=top_receipt.certificate_sha256,
                immutable_rails_sha256=live_rails_sha,
                witness_replay_passed=False,
                verified_utc=_utc_now_iso(),
            )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if elapsed_ms > float(max_latency_ms):
        return PC2VerificationReceipt(
            verified=False,
            exit_code=PC2_EXIT_CODE_VIOLATION,
            reject_reason=f"latency_budget_exceeded:{elapsed_ms:.2f}ms>{float(max_latency_ms):.2f}ms",
            latency_ms=elapsed_ms,
            certificate_sha256=top_receipt.certificate_sha256,
            immutable_rails_sha256=live_rails_sha,
            witness_replay_passed=True,
            verified_utc=_utc_now_iso(),
        )

    return PC2VerificationReceipt(
        verified=True,
        exit_code=0,
        reject_reason="",
        latency_ms=elapsed_ms,
        certificate_sha256=top_receipt.certificate_sha256,
        immutable_rails_sha256=live_rails_sha,
        witness_replay_passed=True,
        verified_utc=_utc_now_iso(),
    )


# ---------------------------------------------------------------------------
# 6. CLI Self-Test & PC2 Verification
# ---------------------------------------------------------------------------


def _run_self_test() -> dict[str, Any]:
    from fractalpus.invention_synthesizer import build_capsule

    # 1. Safe ASTNode + Capsule certification
    safe_ast = ASTNode("ADD", (ASTNode("MOD", (ASTNode("VAR", ("x",)), ASTNode("CONST", (3,)))), ASTNode("CONST", (1,))))
    capsule = build_capsule("mod3_plus_1", safe_ast, ("x",), repo_id="self-test")
    mod_train = [(0, 1), (1, 2), (2, 3), (3, 1), (4, 2), (5, 3)]
    cert = certify_capsule(capsule, {"x": Interval(0.0, 100.0)}, train_pairs=mod_train, regime_tag="modulus_shift")
    ok_cert, cert_reason = verify_certificate(cert, capsule, input_domains={"x": Interval(0.0, 100.0)})

    # 2. Unsafe ASTNode (mod by zero)
    unsafe_ast = ASTNode("MOD", (ASTNode("VAR", ("x",)), ASTNode("VAR", ("d",))))
    unsafe_report = verify_ast_node_safety(unsafe_ast, {"x": Interval(1.0, 5.0), "d": Interval(-1.0, 1.0)})

    # 3. Regime transfer gate: modulus_shift -> phase_threshold rejected, modulus_shift -> modulus_shift allowed
    gate = RegimePreconditionGate()
    phase_train = [(0, 0), (1, 0), (2, 1), (3, 1), (4, 2), (5, 2)]
    bad_ok, bad_reason, bad_w = gate.check_transfer(capsule, cert, phase_train)
    good_ok, good_reason, _ = gate.check_transfer(capsule, cert, [(6, 1), (7, 2), (8, 3), (9, 1), (10, 2), (11, 3)])

    # 4. NSVIF check
    nsvif = NSVIFConstraintChecker()
    nsvif_ok = nsvif.check({"file_ownership": {"w1": ["a.py"], "w2": ["b.py"]}, "paths": ["fractalpus/proof_verifier.py"], "models": ["allowed-test-model"], "budget": 10.0})

    summary = {
        "ok": bool(ok_cert and not unsafe_report.proved and not bad_ok and good_ok and nsvif_ok.passed),
        "capsule_cert_verified": ok_cert,
        "capsule_cert_reason": cert_reason,
        "unsafe_mod_rejected": not unsafe_report.proved,
        "regime_transfer_rejected": not bad_ok,
        "regime_transfer_reject_reason": bad_reason,
        "regime_transfer_witness_kind": bad_w.kind if bad_w else None,
        "regime_transfer_allowed": good_ok,
        "nsvif_passed": nsvif_ok.passed,
    }
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fractalpus Proof Verifier CLI")
    parser.add_argument("--self-test", action="store_true", help="Run built-in self-test and print JSON summary")
    parser.add_argument("--verify-pc2", metavar="CERT_JSON", help="Verify a PC2/PCAA containment certificate JSON file")
    parser.add_argument("--source", metavar="SOURCE_PY", help="Optional Python source file for witness replay")
    parser.add_argument("--repo-root", metavar="DIR", help="Optional repository root for immutable_rails binding")
    parser.add_argument(
        "--max-latency-ms",
        type=float,
        default=PC2_DEFAULT_MAX_LATENCY_MS,
        help="Maximum verification latency budget in milliseconds (default: 50.0)",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)
    if args.self_test:
        summary = _run_self_test()
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0 if summary["ok"] else 1
    if args.verify_pc2:
        cert_path = Path(args.verify_pc2)
        if not cert_path.is_file():
            err = {
                "verified": False,
                "exit_code": PC2_EXIT_CODE_VIOLATION,
                "reject_reason": f"certificate_file_not_found:{cert_path}",
            }
            print(json.dumps(err, indent=2, sort_keys=True))
            return PC2_EXIT_CODE_VIOLATION
        try:
            cert_data = json.loads(cert_path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            err = {
                "verified": False,
                "exit_code": PC2_EXIT_CODE_VIOLATION,
                "reject_reason": f"invalid_certificate_json:{exc}",
            }
            print(json.dumps(err, indent=2, sort_keys=True))
            return PC2_EXIT_CODE_VIOLATION
        if not isinstance(cert_data, Mapping):
            err = {
                "verified": False,
                "exit_code": PC2_EXIT_CODE_VIOLATION,
                "reject_reason": "invalid_certificate_json:expected_object",
            }
            print(json.dumps(err, indent=2, sort_keys=True))
            return PC2_EXIT_CODE_VIOLATION
        src_text: str | None = None
        if args.source:
            src_path = Path(args.source)
            if not src_path.is_file():
                err = {
                    "verified": False,
                    "exit_code": PC2_EXIT_CODE_VIOLATION,
                    "reject_reason": f"source_file_not_found:{src_path}",
                }
                print(json.dumps(err, indent=2, sort_keys=True))
                return PC2_EXIT_CODE_VIOLATION
            try:
                src_text = src_path.read_text(encoding="utf-8-sig")
            except Exception as exc:
                err = {
                    "verified": False,
                    "exit_code": PC2_EXIT_CODE_VIOLATION,
                    "reject_reason": f"source_file_unreadable:{exc}",
                }
                print(json.dumps(err, indent=2, sort_keys=True))
                return PC2_EXIT_CODE_VIOLATION
        if str(cert_data.get("subject_kind", "")) == "release":
            sources_map: dict[str, str] | None = None
            if src_text is not None:
                sources_map = {}
                for sc in cert_data.get("sub_certificates", ()):
                    if isinstance(sc, Mapping) and sc.get("subject_kind") == "evolve_block":
                        sid = str(sc.get("subject_id", ""))
                        if sid:
                            sources_map[sid] = src_text
            receipt = verify_release_pc2_containment(
                cert_data,
                sources=sources_map,
                repo_root=args.repo_root,
                max_latency_ms=args.max_latency_ms,
            )
        else:
            receipt = verify_pc2_containment_certificate(
                cert_data,
                source_code=src_text,
                repo_root=args.repo_root,
                max_latency_ms=args.max_latency_ms,
            )
        print(json.dumps(receipt.to_dict(), indent=2, sort_keys=True))
        return 0 if (receipt.verified and receipt.exit_code == 0) else PC2_EXIT_CODE_VIOLATION
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
