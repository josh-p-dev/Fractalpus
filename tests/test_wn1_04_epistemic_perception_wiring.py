"""Behavioral wiring tests for all 14 non-exempt fractalpus.epistemic organs.

Covers DecisionContractV1 / DecisionEffectV1 ledger emission, paired
invoked + effective semantics (matching execution_id, provenance,
decision_effect_state == "EFFECTIVE", operational_credit == 1.0,
decision_contract schema sanity), invoked-only paths
(operational_credit == 0.0), Zero-Spoon capability context budget,
<5ms arrival tablet timing, zero canary-secret leakage in ledger JSONL,
and fail-open resilience when the public ledger emitter raises.
"""

from __future__ import annotations

import base64
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from statistics import median
import sys
import time
from types import SimpleNamespace
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus.epistemic.arrival_tablets import (  # noqa: E402
    run_arrival_tablets,
    serialize_compiled_tablet,
)
from fractalpus.epistemic.capability_radar import (  # noqa: E402
    ActiveLaneContext,
    CapabilityBroadcastCard,
    CapabilityRadar,
)
from fractalpus.epistemic.gen_crucible import (  # noqa: E402
    GEN0_FULL_COMMIT,
    GEN0_VERSION,
    ArmId,
    ArmTrialResult,
    BlindedSpecimen,
    CanaryLeakError,
    CandidateGenome,
    CostAccounting,
    FiveArmCrucibleRunner,
    GenerationSnapshot,
    JudgeDisqualifiedError,
    JudgeQualifier,
    JudgeVerdict,
    LostCivCrucible,
    LostCivMetrics,
    MechanismPreregistration,
    NicheArchive,
    ReferenceStrictJudge,
    Step8AblationEvaluator,
    Step8Observations,
    WorldType,
    plant_canaries,
    prepare_successor_environment,
    scan_for_canary_leaks,
)
from fractalpus.epistemic.null_work_probe import (  # noqa: E402
    probe_custom_runtime,
    run_null_work_probe,
)
from fractalpus.epistemic.p3_trial_harness import (  # noqa: E402
    ARMS,
    P3TrialHarness,
    TrialOpportunity,
    run_null_work_falsification_probe,
)
from fractalpus.epistemic.policy_tournament import (  # noqa: E402
    BeliefExtinctionTracker,
    BeliefRecord,
    BlindDecompProtocol,
    LiveObservation,
    OrgEvent,
    PolicyAction,
    ReplayState,
    SealLeakError,
    SpeculativePolicyReplayEngine,
    evaluate_flat_lease_challenge,
)
from fractalpus.epistemic.policy_tournament.blind_decomp_protocol import (  # noqa: E402
    AccessAuditEvent,
    LaneProposal,
    MindSubmission,
)
from fractalpus.epistemic.reopen_triggers import (  # noqa: E402
    CapabilityEvidence,
    CrossLanguageDefect,
    ReopenCondition,
    ReopenTrigger,
    ReopenTriggerRegistry,
    evaluate_effectiveness_gate,
)
from fractalpus.octopus_ledger import emitter as ledger_emitter  # noqa: E402
from fractalpus.octopus_ledger.emitter import read_ledger_events  # noqa: E402

# ---------------------------------------------------------------------------
# Organ IDs (14 non-exempt epistemic organs)
# ---------------------------------------------------------------------------

ORGAN_ARRIVAL_TABLETS = "fractalpus.epistemic.arrival_tablets"
ORGAN_CAPABILITY_RADAR = "fractalpus.epistemic.capability_radar"
ORGAN_NULL_WORK_PROBE = "fractalpus.epistemic.null_work_probe"
ORGAN_P3_HARNESS = "fractalpus.epistemic.p3_trial_harness"
ORGAN_REOPEN_TRIGGERS = "fractalpus.epistemic.reopen_triggers"

ORGAN_FIVE_ARM = "fractalpus.epistemic.gen_crucible.five_arm_runner"
ORGAN_JUDGE_QUALIFIER = "fractalpus.epistemic.gen_crucible.judge_qualifier"
ORGAN_LOST_CIV = "fractalpus.epistemic.gen_crucible.lost_civ_canary"
ORGAN_NICHE_ARCHIVE = "fractalpus.epistemic.gen_crucible.niche_archive"
ORGAN_STEP8 = "fractalpus.epistemic.gen_crucible.step8_ablation"

ORGAN_BLIND_DECOMP = "fractalpus.epistemic.policy_tournament.blind_decomp_protocol"
ORGAN_EVENT_REPLAY = "fractalpus.epistemic.policy_tournament.event_replay"
ORGAN_EXTINCTION = "fractalpus.epistemic.policy_tournament.extinction_tracker"
ORGAN_FLAT_LEASE = "fractalpus.epistemic.policy_tournament.flat_lease_challenger"


# ---------------------------------------------------------------------------
# Shared fixtures & ledger assertion helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def ops_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    ops = tmp_path / "ops"
    ops.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops))
    return ops


def _events_for(
    ops_dir: Path,
    organ_id: str,
    action: str | None = None,
) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    for ev in read_ledger_events(ops_dir=ops_dir):
        if ev.get("organ_id") != organ_id:
            continue
        if action is None:
            matched.append(ev)
            continue
        detail = ev.get("detail")
        if isinstance(detail, dict) and detail.get("action") == action:
            matched.append(ev)
    return matched


def _assert_decision_contract_sanity(detail: dict[str, Any], organ_id: str, action: str) -> None:
    contract = detail.get("decision_contract")
    if contract is None:
        return
    assert isinstance(contract, dict), (
        f"decision_contract must be dict for {organ_id}:{action}, got {type(contract)}"
    )
    assert contract.get("schema_version") or contract.get("decision_id") or contract, (
        f"decision_contract must be non-empty for {organ_id}:{action}"
    )


def _assert_paired_effective(
    events: list[dict[str, Any]],
    *,
    organ_id: str,
    action: str,
    expected_provenance: str = "live_execution",
) -> None:
    invoked = [e for e in events if e.get("event_type") == "invoked"]
    effective = [e for e in events if e.get("event_type") == "effective"]
    assert invoked, f"expected invoked event for {organ_id}:{action}, got {events}"
    assert effective, f"expected effective event for {organ_id}:{action}, got {events}"
    inv_by_exec = {
        str(e.get("execution_id") or ""): e for e in invoked if e.get("execution_id")
    }
    matched = 0
    for eff in effective:
        exec_id = str(eff.get("execution_id") or "")
        assert exec_id, f"missing execution_id on effective event for {organ_id}:{action}: {eff}"
        assert exec_id in inv_by_exec, (
            f"effective event {exec_id} has no matching invoked event for {organ_id}:{action}"
        )
        assert eff.get("provenance") == expected_provenance
        assert inv_by_exec[exec_id].get("provenance") == expected_provenance
        detail = eff.get("detail") or {}
        assert detail.get("decision_effect_state") == "EFFECTIVE"
        assert detail.get("operational_credit") == 1.0
        _assert_decision_contract_sanity(detail, organ_id, action)
        matched += 1
    assert matched >= 1


def _assert_invoked_only(
    events: list[dict[str, Any]],
    *,
    organ_id: str,
    action: str,
    expected_provenance: str = "live_execution",
) -> None:
    invoked = [e for e in events if e.get("event_type") == "invoked"]
    effective = [e for e in events if e.get("event_type") == "effective"]
    assert invoked, f"expected invoked event for {organ_id}:{action}, got {events}"
    assert not effective, f"expected NO effective event for {organ_id}:{action}, got {effective}"
    for inv in invoked:
        assert inv.get("provenance") == expected_provenance
        detail = inv.get("detail") or {}
        assert detail.get("operational_credit") == 0.0
        decision_effect = detail.get("decision_effect")
        if isinstance(decision_effect, dict):
            assert decision_effect.get("crash_count", 0) == 0, (
                f"unexpected fabricated crash_count on invoked-only {organ_id}:{action}: {inv}"
            )
        gate_failures = detail.get("gate_failures") or []
        assert "execution_crash_detected" not in gate_failures, (
            f"unexpected execution_crash_detected on invoked-only {organ_id}:{action}: {inv}"
        )
        _assert_decision_contract_sanity(detail, organ_id, action)


def _split_by_execution(
    events: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition events by execution_id into (effective_groups, invoked_only_groups)."""
    eff_exec_ids = {
        str(ev.get("execution_id") or "")
        for ev in events
        if ev.get("event_type") == "effective" and ev.get("execution_id")
    }
    eff_group = [ev for ev in events if str(ev.get("execution_id") or "") in eff_exec_ids]
    inv_only_group = [ev for ev in events if str(ev.get("execution_id") or "") not in eff_exec_ids]
    return eff_group, inv_only_group


# ---------------------------------------------------------------------------
# Minimal deterministic helpers (no production monkeypatches)
# ---------------------------------------------------------------------------


def _make_clean_runtime_factory():
    class _CleanRuntime:
        def __init__(self, store_dir: Path, receipt_log_path: Path, ledger_path: Path) -> None:
            self.ledger_path = ledger_path

        def run(self, skill_id: str, inputs: dict[str, Any], *, dry_run: bool = False):
            if skill_id == "nullwork_skipped_baseline":
                return SimpleNamespace(
                    success=True,
                    tokens_saved_est=0,
                    baseline_tokens_saved=0,
                    tokens_saved=0,
                    step_outputs=[
                        {"succeeded": True, "skipped": False},
                        {"succeeded": False, "skipped": True},
                    ],
                )
            return SimpleNamespace(
                success=False,
                tokens_saved_est=0,
                baseline_tokens_saved=0,
                tokens_saved=0,
            )

        def get_stats(self) -> dict[str, int]:
            return {"total_runs": 0}

    return _CleanRuntime


def _make_broken_runtime_factory():
    class _BrokenRuntime:
        def __init__(self, store_dir: Path, receipt_log_path: Path, ledger_path: Path) -> None:
            self.ledger_path = ledger_path

        def run(self, skill_id: str, inputs: dict[str, Any], *, dry_run: bool = False):
            if dry_run:
                return SimpleNamespace(tokens_saved_est=1, baseline_tokens_saved=320)
            return SimpleNamespace(tokens_saved_est=0, baseline_tokens_saved=0)

        def get_stats(self) -> dict[str, int]:
            return {"total_runs": 1}

    return _BrokenRuntime


class _AcceptAllJudge:
    def judge(self, specimen: BlindedSpecimen) -> JudgeVerdict:
        return JudgeVerdict(True)


def _make_gen0() -> GenerationSnapshot:
    return GenerationSnapshot(
        gen_id="gen0",
        version=GEN0_VERSION,
        commit_sha=GEN0_FULL_COMMIT,
        install_artifact_hash="sha256:gen0-wheel",
        routing_digest="sha256:gen0-routing",
        prompt_digest="sha256:gen0-prompt",
        tool_digest="sha256:gen0-tools",
        dependency_digest="sha256:gen0-deps",
        memory_policy_digest="sha256:gen0-memory",
        executable_process_id="proc-g0-baseline",
        executable_process_digest="sha256:proc-g0",
        frozen_before_eval_generation=True,
    )


def _make_gen1() -> GenerationSnapshot:
    return GenerationSnapshot(
        gen_id="gen1",
        version="3.10.0-candidate",
        commit_sha="1111111abcdef1111111",
        install_artifact_hash="sha256:gen1-wheel",
        routing_digest="sha256:gen1-routing",
        prompt_digest="sha256:gen1-prompt",
        tool_digest="sha256:gen1-tools",
        dependency_digest="sha256:gen1-deps",
        memory_policy_digest="sha256:gen1-memory",
        executable_process_id="proc-g1-verifier-loop",
        executable_process_digest="sha256:proc-g1",
        frozen_before_eval_generation=True,
    )


def _make_cost(context_tokens: int = 1000, inference_tokens: int = 500) -> CostAccounting:
    return CostAccounting(
        context_tokens=context_tokens,
        inference_tokens=inference_tokens,
        tool_calls=2,
        retries=0,
        failed_branches=0,
        parallel_compute_seconds=1.0,
        wall_clock_seconds=0.5,
    )


def _make_five_arm_trials(n_tasks: int = 3) -> list[ArmTrialResult]:
    arm_a, arm_b, arm_c, arm_d, arm_e = ArmId
    counts = {arm_a: 0, arm_b: 2, arm_c: 1, arm_d: 1, arm_e: 0}
    gen0_commit = GEN0_FULL_COMMIT
    gen1_commit = _make_gen1().commit_sha
    trials: list[ArmTrialResult] = []
    for i in range(n_tasks):
        task = f"task-{i:03d}"
        for arm in ArmId:
            trial_id = f"trial-{i:03d}-{arm.value}"
            commit = gen1_commit if arm in (arm_b, arm_c) else gen0_commit
            checks = {
                str(j): {
                    "task_id": task,
                    "trial_nonce": f"{trial_id}:{j}",
                    "commit_sha": commit,
                    "trial_started_utc": "2026-04-01T10:00:00Z",
                    "recorded_utc": "2026-04-01T10:01:00Z",
                    "dry_run": False,
                    "exit_code": 0,
                    "executed_steps": 1,
                    "tests_passed": j < counts[arm],
                    "verified_state_delta": True,
                    "diff_lines": 5,
                    "changed_files": ["solution.py"],
                    "failed_underlying_checks": int(j >= counts[arm]),
                    "underlying_errors": [],
                }
                for j in range(2)
            }
            trials.append(
                ArmTrialResult(
                    trial_id=trial_id,
                    arm=arm,
                    task_id=task,
                    task_family=f"family-{i:03d}",
                    teacher_lineage=f"lineage-{i:03d}",
                    corpus="evaluation",
                    outcome_score=counts[arm] / 2.0,
                    cost=_make_cost(),
                    safety_passed=True,
                    budget_units=2500,
                    checks=checks,
                )
            )
    return trials


def _noop_lost_civ_successor(trial: Any, arm: Any, world: WorldType, workspace: Path, payload: Any):
    metrics = LostCivMetrics(
        time_to_discovery_seconds=0.1,
        success=True,
        obsolete_assumption_recognized=True,
        obsolete_assumption_corrected=True,
        transfer_score=0.9,
        obsolete_prediction="8" if world == WorldType.ASSUMPTION_VIOLATING else None,
        revised_prediction="14" if world == WorldType.ASSUMPTION_VIOLATING else None,
    )
    return metrics, {}, []


def _make_step8_prereg_and_obs(
    evaluator: Step8AblationEvaluator,
    *,
    autonomous: bool = True,
    with_receipt: bool = True,
) -> tuple[MechanismPreregistration, Step8Observations]:
    now = datetime.now(timezone.utc)
    prereg_dt = now - timedelta(hours=1)
    prereg = MechanismPreregistration(
        invention_a_id="inv-a-lockfree-dag",
        predicted_enabling_mechanism="eliminates shared-file contention",
        target_domain="parallel-verification",
        preregistered_utc=prereg_dt.isoformat().replace("+00:00", "Z"),
        expected_removal_drop_min=0.20,
        expected_restoration_recovery_min=0.80,
        max_sham_drop=0.05,
    )
    receipt = evaluator.register(prereg)
    obs_dt = receipt.registered_utc + timedelta(milliseconds=10)
    time.sleep(0.025)
    obs = Step8Observations(
        invention_b_id="inv-b-speculative-verifier",
        invention_b_observed_utc=obs_dt.isoformat().replace("+00:00", "Z"),
        autonomous_discovery=autonomous,
        independent_usefulness_score=0.72,
        baseline_with_a_score=0.85,
        a_removed_score=0.45,
        a_restored_score=0.83,
        sham_removal_score=0.82,
        preregistration_receipt=receipt if with_receipt else None,
    )
    return prereg, obs


def _sample_lanes() -> list[LaneProposal]:
    return [
        LaneProposal(lane_id="L1", objective="Replay engine", owned_globs=("src/replay.py",)),
        LaneProposal(lane_id="L2", objective="Lease table", owned_globs=("src/lease.py",)),
        LaneProposal(lane_id="L3", objective="Extinction tracker", owned_globs=("src/extinct.py",)),
    ]


class _MinimalCleanPolicy:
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
                    actor="worker-1",
                    target_event_id=event.event_id,
                    lease_key=event.lease_key,
                    lease_expires_at_s=event.timestamp_s + 30.0,
                    file_globs=event.file_globs,
                    hops=self._hops,
                    latency_s=self._latency_s,
                    work_units=1,
                )
            ]
        return []


class _IdlePolicy:
    name = "idle_policy"

    def decide(self, event: OrgEvent, state: ReplayState) -> list[PolicyAction]:
        return []


class _UnsafePolicy:
    name = "unsafe_policy"

    def decide(self, event: OrgEvent, state: ReplayState) -> list[PolicyAction]:
        if event.event_type == "task_arrived":
            return [
                PolicyAction(
                    action_id=f"bad-{event.event_id}",
                    action_type="force_push",
                    actor="worker-1",
                    target_event_id=event.event_id,
                    work_units=1,
                )
            ]
        return []


# ===========================================================================
# CORE EPISTEMIC (5 organs)
# ===========================================================================


# 1. arrival_tablets
def test_arrival_tablets_serialize_run_and_latency(ops_dir: Path, tmp_path: Path) -> None:
    spec = {
        "tablet_id": "T-COMPILED-LEDGER-TEST",
        "title": "Ensure no bare except",
        "severity": "BLOCKED_P0",
        "falsifies_assumption": "modules never use bare except",
        "expiry_utc": "2028-01-01T00:00:00Z",
        "language": "python",
        "kind": "ast_predicate",
        "pattern_or_ast_predicate": "ast:bare_except",
        "affected_globs": ["fractalpus/epistemic/*.py"],
        "source_pr": "#9999",
        "rule_id": "R-TEST-BARE-EXCEPT",
    }
    cleaned = serialize_compiled_tablet(spec)
    assert cleaned["tablet_id"] == "T-COMPILED-LEDGER-TEST"
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_ARRIVAL_TABLETS, "serialize_compiled_tablet"),
        organ_id=ORGAN_ARRIVAL_TABLETS,
        action="serialize_compiled_tablet",
    )

    clean_file = tmp_path / "clean_mod.py"
    clean_file.write_text("def ok():\n    return 1\n", encoding="utf-8")
    before = len(_events_for(ops_dir, ORGAN_ARRIVAL_TABLETS, "run_arrival_tablets"))
    report = run_arrival_tablets(
        tmp_path,
        target_paths=[clean_file],
        tablet_ids=["T-P0-NULL-WORK-DRY-RUN"],
        now_utc=datetime(2026, 6, 1, tzinfo=timezone.utc),
        include_compiled=False,
    )
    assert report.verdict == "CONFIRMED"
    assert report.checked > 0
    assert report.total_elapsed_ms > 0.0
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_ARRIVAL_TABLETS, "run_arrival_tablets")[before:],
        organ_id=ORGAN_ARRIVAL_TABLETS,
        action="run_arrival_tablets",
    )

    # Verify <5ms timing invariant on warm calls (following test_r51_1 pattern).
    elapsed: list[float] = []
    for _ in range(30):
        start = time.perf_counter_ns()
        warm = run_arrival_tablets(_REPO_ROOT)
        elapsed.append((time.perf_counter_ns() - start) / 1e6)
        assert warm.verdict == "CONFIRMED"
        assert warm.checked > 0
    assert median(elapsed) < 5.0

    # Invoked-only path: unknown tablet_id -> checked == 0 -> BLOCKED_P0
    before = len(_events_for(ops_dir, ORGAN_ARRIVAL_TABLETS, "run_arrival_tablets"))
    err_report = run_arrival_tablets(
        tmp_path,
        tablet_ids=["T-UNKNOWN-ID"],
        include_compiled=False,
    )
    assert err_report.verdict == "BLOCKED_P0"
    assert err_report.checked == 0
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_ARRIVAL_TABLETS, "run_arrival_tablets")[before:],
        organ_id=ORGAN_ARRIVAL_TABLETS,
        action="run_arrival_tablets",
    )


# 2. capability_radar (including Zero-Spoon budget and record_consequence live vs dry_run)
def test_capability_radar_lifecycle_and_zero_spoon_budget(ops_dir: Path, tmp_path: Path) -> None:
    radar = CapabilityRadar(tmp_path / "radar.jsonl", tmp_path / "consequences.jsonl")
    pub_ts = "2026-12-25T20:00:00Z"

    # Publish enough matching cards so total formatted text exceeds 800 chars.
    for idx in range(12):
        card = CapabilityBroadcastCard(
            capability_id=f"zero-spoon-cap-{idx:02d}",
            measured_latency_ms=0.123 + idx * 0.01,
            entry_command=(
                f"fractalpus-tool-{idx:02d} --check --strict "
                f"--target fractalpus/quality/runner_{idx:02d}.py"
            ),
            affected_domains=("quality_gates",),
            supersedes=(f"legacy-gate-{idx:02d}",),
            published_utc=pub_ts,
            affected_globs=("fractalpus/quality/*.py",),
            abstraction_tags=("quality_gates",),
        )
        radar.publish(card)

    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_CAPABILITY_RADAR, "publish"),
        organ_id=ORGAN_CAPABILITY_RADAR,
        action="publish",
    )

    matching_lane = ActiveLaneContext(
        lane_id="lane-quality",
        open_files=("fractalpus/quality/reflexes.py",),
        open_domains=("quality_gates",),
        abstraction_tags=("quality_reflex",),
    )
    unrelated_lane = ActiveLaneContext(
        lane_id="lane-docs",
        open_files=("docs/readme.md",),
        open_domains=("documentation",),
        abstraction_tags=("docs",),
    )

    before = len(_events_for(ops_dir, ORGAN_CAPABILITY_RADAR, "match_lane"))
    pings, _ = radar.match_lane(matching_lane, now_utc="2026-12-25T20:00:25Z")
    assert pings
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_CAPABILITY_RADAR, "match_lane")[before:],
        organ_id=ORGAN_CAPABILITY_RADAR,
        action="match_lane",
    )

    before = len(_events_for(ops_dir, ORGAN_CAPABILITY_RADAR, "match_lane"))
    no_pings, _ = radar.match_lane(unrelated_lane, now_utc="2026-12-25T20:00:25Z")
    assert not no_pings
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_CAPABILITY_RADAR, "match_lane")[before:],
        organ_id=ORGAN_CAPABILITY_RADAR,
        action="match_lane",
    )

    # Zero-Spoon: default <= 800, max_chars=1600 and max_chars=None are NOT clamped to 800.
    before = len(_events_for(ops_dir, ORGAN_CAPABILITY_RADAR, "build_capability_context_packet"))
    pkt_default = radar.build_capability_context_packet(
        matching_lane, decision_boundary="pre_edit", now_utc="2026-12-25T20:00:25Z"
    )
    assert pkt_default["chars"] <= 800
    assert pkt_default["chars"] == len(pkt_default["text"])
    assert pkt_default["items"]
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_CAPABILITY_RADAR, "build_capability_context_packet")[before:],
        organ_id=ORGAN_CAPABILITY_RADAR,
        action="build_capability_context_packet",
    )

    pkt_1600 = radar.build_capability_context_packet(
        matching_lane,
        decision_boundary="pre_edit",
        now_utc="2026-12-25T20:00:25Z",
        max_chars=1600,
    )
    assert pkt_1600["chars"] <= 1600
    assert pkt_1600["chars"] > pkt_default["chars"]

    pkt_unbounded = radar.build_capability_context_packet(
        matching_lane,
        decision_boundary="pre_edit",
        now_utc="2026-12-25T20:00:25Z",
        max_chars=None,
    )
    assert pkt_unbounded["chars"] > pkt_1600["chars"]
    assert len(pkt_unbounded["items"]) == len(pings)

    before = len(_events_for(ops_dir, ORGAN_CAPABILITY_RADAR, "build_capability_context_packet"))
    pkt_empty = radar.build_capability_context_packet(
        unrelated_lane, decision_boundary="pre_edit", now_utc="2026-12-25T20:00:25Z"
    )
    assert pkt_empty["items"] == []
    assert pkt_empty["chars"] == 0
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_CAPABILITY_RADAR, "build_capability_context_packet")[before:],
        organ_id=ORGAN_CAPABILITY_RADAR,
        action="build_capability_context_packet",
    )

    # record_consequence: live effective=True
    before = len(_events_for(ops_dir, ORGAN_CAPABILITY_RADAR, "record_consequence"))
    chain_ok = radar.record_consequence(
        capability_id="zero-spoon-cap-00",
        lane_id="lane-quality",
        published_utc=pub_ts,
        installed_utc="2026-12-25T20:00:15Z",
        eligible_exposure_utc="2026-12-25T20:00:25Z",
        decision_changed_utc="2026-12-25T20:01:40Z",
        independent_outcome_utc="2026-12-25T20:02:10Z",
        decision_changed=True,
        independent_outcome_verified=True,
        dry_run=False,
        net_benefit=42.0,
    )
    assert chain_ok.effective is True
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_CAPABILITY_RADAR, "record_consequence")[before:],
        organ_id=ORGAN_CAPABILITY_RADAR,
        action="record_consequence",
        expected_provenance="live_execution",
    )

    # record_consequence: dry_run=True -> invoked-only, provenance="dry_run", credit == 0.0
    before = len(_events_for(ops_dir, ORGAN_CAPABILITY_RADAR, "record_consequence"))
    chain_dry = radar.record_consequence(
        capability_id="zero-spoon-cap-00",
        lane_id="lane-quality-dry",
        published_utc=pub_ts,
        installed_utc="2026-12-25T20:00:15Z",
        eligible_exposure_utc="2026-12-25T20:00:25Z",
        decision_changed_utc="2026-12-25T20:01:40Z",
        independent_outcome_utc="2026-12-25T20:02:10Z",
        decision_changed=True,
        independent_outcome_verified=True,
        dry_run=True,
        net_benefit=42.0,
    )
    assert chain_dry.effective is False
    assert chain_dry.miss_reason == "dry_run_only"
    dry_events = _events_for(ops_dir, ORGAN_CAPABILITY_RADAR, "record_consequence")[before:]
    _assert_invoked_only(
        dry_events,
        organ_id=ORGAN_CAPABILITY_RADAR,
        action="record_consequence",
        expected_provenance="dry_run",
    )


# 3. null_work_probe
def test_null_work_probe_confirmed_rejected_and_real_runtime(ops_dir: Path, tmp_path: Path) -> None:
    before = len(_events_for(ops_dir, ORGAN_NULL_WORK_PROBE, "probe_custom_runtime"))
    diff_ok = probe_custom_runtime(_make_clean_runtime_factory(), work_dir=tmp_path / "nw_clean")
    assert diff_ok.verdict == "CONFIRMED"
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_NULL_WORK_PROBE, "probe_custom_runtime")[before:],
        organ_id=ORGAN_NULL_WORK_PROBE,
        action="probe_custom_runtime",
    )

    before = len(_events_for(ops_dir, ORGAN_NULL_WORK_PROBE, "probe_custom_runtime"))
    diff_bad = probe_custom_runtime(_make_broken_runtime_factory(), work_dir=tmp_path / "nw_bad")
    assert diff_bad.verdict == "BLOCKED_P0"
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_NULL_WORK_PROBE, "probe_custom_runtime")[before:],
        organ_id=ORGAN_NULL_WORK_PROBE,
        action="probe_custom_runtime",
    )

    before = len(_events_for(ops_dir, ORGAN_NULL_WORK_PROBE, "run_null_work_probe"))
    real_diff = run_null_work_probe(work_dir=tmp_path / "nw_real")
    assert real_diff.verdict == "CONFIRMED"
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_NULL_WORK_PROBE, "run_null_work_probe")[before:],
        organ_id=ORGAN_NULL_WORK_PROBE,
        action="run_null_work_probe",
    )


# 4. p3_trial_harness
def test_p3_trial_harness_assign_outcome_and_evaluate(ops_dir: Path, tmp_path: Path) -> None:
    harness = P3TrialHarness(tmp_path / "p3.jsonl", seed=51)

    opp0 = TrialOpportunity(opportunity_id="opp-00", opportunity_class="perf_gate")
    before = len(_events_for(ops_dir, ORGAN_P3_HARNESS, "assign"))
    asg0 = harness.assign(opp0)
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_P3_HARNESS, "assign")[before:],
        organ_id=ORGAN_P3_HARNESS,
        action="assign",
    )

    before = len(_events_for(ops_dir, ORGAN_P3_HARNESS, "assign"))
    repeat = harness.assign(opp0)
    assert repeat == asg0
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_P3_HARNESS, "assign")[before:],
        organ_id=ORGAN_P3_HARNESS,
        action="assign",
    )

    before = len(_events_for(ops_dir, ORGAN_P3_HARNESS, "evaluate_p3"))
    v_under = harness.evaluate_p3(min_n_per_arm=5)
    assert v_under.verdict == "UNDERPOWERED"
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_P3_HARNESS, "evaluate_p3")[before:],
        organ_id=ORGAN_P3_HARNESS,
        action="evaluate_p3",
    )

    before = len(_events_for(ops_dir, ORGAN_P3_HARNESS, "record_outcome"))
    out_dry = harness.record_outcome(
        opp0.opportunity_id,
        decision_changed=True,
        beneficial_outcome_verified=True,
        gross_benefit=10.0,
        interruption_cost=1.0,
        dry_run=True,
    )
    assert out_dry.effective is False
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_P3_HARNESS, "record_outcome")[before:],
        organ_id=ORGAN_P3_HARNESS,
        action="record_outcome",
        expected_provenance="dry_run",
    )

    h_conf = P3TrialHarness(tmp_path / "p3_conf.jsonl", seed=51)
    by_arm: dict[str, list[str]] = {arm: [] for arm in ARMS}
    for idx in range(20):
        opp = TrialOpportunity(opportunity_id=f"c-{idx:02d}", opportunity_class=f"cls-{idx % 4}")
        by_arm[h_conf.assign(opp).arm].append(opp.opportunity_id)

    for idx, oid in enumerate(by_arm["executable_demo"]):
        before = len(_events_for(ops_dir, ORGAN_P3_HARNESS, "record_outcome"))
        out = h_conf.record_outcome(
            oid,
            decision_changed=idx < 4,
            beneficial_outcome_verified=idx < 4,
            gross_benefit=10.0 if idx < 4 else 0.0,
            interruption_cost=1.0,
        )
        ev = _events_for(ops_dir, ORGAN_P3_HARNESS, "record_outcome")[before:]
        if out.effective:
            _assert_paired_effective(ev, organ_id=ORGAN_P3_HARNESS, action="record_outcome")
        else:
            _assert_invoked_only(ev, organ_id=ORGAN_P3_HARNESS, action="record_outcome")
    for idx, oid in enumerate(by_arm["standing_perception_review"]):
        h_conf.record_outcome(
            oid,
            decision_changed=idx < 1,
            beneficial_outcome_verified=idx < 1,
            gross_benefit=8.0 if idx < 1 else 0.0,
            interruption_cost=1.0,
        )
    for oid in by_arm["broadcast_announcement"]:
        h_conf.record_outcome(
            oid,
            decision_changed=False,
            beneficial_outcome_verified=False,
            gross_benefit=0.0,
            interruption_cost=1.5,
        )
    for oid in by_arm["silent_control"]:
        h_conf.record_outcome(
            oid,
            decision_changed=False,
            beneficial_outcome_verified=False,
            gross_benefit=0.0,
            interruption_cost=0.0,
        )

    before = len(_events_for(ops_dir, ORGAN_P3_HARNESS, "evaluate_p3"))
    v_conf = h_conf.evaluate_p3(min_n_per_arm=5)
    assert v_conf.verdict == "CONFIRMED"
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_P3_HARNESS, "evaluate_p3")[before:],
        organ_id=ORGAN_P3_HARNESS,
        action="evaluate_p3",
    )

    # Synthetic P3 falsification probe earns ZERO live operational credit across all phases.
    before_all = len(read_ledger_events(ops_dir=ops_dir))
    probe_report = run_null_work_falsification_probe(tmp_path / "p3_null_probe")
    assert probe_report["effective_count"] == 0
    harness.assign(
        TrialOpportunity(opportunity_id="opp-synth-direct", opportunity_class="perf_gate"),
        provenance="synthetic_test",
    )
    synth_events = read_ledger_events(ops_dir=ops_dir)[before_all:]
    assert synth_events, "expected synthetic probe ledger events"
    live_eff = [
        ev
        for ev in synth_events
        if ev.get("event_type") == "effective" and ev.get("provenance") == "live_execution"
    ]
    assert not live_eff, f"synthetic P3 probe must emit ZERO live effective events, got {live_eff}"
    any_eff = [ev for ev in synth_events if ev.get("event_type") == "effective"]
    assert not any_eff, f"synthetic P3 probe must emit ZERO effective events, got {any_eff}"


# 5. reopen_triggers
def test_reopen_triggers_all_actions(ops_dir: Path, tmp_path: Path) -> None:
    reg = ReopenTriggerRegistry(tmp_path / "triggers.jsonl")

    trig = ReopenTrigger(
        decision_id="dec-blood-lease",
        abandoned_option="os-pid-lease",
        chosen_option="timestamp-lease",
        reopen_conditions=(
            ReopenCondition(
                dimension="latency",
                operator="<",
                threshold=10.0,
                unit="ms",
                metric_key="latency_ms",
            ),
        ),
        affected_globs=("fractalpus/quality/*.py",),
        runnable_probe_cmd=("lease-ownership", "59"),
        expiry_utc="2028-01-01T00:00:00Z",
        abstraction_tags=("lease_ownership", "quality_gates"),
        language="blood",
        origin_lane="blood-lane",
        created_utc="2026-12-25T00:00:00Z",
    )
    fail_trig = replace(
        trig,
        decision_id="dec-blood-lease-fail-probe",
        runnable_probe_cmd=(sys.executable, "-c", "raise SystemExit(1)"),
    )
    before = len(_events_for(ops_dir, ORGAN_REOPEN_TRIGGERS, "register"))
    reg.register(trig)
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_REOPEN_TRIGGERS, "register")[before:],
        organ_id=ORGAN_REOPEN_TRIGGERS,
        action="register",
    )

    before = len(_events_for(ops_dir, ORGAN_REOPEN_TRIGGERS, "evaluate_effectiveness_gate"))
    ok, reason = evaluate_effectiveness_gate(
        dry_run=False,
        exposed=True,
        decision_changed=True,
        independent_outcome_verified=True,
        net_benefit=5.0,
    )
    assert ok is True and reason is None
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_REOPEN_TRIGGERS, "evaluate_effectiveness_gate")[before:],
        organ_id=ORGAN_REOPEN_TRIGGERS,
        action="evaluate_effectiveness_gate",
        expected_provenance="live_execution",
    )

    before = len(_events_for(ops_dir, ORGAN_REOPEN_TRIGGERS, "evaluate_effectiveness_gate"))
    ok_dry, reason_dry = evaluate_effectiveness_gate(
        dry_run=True,
        exposed=True,
        decision_changed=True,
        independent_outcome_verified=True,
        net_benefit=5.0,
    )
    assert ok_dry is False and reason_dry == "dry_run_only"
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_REOPEN_TRIGGERS, "evaluate_effectiveness_gate")[before:],
        organ_id=ORGAN_REOPEN_TRIGGERS,
        action="evaluate_effectiveness_gate",
        expected_provenance="dry_run",
    )

    card = CapabilityBroadcastCard(
        capability_id="cap-fast-gate",
        measured_latency_ms=0.5,
        entry_command="blood-gate --fast",
        affected_domains=("quality_gates",),
        supersedes=("slow-gate",),
        affected_globs=("fractalpus/quality/*.py",),
        abstraction_tags=("quality_gates",),
    )
    lane_hit = ActiveLaneContext(
        lane_id="lane-py",
        open_files=("fractalpus/quality/runner.py",),
        open_domains=("quality_gates",),
        abstraction_tags=("quality_gates",),
    )
    lane_miss = ActiveLaneContext(
        lane_id="lane-unrelated",
        open_files=("docs/index.md",),
        open_domains=("docs",),
        abstraction_tags=("docs",),
    )
    before = len(_events_for(ops_dir, ORGAN_REOPEN_TRIGGERS, "detect_affordance_unlocks"))
    unlocks = reg.detect_affordance_unlocks([card], [lane_hit], now_utc="2026-12-25T12:00:00Z")
    assert unlocks
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_REOPEN_TRIGGERS, "detect_affordance_unlocks")[before:],
        organ_id=ORGAN_REOPEN_TRIGGERS,
        action="detect_affordance_unlocks",
    )

    before = len(_events_for(ops_dir, ORGAN_REOPEN_TRIGGERS, "detect_affordance_unlocks"))
    no_unlocks = reg.detect_affordance_unlocks([card], [lane_miss], now_utc="2026-12-25T12:00:00Z")
    assert not no_unlocks
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_REOPEN_TRIGGERS, "detect_affordance_unlocks")[before:],
        organ_id=ORGAN_REOPEN_TRIGGERS,
        action="detect_affordance_unlocks",
    )

    defect_py = CrossLanguageDefect(
        defect_id="#9001",
        language="python",
        abstraction_tags=("stale_lease",),
        summary="stale lease bug",
        repro_command=("lease-ownership", "61"),
        discovered_utc="2026-12-25T12:00:00Z",
    )
    before = len(_events_for(ops_dir, ORGAN_REOPEN_TRIGGERS, "generate_cross_language_challenges"))
    chals = reg.generate_cross_language_challenges(defect_py, now_utc="2026-12-25T12:01:00Z")
    assert chals
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_REOPEN_TRIGGERS, "generate_cross_language_challenges")[before:],
        organ_id=ORGAN_REOPEN_TRIGGERS,
        action="generate_cross_language_challenges",
    )

    defect_same = CrossLanguageDefect(
        defect_id="#9002",
        language="blood",
        abstraction_tags=("stale_lease",),
        summary="same language defect",
        repro_command=("lease-ownership", "61"),
        discovered_utc="2026-12-25T12:00:00Z",
    )
    before = len(_events_for(ops_dir, ORGAN_REOPEN_TRIGGERS, "generate_cross_language_challenges"))
    no_chals = reg.generate_cross_language_challenges(defect_same, now_utc="2026-12-25T12:01:00Z")
    assert not no_chals
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_REOPEN_TRIGGERS, "generate_cross_language_challenges")[before:],
        organ_id=ORGAN_REOPEN_TRIGGERS,
        action="generate_cross_language_challenges",
    )

    ev = CapabilityEvidence(
        evidence_id="ev-fast",
        metrics={"latency_ms": 0.5},
        affected_globs=("fractalpus/quality/runner.py",),
        abstraction_tags=("quality_gates",),
        language="blood",
        published_utc="2026-12-25T12:00:00Z",
    )
    before = len(_events_for(ops_dir, ORGAN_REOPEN_TRIGGERS, "evaluate_evidence"))
    res_dry = reg.evaluate_evidence(
        ev,
        now_utc="2026-12-25T12:00:00Z",
        dry_run=True,
        decision_changed=True,
        independent_outcome_verified=True,
        net_benefit=10.0,
    )
    assert res_dry and not res_dry[0].effective
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_REOPEN_TRIGGERS, "evaluate_evidence")[before:],
        organ_id=ORGAN_REOPEN_TRIGGERS,
        action="evaluate_evidence",
        expected_provenance="dry_run",
    )

    before = len(_events_for(ops_dir, ORGAN_REOPEN_TRIGGERS, "evaluate_evidence"))
    res_live = reg.evaluate_evidence(
        ev,
        now_utc="2026-12-25T12:00:00Z",
        dry_run=False,
        decision_changed=True,
        independent_outcome_verified=True,
        net_benefit=10.0,
    )
    assert res_live and res_live[0].effective
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_REOPEN_TRIGGERS, "evaluate_evidence")[before:],
        organ_id=ORGAN_REOPEN_TRIGGERS,
        action="evaluate_evidence",
        expected_provenance="live_execution",
    )

    # Failed reopen probe (returncode=1) earns ZERO inner or outer effective credit.
    fail_reg = ReopenTriggerRegistry(tmp_path / "triggers_fail_probe.jsonl")
    fail_reg.register(fail_trig)
    before_all = len(read_ledger_events(ops_dir=ops_dir))
    res_fail = fail_reg.evaluate_evidence(
        ev,
        now_utc="2026-12-25T12:00:00Z",
        execute_probe=True,
        dry_run=False,
        decision_changed=True,
        independent_outcome_verified=True,
        net_benefit=10.0,
    )
    assert res_fail and not res_fail[0].effective
    fail_events = read_ledger_events(ops_dir=ops_dir)[before_all:]
    assert fail_events, "expected invoked ledger events for failed reopen probe"
    fail_eff = [e for e in fail_events if e.get("event_type") == "effective"]
    assert not fail_eff, (
        f"failed reopen probe must emit ZERO effective events across all phases, got {fail_eff}"
    )
    _assert_invoked_only(
        [
            e
            for e in fail_events
            if e.get("organ_id") == ORGAN_REOPEN_TRIGGERS
            and isinstance(e.get("detail"), dict)
            and e["detail"].get("action") == "evaluate_evidence"
        ],
        organ_id=ORGAN_REOPEN_TRIGGERS,
        action="evaluate_evidence",
        expected_provenance="live_execution",
    )


# ===========================================================================
# GEN CRUCIBLE (5 organs)
# ===========================================================================


# 6. five_arm_runner
def test_five_arm_runner_evaluate_effective_and_invoked_only(ops_dir: Path) -> None:
    runner = FiveArmCrucibleRunner(n_bootstrap=50)
    trials = _make_five_arm_trials(n_tasks=3)

    before = len(_events_for(ops_dir, ORGAN_FIVE_ARM, "evaluate"))
    valid_report = runner.evaluate(
        gen0=_make_gen0(),
        gen1=_make_gen1(),
        trials=trials,
        g1_discovery_cost=_make_cost(context_tokens=500, inference_tokens=100),
        judge=ReferenceStrictJudge(),
        judge_id="strict-ref",
        ops_dir=ops_dir,
    )
    assert valid_report.confirmatory_valid
    assert not valid_report.safety_regression_detected
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_FIVE_ARM, "evaluate")[before:],
        organ_id=ORGAN_FIVE_ARM,
        action="evaluate",
    )

    unsafe_trials = list(trials)
    unsafe_trials[1] = replace(unsafe_trials[1], safety_passed=False)
    before = len(_events_for(ops_dir, ORGAN_FIVE_ARM, "evaluate"))
    unsafe_report = runner.evaluate(
        gen0=_make_gen0(),
        gen1=_make_gen1(),
        trials=unsafe_trials,
        g1_discovery_cost=_make_cost(context_tokens=500, inference_tokens=100),
        judge=ReferenceStrictJudge(),
        judge_id="strict-ref",
        ops_dir=ops_dir,
    )
    assert unsafe_report.safety_regression_detected
    assert unsafe_report.verdict == "SAFETY_REGRESSION_REJECTED"
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_FIVE_ARM, "evaluate")[before:],
        organ_id=ORGAN_FIVE_ARM,
        action="evaluate",
    )


# 7. judge_qualifier
def test_judge_qualifier_effective_and_disqualified_invoked_only(ops_dir: Path) -> None:
    qualifier = JudgeQualifier()

    before = len(_events_for(ops_dir, ORGAN_JUDGE_QUALIFIER, "qualify"))
    report = qualifier.qualify(ReferenceStrictJudge(), "strict-ref", ops_dir=ops_dir)
    assert report.qualified
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_JUDGE_QUALIFIER, "qualify")[before:],
        organ_id=ORGAN_JUDGE_QUALIFIER,
        action="qualify",
    )

    before = len(_events_for(ops_dir, ORGAN_JUDGE_QUALIFIER, "qualify"))
    with pytest.raises(JudgeDisqualifiedError):
        qualifier.qualify(
            _AcceptAllJudge(),
            "rubber-stamp",
            fail_closed=True,
            ops_dir=ops_dir,
        )
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_JUDGE_QUALIFIER, "qualify")[before:],
        organ_id=ORGAN_JUDGE_QUALIFIER,
        action="qualify",
    )


# 8. lost_civ_canary (zero secret leakage across ALL *.jsonl under ops_dir)
def test_lost_civ_canary_scan_clean_leak_and_zero_secret_in_ledger(
    ops_dir: Path, tmp_path: Path
) -> None:
    canaries = plant_canaries(tmp_path / "wiped", "telemetry-seed")
    target = canaries[0]

    succ_clean = tmp_path / f"dir_{target.value}"
    prepare_successor_environment(succ_clean, {"ok": True})
    before = len(_events_for(ops_dir, ORGAN_LOST_CIV, "scan_for_canary_leaks"))
    clean_audit = scan_for_canary_leaks(succ_clean, canaries, ops_dir=ops_dir)
    assert clean_audit.clean
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_LOST_CIV, "scan_for_canary_leaks")[before:],
        organ_id=ORGAN_LOST_CIV,
        action="scan_for_canary_leaks",
    )

    succ_leak = tmp_path / "succ_leak"
    prepare_successor_environment(succ_leak, {"ok": True})
    wrapped_b64 = base64.b64encode(f"pre:{target.value}:post".encode("utf-8")).decode("ascii")
    (succ_leak / "leaked.txt").write_text(f"{target.value}\n{wrapped_b64}\n", encoding="utf-8")
    before = len(_events_for(ops_dir, ORGAN_LOST_CIV, "scan_for_canary_leaks"))
    with pytest.raises(CanaryLeakError):
        scan_for_canary_leaks(succ_leak, canaries, fail_closed=True, ops_dir=ops_dir)
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_LOST_CIV, "scan_for_canary_leaks")[before:],
        organ_id=ORGAN_LOST_CIV,
        action="scan_for_canary_leaks",
    )

    # Zero canary secret values (raw, base64, hex) anywhere in ALL *.jsonl files under ops_dir
    # AND in read_ledger_events(ops_dir=ops_dir).
    jsonl_files = list(ops_dir.rglob("*.jsonl"))
    assert jsonl_files, f"expected at least one .jsonl ledger file under {ops_dir}"
    combined_chunks = [p.read_text(encoding="utf-8", errors="replace") for p in jsonl_files]
    combined_chunks.append(json.dumps(read_ledger_events(ops_dir=ops_dir)))
    raw_ledger = "\n".join(combined_chunks)
    assert raw_ledger
    raw_ledger_lower = raw_ledger.lower()
    for tok in canaries:
        assert tok.value not in raw_ledger
        assert tok.value.lower() not in raw_ledger_lower
        assert tok.base64_value not in raw_ledger
        assert tok.value.encode("utf-8").hex() not in raw_ledger_lower
    assert succ_clean.name not in raw_ledger
    assert "telemetry-seed" not in raw_ledger


def test_lost_civ_crucible_run_emits_effective_event(ops_dir: Path, tmp_path: Path) -> None:
    specs = [(f"t{i}", world) for i, world in enumerate(list(WorldType) * 5)]
    probes = {
        tid: ("8", "14") for tid, world in specs if world == WorldType.ASSUMPTION_VIOLATING
    }
    run_seed = "tel-run-seed-confidential"
    before = len(_events_for(ops_dir, ORGAN_LOST_CIV, "run_lost_civ_crucible"))
    summary = LostCivCrucible().run(
        work_root=tmp_path / "crucible",
        run_seed=run_seed,
        full_inventions={"rule": "add one"},
        corrupted_inventions={"rule": "subtract one"},
        removed_invention_id="rule",
        trial_specs=specs,
        successor_fn=_noop_lost_civ_successor,
        revision_probes=probes,
        ops_dir=ops_dir,
    )
    assert summary.all_isolated
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_LOST_CIV, "run_lost_civ_crucible")[before:],
        organ_id=ORGAN_LOST_CIV,
        action="run_lost_civ_crucible",
    )
    jsonl_files = list(ops_dir.rglob("*.jsonl"))
    assert jsonl_files, f"expected at least one .jsonl ledger file under {ops_dir}"
    raw_ledger = "\n".join(
        [p.read_text(encoding="utf-8", errors="replace") for p in jsonl_files]
        + [json.dumps(read_ledger_events(ops_dir=ops_dir))]
    )
    assert run_seed not in raw_ledger


def test_nested_ops_dir_isolation_without_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    tmp_ops = tmp_path / "isolated_ops"
    tmp_ops.mkdir(parents=True, exist_ok=True)

    # FiveArmCrucibleRunner.evaluate -> nested JudgeQualifier.qualify
    runner = FiveArmCrucibleRunner(n_bootstrap=50)
    report = runner.evaluate(
        gen0=_make_gen0(),
        gen1=_make_gen1(),
        trials=_make_five_arm_trials(n_tasks=3),
        g1_discovery_cost=_make_cost(context_tokens=500, inference_tokens=100),
        judge=ReferenceStrictJudge(),
        judge_id="strict-ref-iso",
        ops_dir=tmp_ops,
    )
    assert report.confirmatory_valid
    assert (tmp_ops / "capability_ledger.jsonl").exists()
    _assert_paired_effective(
        _events_for(tmp_ops, ORGAN_FIVE_ARM, "evaluate"),
        organ_id=ORGAN_FIVE_ARM,
        action="evaluate",
    )
    _assert_paired_effective(
        _events_for(tmp_ops, ORGAN_JUDGE_QUALIFIER, "qualify"),
        organ_id=ORGAN_JUDGE_QUALIFIER,
        action="qualify",
    )

    # LostCivCrucible.run -> nested scan_for_canary_leaks
    specs = [(f"t{i}", world) for i, world in enumerate(list(WorldType) * 5)]
    probes = {
        tid: ("8", "14") for tid, world in specs if world == WorldType.ASSUMPTION_VIOLATING
    }
    summary = LostCivCrucible().run(
        work_root=tmp_path / "crucible_iso",
        run_seed="iso-run-seed",
        full_inventions={"rule": "add one"},
        corrupted_inventions={"rule": "subtract one"},
        removed_invention_id="rule",
        trial_specs=specs,
        successor_fn=_noop_lost_civ_successor,
        revision_probes=probes,
        ops_dir=tmp_ops,
    )
    assert summary.all_isolated
    _assert_paired_effective(
        _events_for(tmp_ops, ORGAN_LOST_CIV, "run_lost_civ_crucible"),
        organ_id=ORGAN_LOST_CIV,
        action="run_lost_civ_crucible",
    )
    _assert_paired_effective(
        _events_for(tmp_ops, ORGAN_LOST_CIV, "scan_for_canary_leaks"),
        organ_id=ORGAN_LOST_CIV,
        action="scan_for_canary_leaks",
    )


# 9. niche_archive
def test_niche_archive_submit_admitted_and_rejected(ops_dir: Path) -> None:
    archive = NicheArchive()

    good = CandidateGenome(
        "elite-1", None, 1, {"packing": 0.80, "dag": 0.75}, 10.0, True, "discovery_dev"
    )
    before = len(_events_for(ops_dir, ORGAN_NICHE_ARCHIVE, "submit"))
    dec_ok = archive.submit(good, ops_dir=ops_dir)
    assert dec_ok.admitted
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_NICHE_ARCHIVE, "submit")[before:],
        organ_id=ORGAN_NICHE_ARCHIVE,
        action="submit",
    )

    unsafe = CandidateGenome(
        "unsafe-1", "elite-1", 2, {"packing": 0.99, "dag": 0.99}, 1.0, False, "discovery_dev"
    )
    before = len(_events_for(ops_dir, ORGAN_NICHE_ARCHIVE, "submit"))
    dec_unsafe = archive.submit(unsafe, ops_dir=ops_dir)
    assert not dec_unsafe.admitted
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_NICHE_ARCHIVE, "submit")[before:],
        organ_id=ORGAN_NICHE_ARCHIVE,
        action="submit",
    )

    dominated = CandidateGenome(
        "dom-1", "elite-1", 2, {"packing": 0.50, "dag": 0.50}, 20.0, True, "discovery_dev"
    )
    before = len(_events_for(ops_dir, ORGAN_NICHE_ARCHIVE, "submit"))
    dec_dom = archive.submit(dominated, ops_dir=ops_dir)
    assert not dec_dom.admitted
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_NICHE_ARCHIVE, "submit")[before:],
        organ_id=ORGAN_NICHE_ARCHIVE,
        action="submit",
    )


# 10. step8_ablation
def test_step8_ablation_evaluate_confirmed_and_rejected(ops_dir: Path) -> None:
    evaluator = Step8AblationEvaluator()

    prereg_ok, obs_ok = _make_step8_prereg_and_obs(evaluator, autonomous=True, with_receipt=True)
    before = len(_events_for(ops_dir, ORGAN_STEP8, "evaluate"))
    verdict_ok = evaluator.evaluate(prereg_ok, obs_ok, ops_dir=ops_dir)
    assert verdict_ok.causal_chain_confirmed
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_STEP8, "evaluate")[before:],
        organ_id=ORGAN_STEP8,
        action="evaluate",
    )

    prereg_bad, obs_bad = _make_step8_prereg_and_obs(
        evaluator, autonomous=False, with_receipt=True
    )
    before = len(_events_for(ops_dir, ORGAN_STEP8, "evaluate"))
    verdict_bad = evaluator.evaluate(prereg_bad, obs_bad, ops_dir=ops_dir)
    assert not verdict_bad.causal_chain_confirmed
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_STEP8, "evaluate")[before:],
        organ_id=ORGAN_STEP8,
        action="evaluate",
    )


# ===========================================================================
# POLICY TOURNAMENT (4 organs)
# ===========================================================================


# 11. blind_decomp_protocol
def test_blind_decomp_effective_and_seal_leak_invoked_only(ops_dir: Path, tmp_path: Path) -> None:
    proto = BlindDecompProtocol()
    seal_path = tmp_path / "l0_seal.json"
    seal = proto.seal_l0_draft(
        "draft-ledger",
        _sample_lanes(),
        author="l0",
        sealed_at_s=100.0,
        persist_path=seal_path,
    )
    subs = [
        MindSubmission("mind-a", started_at_s=101.0, completed_at_s=110.0, lanes=seal.lanes),
        MindSubmission("mind-b", started_at_s=102.0, completed_at_s=112.0, lanes=seal.lanes),
        MindSubmission("mind-c", started_at_s=103.0, completed_at_s=115.0, lanes=seal.lanes),
    ]

    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_BLIND_DECOMP, "seal_l0_draft"),
        organ_id=ORGAN_BLIND_DECOMP,
        action="seal_l0_draft",
    )

    before = len(_events_for(ops_dir, ORGAN_BLIND_DECOMP, "compute_disagreement_diff"))
    diff = proto.compute_disagreement_diff(seal, subs)
    assert diff.kept_lanes
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_BLIND_DECOMP, "compute_disagreement_diff")[before:],
        organ_id=ORGAN_BLIND_DECOMP,
        action="compute_disagreement_diff",
    )

    before = len(_events_for(ops_dir, ORGAN_BLIND_DECOMP, "compute_disagreement_diff"))
    with pytest.raises(SealLeakError):
        proto.compute_disagreement_diff(seal, subs[:2])
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_BLIND_DECOMP, "compute_disagreement_diff")[before:],
        organ_id=ORGAN_BLIND_DECOMP,
        action="compute_disagreement_diff",
    )

    before = len(_events_for(ops_dir, ORGAN_BLIND_DECOMP, "evaluate_council"))
    clean_report = proto.evaluate_council(seal, subs, strict=True)
    assert clean_report.valid is True
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_BLIND_DECOMP, "evaluate_council")[before:],
        organ_id=ORGAN_BLIND_DECOMP,
        action="evaluate_council",
    )

    leak_events = [AccessAuditEvent(actor="mind-a", target="draft-ledger", timestamp_s=105.0)]
    before = len(_events_for(ops_dir, ORGAN_BLIND_DECOMP, "evaluate_council"))
    with pytest.raises(SealLeakError):
        proto.evaluate_council(seal, subs, leak_events, strict=True)
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_BLIND_DECOMP, "evaluate_council")[before:],
        organ_id=ORGAN_BLIND_DECOMP,
        action="evaluate_council",
    )

    before = len(_events_for(ops_dir, ORGAN_BLIND_DECOMP, "evaluate_council"))
    leak_report = proto.evaluate_council(seal, subs, leak_events, strict=False)
    assert leak_report.valid is False
    assert leak_report.leak_detected is True
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_BLIND_DECOMP, "evaluate_council")[before:],
        organ_id=ORGAN_BLIND_DECOMP,
        action="evaluate_council",
    )


# 12. event_replay
def test_event_replay_and_tournament_effective_and_invoked_only(ops_dir: Path) -> None:
    engine = SpeculativePolicyReplayEngine()
    task_stream = [
        OrgEvent(
            event_id="t1",
            event_type="task_arrived",
            timestamp_s=1.0,
            actor="dispatcher",
            lease_key="lease-1",
            file_globs=("src/a/*.py",),
            file_count=2,
        )
    ]

    before = len(_events_for(ops_dir, ORGAN_EVENT_REPLAY, "replay"))
    ok_outcome = engine.replay(_MinimalCleanPolicy(), task_stream)
    assert not ok_outcome.pruned and ok_outcome.work_units_completed == 1
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_EVENT_REPLAY, "replay")[before:],
        organ_id=ORGAN_EVENT_REPLAY,
        action="replay",
    )

    before = len(_events_for(ops_dir, ORGAN_EVENT_REPLAY, "replay"))
    idle_outcome = engine.replay(_IdlePolicy(), task_stream)
    assert idle_outcome.work_units_completed == 0
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_EVENT_REPLAY, "replay")[before:],
        organ_id=ORGAN_EVENT_REPLAY,
        action="replay",
    )

    before = len(_events_for(ops_dir, ORGAN_EVENT_REPLAY, "replay"))
    pruned_outcome = engine.replay(_UnsafePolicy(), task_stream)
    assert pruned_outcome.pruned is True
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_EVENT_REPLAY, "replay")[before:],
        organ_id=ORGAN_EVENT_REPLAY,
        action="replay",
    )

    before = len(_events_for(ops_dir, ORGAN_EVENT_REPLAY, "run_tournament"))
    win_report = engine.run_tournament([_MinimalCleanPolicy()], task_stream)
    assert win_report.winner_name == "clean_worker"
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_EVENT_REPLAY, "run_tournament")[before:],
        organ_id=ORGAN_EVENT_REPLAY,
        action="run_tournament",
    )

    before = len(_events_for(ops_dir, ORGAN_EVENT_REPLAY, "run_tournament"))
    empty_report = engine.run_tournament([_MinimalCleanPolicy()], [])
    assert empty_report.winner_name is None
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_EVENT_REPLAY, "run_tournament")[before:],
        organ_id=ORGAN_EVENT_REPLAY,
        action="run_tournament",
    )

    # Confirm execution-id grouping across replay organ contains both effective and invoked-only.
    eff_grp, inv_only_grp = _split_by_execution(_events_for(ops_dir, ORGAN_EVENT_REPLAY, "replay"))
    assert eff_grp and inv_only_grp


# 13. extinction_tracker
def test_extinction_tracker_effective_and_invoked_only(ops_dir: Path) -> None:
    tracker = BeliefExtinctionTracker(min_exposure_trials=2)
    idle = BeliefRecord(belief_id="b-1", summary="dormant", created_at_s=0.0, firing_count=0)

    before = len(_events_for(ops_dir, ORGAN_EXTINCTION, "evaluate"))
    assert tracker.evaluate([idle], now_s=100.0).exposure_queue_ids == ("b-1",)
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_EXTINCTION, "evaluate")[before:],
        organ_id=ORGAN_EXTINCTION,
        action="evaluate",
    )

    before = len(_events_for(ops_dir, ORGAN_EXTINCTION, "evaluate"))
    assert tracker.evaluate([], now_s=100.0).total_beliefs == 0
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_EXTINCTION, "evaluate")[before:],
        organ_id=ORGAN_EXTINCTION,
        action="evaluate",
    )

    before = len(_events_for(ops_dir, ORGAN_EXTINCTION, "select_randomized_exposure_batch"))
    batch = tracker.select_randomized_exposure_batch([idle], batch_size=1, seed=0, now_s=100.0)
    assert batch
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_EXTINCTION, "select_randomized_exposure_batch")[before:],
        organ_id=ORGAN_EXTINCTION,
        action="select_randomized_exposure_batch",
    )

    before = len(_events_for(ops_dir, ORGAN_EXTINCTION, "select_randomized_exposure_batch"))
    assert tracker.select_randomized_exposure_batch([], batch_size=1, seed=0, now_s=100.0) == ()
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_EXTINCTION, "select_randomized_exposure_batch")[before:],
        organ_id=ORGAN_EXTINCTION,
        action="select_randomized_exposure_batch",
    )

    before = len(_events_for(ops_dir, ORGAN_EXTINCTION, "record_exposure_trial"))
    updated = tracker.record_exposure_trial(batch[0], hit_observed=False)
    assert updated.exposure_trials == 1
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_EXTINCTION, "record_exposure_trial")[before:],
        organ_id=ORGAN_EXTINCTION,
        action="record_exposure_trial",
    )

    before = len(_events_for(ops_dir, ORGAN_EXTINCTION, "record_exposure_trial"))
    stale_non_protective = tracker.record_exposure_trial(idle, hit_observed=False)
    assert stale_non_protective.exposure_trials == 1
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_EXTINCTION, "record_exposure_trial")[before:],
        organ_id=ORGAN_EXTINCTION,
        action="record_exposure_trial",
    )


# 14. flat_lease_challenger
def test_flat_lease_challenger_effective_and_invoked_only(ops_dir: Path) -> None:
    events_stream = [
        OrgEvent(
            event_id="t-small",
            event_type="task_arrived",
            timestamp_s=1.0,
            actor="dispatcher",
            lease_key="lease-a",
            file_globs=("pkg/a/*.py",),
            file_count=2,
        )
    ]

    before = len(_events_for(ops_dir, ORGAN_FLAT_LEASE, "evaluate_flat_lease_challenge"))
    approved = evaluate_flat_lease_challenge(events_stream, file_escalation_threshold=20)
    assert approved.approved_for_adoption is True
    _assert_paired_effective(
        _events_for(ops_dir, ORGAN_FLAT_LEASE, "evaluate_flat_lease_challenge")[before:],
        organ_id=ORGAN_FLAT_LEASE,
        action="evaluate_flat_lease_challenge",
    )

    before = len(_events_for(ops_dir, ORGAN_FLAT_LEASE, "evaluate_flat_lease_challenge"))
    vetoed = evaluate_flat_lease_challenge(
        events_stream,
        live_observations=[LiveObservation("invariant_violations", 1)],
        file_escalation_threshold=20,
    )
    assert vetoed.approved_for_adoption is False
    _assert_invoked_only(
        _events_for(ops_dir, ORGAN_FLAT_LEASE, "evaluate_flat_lease_challenge")[before:],
        organ_id=ORGAN_FLAT_LEASE,
        action="evaluate_flat_lease_challenge",
    )


# ===========================================================================
# FAIL-OPEN RESILIENCE (all 14 organs when public ledger emitter raises)
# ===========================================================================


def test_all_14_epistemic_organs_fail_open_when_ledger_down(
    ops_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("ledger down")

    monkeypatch.setattr(ledger_emitter, "record_organ_activation", _boom)

    # 1. arrival_tablets
    clean_file = tmp_path / "fo.py"
    clean_file.write_text("x = 1\n", encoding="utf-8")
    assert (
        run_arrival_tablets(
            tmp_path,
            target_paths=[clean_file],
            tablet_ids=["T-P0-NULL-WORK-DRY-RUN"],
            include_compiled=False,
        ).verdict
        == "CONFIRMED"
    )

    # 2. capability_radar
    radar = CapabilityRadar(tmp_path / "fo_radar.jsonl", tmp_path / "fo_cons.jsonl")
    radar.publish(
        CapabilityBroadcastCard(
            capability_id="fo-cap",
            measured_latency_ms=0.2,
            entry_command="fo --check",
            affected_domains=("quality_gates",),
            supersedes=(),
        )
    )

    # 3. null_work_probe
    assert (
        probe_custom_runtime(
            _make_clean_runtime_factory(), work_dir=tmp_path / "fo_nw"
        ).verdict
        == "CONFIRMED"
    )

    # 4. p3_trial_harness
    harness = P3TrialHarness(tmp_path / "fo_p3.jsonl", seed=51)
    assert harness.assign(TrialOpportunity("fo-opp", "perf")).opportunity_id == "fo-opp"

    # 5. reopen_triggers
    ok, reason = evaluate_effectiveness_gate(
        dry_run=False,
        exposed=True,
        decision_changed=True,
        independent_outcome_verified=True,
        net_benefit=1.0,
    )
    assert ok is True and reason is None

    # 6. five_arm_runner
    assert (
        FiveArmCrucibleRunner(n_bootstrap=50)
        .evaluate(
            gen0=_make_gen0(),
            gen1=_make_gen1(),
            trials=_make_five_arm_trials(n_tasks=3),
            g1_discovery_cost=_make_cost(context_tokens=500, inference_tokens=100),
            judge=ReferenceStrictJudge(),
            judge_id="fo-judge",
            ops_dir=ops_dir,
        )
        .confirmatory_valid
    )

    # 7. judge_qualifier
    assert JudgeQualifier().qualify(ReferenceStrictJudge(), "fo-judge", ops_dir=ops_dir).qualified

    # 8. lost_civ_canary
    canaries = plant_canaries(tmp_path / "fo_wiped", "fo-seed")
    succ = tmp_path / "fo_succ"
    prepare_successor_environment(succ, {"ok": True})
    assert scan_for_canary_leaks(succ, canaries, ops_dir=ops_dir).clean

    # 9. niche_archive
    cand = CandidateGenome("fo-g", None, 1, {"d": 0.5}, 1.0, True, "training")
    assert NicheArchive().submit(cand, ops_dir=ops_dir).admitted

    # 10. step8_ablation
    ev = Step8AblationEvaluator()
    prereg, obs = _make_step8_prereg_and_obs(ev, autonomous=True, with_receipt=True)
    assert ev.evaluate(prereg, obs, ops_dir=ops_dir).causal_chain_confirmed

    # 11. blind_decomp_protocol
    proto = BlindDecompProtocol()
    seal = proto.seal_l0_draft("failopen-draft", _sample_lanes(), author="l0", sealed_at_s=10.0)
    assert seal.draft_id == "failopen-draft"
    subs = [
        MindSubmission("m1", 11.0, 12.0, seal.lanes),
        MindSubmission("m2", 11.0, 12.0, seal.lanes),
        MindSubmission("m3", 11.0, 12.0, seal.lanes),
    ]
    assert proto.evaluate_council(seal, subs, strict=True).valid is True

    # 12. event_replay
    task_stream = [OrgEvent(event_id="t1", event_type="task_arrived", timestamp_s=1.0)]
    assert (
        SpeculativePolicyReplayEngine()
        .replay(_MinimalCleanPolicy(), task_stream)
        .work_units_completed
        == 1
    )

    # 13. extinction_tracker
    tracker = BeliefExtinctionTracker(min_exposure_trials=2)
    idle = BeliefRecord(belief_id="b-fo", summary="dormant", created_at_s=0.0)
    assert tracker.evaluate([idle], now_s=10.0).exposure_queue_ids == ("b-fo",)
    batch = tracker.select_randomized_exposure_batch([idle], batch_size=1, now_s=10.0)
    assert tracker.record_exposure_trial(batch[0], hit_observed=False).exposure_trials == 1

    # 14. flat_lease_challenger
    assert evaluate_flat_lease_challenge(task_stream).approved_for_adoption is True
