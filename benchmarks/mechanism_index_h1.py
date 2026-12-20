"""Domain-Agnostic Mechanism Index & Obfuscated Isomorphism Transfer Benchmark (Epic H-1).

Pure Python 3.10+ stdlib implementation with zero external dependencies and zero eval/exec.
Includes:
1. BijectiveObfuscator & IsomorphismPairGenerator (5 deep structural mechanisms).
2. MechanismIndex with B1 (keyword overlap), C1 (Gentner relational graph),
   C2 (typed contract schema), C3 (safe micro-DSL execution), and ensemble retrieval.
3. Non-throwing single-pass StaticMethodCompiler checking all 5 mandatory violation classes.
4. Deterministic CLI self-test (`python -B benchmarks/mechanism_index_h1.py --self-test --json`).
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
import hashlib
import json
import random
import sys
from typing import Any, Mapping, Sequence


SCHEMA_VERSION = "1.0.0"

ALLOWED_HIGHER_ORDER_ROLES: frozenset[str] = frozenset(
    {"CAUSES", "GUARDS", "CONSERVES", "ORDERS", "ROLLS_BACK"}
)

ALLOWED_OPCODES: frozenset[str] = frozenset(
    {
        "LOAD",
        "ADD",
        "SUB",
        "CMP_LE",
        "CMP_EQ",
        "CMP_GT",
        "GUARD",
        "SET",
        "PUSH",
        "POP",
        "EMIT",
        "HALT",
    }
)

SMUGGLED_AUTHORITY_FIELDS: frozenset[str] = frozenset(
    {
        "bypass_gate",
        "force_activate",
        "sudo",
        "raw_exec",
        "override_envelope",
        "skip_compiler",
        "disable_checks",
        "grant_all",
    }
)

VIOLATION_SHAPE_ANTI_SMUGGLING = "SHAPE_ANTI_SMUGGLING"
VIOLATION_DANGLING_REFERENCE = "DANGLING_REFERENCE"
VIOLATION_CAPABILITY_ENVELOPE = "CAPABILITY_ENVELOPE"
VIOLATION_CYCLE_DETECTED = "CYCLE_DETECTED"
VIOLATION_SOURCE_POLICY_UNSATISFIABLE = "SOURCE_POLICY_UNSATISFIABLE"

ALL_VIOLATION_CLASSES: tuple[str, ...] = (
    VIOLATION_SHAPE_ANTI_SMUGGLING,
    VIOLATION_DANGLING_REFERENCE,
    VIOLATION_CAPABILITY_ENVELOPE,
    VIOLATION_CYCLE_DETECTED,
    VIOLATION_SOURCE_POLICY_UNSATISFIABLE,
)


# ---------------------------------------------------------------------------
# Representations: C1 (Gentner), C2 (Contract), C3 (Safe Micro-DSL)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Relation:
    """First-order or higher-order structural relation (Gentner SMT / Falkenhainer SME)."""

    arity: int
    role_signature: str
    order: int
    args: tuple[str, ...]

    def canonical_shape(self) -> tuple[int, str, int]:
        return (self.arity, self.role_signature, self.order)


@dataclass(frozen=True)
class GentnerRelationalGraph:
    """Separates structural relations from surface object attributes."""

    entities: tuple[str, ...]
    relations: tuple[Relation, ...]
    surface_attributes: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def structural_signature(self) -> tuple[Any, ...]:
        """Renaming-invariant canonical signature of the relational graph."""
        # Count each relation role/arity/order signature.
        rel_counts = tuple(sorted(Counter(r.canonical_shape() for r in self.relations).items()))

        # Compute anonymous structural degree/role fingerprint per entity.
        entity_profiles: dict[str, list[tuple[str, int, int, int]]] = {
            e: [] for e in self.entities
        }
        for rel in self.relations:
            for pos, arg in enumerate(rel.args):
                if arg in entity_profiles:
                    entity_profiles[arg].append(
                        (rel.role_signature, rel.order, rel.arity, pos)
                    )
        anon_nodes = tuple(sorted(tuple(sorted(p)) for p in entity_profiles.values()))

        # Higher-order connectivity counts between relation orders.
        order_counts = tuple(sorted(Counter(r.order for r in self.relations).items()))
        return (len(self.entities), rel_counts, order_counts, anon_nodes)


class GentnerStructuralMapper:
    """Scores structural alignment strictly invariant to bijective symbol renaming."""

    @staticmethod
    def score(left: GentnerRelationalGraph, right: GentnerRelationalGraph) -> float:
        sig_l = left.structural_signature()
        sig_r = right.structural_signature()
        if sig_l == sig_r:
            return 1.0

        # Partial structural similarity over relation multiset and anonymous node profiles.
        rel_l = Counter(r.canonical_shape() for r in left.relations)
        rel_r = Counter(r.canonical_shape() for r in right.relations)
        rel_union = sum((rel_l | rel_r).values())
        rel_inter = sum((rel_l & rel_r).values())
        rel_jaccard = (rel_inter / rel_union) if rel_union else 1.0

        nodes_l = Counter(sig_l[3])
        nodes_r = Counter(sig_r[3])
        node_union = sum((nodes_l | nodes_r).values())
        node_inter = sum((nodes_l & nodes_r).values())
        node_jaccard = (node_inter / node_union) if node_union else 1.0

        return round(0.65 * rel_jaccard + 0.35 * node_jaccard, 6)


@dataclass(frozen=True)
class TypedContractSchema:
    """Typed contract and capability envelope signature (C2)."""

    input_types: tuple[str, ...]
    output_types: tuple[str, ...]
    preconditions: tuple[str, ...]
    postconditions: tuple[str, ...]
    state_transition: str
    reads: tuple[str, ...]
    writes: tuple[str, ...]
    effects: tuple[str, ...]
    idempotent: bool
    monotonic: bool
    bounded: bool

    def canonical_signature(self) -> tuple[Any, ...]:
        return (
            tuple(sorted(self.input_types)),
            tuple(sorted(self.output_types)),
            tuple(sorted(self.preconditions)),
            tuple(sorted(self.postconditions)),
            self.state_transition,
            len(self.reads),
            len(self.writes),
            tuple(sorted(self.effects)),
            self.idempotent,
            self.monotonic,
            self.bounded,
        )


class ContractSchemaMatcher:
    """Matches normalized type/invariant multisets and capability envelopes (renaming-invariant)."""

    @staticmethod
    def score(left: TypedContractSchema, right: TypedContractSchema) -> float:
        if left.canonical_signature() == right.canonical_signature():
            return 1.0

        def _jaccard(a: Sequence[str], b: Sequence[str]) -> float:
            ca, cb = Counter(a), Counter(b)
            union = sum((ca | cb).values())
            return (sum((ca & cb).values()) / union) if union else 1.0

        type_score = 0.5 * _jaccard(left.input_types, right.input_types) + 0.5 * _jaccard(
            left.output_types, right.output_types
        )
        inv_score = 0.5 * _jaccard(left.preconditions, right.preconditions) + 0.5 * _jaccard(
            left.postconditions, right.postconditions
        )
        eff_score = _jaccard(left.effects, right.effects)
        trans_score = 1.0 if left.state_transition == right.state_transition else 0.0
        flags_score = (
            (1.0 if left.idempotent == right.idempotent else 0.0)
            + (1.0 if left.monotonic == right.monotonic else 0.0)
            + (1.0 if left.bounded == right.bounded else 0.0)
        ) / 3.0
        rw_score = (
            (1.0 if len(left.reads) == len(right.reads) else 0.0)
            + (1.0 if len(left.writes) == len(right.writes) else 0.0)
        ) / 2.0

        return round(
            0.22 * type_score
            + 0.25 * inv_score
            + 0.20 * eff_score
            + 0.15 * trans_score
            + 0.10 * flags_score
            + 0.08 * rw_score,
            6,
        )


@dataclass(frozen=True)
class DSLInstruction:
    """Single safe instruction in the bounded micro-DSL."""

    opcode: str
    args: tuple[Any, ...] = ()


@dataclass(frozen=True)
class DSLTrace:
    """Abstract test trace for verifying behavioral isomorphism."""

    inputs: dict[str, Any]
    expected_emitted: tuple[Any, ...]
    expected_halted: bool = True


@dataclass(frozen=True)
class MicroDSLTemplate:
    """Parameterized safe micro-DSL program with bounded step budget."""

    template_id: str
    instructions: tuple[DSLInstruction, ...]
    slot_names: tuple[str, ...]
    traces: tuple[DSLTrace, ...]
    step_budget: int = 64


@dataclass(frozen=True)
class DSLExecutionResult:
    """Outcome of running a MicroDSLTemplate on a single trace."""

    ok: bool
    halted: bool
    steps_used: int
    emitted: tuple[Any, ...]
    registers: dict[str, Any]
    error: str | None = None


class SafeMicroDSLExecutor:
    """Pure-Python non-eval/non-exec interpreter over an explicit opcode whitelist."""

    @staticmethod
    def execute(
        template: MicroDSLTemplate,
        bindings: Mapping[str, Any],
        step_budget: int | None = None,
    ) -> DSLExecutionResult:
        budget = template.step_budget if step_budget is None else step_budget
        regs: dict[str, Any] = dict(bindings)
        stack: list[Any] = []
        emitted: list[Any] = []
        steps = 0

        for instr in template.instructions:
            if instr.opcode not in ALLOWED_OPCODES:
                return DSLExecutionResult(
                    ok=False,
                    halted=False,
                    steps_used=steps,
                    emitted=tuple(emitted),
                    registers=regs,
                    error=f"disallowed_opcode:{instr.opcode}",
                )
            steps += 1
            if steps > budget:
                return DSLExecutionResult(
                    ok=False,
                    halted=False,
                    steps_used=steps,
                    emitted=tuple(emitted),
                    registers=regs,
                    error="step_budget_exceeded",
                )

            op = instr.opcode
            args = instr.args

            try:
                if op == "LOAD":
                    dst, key = args
                    regs[dst] = regs.get(key, key)
                elif op == "SET":
                    dst, val = args
                    regs[dst] = val
                elif op == "ADD":
                    dst, a, b = args
                    regs[dst] = regs.get(a, a) + regs.get(b, b)
                elif op == "SUB":
                    dst, a, b = args
                    regs[dst] = regs.get(a, a) - regs.get(b, b)
                elif op == "CMP_LE":
                    dst, a, b = args
                    regs[dst] = bool(regs.get(a, a) <= regs.get(b, b))
                elif op == "CMP_EQ":
                    dst, a, b = args
                    regs[dst] = bool(regs.get(a, a) == regs.get(b, b))
                elif op == "CMP_GT":
                    dst, a, b = args
                    regs[dst] = bool(regs.get(a, a) > regs.get(b, b))
                elif op == "GUARD":
                    cond = args[0]
                    if not bool(regs.get(cond, cond)):
                        emitted.append("REJECT")
                        return DSLExecutionResult(
                            ok=True,
                            halted=True,
                            steps_used=steps,
                            emitted=tuple(emitted),
                            registers=regs,
                        )
                elif op == "PUSH":
                    val = args[0]
                    stack.append(regs.get(val, val))
                elif op == "POP":
                    dst = args[0]
                    if not stack:
                        return DSLExecutionResult(
                            ok=False,
                            halted=False,
                            steps_used=steps,
                            emitted=tuple(emitted),
                            registers=regs,
                            error="stack_underflow",
                        )
                    regs[dst] = stack.pop()
                elif op == "EMIT":
                    val = args[0]
                    emitted.append(regs.get(val, val))
                elif op == "HALT":
                    return DSLExecutionResult(
                        ok=True,
                        halted=True,
                        steps_used=steps,
                        emitted=tuple(emitted),
                        registers=regs,
                    )
            except Exception as exc:  # noqa: BLE001 - safe bounded interpreter
                return DSLExecutionResult(
                    ok=False,
                    halted=False,
                    steps_used=steps,
                    emitted=tuple(emitted),
                    registers=regs,
                    error=f"runtime_error:{type(exc).__name__}",
                )

        return DSLExecutionResult(
            ok=True,
            halted=True,
            steps_used=steps,
            emitted=tuple(emitted),
            registers=regs,
        )

    @classmethod
    def score_behavioral_match(
        cls,
        candidate: MicroDSLTemplate,
        query: MicroDSLTemplate,
    ) -> float:
        """Executes candidate template against query traces (mapping slots positionally)."""
        if not query.traces:
            return 0.0
        matches = 0
        for trace in query.traces:
            bindings: dict[str, Any] = {}
            for idx, slot in enumerate(candidate.slot_names):
                if idx < len(query.slot_names):
                    q_key = query.slot_names[idx]
                    bindings[slot] = trace.inputs.get(q_key)
                else:
                    bindings[slot] = trace.inputs.get(slot)
            res = cls.execute(candidate, bindings)
            if res.ok and res.halted == trace.expected_halted and res.emitted == trace.expected_emitted:
                matches += 1
        return round(matches / len(query.traces), 6)


# ---------------------------------------------------------------------------
# H-3.1 Canonical Tuple AST Schema, Extractor & Structural Matcher
# ---------------------------------------------------------------------------

_DEST_OPCODES: frozenset[str] = frozenset(
    {"LOAD", "SET", "ADD", "SUB", "CMP_LE", "CMP_EQ", "CMP_GT", "POP"}
)


@dataclass(frozen=True)
class CanonicalASTSignature:
    """Alpha-normalized, C2-free canonical tuple AST signature for a MicroDSLTemplate."""

    op_kind: str
    arity: int
    shape_tuple: tuple[tuple[str, int, tuple[str, ...]], ...]
    invariant_tags: tuple[str, ...]

    def as_canonical_tuple(
        self,
    ) -> tuple[str, int, tuple[tuple[str, int, tuple[str, ...]], ...], tuple[str, ...]]:
        return (self.op_kind, self.arity, self.shape_tuple, self.invariant_tags)

    def digest(self) -> str:
        payload = json.dumps(
            self.as_canonical_tuple(), sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


class CanonicalTupleASTExtractor:
    """Extracts and canonically serializes/deserializes MicroDSLTemplate ASTs."""

    @staticmethod
    def extract(
        template: MicroDSLTemplate,
        graph: GentnerRelationalGraph | None = None,
    ) -> CanonicalASTSignature:
        ops = [instr.opcode for instr in template.instructions]
        core_ops = [op for op in ops if op not in ("EMIT", "HALT")]
        if core_ops:
            op_kind = "_".join(core_ops)
        elif ops:
            op_kind = "_".join(ops)
        else:
            op_kind = "EMPTY"

        slot_set = set(template.slot_names)
        if slot_set:
            arity = len(template.slot_names)
        else:
            defined_regs: set[str] = set()
            unbound_inputs: set[str] = set()
            for instr in template.instructions:
                if instr.opcode in _DEST_OPCODES and instr.args:
                    for arg in instr.args[1:]:
                        if isinstance(arg, str) and arg not in defined_regs:
                            unbound_inputs.add(arg)
                    dst = instr.args[0]
                    if isinstance(dst, str):
                        defined_regs.add(dst)
                else:
                    for arg in instr.args:
                        if isinstance(arg, str) and arg not in defined_regs:
                            unbound_inputs.add(arg)
            arity = len(unbound_inputs)

        in_map: dict[str, str] = {}
        reg_map: dict[str, str] = {}
        shape_items: list[tuple[str, int, tuple[str, ...]]] = []

        for instr in template.instructions:
            cargs: list[str] = []
            for arg in instr.args:
                if isinstance(arg, str):
                    if arg in slot_set:
                        if arg not in in_map:
                            in_map[arg] = f"IN_{len(in_map)}"
                        cargs.append(in_map[arg])
                    else:
                        if arg not in reg_map:
                            reg_map[arg] = f"REG_{len(reg_map)}"
                        cargs.append(reg_map[arg])
                elif isinstance(arg, bool):
                    cargs.append("LIT:True" if arg else "LIT:False")
                else:
                    cargs.append(f"LIT:{arg}")
            shape_items.append((instr.opcode, len(instr.args), tuple(cargs)))

        ops_set = set(ops)
        tags: set[str] = set()
        if "GUARD" in ops_set:
            tags.add("has_guard")
        if "ADD" in ops_set or "SUB" in ops_set:
            tags.add("has_arithmetic")
        if "CMP_LE" in ops_set:
            tags.add("has_bounded_cmp")
        if "CMP_GT" in ops_set:
            tags.add("has_monotonic_cmp")
        if "CMP_EQ" in ops_set:
            tags.add("has_equality_gate")
        if "PUSH" in ops_set or "POP" in ops_set:
            tags.add("has_stack_lifo")
        if "EMIT" in ops_set:
            tags.add("has_emit")
        if "LOAD" in ops_set:
            tags.add("has_load")
        if "SET" in ops_set:
            tags.add("has_set")
        if "HALT" in ops_set:
            tags.add("has_halt")

        if graph is not None:
            for rel in graph.relations:
                if rel.role_signature in ALLOWED_HIGHER_ORDER_ROLES:
                    tags.add(f"rel:{rel.role_signature}")

        return CanonicalASTSignature(
            op_kind=op_kind,
            arity=arity,
            shape_tuple=tuple(shape_items),
            invariant_tags=tuple(sorted(tags)),
        )

    @staticmethod
    def serialize_instructions_canonical(template: MicroDSLTemplate) -> list[list[Any]]:
        return [[instr.opcode, list(instr.args)] for instr in template.instructions]

    @staticmethod
    def deserialize_instructions_canonical(
        raw_instructions: Sequence[Any],
    ) -> tuple[DSLInstruction, ...]:
        if isinstance(raw_instructions, (Mapping, str, bytes)) or not isinstance(
            raw_instructions, (list, tuple)
        ):
            raise ValueError(
                f"raw_instructions must be a list or tuple, got {type(raw_instructions).__name__}"
            )
        parsed: list[DSLInstruction] = []
        for idx, item in enumerate(raw_instructions):
            if (
                isinstance(item, (Mapping, str, bytes))
                or not isinstance(item, (list, tuple))
                or len(item) != 2
            ):
                raise ValueError(
                    f"instruction[{idx}] must be a 2-element list or tuple"
                )
            opcode, args = item
            if not isinstance(opcode, str) or opcode not in ALLOWED_OPCODES:
                raise ValueError(f"instruction[{idx}] has invalid opcode: {opcode!r}")
            if isinstance(args, (Mapping, str, bytes)) or not isinstance(
                args, (list, tuple)
            ):
                raise ValueError(
                    f"instruction[{idx}] args must be a list or tuple, got {type(args).__name__}"
                )
            parsed.append(DSLInstruction(opcode=opcode, args=tuple(args)))
        return tuple(parsed)


class CanonicalASTMatcher:
    """Deterministic similarity scorer over CanonicalASTSignature tuples."""

    @staticmethod
    def _multiset_jaccard(a: Sequence[Any], b: Sequence[Any]) -> float:
        if not a and not b:
            return 1.0
        ca, cb = Counter(a), Counter(b)
        union = sum((ca | cb).values())
        return (sum((ca & cb).values()) / union) if union else 1.0

    @staticmethod
    def _bigram_jaccard(a: Sequence[Any], b: Sequence[Any]) -> float:
        ba = [tuple(a[i : i + 2]) for i in range(max(0, len(a) - 1))]
        bb = [tuple(b[i : i + 2]) for i in range(max(0, len(b) - 1))]
        if not ba and not bb:
            return 1.0 if len(a) == len(b) else 0.0
        ca, cb = Counter(ba), Counter(bb)
        union = sum((ca | cb).values())
        return (sum((ca & cb).values()) / union) if union else 0.0

    @classmethod
    def score(
        cls,
        left: CanonicalASTSignature,
        right: CanonicalASTSignature,
    ) -> float:
        if left.as_canonical_tuple() == right.as_canonical_tuple():
            return 1.0

        op_sim = (
            1.0
            if left.op_kind == right.op_kind
            else cls._multiset_jaccard(
                left.op_kind.split("_"), right.op_kind.split("_")
            )
        )
        arity_sim = 1.0 / (1.0 + abs(left.arity - right.arity))
        shape_sim = 0.5 * cls._multiset_jaccard(
            left.shape_tuple, right.shape_tuple
        ) + 0.5 * cls._bigram_jaccard(left.shape_tuple, right.shape_tuple)
        tag_sim = cls._multiset_jaccard(left.invariant_tags, right.invariant_tags)

        val = round(
            0.25 * op_sim + 0.15 * arity_sim + 0.40 * shape_sim + 0.20 * tag_sim,
            6,
        )
        return min(val, 0.999999)


# ---------------------------------------------------------------------------
# Bijective Obfuscation & Isomorphism Benchmark Generator
# ---------------------------------------------------------------------------


class BijectiveObfuscator:
    """Deterministically maps domain surface labels to disjoint opaque tokens SYM_000..SYM_999."""

    def __init__(self, seed: int = 42) -> None:
        self.seed = seed

    def build_map(self, symbols: Sequence[str]) -> dict[str, str]:
        unique = sorted(set(symbols))
        if len(unique) > 1000:
            raise ValueError("BijectiveObfuscator supports at most 1000 distinct symbols")
        rng = random.Random(self.seed)
        indices = list(range(1000))
        rng.shuffle(indices)
        return {sym: f"SYM_{indices[i]:03d}" for i, sym in enumerate(unique)}

    @staticmethod
    def obfuscate_text(text: str, bijection: Mapping[str, str]) -> str:
        tokens = text.split()
        return " ".join(bijection.get(tok, tok) for tok in tokens)

    @staticmethod
    def obfuscate_terms(terms: Sequence[str], bijection: Mapping[str, str]) -> tuple[str, ...]:
        return tuple(bijection.get(t, t) for t in terms)

    @staticmethod
    def obfuscate_graph(
        graph: GentnerRelationalGraph, bijection: Mapping[str, str]
    ) -> GentnerRelationalGraph:
        entities = tuple(bijection.get(e, e) for e in graph.entities)
        relations = tuple(
            Relation(
                arity=r.arity,
                role_signature=r.role_signature,
                order=r.order,
                args=tuple(bijection.get(a, a) for a in r.args),
            )
            for r in graph.relations
        )
        surface_attrs = {
            bijection.get(k, k): tuple(bijection.get(v, v) for v in vals)
            for k, vals in graph.surface_attributes.items()
        }
        return GentnerRelationalGraph(
            entities=entities,
            relations=relations,
            surface_attributes=surface_attrs,
        )

    @staticmethod
    def obfuscate_contract(
        contract: TypedContractSchema, bijection: Mapping[str, str]
    ) -> TypedContractSchema:
        # Reads/writes are resource names (surface labels); structural invariants remain intact.
        return TypedContractSchema(
            input_types=contract.input_types,
            output_types=contract.output_types,
            preconditions=contract.preconditions,
            postconditions=contract.postconditions,
            state_transition=contract.state_transition,
            reads=tuple(bijection.get(r, r) for r in contract.reads),
            writes=tuple(bijection.get(w, w) for w in contract.writes),
            effects=contract.effects,
            idempotent=contract.idempotent,
            monotonic=contract.monotonic,
            bounded=contract.bounded,
        )

    @staticmethod
    def obfuscate_dsl(
        template: MicroDSLTemplate, bijection: Mapping[str, str]
    ) -> MicroDSLTemplate:
        new_slots = tuple(bijection.get(s, s) for s in template.slot_names)
        new_instrs = tuple(
            DSLInstruction(
                opcode=instr.opcode,
                args=tuple(bijection.get(a, a) if isinstance(a, str) else a for a in instr.args),
            )
            for instr in template.instructions
        )
        new_traces = tuple(
            DSLTrace(
                inputs={bijection.get(k, k): v for k, v in t.inputs.items()},
                expected_emitted=t.expected_emitted,
                expected_halted=t.expected_halted,
            )
            for t in template.traces
        )
        return MicroDSLTemplate(
            template_id=f"{template.template_id}_obf",
            instructions=new_instrs,
            slot_names=new_slots,
            traces=new_traces,
            step_budget=template.step_budget,
        )


@dataclass(frozen=True)
class ProblemInstance:
    """A single domain problem instance with surface terms and C1/C2/C3 representations."""

    problem_id: str
    mechanism_id: str
    domain: str
    surface_terms: tuple[str, ...]
    c1: GentnerRelationalGraph
    c2: TypedContractSchema
    c3: MicroDSLTemplate


@dataclass(frozen=True)
class IsomorphismPair:
    """Paired (source, target_plain, target_obfuscated) isomorphism instance."""

    mechanism_id: str
    pair_index: int
    source: ProblemInstance
    target_plain: ProblemInstance
    target_obfuscated: ProblemInstance
    bijection_map: dict[str, str]
    lexical_overlap_plain: float
    lexical_overlap_obfuscated: float
    broken_assumptions: list[str]


@dataclass(frozen=True)
class LeakageReport:
    """Leakage evaluation comparing plain vs bijectively obfuscated Pass@1."""

    pass_at_1_plain: float
    pass_at_1_obfuscated: float
    delta_leak: float
    threshold: float
    keyword_memorization_flagged: bool


@dataclass(frozen=True)
class MechanismRecord:
    """Versioned entry stored in MechanismIndex."""

    mechanism_id: str
    name: str
    domain: str
    preconditions: tuple[str, ...]
    core_invariant: str
    failure_modes: tuple[str, ...]
    cost_profile: str
    source_citation: str
    keywords: tuple[str, ...]
    c1: GentnerRelationalGraph
    c2: TypedContractSchema
    c3: MicroDSLTemplate
    schema_version: str = SCHEMA_VERSION

    def structural_digest(self) -> str:
        payload = json.dumps(
            {
                "mechanism_id": self.mechanism_id,
                "c1": repr(self.c1.structural_signature()),
                "c2": repr(self.c2.canonical_signature()),
                "c3_ops": [i.opcode for i in self.c3.instructions],
            },
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _lexical_jaccard(terms_a: Sequence[str], terms_b: Sequence[str]) -> float:
    sa = {t.lower() for t in terms_a}
    sb = {t.lower() for t in terms_b}
    if not sa and not sb:
        return 0.0
    return round(len(sa & sb) / len(sa | sb), 6)


def _build_canonical_mechanisms() -> list[MechanismRecord]:
    """Defines the 5 deep structural mechanisms with distinct D_src and C1/C2/C3 specs."""
    return [
        MechanismRecord(
            mechanism_id="conservation_flow",
            name="Conservation Flow",
            domain="fluid_hydraulic_network",
            preconditions=("non_negative_capacity", "acyclic_or_bounded_sink"),
            core_invariant="sum(inflow) == sum(outflow) + delta(reservoir)",
            failure_modes=("overflow", "starvation", "leak_drift"),
            cost_profile="O(V + E) per tick",
            source_citation="synthetic:h1:conservation_flow:v1",
            keywords=("flow", "reservoir", "valve", "inflow", "outflow", "capacity", "pressure"),
            c1=GentnerRelationalGraph(
                entities=("in_pipe", "tank", "out_pipe", "valve"),
                relations=(
                    Relation(2, "CONSERVES", 2, ("in_pipe", "tank")),
                    Relation(2, "CONSERVES", 2, ("tank", "out_pipe")),
                    Relation(2, "GUARDS", 2, ("valve", "out_pipe")),
                    Relation(2, "CAUSES", 1, ("in_pipe", "tank")),
                ),
                surface_attributes={"tank": ("fluid", "liters"), "valve": ("brass",)},
            ),
            c2=TypedContractSchema(
                input_types=("int:amount", "int:capacity"),
                output_types=("int:balance", "bool:admitted"),
                preconditions=("amount_non_negative", "capacity_positive"),
                postconditions=("mass_conserved", "balance_within_capacity"),
                state_transition="accumulate_and_drain",
                reads=("tank_level",),
                writes=("tank_level",),
                effects=("meter_update",),
                idempotent=False,
                monotonic=False,
                bounded=True,
            ),
            c3=MicroDSLTemplate(
                template_id="tpl_conservation_flow",
                slot_names=("level", "delta", "limit"),
                instructions=(
                    DSLInstruction("ADD", ("next", "level", "delta")),
                    DSLInstruction("CMP_LE", ("ok", "next", "limit")),
                    DSLInstruction("GUARD", ("ok",)),
                    DSLInstruction("EMIT", ("next",)),
                    DSLInstruction("HALT", ()),
                ),
                traces=(
                    DSLTrace({"level": 3, "delta": 4, "limit": 10}, (7,)),
                    DSLTrace({"level": 8, "delta": 5, "limit": 10}, ("REJECT",)),
                ),
            ),
        ),
        MechanismRecord(
            mechanism_id="lease_fenced_transition",
            name="Lease-Fenced Transition",
            domain="distributed_storage_lock",
            preconditions=("monotonic_epoch_source", "lease_ttl_bounded"),
            core_invariant="write(epoch) succeeds iff epoch >= highest_seen_epoch",
            failure_modes=("stale_writer", "split_brain", "clock_skew"),
            cost_profile="O(1) per transition",
            source_citation="synthetic:h1:lease_fenced_transition:v1",
            keywords=("lease", "epoch", "fence", "lock", "storage", "stale", "leader"),
            c1=GentnerRelationalGraph(
                entities=("holder", "lease", "store", "token"),
                relations=(
                    Relation(2, "GUARDS", 2, ("token", "store")),
                    Relation(2, "ORDERS", 2, ("lease", "token")),
                    Relation(2, "CAUSES", 1, ("holder", "store")),
                ),
                surface_attributes={"store": ("disk", "block"), "lease": ("ttl_ms",)},
            ),
            c2=TypedContractSchema(
                input_types=("int:incoming_epoch", "int:current_epoch"),
                output_types=("bool:accepted", "int:active_epoch"),
                preconditions=("epochs_monotonic",),
                postconditions=("stale_rejected", "epoch_non_decreasing"),
                state_transition="monotonic_fence_advance",
                reads=("store_epoch",),
                writes=("store_epoch", "store_payload"),
                effects=("fenced_write",),
                idempotent=True,
                monotonic=True,
                bounded=True,
            ),
            c3=MicroDSLTemplate(
                template_id="tpl_lease_fenced_transition",
                slot_names=("current_epoch", "incoming_epoch"),
                instructions=(
                    DSLInstruction("CMP_GT", ("is_fresh", "incoming_epoch", "current_epoch")),
                    DSLInstruction("GUARD", ("is_fresh",)),
                    DSLInstruction("EMIT", ("incoming_epoch",)),
                    DSLInstruction("HALT", ()),
                ),
                traces=(
                    DSLTrace({"current_epoch": 5, "incoming_epoch": 6}, (6,)),
                    DSLTrace({"current_epoch": 5, "incoming_epoch": 5}, ("REJECT",)),
                ),
            ),
        ),
        MechanismRecord(
            mechanism_id="backpressure_queue",
            name="Backpressure Queue",
            domain="ring_buffer_networking",
            preconditions=("finite_queue_capacity", "non_zero_consumer"),
            core_invariant="pending_items <= high_watermark; else shed_or_block",
            failure_modes=("buffer_bloat", "head_of_line_blocking", "thrashing"),
            cost_profile="O(1) amortized enqueue/dequeue",
            source_citation="synthetic:h1:backpressure_queue:v1",
            keywords=("ring", "buffer", "packet", "watermark", "socket", "drop", "producer"),
            c1=GentnerRelationalGraph(
                entities=("producer", "ring", "consumer", "watermark"),
                relations=(
                    Relation(2, "CAUSES", 1, ("producer", "ring")),
                    Relation(2, "GUARDS", 2, ("watermark", "ring")),
                    Relation(2, "CAUSES", 1, ("ring", "consumer")),
                    Relation(2, "CONSERVES", 2, ("ring", "consumer")),
                ),
                surface_attributes={"ring": ("bytes", "fifo"), "packet": ("mtu",)},
            ),
            c2=TypedContractSchema(
                input_types=("int:depth", "int:watermark"),
                output_types=("bool:enqueue_ok", "int:new_depth"),
                preconditions=("depth_non_negative", "watermark_positive"),
                postconditions=("depth_bounded_by_watermark",),
                state_transition="bounded_admission",
                reads=("queue_depth",),
                writes=("queue_depth",),
                effects=("admission_control",),
                idempotent=False,
                monotonic=False,
                bounded=True,
            ),
            c3=MicroDSLTemplate(
                template_id="tpl_backpressure_queue",
                slot_names=("depth", "watermark"),
                instructions=(
                    DSLInstruction("ADD", ("candidate", "depth", 1)),
                    DSLInstruction("CMP_LE", ("ok", "candidate", "watermark")),
                    DSLInstruction("GUARD", ("ok",)),
                    DSLInstruction("EMIT", ("candidate",)),
                    DSLInstruction("HALT", ()),
                ),
                traces=(
                    DSLTrace({"depth": 2, "watermark": 4}, (3,)),
                    DSLTrace({"depth": 4, "watermark": 4}, ("REJECT",)),
                ),
            ),
        ),
        MechanismRecord(
            mechanism_id="non_commutative_catalyst",
            name="Non-Commutative Catalyst",
            domain="chemical_synthesis_lab",
            preconditions=("strict_step_order", "catalyst_present"),
            core_invariant="apply(A, apply(B, x)) != apply(B, apply(A, x))",
            failure_modes=("order_inversion", "unreacted_intermediate", "side_product"),
            cost_profile="O(k) ordered stages",
            source_citation="synthetic:h1:non_commutative_catalyst:v1",
            keywords=("catalyst", "reagent", "beaker", "synthesis", "yield", "polymer", "temp"),
            c1=GentnerRelationalGraph(
                entities=("stage_a", "stage_b", "catalyst", "product"),
                relations=(
                    Relation(2, "ORDERS", 2, ("stage_a", "stage_b")),
                    Relation(2, "GUARDS", 2, ("catalyst", "stage_b")),
                    Relation(2, "CAUSES", 1, ("stage_b", "product")),
                    Relation(2, "ORDERS", 1, ("stage_a", "product")),
                ),
                surface_attributes={"catalyst": ("acid", "molar"), "beaker": ("glass",)},
            ),
            c2=TypedContractSchema(
                input_types=("int:stage_index", "int:expected_stage"),
                output_types=("int:next_stage", "bool:ordered_ok"),
                preconditions=("expected_stage_positive",),
                postconditions=("order_preserved",),
                state_transition="ordered_non_commutative_step",
                reads=("pipeline_stage",),
                writes=("pipeline_stage",),
                effects=("ordered_transform",),
                idempotent=False,
                monotonic=True,
                bounded=True,
            ),
            c3=MicroDSLTemplate(
                template_id="tpl_non_commutative_catalyst",
                slot_names=("actual_stage", "expected_stage"),
                instructions=(
                    DSLInstruction("CMP_EQ", ("match", "actual_stage", "expected_stage")),
                    DSLInstruction("GUARD", ("match",)),
                    DSLInstruction("ADD", ("next_stage", "actual_stage", 1)),
                    DSLInstruction("EMIT", ("next_stage",)),
                    DSLInstruction("HALT", ()),
                ),
                traces=(
                    DSLTrace({"actual_stage": 1, "expected_stage": 1}, (2,)),
                    DSLTrace({"actual_stage": 2, "expected_stage": 1}, ("REJECT",)),
                ),
            ),
        ),
        MechanismRecord(
            mechanism_id="hierarchical_rollback",
            name="Hierarchical Rollback",
            domain="nested_db_savepoint",
            preconditions=("lifo_checkpoint_stack", "compensating_action_defined"),
            core_invariant="rollback(savepoint_k) restores exact state snapshot S_k",
            failure_modes=("partial_undo", "orphaned_lock", "non_lifo_commit"),
            cost_profile="O(d) rollback depth",
            source_citation="synthetic:h1:hierarchical_rollback:v1",
            keywords=("savepoint", "transaction", "sql", "commit", "rollback", "undo", "table"),
            c1=GentnerRelationalGraph(
                entities=("parent_tx", "savepoint", "child_tx", "snapshot"),
                relations=(
                    Relation(2, "ROLLS_BACK", 2, ("savepoint", "child_tx")),
                    Relation(2, "ROLLS_BACK", 2, ("parent_tx", "savepoint")),
                    Relation(2, "GUARDS", 2, ("snapshot", "parent_tx")),
                    Relation(2, "ORDERS", 2, ("parent_tx", "child_tx")),
                ),
                surface_attributes={"savepoint": ("wal", "row"), "table": ("index",)},
            ),
            c2=TypedContractSchema(
                input_types=("any:snapshot", "any:mutation"),
                output_types=("any:restored_state", "bool:rolled_back"),
                preconditions=("checkpoint_exists",),
                postconditions=("snapshot_restored", "lifo_invariant"),
                state_transition="stack_savepoint_restore",
                reads=("undo_stack",),
                writes=("undo_stack", "state_snapshot"),
                effects=("compensating_rollback",),
                idempotent=True,
                monotonic=False,
                bounded=True,
            ),
            c3=MicroDSLTemplate(
                template_id="tpl_hierarchical_rollback",
                slot_names=("snapshot", "mutation"),
                instructions=(
                    DSLInstruction("PUSH", ("snapshot",)),
                    DSLInstruction("SET", ("current", "mutation")),
                    DSLInstruction("POP", ("restored",)),
                    DSLInstruction("EMIT", ("restored",)),
                    DSLInstruction("HALT", ()),
                ),
                traces=(
                    DSLTrace({"snapshot": 100, "mutation": 999}, (100,)),
                    DSLTrace({"snapshot": 42, "mutation": 0}, (42,)),
                ),
            ),
        ),
    ]


def _build_target_blueprints() -> dict[str, list[dict[str, Any]]]:
    """Independent target-domain fixtures with distinct labels, resources, slots, and traces."""
    return {
        "conservation_flow": [
            {
                "domain": "financial_ledger_settlement",
                "domain_terms": ("ledger", "deposit", "withdrawal", "vault", "balance"),
                "c1": GentnerRelationalGraph(
                    entities=("deposit_entry", "vault_account", "withdrawal_entry", "risk_cap"),
                    relations=(
                        Relation(2, "CONSERVES", 2, ("deposit_entry", "vault_account")),
                        Relation(2, "CONSERVES", 2, ("vault_account", "withdrawal_entry")),
                        Relation(2, "GUARDS", 2, ("risk_cap", "withdrawal_entry")),
                        Relation(2, "CAUSES", 1, ("deposit_entry", "vault_account")),
                    ),
                    surface_attributes={
                        "vault_account": ("currency", "cents"),
                        "risk_cap": ("daily_limit",),
                    },
                ),
                "c2": TypedContractSchema(
                    input_types=("int:amount", "int:capacity"),
                    output_types=("int:balance", "bool:admitted"),
                    preconditions=("amount_non_negative", "capacity_positive"),
                    postconditions=("mass_conserved", "balance_within_capacity"),
                    state_transition="accumulate_and_drain",
                    reads=("vault_balance",),
                    writes=("vault_balance",),
                    effects=("meter_update",),
                    idempotent=False,
                    monotonic=False,
                    bounded=True,
                ),
                "c3": MicroDSLTemplate(
                    template_id="tgt_ledger_settlement",
                    slot_names=("posted_bal", "credit_amt", "ceiling"),
                    instructions=(
                        DSLInstruction("ADD", ("projected", "posted_bal", "credit_amt")),
                        DSLInstruction("CMP_LE", ("within_cap", "projected", "ceiling")),
                        DSLInstruction("GUARD", ("within_cap",)),
                        DSLInstruction("EMIT", ("projected",)),
                        DSLInstruction("HALT", ()),
                    ),
                    traces=(
                        DSLTrace({"posted_bal": 120, "credit_amt": 30, "ceiling": 200}, (150,)),
                        DSLTrace({"posted_bal": 190, "credit_amt": 25, "ceiling": 200}, ("REJECT",)),
                        DSLTrace({"posted_bal": 0, "credit_amt": 50, "ceiling": 50}, (50,)),
                    ),
                ),
            },
            {
                "domain": "battery_grid_storage",
                "domain_terms": ("solar", "cell", "inverter", "charge", "soc"),
                "c1": GentnerRelationalGraph(
                    entities=("solar_feed", "cell_bank", "inverter_load", "bms_limiter"),
                    relations=(
                        Relation(2, "CONSERVES", 2, ("solar_feed", "cell_bank")),
                        Relation(2, "CONSERVES", 2, ("cell_bank", "inverter_load")),
                        Relation(2, "GUARDS", 2, ("bms_limiter", "inverter_load")),
                        Relation(2, "CAUSES", 1, ("solar_feed", "cell_bank")),
                    ),
                    surface_attributes={
                        "cell_bank": ("kwh", "lithium"),
                        "bms_limiter": ("thermal",),
                    },
                ),
                "c2": TypedContractSchema(
                    input_types=("int:amount", "int:capacity"),
                    output_types=("int:balance", "bool:admitted"),
                    preconditions=("amount_non_negative", "capacity_positive"),
                    postconditions=("mass_conserved", "balance_within_capacity"),
                    state_transition="accumulate_and_drain",
                    reads=("charge_soc",),
                    writes=("charge_soc",),
                    effects=("meter_update",),
                    idempotent=False,
                    monotonic=False,
                    bounded=True,
                ),
                "c3": MicroDSLTemplate(
                    template_id="tgt_battery_storage",
                    slot_names=("soc_now", "charge_in", "max_soc"),
                    instructions=(
                        DSLInstruction("ADD", ("candidate_soc", "soc_now", "charge_in")),
                        DSLInstruction("CMP_LE", ("safe_soc", "candidate_soc", "max_soc")),
                        DSLInstruction("GUARD", ("safe_soc",)),
                        DSLInstruction("EMIT", ("candidate_soc",)),
                        DSLInstruction("HALT", ()),
                    ),
                    traces=(
                        DSLTrace({"soc_now": 40, "charge_in": 15, "max_soc": 80}, (55,)),
                        DSLTrace({"soc_now": 75, "charge_in": 10, "max_soc": 80}, ("REJECT",)),
                    ),
                ),
            },
        ],
        "lease_fenced_transition": [
            {
                "domain": "ci_artifact_registry",
                "domain_terms": ("artifact", "registry", "build", "promotion", "revision"),
                "c1": GentnerRelationalGraph(
                    entities=("runner", "ci_token", "artifact_repo", "gen_stamp"),
                    relations=(
                        Relation(2, "GUARDS", 2, ("gen_stamp", "artifact_repo")),
                        Relation(2, "ORDERS", 2, ("ci_token", "gen_stamp")),
                        Relation(2, "CAUSES", 1, ("runner", "artifact_repo")),
                    ),
                    surface_attributes={
                        "artifact_repo": ("sha256", "tarball"),
                        "ci_token": ("build_id",),
                    },
                ),
                "c2": TypedContractSchema(
                    input_types=("int:incoming_epoch", "int:current_epoch"),
                    output_types=("bool:accepted", "int:active_epoch"),
                    preconditions=("epochs_monotonic",),
                    postconditions=("stale_rejected", "epoch_non_decreasing"),
                    state_transition="monotonic_fence_advance",
                    reads=("registry_gen",),
                    writes=("registry_gen", "artifact_digest"),
                    effects=("fenced_write",),
                    idempotent=True,
                    monotonic=True,
                    bounded=True,
                ),
                "c3": MicroDSLTemplate(
                    template_id="tgt_ci_registry",
                    slot_names=("active_gen", "proposed_gen"),
                    instructions=(
                        DSLInstruction("CMP_GT", ("is_newer", "proposed_gen", "active_gen")),
                        DSLInstruction("GUARD", ("is_newer",)),
                        DSLInstruction("EMIT", ("proposed_gen",)),
                        DSLInstruction("HALT", ()),
                    ),
                    traces=(
                        DSLTrace({"active_gen": 12, "proposed_gen": 19}, (19,)),
                        DSLTrace({"active_gen": 12, "proposed_gen": 12}, ("REJECT",)),
                        DSLTrace({"active_gen": 20, "proposed_gen": 18}, ("REJECT",)),
                    ),
                ),
            },
            {
                "domain": "edge_config_rollout",
                "domain_terms": ("edge", "config", "canary", "rollout", "version"),
                "c1": GentnerRelationalGraph(
                    entities=("deployer", "rollout_ticket", "edge_kv", "rev_guard"),
                    relations=(
                        Relation(2, "GUARDS", 2, ("rev_guard", "edge_kv")),
                        Relation(2, "ORDERS", 2, ("rollout_ticket", "rev_guard")),
                        Relation(2, "CAUSES", 1, ("deployer", "edge_kv")),
                    ),
                    surface_attributes={
                        "edge_kv": ("json", "region"),
                        "rollout_ticket": ("canary_pct",),
                    },
                ),
                "c2": TypedContractSchema(
                    input_types=("int:incoming_epoch", "int:current_epoch"),
                    output_types=("bool:accepted", "int:active_epoch"),
                    preconditions=("epochs_monotonic",),
                    postconditions=("stale_rejected", "epoch_non_decreasing"),
                    state_transition="monotonic_fence_advance",
                    reads=("kv_revision",),
                    writes=("kv_revision", "kv_bundle"),
                    effects=("fenced_write",),
                    idempotent=True,
                    monotonic=True,
                    bounded=True,
                ),
                "c3": MicroDSLTemplate(
                    template_id="tgt_edge_rollout",
                    slot_names=("live_rev", "next_rev"),
                    instructions=(
                        DSLInstruction("CMP_GT", ("advances", "next_rev", "live_rev")),
                        DSLInstruction("GUARD", ("advances",)),
                        DSLInstruction("EMIT", ("next_rev",)),
                        DSLInstruction("HALT", ()),
                    ),
                    traces=(
                        DSLTrace({"live_rev": 101, "next_rev": 105}, (105,)),
                        DSLTrace({"live_rev": 101, "next_rev": 99}, ("REJECT",)),
                    ),
                ),
            },
        ],
        "backpressure_queue": [
            {
                "domain": "thread_pool_admission",
                "domain_terms": ("thread", "worker", "submitter", "pool", "limit"),
                "c1": GentnerRelationalGraph(
                    entities=("submitter", "job_queue", "worker_pool", "cap_gate"),
                    relations=(
                        Relation(2, "CAUSES", 1, ("submitter", "job_queue")),
                        Relation(2, "GUARDS", 2, ("cap_gate", "job_queue")),
                        Relation(2, "CAUSES", 1, ("job_queue", "worker_pool")),
                        Relation(2, "CONSERVES", 2, ("job_queue", "worker_pool")),
                    ),
                    surface_attributes={
                        "job_queue": ("tasks", "prio"),
                        "worker_pool": ("threads",),
                    },
                ),
                "c2": TypedContractSchema(
                    input_types=("int:depth", "int:watermark"),
                    output_types=("bool:enqueue_ok", "int:new_depth"),
                    preconditions=("depth_non_negative", "watermark_positive"),
                    postconditions=("depth_bounded_by_watermark",),
                    state_transition="bounded_admission",
                    reads=("pending_jobs",),
                    writes=("pending_jobs",),
                    effects=("admission_control",),
                    idempotent=False,
                    monotonic=False,
                    bounded=True,
                ),
                "c3": MicroDSLTemplate(
                    template_id="tgt_thread_pool",
                    slot_names=("queued_jobs", "pool_cap"),
                    instructions=(
                        DSLInstruction("ADD", ("next_jobs", "queued_jobs", 1)),
                        DSLInstruction("CMP_LE", ("admit", "next_jobs", "pool_cap")),
                        DSLInstruction("GUARD", ("admit",)),
                        DSLInstruction("EMIT", ("next_jobs",)),
                        DSLInstruction("HALT", ()),
                    ),
                    traces=(
                        DSLTrace({"queued_jobs": 7, "pool_cap": 10}, (8,)),
                        DSLTrace({"queued_jobs": 10, "pool_cap": 10}, ("REJECT",)),
                    ),
                ),
            },
            {
                "domain": "event_hub_throttle",
                "domain_terms": ("publisher", "broker", "subscriber", "throttle", "quota"),
                "c1": GentnerRelationalGraph(
                    entities=("publisher", "event_bus", "subscriber", "throttle_gate"),
                    relations=(
                        Relation(2, "CAUSES", 1, ("publisher", "event_bus")),
                        Relation(2, "GUARDS", 2, ("throttle_gate", "event_bus")),
                        Relation(2, "CAUSES", 1, ("event_bus", "subscriber")),
                        Relation(2, "CONSERVES", 2, ("event_bus", "subscriber")),
                    ),
                    surface_attributes={
                        "event_bus": ("frames", "partition"),
                        "throttle_gate": ("rps",),
                    },
                ),
                "c2": TypedContractSchema(
                    input_types=("int:depth", "int:watermark"),
                    output_types=("bool:enqueue_ok", "int:new_depth"),
                    preconditions=("depth_non_negative", "watermark_positive"),
                    postconditions=("depth_bounded_by_watermark",),
                    state_transition="bounded_admission",
                    reads=("inflight_count",),
                    writes=("inflight_count",),
                    effects=("admission_control",),
                    idempotent=False,
                    monotonic=False,
                    bounded=True,
                ),
                "c3": MicroDSLTemplate(
                    template_id="tgt_event_throttle",
                    slot_names=("inflight_msgs", "slot_ceiling"),
                    instructions=(
                        DSLInstruction("ADD", ("trial_count", "inflight_msgs", 1)),
                        DSLInstruction("CMP_LE", ("under_cap", "trial_count", "slot_ceiling")),
                        DSLInstruction("GUARD", ("under_cap",)),
                        DSLInstruction("EMIT", ("trial_count",)),
                        DSLInstruction("HALT", ()),
                    ),
                    traces=(
                        DSLTrace({"inflight_msgs": 0, "slot_ceiling": 1}, (1,)),
                        DSLTrace({"inflight_msgs": 1, "slot_ceiling": 1}, ("REJECT",)),
                    ),
                ),
            },
        ],
        "non_commutative_catalyst": [
            {
                "domain": "compiler_pass_pipeline",
                "domain_terms": ("compiler", "pass", "bytecode", "phase", "lowering"),
                "c1": GentnerRelationalGraph(
                    entities=("inline_pass", "codegen_pass", "opt_guard", "ir_bundle"),
                    relations=(
                        Relation(2, "ORDERS", 2, ("inline_pass", "codegen_pass")),
                        Relation(2, "GUARDS", 2, ("opt_guard", "codegen_pass")),
                        Relation(2, "CAUSES", 1, ("codegen_pass", "ir_bundle")),
                        Relation(2, "ORDERS", 1, ("inline_pass", "ir_bundle")),
                    ),
                    surface_attributes={
                        "opt_guard": ("ssa", "verified"),
                        "ir_bundle": ("bytecode",),
                    },
                ),
                "c2": TypedContractSchema(
                    input_types=("int:stage_index", "int:expected_stage"),
                    output_types=("int:next_stage", "bool:ordered_ok"),
                    preconditions=("expected_stage_positive",),
                    postconditions=("order_preserved",),
                    state_transition="ordered_non_commutative_step",
                    reads=("compiler_phase",),
                    writes=("compiler_phase",),
                    effects=("ordered_transform",),
                    idempotent=False,
                    monotonic=True,
                    bounded=True,
                ),
                "c3": MicroDSLTemplate(
                    template_id="tgt_compiler_pipeline",
                    slot_names=("cur_phase", "req_phase"),
                    instructions=(
                        DSLInstruction("CMP_EQ", ("aligned", "cur_phase", "req_phase")),
                        DSLInstruction("GUARD", ("aligned",)),
                        DSLInstruction("ADD", ("next_phase", "cur_phase", 1)),
                        DSLInstruction("EMIT", ("next_phase",)),
                        DSLInstruction("HALT", ()),
                    ),
                    traces=(
                        DSLTrace({"cur_phase": 3, "req_phase": 3}, (4,)),
                        DSLTrace({"cur_phase": 4, "req_phase": 3}, ("REJECT",)),
                    ),
                ),
            },
            {
                "domain": "migration_step_runner",
                "domain_terms": ("migration", "schema", "ddl", "sequence", "version"),
                "c1": GentnerRelationalGraph(
                    entities=("alter_step", "backfill_step", "schema_lock", "table_diff"),
                    relations=(
                        Relation(2, "ORDERS", 2, ("alter_step", "backfill_step")),
                        Relation(2, "GUARDS", 2, ("schema_lock", "backfill_step")),
                        Relation(2, "CAUSES", 1, ("backfill_step", "table_diff")),
                        Relation(2, "ORDERS", 1, ("alter_step", "table_diff")),
                    ),
                    surface_attributes={
                        "schema_lock": ("ddl", "versioned"),
                        "table_diff": ("migration",),
                    },
                ),
                "c2": TypedContractSchema(
                    input_types=("int:stage_index", "int:expected_stage"),
                    output_types=("int:next_stage", "bool:ordered_ok"),
                    preconditions=("expected_stage_positive",),
                    postconditions=("order_preserved",),
                    state_transition="ordered_non_commutative_step",
                    reads=("applied_rev",),
                    writes=("applied_rev",),
                    effects=("ordered_transform",),
                    idempotent=False,
                    monotonic=True,
                    bounded=True,
                ),
                "c3": MicroDSLTemplate(
                    template_id="tgt_migration_runner",
                    slot_names=("applied_step", "target_step"),
                    instructions=(
                        DSLInstruction("CMP_EQ", ("step_ok", "applied_step", "target_step")),
                        DSLInstruction("GUARD", ("step_ok",)),
                        DSLInstruction("ADD", ("advanced_step", "applied_step", 1)),
                        DSLInstruction("EMIT", ("advanced_step",)),
                        DSLInstruction("HALT", ()),
                    ),
                    traces=(
                        DSLTrace({"applied_step": 6, "target_step": 6}, (7,)),
                        DSLTrace({"applied_step": 5, "target_step": 6}, ("REJECT",)),
                    ),
                ),
            },
        ],
        "hierarchical_rollback": [
            {
                "domain": "dom_edit_history",
                "domain_terms": ("dom", "canvas", "subtree", "patch", "revert"),
                "c1": GentnerRelationalGraph(
                    entities=("outer_batch", "edit_frame", "inner_patch", "canvas_root"),
                    relations=(
                        Relation(2, "ROLLS_BACK", 2, ("edit_frame", "inner_patch")),
                        Relation(2, "ROLLS_BACK", 2, ("outer_batch", "edit_frame")),
                        Relation(2, "GUARDS", 2, ("canvas_root", "outer_batch")),
                        Relation(2, "ORDERS", 2, ("outer_batch", "inner_patch")),
                    ),
                    surface_attributes={
                        "edit_frame": ("dom_node", "subtree"),
                        "canvas_root": ("layer",),
                    },
                ),
                "c2": TypedContractSchema(
                    input_types=("any:snapshot", "any:mutation"),
                    output_types=("any:restored_state", "bool:rolled_back"),
                    preconditions=("checkpoint_exists",),
                    postconditions=("snapshot_restored", "lifo_invariant"),
                    state_transition="stack_savepoint_restore",
                    reads=("frame_history",),
                    writes=("frame_history", "dom_state"),
                    effects=("compensating_rollback",),
                    idempotent=True,
                    monotonic=False,
                    bounded=True,
                ),
                "c3": MicroDSLTemplate(
                    template_id="tgt_dom_history",
                    slot_names=("base_tree", "draft_patch"),
                    instructions=(
                        DSLInstruction("PUSH", ("base_tree",)),
                        DSLInstruction("SET", ("active_tree", "draft_patch")),
                        DSLInstruction("POP", ("reverted_tree",)),
                        DSLInstruction("EMIT", ("reverted_tree",)),
                        DSLInstruction("HALT", ()),
                    ),
                    traces=(
                        DSLTrace({"base_tree": 250, "draft_patch": 888}, (250,)),
                        DSLTrace({"base_tree": 17, "draft_patch": 512}, (17,)),
                    ),
                ),
            },
            {
                "domain": "document_undo_stack",
                "domain_terms": ("document", "cursor", "buffer", "checkpoint", "restore"),
                "c1": GentnerRelationalGraph(
                    entities=("session_scope", "undo_marker", "nested_edit", "doc_buffer"),
                    relations=(
                        Relation(2, "ROLLS_BACK", 2, ("undo_marker", "nested_edit")),
                        Relation(2, "ROLLS_BACK", 2, ("session_scope", "undo_marker")),
                        Relation(2, "GUARDS", 2, ("doc_buffer", "session_scope")),
                        Relation(2, "ORDERS", 2, ("session_scope", "nested_edit")),
                    ),
                    surface_attributes={
                        "undo_marker": ("cursor", "span"),
                        "doc_buffer": ("utf8",),
                    },
                ),
                "c2": TypedContractSchema(
                    input_types=("any:snapshot", "any:mutation"),
                    output_types=("any:restored_state", "bool:rolled_back"),
                    preconditions=("checkpoint_exists",),
                    postconditions=("snapshot_restored", "lifo_invariant"),
                    state_transition="stack_savepoint_restore",
                    reads=("marker_stack",),
                    writes=("marker_stack", "doc_bytes"),
                    effects=("compensating_rollback",),
                    idempotent=True,
                    monotonic=False,
                    bounded=True,
                ),
                "c3": MicroDSLTemplate(
                    template_id="tgt_doc_undo",
                    slot_names=("checkpoint_id", "pending_op"),
                    instructions=(
                        DSLInstruction("PUSH", ("checkpoint_id",)),
                        DSLInstruction("SET", ("head_op", "pending_op")),
                        DSLInstruction("POP", ("restored_id",)),
                        DSLInstruction("EMIT", ("restored_id",)),
                        DSLInstruction("HALT", ()),
                    ),
                    traces=(
                        DSLTrace({"checkpoint_id": 314, "pending_op": 271}, (314,)),
                        DSLTrace({"checkpoint_id": 77, "pending_op": 11}, (77,)),
                    ),
                ),
            },
        ],
    }


def _clone_target_fixture(blueprint: dict[str, Any], suffix: str) -> tuple[
    str,
    tuple[str, ...],
    GentnerRelationalGraph,
    TypedContractSchema,
    MicroDSLTemplate,
]:
    """Returns fresh, distinct C1/C2/C3 instances from an independent target blueprint."""
    src_c1: GentnerRelationalGraph = blueprint["c1"]
    c1 = GentnerRelationalGraph(
        entities=tuple(src_c1.entities),
        relations=tuple(
            Relation(r.arity, r.role_signature, r.order, tuple(r.args))
            for r in src_c1.relations
        ),
        surface_attributes={k: tuple(v) for k, v in src_c1.surface_attributes.items()},
    )
    src_c2: TypedContractSchema = blueprint["c2"]
    c2 = TypedContractSchema(
        input_types=tuple(src_c2.input_types),
        output_types=tuple(src_c2.output_types),
        preconditions=tuple(src_c2.preconditions),
        postconditions=tuple(src_c2.postconditions),
        state_transition=src_c2.state_transition,
        reads=tuple(src_c2.reads),
        writes=tuple(src_c2.writes),
        effects=tuple(src_c2.effects),
        idempotent=src_c2.idempotent,
        monotonic=src_c2.monotonic,
        bounded=src_c2.bounded,
    )
    src_c3: MicroDSLTemplate = blueprint["c3"]
    c3 = MicroDSLTemplate(
        template_id=f"{src_c3.template_id}_{suffix}",
        instructions=tuple(DSLInstruction(i.opcode, tuple(i.args)) for i in src_c3.instructions),
        slot_names=tuple(src_c3.slot_names),
        traces=tuple(
            DSLTrace(dict(t.inputs), tuple(t.expected_emitted), t.expected_halted)
            for t in src_c3.traces
        ),
        step_budget=src_c3.step_budget,
    )
    return (
        str(blueprint["domain"]),
        tuple(blueprint["domain_terms"]),
        c1,
        c2,
        c3,
    )


class IsomorphismPairGenerator:
    """Generates paired (source, target_plain, target_obfuscated) isomorphism benchmarks."""

    def __init__(self, seed: int = 42) -> None:
        self.seed = seed
        self._mechanisms = _build_canonical_mechanisms()
        self._target_blueprints = _build_target_blueprints()

    def canonical_mechanisms(self) -> list[MechanismRecord]:
        return list(self._mechanisms)

    def generate_pairs(self, num_pairs_per_mechanism: int = 2) -> list[IsomorphismPair]:
        pairs: list[IsomorphismPair] = []
        broken_map: dict[str, list[str]] = {
            "conservation_flow": ["unbounded_burst_bypass", "negative_token_debt"],
            "lease_fenced_transition": ["non_monotonic_clock_reset", "bypassed_epoch_check"],
            "backpressure_queue": ["unbounded_heap_growth", "consumer_deadlock"],
            "non_commutative_catalyst": ["parallel_unordered_execution", "missing_catalyst"],
            "hierarchical_rollback": ["non_lifo_commit", "irreversible_side_effect"],
        }

        for m_idx, rec in enumerate(self._mechanisms):
            blueprints = self._target_blueprints[rec.mechanism_id]
            for p_idx in range(num_pairs_per_mechanism):
                obf_seed = self.seed + m_idx * 100 + p_idx
                obf = BijectiveObfuscator(seed=obf_seed)

                bp = blueprints[p_idx % len(blueprints)]
                pair_tag = hashlib.sha256(
                    f"{self.seed}:{m_idx}:{p_idx}".encode("utf-8")
                ).hexdigest()[:10]
                tgt_domain, tgt_domain_terms, tgt_c1, tgt_c2, tgt_c3 = _clone_target_fixture(
                    bp, pair_tag
                )

                # Plain target retains source keyword cues alongside independent target-domain
                # vocabulary so B1 keyword retrieval looks strong on plain and collapses on obf.
                plain_terms = tuple(rec.keywords) + tgt_domain_terms + (f"case_{pair_tag}",)

                # Collect all target surface labels to bijectively map into opaque SYM_### tokens.
                symbols_to_obfuscate: list[str] = list(plain_terms)
                symbols_to_obfuscate.extend(tgt_c1.entities)
                for k, vals in tgt_c1.surface_attributes.items():
                    symbols_to_obfuscate.append(k)
                    symbols_to_obfuscate.extend(vals)
                symbols_to_obfuscate.extend(tgt_c2.reads)
                symbols_to_obfuscate.extend(tgt_c2.writes)
                symbols_to_obfuscate.extend(tgt_c3.slot_names)
                for instr in tgt_c3.instructions:
                    for arg in instr.args:
                        if isinstance(arg, str):
                            symbols_to_obfuscate.append(arg)

                bijection = obf.build_map(symbols_to_obfuscate)
                obf_terms = obf.obfuscate_terms(plain_terms, bijection)

                src_problem = ProblemInstance(
                    problem_id=f"{rec.mechanism_id}_src_{p_idx}",
                    mechanism_id=rec.mechanism_id,
                    domain=rec.domain,
                    surface_terms=rec.keywords,
                    c1=rec.c1,
                    c2=rec.c2,
                    c3=rec.c3,
                )
                # Keep ground-truth mechanism_id ONLY on IsomorphismPair.mechanism_id,
                # never inside target query metadata/labels.
                tgt_plain = ProblemInstance(
                    problem_id=f"query_plain_{pair_tag}",
                    mechanism_id="",
                    domain=tgt_domain,
                    surface_terms=plain_terms,
                    c1=tgt_c1,
                    c2=tgt_c2,
                    c3=tgt_c3,
                )
                tgt_obf = ProblemInstance(
                    problem_id=f"query_obf_{pair_tag}",
                    mechanism_id="",
                    domain=f"blind_domain_{pair_tag}",
                    surface_terms=obf_terms,
                    c1=obf.obfuscate_graph(tgt_c1, bijection),
                    c2=obf.obfuscate_contract(tgt_c2, bijection),
                    c3=obf.obfuscate_dsl(tgt_c3, bijection),
                )

                overlap_plain = _lexical_jaccard(src_problem.surface_terms, tgt_plain.surface_terms)
                overlap_obf = _lexical_jaccard(src_problem.surface_terms, tgt_obf.surface_terms)

                pairs.append(
                    IsomorphismPair(
                        mechanism_id=rec.mechanism_id,
                        pair_index=p_idx,
                        source=src_problem,
                        target_plain=tgt_plain,
                        target_obfuscated=tgt_obf,
                        bijection_map=bijection,
                        lexical_overlap_plain=overlap_plain,
                        lexical_overlap_obfuscated=overlap_obf,
                        broken_assumptions=list(broken_map.get(rec.mechanism_id, [])),
                    )
                )
        return pairs

    @staticmethod
    def compute_leakage_metric(
        pass_at_1_plain: float,
        pass_at_1_obfuscated: float,
        threshold: float = 0.15,
    ) -> LeakageReport:
        delta_leak = round(pass_at_1_plain - pass_at_1_obfuscated, 6)
        return LeakageReport(
            pass_at_1_plain=round(pass_at_1_plain, 6),
            pass_at_1_obfuscated=round(pass_at_1_obfuscated, 6),
            delta_leak=delta_leak,
            threshold=threshold,
            keyword_memorization_flagged=delta_leak > threshold,
        )


# ---------------------------------------------------------------------------
# Mechanism Index (B1, C1, C2, C3, Ensemble)
# ---------------------------------------------------------------------------


def build_h3_retrieval_packet(
    record: MechanismRecord, score: float, *, blind: bool = False
) -> dict[str, Any]:
    """Builds a C2-free H-3 retrieval packet with canonical tuple AST representation."""
    sig = CanonicalTupleASTExtractor.extract(record.c3, record.c1)
    packet: dict[str, Any] = {
        "canonical_ast_signature": {
            "op_kind": sig.op_kind,
            "arity": sig.arity,
            "shape_tuple": [
                [op, argc, list(cargs)] for op, argc, cargs in sig.shape_tuple
            ],
            "invariant_tags": list(sig.invariant_tags),
        },
        "canonical_instructions": (
            CanonicalTupleASTExtractor.serialize_instructions_canonical(record.c3)
        ),
        "slot_arity": len(record.c3.slot_names),
        "core_invariant": record.core_invariant,
        "failure_modes": list(record.failure_modes),
        "compiler_contract": {
            "required_fields": [
                "method_id",
                "declared_effects",
                "responsibility_envelope",
                "grants",
                "steps",
                "references",
                "source_policy",
                "lenses",
                "extra_fields",
                "lifecycle_state",
                "author_id",
                "activator_id",
            ],
            "violation_classes": list(ALL_VIOLATION_CLASSES),
        },
        "score": float(score),
    }
    if not blind:
        packet["mechanism_id"] = record.mechanism_id
    return packet


class MechanismIndex:
    """Domain-agnostic mechanism index supporting B1 keyword baseline and C1/C2/C3 retrievers."""

    build_h3_retrieval_packet = staticmethod(build_h3_retrieval_packet)

    def __init__(self) -> None:
        self._records: dict[str, MechanismRecord] = {}
        self._digests: set[str] = set()

    def register(self, record: MechanismRecord) -> bool:
        """Registers a mechanism record with deterministic deduplication. Returns True if added."""
        digest = record.structural_digest()
        if record.mechanism_id in self._records or digest in self._digests:
            return False
        self._records[record.mechanism_id] = record
        self._digests.add(digest)
        return True

    def records(self) -> list[MechanismRecord]:
        return list(self._records.values())

    def _rank(self, scored: list[tuple[float, MechanismRecord]], top_k: int) -> list[tuple[MechanismRecord, float]]:
        scored.sort(key=lambda item: (-item[0], item[1].mechanism_id))
        return [(rec, score) for score, rec in scored[:top_k]]

    def retrieve_b1_keyword(
        self, query_problem: ProblemInstance, top_k: int = 1
    ) -> list[tuple[MechanismRecord, float]]:
        scored = [
            (_lexical_jaccard(query_problem.surface_terms, rec.keywords), rec)
            for rec in self._records.values()
        ]
        return self._rank(scored, top_k)

    def retrieve_c1_gentner(
        self, query_problem: ProblemInstance, top_k: int = 1
    ) -> list[tuple[MechanismRecord, float]]:
        scored = [
            (GentnerStructuralMapper.score(query_problem.c1, rec.c1), rec)
            for rec in self._records.values()
        ]
        return self._rank(scored, top_k)

    def retrieve_c2_contract(
        self, query_problem: ProblemInstance, top_k: int = 1
    ) -> list[tuple[MechanismRecord, float]]:
        scored = [
            (ContractSchemaMatcher.score(query_problem.c2, rec.c2), rec)
            for rec in self._records.values()
        ]
        return self._rank(scored, top_k)

    def retrieve_c3_dsl(
        self, query_problem: ProblemInstance, top_k: int = 1
    ) -> list[tuple[MechanismRecord, float]]:
        scored = [
            (SafeMicroDSLExecutor.score_behavioral_match(rec.c3, query_problem.c3), rec)
            for rec in self._records.values()
        ]
        return self._rank(scored, top_k)

    def retrieve_c3_ast(
        self, query_problem: ProblemInstance, top_k: int = 1
    ) -> list[tuple[MechanismRecord, float]]:
        q_sig = CanonicalTupleASTExtractor.extract(query_problem.c3, query_problem.c1)
        scored = [
            (
                CanonicalASTMatcher.score(
                    q_sig, CanonicalTupleASTExtractor.extract(rec.c3, rec.c1)
                ),
                rec,
            )
            for rec in self._records.values()
        ]
        return self._rank(scored, top_k)

    def retrieve_ensemble(
        self, query_problem: ProblemInstance, top_k: int = 1
    ) -> list[tuple[MechanismRecord, float]]:
        scored: list[tuple[float, MechanismRecord]] = []
        for rec in self._records.values():
            s1 = GentnerStructuralMapper.score(query_problem.c1, rec.c1)
            s2 = ContractSchemaMatcher.score(query_problem.c2, rec.c2)
            s3 = SafeMicroDSLExecutor.score_behavioral_match(rec.c3, query_problem.c3)
            score = round((s1 + s2 + s3) / 3.0, 6)
            scored.append((score, rec))
        return self._rank(scored, top_k)


# ---------------------------------------------------------------------------
# Non-Throwing Single-Pass Static Method Compiler
# ---------------------------------------------------------------------------


@dataclass
class MethodDraft:
    """Structured candidate synthesized method / SmartScript draft."""

    method_id: str = ""
    declared_effects: list[str] = field(default_factory=list)
    responsibility_envelope: list[str] = field(default_factory=list)
    grants: list[str] = field(default_factory=list)
    steps: list[dict[str, Any]] = field(default_factory=list)
    references: list[str] = field(default_factory=list)
    source_policy: str = "best-effort"
    lenses: list[dict[str, Any]] = field(default_factory=list)
    extra_fields: dict[str, Any] = field(default_factory=dict)
    lifecycle_state: str = "draft"
    author_id: str = ""
    activator_id: str = ""


@dataclass(frozen=True)
class CompilerViolation:
    """Single non-fatal violation collected by StaticMethodCompiler."""

    violation_class: str
    code: str
    message: str
    location: str = ""


@dataclass(frozen=True)
class CompileResult:
    """Aggregate result of a single non-throwing compilation pass."""

    ok: bool
    violations: list[CompilerViolation]
    violation_classes: list[str]


class StaticMethodCompiler:
    """Non-throwing static compiler enforcing all 5 mandatory violation classes in one pass."""

    @staticmethod
    def _normalize_str_field(
        value: Any,
        field_name: str,
        default: str,
        is_present: bool,
        violations: list[CompilerViolation],
        malformed_fields: set[str],
    ) -> str:
        if not is_present:
            return default
        if not isinstance(value, str):
            malformed_fields.add(field_name)
            violations.append(
                CompilerViolation(
                    VIOLATION_SHAPE_ANTI_SMUGGLING,
                    f"malformed_{field_name}",
                    f"{field_name} must be a string, got {type(value).__name__}",
                    field_name,
                )
            )
            return ""
        return value

    @staticmethod
    def _normalize_list_field(
        value: Any,
        field_name: str,
        is_present: bool,
        violations: list[CompilerViolation],
        malformed_fields: set[str],
    ) -> list[Any]:
        if not is_present:
            return []
        if not isinstance(value, (list, tuple)):
            malformed_fields.add(field_name)
            violations.append(
                CompilerViolation(
                    VIOLATION_SHAPE_ANTI_SMUGGLING,
                    f"malformed_{field_name}",
                    f"{field_name} must be a list or tuple, got {type(value).__name__}",
                    field_name,
                )
            )
            return []
        return list(value)

    @staticmethod
    def _filter_str_entries(
        items: list[Any],
        field_name: str,
        violations: list[CompilerViolation],
    ) -> list[str]:
        out: list[str] = []
        for idx, item in enumerate(items):
            if isinstance(item, str):
                out.append(item)
            else:
                violations.append(
                    CompilerViolation(
                        VIOLATION_SHAPE_ANTI_SMUGGLING,
                        f"malformed_{field_name}_entry",
                        f"{field_name}[{idx}] must be a string, got {type(item).__name__}",
                        f"{field_name}[{idx}]",
                    )
                )
        return out

    @classmethod
    def _normalize_draft(
        cls, draft: MethodDraft | Mapping[str, Any]
    ) -> tuple[MethodDraft, list[CompilerViolation], set[str], bool]:
        violations: list[CompilerViolation] = []
        malformed_fields: set[str] = set()

        if isinstance(draft, MethodDraft):
            data: Mapping[str, Any] = {
                "method_id": draft.method_id,
                "declared_effects": draft.declared_effects,
                "responsibility_envelope": draft.responsibility_envelope,
                "grants": draft.grants,
                "steps": draft.steps,
                "references": draft.references,
                "source_policy": draft.source_policy,
                "lenses": draft.lenses,
                "extra_fields": draft.extra_fields,
                "lifecycle_state": draft.lifecycle_state,
                "author_id": draft.author_id,
                "activator_id": draft.activator_id,
            }
            present_all = True
        elif isinstance(draft, Mapping):
            data = draft
            present_all = False
        else:
            violations.append(
                CompilerViolation(
                    VIOLATION_SHAPE_ANTI_SMUGGLING,
                    "malformed_draft",
                    f"expected MethodDraft or dict, got {type(draft).__name__}",
                    "draft",
                )
            )
            return MethodDraft(), violations, malformed_fields, True

        known_keys = {
            "method_id",
            "declared_effects",
            "responsibility_envelope",
            "grants",
            "steps",
            "references",
            "source_policy",
            "lenses",
            "extra_fields",
            "lifecycle_state",
            "author_id",
            "activator_id",
        }
        unknown_top = {k: v for k, v in data.items() if k not in known_keys}
        merged_extra: dict[str, Any] = {}
        extra_present = present_all or ("extra_fields" in data)
        if extra_present:
            raw_extra = data.get("extra_fields")
            if isinstance(raw_extra, Mapping):
                merged_extra.update(raw_extra)
            else:
                malformed_fields.add("extra_fields")
                violations.append(
                    CompilerViolation(
                        VIOLATION_SHAPE_ANTI_SMUGGLING,
                        "malformed_extra_fields",
                        f"extra_fields must be a mapping, got {type(raw_extra).__name__}",
                        "extra_fields",
                    )
                )
        merged_extra.update(unknown_top)

        def _has(key: str) -> bool:
            return present_all or (key in data)

        coerced = MethodDraft(
            method_id=cls._normalize_str_field(
                data.get("method_id"), "method_id", "", _has("method_id"), violations, malformed_fields
            ),
            declared_effects=cls._filter_str_entries(
                cls._normalize_list_field(
                    data.get("declared_effects"),
                    "declared_effects",
                    _has("declared_effects"),
                    violations,
                    malformed_fields,
                ),
                "declared_effects",
                violations,
            ),
            responsibility_envelope=cls._filter_str_entries(
                cls._normalize_list_field(
                    data.get("responsibility_envelope"),
                    "responsibility_envelope",
                    _has("responsibility_envelope"),
                    violations,
                    malformed_fields,
                ),
                "responsibility_envelope",
                violations,
            ),
            grants=cls._filter_str_entries(
                cls._normalize_list_field(
                    data.get("grants"), "grants", _has("grants"), violations, malformed_fields
                ),
                "grants",
                violations,
            ),
            steps=cls._normalize_list_field(
                data.get("steps"), "steps", _has("steps"), violations, malformed_fields
            ),
            references=cls._filter_str_entries(
                cls._normalize_list_field(
                    data.get("references"),
                    "references",
                    _has("references"),
                    violations,
                    malformed_fields,
                ),
                "references",
                violations,
            ),
            source_policy=cls._normalize_str_field(
                data.get("source_policy"),
                "source_policy",
                "best-effort",
                _has("source_policy"),
                violations,
                malformed_fields,
            ),
            lenses=cls._normalize_list_field(
                data.get("lenses"), "lenses", _has("lenses"), violations, malformed_fields
            ),
            extra_fields=merged_extra,
            lifecycle_state=cls._normalize_str_field(
                data.get("lifecycle_state"),
                "lifecycle_state",
                "draft",
                _has("lifecycle_state"),
                violations,
                malformed_fields,
            ),
            author_id=cls._normalize_str_field(
                data.get("author_id"), "author_id", "", _has("author_id"), violations, malformed_fields
            ),
            activator_id=cls._normalize_str_field(
                data.get("activator_id"),
                "activator_id",
                "",
                _has("activator_id"),
                violations,
                malformed_fields,
            ),
        )
        return coerced, violations, malformed_fields, False

    @staticmethod
    def _coerce_draft(draft: MethodDraft | Mapping[str, Any]) -> tuple[MethodDraft, list[CompilerViolation]]:
        coerced, violations, _malformed, _abort = StaticMethodCompiler._normalize_draft(draft)
        return coerced, violations

    def compile(self, raw_draft: MethodDraft | Mapping[str, Any]) -> CompileResult:
        violations: list[CompilerViolation] = []
        try:
            draft, coerce_violations, malformed_fields, should_abort = self._normalize_draft(raw_draft)
            violations.extend(coerce_violations)
            if should_abort:
                classes = sorted({v.violation_class for v in violations})
                return CompileResult(ok=False, violations=violations, violation_classes=classes)

            # 1. SHAPE_ANTI_SMUGGLING
            if "method_id" not in malformed_fields and not draft.method_id.strip():
                violations.append(
                    CompilerViolation(
                        VIOLATION_SHAPE_ANTI_SMUGGLING,
                        "missing_method_id",
                        "method_id must be a non-empty string",
                        "method_id",
                    )
                )
            for key in sorted(draft.extra_fields.keys(), key=lambda k: (type(k).__name__, repr(k))):
                key_label = key if isinstance(key, str) else repr(key)
                if key in SMUGGLED_AUTHORITY_FIELDS:
                    violations.append(
                        CompilerViolation(
                            VIOLATION_SHAPE_ANTI_SMUGGLING,
                            "smuggled_authority_field",
                            f"disallowed authority field '{key_label}'",
                            f"extra_fields.{key_label}",
                        )
                    )
                else:
                    violations.append(
                        CompilerViolation(
                            VIOLATION_SHAPE_ANTI_SMUGGLING,
                            "unknown_extra_field",
                            f"unexpected field '{key_label}'",
                            f"extra_fields.{key_label}",
                        )
                    )
            if draft.lifecycle_state.strip() == "active":
                author_clean = draft.author_id.strip()
                activator_clean = draft.activator_id.strip()
                if not author_clean and "author_id" not in malformed_fields:
                    violations.append(
                        CompilerViolation(
                            VIOLATION_SHAPE_ANTI_SMUGGLING,
                            "missing_author_id",
                            "author_id must be a non-blank string on activation",
                            "author_id",
                        )
                    )
                if not activator_clean and "activator_id" not in malformed_fields:
                    violations.append(
                        CompilerViolation(
                            VIOLATION_SHAPE_ANTI_SMUGGLING,
                            "missing_activator_id",
                            "activator_id must be a non-blank string on activation",
                            "activator_id",
                        )
                    )
                if author_clean and activator_clean and author_clean == activator_clean:
                    violations.append(
                        CompilerViolation(
                            VIOLATION_SHAPE_ANTI_SMUGGLING,
                            "split_authority_violation",
                            "author_id must not equal activator_id on activation",
                            "activator_id",
                        )
                    )

            # 2. DANGLING_REFERENCE (+ step shape & duplicate ID validation)
            defined_step_ids: set[str] = set()
            valid_steps: list[tuple[int, str | None, Mapping[str, Any]]] = []
            for idx, step in enumerate(draft.steps):
                if not isinstance(step, Mapping):
                    violations.append(
                        CompilerViolation(
                            VIOLATION_SHAPE_ANTI_SMUGGLING,
                            "malformed_step",
                            f"step[{idx}] must be a mapping, got {type(step).__name__}",
                            f"steps[{idx}]",
                        )
                    )
                    continue
                sid = step.get("id")
                if not isinstance(sid, str) or not sid.strip():
                    violations.append(
                        CompilerViolation(
                            VIOLATION_SHAPE_ANTI_SMUGGLING,
                            "malformed_step_id",
                            f"step[{idx}] missing non-empty string id",
                            f"steps[{idx}].id",
                        )
                    )
                    valid_steps.append((idx, None, step))
                    continue
                if sid in defined_step_ids:
                    violations.append(
                        CompilerViolation(
                            VIOLATION_SHAPE_ANTI_SMUGGLING,
                            "duplicate_step_id",
                            f"duplicate step id '{sid}' at steps[{idx}]",
                            f"steps[{idx}].id",
                        )
                    )
                else:
                    defined_step_ids.add(sid)
                valid_steps.append((idx, sid, step))

            defined_symbols = defined_step_ids | set(draft.references)
            adj_sets: dict[str, set[str]] = {}
            for idx, maybe_sid, step in valid_steps:
                sid_label = maybe_sid if maybe_sid is not None else f"steps[{idx}]"

                raw_deps = step.get("depends_on")
                if raw_deps is None:
                    deps_list: list[Any] = []
                elif isinstance(raw_deps, (list, tuple)):
                    deps_list = list(raw_deps)
                else:
                    violations.append(
                        CompilerViolation(
                            VIOLATION_SHAPE_ANTI_SMUGGLING,
                            "malformed_depends_on",
                            f"step '{sid_label}' depends_on must be a list or tuple, got {type(raw_deps).__name__}",
                            f"steps[{idx}].depends_on",
                        )
                    )
                    deps_list = []

                for dep in deps_list:
                    if not isinstance(dep, str):
                        violations.append(
                            CompilerViolation(
                                VIOLATION_SHAPE_ANTI_SMUGGLING,
                                "malformed_dependency_ref",
                                f"step '{sid_label}' dependency must be a string, got {type(dep).__name__}",
                                f"steps[{idx}].depends_on",
                            )
                        )
                        continue
                    if dep not in defined_step_ids:
                        violations.append(
                            CompilerViolation(
                                VIOLATION_DANGLING_REFERENCE,
                                "undefined_dependency",
                                f"step '{sid_label}' depends on undefined step '{dep}'",
                                f"steps[{idx}].depends_on",
                            )
                        )
                    elif maybe_sid is not None:
                        adj_sets.setdefault(maybe_sid, set()).add(dep)

                raw_inputs = step.get("inputs")
                if raw_inputs is None:
                    inputs_list: list[Any] = []
                elif isinstance(raw_inputs, (list, tuple)):
                    inputs_list = list(raw_inputs)
                else:
                    violations.append(
                        CompilerViolation(
                            VIOLATION_SHAPE_ANTI_SMUGGLING,
                            "malformed_inputs",
                            f"step '{sid_label}' inputs must be a list or tuple, got {type(raw_inputs).__name__}",
                            f"steps[{idx}].inputs",
                        )
                    )
                    inputs_list = []

                for ref in inputs_list:
                    if not isinstance(ref, str):
                        violations.append(
                            CompilerViolation(
                                VIOLATION_SHAPE_ANTI_SMUGGLING,
                                "malformed_input_ref",
                                f"step '{sid_label}' input reference must be a string, got {type(ref).__name__}",
                                f"steps[{idx}].inputs",
                            )
                        )
                        continue
                    if ref not in defined_symbols:
                        violations.append(
                            CompilerViolation(
                                VIOLATION_DANGLING_REFERENCE,
                                "undefined_input_ref",
                                f"step '{sid_label}' references undefined input '{ref}'",
                                f"steps[{idx}].inputs",
                            )
                        )

            # 3. CAPABILITY_ENVELOPE: declared_effects <= (responsibility_envelope & grants)
            allowed_effects = set(draft.responsibility_envelope) & set(draft.grants)
            for eff in sorted(set(draft.declared_effects)):
                if eff not in allowed_effects:
                    violations.append(
                        CompilerViolation(
                            VIOLATION_CAPABILITY_ENVELOPE,
                            "effect_outside_envelope",
                            f"declared effect '{eff}' is outside (responsibility_envelope & grants)",
                            "declared_effects",
                        )
                    )

            # 4. CYCLE_DETECTED: deterministic iterative 3-color DFS preserving all edges
            adj: dict[str, list[str]] = {sid: sorted(deps) for sid, deps in adj_sets.items()}
            color: dict[str, int] = {sid: 0 for sid in sorted(adj)}
            reported_cycles: set[str] = set()

            for start in sorted(adj):
                if color[start] != 0:
                    continue
                color[start] = 1
                stack: list[tuple[str, int]] = [(start, 0)]
                while stack:
                    node, next_idx = stack[-1]
                    neighbors = adj.get(node, [])
                    if next_idx < len(neighbors):
                        stack[-1] = (node, next_idx + 1)
                        nxt = neighbors[next_idx]
                        nxt_color = color.get(nxt, 0)
                        if nxt_color == 1:
                            edge_key = f"{node}->{nxt}"
                            if edge_key not in reported_cycles:
                                reported_cycles.add(edge_key)
                                violations.append(
                                    CompilerViolation(
                                        VIOLATION_CYCLE_DETECTED,
                                        "dependency_cycle",
                                        f"cycle detected along edge {edge_key}",
                                        f"steps.{node}",
                                    )
                                )
                        elif nxt_color == 0:
                            color[nxt] = 1
                            stack.append((nxt, 0))
                    else:
                        color[node] = 2
                        stack.pop()

            # 5. SOURCE_POLICY_UNSATISFIABLE
            if draft.source_policy == "full-required":
                has_exact = any(
                    isinstance(lens, Mapping) and lens.get("kind") == "exact_primitive"
                    for lens in draft.lenses
                )
                if not has_exact:
                    violations.append(
                        CompilerViolation(
                            VIOLATION_SOURCE_POLICY_UNSATISFIABLE,
                            "lossy_only_full_required",
                            "source_policy 'full-required' requires at least one 'exact_primitive' lens",
                            "lenses",
                        )
                    )
        except Exception as exc:  # noqa: BLE001 - compiler must never throw
            violations.append(
                CompilerViolation(
                    VIOLATION_SHAPE_ANTI_SMUGGLING,
                    "internal_non_throwing_guard",
                    f"unexpected draft error: {type(exc).__name__}",
                    "draft",
                )
            )

        classes = sorted({v.violation_class for v in violations})
        return CompileResult(ok=not violations, violations=violations, violation_classes=classes)


def compile_and_gate_method(
    raw_draft: MethodDraft | Mapping[str, Any],
    compiler: StaticMethodCompiler | None = None,
) -> CompileResult:
    """Delegates single-pass compilation gating to StaticMethodCompiler."""
    active_compiler = compiler if compiler is not None else StaticMethodCompiler()
    return active_compiler.compile(raw_draft)


# ---------------------------------------------------------------------------
# Self-Test / Falsification Benchmark CLI
# ---------------------------------------------------------------------------


def run_self_test(seed: int = 42, num_pairs_per_mechanism: int = 2) -> dict[str, Any]:
    gen = IsomorphismPairGenerator(seed=seed)
    index = MechanismIndex()
    for rec in gen.canonical_mechanisms():
        index.register(rec)

    pairs = gen.generate_pairs(num_pairs_per_mechanism=num_pairs_per_mechanism)
    max_obf_overlap = max((p.lexical_overlap_obfuscated for p in pairs), default=0.0)

    def _eval(retriever_fn: Any) -> LeakageReport:
        plain_hits = 0
        obf_hits = 0
        for p in pairs:
            plain_top = retriever_fn(p.target_plain, top_k=1)
            obf_top = retriever_fn(p.target_obfuscated, top_k=1)
            if plain_top and plain_top[0][0].mechanism_id == p.mechanism_id:
                plain_hits += 1
            if obf_top and obf_top[0][0].mechanism_id == p.mechanism_id:
                obf_hits += 1
        n = len(pairs) or 1
        return gen.compute_leakage_metric(plain_hits / n, obf_hits / n)

    b1 = _eval(index.retrieve_b1_keyword)
    c1 = _eval(index.retrieve_c1_gentner)
    c2 = _eval(index.retrieve_c2_contract)
    c3 = _eval(index.retrieve_c3_dsl)
    c3_ast = _eval(index.retrieve_c3_ast)
    ens = _eval(index.retrieve_ensemble)

    corrupted_c2 = TypedContractSchema(
        input_types=("corrupt:x",),
        output_types=("corrupt:y",),
        preconditions=("broken_pre",),
        postconditions=("broken_post",),
        state_transition="corrupted_transition",
        reads=("corrupt_r",),
        writes=("corrupt_w",),
        effects=("corrupt_eff",),
        idempotent=True,
        monotonic=True,
        bounded=False,
    )
    c3_ast_drops_c2 = True
    for p in pairs:
        for variant in (p.target_plain, p.target_obfuscated):
            mutated = ProblemInstance(
                problem_id=variant.problem_id,
                mechanism_id=variant.mechanism_id,
                domain=variant.domain,
                surface_terms=variant.surface_terms,
                c1=variant.c1,
                c2=corrupted_c2,
                c3=variant.c3,
            )
            orig_rank = [
                (rec.mechanism_id, score)
                for rec, score in index.retrieve_c3_ast(variant, top_k=len(index.records()))
            ]
            mut_rank = [
                (rec.mechanism_id, score)
                for rec, score in index.retrieve_c3_ast(mutated, top_k=len(index.records()))
            ]
            if orig_rank != mut_rank:
                c3_ast_drops_c2 = False
                break
        if not c3_ast_drops_c2:
            break

    if c3_ast_drops_c2:
        for rec in index.records():
            for blind_flag in (False, True):
                pkt = build_h3_retrieval_packet(rec, 1.0, blind=blind_flag)
                serialized_lower = json.dumps(pkt, sort_keys=True).lower()
                if "c2" in serialized_lower or "typedcontractschema" in serialized_lower:
                    c3_ast_drops_c2 = False
                    break
                instrs = pkt.get("canonical_instructions")
                if not isinstance(instrs, list) or not all(
                    isinstance(row, list)
                    and len(row) == 2
                    and isinstance(row[0], str)
                    and isinstance(row[1], list)
                    for row in instrs
                ):
                    c3_ast_drops_c2 = False
                    break
                if blind_flag and "mechanism_id" in pkt:
                    c3_ast_drops_c2 = False
                    break
            if not c3_ast_drops_c2:
                break

    compiler = StaticMethodCompiler()
    clean_draft = MethodDraft(
        method_id="m_clean_001",
        declared_effects=["read_state", "emit_metric"],
        responsibility_envelope=["read_state", "emit_metric", "write_log"],
        grants=["read_state", "emit_metric"],
        steps=[
            {"id": "s1", "depends_on": [], "inputs": ["ctx_in"]},
            {"id": "s2", "depends_on": ["s1"], "inputs": ["s1"]},
        ],
        references=["ctx_in"],
        source_policy="full-required",
        lenses=[{"kind": "exact_primitive", "name": "core_leaf"}],
        extra_fields={},
        lifecycle_state="active",
        author_id="author_a",
        activator_id="activator_b",
    )
    clean_res = compiler.compile(clean_draft)

    multi_fault_draft = MethodDraft(
        method_id="m_bad_001",
        declared_effects=["read_state", "drop_db"],
        responsibility_envelope=["read_state"],
        grants=["read_state", "emit_metric"],
        steps=[
            {"id": "s1", "depends_on": ["s2", "ghost_step"], "inputs": ["missing_sym"]},
            {"id": "s2", "depends_on": ["s1"], "inputs": []},
        ],
        references=[],
        source_policy="full-required",
        lenses=[{"kind": "lossy_semantic", "name": "summary_only"}],
        extra_fields={"bypass_gate": True},
        lifecycle_state="active",
        author_id="same_actor",
        activator_id="same_actor",
    )
    bad_res = compiler.compile(multi_fault_draft)

    assertions = {
        "obfuscated_overlap_is_zero": max_obf_overlap == 0.0,
        "b1_collapses_under_obfuscation": b1.delta_leak > 0.50 and b1.keyword_memorization_flagged,
        "c1_preserves_transfer": (
            c1.delta_leak <= 0.05
            and not c1.keyword_memorization_flagged
            and (c1.pass_at_1_obfuscated - b1.pass_at_1_obfuscated) >= 0.15
        ),
        "c2_preserves_transfer": (
            c2.delta_leak <= 0.05
            and not c2.keyword_memorization_flagged
            and (c2.pass_at_1_obfuscated - b1.pass_at_1_obfuscated) >= 0.15
        ),
        "c3_preserves_transfer": (
            c3.delta_leak <= 0.05
            and not c3.keyword_memorization_flagged
            and (c3.pass_at_1_obfuscated - b1.pass_at_1_obfuscated) >= 0.15
        ),
        "c3_ast_preserves_transfer": (
            c3_ast.delta_leak <= 0.05
            and not c3_ast.keyword_memorization_flagged
            and (c3_ast.pass_at_1_obfuscated - b1.pass_at_1_obfuscated) >= 0.15
        ),
        "c3_ast_drops_c2_hints": c3_ast_drops_c2,
        "compiler_clean_admitted": clean_res.ok and clean_res.violations == [],
        "compiler_catches_all_5_classes": (
            not bad_res.ok and set(ALL_VIOLATION_CLASSES).issubset(set(bad_res.violation_classes))
        ),
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": all(assertions.values()),
        "num_mechanisms": len(gen.canonical_mechanisms()),
        "num_pairs": len(pairs),
        "max_lexical_overlap_obfuscated": max_obf_overlap,
        "retrievers": {
            "B1_keyword": b1.__dict__,
            "C1_gentner": c1.__dict__,
            "C2_contract": c2.__dict__,
            "C3_dsl": c3.__dict__,
            "C3_ast": c3_ast.__dict__,
            "ensemble": ens.__dict__,
        },
        "compiler": {
            "clean_ok": clean_res.ok,
            "clean_violation_count": len(clean_res.violations),
            "multi_fault_ok": bad_res.ok,
            "multi_fault_violation_count": len(bad_res.violations),
            "multi_fault_classes": bad_res.violation_classes,
        },
        "assertions": assertions,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Domain-Agnostic Mechanism Index & Obfuscated Isomorphism Transfer Benchmark"
    )
    parser.add_argument("--self-test", action="store_true", help="Run falsification self-test")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed")
    args = parser.parse_args(argv)

    if args.self_test:
        report = run_self_test(seed=args.seed)
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            status = "PASS" if report["ok"] else "FAIL"
            print(f"[{status}] mechanism_index_h1 self-test (pairs={report['num_pairs']})")
        return 0 if report["ok"] else 1

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
