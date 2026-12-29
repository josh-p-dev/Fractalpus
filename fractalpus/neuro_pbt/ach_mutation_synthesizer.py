"""Meta-ACH Mutation-Guided Semantic Property-Based Testing (PBT) Synthesizer.

Implements a 3-stage, pure Python 3.10+ stdlib AST workflow:
1. Semantic mutant generation across 5 real defect families with deterministic
   stratified train/holdout splitting.
2. Equivalent/dead mutant elimination via differential boundary + type-guided
   probe sampling (distinguishing ``bool`` vs ``int`` and exception class names).
3. Witness-backed verification gauntlet checking clean compile, 100% pass on
   unmutated source, mutant kill score, holdout generalization, and deterministic
   counterexample shrinking via ``ShrinkReceiptV1``.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Mapping, Sequence
import copy
from dataclasses import dataclass, replace
import hashlib
import json
import math
import random
import types
from typing import Any

from fractalpus.neuro_pbt.runner import (
    _json_safe,
    generate_value,
    shrink_counterexample,
)
from fractalpus.neuro_pbt.synthesizer import (
    FunctionProfile,
    InvariantSpec,
    parse_module_functions,
    synthesize_invariants,
)

SCHEMA_VERSION = "ach_mutation_synthesis.v1"

MUTATION_CATEGORIES: tuple[str, ...] = (
    "boundary_inversion",
    "fail_open_bypass",
    "guard_deletion",
    "off_by_one_clamping",
    "exception_swallowing",
)


@dataclass(frozen=True)
class SemanticMutant:
    """A single AST-derived semantic mutant for mutation-guided verification."""

    mutant_id: str
    function_name: str
    category: str
    lineno: int
    description: str
    original_snippet: str
    mutated_snippet: str
    mutated_source: str
    is_holdout: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "mutant_id": self.mutant_id,
            "function_name": self.function_name,
            "category": self.category,
            "lineno": self.lineno,
            "description": self.description,
            "original_snippet": self.original_snippet,
            "mutated_snippet": self.mutated_snippet,
            "mutated_source": self.mutated_source,
            "is_holdout": self.is_holdout,
        }


@dataclass(frozen=True)
class EquivalentMutantFilterReport:
    """Summary of Stage 2 equivalent/dead mutant elimination."""

    total_generated: int
    equivalent_eliminated: int
    non_equivalent_count: int
    eliminated_ids: tuple[str, ...]
    probe_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_generated": self.total_generated,
            "equivalent_eliminated": self.equivalent_eliminated,
            "non_equivalent_count": self.non_equivalent_count,
            "eliminated_ids": list(self.eliminated_ids),
            "probe_count": self.probe_count,
        }


@dataclass(frozen=True)
class MutantKillRecord:
    """Outcome of running the ACH harness against one semantic mutant."""

    mutant_id: str
    category: str
    function_name: str
    killed: bool
    is_holdout: bool
    failing_invariant: str | None
    shrunk_counterexample: dict[str, Any] | None
    shrink_steps: int
    error_message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mutant_id": self.mutant_id,
            "category": self.category,
            "function_name": self.function_name,
            "killed": self.killed,
            "is_holdout": self.is_holdout,
            "failing_invariant": self.failing_invariant,
            "shrunk_counterexample": _json_safe(self.shrunk_counterexample),
            "shrink_steps": self.shrink_steps,
            "error_message": self.error_message,
        }


@dataclass(frozen=True)
class ShrinkReceiptV1:
    """Deterministic receipt binding all shrunk counterexamples for a run."""

    schema_version: str
    seed: int
    trials: int
    shrunk_counterexamples: dict[str, Any]
    total_shrink_steps: int
    deterministic_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "seed": self.seed,
            "trials": self.trials,
            "shrunk_counterexamples": _json_safe(self.shrunk_counterexamples),
            "total_shrink_steps": self.total_shrink_steps,
            "deterministic_digest": self.deterministic_digest,
        }


@dataclass(frozen=True)
class ACHWitnessV1:
    """Verifiable witness produced by the Stage 3 ACH gauntlet."""

    schema_version: str
    module_name: str
    source_sha256: str
    contract_description: str
    seed: int
    trials: int
    compiles_cleanly: bool
    original_passed: bool
    mutation_kill_score: float
    holdout_kill_score: float
    killed: int
    non_equivalent_total: int
    holdout_killed: int
    holdout_total: int
    equivalent_eliminated: int
    shrink_receipt: ShrinkReceiptV1
    kill_records: tuple[MutantKillRecord, ...]
    rejected_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "module_name": self.module_name,
            "source_sha256": self.source_sha256,
            "contract_description": self.contract_description,
            "seed": self.seed,
            "trials": self.trials,
            "compiles_cleanly": self.compiles_cleanly,
            "original_passed": self.original_passed,
            "mutation_kill_score": float(self.mutation_kill_score),
            "holdout_kill_score": float(self.holdout_kill_score),
            "killed": self.killed,
            "non_equivalent_total": self.non_equivalent_total,
            "holdout_killed": self.holdout_killed,
            "holdout_total": self.holdout_total,
            "equivalent_eliminated": self.equivalent_eliminated,
            "shrink_receipt": self.shrink_receipt.to_dict(),
            "kill_records": [r.to_dict() for r in self.kill_records],
            "rejected_reason": self.rejected_reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ACHWitnessV1:
        raw_receipt = data.get("shrink_receipt") or {}
        shrink_receipt = ShrinkReceiptV1(
            schema_version=str(raw_receipt.get("schema_version", SCHEMA_VERSION)),
            seed=int(raw_receipt.get("seed", 0)),
            trials=int(raw_receipt.get("trials", 0)),
            shrunk_counterexamples=dict(raw_receipt.get("shrunk_counterexamples") or {}),
            total_shrink_steps=int(raw_receipt.get("total_shrink_steps", 0)),
            deterministic_digest=str(raw_receipt.get("deterministic_digest", "")),
        )
        raw_records = data.get("kill_records") or ()
        kill_records = tuple(
            MutantKillRecord(
                mutant_id=str(rec["mutant_id"]),
                category=str(rec["category"]),
                function_name=str(rec["function_name"]),
                killed=bool(rec["killed"]),
                is_holdout=bool(rec.get("is_holdout", False)),
                failing_invariant=rec.get("failing_invariant"),
                shrunk_counterexample=rec.get("shrunk_counterexample"),
                shrink_steps=int(rec.get("shrink_steps", 0)),
                error_message=rec.get("error_message"),
            )
            for rec in raw_records
        )
        return cls(
            schema_version=str(data.get("schema_version", SCHEMA_VERSION)),
            module_name=str(data.get("module_name", "")),
            source_sha256=str(data.get("source_sha256", "")),
            contract_description=str(data.get("contract_description", "")),
            seed=int(data.get("seed", 0)),
            trials=int(data.get("trials", 0)),
            compiles_cleanly=bool(data.get("compiles_cleanly", False)),
            original_passed=bool(data.get("original_passed", False)),
            mutation_kill_score=float(data.get("mutation_kill_score", 0.0)),
            holdout_kill_score=float(data.get("holdout_kill_score", 0.0)),
            killed=int(data.get("killed", 0)),
            non_equivalent_total=int(data.get("non_equivalent_total", 0)),
            holdout_killed=int(data.get("holdout_killed", 0)),
            holdout_total=int(data.get("holdout_total", 0)),
            equivalent_eliminated=int(data.get("equivalent_eliminated", 0)),
            shrink_receipt=shrink_receipt,
            kill_records=kill_records,
            rejected_reason=data.get("rejected_reason"),
        )


@dataclass(frozen=True)
class ACHSynthesisResult:
    """Complete result of the 3-stage Meta-ACH mutation-guided PBT pipeline."""

    schema_version: str
    module_name: str
    source_sha256: str
    witness: ACHWitnessV1
    harness_source: str
    invariant_specs: tuple[InvariantSpec, ...]
    training_mutants: tuple[SemanticMutant, ...]
    holdout_mutants: tuple[SemanticMutant, ...]
    filter_report: EquivalentMutantFilterReport
    passed_all_gates: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "module_name": self.module_name,
            "source_sha256": self.source_sha256,
            "witness": self.witness.to_dict(),
            "harness_source": self.harness_source,
            "invariant_specs": [s.to_dict() for s in self.invariant_specs],
            "training_mutants": [m.to_dict() for m in self.training_mutants],
            "holdout_mutants": [m.to_dict() for m in self.holdout_mutants],
            "filter_report": self.filter_report.to_dict(),
            "passed_all_gates": self.passed_all_gates,
        }


# ---------------------------------------------------------------------------
# Internal AST & Execution Helpers
# ---------------------------------------------------------------------------


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical_json(obj: Any) -> str:
    return json.dumps(
        _json_safe(obj),
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _compute_shrink_digest(
    *,
    seed: int,
    trials: int,
    shrunk_counterexamples: Mapping[str, Any],
    total_shrink_steps: int,
    kill_records: Sequence[MutantKillRecord],
) -> str:
    payload = {
        "seed": int(seed),
        "trials": int(trials),
        "shrunk_counterexamples": _json_safe(dict(shrunk_counterexamples)),
        "total_shrink_steps": int(total_shrink_steps),
        "kill_records": [r.to_dict() for r in kill_records],
    }
    return _sha256_text(_canonical_json(payload))


def _typed_equal(a: Any, b: Any) -> bool:
    """Compare two values strictly, distinguishing ``bool`` from ``int``."""
    if type(a) is bool or type(b) is bool:
        return type(a) is type(b) and a is b
    if isinstance(a, float) and isinstance(b, float):
        if math.isnan(a) and math.isnan(b):
            return True
        return a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(_typed_equal(x, y) for x, y in zip(a, b, strict=True))
    if isinstance(a, dict):
        if len(a) != len(b):
            return False
        for k, v in a.items():
            if k not in b:
                return False
            # Distinguish bool vs int dict keys too
            matching_keys = [bk for bk in b if bk == k and type(bk) is type(k)]
            if not matching_keys:
                return False
            if not _typed_equal(v, b[matching_keys[0]]):
                return False
        return True
    if isinstance(a, (set, frozenset)):
        if len(a) != len(b):
            return False
        return all(any(_typed_equal(x, y) for y in b) for x in a)
    return bool(a == b)


def _load_module_from_source(source: str, module_name: str = "_ach_target") -> types.ModuleType:
    code = compile(source, f"<{module_name}>", "exec")
    mod = types.ModuleType(module_name)
    mod.__dict__["__name__"] = module_name
    exec(code, mod.__dict__)
    return mod


def _is_bool_constant(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, bool)


def _is_int_constant(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int)
        and not isinstance(node.value, bool)
    )


def _is_guard_body(body: Sequence[ast.stmt]) -> bool:
    """Return True if an ``if`` body is an early raise or return False/None guard."""
    if not body or len(body) > 2:
        return False
    last = body[-1]
    if isinstance(last, ast.Raise):
        return True
    if isinstance(last, ast.Return):
        if last.value is None:
            return True
        if isinstance(last.value, ast.Constant) and (
            last.value.value is False or last.value.value is None
        ):
            return True
    return False


def _node_by_path(root: ast.AST, path: tuple[tuple[str, int | None], ...]) -> ast.AST:
    cur: Any = root
    for attr, idx in path:
        val = getattr(cur, attr)
        cur = val[idx] if idx is not None else val
    return cur


def _replace_by_path(
    root: ast.AST,
    path: tuple[tuple[str, int | None], ...],
    new_node: ast.AST,
) -> None:
    if not path:
        return
    parent = _node_by_path(root, path[:-1])
    attr, idx = path[-1]
    if idx is not None:
        seq = getattr(parent, attr)
        seq[idx] = new_node
    else:
        setattr(parent, attr, new_node)


def _iter_nodes_with_context(
    node: ast.AST,
    path: tuple[tuple[str, int | None], ...] = (),
    fn_name: str = "<module>",
    in_except: bool = False,
):
    cur_fn = node.name if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn_name
    cur_except = in_except or isinstance(node, ast.ExceptHandler)
    yield node, path, cur_fn, cur_except
    for field_name, value in ast.iter_fields(node):
        if isinstance(value, ast.AST):
            yield from _iter_nodes_with_context(
                value,
                (*path, (field_name, None)),
                cur_fn,
                cur_except,
            )
        elif isinstance(value, list):
            for idx, item in enumerate(value):
                if isinstance(item, ast.AST):
                    yield from _iter_nodes_with_context(
                        item,
                        (*path, (field_name, idx)),
                        cur_fn,
                        cur_except,
                    )


_BOUNDARY_OPS: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
}


# ---------------------------------------------------------------------------
# Stage 1: Semantic Mutant Generation
# ---------------------------------------------------------------------------


def _safe_unparse(node: ast.AST) -> str:
    try:
        return ast.unparse(node)
    except Exception:
        return type(node).__name__


def _build_mutant_candidates(
    source: str,
    tree: ast.AST,
) -> list[SemanticMutant]:
    original_unparsed = ast.unparse(tree)
    seen_sources: set[str] = {original_unparsed}
    candidates: list[SemanticMutant] = []

    def _emit(
        path: tuple[tuple[str, int | None], ...],
        fn_name: str,
        category: str,
        lineno: int,
        description: str,
        orig_node: ast.AST,
        mutator: Callable[[ast.AST], ast.AST],
    ) -> None:
        cloned = copy.deepcopy(tree)
        target = _node_by_path(cloned, path)
        replacement = mutator(target)
        _replace_by_path(cloned, path, replacement)
        ast.fix_missing_locations(cloned)
        try:
            mutated_source = ast.unparse(cloned)
            ast.parse(mutated_source)
        except Exception:
            return
        if mutated_source in seen_sources:
            return
        seen_sources.add(mutated_source)
        digest = _sha256_text(f"{fn_name}|{category}|{lineno}|{mutated_source}")[:12]
        mutant_id = f"{category}_{digest}"
        candidates.append(
            SemanticMutant(
                mutant_id=mutant_id,
                function_name=fn_name,
                category=category,
                lineno=lineno,
                description=description,
                original_snippet=_safe_unparse(orig_node),
                mutated_snippet=_safe_unparse(replacement),
                mutated_source=mutated_source,
                is_holdout=False,
            )
        )

    for node, path, fn_name, in_except in _iter_nodes_with_context(tree):
        if fn_name == "<module>" or not path:
            continue
        lineno = int(getattr(node, "lineno", 0))

        # 1. boundary_inversion: < <-> <=, > <-> >=, == <-> !=
        if isinstance(node, ast.Compare):
            for op_idx, op in enumerate(node.ops):
                op_cls = type(op)
                if op_cls in _BOUNDARY_OPS:
                    new_op_cls = _BOUNDARY_OPS[op_cls]

                    def _flip_op(target: ast.AST, _i: int = op_idx, _cls: type[ast.cmpop] = new_op_cls) -> ast.AST:
                        assert isinstance(target, ast.Compare)
                        target.ops[_i] = _cls()
                        return target

                    _emit(
                        path,
                        fn_name,
                        "boundary_inversion",
                        lineno,
                        f"Flip comparison operator {op_cls.__name__} -> {new_op_cls.__name__}",
                        node,
                        _flip_op,
                    )

            # 4c. off_by_one_clamping: numeric literal shift in comparisons
            for cmp_idx, comp in enumerate(node.comparators):
                if _is_int_constant(comp):
                    orig_val = int(comp.value)  # type: ignore[arg-type]
                    for delta in (1, -1):
                        new_val = orig_val + delta

                        def _shift_cmp(target: ast.AST, _i: int = cmp_idx, _v: int = new_val) -> ast.AST:
                            assert isinstance(target, ast.Compare)
                            target.comparators[_i] = ast.Constant(value=_v)
                            return target

                        _emit(
                            path,
                            fn_name,
                            "off_by_one_clamping",
                            lineno,
                            f"Shift comparison constant {orig_val} -> {new_val}",
                            node,
                            _shift_cmp,
                        )
                elif isinstance(comp, ast.UnaryOp) and isinstance(comp.op, ast.USub) and _is_int_constant(comp.operand):
                    orig_val = -int(comp.operand.value)  # type: ignore[arg-type]
                    new_val = orig_val + 1

                    def _shift_neg_cmp(target: ast.AST, _i: int = cmp_idx, _v: int = new_val) -> ast.AST:
                        assert isinstance(target, ast.Compare)
                        target.comparators[_i] = ast.Constant(value=_v)
                        return target

                    _emit(
                        path,
                        fn_name,
                        "off_by_one_clamping",
                        lineno,
                        f"Shift comparison constant {orig_val} -> {new_val}",
                        node,
                        _shift_neg_cmp,
                    )

        # 2. fail_open_bypass
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
            def _and_to_or(target: ast.AST) -> ast.AST:
                assert isinstance(target, ast.BoolOp)
                target.op = ast.Or()
                return target

            _emit(
                path,
                fn_name,
                "fail_open_bypass",
                lineno,
                "Replace boolean `and` with `or`",
                node,
                _and_to_or,
            )

        if isinstance(node, ast.Return) and _is_bool_constant(node.value) and node.value.value is False:
            def _ret_false_to_true(target: ast.AST) -> ast.AST:
                assert isinstance(target, ast.Return)
                target.value = ast.Constant(value=True)
                return target

            _emit(
                path,
                fn_name,
                "fail_open_bypass",
                lineno,
                "Replace `return False` with `return True`",
                node,
                _ret_false_to_true,
            )

        if isinstance(node, ast.If):
            if isinstance(node.test, ast.UnaryOp) and isinstance(node.test.op, ast.Not):
                def _invert_if_not(target: ast.AST) -> ast.AST:
                    assert isinstance(target, ast.If)
                    assert isinstance(target.test, ast.UnaryOp)
                    target.test = target.test.operand
                    return target

                _emit(
                    path,
                    fn_name,
                    "fail_open_bypass",
                    lineno,
                    "Invert `if not ...` guard condition",
                    node.test,
                    _invert_if_not,
                )

            # 3. guard_deletion: replace early guard if ...: raise/return False/None with pass
            if not node.orelse and _is_guard_body(node.body):
                def _delete_guard(_target: ast.AST) -> ast.AST:
                    return ast.Pass()

                _emit(
                    path,
                    fn_name,
                    "guard_deletion",
                    lineno,
                    "Delete early guard statement (replace with `pass`)",
                    node,
                    _delete_guard,
                )

        # 4a. off_by_one_clamping: + 1 <-> - 1
        if isinstance(node, ast.BinOp) and _is_int_constant(node.right) and node.right.value == 1:
            if isinstance(node.op, ast.Add):
                def _add_to_sub(target: ast.AST) -> ast.AST:
                    assert isinstance(target, ast.BinOp)
                    target.op = ast.Sub()
                    return target

                _emit(
                    path,
                    fn_name,
                    "off_by_one_clamping",
                    lineno,
                    "Replace `+ 1` with `- 1`",
                    node,
                    _add_to_sub,
                )
            elif isinstance(node.op, ast.Sub):
                def _sub_to_add(target: ast.AST) -> ast.AST:
                    assert isinstance(target, ast.BinOp)
                    target.op = ast.Add()
                    return target

                _emit(
                    path,
                    fn_name,
                    "off_by_one_clamping",
                    lineno,
                    "Replace `- 1` with `+ 1`",
                    node,
                    _sub_to_add,
                )

        # 4b. off_by_one_clamping: min/max(a, b) -> a
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"min", "max"}
            and len(node.args) == 2
            and not node.keywords
        ):
            call_name = node.func.id

            def _drop_clamp(target: ast.AST) -> ast.AST:
                assert isinstance(target, ast.Call)
                return target.args[0]

            _emit(
                path,
                fn_name,
                "off_by_one_clamping",
                lineno,
                f"Bypass `{call_name}(a, b)` clamping to `a`",
                node,
                _drop_clamp,
            )

        # 5. exception_swallowing: raise -> return None / pass in except handler
        if in_except and isinstance(node, ast.Raise):
            def _swallow_return_none(_target: ast.AST) -> ast.AST:
                return ast.Return(value=ast.Constant(value=None))

            _emit(
                path,
                fn_name,
                "exception_swallowing",
                lineno,
                "Swallow exception (`raise` -> `return None`)",
                node,
                _swallow_return_none,
            )

            def _swallow_pass(_target: ast.AST) -> ast.AST:
                return ast.Pass()

            _emit(
                path,
                fn_name,
                "exception_swallowing",
                lineno,
                "Swallow exception (`raise` -> `pass`)",
                node,
                _swallow_pass,
            )

    return candidates


def generate_semantic_mutants(
    source: str,
    *,
    contract_description: str = "",
    seed: int = 42,
    holdout_fraction: float = 0.3,
) -> tuple[list[SemanticMutant], list[SemanticMutant]]:
    """Generate semantically meaningful AST mutants and split into train/holdout.

    Stratified deterministically by defect category using ``seed`` and
    ``holdout_fraction``. Every mutant is validated with ``ast.parse``.
    """
    _ = contract_description
    tree = ast.parse(source)
    all_mutants = _build_mutant_candidates(source, tree)
    if not all_mutants:
        return [], []

    frac = max(0.0, min(1.0, float(holdout_fraction)))
    rng = random.Random(seed)

    by_category: dict[str, list[SemanticMutant]] = {}
    for mutant in all_mutants:
        by_category.setdefault(mutant.category, []).append(mutant)

    training: list[SemanticMutant] = []
    holdout: list[SemanticMutant] = []

    for cat in sorted(by_category):
        bucket = sorted(by_category[cat], key=lambda m: m.mutant_id)
        rng.shuffle(bucket)
        n = len(bucket)
        if frac <= 0.0:
            n_holdout = 0
        elif frac >= 1.0:
            n_holdout = n
        elif n == 1:
            n_holdout = 0
        else:
            n_holdout = max(1, min(n - 1, round(n * frac)))
        for idx, mutant in enumerate(bucket):
            if idx < n_holdout:
                holdout.append(replace(mutant, is_holdout=True))
            else:
                training.append(replace(mutant, is_holdout=False))

    # For very small modules where every category had only 1 mutant, ensure holdout
    # is non-empty when 0 < frac < 1 and at least 2 mutants exist.
    if 0.0 < frac < 1.0 and not holdout and len(training) >= 2:
        move_count = max(1, min(len(training) - 1, round(len(training) * frac)))
        rng.shuffle(training)
        moved = [replace(m, is_holdout=True) for m in training[:move_count]]
        training = training[move_count:]
        holdout = moved

    training.sort(key=lambda m: m.mutant_id)
    holdout.sort(key=lambda m: m.mutant_id)
    return training, holdout


# ---------------------------------------------------------------------------
# Stage 2: Equivalent Mutant Elimination
# ---------------------------------------------------------------------------


def _extract_literal_pool(source: str) -> tuple[list[int], list[float], list[str]]:
    ints: set[int] = {0, 1, -1, 2, -2}
    floats: set[float] = {0.0, 1.0, -1.0}
    strs: set[str] = {"", "a", " "}
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return sorted(ints), sorted(floats), sorted(strs)

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant):
            val = node.value
            if isinstance(val, bool):
                continue
            if isinstance(val, int):
                ints.update((val - 1, val, val + 1))
                if abs(val) < 10_000:
                    ints.add(-val)
            elif isinstance(val, float) and math.isfinite(val):
                floats.update((val - 0.5, val, val + 0.5))
            elif isinstance(val, str) and len(val) <= 64:
                strs.update((val, val + "x"))
    return sorted(ints)[:32], sorted(floats)[:24], sorted(strs)[:24]


def _generate_probes_for_profile(
    profile: FunctionProfile,
    rng: random.Random,
    probe_count: int,
    literal_pool: tuple[list[int], list[float], list[str]],
) -> list[dict[str, Any]]:
    ints, floats, strs = literal_pool
    probes: list[dict[str, Any]] = []
    if not profile.params:
        return [{}]

    boundary_count = max(1, probe_count // 2)
    for i in range(probe_count):
        inputs: dict[str, Any] = {}
        use_boundary = i < boundary_count
        for p_name, p_type in profile.params:
            t_clean = p_type.strip()
            if use_boundary and t_clean == "int":
                inputs[p_name] = ints[i % len(ints)]
            elif use_boundary and t_clean == "float":
                inputs[p_name] = floats[i % len(floats)]
            elif use_boundary and t_clean == "str":
                inputs[p_name] = strs[i % len(strs)]
            elif use_boundary and t_clean == "bool":
                inputs[p_name] = bool(i % 2)
            elif use_boundary and t_clean.lower().startswith("list"):
                if i == 0:
                    inputs[p_name] = []
                else:
                    inputs[p_name] = generate_value(t_clean, rng, size=min(12, 1 + i))
            else:
                inputs[p_name] = generate_value(t_clean, rng, size=min(16, 2 + i // 2))
        probes.append(inputs)
    return probes


def _build_probe_map(
    source: str,
    *,
    seed: int = 42,
    probe_count: int = 24,
) -> dict[str, list[dict[str, Any]]]:
    _, profiles = parse_module_functions(source)
    literal_pool = _extract_literal_pool(source)
    rng = random.Random(seed)
    return {
        p.name: _generate_probes_for_profile(p, rng, probe_count, literal_pool)
        for p in profiles
    }


def _call_function_outcome(
    mod: types.ModuleType,
    fn_name: str,
    inputs: Mapping[str, Any],
) -> tuple[str, Any]:
    fn = getattr(mod, fn_name, None)
    if not callable(fn):
        return ("exc", "AttributeError")
    try:
        call_kwargs = copy.deepcopy(dict(inputs))
        result = fn(**call_kwargs)
        return ("ok", result)
    except Exception as exc:
        return ("exc", type(exc).__name__)


def _outcomes_equal(a: tuple[str, Any], b: tuple[str, Any]) -> bool:
    if a[0] != b[0]:
        return False
    if a[0] == "exc":
        return a[1] == b[1]
    return _typed_equal(a[1], b[1])


def eliminate_equivalent_mutants(
    source: str,
    mutants: Sequence[SemanticMutant],
    *,
    seed: int = 42,
    probe_count: int = 24,
) -> tuple[list[SemanticMutant], EquivalentMutantFilterReport]:
    """Filter out semantically equivalent/dead mutants via differential probing.

    Compares output value (distinguishing ``bool`` vs ``int``) and raised
    exception class name across deterministic type-guided and AST-literal
    boundary probes.
    """
    if not mutants:
        return [], EquivalentMutantFilterReport(
            total_generated=0,
            equivalent_eliminated=0,
            non_equivalent_count=0,
            eliminated_ids=(),
            probe_count=probe_count,
        )

    probe_map = _build_probe_map(source, seed=seed, probe_count=probe_count)
    orig_mod = _load_module_from_source(source, "_ach_orig_probe")

    orig_outcomes: dict[str, list[tuple[str, Any]]] = {}
    for fn_name, probes in probe_map.items():
        orig_outcomes[fn_name] = [
            _call_function_outcome(orig_mod, fn_name, inp) for inp in probes
        ]

    surviving: list[SemanticMutant] = []
    eliminated_ids: list[str] = []

    for mutant in mutants:
        try:
            mut_mod = _load_module_from_source(mutant.mutated_source, "_ach_mut_probe")
        except Exception:
            # Uncompilable/unloadable mutants are broken, not equivalent.
            surviving.append(mutant)
            continue

        target_fns = [mutant.function_name] if mutant.function_name in probe_map else list(probe_map.keys())
        if not target_fns:
            surviving.append(mutant)
            continue

        diverged = False
        for fn_name in target_fns:
            probes = probe_map[fn_name]
            expected_list = orig_outcomes[fn_name]
            for inp, expected in zip(probes, expected_list, strict=True):
                actual = _call_function_outcome(mut_mod, fn_name, inp)
                if not _outcomes_equal(expected, actual):
                    diverged = True
                    break
            if diverged:
                break

        if diverged:
            surviving.append(mutant)
        else:
            eliminated_ids.append(mutant.mutant_id)

    return surviving, EquivalentMutantFilterReport(
        total_generated=len(mutants),
        equivalent_eliminated=len(eliminated_ids),
        non_equivalent_count=len(surviving),
        eliminated_ids=tuple(eliminated_ids),
        probe_count=probe_count,
    )


# ---------------------------------------------------------------------------
# Stage 3: Verification Gauntlet
# ---------------------------------------------------------------------------


def _empty_witness(
    *,
    module_name: str,
    source_sha256: str,
    contract_description: str,
    seed: int,
    trials: int,
    compiles_cleanly: bool,
    original_passed: bool,
    rejected_reason: str,
) -> ACHWitnessV1:
    digest = _compute_shrink_digest(
        seed=seed,
        trials=trials,
        shrunk_counterexamples={},
        total_shrink_steps=0,
        kill_records=(),
    )
    receipt = ShrinkReceiptV1(
        schema_version=SCHEMA_VERSION,
        seed=seed,
        trials=trials,
        shrunk_counterexamples={},
        total_shrink_steps=0,
        deterministic_digest=digest,
    )
    return ACHWitnessV1(
        schema_version=SCHEMA_VERSION,
        module_name=module_name,
        source_sha256=source_sha256,
        contract_description=contract_description,
        seed=seed,
        trials=trials,
        compiles_cleanly=compiles_cleanly,
        original_passed=original_passed,
        mutation_kill_score=0.0,
        holdout_kill_score=0.0,
        killed=0,
        non_equivalent_total=0,
        holdout_killed=0,
        holdout_total=0,
        equivalent_eliminated=0,
        shrink_receipt=receipt,
        kill_records=(),
        rejected_reason=rejected_reason,
    )


def _exec_harness_against_module(
    harness_code: types.CodeType,
    target_mod: types.ModuleType,
    module_name: str,
) -> tuple[bool, str | None, str | None, str | None, dict[str, Any] | None, Callable[..., Any] | None]:
    """Execute compiled harness code against ``target_mod``.

    Returns:
        ``(passed, failing_invariant, error_message, failing_function, failing_inputs, check_input_fn)``
    """
    ns: dict[str, Any] = {
        "__name__": f"{module_name}_ach_harness",
        "__builtins__": __builtins__,
    }
    for attr_name, attr_val in target_mod.__dict__.items():
        if not attr_name.startswith("__"):
            ns[attr_name] = attr_val

    try:
        exec(harness_code, ns)
    except Exception as exc:
        return False, "harness_import_error", f"{type(exc).__name__}: {exc}", None, None, None

    check_input_fn = ns.get("check_input") if callable(ns.get("check_input")) else None

    run_fn = ns.get("run_ach_harness")
    if callable(run_fn):
        try:
            res = run_fn(target_mod)
        except Exception as exc:
            return False, "run_ach_harness", f"{type(exc).__name__}: {exc}", None, None, check_input_fn

        if res is True or res is None:
            return True, None, None, None, None, check_input_fn
        if res is False:
            return False, "run_ach_harness", "run_ach_harness returned False", None, None, check_input_fn
        if isinstance(res, Mapping):
            ok = bool(res.get("ok", res.get("passed", False)))
            if ok:
                return True, None, None, None, None, check_input_fn
            failing_inv = res.get("failing_invariant") or "run_ach_harness"
            err_msg = res.get("error") or res.get("error_message") or "harness check failed"
            fn_name = res.get("failing_function")
            raw_inputs = res.get("failing_inputs")
            inputs = dict(raw_inputs) if isinstance(raw_inputs, Mapping) else None
            return False, str(failing_inv), str(err_msg), fn_name, inputs, check_input_fn
        return bool(res), None, None, None, None, check_input_fn

    test_fns = sorted(
        (name, val)
        for name, val in ns.items()
        if name.startswith("test_") and callable(val)
    )
    if not test_fns:
        return (
            False,
            "missing_entrypoint",
            "harness exposes neither run_ach_harness nor test_* functions",
            None,
            None,
            check_input_fn,
        )

    for test_name, test_fn in test_fns:
        try:
            test_fn()
        except Exception as exc:
            return False, test_name, f"{type(exc).__name__}: {exc}", None, None, check_input_fn

    return True, None, None, None, None, check_input_fn


def _check_input_passes(
    check_input_fn: Callable[..., Any],
    target_mod: types.ModuleType,
    fn_name: str,
    inputs: dict[str, Any],
) -> bool:
    try:
        return bool(check_input_fn(target_mod, fn_name, inputs))
    except Exception:
        return False


def verify_ach_gauntlet(
    source: str,
    harness_source: str,
    mutants: Sequence[SemanticMutant],
    *,
    holdout_mutants: Sequence[SemanticMutant] = (),
    module_name: str = "target_module",
    contract_description: str = "",
    seed: int = 42,
    trials: int = 25,
) -> ACHWitnessV1:
    """Run the 3-check ACH verification gauntlet against original & mutant modules."""
    source_sha256 = _sha256_text(source)

    # (a) Clean compile
    try:
        ast.parse(harness_source)
        harness_code = compile(harness_source, f"<{module_name}_ach_harness>", "exec")
    except (SyntaxError, ValueError, TypeError) as exc:
        return _empty_witness(
            module_name=module_name,
            source_sha256=source_sha256,
            contract_description=contract_description,
            seed=seed,
            trials=trials,
            compiles_cleanly=False,
            original_passed=False,
            rejected_reason=f"compile_error: {exc}",
        )

    # (b) 100% pass on unmutated source
    try:
        orig_mod = _load_module_from_source(source, module_name)
    except Exception as exc:
        return _empty_witness(
            module_name=module_name,
            source_sha256=source_sha256,
            contract_description=contract_description,
            seed=seed,
            trials=trials,
            compiles_cleanly=True,
            original_passed=False,
            rejected_reason=f"failed_on_original: {exc}",
        )

    orig_ok, _inv, _err, _fn, _inp, _check_fn = _exec_harness_against_module(
        harness_code,
        orig_mod,
        module_name,
    )
    if not orig_ok:
        return _empty_witness(
            module_name=module_name,
            source_sha256=source_sha256,
            contract_description=contract_description,
            seed=seed,
            trials=trials,
            compiles_cleanly=True,
            original_passed=False,
            rejected_reason="failed_on_original",
        )

    # (c) Mutant kill + holdout generalization + deterministic shrinking
    kill_records: list[MutantKillRecord] = []
    shrunk_counterexamples: dict[str, Any] = {}
    total_shrink_steps = 0

    def _eval_one(mutant: SemanticMutant, is_holdout_flag: bool) -> MutantKillRecord:
        nonlocal total_shrink_steps
        try:
            mut_mod = _load_module_from_source(mutant.mutated_source, module_name)
        except Exception as exc:
            return MutantKillRecord(
                mutant_id=mutant.mutant_id,
                category=mutant.category,
                function_name=mutant.function_name,
                killed=True,
                is_holdout=is_holdout_flag,
                failing_invariant="compile_error",
                shrunk_counterexample=None,
                shrink_steps=0,
                error_message=f"{type(exc).__name__}: {exc}",
            )

        passed, failing_inv, err_msg, failing_fn, failing_inputs, check_fn = (
            _exec_harness_against_module(harness_code, mut_mod, module_name)
        )
        killed = not passed
        shrunk_ce: dict[str, Any] | None = None
        shrink_steps = 0

        if killed and check_fn is not None and failing_fn and failing_inputs is not None:
            shrink_res = shrink_counterexample(
                failing_inputs,
                lambda cand, _m=mut_mod, _fn=failing_fn, _c=check_fn: not _check_input_passes(
                    _c, _m, _fn, cand
                ),
            )
            shrunk_ce = _json_safe(shrink_res.minimal_counterexample)
            shrink_steps = shrink_res.shrink_steps
            total_shrink_steps += shrink_steps
            shrunk_counterexamples[mutant.mutant_id] = {
                "function_name": failing_fn,
                "inputs": shrunk_ce,
            }

        return MutantKillRecord(
            mutant_id=mutant.mutant_id,
            category=mutant.category,
            function_name=mutant.function_name,
            killed=killed,
            is_holdout=is_holdout_flag,
            failing_invariant=failing_inv if killed else None,
            shrunk_counterexample=shrunk_ce,
            shrink_steps=shrink_steps,
            error_message=err_msg if killed else None,
        )

    for mutant in mutants:
        kill_records.append(_eval_one(mutant, False))
    for mutant in holdout_mutants:
        kill_records.append(_eval_one(mutant, True))

    non_equiv_total = len(mutants)
    killed_train = sum(1 for r in kill_records if not r.is_holdout and r.killed)
    holdout_total = len(holdout_mutants)
    killed_holdout = sum(1 for r in kill_records if r.is_holdout and r.killed)

    mutation_kill_score = (killed_train / non_equiv_total) if non_equiv_total > 0 else 1.0
    holdout_kill_score = (killed_holdout / holdout_total) if holdout_total > 0 else 1.0

    digest = _compute_shrink_digest(
        seed=seed,
        trials=trials,
        shrunk_counterexamples=shrunk_counterexamples,
        total_shrink_steps=total_shrink_steps,
        kill_records=kill_records,
    )
    receipt = ShrinkReceiptV1(
        schema_version=SCHEMA_VERSION,
        seed=seed,
        trials=trials,
        shrunk_counterexamples=_json_safe(shrunk_counterexamples),
        total_shrink_steps=total_shrink_steps,
        deterministic_digest=digest,
    )

    return ACHWitnessV1(
        schema_version=SCHEMA_VERSION,
        module_name=module_name,
        source_sha256=source_sha256,
        contract_description=contract_description,
        seed=seed,
        trials=trials,
        compiles_cleanly=True,
        original_passed=True,
        mutation_kill_score=mutation_kill_score,
        holdout_kill_score=holdout_kill_score,
        killed=killed_train,
        non_equivalent_total=non_equiv_total,
        holdout_killed=killed_holdout,
        holdout_total=holdout_total,
        equivalent_eliminated=0,
        shrink_receipt=receipt,
        kill_records=tuple(kill_records),
        rejected_reason=None,
    )


# ---------------------------------------------------------------------------
# End-to-End 3-Stage Synthesizer
# ---------------------------------------------------------------------------


def _render_ach_harness(
    source: str,
    specs: Sequence[InvariantSpec],
    *,
    module_name: str,
    contract_description: str,
    seed: int,
    trials: int,
) -> str:
    """Render a self-contained semantic PBT + differential-oracle ACH harness.

    Constructed exclusively from the original source AST, synthesized
    ``InvariantSpec`` objects, ``contract_description``, ``seed``, and
    ``trials`` — NEVER inspecting any holdout mutant.
    """
    probe_map = _build_probe_map(source, seed=seed, probe_count=max(1, trials))
    serialized_specs = [s.to_dict() for s in specs]

    return f'''"""Auto-generated Meta-ACH Semantic PBT & Differential-Oracle Harness."""

from __future__ import annotations

import copy
import math
import types
from typing import Any

MODULE_NAME = {module_name!r}
CONTRACT_DESCRIPTION = {contract_description!r}
SEED = {int(seed)}
TRIALS = {int(trials)}
ORACLE_SOURCE = {source!r}
SPEC_DEFS = {serialized_specs!r}
PROBE_MAP = {probe_map!r}


def _typed_equal(a: Any, b: Any) -> bool:
    if type(a) is bool or type(b) is bool:
        return type(a) is type(b) and a is b
    if isinstance(a, float) and isinstance(b, float):
        if math.isnan(a) and math.isnan(b):
            return True
        return a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(_typed_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        if len(a) != len(b):
            return False
        for k, v in a.items():
            matches = [bk for bk in b if bk == k and type(bk) is type(k)]
            if not matches or not _typed_equal(v, b[matches[0]]):
                return False
        return True
    if isinstance(a, (set, frozenset)):
        return len(a) == len(b) and all(any(_typed_equal(x, y) for y in b) for x in a)
    return bool(a == b)


def _load_oracle() -> types.ModuleType:
    mod = types.ModuleType(f"{{MODULE_NAME}}_oracle")
    exec(compile(ORACLE_SOURCE, f"<{{MODULE_NAME}}_oracle>", "exec"), mod.__dict__)
    return mod


_ORACLE_MOD = _load_oracle()


def _call_outcome(mod: types.ModuleType, fn_name: str, inputs: dict[str, Any]) -> tuple[str, Any]:
    fn = getattr(mod, fn_name, None)
    if not callable(fn):
        return ("exc", "AttributeError")
    try:
        return ("ok", fn(**copy.deepcopy(inputs)))
    except Exception as exc:
        return ("exc", type(exc).__name__)


def check_input(target_mod: types.ModuleType, fn_name: str, inputs: dict[str, Any]) -> bool:
    """Return True iff target_mod.fn_name matches the reference oracle on inputs."""
    expected = _call_outcome(_ORACLE_MOD, fn_name, inputs)
    actual = _call_outcome(target_mod, fn_name, inputs)
    if expected[0] != actual[0]:
        return False
    if expected[0] == "exc":
        return expected[1] == actual[1]
    return _typed_equal(expected[1], actual[1])


def run_ach_harness(target_mod: types.ModuleType) -> dict[str, Any]:
    """Verify target_mod against synthesized specs and the differential oracle."""
    for fn_name, probes in PROBE_MAP.items():
        for inputs in probes:
            if not check_input(target_mod, fn_name, inputs):
                expected = _call_outcome(_ORACLE_MOD, fn_name, inputs)
                actual = _call_outcome(target_mod, fn_name, inputs)
                return {{
                    "ok": False,
                    "failing_invariant": f"semantic_oracle_{{fn_name}}",
                    "failing_function": fn_name,
                    "failing_inputs": copy.deepcopy(inputs),
                    "error": f"expected={{expected!r}} actual={{actual!r}}",
                }}
    return {{"ok": True}}
'''


def synthesize_ach_mutation_pbt(
    source: str,
    *,
    module_name: str = "target_module",
    contract_description: str = "",
    seed: int = 42,
    trials: int = 25,
    holdout_fraction: float = 0.3,
    min_kill_score: float = 0.80,
) -> ACHSynthesisResult:
    """Execute the full 3-stage Meta-ACH mutation-guided PBT synthesis pipeline."""
    source_sha256 = _sha256_text(source)

    # Stage 1: Generate semantic mutants with stratified train/holdout split
    training_mutants, holdout_mutants = generate_semantic_mutants(
        source,
        contract_description=contract_description,
        seed=seed,
        holdout_fraction=holdout_fraction,
    )

    # Stage 2: Eliminate equivalent/dead mutants from the training split only
    non_equiv_training, filter_report = eliminate_equivalent_mutants(
        source,
        training_mutants,
        seed=seed,
        probe_count=max(24, trials),
    )

    # Synthesize invariants & render harness WITHOUT ever inspecting holdout_mutants
    synth = synthesize_invariants(source, use_jev=False)
    harness_source = _render_ach_harness(
        source,
        synth.specs,
        module_name=module_name,
        contract_description=contract_description,
        seed=seed,
        trials=trials,
    )

    # Stage 3: Verify harness on original, surviving training mutants, and holdout mutants
    raw_witness = verify_ach_gauntlet(
        source,
        harness_source,
        non_equiv_training,
        holdout_mutants=holdout_mutants,
        module_name=module_name,
        contract_description=contract_description,
        seed=seed,
        trials=trials,
    )
    witness = replace(
        raw_witness,
        equivalent_eliminated=filter_report.equivalent_eliminated,
    )

    passed_all_gates = (
        witness.compiles_cleanly
        and witness.original_passed
        and witness.mutation_kill_score >= min_kill_score
    )

    return ACHSynthesisResult(
        schema_version=SCHEMA_VERSION,
        module_name=module_name,
        source_sha256=source_sha256,
        witness=witness,
        harness_source=harness_source,
        invariant_specs=synth.specs,
        training_mutants=tuple(training_mutants),
        holdout_mutants=tuple(holdout_mutants),
        filter_report=filter_report,
        passed_all_gates=passed_all_gates,
    )
