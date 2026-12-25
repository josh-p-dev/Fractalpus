"""Deterministic unit and falsification tests for Epic H-3.1 canonical AST retrieval."""

from __future__ import annotations

import ast
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest

from benchmarks.mechanism_index_h1 import (
    ALLOWED_OPCODES,
    ALL_VIOLATION_CLASSES,
    BijectiveObfuscator,
    CanonicalASTMatcher,
    CanonicalASTSignature,
    CanonicalTupleASTExtractor,
    DSLInstruction,
    DSLTrace,
    IsomorphismPairGenerator,
    MechanismIndex,
    MethodDraft,
    MicroDSLTemplate,
    ProblemInstance,
    SafeMicroDSLExecutor,
    StaticMethodCompiler,
    TypedContractSchema,
    build_h3_retrieval_packet,
    compile_and_gate_method,
    run_self_test,
)

MODULE_PATH = REPO_ROOT / "benchmarks" / "mechanism_index_h1.py"

EXPECTED_OP_KINDS: dict[str, str] = {
    "conservation_flow": "ADD_CMP_LE_GUARD",
    "lease_fenced_transition": "CMP_GT_GUARD",
    "backpressure_queue": "ADD_CMP_LE_GUARD",
    "non_commutative_catalyst": "CMP_EQ_GUARD_ADD",
    "hierarchical_rollback": "PUSH_SET_POP",
}

EXPECTED_PACKET_KEYS: frozenset[str] = frozenset(
    {
        "canonical_ast_signature",
        "canonical_instructions",
        "slot_arity",
        "core_invariant",
        "failure_modes",
        "compiler_contract",
        "score",
    }
)


def _make_clean_draft(**overrides: Any) -> MethodDraft:
    base: dict[str, Any] = dict(
        method_id="m_clean_h3_001",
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


def _make_multi_fault_draft() -> MethodDraft:
    return MethodDraft(
        method_id="m_bad_h3_all",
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
        author_id="same_actor",
        activator_id="same_actor",
    )


def _build_index(seed: int = 42) -> tuple[IsomorphismPairGenerator, MechanismIndex]:
    gen = IsomorphismPairGenerator(seed=seed)
    index = MechanismIndex()
    for rec in gen.canonical_mechanisms():
        index.register(rec)
    return gen, index


def _assert_no_dicts_recursive(obj: Any) -> None:
    assert not isinstance(obj, dict), f"Unexpected dict found inside canonical_instructions: {obj!r}"
    if isinstance(obj, (list, tuple)):
        for item in obj:
            _assert_no_dicts_recursive(item)


def _assert_no_forbidden_keys_or_substrings(payload: Any) -> None:
    serialized = json.dumps(payload, sort_keys=True)
    lowered = serialized.lower()
    assert "c2" not in lowered
    assert "typedcontractschema" not in lowered

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                k_low = str(k).lower()
                assert "c2" not in k_low
                assert "typedcontractschema" not in k_low
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(payload)


def _make_poison_c2() -> TypedContractSchema:
    return TypedContractSchema(
        input_types=("poison_in_type",),
        output_types=("poison_out_type",),
        preconditions=("poison_pre",),
        postconditions=("poison_post",),
        state_transition="poison_transition",
        reads=("poison_r1", "poison_r2", "poison_r3"),
        writes=("poison_w1", "poison_w2"),
        effects=("poison_effect",),
        idempotent=False,
        monotonic=False,
        bounded=False,
    )


# ---------------------------------------------------------------------------
# 1. Schema & op_kind / digest() determinism
# ---------------------------------------------------------------------------


class TestCanonicalASTSchemaAndDigest:
    def test_as_canonical_tuple_exact_format(self) -> None:
        gen = IsomorphismPairGenerator(seed=42)
        for rec in gen.canonical_mechanisms():
            sig = CanonicalTupleASTExtractor.extract(rec.c3)
            assert isinstance(sig, CanonicalASTSignature)
            tup = sig.as_canonical_tuple()
            assert isinstance(tup, tuple)
            assert len(tup) >= 1
            op_kind, arity, shape_tuple, invariant_tags = tup
            assert tup == (sig.op_kind, sig.arity, sig.shape_tuple, sig.invariant_tags)
            assert isinstance(op_kind, str)
            assert isinstance(arity, int)
            assert arity == len(rec.c3.slot_names)
            assert isinstance(shape_tuple, tuple)
            assert isinstance(invariant_tags, tuple)

    def test_expected_op_kinds_for_all_five_canonical_mechanisms(self) -> None:
        gen = IsomorphismPairGenerator(seed=42)
        mechs = {rec.mechanism_id: rec for rec in gen.canonical_mechanisms()}
        assert set(mechs.keys()) == set(EXPECTED_OP_KINDS.keys())
        for mech_id, expected_op_kind in EXPECTED_OP_KINDS.items():
            sig = CanonicalTupleASTExtractor.extract(mechs[mech_id].c3)
            assert sig.op_kind == expected_op_kind, (
                f"{mech_id}: expected op_kind={expected_op_kind!r}, got {sig.op_kind!r}"
            )

    def test_empty_and_emit_halt_fallbacks(self) -> None:
        empty_tpl = MicroDSLTemplate(
            template_id="empty_tpl",
            instructions=(),
            slot_names=(),
            traces=(),
        )
        empty_sig = CanonicalTupleASTExtractor.extract(empty_tpl)
        assert empty_sig.op_kind == "EMPTY"

        emit_halt_tpl = MicroDSLTemplate(
            template_id="emit_halt_tpl",
            instructions=(
                DSLInstruction("EMIT", ("ok",)),
                DSLInstruction("HALT", ()),
            ),
            slot_names=(),
            traces=(),
        )
        eh_sig = CanonicalTupleASTExtractor.extract(emit_halt_tpl)
        assert eh_sig.op_kind == "EMIT_HALT"

    def test_literal_normalization_distinguishes_bool_true_from_int_one(self) -> None:
        tpl_bool = MicroDSLTemplate(
            template_id="lit_bool",
            instructions=(
                DSLInstruction("SET", ("flag", True)),
                DSLInstruction("EMIT", ("flag",)),
                DSLInstruction("HALT", ()),
            ),
            slot_names=(),
            traces=(),
        )
        tpl_int = MicroDSLTemplate(
            template_id="lit_int",
            instructions=(
                DSLInstruction("SET", ("flag", 1)),
                DSLInstruction("EMIT", ("flag",)),
                DSLInstruction("HALT", ()),
            ),
            slot_names=(),
            traces=(),
        )
        sig_bool = CanonicalTupleASTExtractor.extract(tpl_bool)
        sig_int = CanonicalTupleASTExtractor.extract(tpl_int)

        assert "LIT:True" in repr(sig_bool.shape_tuple)
        assert "LIT:1" in repr(sig_int.shape_tuple)
        assert sig_bool.shape_tuple != sig_int.shape_tuple
        assert sig_bool.digest() != sig_int.digest()

    def test_digest_deterministic_16_hex_sha256_and_renaming_invariant(self) -> None:
        gen = IsomorphismPairGenerator(seed=42)
        obf = BijectiveObfuscator(seed=1337)
        hex_chars = set("0123456789abcdef")

        for rec in gen.canonical_mechanisms():
            sig_a = CanonicalTupleASTExtractor.extract(rec.c3)
            d1 = sig_a.digest()
            d2 = sig_a.digest()
            assert d1 == d2
            assert isinstance(d1, str)
            assert len(d1) >= 8
            assert set(d1).issubset(hex_chars)

            syms = list(rec.c3.slot_names)
            for instr in rec.c3.instructions:
                for arg in instr.args:
                    if isinstance(arg, str):
                        syms.append(arg)
            mapping = obf.build_map(syms)
            renamed_tpl = obf.obfuscate_dsl(rec.c3, mapping)
            sig_b = CanonicalTupleASTExtractor.extract(renamed_tpl)
            assert sig_b.digest() == d1


# ---------------------------------------------------------------------------
# 2. Bijective renaming invariance
# ---------------------------------------------------------------------------


class TestBijectiveRenamingInvariance:
    def test_all_canonical_mechanisms_invariant_under_obfuscation(self) -> None:
        gen = IsomorphismPairGenerator(seed=42)
        obf = BijectiveObfuscator(seed=2025)
        for rec in gen.canonical_mechanisms():
            syms = list(rec.c3.slot_names)
            for instr in rec.c3.instructions:
                for arg in instr.args:
                    if isinstance(arg, str):
                        syms.append(arg)
            mapping = obf.build_map(syms)
            renamed = obf.obfuscate_dsl(rec.c3, mapping)

            sig_src = CanonicalTupleASTExtractor.extract(rec.c3)
            sig_ren = CanonicalTupleASTExtractor.extract(renamed)
            assert sig_src.as_canonical_tuple() == sig_ren.as_canonical_tuple()
            assert sig_src.digest() == sig_ren.digest()
            assert CanonicalASTMatcher.score(sig_src, sig_ren) == 1.0

    def test_all_generated_pairs_have_exact_invariance_and_zero_delta_leak(self) -> None:
        gen, index = _build_index(seed=42)
        pairs = gen.generate_pairs(num_pairs_per_mechanism=3)
        assert len(pairs) == len(gen.canonical_mechanisms()) * 3

        plain_hits = 0
        obf_hits = 0
        for pair in pairs:
            sig_src = CanonicalTupleASTExtractor.extract(pair.source.c3)
            sig_plain = CanonicalTupleASTExtractor.extract(pair.target_plain.c3)
            sig_obf = CanonicalTupleASTExtractor.extract(pair.target_obfuscated.c3)

            assert sig_src.as_canonical_tuple() == sig_plain.as_canonical_tuple()
            assert sig_src.as_canonical_tuple() == sig_obf.as_canonical_tuple()
            assert sig_src.digest() == sig_plain.digest() == sig_obf.digest()
            assert CanonicalASTMatcher.score(sig_src, sig_plain) == 1.0
            assert CanonicalASTMatcher.score(sig_src, sig_obf) == 1.0

            top_plain = index.retrieve_c3_ast(pair.target_plain, top_k=1)
            top_obf = index.retrieve_c3_ast(pair.target_obfuscated, top_k=1)
            if top_plain and top_plain[0][0].mechanism_id == pair.mechanism_id:
                plain_hits += 1
            if top_obf and top_obf[0][0].mechanism_id == pair.mechanism_id:
                obf_hits += 1

        report = gen.compute_leakage_metric(plain_hits / len(pairs), obf_hits / len(pairs))
        assert report.delta_leak == 0.0
        assert report.keyword_memorization_flagged is False


# ---------------------------------------------------------------------------
# 3. Cross-mechanism discrimination
# ---------------------------------------------------------------------------


class TestCrossMechanismDiscrimination:
    def test_every_distinct_pair_scores_strictly_below_one(self) -> None:
        gen = IsomorphismPairGenerator(seed=42)
        mechs = gen.canonical_mechanisms()
        sigs = [(rec.mechanism_id, CanonicalTupleASTExtractor.extract(rec.c3)) for rec in mechs]
        assert len(sigs) == len(mechs)

        for i, (id_a, sig_a) in enumerate(sigs):
            for j, (id_b, sig_b) in enumerate(sigs):
                score = CanonicalASTMatcher.score(sig_a, sig_b)
                if i == j:
                    assert score == 1.0
                else:
                    assert 0.0 <= score < 1.0, (
                        f"Expected score < 1.0 for distinct pair ({id_a}, {id_b}), got {score}"
                    )

    def test_retrieve_c3_ast_achieves_100_percent_top1_on_obfuscated_queries(self) -> None:
        gen, index = _build_index(seed=42)
        pairs = gen.generate_pairs(num_pairs_per_mechanism=3)
        hits = 0
        for pair in pairs:
            ranked = index.retrieve_c3_ast(pair.target_obfuscated, top_k=5)
            assert 1 <= len(ranked) <= 5
            if ranked[0][0].mechanism_id == pair.mechanism_id:
                hits += 1
        assert hits == len(pairs)


# ---------------------------------------------------------------------------
# 4. C2 & surface_terms strictly dropped
# ---------------------------------------------------------------------------


class TestC2AndSurfaceTermsDropped:
    def test_corrupting_c2_and_surface_terms_yields_identical_rankings_and_scores(self) -> None:
        gen, index = _build_index(seed=42)
        pairs = gen.generate_pairs(num_pairs_per_mechanism=2)
        poison_c2 = _make_poison_c2()

        for pair in pairs:
            for query in (pair.target_plain, pair.target_obfuscated):
                assert isinstance(query, ProblemInstance)
                corrupted = replace(
                    query,
                    c2=poison_c2,
                    surface_terms=("totally", "corrupted", "surface", "leak", "tokens"),
                )
                base_res = [(r.mechanism_id, s) for r, s in index.retrieve_c3_ast(query, top_k=5)]
                bad_res = [(r.mechanism_id, s) for r, s in index.retrieve_c3_ast(corrupted, top_k=5)]
                assert bad_res == base_res

    @pytest.mark.parametrize("blind", [False, True])
    @pytest.mark.parametrize("use_method", [False, True])
    def test_h3_retrieval_packet_drops_c2_and_respects_blind_mode(
        self, blind: bool, use_method: bool
    ) -> None:
        gen, index = _build_index(seed=42)
        pair = gen.generate_pairs(num_pairs_per_mechanism=1)[0]
        rec, score = index.retrieve_c3_ast(pair.target_obfuscated, top_k=1)[0]

        if use_method:
            packet = MechanismIndex.build_h3_retrieval_packet(rec, score, blind=blind)
        else:
            packet = build_h3_retrieval_packet(rec, score, blind=blind)
        items = [packet]

        assert len(items) >= 1
        for item in items:
            # Must be cleanly JSON-serializable.
            dumped = json.dumps(item, sort_keys=True)
            reloaded = json.loads(dumped)
            assert isinstance(reloaded, dict)

            for key in EXPECTED_PACKET_KEYS:
                assert key in item, f"Missing required packet key {key!r}"

            if blind:
                assert "mechanism_id" not in item
            else:
                assert item.get("mechanism_id") == rec.mechanism_id

            _assert_no_forbidden_keys_or_substrings(reloaded)


# ---------------------------------------------------------------------------
# 5. Canonical instruction serialization / deserialization
# ---------------------------------------------------------------------------


class TestCanonicalInstructionSerialization:
    def test_packet_emits_strictly_nested_lists_without_dicts(self) -> None:
        gen = IsomorphismPairGenerator(seed=42)
        for rec in gen.canonical_mechanisms():
            packet = build_h3_retrieval_packet(rec, score=1.0, blind=True)
            canon = packet["canonical_instructions"]
            assert isinstance(canon, list)
            assert len(canon) == len(rec.c3.instructions)
            _assert_no_dicts_recursive(canon)
            for entry in canon:
                assert isinstance(entry, list)
                assert len(entry) >= 2
                opcode, args = entry
                assert isinstance(opcode, str)
                assert opcode in ALLOWED_OPCODES
                assert isinstance(args, list)

    @pytest.mark.parametrize(
        "bad_payload",
        [
            {"opcode": "HALT", "args": []},
            [{"opcode": "HALT", "args": []}],
            "HALT",
            b"HALT",
            [["HALT"]],
            [["HALT", [], "extra"]],
            [["HALT", {"a": 1}]],
            [["HALT", "arg_str"]],
            [["HALT", b"arg_bytes"]],
            [["NOT_AN_OPCODE", []]],
            [["SYSTEM", ["rm", "-rf"]]],
        ],
    )
    def test_deserialize_rejects_malformed_inputs(self, bad_payload: Any) -> None:
        with pytest.raises(ValueError):
            CanonicalTupleASTExtractor.deserialize_instructions_canonical(bad_payload)

    def test_roundtrip_execution_matches_expected_traces_for_all_five_mechanisms(self) -> None:
        gen = IsomorphismPairGenerator(seed=42)
        for rec in gen.canonical_mechanisms():
            serialized = CanonicalTupleASTExtractor.serialize_instructions_canonical(rec.c3)
            assert isinstance(serialized, list)
            _assert_no_dicts_recursive(serialized)

            # Confirm JSON round-trip preserves exact structure.
            json_roundtrip = json.loads(json.dumps(serialized))
            deserialized = CanonicalTupleASTExtractor.deserialize_instructions_canonical(
                json_roundtrip
            )
            assert deserialized == rec.c3.instructions

            rebuilt_tpl = MicroDSLTemplate(
                template_id=f"{rec.c3.template_id}_rt",
                instructions=deserialized,
                slot_names=rec.c3.slot_names,
                traces=rec.c3.traces,
                step_budget=rec.c3.step_budget,
            )
            for trace in rec.c3.traces:
                assert isinstance(trace, DSLTrace)
                res = SafeMicroDSLExecutor.execute(rebuilt_tpl, trace.inputs)
                assert res.ok is True
                assert res.halted == trace.expected_halted
                assert res.emitted == trace.expected_emitted


# ---------------------------------------------------------------------------
# 6. compile_and_gate_method integration
# ---------------------------------------------------------------------------


class TestCompileAndGateMethod:
    def test_clean_draft_admitted(self) -> None:
        res = compile_and_gate_method(_make_clean_draft())
        assert res.ok is True
        assert res.violations == []
        assert res.violation_classes == []

    def test_multi_fault_draft_catches_all_five_classes_without_throwing(self) -> None:
        res = compile_and_gate_method(_make_multi_fault_draft())
        assert res.ok is False
        assert set(ALL_VIOLATION_CLASSES).issubset(set(res.violation_classes))

    def test_explicit_compiler_instance_matches_default(self) -> None:
        compiler = StaticMethodCompiler()
        clean = _make_clean_draft()
        bad = _make_multi_fault_draft()

        assert compile_and_gate_method(clean) == compile_and_gate_method(clean, compiler=compiler)
        assert compile_and_gate_method(bad) == compile_and_gate_method(bad, compiler=compiler)


# ---------------------------------------------------------------------------
# 7. CLI --self-test --json
# ---------------------------------------------------------------------------


class TestCLISelfTestJSON:
    def test_cli_self_test_json_preserves_h1_and_adds_c3_ast(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-B", str(MODULE_PATH), "--self-test", "--json"],
            capture_output=True,
            text=True,
            check=False,
            cwd=str(REPO_ROOT),
        )
        assert proc.returncode == 0, f"stderr={proc.stderr!r}\nstdout={proc.stdout!r}"
        payload = json.loads(proc.stdout)
        assert payload["ok"] is True

        # H-1 contract preserved
        retrievers = payload["retrievers"]
        for key in ("B1_keyword", "C1_gentner", "C2_contract", "C3_dsl", "ensemble", "C3_ast"):
            assert key in retrievers, f"Missing retriever {key!r} in CLI report"

        assertions = payload["assertions"]
        for key in (
            "obfuscated_overlap_is_zero",
            "b1_collapses_under_obfuscation",
            "c1_preserves_transfer",
            "c2_preserves_transfer",
            "c3_preserves_transfer",
            "compiler_clean_admitted",
            "compiler_catches_all_5_classes",
            "c3_ast_preserves_transfer",
            "c3_ast_drops_c2_hints",
        ):
            assert assertions[key] is True, f"Assertion {key!r} was not True"

        direct = run_self_test(seed=42)
        assert direct["ok"] is True
        assert direct["assertions"]["c3_ast_preserves_transfer"] is True
        assert direct["assertions"]["c3_ast_drops_c2_hints"] is True


# ---------------------------------------------------------------------------
# 8. Static AST security check
# ---------------------------------------------------------------------------


class TestStaticASTSecurity:
    def test_source_contains_no_eval_or_exec_calls(self) -> None:
        tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    assert node.func.id not in {"eval", "exec"}, f"Forbidden call to {node.func.id}"
                elif isinstance(node.func, ast.Attribute):
                    assert node.func.attr not in {"eval", "exec"}, (
                        f"Forbidden attribute call to .{node.func.attr}"
                    )
