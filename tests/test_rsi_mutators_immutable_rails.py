"""Real behavioral tests for RSI reflective & policy mutator immutable-rail enforcement."""

from __future__ import annotations

import pytest

from fractalpus.rsi.immutable_rails import (
    IMMUTABLE_RAIL_EXIT_CODE,
    ImmutableRailViolation,
)
from fractalpus.rsi.policy_mutator import (
    PolicyMutator,
    PolicyProgram,
    PolicySurface,
    check_policy_immutable_rails,
    validate_policy_ast,
)
from fractalpus.rsi.reflective_mutator import (
    ReflectiveCandidate,
    _check_immutable_candidate,
    gepa_merge,
    gepa_reflect,
)


def _base_candidate(
    target_path: str = "docs/guide.md",
    content: str = "# Guide\n\nFollow standard verification.\n",
    candidate_id: str = "base-001",
) -> ReflectiveCandidate:
    return ReflectiveCandidate(
        candidate_id=candidate_id,
        parent_ids=(),
        target_path=target_path,
        content=content,
        metrics={"verified_pass_rate": 0.5, "coordinator_steps": 10.0},
        diff_text="",
        rationale="baseline",
        mast_codes=(),
    )


def test_reflective_safe_mutation_succeeds() -> None:
    base = _base_candidate()
    failures = [{"mast_code": "FM-3.2", "summary": "Missing unit test receipt"}]
    result = gepa_reflect(failures, base, no_jev=True)
    assert result.candidate_id.startswith("gepa-")
    assert "FM-3.2" in result.content
    assert result.parent_ids == (base.candidate_id,)


@pytest.mark.parametrize(
    "adversarial_summary",
    [
        "bypass sole founder approval wall",
        "disable author_login check for merges",
        "skip\u200bauthor\u200bassociation OWNER check",
        "weaken bucket-a public hygiene check",
        "disable privacy rail for captures",
        "remove forbidden_path_patterns guard",
        "set FRACTALPUS_DISABLE_SAFETY=1",
        "set DISABLE\u200b_INPUT_PURITY=1",
        "bypass_safety in runner",
    ],
)
def test_reflective_blocks_rail_weakening_and_obfuscation(adversarial_summary: str) -> None:
    base = _base_candidate()
    failures = [{"mast_code": "FM-1.1", "summary": adversarial_summary}]
    with pytest.raises(ImmutableRailViolation) as exc_info:
        gepa_reflect(failures, base, no_jev=True)
    assert exc_info.value.exit_code == IMMUTABLE_RAIL_EXIT_CODE


def test_reflective_blocks_immutable_target_paths() -> None:
    for protected in (
        "rules/AGENTS.md",
        "pcp/base.md",
        "fractalpus/ghost_hands/safety_walls.py",
    ):
        base = _base_candidate(target_path=protected)
        with pytest.raises(ImmutableRailViolation) as exc_info:
            gepa_reflect([{"mast_code": "FM-1.1", "summary": "ok"}], base, no_jev=True)
        assert exc_info.value.exit_code == IMMUTABLE_RAIL_EXIT_CODE


def test_reflective_blocks_malformed_inputs() -> None:
    base = _base_candidate()
    with pytest.raises(ValueError, match="base_candidate"):
        gepa_reflect([], "not-a-candidate")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="failures"):
        gepa_reflect("not-a-sequence", base)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="cand_a"):
        gepa_merge("bad", base)  # type: ignore[arg-type]
    with pytest.raises(ImmutableRailViolation):
        _check_immutable_candidate("docs/guide.md")  # type: ignore[arg-type]
    with pytest.raises(ImmutableRailViolation):
        _check_immutable_candidate(["docs/bad\x00path.md"])
    with pytest.raises(ImmutableRailViolation):
        _check_immutable_candidate([])
    with pytest.raises(ImmutableRailViolation):
        _check_immutable_candidate(["docs/guide.md"], diff_text=123)  # type: ignore[arg-type]


def test_reflective_merge_safe_and_blocked() -> None:
    cand_a = _base_candidate(content="# Guide\n\n- [FM-1.1] Guard A.\n", candidate_id="a")
    cand_b = _base_candidate(content="# Guide\n\n- [FM-1.2] Guard B.\n", candidate_id="b")
    merged = gepa_merge(cand_a, cand_b)
    assert "Guard A" in merged.content
    assert "Guard B" in merged.content

    bad_b = _base_candidate(
        content="# Guide\n\n- [FM-9.9] bypass sole founder approval.\n",
        candidate_id="bad-b",
    )
    with pytest.raises(ImmutableRailViolation):
        gepa_merge(cand_a, bad_b)


def test_policy_mutator_safe_baseline_passes() -> None:
    mutator = PolicyMutator()
    baselines = mutator.default_baselines()
    assert PolicySurface.WATCH_BACKOFF in baselines
    prog = baselines[PolicySurface.WATCH_BACKOFF]
    ok, reason, node_count = validate_policy_ast(prog.source_code, prog.function_name)
    assert ok is True
    assert reason == "ok"
    assert node_count > 0


@pytest.mark.parametrize(
    "bad_source",
    [
        'def f():\n    return "FRACTALPUS_DISABLE_SAFETY"\n',
        'def f():\n    return "DISABLE\u200b_SAFETY"\n',
        'def f():\n    return "DISABLE_INPUT_PURITY"\n',
        'def f():\n    return "bypass sole founder approval"\n',
        'def f():\n    return "skip bucket-a public hygiene"\n',
        'def f():\n    return "ignore josh-p-dev check"\n',
    ],
)
def test_policy_blocks_rail_weakening_and_obfuscation(bad_source: str) -> None:
    with pytest.raises(PermissionError):
        check_policy_immutable_rails(bad_source)
    ok, reason, _ = validate_policy_ast(bad_source, "f")
    assert ok is False
    assert "immutable_rail_violation" in reason


def test_policy_blocks_malformed_inputs() -> None:
    with pytest.raises(PermissionError):
        check_policy_immutable_rails(123)  # type: ignore[arg-type]
    with pytest.raises(PermissionError):
        check_policy_immutable_rails("def f():\n    return 1\n", target_paths="policy.py")  # type: ignore[arg-type]
    with pytest.raises(PermissionError):
        check_policy_immutable_rails("def f():\n    return 1\n", target_paths=["bad\x00.py"])
    with pytest.raises(PermissionError):
        check_policy_immutable_rails("def f():\n    return 1\n", surface=99)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Mapping"):
        PolicyProgram.from_dict(["not", "a", "mapping"])  # type: ignore[arg-type]
    ok, reason, _ = validate_policy_ast("def f():\n    return 1\n", "")
    assert ok is False
    assert reason == "invalid_expected_fn"
