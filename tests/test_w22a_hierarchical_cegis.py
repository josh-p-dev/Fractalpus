"""Unit and integration tests for W22A Hierarchical CEGIS & Library Compressor."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from fractalpus import invention_synthesizer as inv_synth
from benchmarks.rsi.autocurriculum import AutocurriculumEngine
from fractalpus.hierarchical_cegis import (
    HierarchicalCEGISSynthesizer,
    HierarchicalSynthesisConfig,
)
from fractalpus.invention_synthesizer import (
    ASTNode,
    TraceExample,
    build_capsule,
    eval_ast,
    verify_capsule_integrity,
)
from fractalpus.library_compressor import (
    LibraryCompressor,
    main as library_compressor_main,
)


def _shared_kernel(var_name: str, offset: int) -> ASTNode:
    return ASTNode(
        "ADD",
        (
            ASTNode(
                "MUL",
                (
                    ASTNode("ADD", (ASTNode("VAR", (var_name,)), ASTNode("CONST", (1,)))),
                    ASTNode("CONST", (2,)),
                ),
            ),
            ASTNode("CONST", (offset,)),
        ),
    )


def test_library_compressor_anti_unify_and_expand() -> None:
    compressor = LibraryCompressor(min_utility=1.5, max_primitives=8, max_arity=4)
    a = ASTNode("ADD", (ASTNode("MUL", (ASTNode("VAR", ("x",)), ASTNode("CONST", (2,)))), ASTNode("CONST", (1,))))
    b = ASTNode("ADD", (ASTNode("MUL", (ASTNode("VAR", ("y",)), ASTNode("CONST", (2,)))), ASTNode("CONST", (5,))))

    pattern, subst_a, subst_b = compressor.anti_unify(a, b)
    assert pattern.op == "ADD"
    assert len(subst_a) == 2
    assert len(subst_b) == 2

    # Identical ASTs produce zero holes
    same_pat, same_a, same_b = compressor.anti_unify(a, a)
    assert same_pat == a
    assert same_a == {}
    assert same_b == {}


def test_library_compressor_compress_corpus_expand_and_to_capsule() -> None:
    compressor = LibraryCompressor(min_utility=1.5, max_primitives=8, max_arity=4)

    empty_prims, empty_report = compressor.compress_corpus([])
    assert empty_prims == []
    assert empty_report.corpus_size == 0
    assert empty_report.extracted_primitives == 0

    prog1 = ASTNode("SUB", (_shared_kernel("x", 3), ASTNode("CONST", (1,))))
    prog2 = ASTNode("MOD", (_shared_kernel("y", 7), ASTNode("CONST", (5,))))
    prog3 = ASTNode(
        "ADD",
        (ASTNode("MUL", (_shared_kernel("z", 9), ASTNode("CONST", (3,)))), ASTNode("CONST", (2,))),
    )

    with pytest.raises(ValueError, match="source_ids length"):
        compressor.compress_corpus([prog1, prog2], source_ids=["only_one"])

    prims, report = compressor.compress_corpus(
        [prog1, prog2, prog3],
        source_ids=["cap_1", "cap_2", "cap_3"],
    )
    assert report.corpus_size == 3
    assert report.extracted_primitives >= 1
    assert report.original_max_depth >= 5
    assert report.effective_max_depth <= 4

    prim = prims[0]
    args = [ASTNode("CONST", (i + 1,)) for i in range(prim.arity)]
    expanded = compressor.expand_primitive(prim, args)
    assert isinstance(expanded, ASTNode)

    with pytest.raises(ValueError, match="expects"):
        compressor.expand_primitive(prim, [])

    capsule = compressor.to_capsule(prim, repo_id="repo_test")
    assert verify_capsule_integrity(capsule) is True


def test_library_compressor_self_test_cli() -> None:
    assert library_compressor_main(["--self-test"]) == 0


def test_hierarchical_cegis_synthesize_and_verifier_loop() -> None:
    synth = HierarchicalCEGISSynthesizer(seed=42)
    examples = [
        TraceExample(inputs={"x": 0}, output=True),
        TraceExample(inputs={"x": 5}, output=True),
        TraceExample(inputs={"x": 3}, output=False),
    ]

    def _verifier(node: ASTNode) -> TraceExample | None:
        val = eval_ast(node, {"x": 10})
        if val is not True:
            return TraceExample(inputs={"x": 10}, output=True)
        return None

    res = synth.synthesize(examples, ["x"], mod_choices=(5,), verifier_fn=_verifier)
    assert res.verified is True
    assert eval_ast(res.program, {"x": 10}) is True
    assert eval_ast(res.program, {"x": 3}) is False


def test_hierarchical_cegis_prior_capsules_no_starvation() -> None:
    # Wave 20-D regression: prior_capsules must not starve fresh template synthesis.
    unrelated_cap_1 = build_capsule(
        "unrelated_1",
        ASTNode("EQ", (ASTNode("VAR", ("x",)), ASTNode("CONST", (99,)))),
        ("x",),
        repo_id="repo_test",
    )
    unrelated_cap_2 = build_capsule(
        "unrelated_2",
        ASTNode("LT", (ASTNode("VAR", ("x",)), ASTNode("CONST", (-50,)))),
        ("x",),
        repo_id="repo_test",
    )
    examples = [
        TraceExample(inputs={"x": x}, output=(x >= 5))
        for x in range(10)
    ]
    synth = HierarchicalCEGISSynthesizer(seed=7)
    res = synth.synthesize(
        examples,
        ["x"],
        mod_choices=(),
        threshold_candidates=(3, 5, 7),
        prior_capsules=(unrelated_cap_1, unrelated_cap_2),
    )
    assert res.verified is True
    for ex in examples:
        assert eval_ast(res.program, ex.inputs) == ex.output


def test_hierarchical_cegis_novelty_dedup_and_proof_pruning() -> None:
    cfg = HierarchicalSynthesisConfig(
        num_demes=2,
        population_per_deme=6,
        max_generations=4,
        max_eval_budget=24,
        novelty_dedup=True,
        use_proof_pruning=True,
    )
    synth = HierarchicalCEGISSynthesizer(config=cfg, seed=11)
    # Unsatisfiable traces to exercise bounded budget + novelty dedup + proof pruning
    examples = [
        TraceExample(inputs={"x": 1}, output=True),
        TraceExample(inputs={"x": 1}, output=False),
    ]
    res = synth.synthesize(examples, ["x"])
    assert res.verified is False
    assert res.iterations <= cfg.max_eval_budget


def test_autocurriculum_engine_drop_in_compatibility() -> None:
    synth = HierarchicalCEGISSynthesizer(seed=42)
    engine = AutocurriculumEngine(synthesizer=synth)
    assert engine.synthesizer is synth


def test_invention_synthesizer_public_wiring() -> None:
    comp = inv_synth.get_library_compressor(min_utility=1.5)
    assert isinstance(comp, LibraryCompressor)

    h_synth = inv_synth.get_hierarchical_cegis_synthesizer(seed=123)
    assert isinstance(h_synth, HierarchicalCEGISSynthesizer)

    assert inv_synth.LibraryCompressor is LibraryCompressor
    assert inv_synth.HierarchicalCEGISSynthesizer is HierarchicalCEGISSynthesizer


def test_lazy_verify_ast_node_safety_respects_proved_flag() -> None:
    from fractalpus.hierarchical_cegis import _lazy_verify_ast_node_safety

    unsafe_node = ASTNode("MOD", (ASTNode("VAR", ("x",)), ASTNode("VAR", ("d",))))
    assert _lazy_verify_ast_node_safety(unsafe_node, ["x", "d"]) is False

    safe_node = ASTNode("ADD", (ASTNode("VAR", ("x",)), ASTNode("CONST", (1,))))
    assert _lazy_verify_ast_node_safety(safe_node, ["x"]) is True

