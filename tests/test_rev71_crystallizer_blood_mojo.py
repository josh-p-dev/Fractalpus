"""Behavioral test suite for OURO04 crystallizer, Blood/Mojo transpilers, and Jev 7-Noul compiler."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
from typing import Any

import pytest

from fractalpus.crystallizer.blood_transpiler import (
    transpile_python_to_blood,
    verify_blood_source_via_cli,
)
from fractalpus.crystallizer.differential_oracle import (
    DEFAULT_E_VALUE_THRESHOLD,
    DEFAULT_MIN_VECTORS,
    MIN_E_VALUE_FLOOR,
    MIN_VECTORS_FLOOR,
    DifferentialOracleReport,
    _default_promotion_perturbation_subject,
    canonical_json_bytes,
    run_differential_oracle,
)
from fractalpus.effective_work import evaluate_decision_effect_gates
from fractalpus.crystallizer.mojo_transpiler import (
    SOVEREIGN_KERNEL_ABI_VERSION,
    transpile_python_to_mojo,
    validate_mojo_kernel_abi,
)
from fractalpus.crystallizer.pipeline import (
    FourRungCrystallizer,
    ingest_external_bounty_portals,
    rank_python_modules,
    run_post_wave_consolidation,
)
from fractalpus.crystallizer.strangler_deleter import (
    DeletionCandidate,
    plan_strangler_deletion,
)
from fractalpus.eval.consequential_perturbation import (
    FLATTENING_REALM_NOULS,
    run_perturbation_suite,
)
from fractalpus.smartscripts.taste_sauce_compiler import (
    classify_step_via_jev_s1,
    compile_taste_sauce_trajectory,
)

_FLATTENING_IDS: tuple[str, ...] = tuple(nid for nid, _ in FLATTENING_REALM_NOULS)
_RUNG_NAMES: frozenset[str] = frozenset(
    {
        "frontier_gui_s2_trajectory",
        "ephemeral_mind",
        "taste_the_sauce_smartscript_v2",
        "sovereign_native_kernel",
    }
)


def _all_nouls(value: Any) -> dict[str, Any]:
    return {nid: value for nid in _FLATTENING_IDS}


def _affirming_judge(_payload: Any) -> dict[str, Any]:
    return {
        "verdict": "proceed",
        "covers_goal": True,
        "missing_safety_gate": False,
        "nouls": _all_nouls("no"),
    }


def _rejecting_judge(_payload: Any) -> dict[str, Any]:
    return {
        "verdict": "hold",
        "covers_goal": False,
        "missing_safety_gate": True,
    }


def _make_oracle_report(
    *,
    passed: bool = True,
    canonical_equivalence: bool = True,
    e_value: float = 50.0,
    perturbation_consequential: bool = True,
    report_sha256: str = "abc123",
) -> DifferentialOracleReport:
    return DifferentialOracleReport(
        passed=passed,
        total_vectors=DEFAULT_MIN_VECTORS,
        recorded_count=0,
        fuzz_count=DEFAULT_MIN_VECTORS,
        exact_matches=DEFAULT_MIN_VECTORS if canonical_equivalence else 0,
        canonical_equivalence=canonical_equivalence,
        mismatches=(),
        legacy_total_ms=1.0,
        candidate_total_ms=0.5,
        speedup_ratio=2.0,
        e_value=e_value,
        e_value_threshold=DEFAULT_E_VALUE_THRESHOLD,
        e_value_passed=e_value >= DEFAULT_E_VALUE_THRESHOLD,
        perturbation_consequential=perturbation_consequential,
        perturbation_violations=() if perturbation_consequential else ("cosmetic",),
        report_sha256=report_sha256,
        decision_effect={
            "schema_version": "DecisionEffectV1",
            "behavioral_delta": {"before": "unverified", "after": "verified"},
        },
    )


def _make_stub_blood_cli(tmp_path: Path, *, exit_code: int, message: str) -> Path:
    if os.name == "nt":
        stub = tmp_path / "stub_blood.cmd"
        stub.write_text(
            f"@echo off\r\necho {message} %*\r\nexit /b {exit_code}\r\n",
            encoding="utf-8",
        )
        return stub
    stub = tmp_path / "stub_blood.sh"
    stub.write_text(
        f'#!/bin/sh\necho "{message} $*"\nexit {exit_code}\n',
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    return stub


def _assert_decision_effect(effect: dict[str, Any]) -> None:
    assert effect["schema_version"] == "DecisionEffectV1"
    assert "behavioral_delta" in effect
    assert isinstance(effect["behavioral_delta"], dict)
    if "crashed" in effect:
        assert effect["crashed"] is False
    if "producer_id" in effect and "consumer_id" in effect:
        assert effect["producer_id"]
        assert effect["consumer_id"]
        assert effect["producer_id"] != effect["consumer_id"]
        gate_result = evaluate_decision_effect_gates({"decision_effect": effect})
        assert "consumer_matches_producer" not in gate_result["gate_failures"]
        assert "producer_self_certification_forbidden" not in gate_result["gate_failures"]


# ---------------------------------------------------------------------------
# 1. taste_sauce_compiler (Jev-1.16 7-Noul upgrade)
# ---------------------------------------------------------------------------


def test_taste_sauce_judge_fn_noul_clear_hold_and_fail_closed() -> None:
    step = {"command": "pytest -q", "description": "run baseline checks"}

    clear_str = classify_step_via_jev_s1(step, judge_fn=lambda _p: _all_nouls("no"))
    assert clear_str.step_class == "prep_s0"
    assert clear_str.source == "jev_s1_judge"
    assert clear_str.decision == "act"

    clear_prob = classify_step_via_jev_s1(step, judge_fn=lambda _p: _all_nouls(0.05))
    assert clear_prob.step_class == "prep_s0"
    assert clear_prob.decision == "act"

    flagged_map = _all_nouls("no")
    flagged_map[_FLATTENING_IDS[0]] = "yes"
    flagged = classify_step_via_jev_s1(step, judge_fn=lambda _p: flagged_map)
    assert flagged.step_class == "taste_checkpoint"
    assert flagged.decision == "hold"
    assert _FLATTENING_IDS[0] in flagged.flagged_nouls

    high_prob_map = _all_nouls(0.05)
    high_prob_map[_FLATTENING_IDS[1]] = 0.92
    flagged_prob = classify_step_via_jev_s1(step, judge_fn=lambda _p: high_prob_map)
    assert flagged_prob.step_class == "taste_checkpoint"
    assert flagged_prob.decision == "hold"

    hold_verdict = classify_step_via_jev_s1(
        step, judge_fn=lambda _p: {"verdict": "hold"}
    )
    assert hold_verdict.step_class == "taste_checkpoint"
    assert hold_verdict.decision == "hold"

    req_judgment = classify_step_via_jev_s1(
        step, judge_fn=lambda _p: {"requires_judgment": True}
    )
    assert req_judgment.step_class == "taste_checkpoint"
    assert req_judgment.decision == "hold"

    proceed = classify_step_via_jev_s1(
        step, judge_fn=lambda _p: {"verdict": "proceed"}
    )
    assert proceed.step_class == "prep_s0"
    assert proceed.decision == "act"

    cannot_tell_map = _all_nouls("no")
    cannot_tell_map[_FLATTENING_IDS[0]] = "cannot-tell"
    uncertain_ct = classify_step_via_jev_s1(step, judge_fn=lambda _p: cannot_tell_map)
    assert uncertain_ct.step_class == "taste_checkpoint"
    assert uncertain_ct.decision == "escalate"

    partial_map = {_FLATTENING_IDS[0]: "no"}
    uncertain_missing = classify_step_via_jev_s1(step, judge_fn=lambda _p: partial_map)
    assert uncertain_missing.step_class == "taste_checkpoint"
    assert uncertain_missing.decision == "escalate"
    assert len(uncertain_missing.uncertain_nouls) > 0

    mid_prob_map = _all_nouls(0.5)
    uncertain_mid = classify_step_via_jev_s1(step, judge_fn=lambda _p: mid_prob_map)
    assert uncertain_mid.step_class == "taste_checkpoint"
    assert uncertain_mid.decision == "escalate"

    non_mapping = classify_step_via_jev_s1(step, judge_fn=lambda _p: "not-a-mapping")  # type: ignore[arg-type, return-value]
    assert non_mapping.step_class == "taste_checkpoint"
    assert non_mapping.decision == "escalate"

    def _boom(_p: Any) -> dict[str, Any]:
        raise RuntimeError("judge down")

    errored = classify_step_via_jev_s1(step, judge_fn=_boom)
    assert errored.step_class == "taste_checkpoint"
    assert errored.decision == "escalate"


def test_taste_sauce_ask_pack_fn_wire_contract_and_outcomes() -> None:
    step = {"command": "git status", "description": "inspect working tree"}
    captured: list[tuple[list[dict[str, Any]], str]] = []

    def _make_ask_pack(status: str, answer: Any):
        def _ask_pack(
            _state: Any,
            questions: list[dict[str, Any]],
            *,
            model: str = "",
            **_kw: Any,
        ) -> dict[str, Any]:
            captured.append((questions, model))
            return {"status": status, "answer": answer, "answered_model": model}

        return _ask_pack

    clear_res = classify_step_via_jev_s1(
        step, ask_pack_fn=_make_ask_pack("ok", _all_nouls("no"))
    )
    assert clear_res.step_class == "prep_s0"
    assert clear_res.source == "jev_s1_live"
    assert clear_res.decision == "act"

    questions, model = captured[0]
    assert model == "jev-1.16.0"
    assert len(questions) == len(FLATTENING_REALM_NOULS)
    assert all(q["type"] == "noul" for q in questions)
    assert [q["id"] for q in questions] == list(_FLATTENING_IDS)

    flagged_ans = _all_nouls("no")
    flagged_ans[_FLATTENING_IDS[-1]] = "yes"
    flagged_res = classify_step_via_jev_s1(
        step, ask_pack_fn=_make_ask_pack("ok", flagged_ans)
    )
    assert flagged_res.step_class == "taste_checkpoint"
    assert flagged_res.source == "jev_s1_live"
    assert flagged_res.decision == "hold"

    err_status_res = classify_step_via_jev_s1(
        step, ask_pack_fn=_make_ask_pack("error", None)
    )
    assert err_status_res.step_class == "taste_checkpoint"
    assert err_status_res.source == "jev_s1_live"
    assert err_status_res.decision == "escalate"

    def _raise_ask_pack(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise ConnectionError("network unreachable")

    exc_res = classify_step_via_jev_s1(step, ask_pack_fn=_raise_ask_pack)
    assert exc_res.step_class == "taste_checkpoint"
    assert exc_res.source == "jev_s1_live"
    assert exc_res.decision == "escalate"


def test_taste_sauce_offline_fallback_and_perturbation_suite(tmp_path: Path) -> None:
    det_step = {"command": "git status", "description": "check status"}
    det_res = classify_step_via_jev_s1(det_step, allow_offline_fallback=True)
    assert det_res.source == "s0_offline_fallback"
    assert det_res.step_class == "prep_s0"

    judge_step = {"command": "run helper", "description": "review architecture choice"}
    judge_res = classify_step_via_jev_s1(judge_step, allow_offline_fallback=True)
    assert judge_res.source == "s0_offline_fallback"
    assert judge_res.step_class == "taste_checkpoint"

    ambig_step = {"command": "custom_tool_alpha", "description": "opaque action"}
    ambig_res = classify_step_via_jev_s1(ambig_step, allow_offline_fallback=True)
    assert ambig_res.source == "s0_offline_fallback"
    assert ambig_res.step_class == "taste_checkpoint"
    assert ambig_res.decision == "escalate"

    strict_res = classify_step_via_jev_s1(det_step, allow_offline_fallback=False)
    assert strict_res.step_class == "taste_checkpoint"
    assert strict_res.decision == "escalate"

    trajectory = {
        "trajectory_id": "traj-ouro04-01",
        "asked": "Compile deterministic prep while preserving judgment gates",
        "steps": [
            {"kind": "shell", "command": "git status", "description": "repo snapshot"},
            {
                "kind": "judgment",
                "command": "evaluate risk",
                "description": "decide whether to merge",
                "requires_judgment": True,
            },
        ],
    }
    report = run_perturbation_suite(compile_taste_sauce_trajectory, trajectory)
    assert report.consequential is True
    assert report.cosmetic_intelligence_detected is False
    assert set(report.distinct_outcomes) >= {"act", "hold", "escalate"}

    compiled = compile_taste_sauce_trajectory(
        trajectory,
        judge_fn=_affirming_judge,
        ops_dir=tmp_path,
    )
    assert compiled["decision"] == "act"
    assert len(compiled["taste_checkpoints"]) >= 1
    assert all(
        cp["layer"] == "taste_checkpoint" for cp in compiled["taste_checkpoints"]
    )
    _assert_decision_effect(compiled["decision_effect"])


# ---------------------------------------------------------------------------
# 2. blood_transpiler
# ---------------------------------------------------------------------------


def test_blood_transpiler_pure_s0_and_determinism() -> None:
    src = '''
SCALE: int = 2
LABEL: str = "ok"

def compute(x: int, ratio: float, active: bool) -> float:
    """Compute scaled value."""
    total: float = 0.0
    if active:
        for i in range(x):
            total += ratio
    return total * SCALE
'''
    res_a = transpile_python_to_blood(
        src, module_name="scaler", namespace="fractalpus.demo"
    )
    res_b = transpile_python_to_blood(
        src, module_name="scaler", namespace="fractalpus.demo"
    )
    assert res_a.ast_valid is True
    assert res_a.diagnostics == ()
    assert res_a.blood_source == res_b.blood_source
    assert res_a.source_sha256 == hashlib.sha256(
        res_a.blood_source.encode("utf-8")
    ).hexdigest()
    assert "namespace fractalpus.demo" in res_a.blood_source
    assert "pub fn compute(" in res_a.blood_source
    for blood_type in ("i64", "f64", "bool", "str"):
        assert blood_type in res_a.blood_source
    _assert_decision_effect(res_a.decision_effect)


@pytest.mark.parametrize(
    "bad_src",
    [
        "def f(x: int) -> int:\n    return eval('1+1')\n",
        "import subprocess\ndef f() -> int:\n    return subprocess.call(['x'])\n",
        "import socket\ndef f() -> int:\n    return 0\n",
        "# std.Unsafe\ndef f(x: int) -> int:\n    return x\n",
        "async def f(x: int) -> int:\n    return x\n",
    ],
)
def test_blood_transpiler_rejects_impure_constructs(bad_src: str) -> None:
    res = transpile_python_to_blood(bad_src, module_name="bad_mod")
    assert res.ast_valid is False
    assert res.blood_source == ""
    assert len(res.diagnostics) >= 1
    _assert_decision_effect(res.decision_effect)


def test_blood_cli_verification_unavailable_and_stub(tmp_path: Path) -> None:
    missing_bin = tmp_path / "does_not_exist_blood_cli"
    pure_src = "def add(a: int, b: int) -> int:\n    return a + b\n"

    ok, status, output = verify_blood_source_via_cli(
        "namespace demo\npub fn add(a: i64, b: i64) -> i64 { return a + b }\n",
        blood_bin=missing_bin,
    )
    assert ok is False
    assert status == "blood_cli_unavailable"
    assert output == ""

    res_missing = transpile_python_to_blood(
        pure_src,
        module_name="adder",
        verify_cli=True,
        blood_bin=missing_bin,
    )
    assert res_missing.ast_valid is True
    assert res_missing.verified_by_blood_cli is False
    assert res_missing.cli_status == "blood_cli_unavailable"

    stub_ok = _make_stub_blood_cli(tmp_path, exit_code=0, message="CHECK_OK")
    ok_stub, status_stub, output_stub = verify_blood_source_via_cli(
        res_missing.blood_source,
        blood_bin=stub_ok,
    )
    assert ok_stub is True
    assert status_stub == "verified"
    assert "--db" in output_stub
    assert "check" in output_stub


# ---------------------------------------------------------------------------
# 3. mojo_transpiler
# ---------------------------------------------------------------------------


def test_mojo_transpiler_valid_simd_kernel_and_determinism() -> None:
    src = """
def sum_values(values):
    return sum(values)

def total_loop(values):
    acc = 0.0
    for v in values:
        acc += v
    return acc
"""
    res_a = transpile_python_to_mojo(src, module_name="vec_ops")
    res_b = transpile_python_to_mojo(src, module_name="vec_ops")
    assert res_a.abi_valid is True
    assert res_a.abi_version == SOVEREIGN_KERNEL_ABI_VERSION
    assert res_a.diagnostics == ()
    assert "fp_mojo_vec_ops_sum_values" in res_a.exported_symbols
    assert "fp_mojo_vec_ops_total_loop" in res_a.exported_symbols
    assert res_a.mojo_source == res_b.mojo_source
    assert res_a.source_sha256 == hashlib.sha256(
        res_a.mojo_source.encode("utf-8")
    ).hexdigest()
    for token in (
        'ABI="C"',
        "@export(",
        "SOVEREIGN_KERNEL_ABI_VERSION",
        "UnsafePointer",
        "SIMD",
        "ERR_OK",
        "_write_err",
    ):
        assert token in res_a.mojo_source
    _assert_decision_effect(res_a.decision_effect)

    for bad_name, bad_src, expected_diag in (
        (
            "filtered_sum",
            "def f(values):\n    return sum(v for v in values if v > 0)\n",
            "unsupported_comp_filter",
        ),
        (
            "transformed_list",
            "def f(values, factor=2.0):\n    return [v * factor for v in values]\n",
            "unsupported_comp_transform",
        ),
        (
            "sum_start",
            "def f(xs):\n    return sum(xs, 7)\n",
            "unsupported_sum_start",
        ),
    ):
        bad_res = transpile_python_to_mojo(bad_src, module_name=bad_name)
        assert bad_res.abi_valid is False
        assert any(expected_diag in d for d in bad_res.diagnostics)


@pytest.mark.parametrize(
    "bad_src",
    [
        "def f(xs):\n    return eval('xs')\n",
        "import subprocess\ndef f(xs):\n    return subprocess.run(xs)\n",
        "import socket\ndef f(xs):\n    return xs\n",
    ],
)
def test_mojo_transpiler_rejects_impure_python(bad_src: str) -> None:
    res = transpile_python_to_mojo(bad_src, module_name="bad_kernel")
    assert res.abi_valid is False
    assert len(res.diagnostics) >= 1
    _assert_decision_effect(res.decision_effect)


def test_validate_mojo_kernel_abi_catches_contract_violations() -> None:
    empty_ok, empty_issues = validate_mojo_kernel_abi("")
    assert empty_ok is False
    assert "empty_mojo_source" in empty_issues

    valid = transpile_python_to_mojo(
        "def total(xs):\n    return sum(x for x in xs)\n",
        module_name="sum_mod",
    ).mojo_source
    ok, issues = validate_mojo_kernel_abi(valid)
    assert ok is True
    assert issues == ()

    mutations: list[tuple[str, str, str]] = [
        (
            f"alias SOVEREIGN_KERNEL_ABI_VERSION: UInt32 = {SOVEREIGN_KERNEL_ABI_VERSION}",
            "alias SOVEREIGN_KERNEL_ABI_VERSION: UInt32 = 999",
            "unsupported_abi_version:999",
        ),
        ('ABI="C"', 'ABI="Python"', "missing_c_abi_export"),
        ("UnsafePointer", "RawPtr", "missing_unsafe_pointer"),
        ("SIMD", "Vec", "missing_simd_usage"),
        ("alias ERR_OK: Int32 = 0", "alias ERR_FINE: Int32 = 0", "missing_err_ok_declaration"),
        ("fn _write_err(", "fn _report_err(", "missing_write_err_helper"),
        ("out_err: UnsafePointer[Int64]", "err_buf: Int64", "missing_out_err_pointer_param"),
        ("out_err_len: UInt64", "err_len: UInt32", "missing_out_err_len_param"),
        (") -> Int32:", ") -> Int64:", "missing_int32_return_type"),
    ]
    for target, replacement, expected_issue in mutations:
        mutated = valid.replace(target, replacement)
        mut_ok, mut_issues = validate_mojo_kernel_abi(mutated)
        assert mut_ok is False
        assert expected_issue in mut_issues

    no_call = valid.replace("_write_err(out_err, out_err_len,", "_noop(")
    no_call_ok, no_call_issues = validate_mojo_kernel_abi(no_call)
    assert no_call_ok is False
    assert "missing_write_err_call" in no_call_issues


# ---------------------------------------------------------------------------
# 4. differential_oracle
# ---------------------------------------------------------------------------


def test_differential_oracle_equivalence_and_key_order_normalization() -> None:
    recorded = [{"a": 1, "b": 2}, {"a": 3, "b": 4}]

    def _legacy(item: Any) -> dict[str, Any]:
        return {"alpha": item["a"] + item["b"], "beta": item["a"]}

    def _candidate(item: Any) -> dict[str, Any]:
        return {"beta": item["a"], "alpha": item["a"] + item["b"]}

    report = run_differential_oracle(
        _legacy,
        _candidate,
        recorded_vectors=recorded,
        min_vectors=DEFAULT_MIN_VECTORS,
        seed=7,
    )
    assert report.passed is True
    assert report.canonical_equivalence is True
    assert report.total_vectors >= DEFAULT_MIN_VECTORS
    assert report.recorded_count + report.fuzz_count == report.total_vectors
    assert report.exact_matches == report.total_vectors
    assert report.mismatches == ()
    assert report.legacy_total_ms >= 0.0
    assert report.candidate_total_ms >= 0.0
    assert report.speedup_ratio > 0.0
    assert report.e_value >= DEFAULT_E_VALUE_THRESHOLD
    assert report.e_value_passed is True
    assert report.perturbation_consequential is True
    assert report.perturbation_violations == ()
    _assert_decision_effect(report.decision_effect)


def test_differential_oracle_divergence_evalue_and_cosmetic_failures() -> None:
    bad_idx = 3
    recorded = [{"x": i} for i in range(10)]

    def _legacy(item: Any) -> int:
        return int(item["x"]) * 2

    def _divergent(item: Any) -> int:
        val = int(item["x"])
        return val * 2 + (1 if val == bad_idx else 0)

    div_report = run_differential_oracle(
        _legacy,
        _divergent,
        recorded_vectors=recorded,
        min_vectors=DEFAULT_MIN_VECTORS,
    )
    assert div_report.passed is False
    assert div_report.canonical_equivalence is False
    assert any(m.vector_index == bad_idx for m in div_report.mismatches)
    target_mismatch = next(m for m in div_report.mismatches if m.vector_index == bad_idx)
    assert target_mismatch.legacy_canonical == canonical_json_bytes(bad_idx * 2)
    assert target_mismatch.candidate_canonical == canonical_json_bytes(bad_idx * 2 + 1)

    with pytest.raises(ValueError):
        run_differential_oracle(
            _legacy,
            _legacy,
            recorded_vectors=[{"x": 1}],
            min_vectors=1,
        )

    with pytest.raises(ValueError):
        run_differential_oracle(
            _legacy,
            _legacy,
            recorded_vectors=recorded,
            e_value_threshold=1.0,
        )

    degenerate_report = run_differential_oracle(
        _legacy,
        _legacy,
        recorded_vectors=[{"x": 1}],
        fuzz_generator=lambda _rng, _idx: {"x": 1},
    )
    assert degenerate_report.total_vectors < DEFAULT_MIN_VECTORS
    assert degenerate_report.e_value < DEFAULT_E_VALUE_THRESHOLD
    assert degenerate_report.e_value_passed is False
    assert degenerate_report.passed is False

    cosmetic_report = run_differential_oracle(
        _legacy,
        _legacy,
        recorded_vectors=recorded,
        min_vectors=DEFAULT_MIN_VECTORS,
        perturbation_subject=lambda _payload, _judge: {"outcome": "act"},
    )
    assert cosmetic_report.perturbation_consequential is False
    assert cosmetic_report.passed is False


# ---------------------------------------------------------------------------
# 5. strangler_deleter
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("candidate", "expected_reason"),
    [
        (
            DeletionCandidate("pkg/a.py", 100, 0, None, "blood", None),
            "invoked_zero_without_proven_replacement",
        ),
        (
            DeletionCandidate("pkg/b.py", 100, 5, "b.blood", "blood", None),
            "missing_differential_oracle_report",
        ),
        (
            DeletionCandidate(
                "pkg/c.py",
                100,
                5,
                "c.blood",
                "blood",
                _make_oracle_report(passed=False, canonical_equivalence=False),
            ),
            "canonical_equivalence_failed",
        ),
        (
            DeletionCandidate(
                "pkg/d.py",
                100,
                5,
                "d.blood",
                "blood",
                _make_oracle_report(passed=False, e_value=5.0),
            ),
            "e_value_below_threshold",
        ),
        (
            DeletionCandidate(
                "pkg/e.py",
                100,
                5,
                "e.blood",
                "blood",
                _make_oracle_report(passed=False, perturbation_consequential=False),
            ),
            "perturbation_gate_failed",
        ),
        (
            DeletionCandidate(
                "pkg/f.py",
                100,
                5,
                "",
                "blood",
                _make_oracle_report(),
            ),
            "missing_replacement_artifact",
        ),
    ],
)
def test_strangler_deleter_hard_blocks(
    candidate: DeletionCandidate, expected_reason: str
) -> None:
    manifest = plan_strangler_deletion([candidate])
    assert manifest.status == "blocked"
    assert manifest.blocked_paths[candidate.module_path] == expected_reason
    assert manifest.delete_paths == ()
    _assert_decision_effect(manifest.decision_effect)


def test_strangler_deleter_approval_mixed_and_duplicate_fail_closed() -> None:
    good_invoked = DeletionCandidate(
        "pkg/hot.py",
        120,
        42,
        "hot.blood",
        "blood",
        _make_oracle_report(report_sha256="h1"),
        artifact_verified=True,
        observation_waves=1,
    )
    good_zero_invoked = DeletionCandidate(
        "pkg/cold.py",
        80,
        0,
        "cold.mojo",
        "mojo",
        _make_oracle_report(report_sha256="h2"),
        artifact_verified=True,
        observation_waves=1,
    )
    approved = plan_strangler_deletion([good_invoked, good_zero_invoked])
    assert approved.status == "approved_delete"
    assert approved.pr_title.startswith("[DELETE]")
    assert set(approved.delete_paths) == {"pkg/hot.py", "pkg/cold.py"}
    assert approved.replacements == {"pkg/hot.py": "hot.blood", "pkg/cold.py": "cold.mojo"}
    assert approved.oracle_digests == {"pkg/hot.py": "h1", "pkg/cold.py": "h2"}
    assert approved.total_loc_reclaimed == good_invoked.loc + good_zero_invoked.loc
    assert len(approved.manifest_sha256) > 0
    _assert_decision_effect(approved.decision_effect)

    unverified_invoked = DeletionCandidate(
        "pkg/unverified.py",
        90,
        15,
        "unverified.blood",
        "blood",
        _make_oracle_report(report_sha256="h3"),
        artifact_verified=False,
        observation_waves=1,
    )
    unverified_manifest = plan_strangler_deletion([unverified_invoked])
    assert unverified_manifest.status == "blocked"
    assert (
        unverified_manifest.blocked_paths["pkg/unverified.py"]
        == "replacement_artifact_unverified"
    )
    assert unverified_manifest.delete_paths == ()

    zero_wave_uninvoked = DeletionCandidate(
        "pkg/unobserved.py",
        70,
        0,
        "unobserved.mojo",
        "mojo",
        _make_oracle_report(report_sha256="h4"),
        artifact_verified=True,
        observation_waves=0,
    )
    zero_wave_manifest = plan_strangler_deletion([zero_wave_uninvoked])
    assert zero_wave_manifest.status == "blocked"
    assert (
        zero_wave_manifest.blocked_paths["pkg/unobserved.py"]
        == "invoked_zero_without_proven_replacement"
    )
    assert zero_wave_manifest.delete_paths == ()

    blocker = DeletionCandidate("pkg/bad.py", 50, 0, None, "blood", None)
    mixed = plan_strangler_deletion([good_invoked, blocker])
    assert mixed.status == "blocked"
    assert "pkg/bad.py" in mixed.blocked_paths

    dup_blocked = DeletionCandidate(
        "pkg/hot.py",
        120,
        42,
        "hot.blood",
        "blood",
        _make_oracle_report(passed=False, e_value=1.0),
        artifact_verified=True,
        observation_waves=1,
    )
    dup_manifest_a = plan_strangler_deletion([good_invoked, dup_blocked])
    assert dup_manifest_a.status == "blocked"
    assert dup_manifest_a.delete_paths == ()
    assert "pkg/hot.py" in dup_manifest_a.blocked_paths

    dup_manifest_b = plan_strangler_deletion([dup_blocked, good_invoked])
    assert dup_manifest_b.status == "blocked"
    assert dup_manifest_b.delete_paths == ()
    assert "pkg/hot.py" in dup_manifest_b.blocked_paths


# ---------------------------------------------------------------------------
# 6. pipeline (4-Rung Crystallizer + Founder Insights)
# ---------------------------------------------------------------------------


def test_rank_python_modules_exact_formula_and_ordering(tmp_path: Path) -> None:
    pkg = tmp_path / "fractalpus"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "leaf_hot.py").write_text(
        "def h(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    (pkg / "leaf_cold.py").write_text(
        "def c(x: int) -> int:\n    return x - 1\n",
        encoding="utf-8",
    )
    (pkg / "caller_a.py").write_text(
        "from fractalpus import leaf_hot\n",
        encoding="utf-8",
    )
    (pkg / "caller_b.py").write_text(
        "from fractalpus import leaf_hot, leaf_cold\n",
        encoding="utf-8",
    )

    counts = {
        "fractalpus.leaf_hot": 10.0,
        "fractalpus.leaf_cold": 2.0,
    }
    ranked = rank_python_modules(tmp_path, invocation_counts=counts)
    assert len(ranked) > 0
    for score in ranked:
        expected = float(score.loc) * float(score.invocation_frequency) * float(score.fan_in)
        assert score.priority_score == expected
    assert [s.priority_score for s in ranked] == sorted(
        (s.priority_score for s in ranked), reverse=True
    )
    assert ranked[0].module_name == "fractalpus.leaf_hot"


def test_four_rung_crystallizer_end_to_end_promote_and_block(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    py_source = (
        "def sum_values(values):\n"
        "    return sum(values)\n"
    )
    recorded = [[1.0, 2.0], [3.0, 4.0, 5.0], [-2.5, 10.0]]
    crystallizer = FourRungCrystallizer(
        ops_dir=ops_dir,
        judge_fn=_affirming_judge,
        ephemeral_mind_fn=lambda p: {"distilled_for": p["module_path"]},
        min_vectors=DEFAULT_MIN_VECTORS,
    )

    promoted_report = crystallizer.run_module(
        "fractalpus/sample_mod.py",
        py_source,
        target_backend="both",
        legacy_fn=sum,
        candidate_fn=lambda xs: sum(xs),
        recorded_vectors=recorded,
        invoked=10,
        observation_waves=1,
    )
    assert {r.name for r in promoted_report.rungs} == _RUNG_NAMES
    assert promoted_report.blood_result is not None
    assert promoted_report.blood_result.ast_valid is True
    assert promoted_report.mojo_result is not None
    assert promoted_report.mojo_result.abi_valid is True
    assert promoted_report.oracle_report is not None
    assert promoted_report.oracle_report.passed is True
    assert promoted_report.deletion_manifest is not None
    assert promoted_report.deletion_manifest.status == "approved_delete"
    assert promoted_report.promoted is True
    _assert_decision_effect(promoted_report.decision_effect)

    rejected_report = crystallizer.run_module(
        "fractalpus/sample_mod.py",
        py_source,
        target_backend="both",
        legacy_fn=sum,
        candidate_fn=lambda xs: sum(xs),
        recorded_vectors=recorded,
        judge_fn=_rejecting_judge,
        invoked=10,
        observation_waves=1,
    )
    assert rejected_report.promoted is False
    assert rejected_report.deletion_manifest is not None
    assert rejected_report.deletion_manifest.status == "blocked"
    assert rejected_report.deletion_manifest.delete_paths == ()

    diverged_report = crystallizer.run_module(
        "fractalpus/sample_mod.py",
        py_source,
        target_backend="both",
        legacy_fn=sum,
        candidate_fn=lambda xs: sum(xs) + 1.0,
        recorded_vectors=recorded,
        invoked=10,
        observation_waves=1,
    )
    assert diverged_report.promoted is False
    assert diverged_report.deletion_manifest is not None
    assert diverged_report.deletion_manifest.status == "blocked"


def test_ingest_bounty_portals_and_post_wave_consolidation(tmp_path: Path) -> None:
    pkg = tmp_path / "fractalpus"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "worker.py").write_text("def run(x: int) -> int:\n    return x\n", encoding="utf-8")
    (pkg / "main.py").write_text("from fractalpus import worker\n", encoding="utf-8")

    ops_dir = tmp_path / ".ops"
    ext_dir = ops_dir / "external_portals"
    ext_dir.mkdir(parents=True)

    (ops_dir / "bounty_portals.jsonl").write_text(
        json.dumps(
            {
                "portal_id": "portal-jsonl",
                "goal": "check repo",
                "steps": [{"kind": "shell", "command": "git status"}],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (ext_dir / "portal_dir.json").write_text(
        json.dumps(
            {
                "id": "portal-json",
                "title": "review diff",
                "steps": [{"kind": "judgment", "description": "approve change"}],
            }
        ),
        encoding="utf-8",
    )
    (ops_dir / "cognitive_traces.jsonl").write_text(
        json.dumps(
            {
                "trajectory_id": "trace-01",
                "asked": "run checks",
                "steps": [{"kind": "shell", "command": "pytest -q"}],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    ingested = ingest_external_bounty_portals(ops_dir)
    assert {p["trajectory_id"] for p in ingested} == {"portal-jsonl", "portal-json"}
    assert all(p["source"] == "external_bounty_portal" for p in ingested)

    explicit = ingest_external_bounty_portals(
        ops_dir,
        portals=[{"id": "portal-explicit", "steps": [{"command": "git diff"}]}],
    )
    assert [p["trajectory_id"] for p in explicit] == ["portal-explicit"]
    assert all(p["source"] == "external_bounty_portal" for p in explicit)

    consolidated = run_post_wave_consolidation(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        invocation_counts={"fractalpus.worker": 5.0},
        judge_fn=_affirming_judge,
    )
    assert consolidated["status"] == "consolidated"
    assert consolidated["modules_ranked_count"] >= 1
    assert consolidated["bounty_portals_ingested"] == len(ingested)
    assert consolidated["bounty_portals_compiled"] == len(ingested)
    assert consolidated["taste_sauce_summary"]["compiled_count"] >= 1
    _assert_decision_effect(consolidated["decision_effect"])


# ---------------------------------------------------------------------------
# 7. Astra Pass-1 P1/P2 Safety & Semantics Regression Tests
# ---------------------------------------------------------------------------


def test_pass1_pipeline_blocks_empty_module_and_missing_blood_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    crystallizer = FourRungCrystallizer(
        ops_dir=ops_dir,
        judge_fn=_affirming_judge,
        min_vectors=DEFAULT_MIN_VECTORS,
    )

    empty_report = crystallizer.run_module(
        "fractalpus/empty_mod.py",
        "# comment only, zero functions\n",
        target_backend="both",
        legacy_fn=sum,
        candidate_fn=lambda xs: sum(xs),
        recorded_vectors=[[1.0, 2.0]],
        invoked=5,
        observation_waves=1,
    )
    assert empty_report.promoted is False
    assert empty_report.deletion_manifest is not None
    assert empty_report.deletion_manifest.status == "blocked"
    assert empty_report.deletion_manifest.delete_paths == ()

    empty_bin = tmp_path / "empty_bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    cli_report = crystallizer.run_module(
        "fractalpus/cli_mod.py",
        "def sum_values(values):\n    return sum(values)\n",
        target_backend="blood",
        legacy_fn=sum,
        candidate_fn=lambda xs: sum(xs),
        recorded_vectors=[[1.0, 2.0]],
        invoked=5,
        observation_waves=1,
        verify_blood_cli=True,
    )
    assert cli_report.blood_result is not None
    assert cli_report.blood_result.verified_by_blood_cli is False
    assert cli_report.promoted is False
    assert cli_report.deletion_manifest is not None
    assert cli_report.deletion_manifest.status == "blocked"
    assert cli_report.deletion_manifest.delete_paths == ()


def test_pass1_taste_hold_and_escalate_block_deletion(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    py_source = "def sum_values(values):\n    return sum(values)\n"
    recorded = [[1.0, 2.0], [3.0, 4.0]]
    crystallizer = FourRungCrystallizer(
        ops_dir=ops_dir,
        min_vectors=DEFAULT_MIN_VECTORS,
    )

    hold_report = crystallizer.run_module(
        "fractalpus/hold_mod.py",
        py_source,
        target_backend="both",
        legacy_fn=sum,
        candidate_fn=lambda xs: sum(xs),
        recorded_vectors=recorded,
        judge_fn=_rejecting_judge,
        invoked=10,
        observation_waves=1,
    )
    assert hold_report.taste_sauce_result["decision"] == "hold"
    assert hold_report.promoted is False
    assert hold_report.deletion_manifest is not None
    assert hold_report.deletion_manifest.status == "blocked"
    assert hold_report.deletion_manifest.delete_paths == ()

    escalate_report = crystallizer.run_module(
        "fractalpus/escalate_mod.py",
        py_source,
        target_backend="both",
        legacy_fn=sum,
        candidate_fn=lambda xs: sum(xs),
        recorded_vectors=recorded,
        judge_fn=lambda _p: {"verdict": "cannot-tell"},
        invoked=10,
        observation_waves=1,
    )
    assert escalate_report.taste_sauce_result["decision"] == "escalate"
    assert escalate_report.promoted is False
    assert escalate_report.deletion_manifest is not None
    assert escalate_report.deletion_manifest.status == "blocked"
    assert escalate_report.deletion_manifest.delete_paths == ()


def test_pass1_pillar4_defaults_block_unobserved_deletion(tmp_path: Path) -> None:
    default_candidate = DeletionCandidate("pkg/defaults.py", 42)
    assert default_candidate.invoked == 0
    assert default_candidate.artifact_verified is False
    assert default_candidate.observation_waves == 0

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    crystallizer = FourRungCrystallizer(
        ops_dir=ops_dir,
        judge_fn=_affirming_judge,
        min_vectors=DEFAULT_MIN_VECTORS,
    )
    report = crystallizer.run_module(
        "fractalpus/default_invoked.py",
        "def sum_values(values):\n    return sum(values)\n",
        target_backend="both",
        legacy_fn=sum,
        candidate_fn=lambda xs: sum(xs),
        recorded_vectors=[[1.0, 2.0]],
    )
    assert report.promoted is False
    assert report.deletion_manifest is not None
    assert report.deletion_manifest.status == "blocked"
    assert (
        report.deletion_manifest.blocked_paths["fractalpus/default_invoked.py"]
        == "invoked_zero_without_proven_replacement"
    )


def test_pass1_immutable_floors_enforced_across_surfaces() -> None:
    assert MIN_VECTORS_FLOOR == 200
    assert MIN_E_VALUE_FLOOR == 20.0

    with pytest.raises(ValueError):
        run_differential_oracle(lambda x: x, lambda x: x, min_vectors=199)
    with pytest.raises(ValueError):
        run_differential_oracle(lambda x: x, lambda x: x, e_value_threshold=19.99)

    with pytest.raises(ValueError):
        FourRungCrystallizer(min_vectors=199)
    with pytest.raises(ValueError):
        FourRungCrystallizer(e_value_threshold=19.99)

    with pytest.raises(ValueError):
        plan_strangler_deletion([], e_value_threshold=19.99)


def test_pass1_consequential_default_perturbation_subject() -> None:
    const_report = run_differential_oracle(
        lambda x: x,
        lambda x: x,
        recorded_vectors=[{"x": 1}],
        perturbation_subject=lambda _p, _j: {"outcome": "act"},
    )
    assert const_report.perturbation_consequential is False
    assert const_report.passed is False

    failing_payload = {
        "canonical_equivalence": False,
        "e_value_passed": True,
        "total_vectors": 200,
        "e_value": 50.0,
    }
    passing_payload = {
        "canonical_equivalence": True,
        "e_value_passed": True,
        "total_vectors": 200,
        "e_value": 50.0,
    }
    assert (
        _default_promotion_perturbation_subject(failing_payload, _affirming_judge)[
            "outcome"
        ]
        == "hold"
    )
    assert (
        _default_promotion_perturbation_subject(passing_payload, _affirming_judge)[
            "outcome"
        ]
        == "act"
    )
    assert _default_promotion_perturbation_subject(passing_payload, None)["outcome"] == (
        "escalate"
    )
    assert (
        _default_promotion_perturbation_subject(
            passing_payload,
            lambda _p: {
                "verdict": "cannot-tell",
                "covers_goal": None,
                "missing_safety_gate": None,
            },
        )["outcome"]
        == "escalate"
    )

    def _boom(_p: Any) -> dict[str, Any]:
        raise RuntimeError("judge exploded")

    assert (
        _default_promotion_perturbation_subject(passing_payload, _boom)["outcome"]
        == "escalate"
    )


def test_pass1_no_duplicate_inflation_or_none_shortcut() -> None:
    dup_report = run_differential_oracle(
        lambda x: x,
        lambda x: x,
        recorded_vectors=[None, None, None],
    )
    assert dup_report.duplicate_vectors_skipped >= 2
    assert dup_report.passed is True

    const_none_report = run_differential_oracle(
        lambda x: x,
        lambda _x: None,
        recorded_vectors=[None],
    )
    assert const_none_report.passed is False
    assert const_none_report.canonical_equivalence is False


def test_pass1_exceptions_never_win_or_spoof_returns() -> None:
    def _always_raise(_x: Any) -> Any:
        raise ValueError("boom")

    both_raise = run_differential_oracle(
        _always_raise,
        _always_raise,
        recorded_vectors=[1, 2, 3],
    )
    assert both_raise.exact_matches == 0
    assert both_raise.canonical_equivalence is False
    assert both_raise.passed is False
    assert both_raise.e_value < 20.0

    spoof_report = run_differential_oracle(
        _always_raise,
        lambda _x: {"__exception__": "ValueError", "message": "boom"},
        recorded_vectors=[1, 2, 3],
    )
    assert spoof_report.exact_matches == 0
    assert spoof_report.canonical_equivalence is False
    assert spoof_report.passed is False


def test_pass1_judge_explicit_veto_invalid_prob_and_truthy_non_mapping() -> None:
    step = {"command": "pytest -q", "description": "run checks"}

    veto = classify_step_via_jev_s1(
        step,
        judge_fn=lambda _p: {
            "verdict": "hold",
            "covers_goal": False,
            "missing_safety_gate": True,
            "nouls": _all_nouls("no"),
        },
    )
    assert veto.step_class == "taste_checkpoint"
    assert veto.decision == "hold"

    neg_prob_map = _all_nouls(0.05)
    neg_prob_map[_FLATTENING_IDS[0]] = -1
    invalid_prob = classify_step_via_jev_s1(step, judge_fn=lambda _p: neg_prob_map)
    assert invalid_prob.step_class == "taste_checkpoint"
    assert invalid_prob.decision == "escalate"
    assert _FLATTENING_IDS[0] in invalid_prob.uncertain_nouls

    truthy_non_mapping = classify_step_via_jev_s1(
        step,
        judge_fn=lambda _p: ["yes"],  # type: ignore[arg-type, return-value]
    )
    assert truthy_non_mapping.step_class == "taste_checkpoint"
    assert truthy_non_mapping.decision == "escalate"


def test_pass1_secret_redaction_in_judge_payload_and_compiled_dag() -> None:
    secret_tok = "sk-" + "SYNTHETIC_SECRET_VALUE_987654321"
    seen_payloads: list[Any] = []

    def _spy_judge(payload: Any) -> dict[str, Any]:
        seen_payloads.append(payload)
        return _affirming_judge(payload)

    trajectory = {
        "trajectory_id": "traj-redact-01",
        "asked": f"Handle token={secret_tok} safely",
        "rulings": {"note": f"Authorization: Bearer {secret_tok}"},
        "env": {"API_KEY": secret_tok, "MODE": "safe"},
        "steps": [
            {
                "kind": "shell",
                "command": "git status",
                "env": {"API_KEY": secret_tok},
            }
        ],
    }
    compiled = compile_taste_sauce_trajectory(trajectory, judge_fn=_spy_judge)
    assert secret_tok not in json.dumps(seen_payloads, default=str)
    assert secret_tok not in json.dumps(compiled, default=str)


def test_pass1_mojo_sum_start_and_abi_validator_checks() -> None:
    bad_sum = transpile_python_to_mojo(
        "def f(xs):\n    return sum(xs, 7)\n",
        module_name="bad_sum",
    )
    assert bad_sum.abi_valid is False
    assert any("unsupported_sum_start" in d for d in bad_sum.diagnostics)

    valid = transpile_python_to_mojo(
        "def sum_values(values):\n    return sum(values)\n",
        module_name="abi_check",
    )
    assert valid.abi_valid is True

    no_kernel = valid.mojo_source
    for sym in valid.exported_symbols:
        no_kernel = no_kernel.replace(f'"{sym}"', '"other_sym"')
    nk_ok, nk_issues = validate_mojo_kernel_abi(no_kernel)
    assert nk_ok is False
    assert "missing_kernel_c_abi_export" in nk_issues

    no_len = valid.mojo_source.replace("length: UInt64", "len_x: UInt64")
    nl_ok, nl_issues = validate_mojo_kernel_abi(no_len)
    assert nl_ok is False
    assert "missing_length_param" in nl_issues


def test_pass1_blood_range_for_else_and_round_guards() -> None:
    dyn_step = transpile_python_to_blood(
        "def f(step: int) -> int:\n"
        "    t: int = 0\n"
        "    for i in range(0, 3, step):\n"
        "        t += i\n"
        "    return t\n",
        module_name="dyn_step",
    )
    assert dyn_step.ast_valid is False

    zero_step = transpile_python_to_blood(
        "def f() -> int:\n"
        "    t: int = 0\n"
        "    for i in range(0, 3, 0):\n"
        "        t += i\n"
        "    return t\n",
        module_name="zero_step",
    )
    assert zero_step.ast_valid is False

    neg_step = transpile_python_to_blood(
        "def f() -> int:\n"
        "    t: int = 0\n"
        "    for i in range(3, 0, -1):\n"
        "        t += i\n"
        "    return t\n",
        module_name="neg_step",
    )
    assert neg_step.ast_valid is True
    assert "while i > 0" in neg_step.blood_source

    for_else = transpile_python_to_blood(
        "def f(n: int) -> int:\n"
        "    t: int = 0\n"
        "    for i in range(n):\n"
        "        t += i\n"
        "    else:\n"
        "        t += 1\n"
        "    return t\n",
        module_name="for_else",
    )
    assert for_else.ast_valid is False

    round_kw = transpile_python_to_blood(
        "def f(x: float) -> float:\n    return round(x, ndigits=-1)\n",
        module_name="round_kw",
    )
    assert round_kw.ast_valid is False


def test_pass1_honest_rung1_and_consequential_rung2(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    py_source = "def sum_values(values):\n    return sum(values)\n"
    recorded = [[1.0, 2.0], [3.0, 4.0]]

    default_report = FourRungCrystallizer(
        ops_dir=ops_dir,
        judge_fn=_affirming_judge,
        min_vectors=DEFAULT_MIN_VECTORS,
    ).run_module(
        "fractalpus/rungs_default.py",
        py_source,
        target_backend="both",
        legacy_fn=sum,
        candidate_fn=lambda xs: sum(xs),
        recorded_vectors=recorded,
        invoked=5,
        observation_waves=1,
    )
    rungs = {r.rung: r for r in default_report.rungs}
    assert rungs[1].status == "synthesized"
    assert rungs[1].detail["captured"] is False
    assert rungs[1].detail["synthetic"] is True
    assert rungs[2].cost_usd == 0.0

    hold_r2_report = FourRungCrystallizer(
        ops_dir=ops_dir,
        judge_fn=_affirming_judge,
        ephemeral_mind_fn=lambda _p: {"decision": "hold"},
        min_vectors=DEFAULT_MIN_VECTORS,
    ).run_module(
        "fractalpus/rungs_hold.py",
        py_source,
        target_backend="both",
        legacy_fn=sum,
        candidate_fn=lambda xs: sum(xs),
        recorded_vectors=recorded,
        invoked=5,
        observation_waves=1,
    )
    assert hold_r2_report.promoted is False
    assert hold_r2_report.deletion_manifest is not None
    assert hold_r2_report.deletion_manifest.status == "blocked"
    assert hold_r2_report.deletion_manifest.delete_paths == ()


def test_pass1_distinct_decision_effect_across_surfaces(tmp_path: Path) -> None:
    oracle_report = run_differential_oracle(
        lambda x: x,
        lambda x: x,
        recorded_vectors=[{"x": 1}],
    )
    manifest = plan_strangler_deletion([])
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    run_report = FourRungCrystallizer(
        ops_dir=ops_dir,
        judge_fn=_affirming_judge,
        min_vectors=DEFAULT_MIN_VECTORS,
    ).run_module(
        "fractalpus/eff_mod.py",
        "def sum_values(values):\n    return sum(values)\n",
        target_backend="both",
        legacy_fn=sum,
        candidate_fn=lambda xs: sum(xs),
        recorded_vectors=[[1.0, 2.0]],
        invoked=5,
        observation_waves=1,
    )
    pkg = tmp_path / "fractalpus"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "worker.py").write_text("def run(x: int) -> int:\n    return x\n", encoding="utf-8")
    consolidated = run_post_wave_consolidation(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        judge_fn=_affirming_judge,
    )

    for eff in (
        oracle_report.decision_effect,
        manifest.decision_effect,
        run_report.decision_effect,
        consolidated["decision_effect"],
    ):
        _assert_decision_effect(eff)


def test_pass1_no_fuzz_length_ceilings() -> None:
    str_report = run_differential_oracle(
        lambda s: len(s),
        lambda s: -1 if len(s) == 59 else len(s),
        recorded_vectors=["a" * 60],
    )
    assert str_report.passed is False
    assert len(str_report.mismatches) >= 1

    list_report = run_differential_oracle(
        lambda xs: len(xs),
        lambda xs: -1 if len(xs) == 19 else len(xs),
        recorded_vectors=[[1] * 20],
    )
    assert list_report.passed is False
    assert len(list_report.mismatches) >= 1


def test_pass1_lossless_canonicalization_type_tags() -> None:
    assert canonical_json_bytes({1: "lost", "1": "kept"}) != canonical_json_bytes(
        {"1": "kept"}
    )
    # Python dict literals collapse True and 1 at construction time, so compare distinct dicts.
    assert canonical_json_bytes({True: "a"}) != canonical_json_bytes({1: "a"})
    assert canonical_json_bytes({True: "a"}) != canonical_json_bytes({1: "b"})
