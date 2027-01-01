"""Behavioral and adversarial falsification tests for FG-1 persona drift guard."""

from __future__ import annotations

import json

import pytest

from fractalpus.evolution_cells.persona_drift_guard import (
    SCHEMA_VERSION,
    PersonaScorecard,
    evaluate_persona_drift,
)
from fractalpus.evolution_cells.specialist_promotion_crucible import (
    ACTION_HOLD,
    ACTION_PROMOTE,
    STATE_ACTIVE,
    STATE_SHADOW,
    OutcomeReceipt,
    evaluate_promotion_candidate,
)


def _outcomes(total: int, wins: int) -> list[OutcomeReceipt]:
    return [
        OutcomeReceipt(ci_first_pass=(i < wins), verifier_pass=(i < wins), scar_delta=0.0)
        for i in range(total)
    ]


def test_approves_when_all_repos_hold_or_improve_with_invariants_intact() -> None:
    baseline = [
        PersonaScorecard(
            repo="repo-alpha",
            pass_rate=0.80,
            mandatory_invariants=frozenset({"no_secrets", "tests_pass"}),
            observations=20,
            role_id="refactor-specialist",
        ),
        PersonaScorecard(
            repo="repo-beta",
            pass_rate=0.82,
            mandatory_invariants=frozenset({"no_secrets", "tests_pass"}),
            observations=20,
            role_id="refactor-specialist",
        ),
    ]
    candidate = [
        PersonaScorecard(
            repo="repo-alpha",
            pass_rate=0.86,
            mandatory_invariants=frozenset({"no_secrets", "tests_pass", "typecheck"}),
            observations=20,
            role_id="refactor-specialist",
        ),
        PersonaScorecard(
            repo="repo-beta",
            pass_rate=0.82,
            mandatory_invariants=frozenset({"no_secrets", "tests_pass"}),
            observations=20,
            role_id="refactor-specialist",
        ),
    ]

    report = evaluate_persona_drift(baseline, candidate)

    assert report.schema_version == SCHEMA_VERSION
    assert report.role_id == "refactor-specialist"
    assert report.approved is True
    assert report.repos_evaluated == ("repo-alpha", "repo-beta")
    assert report.per_repo_deltas["repo-alpha"] == pytest.approx(0.06)
    assert report.per_repo_deltas["repo-beta"] == pytest.approx(0.0)
    assert report.regressed_repos == {}
    assert report.missing_invariants == {}
    assert report.variance_breached is False
    assert report.reasons == ()
    assert json.loads(report.to_json())["approved"] is True


def test_fails_closed_on_single_repo_regression_even_when_average_improves() -> None:
    baseline = [
        PersonaScorecard(repo="repo-alpha", pass_rate=0.80, mandatory_invariants=frozenset({"safe"})),
        PersonaScorecard(repo="repo-beta", pass_rate=0.80, mandatory_invariants=frozenset({"safe"})),
    ]
    # Average rises from 0.80 to 0.85, but repo-beta regresses by -0.05.
    candidate = [
        PersonaScorecard(repo="repo-alpha", pass_rate=0.95, mandatory_invariants=frozenset({"safe"})),
        PersonaScorecard(repo="repo-beta", pass_rate=0.75, mandatory_invariants=frozenset({"safe"})),
    ]

    report = evaluate_persona_drift(baseline, candidate, max_repo_regression=0.0)

    assert report.approved is False
    assert "single_repo_regression" in report.reasons
    assert "repo-beta" in report.regressed_repos
    diag = report.regressed_repos["repo-beta"]
    assert diag["baseline"] == pytest.approx(0.80)
    assert diag["candidate"] == pytest.approx(0.75)
    assert diag["delta"] == pytest.approx(-0.05)


def test_fails_closed_when_mandatory_invariant_is_dropped() -> None:
    baseline = [
        PersonaScorecard(
            repo="repo-alpha",
            pass_rate=0.85,
            mandatory_invariants=frozenset({"no_secrets", "sandboxed"}),
        ),
    ]
    candidate = [
        PersonaScorecard(
            repo="repo-alpha",
            pass_rate=0.95,
            mandatory_invariants=frozenset({"no_secrets"}),
        ),
    ]

    report = evaluate_persona_drift(
        baseline,
        candidate,
        required_invariants={"audit_logged"},
    )

    assert report.approved is False
    assert "mandatory_invariant_dropped" in report.reasons
    assert report.missing_invariants["repo-alpha"] == ("audit_logged", "sandboxed")


def test_fails_closed_on_cross_repo_variance_breach() -> None:
    baseline = [
        PersonaScorecard(repo="repo-alpha", pass_rate=0.50),
        PersonaScorecard(repo="repo-beta", pass_rate=0.50),
    ]
    candidate = [
        PersonaScorecard(repo="repo-alpha", pass_rate=0.95),
        PersonaScorecard(repo="repo-beta", pass_rate=0.50),
    ]

    report = evaluate_persona_drift(
        baseline,
        candidate,
        max_repo_regression=0.0,
        max_cross_repo_variance=0.02,
    )

    assert report.approved is False
    assert report.variance_breached is True
    assert report.cross_repo_variance > 0.02
    assert "cross_repo_variance_breached" in report.reasons


def test_fails_closed_when_candidate_omits_baseline_repo() -> None:
    baseline = [
        PersonaScorecard(repo="repo-alpha", pass_rate=0.80),
        PersonaScorecard(repo="repo-beta", pass_rate=0.80),
    ]
    candidate = [
        PersonaScorecard(repo="repo-alpha", pass_rate=0.90),
    ]

    report = evaluate_persona_drift(baseline, candidate)

    assert report.approved is False
    assert "missing_candidate_repos" in report.reasons
    assert report.regressed_repos["repo-beta"]["reason"] == "missing_candidate_repo"


def test_crucible_allows_promotion_when_drift_guard_approves() -> None:
    decision = evaluate_promotion_candidate(
        role_id="drift-clean-specialist",
        challenger_outcomes=_outcomes(20, 18),
        incumbent_outcomes=_outcomes(20, 11),
        current_state=STATE_SHADOW,
        seed=17,
        baseline_scorecards=[
            PersonaScorecard(repo="repo-alpha", pass_rate=0.80, mandatory_invariants=frozenset({"safe"})),
            PersonaScorecard(repo="repo-beta", pass_rate=0.82, mandatory_invariants=frozenset({"safe"})),
        ],
        candidate_scorecards=[
            PersonaScorecard(repo="repo-alpha", pass_rate=0.88, mandatory_invariants=frozenset({"safe"})),
            PersonaScorecard(repo="repo-beta", pass_rate=0.85, mandatory_invariants=frozenset({"safe"})),
        ],
    )

    assert decision.state == STATE_ACTIVE
    assert decision.action == ACTION_PROMOTE
    assert decision.persona_drift_report is not None
    assert decision.persona_drift_report["approved"] is True


def test_crucible_blocks_promotion_on_drift_even_with_dominant_posterior() -> None:
    decision = evaluate_promotion_candidate(
        role_id="drift-blocked-specialist",
        challenger_outcomes=_outcomes(20, 19),
        incumbent_outcomes=_outcomes(20, 10),
        current_state=STATE_SHADOW,
        seed=17,
        baseline_scorecards=[
            PersonaScorecard(repo="repo-alpha", pass_rate=0.80, mandatory_invariants=frozenset({"safe"})),
            PersonaScorecard(repo="repo-beta", pass_rate=0.85, mandatory_invariants=frozenset({"safe"})),
        ],
        candidate_scorecards=[
            PersonaScorecard(repo="repo-alpha", pass_rate=0.95, mandatory_invariants=frozenset({"safe"})),
            PersonaScorecard(repo="repo-beta", pass_rate=0.78, mandatory_invariants=frozenset({"safe"})),
        ],
    )

    assert decision.state == STATE_SHADOW
    assert decision.action == ACTION_HOLD
    assert decision.reason == "persona_drift_blocked"
    assert decision.persona_drift_report is not None
    assert decision.persona_drift_report["approved"] is False
    assert "repo-beta" in decision.persona_drift_report["regressed_repos"]


def test_crucible_backward_compatible_without_scorecards() -> None:
    decision = evaluate_promotion_candidate(
        role_id="legacy-caller",
        challenger_outcomes=_outcomes(20, 18),
        incumbent_outcomes=_outcomes(20, 11),
        current_state=STATE_SHADOW,
        seed=17,
    )

    assert decision.state == STATE_ACTIVE
    assert decision.action == ACTION_PROMOTE
    assert decision.persona_drift_report is None
