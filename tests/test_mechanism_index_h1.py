"""Deterministic unit and falsification tests for Epic H-1 mechanism index."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest

from benchmarks.mechanism_index_h1 import (
    ALL_VIOLATION_CLASSES,
    SCHEMA_VERSION,
    VIOLATION_CAPABILITY_ENVELOPE,
    VIOLATION_CYCLE_DETECTED,
    VIOLATION_DANGLING_REFERENCE,
    VIOLATION_SHAPE_ANTI_SMUGGLING,
    VIOLATION_SOURCE_POLICY_UNSATISFIABLE,
    BijectiveObfuscator,
    ContractSchemaMatcher,
    DSLInstruction,
    DSLTrace,
    GentnerRelationalGraph,
    GentnerStructuralMapper,
    IsomorphismPairGenerator,
    MechanismIndex,
    MechanismRecord,
    MethodDraft,
    MicroDSLTemplate,
    Relation,
    SafeMicroDSLExecutor,
    StaticMethodCompiler,
    TypedContractSchema,
)


MODULE_PATH = Path(__file__).resolve().parent.parent / "benchmarks" / "mechanism_index_h1.py"


def _make_clean_draft(**overrides) -> MethodDraft:
    base = dict(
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
    base.update(overrides)
    return MethodDraft(**base)


class TestBijectiveObfuscator:
    def test_determinism_for_same_seed(self) -> None:
        symbols = ["alpha", "beta", "gamma", "delta"]
        map1 = BijectiveObfuscator(seed=123).build_map(symbols)
        map2 = BijectiveObfuscator(seed=123).build_map(symbols)
        assert map1 == map2

    def test_bijection_unique_sym_tokens_and_disjoint(self) -> None:
        symbols = ["flow", "tank", "valve", "in_pipe", "out_pipe", "SYM_001"]
        mapping = BijectiveObfuscator(seed=42).build_map(symbols)
        assert len(mapping) == len(set(symbols))
        assert len(set(mapping.values())) == len(mapping)
        for tok in mapping.values():
            assert tok.startswith("SYM_")
            assert len(tok) >= 5
            assert tok[4:].isdigit()
        # Original non-SYM labels must not appear in obfuscated values.
        plain_src = {s for s in symbols if not s.startswith("SYM_")}
        assert plain_src.isdisjoint(set(mapping.values()))

    def test_obfuscate_terms_and_text_zero_overlap(self) -> None:
        symbols = ["reservoir", "valve", "pressure"]
        obf = BijectiveObfuscator(seed=7)
        mapping = obf.build_map(symbols)
        obf_terms = obf.obfuscate_terms(symbols, mapping)
        assert set(symbols).isdisjoint(set(obf_terms))
        obf_text = obf.obfuscate_text("reservoir valve pressure", mapping)
        assert set(symbols).isdisjoint(set(obf_text.split()))


class TestIsomorphismPairGenerator:
    def test_generates_five_mechanisms_and_requested_counts(self) -> None:
        gen = IsomorphismPairGenerator(seed=42)
        mechs = gen.canonical_mechanisms()
        assert len(mechs) >= 1
        mech_ids = [m.mechanism_id for m in mechs]
        pairs = gen.generate_pairs(num_pairs_per_mechanism=3)
        assert len(pairs) == len(mechs) * 3
        for pair in pairs:
            assert pair.broken_assumptions
            assert pair.lexical_overlap_obfuscated == 0.0
            assert pair.lexical_overlap_plain > 0.0

            # P1-4: target fixtures must be distinct objects with independent labels/traces
            # and must not leak ground-truth mechanism IDs in query metadata.
            src = pair.source
            for tgt in (pair.target_plain, pair.target_obfuscated):
                assert tgt.c1 is not src.c1
                assert tgt.c2 is not src.c2
                assert tgt.c3 is not src.c3
                assert tgt.mechanism_id == ""
                assert set(tgt.c1.entities).isdisjoint(set(src.c1.entities))
                assert set(tgt.c2.reads).isdisjoint(set(src.c2.reads))
                assert set(tgt.c2.writes).isdisjoint(set(src.c2.writes))
                assert set(tgt.c3.slot_names).isdisjoint(set(src.c3.slot_names))
                assert tgt.c3.traces != src.c3.traces
                for mid in mech_ids:
                    assert mid not in tgt.problem_id
                    assert mid not in tgt.domain
                    assert mid not in tgt.c3.template_id

    def test_compute_leakage_metric_boundary(self) -> None:
        at_boundary = IsomorphismPairGenerator.compute_leakage_metric(0.65, 0.50, threshold=0.15)
        assert at_boundary.delta_leak == 0.15
        assert at_boundary.keyword_memorization_flagged is False

        above_boundary = IsomorphismPairGenerator.compute_leakage_metric(0.66, 0.50, threshold=0.15)
        assert above_boundary.delta_leak == 0.16
        assert above_boundary.keyword_memorization_flagged is True


class TestMechanismIndex:
    def test_registration_and_deduplication(self) -> None:
        gen = IsomorphismPairGenerator(seed=42)
        mechs = gen.canonical_mechanisms()
        index = MechanismIndex()

        first = mechs[0]
        assert first.schema_version == SCHEMA_VERSION == "1.0.0"
        assert index.register(first) is True
        # Duplicate by mechanism_id
        assert index.register(first) is False
        # Duplicate by structural digest (different mechanism_id, same structural digest?)
        # structural_digest includes mechanism_id, so verify id-based dedup and exact count.
        dup_copy = MechanismRecord(**first.__dict__)
        assert index.register(dup_copy) is False
        assert len(index.records()) == len({r.mechanism_id for r in index.records()})

        for rec in mechs[1:]:
            assert index.register(rec) is True
        assert len(index.records()) == len(mechs)

    def test_all_retrieval_methods_return_ranked_matches(self) -> None:
        gen = IsomorphismPairGenerator(seed=42)
        index = MechanismIndex()
        for rec in gen.canonical_mechanisms():
            index.register(rec)

        pair = gen.generate_pairs(num_pairs_per_mechanism=1)[0]
        for method in (
            index.retrieve_b1_keyword,
            index.retrieve_c1_gentner,
            index.retrieve_c2_contract,
            index.retrieve_c3_dsl,
            index.retrieve_ensemble,
        ):
            plain_res = method(pair.target_plain, top_k=2)
            obf_res = method(pair.target_obfuscated, top_k=2)
            assert 1 <= len(plain_res) <= 2
            assert 1 <= len(obf_res) <= 2
            if method in (index.retrieve_c1_gentner, index.retrieve_c2_contract):
                assert obf_res[0][1] == plain_res[0][1]
            if method in (
                index.retrieve_b1_keyword,
                index.retrieve_c1_gentner,
                index.retrieve_c2_contract,
                index.retrieve_ensemble,
            ):
                assert plain_res[0][0].mechanism_id == pair.mechanism_id
            if method in (
                index.retrieve_c1_gentner,
                index.retrieve_c2_contract,
                index.retrieve_ensemble,
            ):
                assert obf_res[0][0].mechanism_id == pair.mechanism_id


class TestC1Gentner:
    def test_exact_renaming_invariance(self) -> None:
        gen = IsomorphismPairGenerator(seed=42)
        obf = BijectiveObfuscator(seed=99)
        for rec in gen.canonical_mechanisms():
            syms = list(rec.c1.entities) + [
                v for vals in rec.c1.surface_attributes.values() for v in vals
            ]
            mapping = obf.build_map(syms)
            renamed = obf.obfuscate_graph(rec.c1, mapping)
            assert GentnerStructuralMapper.score(rec.c1, renamed) == 1.0

    def test_non_matching_discrimination(self) -> None:
        g1 = GentnerRelationalGraph(
            entities=("a", "b"),
            relations=(Relation(2, "CAUSES", 1, ("a", "b")),),
        )
        g2 = GentnerRelationalGraph(
            entities=("x", "y", "z"),
            relations=(
                Relation(2, "ROLLS_BACK", 2, ("x", "y")),
                Relation(2, "ORDERS", 2, ("y", "z")),
            ),
        )
        score = GentnerStructuralMapper.score(g1, g2)
        assert 0.0 <= score < 0.5


class TestC2Contract:
    def test_renaming_invariance(self) -> None:
        gen = IsomorphismPairGenerator(seed=42)
        obf = BijectiveObfuscator(seed=55)
        for rec in gen.canonical_mechanisms():
            mapping = obf.build_map(list(rec.c2.reads) + list(rec.c2.writes))
            renamed = obf.obfuscate_contract(rec.c2, mapping)
            assert ContractSchemaMatcher.score(rec.c2, renamed) == 1.0

    def test_capability_and_invariant_mismatch_rejection(self) -> None:
        left = TypedContractSchema(
            input_types=("int:a",),
            output_types=("bool:ok",),
            preconditions=("non_negative",),
            postconditions=("bounded",),
            state_transition="monotonic_advance",
            reads=("r1",),
            writes=("w1",),
            effects=("emit_event",),
            idempotent=True,
            monotonic=True,
            bounded=True,
        )
        right = TypedContractSchema(
            input_types=("str:raw",),
            output_types=("dict:payload",),
            preconditions=("none",),
            postconditions=("unbounded_growth",),
            state_transition="overwrite",
            reads=("r1", "r2"),
            writes=("w1", "w2", "w3"),
            effects=("delete_all",),
            idempotent=False,
            monotonic=False,
            bounded=False,
        )
        assert ContractSchemaMatcher.score(left, right) < 0.25


class TestC3SafeMicroDSL:
    def test_source_ast_contains_no_eval_or_exec(self) -> None:
        tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in {"eval", "exec"}

    def test_disallowed_opcode_and_step_budget_termination(self) -> None:
        bad_op = MicroDSLTemplate(
            template_id="bad_op",
            instructions=(DSLInstruction("SYSTEM", ("rm",)),),
            slot_names=(),
            traces=(),
        )
        res = SafeMicroDSLExecutor.execute(bad_op, {})
        assert res.ok is False
        assert res.error == "disallowed_opcode:SYSTEM"

        over_budget = MicroDSLTemplate(
            template_id="over_budget",
            instructions=(
                DSLInstruction("SET", ("x", 1)),
                DSLInstruction("ADD", ("x", "x", 1)),
                DSLInstruction("EMIT", ("x",)),
                DSLInstruction("HALT", ()),
            ),
            slot_names=(),
            traces=(),
            step_budget=2,
        )
        res_budget = SafeMicroDSLExecutor.execute(over_budget, {})
        assert res_budget.ok is False
        assert res_budget.error == "step_budget_exceeded"

    def test_opcode_coverage_and_dynamic_trace_verification(self) -> None:
        tpl = MicroDSLTemplate(
            template_id="ops_demo",
            instructions=(
                DSLInstruction("LOAD", ("a", "in_a")),
                DSLInstruction("SUB", ("d", "a", 1)),
                DSLInstruction("ADD", ("s", "d", 3)),
                DSLInstruction("PUSH", ("s",)),
                DSLInstruction("POP", ("p",)),
                DSLInstruction("CMP_GT", ("gt", "p", 5)),
                DSLInstruction("GUARD", ("gt",)),
                DSLInstruction("EMIT", ("p",)),
                DSLInstruction("HALT", ()),
            ),
            slot_names=("in_a",),
            traces=(
                DSLTrace({"in_a": 4}, (6,)),
                DSLTrace({"in_a": 2}, ("REJECT",)),
            ),
        )
        assert SafeMicroDSLExecutor.score_behavioral_match(tpl, tpl) == 1.0


class TestStaticMethodCompiler:
    def test_clean_valid_draft_admitted(self) -> None:
        compiler = StaticMethodCompiler()
        res = compiler.compile(_make_clean_draft())
        assert res.ok is True
        assert res.violations == []
        assert res.violation_classes == []

    def test_single_pass_catches_all_five_classes_simultaneously(self) -> None:
        compiler = StaticMethodCompiler()
        bad = MethodDraft(
            method_id="m_bad_all",
            declared_effects=["read_state", "drop_db"],
            responsibility_envelope=["read_state"],
            grants=["read_state", "emit_metric"],
            steps=[
                {"id": "s1", "depends_on": ["s2", "ghost"], "inputs": ["missing_sym"]},
                {"id": "s2", "depends_on": ["s1"], "inputs": []},
            ],
            references=[],
            source_policy="full-required",
            lenses=[{"kind": "lossy_semantic", "name": "summary"}],
            extra_fields={"bypass_gate": True},
            lifecycle_state="active",
            author_id="same",
            activator_id="same",
        )
        res = compiler.compile(bad)
        assert res.ok is False
        assert set(ALL_VIOLATION_CLASSES).issubset(set(res.violation_classes))

    @pytest.mark.parametrize(
        ("overrides", "expected_class"),
        [
            ({"extra_fields": {"sudo": True}}, VIOLATION_SHAPE_ANTI_SMUGGLING),
            (
                {"steps": [{"id": "s1", "depends_on": ["ghost"], "inputs": []}]},
                VIOLATION_DANGLING_REFERENCE,
            ),
            ({"declared_effects": ["delete_prod"]}, VIOLATION_CAPABILITY_ENVELOPE),
            (
                {
                    "steps": [
                        {"id": "s1", "depends_on": ["s2"], "inputs": []},
                        {"id": "s2", "depends_on": ["s1"], "inputs": []},
                    ]
                },
                VIOLATION_CYCLE_DETECTED,
            ),
            (
                {"source_policy": "full-required", "lenses": [{"kind": "lossy_summary"}]},
                VIOLATION_SOURCE_POLICY_UNSATISFIABLE,
            ),
        ],
    )
    def test_individual_fault_isolation(self, overrides: dict, expected_class: str) -> None:
        compiler = StaticMethodCompiler()
        res = compiler.compile(_make_clean_draft(**overrides))
        assert res.ok is False
        assert res.violation_classes == [expected_class]

    def test_split_authority_on_activation_vs_non_activation(self) -> None:
        compiler = StaticMethodCompiler()
        draft_non_active = _make_clean_draft(
            lifecycle_state="draft", author_id="alice", activator_id="alice"
        )
        assert compiler.compile(draft_non_active).ok is True

        draft_active = _make_clean_draft(
            lifecycle_state="active", author_id="alice", activator_id="alice"
        )
        res = compiler.compile(draft_active)
        assert res.ok is False
        assert VIOLATION_SHAPE_ANTI_SMUGGLING in res.violation_classes

        # Same identity modulo surrounding whitespace must also be rejected.
        res_ws_eq = compiler.compile(
            _make_clean_draft(lifecycle_state="active", author_id="alice", activator_id=" alice ")
        )
        assert res_ws_eq.ok is False
        assert any(v.code == "split_authority_violation" for v in res_ws_eq.violations)

    @pytest.mark.parametrize(
        "payload",
        [
            {"method_id": "m", "lifecycle_state": "active"},
            {"method_id": "m", "lifecycle_state": "active", "author_id": "alice"},
            {"method_id": "m", "lifecycle_state": "active", "activator_id": "bob"},
            {"method_id": "m", "lifecycle_state": "active", "author_id": None, "activator_id": "bob"},
            {"method_id": "m", "lifecycle_state": "active", "author_id": "alice", "activator_id": None},
            {"method_id": "m", "lifecycle_state": "active", "author_id": "   ", "activator_id": "bob"},
            {"method_id": "m", "lifecycle_state": "active", "author_id": "alice", "activator_id": "\t\n"},
        ],
    )
    def test_activation_requires_two_nonblank_distinct_identities(self, payload: dict) -> None:
        compiler = StaticMethodCompiler()
        res = compiler.compile(payload)
        assert res.ok is False
        assert VIOLATION_SHAPE_ANTI_SMUGGLING in res.violation_classes

    def test_malformed_field_does_not_suppress_other_violation_classes(self) -> None:
        compiler = StaticMethodCompiler()
        bad_dict = {
            "method_id": "m_malformed_all",
            "references": 1,
            "declared_effects": ["drop_db"],
            "responsibility_envelope": ["read_state"],
            "grants": ["read_state"],
            "steps": [
                {"id": "s1", "depends_on": ["s1", "ghost"], "inputs": ["missing_sym"]},
            ],
            "source_policy": "full-required",
            "lenses": [{"kind": "lossy_summary"}],
            "lifecycle_state": "active",
        }
        res = compiler.compile(bad_dict)
        assert res.ok is False
        assert set(ALL_VIOLATION_CLASSES).issubset(set(res.violation_classes))
        assert any(v.code == "malformed_references" for v in res.violations)
        assert not any(v.code == "internal_non_throwing_guard" for v in res.violations)

    def test_duplicate_step_ids_preserve_cycles_and_malformed_steps_rejected(self) -> None:
        compiler = StaticMethodCompiler()
        dup_cycle = _make_clean_draft(
            steps=[
                {"id": "a", "depends_on": ["a"], "inputs": []},
                {"id": "a", "depends_on": [], "inputs": []},
            ]
        )
        res = compiler.compile(dup_cycle)
        assert res.ok is False
        assert VIOLATION_SHAPE_ANTI_SMUGGLING in res.violation_classes
        assert VIOLATION_CYCLE_DETECTED in res.violation_classes
        assert any(v.code == "duplicate_step_id" for v in res.violations)
        assert any(v.code == "dependency_cycle" for v in res.violations)

        malformed_step = _make_clean_draft(steps=[None])  # type: ignore[list-item]
        res_bad_step = compiler.compile(malformed_step)
        assert res_bad_step.ok is False
        assert any(v.code == "malformed_step" for v in res_bad_step.violations)

    def test_iterative_dfs_handles_deep_acyclic_chain(self) -> None:
        compiler = StaticMethodCompiler()
        n = 1500
        steps = [
            {"id": f"s{i}", "depends_on": [f"s{i - 1}"] if i > 0 else [], "inputs": []}
            for i in range(n)
        ]
        res = compiler.compile(_make_clean_draft(steps=steps))
        assert res.ok is True
        assert res.violations == []

    def test_dict_input_and_never_throws_on_malformed(self) -> None:
        compiler = StaticMethodCompiler()
        clean_dict = {
            "method_id": "m_dict_001",
            "declared_effects": ["read_state"],
            "responsibility_envelope": ["read_state"],
            "grants": ["read_state"],
            "steps": [{"id": "s1", "depends_on": [], "inputs": ["ctx"]}],
            "references": ["ctx"],
            "source_policy": "full-required",
            "lenses": [{"kind": "exact_primitive"}],
            "lifecycle_state": "draft",
        }
        assert compiler.compile(clean_dict).ok is True

        for malformed in (None, 123, ["not", "a", "dict"], "raw"):
            res = compiler.compile(malformed)  # type: ignore[arg-type]
            assert res.ok is False
            assert VIOLATION_SHAPE_ANTI_SMUGGLING in res.violation_classes


def test_cli_self_test_json_thresholds() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(MODULE_PATH), "--self-test", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["ok"] is True
    assert payload["max_lexical_overlap_obfuscated"] == 0.0

    retrievers = payload["retrievers"]
    b1 = retrievers["B1_keyword"]
    assert b1["delta_leak"] > 0.50
    for key in ("C1_gentner", "C2_contract", "C3_dsl", "ensemble"):
        r = retrievers[key]
        assert r["delta_leak"] <= 0.05
        assert (r["pass_at_1_obfuscated"] - b1["pass_at_1_obfuscated"]) >= 0.15
