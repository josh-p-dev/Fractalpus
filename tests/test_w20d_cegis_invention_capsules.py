"""Tests for W20D CEGIS invention capsules, safety, airgap, and H4-J6 transfer eval."""

from __future__ import annotations

import dataclasses
import inspect
import json
import re
import sys
from pathlib import Path

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from benchmarks.invention_transfer_h4_j6 import (
    BlindWorld,
    default_arm_runner,
    distill_gen0_capsules,
    run_benchmark,
)
from fractalpus import invention_synthesizer as synth
from fractalpus.invention_synthesizer import (
    MAX_AST_DEPTH,
    ASTNode,
    CEGISSynthesizer,
    CapsuleArchive,
    CapsuleTamperError,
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


def _deep_ast(depth: int) -> ASTNode:
    node = ASTNode("CONST", (1,))
    for _ in range(depth - 1):
        node = ASTNode("ADD", (node, ASTNode("CONST", (1,))))
    return node


def test_bounded_ast_safety_no_eval_exec_and_rejects_unsafe_ops() -> None:
    source = inspect.getsource(synth)
    assert re.search(r"\b(?:eval|exec)\s*\(", source) is None

    for unsafe_op in ("EVAL", "EXEC", "CALL", "IMPORT", "__import__"):
        with pytest.raises(ValueError, match="Unsupported AST op"):
            ASTNode(unsafe_op, ())
        with pytest.raises(ValueError, match="Unknown or unsafe AST op"):
            ast_from_dict({"op": unsafe_op, "args": []})


def test_bounded_ast_depth_step_and_div_by_zero_fail_closed() -> None:
    too_deep = _deep_ast(MAX_AST_DEPTH + 1)
    with pytest.raises(ValueError, match="MAX_AST_DEPTH"):
        ast_to_dict(too_deep)
    with pytest.raises(ValueError, match="MAX_AST_DEPTH"):
        eval_ast(too_deep, {})

    expr = _deep_ast(4)
    with pytest.raises(RuntimeError, match="max_steps"):
        eval_ast(expr, {}, max_steps=2)

    mod_zero = ASTNode("MOD", (ASTNode("VAR", ("x",)), ASTNode("CONST", (0,))))
    with pytest.raises(ZeroDivisionError, match="Modulo by zero"):
        eval_ast(mod_zero, {"x": 7})


def test_cegis_synthesis_modulus_shift_phase_threshold_and_hybrid() -> None:
    synthesizer = CEGISSynthesizer()

    # 1. modulus_shift: (x + 1) % 5 == 0
    mod_traces = [
        TraceExample(inputs={"x": x}, output=((x + 1) % 5 == 0))
        for x in range(15)
    ]
    mod_res = synthesizer.synthesize(mod_traces, input_vars=("x",), mod_choices=(5,))
    assert mod_res.verified is True
    for ex in mod_traces:
        assert eval_ast(mod_res.program, ex.inputs) == ex.output

    # 2. phase_threshold: x >= 5
    thresh_traces = [
        TraceExample(inputs={"x": x}, output=(x >= 5))
        for x in range(12)
    ]
    thresh_res = synthesizer.synthesize(thresh_traces, input_vars=("x",))
    assert thresh_res.verified is True
    for ex in thresh_traces:
        assert eval_ast(thresh_res.program, ex.inputs) == ex.output

    # 3. compositional hybrid mod + threshold
    mod_cap_self = build_capsule(
        "mod_self",
        mod_res.program,
        ("x",),
        repo_id="repo_test",
    )
    thresh_cap_self = build_capsule(
        "thresh_self",
        thresh_res.program,
        ("x",),
        repo_id="repo_test",
    )
    composed = compose_primitives(mod_cap_self, thresh_cap_self, op="AND")
    assert eval_ast(composed, {"x": 9}) is True   # (9+1)%5==0 and 9>=5
    assert eval_ast(composed, {"x": 4}) is False  # 4>=5 is False

    hybrid_traces = [
        TraceExample(inputs={"x": x}, output=(((x % 3) == 0) and (x >= 4)))
        for x in range(12)
    ]
    mod_cap = build_capsule(
        "mod3_eq0",
        ASTNode("EQ", (ASTNode("MOD", (ASTNode("VAR", ("x",)), ASTNode("CONST", (3,)))), ASTNode("CONST", (0,)))),
        ("x",),
        repo_id="repo_test",
    )
    thresh_cap = build_capsule(
        "ge4",
        ASTNode("GE", (ASTNode("VAR", ("x",)), ASTNode("CONST", (4,)))),
        ("x",),
        repo_id="repo_test",
    )
    hybrid_res = synthesizer.synthesize(
        hybrid_traces,
        input_vars=("x",),
        prior_capsules=(mod_cap, thresh_cap),
    )
    assert hybrid_res.verified is True
    for ex in hybrid_traces:
        assert eval_ast(hybrid_res.program, ex.inputs) == ex.output


def test_sha256_tamper_fail_closed(tmp_path: Path) -> None:
    ast = ASTNode("GE", (ASTNode("VAR", ("x",)), ASTNode("CONST", (3,))))
    capsule = build_capsule(
        name="cap_tamper_test",
        program=ast,
        input_vars=("x",),
        repo_id="repo_alpha",
        domain_tags=("phase_threshold",),
    )
    assert verify_capsule_integrity(capsule) is True

    # Tamper with AST dict in-memory
    tampered_ast_dict = ast_to_dict(ASTNode("LT", (ASTNode("VAR", ("x",)), ASTNode("CONST", (3,)))))
    bad_capsule = dataclasses.replace(capsule, ast_dict=tampered_ast_dict)
    with pytest.raises(CapsuleTamperError):
        verify_capsule_integrity(bad_capsule)
    with pytest.raises(CapsuleTamperError):
        execute_capsule(bad_capsule, {"x": 5}, expected_repo_id="repo_alpha")

    # Tamper with persisted JSON on disk
    archive = CapsuleArchive(store_dir=tmp_path, repo_id="repo_alpha")
    saved_path = archive.save_capsule(capsule)
    raw = json.loads(saved_path.read_text(encoding="utf-8"))
    raw["ast_dict"]["op"] = "LT"
    saved_path.write_text(json.dumps(raw), encoding="utf-8")

    with pytest.raises(CapsuleTamperError):
        archive.load_capsule(capsule.capsule_id)


def test_repo_isolation_airgap(tmp_path: Path) -> None:
    ast = ASTNode("EQ", (ASTNode("VAR", ("x",)), ASTNode("CONST", (2,))))
    capsule = build_capsule(
        name="cap_airgap_test",
        program=ast,
        input_vars=("x",),
        repo_id="repo_alpha",
        domain_tags=("modulus_shift",),
    )

    with pytest.raises(RepoAirgapError):
        execute_capsule(capsule, {"x": 2}, expected_repo_id="repo_beta")

    archive_alpha = CapsuleArchive(store_dir=tmp_path / "alpha", repo_id="repo_alpha")
    archive_alpha.save_capsule(capsule)

    archive_beta = CapsuleArchive(store_dir=tmp_path / "beta", repo_id="repo_beta")
    with pytest.raises(RepoAirgapError):
        archive_beta.save_capsule(capsule)


def test_end_to_end_invention_transfer_h4_j6_eval() -> None:
    report = run_benchmark(n_worlds=24, seed=42)

    assert report["benchmark"] == "invention_transfer_h4_j6"
    assert report["n_worlds"] >= 24
    assert len(report["worlds"]) == 24

    for arm_name in ("no_capsule_baseline", "prompt_only_archive", "cegis_capsule_ratchet"):
        arm_summary = report["arms"][arm_name]
        assert arm_summary["total"] == 24
        assert "wilson_ci_95" in arm_summary
        assert len(arm_summary["wilson_ci_95"]) == 2

    for comp_name in ("cegis_vs_no_capsule_baseline", "cegis_vs_prompt_only_archive"):
        comp = report["comparisons"][comp_name]
        assert "sign_flip_permutation" in comp
        assert "mcnemar_exact_p" in comp
        assert 0.0 <= comp["sign_flip_permutation"]["p_value"] <= 1.0
        assert 0.0 <= comp["mcnemar_exact_p"] <= 1.0

    manifest = report["manifest"]
    assert "receipt_sha256" in manifest
    assert len(manifest["receipt_sha256"]) == 64

    assert "verdict" in report
    assert isinstance(report["verdict"], str)
    assert len(report["verdict"]) > 0
    assert report["gen0_capsules_distilled"] > 0


def test_zero_oracle_leakage_and_gen0_gen1_separation(tmp_path: Path) -> None:
    archive = CapsuleArchive(store_dir=tmp_path, repo_id="test_gen0_gen1")
    gen0_count = distill_gen0_capsules(archive, seed=42, n_gen0_worlds=6)
    assert gen0_count > 0
    gen0_capsules = archive.list_capsules()
    assert len(gen0_capsules) == gen0_count
    assert all("gen0" in c.domain_tags for c in gen0_capsules)

    # Construct a blind world where train_pairs encode x >= 5, while test_pairs
    # are held out (including an adversarial label on x=100) to prove _verifier
    # never touches test_pairs during synthesis.
    world = BlindWorld(
        world_id="w_leak_check",
        regime="phase_threshold",
        seed=999,
        modulus=None,
        offset=None,
        valence=None,
        theta_c=5.0,
        train_pairs=tuple((x, int(x >= 5)) for x in range(0, 12)),
        test_pairs=((100, 0),),
    )
    res = default_arm_runner(world, "cegis_capsule_ratchet", archive=archive)
    # Synthesis learns x >= 5 from train_pairs; held-out test_pair (100, 0) fails post-eval.
    assert res.passed is False
    assert res.accuracy == 0.0
