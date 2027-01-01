"""Tests for FO-3 #8988 strangler-fig extraction of proof_verifier and ci_local helpers."""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from types import SimpleNamespace

from fractalpus import ci_local, proof_verifier
from fractalpus.invention_synthesizer import ASTNode
from fractalpus.strangler_cells import verifier_and_ci_helpers as helpers


def test_reexport_identity_proof_verifier() -> None:
    names = [
        "_canonical_sha256",
        "_utc_now_iso",
        "_count_ast_steps",
        "_sample_point",
        "_golden_values_match",
        "_compute_primitive_sha256",
        "_compute_primitive_proof_sha256",
        "_compute_proof_sha256",
        "_compute_pc2_certificate_sha256",
        "_normalize_pc2_obligation",
        "scan_ast_safety_forbidden",
        "_FORBIDDEN_AST_NAMES",
    ]
    for name in names:
        assert getattr(proof_verifier, name) is getattr(helpers, name), f"Mismatch for {name}"


def test_reexport_identity_ci_local() -> None:
    names = [
        "_HEX_CHARS",
        "_DEFAULT_PYTEST_CMDS",
        "_is_valid_sha40",
        "_is_ops_runtime_path",
        "_is_default_pytest_cmd",
        "_is_pcp_level_file",
        "_merge_invariant_and_targets",
        "format_elegance_delta",
        "_extract_score_from_json",
        "format_run_tests_summary",
        "format_comparison_summary",
        "format_comparison_markdown",
        "_format_human_summary",
        "format_github_step_summary",
        "build_json_summary",
        "format_compact_summary",
        "format_table_summary",
    ]
    for name in names:
        assert getattr(ci_local, name) is getattr(helpers, name), f"Mismatch for {name}"


def test_no_circular_imports_in_verifier_and_ci_helpers() -> None:
    src_path = Path(helpers.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name not in (
                    "fractalpus.proof_verifier",
                    "fractalpus.ci_local",
                )
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert mod not in ("fractalpus.proof_verifier", "fractalpus.ci_local")
            if mod == "datetime":
                assert all(a.name != "UTC" for a in node.names)
    assert "fractalpus.proof_verifier" not in sys.modules or helpers is not None


def test_proof_verifier_helpers_behavior() -> None:
    h1 = helpers._canonical_sha256({"b": 2, "a": 1})
    h2 = helpers._canonical_sha256({"a": 1, "b": 2})
    assert h1 == h2 and len(h1) == 64

    ts = helpers._utc_now_iso()
    assert ts.endswith("+00:00")

    leaf = ASTNode("CONST", (1,))
    assert helpers._count_ast_steps(leaf) == 1
    if_node = ASTNode("IF", (leaf, ASTNode("ADD", (leaf, leaf)), leaf))
    assert helpers._count_ast_steps(if_node) == 5

    iv_bottom = proof_verifier.Interval.bottom()
    assert helpers._sample_point(iv_bottom) == 0.0
    assert helpers._sample_point(proof_verifier.Interval(-5.0, 5.0)) == 0.0
    assert helpers._sample_point(proof_verifier.Interval(3.0, 7.0)) == 3.0

    assert helpers._golden_values_match(1.0, 1.0 + 1e-12) is True
    assert helpers._golden_values_match(True, False) is False
    assert helpers._golden_values_match("a", "a") is True

    p_sha = helpers._compute_primitive_sha256(primitive_id="p1", arity=1, body_dict={"op": "CONST"})
    assert p_sha == helpers._compute_primitive_sha256(
        primitive_id="p1", arity=1, body_dict={"op": "CONST"}
    )
    assert p_sha != helpers._compute_primitive_sha256(
        primitive_id="p2", arity=1, body_dict={"op": "CONST"}
    )
    assert helpers._is_valid_sha40(p_sha[:40])
    c_sha = helpers._compute_pc2_certificate_sha256({"a": 1, "certificate_sha256": "ignored"})
    assert c_sha == helpers._compute_pc2_certificate_sha256({"a": 1})

    obl = SimpleNamespace(obligation="bounded", proved=True, detail="ok", witness=None)
    assert helpers._normalize_pc2_obligation(obl) == {
        "obligation": "bounded",
        "proved": True,
        "detail": "ok",
        "witness": None,
    }
    assert helpers._normalize_pc2_obligation({"obligation": "x", "proved": 0, "detail": "d"}) == {
        "obligation": "x",
        "proved": False,
        "detail": "d",
        "witness": None,
    }

    ok_clean, bad_clean = helpers.scan_ast_safety_forbidden("def f(x): return x + 1")
    assert ok_clean is True and bad_clean == ()
    ok_bad, bad = helpers.scan_ast_safety_forbidden("import os\nos.system('echo hi')\neval('1')")
    assert ok_bad is False and "import" in bad and "os.system" in bad and "eval" in bad
    ok_syn, bad_syn = helpers.scan_ast_safety_forbidden("def broken(")
    assert ok_syn is False and bad_syn == ("syntax_error",)


def test_ci_local_helpers_behavior(tmp_path: Path) -> None:
    assert helpers._is_valid_sha40("a" * 40) is True
    assert helpers._is_valid_sha40("A" * 40) is False
    assert helpers._is_valid_sha40("a" * 39) is False

    assert helpers._is_ops_runtime_path(".ops/state.json") is True
    assert helpers._is_ops_runtime_path("fractalpus/ci_local.py") is False

    assert helpers._is_default_pytest_cmd("pytest -q") is True
    assert helpers._is_default_pytest_cmd(["python3", "-m", "pytest", "-q"]) is True
    assert helpers._is_default_pytest_cmd("npm test") is False

    assert helpers._is_pcp_level_file("pcp/levels/L0.md") is True
    assert helpers._is_pcp_level_file("pcp/base.md") is False

    tfile = tmp_path / "tests" / "test_sample.py"
    tfile.parent.mkdir(parents=True)
    tfile.write_text("", encoding="utf-8")
    assert helpers._merge_invariant_and_targets(tmp_path, ["tests"]) == ["tests"]
    assert "tests/test_sample.py" in helpers._merge_invariant_and_targets(
        tmp_path, ["tests/test_sample.py"]
    )

    assert helpers.format_elegance_delta(5) == "+5"
    assert helpers.format_elegance_delta(0) == "0"
    assert helpers.format_elegance_delta(-3) == "-3"

    assert helpers._extract_score_from_json({"elegance_score": 92}) == 92
    assert helpers._extract_score_from_json({"elegance": {"elegance_score": 88}}) == 88
    assert helpers._extract_score_from_json({"elegance_score": True}) is None

    assert "SKIP" in helpers.format_run_tests_summary({"total": 0})
    assert "PASS" in helpers.format_run_tests_summary({"total": 2, "ok": True, "passed": 2})
    assert "FAIL" in helpers.format_run_tests_summary({"total": 1, "ok": False, "failed": 1})

    comp = {
        "regressed": False,
        "baseline_status": "pass",
        "current_status": "pass",
        "duration_seconds": {"baseline": 1.0, "current": 0.5, "delta": -0.5},
        "elegance": {"score_delta": 2, "p1_delta": 0, "p2_delta": -1, "baseline_score": 90, "current_score": 92},
    }
    assert "Receipt comparison: OK" in helpers.format_comparison_summary(comp)
    assert "### CI-Local Receipt Comparison" in helpers.format_comparison_markdown(comp)

    receipt = {
        "dry_run": False,
        "passed": True,
        "base_ref": "origin/main",
        "changed_files": ["a.py"],
        "pytest_targets": ["tests/test_a.py"],
        "selection_reason": "unit",
        "total_duration_seconds": 1.25,
        "steps": [
            {"name": "pytest", "exit_code": 0, "duration_seconds": 1.25, "command": ["pytest", "-q"]}
        ],
    }
    assert "Fast Gate Local (PASS)" in helpers._format_human_summary(receipt)
    assert "Fractalpus CI-Local Summary" in helpers.format_github_step_summary(receipt)
    summary = helpers.build_json_summary(receipt)
    assert summary["passed"] is True and summary["stages"][0]["name"] == "pytest"
    assert "PASS=1" in helpers.format_compact_summary(receipt)
    assert "STAGE" in helpers.format_table_summary(receipt)
