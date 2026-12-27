"""Neuro-Symbolic Spec-to-Property-Based Testing (PBT) Invariant Synthesizer.

Infers algebraic, round-trip, idempotence, monotonicity, permutation-invariance,
type-contract, and totality invariants directly from Python source AST, type
annotations, and docstrings — optionally augmented by hosted Jev semantic
extraction with clean deterministic fallback.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    estimate_hosted_jev_cost_usd,
)

# Canonical paired inverse prefixes/names for round-trip synthesis.
_INVERSE_PAIRS: tuple[tuple[str, str], ...] = (
    ("encode", "decode"),
    ("serialize", "deserialize"),
    ("compress", "decompress"),
    ("to_dict", "from_dict"),
    ("to_json", "from_json"),
    ("pack", "unpack"),
    ("parse", "format"),
    ("dumps", "loads"),
    ("encrypt", "decrypt"),
    ("marshal", "unmarshal"),
    ("freeze", "thaw"),
)

_IDEMPOTENT_HINTS: tuple[str, ...] = (
    "normalize",
    "canonicalize",
    "dedup",
    "deduplicate",
    "unique",
    "sort",
    "clean",
    "sanitize",
    "trim",
    "strip",
    "clamp",
    "abs",
)

_COMMUTATIVE_HINTS: tuple[str, ...] = (
    "add",
    "mul",
    "multiply",
    "merge",
    "union",
    "intersect",
    "gcd",
    "lcm",
    "min",
    "max",
)

_LENGTH_PRESERVING_HINTS: tuple[str, ...] = (
    "sort",
    "reverse",
    "shuffle",
    "invert",
    "negate",
)

_PERMUTATION_INVARIANT_HINTS: tuple[str, ...] = (
    "sort",
    "sum",
    "mean",
    "median",
    "min",
    "max",
    "count",
    "total",
)

_NON_NEGATIVE_HINTS: tuple[str, ...] = (
    "abs",
    "count",
    "len",
    "length",
    "distance",
    "norm",
    "size",
    "area",
)

_BOUNDED_RE = re.compile(
    r"(?:between|in\s+range|in)\s+\[?\s*(-?\d+(?:\.\d+)?)\s*(?:and|,|\.\.)\s*(-?\d+(?:\.\d+)?)\s*\]?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class FunctionProfile:
    """Extracted AST profile of a top-level Python function."""

    name: str
    params: tuple[tuple[str, str], ...]
    return_type: str | None
    docstring: str
    raises: tuple[str, ...] = field(default_factory=tuple)
    lineno: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "params": [{"name": n, "type": t} for n, t in self.params],
            "return_type": self.return_type,
            "docstring": self.docstring,
            "raises": list(self.raises),
            "lineno": self.lineno,
        }


@dataclass(frozen=True)
class InvariantSpec:
    """Structured property-based invariant specification."""

    name: str
    kind: str
    target_functions: tuple[str, ...]
    param_types: dict[str, str]
    return_type: str | None
    description: str
    predicate_expr: str
    confidence: float = 0.85
    source: str = "ast_symbolic"
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "target_functions": list(self.target_functions),
            "param_types": dict(self.param_types),
            "return_type": self.return_type,
            "description": self.description,
            "predicate_expr": self.predicate_expr,
            "confidence": self.confidence,
            "source": self.source,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class SynthesisResult:
    """Full output of neuro-symbolic invariant synthesis for a module."""

    module_path: str
    functions: tuple[FunctionProfile, ...]
    specs: tuple[InvariantSpec, ...]
    extraction_mode: str = "deterministic_fallback"
    jev_model: str = HOSTED_JEV_MODEL_ID
    jev_pricing_basis: str = HOSTED_JEV_PRICING_BASIS
    jev_call_id: str | None = None
    jev_cost_usd: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "module_path": self.module_path,
            "functions": [fn.to_dict() for fn in self.functions],
            "specs": [spec.to_dict() for spec in self.specs],
            "spec_count": len(self.specs),
            "extraction_mode": self.extraction_mode,
            "jev_model": self.jev_model,
            "jev_pricing_basis": self.jev_pricing_basis,
            "jev_call_id": self.jev_call_id,
            "jev_cost_usd": self.jev_cost_usd,
        }


def _unparse_annotation(node: ast.expr | None) -> str:
    if node is None:
        return "Any"
    try:
        return ast.unparse(node)
    except Exception:
        return "Any"


_DOCSTRING_EXC_NAMES: tuple[str, ...] = (
    "ValueError",
    "TypeError",
    "KeyError",
    "IndexError",
    "ZeroDivisionError",
)
_CLAUSE_SPLIT_RE = re.compile(r"[\n.;!]+")
_NEGATED_RAISE_PREFIX_RE = re.compile(
    r"\b(?:"
    r"never\s+raises?|"
    r"does\s+not\s+raises?|"
    r"doesn['’]?t\s+raises?|"
    r"will\s+not\s+raises?|"
    r"won['’]?t\s+raises?|"
    r"not\s+raises?"
    r")\b",
    re.IGNORECASE,
)
_NO_EXC_PREFIX_RE = re.compile(r"\bno\s+$", re.IGNORECASE)
_EXC_NAME_RE = re.compile(r"\b(" + "|".join(_DOCSTRING_EXC_NAMES) + r")\b")
_POSITIVE_TURN_RE = re.compile(r"\b(?:raises?|but|however)\b", re.IGNORECASE)


def _is_negated_docstring_exc(prefix: str) -> bool:
    if _NO_EXC_PREFIX_RE.search(prefix):
        return True
    neg_matches = list(_NEGATED_RAISE_PREFIX_RE.finditer(prefix))
    if not neg_matches:
        return False
    after_neg = prefix[neg_matches[-1].end():]
    return _POSITIVE_TURN_RE.search(after_neg) is None


def _extract_docstring_raises(doc: str) -> set[str]:
    found: set[str] = set()
    for clause in _CLAUSE_SPLIT_RE.split(doc):
        for match in _EXC_NAME_RE.finditer(clause):
            if not _is_negated_docstring_exc(clause[:match.start()]):
                found.add(match.group(1))
    return found


def _extract_raises(fn_node: ast.FunctionDef | ast.AsyncFunctionDef, doc: str) -> tuple[str, ...]:
    found: set[str] = set()
    for child in ast.walk(fn_node):
        if isinstance(child, ast.Raise) and child.exc is not None:
            exc = child.exc
            if isinstance(exc, ast.Call):
                exc = exc.func
            if isinstance(exc, ast.Name):
                found.add(exc.id)
            elif isinstance(exc, ast.Attribute):
                found.add(exc.attr)
    found.update(_extract_docstring_raises(doc))
    return tuple(sorted(found))


def parse_module_functions(source_or_path: str | Path) -> tuple[str, tuple[FunctionProfile, ...]]:
    """Parse a Python file path or source string into FunctionProfile records."""
    path_str = "<source>"
    if isinstance(source_or_path, Path) or (
        isinstance(source_or_path, str)
        and "\n" not in source_or_path
        and Path(source_or_path).is_file()
    ):
        path_obj = Path(source_or_path).resolve()
        path_str = str(path_obj)
        source = path_obj.read_text(encoding="utf-8")
    else:
        source = str(source_or_path)

    tree = ast.parse(source)
    profiles: list[FunctionProfile] = []
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        if node.name.startswith("_"):
            continue
        params: list[tuple[str, str]] = []
        for arg in node.args.posonlyargs + node.args.args:
            if arg.arg in {"self", "cls"}:
                continue
            params.append((arg.arg, _unparse_annotation(arg.annotation)))
        for arg in node.args.kwonlyargs:
            params.append((arg.arg, _unparse_annotation(arg.annotation)))
        ret = _unparse_annotation(node.returns) if node.returns is not None else None
        doc = ast.get_docstring(node) or ""
        raises = _extract_raises(node, doc)
        profiles.append(
            FunctionProfile(
                name=node.name,
                params=tuple(params),
                return_type=ret,
                docstring=doc,
                raises=raises,
                lineno=node.lineno,
            )
        )
    return path_str, tuple(profiles)


def _match_inverse_pairs(profiles: tuple[FunctionProfile, ...]) -> list[tuple[FunctionProfile, FunctionProfile]]:
    by_name = {p.name: p for p in profiles}
    pairs: list[tuple[FunctionProfile, FunctionProfile]] = []
    seen: set[tuple[str, str]] = set()
    for p in profiles:
        for fwd, inv in _INVERSE_PAIRS:
            candidate: str | None = None
            if p.name == fwd:
                candidate = inv
            elif p.name.startswith(f"{fwd}_"):
                candidate = inv + p.name[len(fwd) :]
            elif p.name.endswith(f"_{fwd}"):
                candidate = p.name[: -len(fwd)] + inv
            if candidate and candidate in by_name:
                key = (p.name, candidate)
                if key not in seen:
                    seen.add(key)
                    pairs.append((p, by_name[candidate]))
    return pairs


def _is_sequence_type(type_str: str | None) -> bool:
    if not type_str:
        return False
    low = type_str.lower()
    return low.startswith(("list", "tuple", "sequence"))


def _is_numeric_type(type_str: str | None) -> bool:
    if not type_str:
        return False
    return type_str.strip() in {"int", "float"}


def _synthesize_symbolic_specs(profiles: tuple[FunctionProfile, ...]) -> list[InvariantSpec]:
    specs: list[InvariantSpec] = []

    # 1. Round-trip / inverse pairs
    inverse_targets: set[str] = set()
    for fwd, inv in _match_inverse_pairs(profiles):
        inverse_targets.add(inv.name)
        if len(fwd.params) == 1:
            p_name, p_type = fwd.params[0]
            specs.append(
                InvariantSpec(
                    name=f"round_trip_{fwd.name}_{inv.name}",
                    kind="round_trip",
                    target_functions=(fwd.name, inv.name),
                    param_types={p_name: p_type},
                    return_type=p_type,
                    description=f"Round-trip inverse: {inv.name}({fwd.name}({p_name})) == {p_name}",
                    predicate_expr=f"{inv.name}({fwd.name}({p_name})) == {p_name}",
                    confidence=0.95,
                    metadata={"expected_raises": list(set(fwd.raises) | set(inv.raises))},
                )
            )

    for fn in profiles:
        low_name = fn.name.lower()
        low_doc = fn.docstring.lower()
        param_map = dict(fn.params)
        base_meta: dict[str, Any] = {"expected_raises": list(fn.raises)}

        # 2. Idempotence: f(f(x)) == f(x)
        if len(fn.params) == 1:
            p_name, p_type = fn.params[0]
            same_domain = fn.return_type is None or fn.return_type == p_type or fn.return_type == "Any"
            if same_domain and (
                any(h in low_name for h in _IDEMPOTENT_HINTS)
                or "idempotent" in low_doc
                or "canonical" in low_doc
            ):
                specs.append(
                    InvariantSpec(
                        name=f"idempotence_{fn.name}",
                        kind="idempotence",
                        target_functions=(fn.name,),
                        param_types={p_name: p_type},
                        return_type=fn.return_type,
                        description=f"Idempotence: {fn.name}({fn.name}({p_name})) == {fn.name}({p_name})",
                        predicate_expr=f"{fn.name}({fn.name}({p_name})) == {fn.name}({p_name})",
                        confidence=0.9,
                        metadata=dict(base_meta),
                    )
                )

        # 3. Commutativity: f(a, b) == f(b, a)
        if len(fn.params) == 2:
            (p1, t1), (p2, t2) = fn.params
            if t1 == t2 and (
                any(low_name == h or low_name.startswith(f"{h}_") for h in _COMMUTATIVE_HINTS)
                or "commutative" in low_doc
                or "order-independent" in low_doc
            ):
                specs.append(
                    InvariantSpec(
                        name=f"commutativity_{fn.name}",
                        kind="commutativity",
                        target_functions=(fn.name,),
                        param_types={p1: t1, p2: t2},
                        return_type=fn.return_type,
                        description=f"Commutativity: {fn.name}({p1}, {p2}) == {fn.name}({p2}, {p1})",
                        predicate_expr=f"{fn.name}({p1}, {p2}) == {fn.name}({p2}, {p1})",
                        confidence=0.9,
                        metadata=dict(base_meta),
                    )
                )

        # 4. Sequence metamorphic properties: length preservation, monotonicity, permutation invariance
        if len(fn.params) == 1:
            p_name, p_type = fn.params[0]
            if _is_sequence_type(p_type):
                if any(h in low_name for h in _LENGTH_PRESERVING_HINTS) or "same length" in low_doc or "preserves length" in low_doc:
                    specs.append(
                        InvariantSpec(
                            name=f"length_preservation_{fn.name}",
                            kind="length_preservation",
                            target_functions=(fn.name,),
                            param_types={p_name: p_type},
                            return_type=fn.return_type,
                            description=f"Length preservation: len({fn.name}({p_name})) == len({p_name})",
                            predicate_expr=f"len({fn.name}({p_name})) == len({p_name})",
                            confidence=0.9,
                            metadata=dict(base_meta),
                        )
                    )
                if "sort" in low_name or "monotonic" in low_doc or "non-decreasing" in low_doc:
                    specs.append(
                        InvariantSpec(
                            name=f"monotonicity_{fn.name}",
                            kind="monotonicity",
                            target_functions=(fn.name,),
                            param_types={p_name: p_type},
                            return_type=fn.return_type,
                            description=f"Monotonicity: output of {fn.name}({p_name}) is non-decreasing",
                            predicate_expr="all(r[i] <= r[i+1] for i in range(len(r)-1))",
                            confidence=0.92,
                            metadata=dict(base_meta),
                        )
                    )
                if any(h in low_name for h in _PERMUTATION_INVARIANT_HINTS) or "permutation" in low_doc:
                    specs.append(
                        InvariantSpec(
                            name=f"permutation_invariance_{fn.name}",
                            kind="permutation_invariance",
                            target_functions=(fn.name,),
                            param_types={p_name: p_type},
                            return_type=fn.return_type,
                            description=f"Permutation invariance: {fn.name}({p_name}) == {fn.name}(list(reversed({p_name})))",
                            predicate_expr=f"{fn.name}({p_name}) == {fn.name}(list(reversed({p_name})))",
                            confidence=0.88,
                            metadata=dict(base_meta),
                        )
                    )

        # 5. Non-negativity & boundedness (numeric return types only)
        if _is_numeric_type(fn.return_type):
            name_tokens = set(low_name.split("_"))
            if any(h in name_tokens for h in _NON_NEGATIVE_HINTS) or "non-negative" in low_doc or ">= 0" in low_doc:
                specs.append(
                    InvariantSpec(
                        name=f"non_negativity_{fn.name}",
                        kind="non_negativity",
                        target_functions=(fn.name,),
                        param_types=param_map,
                        return_type=fn.return_type,
                        description=f"Non-negativity: {fn.name}(...) >= 0",
                        predicate_expr=f"{fn.name}(...) >= 0",
                        confidence=0.85,
                        metadata=dict(base_meta),
                    )
                )
            bound_match = _BOUNDED_RE.search(fn.docstring)
            if bound_match:
                lo = float(bound_match.group(1))
                hi = float(bound_match.group(2))
                if lo <= hi:
                    meta = dict(base_meta)
                    meta["min_bound"] = lo
                    meta["max_bound"] = hi
                    specs.append(
                        InvariantSpec(
                            name=f"boundedness_{fn.name}",
                            kind="boundedness",
                            target_functions=(fn.name,),
                            param_types=param_map,
                            return_type=fn.return_type,
                            description=f"Boundedness: {lo} <= {fn.name}(...) <= {hi}",
                            predicate_expr=f"{lo} <= {fn.name}(...) <= {hi}",
                            confidence=0.85,
                            metadata=meta,
                        )
                    )

        # 6. Type contract (skip inverse decoders with encoded-domain preconditions)
        if fn.return_type and fn.return_type != "Any" and fn.name not in inverse_targets:
            specs.append(
                InvariantSpec(
                    name=f"type_contract_{fn.name}",
                    kind="type_contract",
                    target_functions=(fn.name,),
                    param_types=param_map,
                    return_type=fn.return_type,
                    description=f"Return type contract: {fn.name}(...) conforms to {fn.return_type}",
                    predicate_expr=f"isinstance({fn.name}(...), {fn.return_type})",
                    confidence=0.95,
                    metadata=dict(base_meta),
                )
            )

        # 7. Totality contract (skip inverse decoders with encoded-domain preconditions)
        if fn.params and fn.name not in inverse_targets:
            specs.append(
                InvariantSpec(
                    name=f"totality_{fn.name}",
                    kind="totality",
                    target_functions=(fn.name,),
                    param_types=param_map,
                    return_type=fn.return_type,
                    description=f"Totality: {fn.name}(...) does not raise unexpected exceptions",
                    predicate_expr=f"no_unexpected_exception({fn.name})",
                    confidence=0.8,
                    metadata=dict(base_meta),
                )
            )

    return specs


def _augment_with_hosted_jev(
    profiles: tuple[FunctionProfile, ...],
    existing_specs: list[InvariantSpec],
) -> tuple[list[InvariantSpec], str, str | None, float | None]:
    """Optionally query hosted Jev for semantic invariant confirmation."""
    api_key = os.environ.get("JEV_API_KEY", "").strip()
    if not api_key or not profiles:
        return existing_specs, "deterministic_fallback", None, None

    try:
        from fractalpus.jev_adapter import ask_pack
    except Exception:
        return existing_specs, "deterministic_fallback", None, None

    summary = [
        {
            "name": p.name,
            "params": list(p.params),
            "return_type": p.return_type,
            "docstring": p.docstring[:200],
        }
        for p in profiles[:8]
    ]
    questions = [
        {
            "id": f"idempotent_{p.name}",
            "type": "noul",
            "instructions": f"Is function `{p.name}` semantically idempotent (f(f(x)) == f(x))?",
        }
        for p in profiles[:4]
        if len(p.params) == 1
    ]
    if not questions:
        return existing_specs, "deterministic_fallback", None, None

    try:
        decision = ask_pack(
            {"task": "neuro_pbt_invariant_synthesis", "functions": summary},
            questions,
            model=HOSTED_JEV_MODEL_ID,
            caller_scope="fractalpus.neuro_pbt.synthesizer",
            emit_receipt=False,
        )
    except Exception:
        return existing_specs, "deterministic_fallback", None, None

    if getattr(decision, "status", None) != "ok" or not getattr(decision, "call_id", None):
        return existing_specs, "deterministic_fallback", None, None

    cost = estimate_hosted_jev_cost_usd(
        getattr(decision, "input_tokens", None),
        getattr(decision, "output_tokens", None),
    )
    existing_names = {s.name for s in existing_specs}
    augmented = list(existing_specs)
    answers = getattr(decision, "answers", {}) or {}
    by_name = {p.name: p for p in profiles}
    for q_id, ans in answers.items():
        if q_id.startswith("idempotent_") and ans is True:
            fn_name = q_id[len("idempotent_") :]
            spec_name = f"idempotence_{fn_name}"
            if spec_name not in existing_names and fn_name in by_name:
                fn = by_name[fn_name]
                p_name, p_type = fn.params[0]
                augmented.append(
                    InvariantSpec(
                        name=spec_name,
                        kind="idempotence",
                        target_functions=(fn.name,),
                        param_types={p_name: p_type},
                        return_type=fn.return_type,
                        description=f"Hosted-Jev inferred idempotence: {fn.name}({fn.name}({p_name})) == {fn.name}({p_name})",
                        predicate_expr=f"{fn.name}({fn.name}({p_name})) == {fn.name}({p_name})",
                        confidence=0.82,
                        source="hosted_jev",
                        metadata={"expected_raises": list(fn.raises)},
                    )
                )
    return augmented, "hosted_api", str(decision.call_id), cost


def synthesize_invariants(
    source_or_path: str | Path,
    *,
    use_jev: bool = True,
) -> SynthesisResult:
    """Synthesize property-based invariants from a Python module or source string."""
    from fractalpus.neuro_pbt import _bind_suite, _pbt_decision

    with _pbt_decision(__name__, "pbt_invariant_synthesis_ready", _bind_suite) as delta:
        module_path, profiles = parse_module_functions(source_or_path)
        specs = _synthesize_symbolic_specs(profiles)
        extraction_mode = "deterministic_fallback"
        jev_call_id: str | None = None
        jev_cost_usd: float | None = None

        if use_jev:
            specs, extraction_mode, jev_call_id, jev_cost_usd = _augment_with_hosted_jev(
                profiles, specs
            )

        bound = _bind_suite(profiles, specs)
        if bound:
            delta.update(before=0, after=len(bound), extraction_mode=extraction_mode)
        return SynthesisResult(
            module_path=module_path,
            functions=profiles,
            specs=bound,
            extraction_mode=extraction_mode,
            jev_model=HOSTED_JEV_MODEL_ID,
            jev_pricing_basis=HOSTED_JEV_PRICING_BASIS,
            jev_call_id=jev_call_id,
            jev_cost_usd=jev_cost_usd,
        )


def render_pbt_harness(
    specs: tuple[InvariantSpec, ...] | list[InvariantSpec],
    module_import_path: str,
    *,
    trials: int = 50,
    seed: int = 42,
) -> str:
    """Render a standalone, zero-external-dep runnable Python PBT harness."""
    lines = [
        '"""Auto-generated Neuro-Symbolic Property-Based Test Harness."""',
        "",
        "from __future__ import annotations",
        "",
        "import importlib",
        "import importlib.util",
        "from pathlib import Path",
        "import sys",
        "",
        "from fractalpus.neuro_pbt.runner import run_pbt_suite",
        "from fractalpus.neuro_pbt.synthesizer import InvariantSpec",
        "",
        f"TARGET = {module_import_path!r}",
        f"DEFAULT_TRIALS = {int(trials)}",
        f"DEFAULT_SEED = {int(seed)}",
        "",
        "SPECS = [",
    ]
    for spec in specs:
        lines.extend(
            [
                "    InvariantSpec(",
                f"        name={spec.name!r},",
                f"        kind={spec.kind!r},",
                f"        target_functions={spec.target_functions!r},",
                f"        param_types={spec.param_types!r},",
                f"        return_type={spec.return_type!r},",
                f"        description={spec.description!r},",
                f"        predicate_expr={spec.predicate_expr!r},",
                f"        confidence={spec.confidence!r},",
                f"        source={spec.source!r},",
                f"        metadata={spec.metadata!r},",
                "    ),",
            ]
        )
    lines.extend(
        [
            "]",
            "",
            "",
            "def _load_target(target: str):",
            "    p = Path(target)",
            "    if p.is_file():",
            "        spec = importlib.util.spec_from_file_location(p.stem, p)",
            "        if spec is None or spec.loader is None:",
            "            raise RuntimeError(f'Cannot load module from {p}')",
            "        mod = importlib.util.module_from_spec(spec)",
            "        spec.loader.exec_module(mod)",
            "        return mod",
            "    return importlib.import_module(target)",
            "",
            "",
            "def main() -> int:",
            "    mod = _load_target(TARGET)",
            "    report = run_pbt_suite(mod, SPECS, trials=DEFAULT_TRIALS, seed=DEFAULT_SEED)",
            "    print(f'PBT Summary: passed={report.passed} failed={report.failed} trials={report.trials}')",
            "    for ce in report.counterexamples:",
            "        print(f'FAIL {ce.spec_name}: minimal={ce.minimal_counterexample} (steps={ce.shrink_steps})')",
            "    return 0 if report.ok else 1",
            "",
            "",
            "if __name__ == '__main__':",
            "    sys.exit(main())",
            "",
        ]
    )
    return "\n".join(lines)
