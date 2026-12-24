"""Pure-stdlib Interval Abstract Interpreter, Proof-Carrying Certificates,
Regime-Precondition Soundness Gate, and NSVIF Constraint Checker.

Zero external dependencies; ``python -I`` compatible.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import math
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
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


class NSVIFConstraintChecker:
    """Checks built-in and declarative NSVIF invariants against an execution context."""

    DEFAULT_BANNED_MODELS = (
        "carbon",
        "neon-xhigh",
        "flash_lite",
        "flash-lite",
        "claude",
        "anthropic",
        "opus",
        "sonnet",
        "haiku",
        "neon-high",
        "neon-medium",
        "neon-low",
        "helium-high",
    )

    def __init__(self, extra_constraints: Sequence[NSVIFConstraint] = ()) -> None:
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
                params={"banned_models": list(self.DEFAULT_BANNED_MODELS)},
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
                banned = {str(m).lower() for m in c.params.get("banned_models", ())}
                for m in models:
                    if str(m).lower() in banned:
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
# 5. CLI Self-Test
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
    nsvif_ok = nsvif.check({"file_ownership": {"w1": ["a.py"], "w2": ["b.py"]}, "paths": ["fractalpus/proof_verifier.py"], "models": ["gemini-helium-low"], "budget": 10.0})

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
    args = parser.parse_args(argv)
    if args.self_test:
        summary = _run_self_test()
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0 if summary["ok"] else 1
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
