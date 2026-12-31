"""Fail-closed edge-case tests for tot_evalue_coding_race and bon_mav verifier."""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from fractalpus.bon_mav.tot_evalue_coding_race import (
    BranchStepOutput,
    BranchStrategySpec,
    RaceConfig,
    SequentialEValueTracker,
    run_tot_evalue_coding_race,
)
from fractalpus.bon_mav.verifier import (
    AspectVerdict,
    BoNMAVVerifier,
    benchmark_diff_corpus,
    register_aspect,
    resolve_review_outcome,
    unregister_aspect,
    verify_diff,
)
from fractalpus.effective_work import PROVENANCE_SYNTHETIC

_SAMPLE_VALID_CODE = "def add(a: int, b: int) -> int:\n    return a + b\n"


def test_sequential_evalue_tracker_handles_non_finite_values_fail_closed() -> None:
    tracker = SequentialEValueTracker(prune_threshold=20.0, bet_fraction=0.5)

    tracker.update({"a": float("nan"), "b": float("inf"), "c": float("-inf")})
    e_ab = tracker.e_value("a", "b")
    e_ac = tracker.e_value("a", "c")
    assert math.isfinite(e_ab) and e_ab >= 0.0
    assert math.isfinite(e_ac) and e_ac >= 0.0

    # Inject a raw NaN into internal log state and verify should_prune fails closed.
    tracker._log_e[("a", "b")] = float("nan")
    should_prune, val = tracker.should_prune("a", "b")
    assert should_prune is False
    assert val == 0.0

    # Overflow remains non-NaN and triggers pruning cleanly.
    tracker._log_e[("a", "c")] = 800.0
    should_prune_inf, val_inf = tracker.should_prune("a", "c")
    assert should_prune_inf is True
    assert math.isinf(val_inf) and val_inf > 0.0


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"cost_usd": float("nan")},
        {"cost_usd": float("inf")},
        {"cost_usd": float("-inf")},
        {"cost_usd": -0.01},
        {"cost_usd": True},
        {"tokens_in": -1},
        {"tokens_in": True},
        {"tokens_out": -5},
        {"tokens_out": False},
        {"unit_pass_fraction": float("nan")},
        {"unit_pass_fraction": float("inf")},
        {"unit_pass_fraction": True},
        {"jev_s1_score": float("-inf")},
        {"jev_s1_score": False},
    ],
)
def test_branch_step_output_rejects_invalid_budget_and_score_fields(
    bad_kwargs: dict[str, object],
) -> None:
    kwargs: dict[str, object] = {
        "branch_id": "b1",
        "step_index": 1,
        "code": _SAMPLE_VALID_CODE,
    }
    kwargs.update(bad_kwargs)
    with pytest.raises(ValueError):
        BranchStepOutput(**kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"budget_scope_key": ""},
        {"budget_scope_key": "   "},
        {"prune_threshold": float("nan")},
        {"prune_threshold": float("inf")},
        {"prune_threshold": 1.0},
        {"bet_fraction": float("nan")},
        {"bet_fraction": 0.0},
        {"bet_fraction": 1.0},
        {"estimated_step_cost_usd": float("nan")},
        {"estimated_step_cost_usd": -1.0},
    ],
)
def test_race_config_rejects_invalid_budget_and_tracker_fields(
    bad_kwargs: dict[str, object],
) -> None:
    kwargs: dict[str, object] = {"provenance": PROVENANCE_SYNTHETIC}
    kwargs.update(bad_kwargs)
    with pytest.raises(ValueError):
        RaceConfig(**kwargs)  # type: ignore[arg-type]


def test_empty_candidate_pools_fail_closed() -> None:
    with pytest.raises(ValueError, match="branch_specs must be non-empty"):
        run_tot_evalue_coding_race(
            "empty race",
            branch_specs=[],
            config=RaceConfig(use_ruff=False, use_jev=False, provenance=PROVENANCE_SYNTHETIC),
            branch_runner=lambda spec, step, prior: BranchStepOutput(
                branch_id=spec.branch_id,
                step_index=step,
                code=_SAMPLE_VALID_CODE,
            ),
        )

    verifier = BoNMAVVerifier(use_jev=False, provenance=PROVENANCE_SYNTHETIC)
    selection = verifier.select_verified_winner([])
    assert selection.winner_id is None
    assert selection.winner_report is None
    assert selection.winner_score == 0.0
    assert selection.candidates == ()
    assert selection.rejected_ids == ()
    assert selection.vetoed_ids == ()

    with pytest.raises(ValueError, match="cases must be non-empty"):
        benchmark_diff_corpus([])


def test_race_verifier_rejects_malformed_verifier_outputs() -> None:
    specs = [
        BranchStrategySpec(
            branch_id="b-malformed",
            strategy_name="minimal_direct",
            system_prompt="Write clean code.",
            max_steps=1,
        )
    ]
    cfg = RaceConfig(
        max_steps=1,
        use_ruff=False,
        use_jev=False,
        provenance=PROVENANCE_SYNTHETIC,
    )

    def _runner(spec: BranchStrategySpec, step: int, prior: object) -> BranchStepOutput:
        return BranchStepOutput(
            branch_id=spec.branch_id,
            step_index=step,
            code=_SAMPLE_VALID_CODE,
            unit_pass_fraction=1.0,
        )

    class _MalformedVerifier:
        def __init__(self, payload: object) -> None:
            self._payload = payload

        def verify_candidate(self, *args: object, **kwargs: object) -> object:
            return self._payload

    for bad_payload in (
        None,
        "approved",
        SimpleNamespace(approved="false", hard_vetoed=False),
        {"approved": True},  # missing hard_vetoed -> fail closed
        {"approved": "yes", "hard_vetoed": False},
    ):
        res = run_tot_evalue_coding_race(
            "malformed verifier test",
            branch_specs=specs,
            config=cfg,
            branch_runner=_runner,
            verifier=_MalformedVerifier(bad_payload),
        )
        assert res.winner_branch_id is None
        assert res.winner_verification is not None
        assert res.winner_verification["verified"] is False
        assert "b-malformed" in res.winner_verification["rejected_branch_ids"]


def test_bon_mav_verifier_rejects_malformed_aspect_and_candidate_inputs() -> None:
    aspect_name = "_edge_test_malformed_aspect"
    try:
        register_aspect(aspect_name, lambda chunks, diff: None)  # type: ignore[arg-type,return-value]
        with pytest.raises(TypeError, match="malformed output"):
            verify_diff(
                "+x = 1\n",
                aspects=(aspect_name,),
                use_jev=False,
                provenance=PROVENANCE_SYNTHETIC,
            )

        register_aspect(
            aspect_name,
            lambda chunks, diff: AspectVerdict(
                aspect=aspect_name,
                passed=True,
                score=float("nan"),
                confidence=0.9,
                findings=(),
                tokens_used=1,
                cost_usd=0.0,
            ),
        )
        with pytest.raises(ValueError, match="non-finite"):
            verify_diff(
                "+x = 1\n",
                aspects=(aspect_name,),
                use_jev=False,
                provenance=PROVENANCE_SYNTHETIC,
            )
    finally:
        unregister_aspect(aspect_name)

    with pytest.raises(ValueError, match="best_of_n"):
        BoNMAVVerifier(best_of_n=True, provenance=PROVENANCE_SYNTHETIC)  # type: ignore[arg-type]

    verifier = BoNMAVVerifier(use_jev=False, provenance=PROVENANCE_SYNTHETIC)
    with pytest.raises(ValueError, match="candidate_id"):
        verifier.select_verified_winner([{"candidate_id": "   ", "code": _SAMPLE_VALID_CODE}])
    with pytest.raises(ValueError, match="score"):
        verifier.select_verified_winner(
            [{"candidate_id": "c1", "code": _SAMPLE_VALID_CODE, "score": float("nan")}]
        )

    from fractalpus.quorum_policy import QuorumBallot

    ballot = QuorumBallot(min_voters=1, require_diverse_models=False, quorum_ratio=0.5)
    ballot.cast_vote(voter_id="v1", model_family="test", choice="APPROVE", rationale="ok")
    quorum = ballot.tally()
    nan_verdict = AspectVerdict(
        aspect="test",
        passed=True,
        score=float("nan"),
        confidence=1.0,
        findings=(),
        tokens_used=1,
        cost_usd=0.0,
    )
    assert resolve_review_outcome([nan_verdict], quorum, ()) == "REJECTED"
