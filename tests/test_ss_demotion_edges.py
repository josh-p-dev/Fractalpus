"""Fail-closed edge-case tests for demotion_compiler and demotion_verifier."""

from __future__ import annotations

import math

import pytest

from fractalpus.smartscripts.cerebellum_cells.compiler.demotion_compiler import (
    ActionSpaceDemotionCompiler,
)
from fractalpus.smartscripts.cerebellum_cells.compiler.demotion_rules import (
    DemotionMatch,
    DemotionRule,
)
from fractalpus.smartscripts.cerebellum_cells.compiler.demotion_verifier import (
    DemotionEquivalenceReceipt,
    DemotionEquivalenceVerifier,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    ActionTrajectory,
    TrajectoryStep,
)


def _make_step(
    step_index: int = 0,
    modality: str = "desktop",
    action: str = "click",
    params: dict | None = None,
    latency_ms: float | None = 1.0,
    tokens_used: int | None = 10,
) -> TrajectoryStep:
    return TrajectoryStep(
        step_index=step_index,
        modality=modality,
        action=action,
        params={} if params is None else params,
        latency_ms=latency_ms,
        tokens_used=tokens_used,
    )


def _make_trajectory(steps: list[TrajectoryStep]) -> ActionTrajectory:
    return ActionTrajectory(
        trajectory_id="traj-edge-01",
        workflow_name="edge_test",
        steps=steps,
    )


# ---------------------------------------------------------------------------
# demotion_compiler edge cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_latency",
    [float("nan"), float("inf"), float("-inf"), -0.001, -5.0],
)
def test_demote_trajectory_rejects_invalid_latency_ms(bad_latency: float) -> None:
    compiler = ActionSpaceDemotionCompiler(rules=[])
    traj = _make_trajectory([_make_step(latency_ms=bad_latency)])
    with pytest.raises(ValueError, match="latency_ms"):
        compiler.demote_trajectory(traj)


@pytest.mark.parametrize("bad_tokens", [True, False, -1, -100])
def test_demote_trajectory_rejects_bool_or_negative_tokens_used(bad_tokens: object) -> None:
    compiler = ActionSpaceDemotionCompiler(rules=[])
    traj = _make_trajectory([_make_step(tokens_used=bad_tokens)])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="tokens_used"):
        compiler.demote_trajectory(traj)


@pytest.mark.parametrize(
    "start_index,end_index",
    [
        (-1, 1),  # start_index < idx (0)
        (0, 0),  # end_index <= start_index
        (1, 1),  # end_index <= start_index
        (0, 5),  # end_index > len(steps) (2)
    ],
)
def test_demote_steps_rejects_invalid_match_bounds(start_index: int, end_index: int) -> None:
    def _bad_matcher(
        steps: list[TrajectoryStep],
        idx: int,
        blocked: list[dict],
    ) -> DemotionMatch | None:
        if idx == 0:
            return DemotionMatch(
                rule_name="bad_bounds_rule",
                start_index=start_index,
                end_index=end_index,
                original_steps_count=1,
                demoted_step=_make_step(step_index=0, modality="fs", action="fs_read"),
                target_modality="fs",
                target_action="fs_read",
                reason="invalid_bounds_test",
            )
        return None

    rule = DemotionRule(
        name="bad_bounds_rule",
        priority=1,
        target_modality="fs",
        description="Returns invalid match bounds",
        matcher=_bad_matcher,
    )
    compiler = ActionSpaceDemotionCompiler(rules=[rule])
    steps = [_make_step(0, action="click"), _make_step(1, action="type")]

    out_steps, report = compiler.demote_steps(steps)

    assert len(out_steps) == len(steps)
    assert report.demoted_steps_count == 0
    assert any(
        b.get("rule_name") == "bad_bounds_rule" and b.get("reason") == "invalid_match_bounds"
        for b in report.blocked_unsafe_demotions
    )


def test_demote_steps_rejects_tier_b_unsafe_step() -> None:
    def _would_demote(
        steps: list[TrajectoryStep],
        idx: int,
        blocked: list[dict],
    ) -> DemotionMatch | None:
        return DemotionMatch(
            rule_name="greedy_rule",
            start_index=idx,
            end_index=idx + 1,
            original_steps_count=1,
            demoted_step=_make_step(step_index=idx, modality="fs", action="fs_read"),
            target_modality="fs",
            target_action="fs_read",
            reason="tier_b_test",
        )

    rule = DemotionRule(
        name="greedy_rule",
        priority=1,
        target_modality="fs",
        description="Would demote any step",
        matcher=_would_demote,
    )
    compiler = ActionSpaceDemotionCompiler(rules=[rule])
    steps = [
        _make_step(0, modality="desktop", action="click", params={"label": "ok"}),
        _make_step(1, modality="desktop", action="type", params={"text": "Enter password and submit payment"}),
    ]

    out_steps, report = compiler.demote_steps(steps)

    assert report.demoted_steps_count == 0
    assert report.demoted_sequences_count == 0
    assert report.demotion_ratio == 0.0
    assert len(out_steps) == len(steps)
    assert [s.action for s in out_steps] == [s.action for s in steps]
    assert [s.modality for s in out_steps] == [s.modality for s in steps]
    assert report.blocked_unsafe_demotions
    assert any("pre_demotion_tier_b" in str(b.get("reason", "")) for b in report.blocked_unsafe_demotions)


# ---------------------------------------------------------------------------
# demotion_verifier edge cases
# ---------------------------------------------------------------------------


def test_receipt_from_dict_fails_closed_when_bool_fields_omitted() -> None:
    receipt = DemotionEquivalenceReceipt.from_dict({})
    assert receipt.equivalent is False
    assert receipt.postconditions_passed is False


@pytest.mark.parametrize("field_name", ["equivalent", "postconditions_passed"])
@pytest.mark.parametrize("bad_value", ["false", "true", 1, 0])
def test_receipt_from_dict_rejects_non_bool_fields(field_name: str, bad_value: object) -> None:
    payload = {"equivalent": True, "postconditions_passed": True}
    payload[field_name] = bad_value
    with pytest.raises(ValueError, match=field_name):
        DemotionEquivalenceReceipt.from_dict(payload)


@pytest.mark.parametrize(
    "bad_elapsed",
    [float("nan"), float("inf"), float("-inf"), -1.0, -0.0001],
)
def test_receipt_from_dict_rejects_invalid_elapsed_ms(bad_elapsed: float) -> None:
    assert not math.isfinite(bad_elapsed) or bad_elapsed < 0.0
    with pytest.raises(ValueError, match="elapsed_ms"):
        DemotionEquivalenceReceipt.from_dict(
            {"equivalent": False, "postconditions_passed": False, "elapsed_ms": bad_elapsed}
        )


@pytest.mark.parametrize(
    "gui_steps,demoted_steps",
    [
        ([], [_make_step(0, modality="fs", action="fs_list", params={"path": "."})]),
        ([_make_step(0, modality="desktop", action="click")], []),
        ([], []),
    ],
)
def test_verifier_fails_closed_on_empty_evidence(
    gui_steps: list[TrajectoryStep],
    demoted_steps: list[TrajectoryStep],
) -> None:
    verifier = DemotionEquivalenceVerifier()
    receipt = verifier.verify(gui_steps, demoted_steps)
    assert receipt.equivalent is False
    assert receipt.postconditions_passed is False
    assert "empty_evidence:missing_steps" in receipt.blocked_reasons


@pytest.mark.parametrize("bad_exit_code", [True, False])
def test_verifier_rejects_bool_exit_code_from_executor(bad_exit_code: bool) -> None:
    verifier = DemotionEquivalenceVerifier()
    step = _make_step(0, modality="fs", action="fs_list", params={"path": "."})

    def _bool_executor(_step: TrajectoryStep, _ws: object) -> dict:
        return {"exit_code": bad_exit_code, "ok": True}

    with pytest.raises(ValueError, match="exit_code"):
        verifier.verify(
            [step],
            [step],
            gui_executor=_bool_executor,
            demoted_executor=lambda _s, _w: {"exit_code": 0, "ok": True},
        )
