"""Behavioral tests for fractalpus.invention_synthesizer (AST, CEGIS, Capsules & Archive)."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from fractalpus.invention_synthesizer import (
    MAX_AST_DEPTH,
    ASTNode,
    CapsuleArchive,
    CapsuleTamperError,
    CEGISSynthesizer,
    RepoAirgapError,
    TraceExample,
    ast_from_dict,
    ast_to_dict,
    build_capsule,
    compose_primitives,
    eval_ast,
    execute_capsule,
    verify_capsule_integrity,
)


def test_ast_roundtrip_and_evaluation() -> None:
    expr = ASTNode(
        "IF",
        (
            ASTNode(
                "AND",
                (
                    ASTNode("EQ", (ASTNode("MOD", (ASTNode("VAR", ("x",)), ASTNode("CONST", (3,)))), ASTNode("CONST", (0,)))),
                    ASTNode("GE", (ASTNode("VAR", ("x",)), ASTNode("CONST", (6,)))),
                ),
            ),
            ASTNode("ADD", (ASTNode("MUL", (ASTNode("VAR", ("x",)), ASTNode("CONST", (2,)))), ASTNode("CONST", (1,)))),
            ASTNode("SUB", (ASTNode("VAR", ("x",)), ASTNode("CONST", (1,)))),
        ),
    )
    serialized = ast_to_dict(expr)
    rehydrated = ast_from_dict(serialized)
    assert rehydrated == expr
    assert eval_ast(rehydrated, {"x": 9}) == 19
    assert eval_ast(rehydrated, {"x": 3}) == 2
    assert eval_ast(rehydrated, {"x": 7}) == 6


def test_ast_rejects_unsafe_ops_depth_overflow_and_step_budget() -> None:
    with pytest.raises(ValueError, match="Unsupported AST op"):
        ASTNode("EVAL", (ASTNode("CONST", (1,)),))

    with pytest.raises(ValueError, match="Unknown or unsafe AST op"):
        ast_from_dict({"op": "IMPORT", "args": ["os"]})

    # Build an AST exceeding MAX_AST_DEPTH.
    deep: ASTNode = ASTNode("CONST", (True,))
    for _ in range(MAX_AST_DEPTH + 1):
        deep = ASTNode("NOT", (deep,))
    with pytest.raises(ValueError, match="MAX_AST_DEPTH"):
        ast_to_dict(deep)

    # Step budget enforced.
    small = ASTNode("ADD", (ASTNode("CONST", (1,)), ASTNode("CONST", (2,))))
    with pytest.raises(RuntimeError, match="max_steps"):
        eval_ast(small, {}, max_steps=1)

    # Division by zero in MOD raises explicitly.
    mod_zero = ASTNode("MOD", (ASTNode("CONST", (5,)), ASTNode("CONST", (0,))))
    with pytest.raises(ZeroDivisionError):
        eval_ast(mod_zero, {})


def test_cegis_synthesizer_with_counterexample_refinement() -> None:
    # Target predicate: x >= 10
    initial_examples = [
        TraceExample(inputs={"x": 0}, output=False),
        TraceExample(inputs={"x": 15}, output=True),
    ]
    verifier_calls = 0

    def _verifier(cand: ASTNode) -> TraceExample | None:
        nonlocal verifier_calls
        verifier_calls += 1
        for val in range(0, 20):
            expected = val >= 10
            if bool(eval_ast(cand, {"x": val})) != expected:
                return TraceExample(inputs={"x": val}, output=expected)
        return None

    synth = CEGISSynthesizer(max_depth=4, max_iterations=64)
    result = synth.synthesize(
        initial_examples,
        input_vars=("x",),
        threshold_candidates=(5, 8, 10, 12),
        verifier_fn=_verifier,
    )
    assert result.verified is True
    assert result.iterations >= 1
    assert verifier_calls >= 1
    for val in range(-5, 25):
        assert eval_ast(result.program, {"x": val}) is (val >= 10)


def test_cegis_compositional_recombination_uses_prior_capsules() -> None:
    mod_prog = ASTNode(
        "EQ",
        (
            ASTNode("MOD", (ASTNode("VAR", ("x",)), ASTNode("CONST", (5,)))),
            ASTNode("CONST", (0,)),
        ),
    )
    thresh_prog = ASTNode("GE", (ASTNode("VAR", ("x",)), ASTNode("CONST", (10,))))
    cap_mod = build_capsule("div5", mod_prog, ("x",), repo_id="repo-a")
    cap_thresh = build_capsule("ge10", thresh_prog, ("x",), repo_id="repo-a")

    examples = [
        TraceExample(inputs={"x": x}, output=(x % 5 == 0 and x >= 10))
        for x in (0, 5, 10, 12, 15, 20, 21)
    ]
    synth = CEGISSynthesizer(max_depth=3, max_iterations=32)
    result = synth.synthesize(
        examples,
        input_vars=("x",),
        prior_capsules=(cap_mod, cap_thresh),
    )
    assert result.verified is True
    assert set(result.composed_from) == {cap_mod.capsule_id, cap_thresh.capsule_id}
    for x in range(0, 35):
        assert eval_ast(result.program, {"x": x}) is (x % 5 == 0 and x >= 10)


def test_capsule_integrity_airgap_and_archive_roundtrip(tmp_path: Path) -> None:
    prog = ASTNode("GT", (ASTNode("VAR", ("score",)), ASTNode("CONST", (7,))))
    cap = build_capsule(
        "score_gate",
        prog,
        ("score",),
        repo_id="my-repo_1",
        domain_tags=("gate",),
        verification_summary={"passed": True},
    )

    assert verify_capsule_integrity(cap) is True
    assert execute_capsule(cap, {"score": 8}, expected_repo_id="my-repo_1") is True
    assert execute_capsule(cap, {"score": 3}, expected_repo_id="my-repo_1") is False

    # Airgap enforcement on execute.
    with pytest.raises(RepoAirgapError):
        execute_capsule(cap, {"score": 8}, expected_repo_id="other-repo")

    # Tamper detection.
    tampered = dataclasses.replace(cap, name="evil_gate")
    with pytest.raises(CapsuleTamperError):
        verify_capsule_integrity(tampered)

    # Archive persistence & repo isolation.
    archive = CapsuleArchive(tmp_path / "capsules", "my-repo_1")
    saved_path = archive.save_capsule(cap)
    assert saved_path.is_file()
    loaded = archive.load_capsule(cap.capsule_id)
    assert loaded == cap
    assert [c.capsule_id for c in archive.list_capsules()] == [cap.capsule_id]

    other_archive = CapsuleArchive(tmp_path / "capsules", "other-repo")
    with pytest.raises(RepoAirgapError):
        other_archive.save_capsule(cap)

    # Disk tampering fails closed on load.
    raw = json.loads(saved_path.read_text(encoding="utf-8"))
    raw["ast_dict"] = {"op": "CONST", "args": [True]}
    saved_path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(CapsuleTamperError):
        archive.load_capsule(cap.capsule_id)

    # Invalid repo slugs rejected.
    with pytest.raises(RepoAirgapError):
        CapsuleArchive(tmp_path / "capsules", "../escape")


def test_compose_primitives_validates_op_and_integrity() -> None:
    cap_a = build_capsule(
        "a", ASTNode("GT", (ASTNode("VAR", ("x",)), ASTNode("CONST", (2,)))), ("x",), repo_id="r1"
    )
    cap_b = build_capsule(
        "b", ASTNode("LT", (ASTNode("VAR", ("x",)), ASTNode("CONST", (5,)))), ("x",), repo_id="r1"
    )
    combined = compose_primitives(cap_a, cap_b, op="AND")
    assert eval_ast(combined, {"x": 3}) is True
    assert eval_ast(combined, {"x": 6}) is False

    with pytest.raises(ValueError, match="Unsupported composition op"):
        compose_primitives(cap_a, cap_b, op="XOR")

    tampered = dataclasses.replace(cap_a, sha256="0" * 64)
    with pytest.raises(CapsuleTamperError):
        compose_primitives(tampered, cap_b, op="OR")
