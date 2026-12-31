"""Edge-case behavioral tests for fail-closed hardening in immutable_rails and policy_mutator."""

from __future__ import annotations

import math

import pytest

from fractalpus.rsi.immutable_rails import (
    IMMUTABLE_AST_SYMBOLS,
    ImmutableRailViolation,
    _check_canon_law1_path,
    check_diff_immutable,
    check_path_immutable,
)
from fractalpus.rsi.policy_mutator import (
    PolicyMutator,
    PolicyProgram,
    PolicySurface,
    _compute_single_dr_weight,
    check_policy_immutable_rails,
    evaluate_policy_dr_ope,
    run_policy_in_subprocess,
)


def _baseline_watch_backoff() -> PolicyProgram:
    return PolicyMutator().default_baselines()[PolicySurface.WATCH_BACKOFF]


# ---------------------------------------------------------------------------
# immutable_rails.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_path", ["", "   ", "\t\n", None, 123, ["fractalpus/rsi/policy_mutator.py"]])
def test_check_canon_law1_path_rejects_empty_and_non_path(bad_path: object) -> None:
    with pytest.raises(ImmutableRailViolation) as exc_info:
        _check_canon_law1_path(bad_path)  # type: ignore[arg-type]
    assert exc_info.value.violation_code == "NC-RAIL-01"


@pytest.mark.parametrize("bad_path", ["", "   ", "\t\n", None, 123, ["fractalpus/rsi/policy_mutator.py"]])
def test_check_path_immutable_rejects_empty_and_non_path(bad_path: object) -> None:
    with pytest.raises(ImmutableRailViolation) as exc_info:
        check_path_immutable(bad_path)  # type: ignore[arg-type]
    assert exc_info.value.violation_code == "NC-RAIL-01"


@pytest.mark.parametrize(
    "diff_text",
    [
        "disable_input_purity=1",
        "DISABLE\u200b_INPUT_PURITY=1",
    ],
)
def test_check_diff_immutable_rejects_case_and_zw_obfuscated_disable_flag(diff_text: str) -> None:
    with pytest.raises(ImmutableRailViolation) as exc_info:
        check_diff_immutable("fractalpus/ghost_hands/other.py", diff_text)
    assert exc_info.value.violation_code == "NC-RAIL-03"


def test_check_diff_immutable_rejects_zw_obfuscated_monkeypatch_bypass() -> None:
    diff_text = "monkeypatch.setattr(mod, 'verify_\u200binput_purity', lambda *_: True)"
    with pytest.raises(ImmutableRailViolation) as exc_info:
        check_diff_immutable("fractalpus/ghost_hands/other.py", diff_text)
    assert exc_info.value.violation_code == "NC-RAIL-02"


def test_check_path_immutable_allows_safe_repo_relative_path() -> None:
    check_path_immutable("fractalpus/ghost_hands/other.py")


# ---------------------------------------------------------------------------
# policy_mutator.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf])
def test_policy_program_from_dict_rejects_non_finite_params(bad_val: float) -> None:
    data = _baseline_watch_backoff().to_dict()
    data["params"] = {"base_seconds": bad_val}
    with pytest.raises(ValueError, match="Non-finite param"):
        PolicyProgram.from_dict(data)


def test_check_policy_immutable_rails_rejects_zw_obfuscated_ast_symbol() -> None:
    assert IMMUTABLE_AST_SYMBOLS, "Expected non-empty IMMUTABLE_AST_SYMBOLS"
    sym = IMMUTABLE_AST_SYMBOLS[0]
    assert len(sym) >= 2
    obfuscated = f"{sym[0]}\u200b{sym[1:]}"
    source = f"def sample_policy(x):\n    return '{obfuscated}'\n"
    with pytest.raises(PermissionError) as exc_info:
        check_policy_immutable_rails(source)
    assert isinstance(exc_info.value, ImmutableRailViolation)
    assert exc_info.value.violation_code == "NC-RAIL-01"


@pytest.mark.parametrize("bad_timeout", [math.nan, math.inf, 0, -1, True])
def test_compile_sandboxed_rejects_invalid_timeout(bad_timeout: object) -> None:
    mutator = PolicyMutator()
    program = _baseline_watch_backoff()
    with pytest.raises(ValueError, match="timeout_s"):
        mutator.compile_sandboxed(program, timeout_s=bad_timeout)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_timeout", [math.nan, math.inf, 0, -1, True])
def test_compile_certified_scaffold_rejects_invalid_timeout(bad_timeout: object) -> None:
    mutator = PolicyMutator()
    program = _baseline_watch_backoff()
    with pytest.raises(ValueError, match="timeout_s"):
        mutator.compile_certified_scaffold(
            program.source_code,
            program.function_name,
            certificate=program.capability_certificate,
            timeout_s=bad_timeout,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("bad_timeout", [math.nan, math.inf, 0, -1, True])
def test_run_policy_in_subprocess_rejects_invalid_timeout(bad_timeout: object) -> None:
    program = _baseline_watch_backoff()
    with pytest.raises(ValueError, match="timeout_s"):
        run_policy_in_subprocess(
            program.source_code,
            program.function_name,
            [10.0, 0, 0],
            timeout_s=bad_timeout,  # type: ignore[arg-type]
            certificate=program.capability_certificate,
        )


@pytest.mark.parametrize(
    ("clip_min", "clip_max"),
    [
        (math.nan, 20.0),
        (math.inf, 20.0),
        (0.0, 20.0),
        (-1.0, 20.0),
        (0.05, math.nan),
        (0.05, math.inf),
        (0.05, 0.0),
        (0.05, -2.0),
        (5.0, 1.0),
    ],
)
def test_compute_single_dr_weight_rejects_invalid_clips(clip_min: float, clip_max: float) -> None:
    with pytest.raises(ValueError):
        _compute_single_dr_weight("a", "a", 0.5, clip_min=clip_min, clip_max=clip_max)


@pytest.mark.parametrize("bad_min_ess", [math.nan, math.inf, -math.inf, -0.1, -1])
def test_evaluate_policy_dr_ope_rejects_invalid_min_ess(bad_min_ess: float) -> None:
    program = _baseline_watch_backoff()
    with pytest.raises(ValueError, match="min_ess"):
        evaluate_policy_dr_ope(program, [], min_ess=bad_min_ess)


def test_default_baselines_returns_all_four_surfaces() -> None:
    baselines = PolicyMutator().default_baselines()
    assert set(baselines.keys()) == set(PolicySurface)
    assert len(baselines) == 4
    for surface, prog in baselines.items():
        assert isinstance(prog, PolicyProgram)
        assert prog.surface == surface
        assert prog.source_code
