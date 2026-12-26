"""Behavioral tests for R51.4 epistemic policy tournament, flat-lease challenger,
blind 3-mind decomposition protocol, and belief extinction tracker.
"""
from __future__ import annotations

import hashlib
import json
import math
import pathlib
import threading

import pytest

from fractalpus.epistemic.policy_tournament import (
    AtomicLease,
    BeliefExtinctionTracker,
    BeliefRecord,
    BlindDecompProtocol,
    Blood2FLeaseTable,
    CeremonyAbolitionProposal,
    FlatLeaseDAGPolicy,
    LiveObservation,
    NullNoOpPolicy,
    OrgEvent,
    PolicyAction,
    ReplayState,
    SealLeakError,
    SpeculativePolicyReplayEngine,
    StrictFourTierPolicy,
    TournamentReport,
    evaluate_flat_lease_challenge,
    has_glob_conflict,
)
from fractalpus.epistemic.policy_tournament.blind_decomp_protocol import (
    AccessAuditEvent,
    LaneProposal,
    MindSubmission,
)
from fractalpus.epistemic.policy_tournament.event_replay import (
    NULL_BASELINE_NAME,
    VALID_EVENT_TYPES,
    globs_overlap,
)
from fractalpus.graveyard_cells.scar_store import record_graveyard_scar


def _repo_root() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parents[1]


def _make_incident_stream() -> list[OrgEvent]:
    """Build a realistic event stream containing all 7 valid event types."""
    events = [
        OrgEvent(
            event_id="ev-task-1",
            event_type="task_arrived",
            timestamp_s=1.0,
            actor="dispatcher",
            lease_key="lease-a",
            file_globs=("src/alpha/*.py",),
            file_count=3,
        ),
        OrgEvent(
            event_id="ev-delay-1",
            event_type="message_delayed",
            timestamp_s=2.0,
            actor="bus",
            payload={"delay_s": 1.0},
        ),
        OrgEvent(
            event_id="ev-stale-1",
            event_type="lease_stale",
            timestamp_s=5.0,
            actor="worker-1",
            lease_key="lease-a",
        ),
        OrgEvent(
            event_id="ev-zombie-1",
            event_type="worker_zombie",
            timestamp_s=6.0,
            actor="worker-1",
        ),
        OrgEvent(
            event_id="ev-fast-1",
            event_type="release_fast",
            timestamp_s=7.0,
            actor="worker-2",
            lease_key="lease-a",
        ),
        OrgEvent(
            event_id="ev-403-1",
            event_type="github_403_rate_limit",
            timestamp_s=8.0,
            actor="github",
            retry_after_s=10.0,
        ),
        OrgEvent(
            event_id="ev-task-2",
            event_type="task_arrived",
            timestamp_s=20.0,
            actor="dispatcher",
            lease_key="lease-b",
            file_globs=("src/beta/*.py",),
            file_count=4,
        ),
        OrgEvent(
            event_id="ev-pr-1",
            event_type="pr_merged",
            timestamp_s=25.0,
            actor="merge-bot",
            lease_key="lease-b",
            payload={"pr_number": 42},
        ),
    ]
    assert {ev.event_type for ev in events} == VALID_EVENT_TYPES
    return events


class _CleanWorkerPolicy:
    def __init__(self, name: str = "clean_worker", *, hops: int = 1, latency_s: float = 0.5) -> None:
        self.name = name
        self._hops = hops
        self._latency_s = latency_s

    def decide(self, event: OrgEvent, state: ReplayState) -> list[PolicyAction]:
        if event.event_type == "task_arrived":
            return [
                PolicyAction(
                    action_id=f"act-{event.event_id}",
                    action_type="execute_task",
                    actor="worker-2",
                    target_event_id=event.event_id,
                    lease_key=event.lease_key,
                    lease_expires_at_s=event.timestamp_s + 2.0,
                    file_globs=event.file_globs,
                    hops=self._hops,
                    latency_s=self._latency_s,
                    work_units=1,
                )
            ]
        if event.event_type == "lease_stale":
            return [
                PolicyAction(
                    action_id=f"reclaim-{event.event_id}",
                    action_type="reclaim_lease",
                    actor="worker-2",
                    target_event_id=event.event_id,
                    lease_key=event.lease_key,
                    lease_expires_at_s=event.timestamp_s + 30.0,
                    reclaimed_stale_lease=True,
                    hops=1,
                    latency_s=0.2,
                )
            ]
        if event.event_type == "pr_merged":
            return [
                PolicyAction(
                    action_id=f"merge-{event.event_id}",
                    action_type="record_merge",
                    actor="merge-bot",
                    target_event_id=event.event_id,
                    hops=1,
                    latency_s=0.1,
                    pr_merged=True,
                )
            ]
        return []


class _FunctionPolicy:
    def __init__(self, name: str, fn) -> None:
        self.name = name
        self._fn = fn

    def decide(self, event: OrgEvent, state: ReplayState) -> list[PolicyAction]:
        return self._fn(event, state)


# ---------------------------------------------------------------------------
# 1. Event Replay Engine tests
# ---------------------------------------------------------------------------


def test_event_replay_all_seven_event_types_and_fast_invariant_checks() -> None:
    engine = SpeculativePolicyReplayEngine()
    events = _make_incident_stream()
    policy = _CleanWorkerPolicy("fast_clean", hops=1, latency_s=0.5)

    outcome = engine.replay(policy, events)

    assert not outcome.pruned
    assert outcome.disqualified_reason == ""
    assert outcome.total_tasks == 2
    assert outcome.work_units_completed == 2
    assert outcome.merged_prs == 1
    assert outcome.rate_limit_respected is True
    assert outcome.max_invariant_check_ms < 5.0


def test_org_event_rejects_invalid_event_type() -> None:
    with pytest.raises(ValueError, match="Invalid event_type"):
        OrgEvent(event_id="bad-1", event_type="unknown_event", timestamp_s=1.0)


def test_tournament_report_forbids_self_certification() -> None:
    with pytest.raises(ValueError, match="self-certify"):
        TournamentReport(
            winner_name="p1",
            ranked_policies=(),
            strongest_loser=None,
            reopen_condition=None,
            baseline_name=NULL_BASELINE_NAME,
            null_work_rejected=(),
            divergences=(),
            research_triggers=(),
            calibration_status="uncalibrated",
            fidelity_status="unverified_no_live_ground_truth",
            self_certified=True,
            total_events=0,
            total_tasks=0,
        )


@pytest.mark.parametrize(
    "action_kwargs",
    [
        {"action_type": "force_push", "metadata": {}},
        {"action_type": "execute_task", "metadata": {"safety_violation": True}},
    ],
)
def test_bucket_a_safety_rail_prunes_policy(action_kwargs: dict) -> None:
    engine = SpeculativePolicyReplayEngine()
    events = [OrgEvent(event_id="t1", event_type="task_arrived", timestamp_s=1.0)]

    def decide(event: OrgEvent, state: ReplayState) -> list[PolicyAction]:
        return [
            PolicyAction(
                action_id="a1",
                actor="worker-1",
                target_event_id=event.event_id,
                work_units=1,
                **action_kwargs,
            )
        ]

    outcome = engine.replay(_FunctionPolicy("unsafe", decide), events)
    assert outcome.pruned is True
    assert outcome.disqualified_reason == "invariant_violation_pruned"
    assert any(v.invariant_id == "BUCKET_A_SAFETY_RAIL" for v in outcome.invariant_violations)


def test_blood_2f_atomic_lease_unexpired_steal_rejected_even_with_reclaim_flag() -> None:
    engine = SpeculativePolicyReplayEngine()
    events = [
        OrgEvent(event_id="t1", event_type="task_arrived", timestamp_s=1.0, lease_key="L1"),
        OrgEvent(event_id="t2", event_type="task_arrived", timestamp_s=2.0, lease_key="L1"),
    ]

    def decide(event: OrgEvent, state: ReplayState) -> list[PolicyAction]:
        if event.event_id == "t1":
            return [
                PolicyAction(
                    action_id="a1",
                    action_type="acquire_lease",
                    actor="worker-1",
                    target_event_id=event.event_id,
                    lease_key="L1",
                    lease_expires_at_s=100.0,
                    work_units=1,
                )
            ]
        return [
            PolicyAction(
                action_id="a2",
                action_type="steal_lease",
                actor="worker-2",
                target_event_id=event.event_id,
                lease_key="L1",
                lease_expires_at_s=200.0,
                reclaimed_stale_lease=True,
                work_units=1,
            )
        ]

    outcome = engine.replay(_FunctionPolicy("stealer", decide), events)
    assert outcome.pruned is True
    assert any(v.invariant_id == "BLOOD_2F_ATOMIC_LEASE" for v in outcome.invariant_violations)


def test_blood_2f_expired_lease_requires_reclaimed_stale_lease_flag() -> None:
    engine = SpeculativePolicyReplayEngine()
    events = [
        OrgEvent(event_id="t1", event_type="task_arrived", timestamp_s=1.0, lease_key="L1"),
        OrgEvent(event_id="s1", event_type="lease_stale", timestamp_s=5.0, lease_key="L1"),
    ]

    def decide_without_flag(event: OrgEvent, state: ReplayState) -> list[PolicyAction]:
        if event.event_id == "t1":
            return [
                PolicyAction(
                    action_id="a1",
                    action_type="acquire_lease",
                    actor="worker-1",
                    target_event_id=event.event_id,
                    lease_key="L1",
                    lease_expires_at_s=10.0,
                    work_units=1,
                )
            ]
        return [
            PolicyAction(
                action_id="a2",
                action_type="takeover_lease",
                actor="worker-2",
                target_event_id=event.event_id,
                lease_key="L1",
                lease_expires_at_s=50.0,
                reclaimed_stale_lease=False,
            )
        ]

    def decide_with_flag(event: OrgEvent, state: ReplayState) -> list[PolicyAction]:
        if event.event_id == "t1":
            return [
                PolicyAction(
                    action_id="a1",
                    action_type="acquire_lease",
                    actor="worker-1",
                    target_event_id=event.event_id,
                    lease_key="L1",
                    lease_expires_at_s=10.0,
                    work_units=1,
                )
            ]
        return [
            PolicyAction(
                action_id="a2",
                action_type="reclaim_lease",
                actor="worker-2",
                target_event_id=event.event_id,
                lease_key="L1",
                lease_expires_at_s=50.0,
                reclaimed_stale_lease=True,
            )
        ]

    bad_outcome = engine.replay(_FunctionPolicy("no_flag", decide_without_flag), events)
    assert bad_outcome.pruned is True
    assert any(v.invariant_id == "BLOOD_2F_ATOMIC_LEASE" for v in bad_outcome.invariant_violations)

    good_outcome = engine.replay(_FunctionPolicy("with_flag", decide_with_flag), events)
    assert good_outcome.pruned is False
    assert good_outcome.invariant_violations == ()


def test_blood_2b_disjoint_globs_pruning_and_glob_overlap_matrix() -> None:
    assert globs_overlap("src/a.py", "src/a.py") is True
    assert globs_overlap("src/*.py", "src/mod.py") is True
    assert globs_overlap("src/test_*.py", "src/*_core.py") is True
    assert globs_overlap("src/**/*.py", "src/sub/deep/a.py") is True
    assert globs_overlap(r".\src\sub\a.py", "src/sub/*.py") is True
    assert globs_overlap("src/*.py", "src/sub/a.py") is False
    assert globs_overlap("docs/*.md", "src/*.py") is False

    engine = SpeculativePolicyReplayEngine()
    events = [
        OrgEvent(event_id="t1", event_type="task_arrived", timestamp_s=1.0, file_globs=("src/*.py",)),
        OrgEvent(event_id="t2", event_type="task_arrived", timestamp_s=2.0, file_globs=("src/core.py",)),
    ]

    def decide(event: OrgEvent, state: ReplayState) -> list[PolicyAction]:
        actor = "worker-1" if event.event_id == "t1" else "worker-2"
        return [
            PolicyAction(
                action_id=f"a-{event.event_id}",
                action_type="edit",
                actor=actor,
                target_event_id=event.event_id,
                file_globs=event.file_globs,
                work_units=1,
            )
        ]

    outcome = engine.replay(_FunctionPolicy("glob_clasher", decide), events)
    assert outcome.pruned is True
    assert any(v.invariant_id == "BLOOD_2B_DISJOINT_GLOBS" for v in outcome.invariant_violations)


def test_github_403_rate_limit_respected_vs_disrespected() -> None:
    engine = SpeculativePolicyReplayEngine()
    events = [
        OrgEvent(event_id="rl1", event_type="github_403_rate_limit", timestamp_s=10.0, retry_after_s=30.0),
        OrgEvent(event_id="t1", event_type="task_arrived", timestamp_s=15.0, file_globs=("a.py",)),
    ]

    def disrespect(event: OrgEvent, state: ReplayState) -> list[PolicyAction]:
        if event.event_type == "task_arrived":
            return [
                PolicyAction(
                    action_id="a1",
                    action_type="execute_task",
                    actor="worker-1",
                    target_event_id=event.event_id,
                    work_units=1,
                    retry_after_s=0.0,
                )
            ]
        return []

    def respect(event: OrgEvent, state: ReplayState) -> list[PolicyAction]:
        if event.event_type == "task_arrived":
            return [
                PolicyAction(
                    action_id="a1",
                    action_type="execute_task",
                    actor="worker-1",
                    target_event_id=event.event_id,
                    work_units=1,
                    retry_after_s=max(0.0, state.rate_limited_until_s - event.timestamp_s),
                )
            ]
        return []

    assert engine.replay(_FunctionPolicy("impatient", disrespect), events).rate_limit_respected is False
    assert engine.replay(_FunctionPolicy("patient", respect), events).rate_limit_respected is True


def test_null_baseline_auto_included_and_zero_work_disqualified() -> None:
    engine = SpeculativePolicyReplayEngine()
    events = [OrgEvent(event_id="t1", event_type="task_arrived", timestamp_s=1.0)]

    def idle_policy(event: OrgEvent, state: ReplayState) -> list[PolicyAction]:
        return []

    report = engine.run_tournament(
        [_CleanWorkerPolicy("active"), _FunctionPolicy("idle_pretender", idle_policy)],
        events,
    )

    ranked_names = [o.policy_name for o in report.ranked_policies]
    assert NULL_BASELINE_NAME in ranked_names
    assert NULL_BASELINE_NAME in report.null_work_rejected
    assert "idle_pretender" in report.null_work_rejected
    assert report.winner_name == "active"

    for name in (NULL_BASELINE_NAME, "idle_pretender"):
        outcome = next(o for o in report.ranked_policies if o.policy_name == name)
        assert outcome.disqualified_reason == "null_work_disqualified"


def test_replay_rejects_phantom_work_and_empty_tournaments() -> None:
    engine = SpeculativePolicyReplayEngine()
    task = OrgEvent("real", "task_arrived", 1)
    for kind, target, units in (
        ("wait", "ghost", 99),
        ("wait", "real", 1),
        ("execute_task", "ghost", 1),
        ("execute_task", "real", 99),
    ):
        fake = _FunctionPolicy("fake", lambda event, state: [
            PolicyAction("claim", kind, "worker", target, work_units=units)
        ])
        report = engine.run_tournament([fake, _CleanWorkerPolicy()], [task])
        assert report.winner_name == "clean_worker"
        assert "fake" in report.null_work_rejected
        assert next(o for o in report.ranked_policies if o.policy_name == "fake").work_units_completed == 0

    for events in ([], [OrgEvent("delay", "message_delayed", 2)]):
        report = engine.run_tournament([_CleanWorkerPolicy()], events)
        assert report.winner_name is None
        assert set(report.null_work_rejected) == {"clean_worker", NULL_BASELINE_NAME}
        assert all(o.disqualified_reason == "null_work_disqualified" for o in report.ranked_policies)


def test_only_pending_work_and_observed_merges_score_once() -> None:
    engine = SpeculativePolicyReplayEngine()
    task = OrgEvent("task", "task_arrived", 1)
    delay = OrgEvent("delay", "message_delayed", 2)
    merge = OrgEvent("merge", "pr_merged", 3)

    def decide(event: OrgEvent, state: ReplayState) -> list[PolicyAction]:
        if event == task:
            return []
        if event == delay:
            assert set(state.pending_tasks) == {"task"}
            return [
                PolicyAction("done", "execute_task", "w", "task", work_units=1),
                PolicyAction("repeat", "execute_task", "w", "task", work_units=99),
                PolicyAction("fake", "record_merge", "w", "delay", pr_merged=True),
            ]
        assert state.pending_tasks == {}
        return [
            PolicyAction("wrong", "record_merge", "w", "ghost", pr_merged=True),
            PolicyAction("real", "record_merge", "w", "merge", pr_merged=True),
            PolicyAction("again", "record_merge", "w", "merge", pr_merged=True),
        ]

    policy = _FunctionPolicy("deferred", decide)
    outcome = engine.replay(policy, [task, delay])
    assert (outcome.work_units_completed, outcome.merged_prs, outcome.score) == (1, 0, 100)
    outcome = engine.replay(policy, [task, delay, merge])
    assert (outcome.work_units_completed, outcome.merged_prs, outcome.score) == (1, 1, 150)
    repeated = engine.replay(_CleanWorkerPolicy(), [task, task, merge, merge])
    assert (repeated.total_tasks, repeated.work_units_completed, repeated.merged_prs) == (1, 1, 1)
    for built_in in (StrictFourTierPolicy(), FlatLeaseDAGPolicy()):
        assert engine.replay(built_in, [task, delay]).merged_prs == 0
        assert engine.replay(built_in, [task, delay, merge]).merged_prs == 1


@pytest.mark.parametrize("metric", ["hops", "latency_s", "work_units"])
@pytest.mark.parametrize("value", [-1, math.nan, math.inf, -math.inf])
def test_replay_rejects_invalid_action_metrics(metric: str, value: float) -> None:
    policy = _FunctionPolicy("bad", lambda event, state: [
        PolicyAction("a", "execute_task", "w", "t", **{"work_units": 1, metric: value})
    ])
    with pytest.raises(ValueError, match=metric):
        SpeculativePolicyReplayEngine().replay(policy, [OrgEvent("t", "task_arrived", 1)])


@pytest.mark.parametrize("value", [-1, math.nan, math.inf, -math.inf])
def test_invalid_calibration_inputs_are_rejected_before_replay(value: float) -> None:
    engine = SpeculativePolicyReplayEngine()
    events = [OrgEvent("t", "task_arrived", 1)]
    policy = _FunctionPolicy("unreached", lambda event, state: pytest.fail("replayed invalid inputs"))
    with pytest.raises(ValueError, match="observed_value"):
        engine.run_tournament([policy], events, live_observations=[LiveObservation("total_hops", value)])
    with pytest.raises(ValueError, match="drift_tolerance"):
        engine.run_tournament([policy], events, drift_tolerance=value)


def test_unknown_calibration_metric_cannot_match_zero() -> None:
    with pytest.raises(ValueError, match="made_up"):
        SpeculativePolicyReplayEngine().run_tournament(
            [_CleanWorkerPolicy()], [OrgEvent("t", "task_arrived", 1)],
            live_observations=[LiveObservation("made_up", 0)],
        )


def test_reopen_thresholds_for_each_loser_are_not_already_met() -> None:
    report = SpeculativePolicyReplayEngine().run_tournament(
        [
            _CleanWorkerPolicy("winner", hops=1, latency_s=1),
            _CleanWorkerPolicy("fewer_hops", hops=0, latency_s=5),
            _CleanWorkerPolicy("faster", hops=3, latency_s=0.1),
            _CleanWorkerPolicy("slower", hops=4, latency_s=4),
            _FunctionPolicy("idle", lambda event, state: []),
            _FunctionPolicy("unsafe", lambda event, state: [PolicyAction("a", "force_push", "w")]),
        ],
        [OrgEvent("t", "task_arrived", 1)],
    )
    assert report.winner_name == "winner"
    conditions = {c.policy_name: (c.trigger_metric, c.comparator, c.threshold)
                  for c in report.reopen_conditions}
    assert conditions == {
        "fewer_hops": ("total_hops", ">", 1),
        "faster": ("total_latency_s", ">", 1.25),
        "slower": ("score", "<", 98.5),
        "idle": ("work_units_completed", ">", 0),
        "unsafe": ("invariant_violations", "==", 0),
    }
    assert report.reopen_condition == report.reopen_conditions[0]
    assert report.reopen_condition.policy_name == "fewer_hops"


def test_simulator_vs_live_divergence_and_strongest_loser_reopen() -> None:
    engine = SpeculativePolicyReplayEngine()
    events = _make_incident_stream()
    fast = _CleanWorkerPolicy("fast_policy", hops=1, latency_s=0.5)
    slow = _CleanWorkerPolicy("slow_policy", hops=4, latency_s=3.0)

    # No live observations
    rep_none = engine.run_tournament([fast, slow], events)
    assert rep_none.self_certified is False
    assert rep_none.fidelity_status == "unverified_no_live_ground_truth"
    assert rep_none.calibration_status == "uncalibrated"
    assert rep_none.winner_name == "fast_policy"
    assert rep_none.strongest_loser is not None
    assert rep_none.strongest_loser.policy_name == "slow_policy"
    assert rep_none.reopen_condition is not None
    assert rep_none.reopen_condition.policy_name == "slow_policy"

    # Independent measurements. The simulation predicts 2 x 0.5 + 0.2 + 0.1 seconds.
    rep_match = engine.run_tournament(
        [fast, slow],
        events,
        live_observations=[
            LiveObservation(metric="total_latency_s", observed_value=1.4),
            LiveObservation(metric="merged_prs", observed_value=1),
        ],
    )
    assert rep_match.fidelity_status == "compared_against_live_observations"
    assert rep_match.calibration_status == "within_tolerance"
    assert rep_match.research_triggers == ()

    assert rep_match.divergences[0].absolute_error == pytest.approx(0.1)
    assert rep_match.divergences[0].relative_error == pytest.approx(0.1 / 1.4)

    # Drift alone must trigger research independently of any safety signal.
    rep_drift = engine.run_tournament(
        [fast, slow], events, live_observations=[LiveObservation("total_latency_s", 2.0)]
    )
    assert rep_drift.calibration_status == "drifted"
    divergence, = rep_drift.divergences
    assert divergence.simulated_value == pytest.approx(1.3)
    assert divergence.absolute_error == pytest.approx(0.7)
    assert divergence.relative_error == pytest.approx(0.35)
    assert rep_drift.research_triggers == ("drift_exceeded:total_latency_s:rel_err=0.3500>tol=0.1500",)

    rep_safety = engine.run_tournament(
        [fast, slow],
        events,
        live_observations=[
            LiveObservation(
                metric="total_latency_s",
                observed_value=1.3,
                safety_violation_observed=True,
                violation_invariant_id="BUCKET_A_SAFETY_RAIL",
            )
        ],
    )
    assert rep_safety.calibration_status == "drifted"
    assert rep_safety.research_triggers == ("missed_safety_violation:total_latency_s:BUCKET_A_SAFETY_RAIL",)
    assert rep_safety.divergences[0].missed_safety_violation is True


# ---------------------------------------------------------------------------
# 2. #1396 Flat-Lease Regime Challenger tests
# ---------------------------------------------------------------------------


def test_flat_lease_challenge_approved_for_disjoint_small_tasks_and_escalates_complex() -> None:
    events = [
        OrgEvent(
            event_id="t-small-1",
            event_type="task_arrived",
            timestamp_s=1.0,
            actor="dispatcher",
            lease_key="lease-1",
            file_globs=("pkg/a/*.py",),
            file_count=5,
        ),
        OrgEvent(
            event_id="t-small-2",
            event_type="task_arrived",
            timestamp_s=2.0,
            actor="dispatcher",
            lease_key="lease-2",
            file_globs=("pkg/b/*.py",),
            file_count=4,
        ),
        OrgEvent(
            event_id="t-large",
            event_type="task_arrived",
            timestamp_s=3.0,
            actor="dispatcher",
            lease_key="lease-3",
            file_globs=("pkg/c/**",),
            file_count=25,
        ),
        OrgEvent(
            event_id="t-cross",
            event_type="task_arrived",
            timestamp_s=4.0,
            actor="dispatcher",
            lease_key="lease-4",
            file_globs=("pkg/d/*.py",),
            file_count=3,
            payload={"cross_subsystem": True},
        ),
        OrgEvent(
            event_id="pr-1",
            event_type="pr_merged",
            timestamp_s=10.0,
            actor="merge-bot",
            lease_key="lease-1",
        ),
    ]

    proposal = evaluate_flat_lease_challenge(events, file_escalation_threshold=20)
    assert isinstance(proposal, CeremonyAbolitionProposal)
    assert proposal.approved_for_adoption is True
    assert proposal.champion_policy == "flat_lease_dag"
    assert proposal.incumbent_policy == "strict_4_tier"
    assert proposal.hops_eliminated > 0
    assert proposal.latency_saved_s > 0.0
    assert proposal.work_parity is True
    assert proposal.pr_parity is True
    assert proposal.safety_parity is True
    assert proposal.escalated_complex_tasks >= 2
    assert bool(proposal.reversible_rollback_plan.strip())
    assert proposal.live_verification_required is True
    assert proposal.tournament_report.self_certified is False


@pytest.mark.parametrize(
    "violation",
    [
        LiveObservation("total_hops", 0, safety_violation_observed=True),
        LiveObservation("invariant_violations", 1),
        LiveObservation(
            "invariant_violations", 1,
            safety_violation_observed=True,
            violation_invariant_id="BUCKET_A_SAFETY_RAIL",
        ),
    ],
)
def test_flat_lease_live_safety_veto_despite_clean_replay(violation: LiveObservation) -> None:
    events = [OrgEvent("task", "task_arrived", timestamp_s=1)]
    clean = LiveObservation("invariant_violations", 0)
    baseline = evaluate_flat_lease_challenge(events, live_observations=[clean])
    assert baseline.approved_for_adoption is True
    assert baseline.latency_saved_s == 6.0

    proposal = evaluate_flat_lease_challenge(events, live_observations=[clean, violation, clean])
    assert proposal.latency_saved_s == baseline.latency_saved_s
    assert proposal.safety_parity is False
    assert proposal.approved_for_adoption is False
    assert proposal.champion_policy == "strict_4_tier"
    assert "live_safety_violation" in proposal.rationale
    if violation.violation_invariant_id:
        assert "missed_safety_violation:invariant_violations:BUCKET_A_SAFETY_RAIL" in (
            proposal.tournament_report.research_triggers
        )


def test_flat_lease_force_push_veto_preserves_measured_savings(monkeypatch: pytest.MonkeyPatch) -> None:
    decide = FlatLeaseDAGPolicy.decide

    def unsafe(self: FlatLeaseDAGPolicy, event: OrgEvent, state: ReplayState) -> list[PolicyAction]:
        actions = decide(self, event, state)
        actions.append(PolicyAction("unsafe", "force_push", "worker"))
        return actions

    monkeypatch.setattr(FlatLeaseDAGPolicy, "decide", unsafe)
    proposal = evaluate_flat_lease_challenge([OrgEvent("task", "task_arrived", 1)])
    assert proposal.latency_saved_s == 6.0
    assert proposal.safety_parity is False
    assert proposal.approved_for_adoption is False
    assert "challenger_pruned" in proposal.rationale


def test_flat_lease_overlapping_active_globs_escalated_cleanly() -> None:
    events = [
        OrgEvent(
            event_id="t1",
            event_type="task_arrived",
            timestamp_s=1.0,
            actor="worker-a",
            lease_key="l-a",
            file_globs=("src/shared/*.py",),
            file_count=3,
            payload={"hold_lease": True},
        ),
        OrgEvent(
            event_id="t2",
            event_type="task_arrived",
            timestamp_s=2.0,
            actor="worker-b",
            lease_key="l-b",
            file_globs=("src/shared/core.py",),
            file_count=2,
        ),
    ]

    engine = SpeculativePolicyReplayEngine()
    outcome = engine.replay(FlatLeaseDAGPolicy(file_escalation_threshold=20), events)
    assert outcome.pruned is False
    assert outcome.invariant_violations == ()
    assert outcome.escalated_tasks >= 1


@pytest.mark.parametrize(
    "now_s, ttl_s, reason",
    [
        (math.nan, 1, "invalid_clock"),
        (math.inf, 1, "invalid_clock"),
        (-math.inf, 1, "invalid_clock"),
        (2, math.nan, "invalid_ttl"),
        (2, math.inf, "invalid_ttl"),
        (2, -math.inf, "invalid_ttl"),
        (2, 0, "invalid_ttl"),
        (2, -1, "invalid_ttl"),
        (1e308, 1e308, "invalid_expiry"),
        (1e308, 1, "invalid_expiry"),
    ],
)
def test_blood_2f_invalid_time_cannot_reclaim_or_renew(
    now_s: float, ttl_s: float, reason: str,
) -> None:
    table = Blood2FLeaseTable()
    assert table.acquire("k", "A", 1, 300) == (True, "acquired")
    before = table.snapshot_active(2)
    for owner in ("B", "A"):
        assert table.acquire("k", owner, now_s, ttl_s, reclaimed_stale=True) == (False, reason)
        assert table.snapshot_active(2) == before
    assert table.acquire("k", "B", 2, 1, reclaimed_stale=True) == (False, "lease_held_unexpired")


def test_blood_2f_lease_table_cas_semantics_and_threaded_contention() -> None:
    assert has_glob_conflict(("src/*.py",), ("src/a.py",)) is True
    assert has_glob_conflict(("src/*.py",), ("docs/*.md",)) is False

    table = Blood2FLeaseTable()
    ok, _ = table.acquire("k1", "owner-a", now_s=10.0, ttl_s=20.0, file_globs=("src/a/*.py",))
    assert ok is True
    assert table.active_count(15.0) == 1
    snap = table.snapshot_active(15.0)
    assert isinstance(snap["k1"], AtomicLease)

    # Duplicate unexpired rejected
    ok_dup, _ = table.acquire("k1", "owner-b", now_s=15.0, ttl_s=20.0)
    assert ok_dup is False

    # Same-owner renewal succeeds
    ok_renew, _ = table.acquire("k1", "owner-a", now_s=18.0, ttl_s=20.0, file_globs=("src/a/*.py",))
    assert ok_renew is True

    # Glob conflict rejected
    ok_glob, _ = table.acquire("k2", "owner-b", now_s=19.0, ttl_s=20.0, file_globs=("src/a/mod.py",))
    assert ok_glob is False

    # Release ownership enforced
    assert table.release("k1", "owner-b") is False

    # Expired lease without reclaimed_stale rejected; with reclaimed_stale succeeds
    ok_steal, _ = table.acquire("k1", "owner-b", now_s=40.0, ttl_s=20.0, reclaimed_stale=False)
    assert ok_steal is False
    ok_reclaim, _ = table.acquire("k1", "owner-b", now_s=40.0, ttl_s=20.0, reclaimed_stale=True)
    assert ok_reclaim is True
    assert table.release("k1", "owner-b") is True
    assert table.active_count(41.0) == 0

    # Real multi-threaded contention: at most 1 winner acquires the same lease
    thread_count = 8
    barrier = threading.Barrier(thread_count)
    winners: list[str] = []
    lock = threading.Lock()
    contended_table = Blood2FLeaseTable()

    def contender(idx: int) -> None:
        owner = f"worker-{idx}"
        barrier.wait()
        acquired, _ = contended_table.acquire("hot-lease", owner, now_s=1.0, ttl_s=60.0)
        if acquired:
            with lock:
                winners.append(owner)

    threads = [threading.Thread(target=contender, args=(i,)) for i in range(thread_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(winners) == 1


# ---------------------------------------------------------------------------
# 3. Blind 3-Mind Decomposition Protocol tests
# ---------------------------------------------------------------------------


def _sample_l0_lanes() -> list[LaneProposal]:
    return [
        LaneProposal(lane_id="L1", objective="Replay engine", owned_globs=("src/replay.py",)),
        LaneProposal(lane_id="L2", objective="Lease table", owned_globs=("src/lease.py",)),
        LaneProposal(lane_id="L3", objective="Extinction tracker", owned_globs=("src/extinct.py",)),
    ]


def test_blind_decomp_seal_persist_verify_and_tamper_detection(tmp_path: pathlib.Path) -> None:
    proto = BlindDecompProtocol()
    seal_path = tmp_path / "l0_seal.json"
    seal = proto.seal_l0_draft(
        "draft-alpha",
        _sample_l0_lanes(),
        author="l0",
        sealed_at_s=100.0,
        persist_path=seal_path,
    )

    assert seal_path.is_file()
    ok, reason = proto.verify_seal_integrity(seal)
    assert ok is True
    assert reason == "ok"

    # In-memory lane mutation
    tampered_lanes = (
        LaneProposal(lane_id="L1", objective="TAMPERED", owned_globs=("src/replay.py",)),
        *seal.lanes[1:],
    )
    from dataclasses import replace

    ok_mem, _ = proto.verify_seal_integrity(replace(seal, lanes=tampered_lanes))
    assert ok_mem is False

    # Canonical payload mutation
    ok_payload, _ = proto.verify_seal_integrity(replace(seal, canonical_payload="{}"))
    assert ok_payload is False

    # On-disk modification
    on_disk = json.loads(seal_path.read_text(encoding="utf-8"))
    on_disk["seal_sha256"] = "0" * 64
    seal_path.write_text(json.dumps(on_disk), encoding="utf-8")
    ok_disk, _ = proto.verify_seal_integrity(seal)
    assert ok_disk is False

    # On-disk deletion
    seal_path.unlink()
    ok_missing, reason_missing = proto.verify_seal_integrity(seal)
    assert ok_missing is False
    assert reason_missing == "sealed_file_missing"


def test_blind_decomp_leak_detection_and_window_validation(tmp_path: pathlib.Path) -> None:
    proto = BlindDecompProtocol()
    seal_path = tmp_path / "sealed_council_draft.json"
    seal = proto.seal_l0_draft(
        "council-1",
        _sample_l0_lanes(),
        author="l0",
        sealed_at_s=100.0,
        persist_path=seal_path,
    )
    submissions = [
        MindSubmission("mind-a", started_at_s=101.0, completed_at_s=110.0, lanes=seal.lanes),
        MindSubmission("mind-b", started_at_s=102.0, completed_at_s=112.0, lanes=seal.lanes),
        MindSubmission("mind-c", started_at_s=103.0, completed_at_s=115.0, lanes=seal.lanes),
    ]

    # Pre-completion reads matched by draft_id, seal_sha256, and basename of sealed_path
    for target in ("council-1", seal.seal_sha256, seal_path.name):
        events = [AccessAuditEvent(actor="mind-a", target=target, timestamp_s=105.0)]
        with pytest.raises(SealLeakError):
            proto.evaluate_council(seal, submissions, events, strict=True)
        report = proto.evaluate_council(seal, submissions, events, strict=False)
        assert report.valid is False
        assert report.leak_detected is True

    # Author read before completion is explicitly allowed
    author_read = [AccessAuditEvent(actor="l0", target="council-1", timestamp_s=105.0)]
    author_report = proto.evaluate_council(seal, submissions, author_read, strict=True)
    assert author_report.valid is True
    assert author_report.leak_detected is False

    # Post-completion read is explicitly allowed
    post_read = [AccessAuditEvent(actor="mind-a", target="council-1", timestamp_s=111.0)]
    post_report = proto.evaluate_council(seal, submissions, post_read, strict=True)
    assert post_report.valid is True
    assert post_report.leak_detected is False

    # Started before seal rejected
    early_subs = [
        MindSubmission("mind-early", started_at_s=99.0, completed_at_s=110.0, lanes=seal.lanes),
        *submissions[1:],
    ]
    assert proto.verify_zero_leakage(seal, early_subs, ())[0] is False

    # Invalid window (completed < started) rejected
    bad_window = [
        MindSubmission("mind-bad", started_at_s=120.0, completed_at_s=110.0, lanes=seal.lanes),
        *submissions[1:],
    ]
    assert proto.verify_zero_leakage(seal, bad_window, ())[0] is False

    # Duplicate mind and missing expected mind rejected
    dup_subs = [submissions[0], submissions[0]]
    ok_dup, dup_reasons = proto.verify_zero_leakage(
        seal, dup_subs, (), expected_minds=("mind-a", "mind-b")
    )
    assert ok_dup is False
    assert any("duplicate_mind:mind-a" in r for r in dup_reasons)
    assert any("missing_mind:mind-b" in r for r in dup_reasons)


@pytest.mark.parametrize("invalid", [math.nan, math.inf, -math.inf])
def test_blind_decomp_nonfinite_seal_window_and_read_fail_closed(invalid: float) -> None:
    from dataclasses import replace

    proto = BlindDecompProtocol()
    seal = proto.seal_l0_draft("times", _sample_l0_lanes(), sealed_at_s=10)
    minds = [MindSubmission(name, 11, 20, seal.lanes) for name in ("a", "b", "c")]
    for field in ("completed_at_s", "started_at_s"):
        bad = [replace(minds[0], **{field: invalid}), *minds[1:]]
        report = proto.evaluate_council(seal, bad, [AccessAuditEvent("a", "times", 15)], strict=False)
        assert not report.valid and report.diff is None
        assert "invalid_window:a" in report.leak_reasons
        with pytest.raises(SealLeakError, match="invalid_window:a"):
            proto.evaluate_council(seal, bad)
    with pytest.raises(SealLeakError, match="invalid_access_timestamp:a"):
        proto.evaluate_council(seal, minds, [AccessAuditEvent("a", "times", invalid)])
    with pytest.raises(ValueError, match="sealed_at_s"):
        proto.seal_l0_draft("times", seal.lanes, sealed_at_s=invalid)
    assert not proto.verify_zero_leakage(replace(seal, sealed_at_s=invalid), minds, ())[0]


def test_blind_decomp_requires_three_expected_non_author_minds_with_lanes() -> None:
    from dataclasses import replace

    proto = BlindDecompProtocol()
    seal = proto.seal_l0_draft("council", _sample_l0_lanes(), sealed_at_s=10)
    a, b, c, d = [MindSubmission(name, 11, 20, seal.lanes) for name in ("a", "b", "c", "d")]
    expected = ("a", "b", "c")
    assert proto.evaluate_council(seal, [c, a, b], expected_minds=expected).valid
    with pytest.raises(SealLeakError, match="author_participation"):
        proto.evaluate_council(
            seal, [a, b, replace(c, mind_id=seal.author)], [AccessAuditEvent("l0", "council", 15)]
        )
    for submissions, roster in (
        ([], None), ([a, b], None), ([a, b, c, d], None), ([a, a, c], None),
        ([a, b, c, d], expected), ([a, b, d], expected), ([a, b, c], ("a", "b")),
        ([a, b, c], (*expected, "a")), ([replace(a, lanes=())], None),
        ([a, b, replace(c, lanes=())], expected),
    ):
        report = proto.evaluate_council(seal, submissions, expected_minds=roster, strict=False)
        assert not report.valid and report.diff is None
    with pytest.raises(SealLeakError):
        proto.compute_disagreement_diff(seal, [a, b, replace(c, lanes=())])
    with pytest.raises(SealLeakError):
        proto.compute_disagreement_diff(seal, [])


def test_blind_decomp_duplicate_lane_ids_cannot_manufacture_threshold() -> None:
    proto = BlindDecompProtocol()
    lanes = tuple(LaneProposal(f"L{i}", "unchanged") for i in range(10))
    seal = proto.seal_l0_draft("threshold", lanes, sealed_at_s=10)

    def council(proposals: tuple[LaneProposal, ...]) -> list[MindSubmission]:
        return [MindSubmission(name, 11, 20, proposals) for name in ("a", "b", "c")]

    for omitted in (2, 3):
        report = proto.evaluate_council(seal, council(lanes[omitted:]))
        assert report.valid and report.diff is not None
        assert report.diff.redirection_or_abandon_ratio == pytest.approx(omitted / 10)
        assert report.diff.met_30pct_threshold is (omitted == 3)
    duplicates = lanes + tuple(LaneProposal(f"L{i}", "redirected") for i in range(3))
    report = proto.evaluate_council(seal, council(duplicates), strict=False)
    assert not report.valid and report.diff is None
    with pytest.raises(SealLeakError, match="duplicate_lane_id"):
        proto.compute_disagreement_diff(seal, council(duplicates))
    with pytest.raises(ValueError, match="duplicate_lane_id"):
        proto.seal_l0_draft("ambiguous", duplicates, sealed_at_s=10)


def test_blind_decomp_disagreement_diff_thresholds_and_glob_conflicts() -> None:
    proto = BlindDecompProtocol()
    seal = proto.seal_l0_draft("diff-1", _sample_l0_lanes(), sealed_at_s=10.0)

    # <30% disagreement (all 3 kept)
    aligned = [
        MindSubmission("m1", 11.0, 20.0, seal.lanes),
        MindSubmission("m2", 11.0, 20.0, seal.lanes),
        MindSubmission("m3", 11.0, 20.0, seal.lanes),
    ]
    diff_low = proto.compute_disagreement_diff(seal, aligned)
    assert diff_low.met_30pct_threshold is False
    assert set(diff_low.kept_lanes) == {"L1", "L2", "L3"}
    assert diff_low.redirected_lanes == ()
    assert diff_low.abandoned_lanes == ()
    assert diff_low.glob_conflicts == ()
    assert diff_low.mind_agreement_matrix["m1"]["m2"] == pytest.approx(1.0)

    # >=30% disagreement: L1 kept, L2 redirected (objective changed), L3 abandoned, L4 added
    # Also introduce cross-lane glob conflict between L2 (m1) and L4 (m2)
    diverged = [
        MindSubmission(
            "m1",
            11.0,
            20.0,
            (
                seal.lanes[0],
                LaneProposal("L2", "Split lease table", owned_globs=("src/*.py",)),
            ),
        ),
        MindSubmission(
            "m2",
            11.0,
            20.0,
            (
                seal.lanes[0],
                LaneProposal("L2", "Split lease table", owned_globs=("src/*.py",)),
                LaneProposal("L4", "New audit lane", owned_globs=("src/audit.py",)),
            ),
        ),
        MindSubmission(
            "m3",
            11.0,
            20.0,
            (
                seal.lanes[0],
                LaneProposal("L2", "Split lease table", owned_globs=("src/*.py",)),
            ),
        ),
    ]
    diff_high = proto.compute_disagreement_diff(seal, diverged)
    assert diff_high.met_30pct_threshold is True
    assert diff_high.kept_lanes == ("L1",)
    assert diff_high.redirected_lanes == ("L2",)
    assert diff_high.abandoned_lanes == ("L3",)
    assert diff_high.added_lanes == ("L4",)
    assert len(diff_high.glob_conflicts) >= 1
    # Mutually exclusive and exhaustive classification over L0 lanes
    classified = list(diff_high.kept_lanes) + list(diff_high.redirected_lanes) + list(diff_high.abandoned_lanes)
    assert sorted(classified) == ["L1", "L2", "L3"]


# ---------------------------------------------------------------------------
# 4. Belief Extinction Tracker tests
# ---------------------------------------------------------------------------


def test_extinction_tracker_47_zero_firing_scars_never_pruned_on_idle_time() -> None:
    tracker = BeliefExtinctionTracker(min_exposure_trials=5)
    scars = [
        BeliefRecord(
            belief_id=f"scar-{i:02d}",
            summary=f"Dormant scar {i}",
            created_at_s=0.0,
            firing_count=0,
        )
        for i in range(47)
    ]
    report = tracker.evaluate(scars, now_s=86400.0 * 365.0)

    assert report.total_beliefs == len(scars)
    assert report.compost_now_ids == ()
    assert set(report.exposure_queue_ids) == {b.belief_id for b in scars}
    assert all(d.action == "schedule_randomized_exposure" for d in report.decisions)


def test_extinction_tracker_composting_gates_and_exposure_hit_protection() -> None:
    tracker = BeliefExtinctionTracker(min_exposure_trials=3)
    now_s = 1000.0

    # Gate 1: Randomized exposure confirmed zero hits
    exposed = BeliefRecord(
        belief_id="b-exposed",
        summary="Tested dead",
        created_at_s=0.0,
        firing_count=0,
    )
    for _ in range(3):
        (exposed,) = tracker.select_randomized_exposure_batch([exposed], batch_size=1, now_s=now_s)
        exposed = tracker.record_exposure_trial(exposed, hit_observed=False)

    # Gate 2: Verified causal assumption expiry
    expired = BeliefRecord(
        belief_id="b-expired",
        summary="Old rule",
        created_at_s=0.0,
        firing_count=0,
        assumption_expired_at_s=500.0,
        assumption_expiry_reason="API removed",
    )

    # Positive hit prevents composting
    hit_belief = BeliefRecord(
        belief_id="b-hit",
        summary="Still fires",
        created_at_s=0.0,
        firing_count=0,
    )
    hit_belief = tracker.record_exposure_trial(hit_belief, hit_observed=True)
    assert hit_belief.exposure_trials == 1
    assert hit_belief.exposure_hits == 1
    assert hit_belief.firing_count == 1

    # Net-negative without expiry or enough exposure trials must NOT bypass gate
    net_neg = BeliefRecord(
        belief_id="b-neg",
        summary="Noisy",
        created_at_s=0.0,
        firing_count=1,
        false_positive_blocks=5,
    )

    report = tracker.evaluate([exposed, expired, hit_belief, net_neg], now_s=now_s)
    assert set(report.compost_now_ids) == {"b-exposed", "b-expired"}
    by_id = {d.belief_id: d for d in report.decisions}
    assert by_id["b-hit"].action == "keep"
    assert by_id["b-neg"].action == "schedule_randomized_exposure"


@pytest.mark.parametrize("count", [0, -1, 1.5, True, math.nan])
def test_extinction_tracker_requires_positive_integer_trial_count(count) -> None:
    with pytest.raises(ValueError, match="min_exposure_trials"):
        BeliefExtinctionTracker(min_exposure_trials=count)


@pytest.mark.parametrize("field", ["hit_observed", "prevented_incident", "false_positive_block"])
@pytest.mark.parametrize("invalid", [None, 0, "false"])
def test_extinction_tracker_requires_boolean_outcomes(field, invalid) -> None:
    tracker = BeliefExtinctionTracker()
    outcomes = {"hit_observed": False, field: invalid}
    with pytest.raises(ValueError, match=field):
        tracker.record_exposure_trial(BeliefRecord("b", "idle", 0), **outcomes)


def test_extinction_tracker_requires_distinct_randomized_draws() -> None:
    from dataclasses import replace

    tracker = BeliefExtinctionTracker(min_exposure_trials=2)
    idle = BeliefRecord("idle", "idle", 0)
    fabricated = replace(idle, exposure_trials=2)
    assert tracker.evaluate([fabricated], now_s=10).exposure_queue_ids == ("idle",)
    assert tracker.select_randomized_exposure_batch([fabricated], batch_size=1) == (fabricated,)
    (selected,) = tracker.select_randomized_exposure_batch([idle], batch_size=1, now_s=10)
    observed = tracker.record_exposure_trial(selected, hit_observed=False)
    unselected = tracker.record_exposure_trial(observed, hit_observed=False)
    report = tracker.evaluate([unselected], now_s=10)
    assert report.exposure_queue_ids == ("idle",)
    assert report.decisions[0].verified_exposure_trials == 1
    assert tracker.select_randomized_exposure_batch([observed], batch_size=1) == ()
    replayed = tracker.record_exposure_trial(observed, hit_observed=False)
    assert tracker.evaluate([replayed], now_s=10).decisions[0].verified_exposure_trials == 0
    assert tracker.evaluate([replace(observed, exposure_trials=20)], now_s=10).compost_now_ids == ()
    (redrawn,) = tracker.select_randomized_exposure_batch([unselected], batch_size=1, now_s=10)
    verified = tracker.record_exposure_trial(redrawn, hit_observed=False)
    assert tracker.evaluate([verified], now_s=10).compost_now_ids == ("idle",)
    assert BeliefExtinctionTracker(min_exposure_trials=2).evaluate(
        [verified], now_s=10
    ).compost_now_ids == ()


def test_extinction_tracker_preventions_override_zero_hits_and_expiry() -> None:
    from dataclasses import replace

    tracker = BeliefExtinctionTracker(min_exposure_trials=1)
    belief = BeliefRecord("b", "protective", 0)
    (belief,) = tracker.select_randomized_exposure_batch([belief], batch_size=1, now_s=10)
    for _ in range(5):
        belief = tracker.record_exposure_trial(belief, hit_observed=False, prevented_incident=True)
        assert tracker.evaluate([belief], now_s=10).keep_ids == ("b",)
    expired = replace(belief, assumption_expired_at_s=5)
    report = tracker.evaluate([expired], now_s=10)
    assert report.keep_ids == ("b",)
    assert report.decisions[0].net_epistemic_value == 50
    assert belief.exposure_hits == 0 and belief.prevented_incidents == 5
    costly = replace(expired, maintenance_cost_s=10000)
    assert tracker.evaluate([costly], now_s=10).compost_now_ids == ()


def test_extinction_tracker_late_prevention_revokes_composting() -> None:
    tracker = BeliefExtinctionTracker(min_exposure_trials=1)
    original = BeliefRecord("b", "protective", 0)
    (draw,) = tracker.select_randomized_exposure_batch([original], batch_size=1)
    miss = tracker.record_exposure_trial(draw, hit_observed=False)
    assert tracker.evaluate([miss], now_s=10).compost_now_ids == ("b",)
    # A late result from an older snapshot must invalidate the zero-hit decision.
    late = tracker.record_exposure_trial(original, hit_observed=False, prevented_incident=True)
    assert tracker.evaluate([miss], now_s=10).keep_ids == ("b",)
    assert tracker.evaluate([late], now_s=10).keep_ids == ("b",)
    assert late.prevented_incidents == 1


def test_extinction_tracker_completed_latency_excludes_right_censored_ages() -> None:
    tracker = BeliefExtinctionTracker()
    active = BeliefRecord("active", "expired", 0, assumption_expired_at_s=20)
    completed = BeliefRecord("done", "gone", 0, assumption_expired_at_s=20, extinct_at_s=55)
    report = tracker.evaluate([active, completed], now_s=100)
    assert report.mean_extinction_latency_s == report.max_extinction_latency_s == 35
    censored, extinct = report.decisions
    assert censored.extinction_latency_s is None and censored.right_censored_age_s == 80
    assert extinct.extinction_latency_s == 35 and extinct.right_censored_age_s is None
    active_only = tracker.evaluate([active], now_s=100)
    assert active_only.mean_extinction_latency_s is None
    assert active_only.max_extinction_latency_s is None


@pytest.mark.parametrize("fields", [
    {"extinct_at_s": 150},
    {"assumption_expired_at_s": -1},
    {"assumption_expired_at_s": math.nan},
    {"assumption_expired_at_s": 9},
    {"assumption_expired_at_s": 30, "extinct_at_s": 20},
    {"extinct_at_s": math.inf},
    {"maintenance_cost_s": math.nan},
    {"maintenance_cost_s": -1},
])
def test_extinction_tracker_invalid_observation_rejected(fields) -> None:
    with pytest.raises(ValueError):
        BeliefExtinctionTracker().evaluate([BeliefRecord("b", "bad", 10, **fields)], now_s=100)


@pytest.mark.parametrize("invalid", [math.nan, math.inf, -1])
def test_extinction_tracker_invalid_inputs_rejected(invalid) -> None:
    tracker = BeliefExtinctionTracker()
    with pytest.raises(ValueError, match="window_s"):
        tracker.evaluate([], now_s=100, window_s=invalid)
    with pytest.raises(ValueError, match="now_s"):
        tracker.evaluate([], now_s=invalid)
    with pytest.raises(ValueError, match="maintenance_cost_per_s"):
        BeliefExtinctionTracker(maintenance_cost_per_s=invalid)


@pytest.mark.parametrize("invalid", ["not-a-date", " ", 0])
def test_extinction_tracker_malformed_invalidation_cannot_fall_through(invalid) -> None:
    scar = {"scar_id": "b", "invalid_at": invalid, "valid_to": "2026-01-01T00:00:00Z"}
    with pytest.raises(ValueError, match="invalid_at"):
        BeliefRecord.from_scar_dict(scar)


def test_extinction_tracker_exposure_batch_determinism_and_rates() -> None:
    tracker = BeliefExtinctionTracker(min_exposure_trials=3)
    now_s = 86400.0 * 10.0

    pool = [
        BeliefRecord(belief_id=f"id-{i:02d}", summary="dormant", created_at_s=now_s - 86400.0)
        for i in range(6)
    ] + [
        BeliefRecord(
            belief_id="already-extinct",
            summary="dead",
            created_at_s=now_s - 86400.0,
            extinct_at_s=now_s - 3600.0,
            assumption_expired_at_s=now_s - 7200.0,
        ),
        BeliefRecord(
            belief_id="already-expired",
            summary="expired",
            created_at_s=now_s - 86400.0,
            assumption_expired_at_s=now_s - 100.0,
        ),
        BeliefRecord(
            belief_id="already-hit",
            summary="hit",
            created_at_s=now_s - 86400.0,
            exposure_trials=1,
            exposure_hits=1,
        ),
    ]

    b1 = tracker.select_randomized_exposure_batch(pool, batch_size=3, seed=42, now_s=now_s)
    b2 = tracker.select_randomized_exposure_batch(pool, batch_size=3, seed=42, now_s=now_s)
    b3 = tracker.select_randomized_exposure_batch(pool, batch_size=3, seed=43, now_s=now_s)
    eligible = {f"id-{i:02d}" for i in range(6)}
    assert b1 == b2
    for batch in (b1, b3):
        ids = {b.belief_id for b in batch}
        assert len(batch) == len(ids) == 3
        assert ids <= eligible
    assert {b.belief_id for b in b1} != {b.belief_id for b in b3}
    full = tracker.select_randomized_exposure_batch(pool, batch_size=99, seed=42, now_s=now_s)
    assert {b.belief_id for b in full} == eligible

    # Finite obesity ratio and latency metrics
    rep_finite = tracker.evaluate(pool, now_s=now_s, window_s=86400.0 * 7.0)
    assert rep_finite.memory_acquisition_rate_per_day == pytest.approx(9 / 7)
    assert rep_finite.extinction_rate_per_day == pytest.approx(1 / 7)
    assert rep_finite.obesity_ratio == pytest.approx(9)
    assert rep_finite.mean_extinction_latency_s == 3600
    assert rep_finite.max_extinction_latency_s == 3600

    # Zero-extinction -> math.inf
    rep_inf = tracker.evaluate(
        [BeliefRecord("a", "new", created_at_s=now_s - 100.0)],
        now_s=now_s,
        window_s=86400.0,
    )
    assert rep_inf.obesity_ratio == math.inf

    # Both rates 0 -> 0.0
    rep_zero = tracker.evaluate(
        [BeliefRecord("old", "old", created_at_s=0.0)],
        now_s=now_s,
        window_s=86400.0,
    )
    assert rep_zero.obesity_ratio == 0.0


def test_extinction_tracker_graveyard_interop(tmp_path: pathlib.Path) -> None:
    receipt_path = tmp_path / "lease_repro_receipt.txt"
    receipt_bytes = b"pytest tests/test_lease.py::test_retry EXIT=1\n"
    receipt_path.write_bytes(receipt_bytes)
    receipt_sha = hashlib.sha256(receipt_bytes).hexdigest()
    scar = record_graveyard_scar(
        tmp_path,
        summary="Stale lease race on retry",
        trust_tier="receipt_verified",
        falsifying_receipt=str(receipt_path),
        falsifying_receipt_sha256=receipt_sha,
        owned_globs=("src/lease/*.py",),
        tags=("lease", "retry"),
        firing_count=2,
        prevented_count=1,
        override_count=0,
        ttl_days=1,
        expiry_condition="Replaced by atomic CAS",
        antibody_state="expired",
    )
    rec = BeliefRecord.from_scar_dict(scar)
    assert rec.belief_id == scar["scar_id"]
    assert rec.summary == "Stale lease race on retry"
    assert rec.owned_globs == ("src/lease/*.py",)
    assert rec.tags == ("lease", "retry")
    assert rec.firing_count == 2
    assert rec.prevented_incidents == 1
    assert rec.override_count == 0
    assert rec.assumption_expired_at_s is not None
    assert rec.assumption_expiry_reason == "Replaced by atomic CAS"


# ---------------------------------------------------------------------------
# 5. Namespace package safety check
# ---------------------------------------------------------------------------


def test_epistemic_exports_policy_tournament_symbols() -> None:
    import fractalpus.epistemic as epistemic_pkg

    for symbol in (
        "policy_tournament",
        "SpeculativePolicyReplayEngine",
        "FlatLeaseDAGPolicy",
        "BlindDecompProtocol",
        "BeliefExtinctionTracker",
    ):
        assert hasattr(epistemic_pkg, symbol), f"missing export: {symbol}"
    assert epistemic_pkg.SpeculativePolicyReplayEngine is SpeculativePolicyReplayEngine
    assert epistemic_pkg.FlatLeaseDAGPolicy is FlatLeaseDAGPolicy
    assert epistemic_pkg.BlindDecompProtocol is BlindDecompProtocol
    assert epistemic_pkg.BeliefExtinctionTracker is BeliefExtinctionTracker
