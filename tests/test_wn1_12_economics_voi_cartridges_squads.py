"""Behavioral & telemetry wiring tests for WN1-12:
fractalpus.economics, fractalpus.voi_planner, fractalpus.cartridges, fractalpus.squads.

Verifies real runtime behavior and isolated FRACTALPUS_OPS_DIR capability_ledger.jsonl
emission (paired invoked + effective rows, DecisionContractV1, DecisionEffectV1,
provenance == "live_execution", zero downgraded rows) without private helper monkeypatching
or literal collection-length pins.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import fractalpus.economics as economics
from fractalpus.cartridges import __main__ as cartridges_cli
from fractalpus.cartridges.composer import (
    compose_cartridges,
    import_cartridge,
    list_cartridges,
)
from fractalpus.cartridges.packager import (
    export_cartridge,
    scrub_structure,
    sign_cartridge,
)
from fractalpus.cartridges.verifier import (
    flush_verifier_telemetry,
    replay_ast_witnesses,
    verify_cartridge,
)
from fractalpus.economics import (
    ActiveLease,
    BidScore,
    ConflictCone,
    ContinuousAuctionScheduler,
    HostResourceTelemetry,
    TaskBid,
    bid_from_dict,
    estimate_bid_jev_overhead_usd,
    globs_overlap,
    lease_to_dict,
    refine_bid_urgency_with_jev,
    score_to_dict,
    symbols_overlap,
    telemetry_from_dict,
)
from fractalpus.economics import auction_scheduler
from fractalpus.economics.cage_cal import (
    CommunicationEdge,
    LedgerReplayEntry,
    VoterRecord,
    build_debiased_quorum_ballot,
    debias_communication_graph,
    evaluate_apsm_round,
    replay_debate_ledger,
    score_speculative_candidates,
)
from fractalpus.economics.pareto_bandit import (
    ArmSpec,
    ParetoBandit,
    TraceStep,
    TradeoffVector,
    replay_nonstationary_trace,
)
from fractalpus.economics.swe_search import SpeculativeBranch, SpeculativeTreeSearch
from fractalpus.octopus_ledger.emitter import read_ledger_events
from fractalpus.proof_carrying_capsules import CapsuleKeyring
from fractalpus.specialization import SpecializationStore
from fractalpus.squads.catalog import (
    list_speciated_squads,
    match_lane_to_speciated_squad,
)
from fractalpus.squads.speciation_engine import (
    SpeciationEngine,
    resolve_squad_for_task,
    run_speciation_cycle,
)
from fractalpus.voi_planner.allocator import ScoutTarget, VoIScoutAllocator
from fractalpus.voi_planner.benchmark import run_voi_compute_benchmark
from fractalpus.voi_planner.manifest_compiler import (
    compile_voi_scout_manifest,
    run_stage1_voi_scouting,
)
from fractalpus.voi_planner.token_accounting import count_tokens_exact


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_ops_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "ops") -> Path:
    ops = tmp_path / name
    ops.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops))
    return ops


def _events_for_organ(
    ops_dir: Path,
    organ_id: str,
    *,
    action: str | None = None,
    phase: str | None = None,
) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    for ev in read_ledger_events(ops_dir=ops_dir):
        if ev.get("organ_id") != organ_id:
            continue
        detail = ev.get("detail") if isinstance(ev.get("detail"), dict) else {}
        if action is not None and detail.get("action") != action:
            continue
        if phase is not None and ev.get("phase") != phase:
            continue
        matched.append(ev)
    return matched


def _assert_zero_crashes(
    events: list[dict[str, Any]],
    *,
    organ_id: str,
    label: str,
) -> None:
    for ev in events:
        detail = ev.get("detail") if isinstance(ev.get("detail"), dict) else {}
        effect = detail.get("decision_effect")
        if isinstance(effect, dict):
            assert effect.get("crash_count", 0) == 0, (
                f"unexpected crash_count on {organ_id} ({label}): {effect}"
            )
        gate_failures = detail.get("gate_failures") or []
        assert not any("execution_crash_detected" in str(g) for g in gate_failures), (
            f"execution_crash_detected in gate_failures for {organ_id} ({label}): {gate_failures}"
        )


def _assert_invoked_no_delta(
    events: list[dict[str, Any]],
    *,
    organ_id: str,
    label: str,
    expected_provenance: str = "live_execution",
) -> list[dict[str, Any]]:
    invoked = [e for e in events if e.get("event_type") == "invoked"]
    assert invoked, f"expected invoked row for {organ_id} ({label}), got {events}"
    effective_exec_ids = {
        str(e.get("execution_id") or "")
        for e in events
        if e.get("event_type") == "effective"
    }
    matched: list[dict[str, Any]] = []
    for inv in invoked:
        exec_id = str(inv.get("execution_id") or "")
        assert exec_id not in effective_exec_ids, (
            f"unexpected effective row for no-delta {organ_id} ({label}): {exec_id}"
        )
        assert inv.get("provenance") == expected_provenance
        inv_detail = inv.get("detail") or {}
        assert inv_detail.get("decision_effect_state") == "INVOKED"
        assert inv_detail.get("operational_credit") == 0.0
        effect = inv_detail.get("decision_effect")
        assert isinstance(effect, dict)
        assert effect.get("claimed_state") == "INVOKED"
        assert effect.get("provenance") == expected_provenance
        assert effect.get("crash_count") == 0
        delta = effect.get("behavioral_delta")
        assert isinstance(delta, dict)
        assert delta.get("changed") is False
        matched.append(inv)
    _assert_zero_crashes(events, organ_id=organ_id, label=label)
    return matched


def _assert_synthetic_provenance(
    events: list[dict[str, Any]],
    *,
    organ_id: str,
    label: str,
    expected_surface: str | None = None,
    expected_event: str | None = None,
) -> list[dict[str, Any]]:
    invoked = [e for e in events if e.get("event_type") == "invoked"]
    effective = [e for e in events if e.get("event_type") == "effective"]
    assert invoked, f"expected synthetic invoked row for {organ_id} ({label}), got {events}"
    assert not effective, (
        f"synthetic_test execution must not emit effective rows for {organ_id} ({label}): {effective}"
    )
    for inv in invoked:
        assert inv.get("provenance") == "synthetic_test", (
            f"expected synthetic_test provenance for {organ_id} ({label}), got {inv.get('provenance')!r}"
        )
        detail = inv.get("detail") or {}
        assert detail.get("decision_effect_state") == "INVOKED"
        assert detail.get("operational_credit") == 0.0
        effect = detail.get("decision_effect")
        assert isinstance(effect, dict)
        assert effect.get("provenance") == "synthetic_test"
        assert effect.get("crash_count") == 0
        contract = detail.get("decision_contract")
        assert isinstance(contract, dict)
        assert contract.get("schema_version") == "DecisionContractV1"
        assert contract.get("producer_id") == organ_id
        if expected_surface is not None:
            assert detail.get("surface") == expected_surface
            assert contract.get("surface") == expected_surface
        if expected_event is not None:
            assert detail.get("event") == expected_event
            assert contract.get("event") == expected_event
    _assert_zero_crashes(events, organ_id=organ_id, label=label)
    return invoked


def _assert_paired_effective(
    events: list[dict[str, Any]],
    *,
    organ_id: str,
    label: str,
    expected_surface: str | None = None,
    expected_event: str | None = None,
    allow_extra_no_delta_invoked: bool = False,
) -> list[dict[str, Any]]:
    invoked = [e for e in events if e.get("event_type") == "invoked"]
    effective = [e for e in events if e.get("event_type") == "effective"]
    assert invoked, f"expected invoked row for {organ_id} ({label}), got {events}"
    assert effective, f"expected effective row for {organ_id} ({label}), got {events}"

    inv_by_exec = {
        str(e.get("execution_id") or ""): e for e in invoked if e.get("execution_id")
    }
    paired_eff: list[dict[str, Any]] = []
    for eff in effective:
        exec_id = str(eff.get("execution_id") or "")
        assert exec_id, f"missing execution_id on effective row for {organ_id} ({label})"
        assert exec_id in inv_by_exec, (
            f"effective row {exec_id} missing matching invoked row for {organ_id} ({label})"
        )
        inv = inv_by_exec[exec_id]
        assert eff.get("provenance") == "live_execution"
        assert inv.get("provenance") == "live_execution"

        eff_detail = eff.get("detail") or {}
        inv_detail = inv.get("detail") or {}
        assert eff_detail.get("decision_effect_state") == "EFFECTIVE"
        assert eff_detail.get("operational_credit") == 1.0
        assert not eff_detail.get("gate_failures"), (
            f"unexpected gate_failures for {organ_id} ({label}): {eff_detail.get('gate_failures')}"
        )

        contract = eff_detail.get("decision_contract")
        assert isinstance(contract, dict)
        assert contract.get("schema_version") == "DecisionContractV1"
        assert contract.get("producer_id") == organ_id
        assert contract.get("identified_consumer")
        assert contract.get("activation_mechanism")
        assert contract.get("default_on") is True

        effect = eff_detail.get("decision_effect")
        assert isinstance(effect, dict)
        assert effect.get("schema_version") == "DecisionEffectV1"
        assert effect.get("producer_id") == organ_id
        assert effect.get("claimed_state") == "EFFECTIVE"
        assert effect.get("provenance") == "live_execution"
        assert effect.get("crash_count") == 0
        delta = effect.get("behavioral_delta")
        assert isinstance(delta, dict)
        assert delta.get("changed") is True
        assert delta.get("receipt_id")
        assert delta.get("before") != delta.get("after"), (
            f"behavioral_delta before==after for {organ_id} ({label}): {delta}"
        )

        assert inv_detail.get("operational_credit") == 0.0
        assert inv_detail.get("decision_effect_state") == "INVOKED"

        if expected_surface is not None:
            assert eff_detail.get("surface") == expected_surface
            assert contract.get("surface") == expected_surface
        if expected_event is not None:
            assert eff_detail.get("event") == expected_event
            assert contract.get("event") == expected_event
        paired_eff.append(eff)

    # Confirm zero downgraded invoked rows on these positive executions (unless
    # caller explicitly allows additional honest no-delta INVOKED rows).
    paired_exec_ids = {str(e.get("execution_id")) for e in paired_eff}
    unpaired = [eid for eid in inv_by_exec if eid not in paired_exec_ids]
    if allow_extra_no_delta_invoked:
        for eid in unpaired:
            inv = inv_by_exec[eid]
            inv_detail = inv.get("detail") or {}
            effect = inv_detail.get("decision_effect") or {}
            assert effect.get("claimed_state") == "INVOKED", (
                f"unexpected downgraded claimed_state for {organ_id} ({label}): {effect}"
            )
            assert effect.get("crash_count") == 0, (
                f"unexpected crash_count on extra invoked row for {organ_id} ({label}): {effect}"
            )
            delta = effect.get("behavioral_delta") or {}
            assert delta.get("changed") is False, (
                f"extra invoked row claimed changed=True for {organ_id} ({label}): {delta}"
            )
        _assert_zero_crashes(events, organ_id=organ_id, label=label)
    else:
        assert not unpaired, (
            f"found unpaired/downgraded invoked rows for {organ_id} ({label}): {unpaired}"
        )
    return paired_eff


def _make_fake_secret_token() -> str:
    return "s" + "k" + "-" + "proj-" + ("AbCdEf1234567890" * 2)


def _make_fake_hmac_secret() -> str:
    return "unit-" + "test-" + "hmac-" + "key-" + "material-987654"


def _make_sample_repo(repo_root: Path) -> Path:
    repo_root.mkdir(parents=True, exist_ok=True)
    spec_dir = repo_root / ".ops" / "specialization"
    spec_dir.mkdir(parents=True, exist_ok=True)
    probes_dir = repo_root / ".ops" / "probes"
    probes_dir.mkdir(parents=True, exist_ok=True)
    scripts_dir = repo_root / ".ops" / "smartscripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)

    overlay = {
        "schema_version": "1.0",
        "overlay_id": "python-testing-overlay",
        "base_role": "verifier",
        "instructions_delta": "Run targeted pytest checks and report exact exit codes.",
        "domain_tags": ["python", "pytest"],
        "score": 0.9,
        "evidence_count": 4,
    }
    (spec_dir / "overlays.jsonl").write_text(json.dumps(overlay) + "\n", encoding="utf-8")

    smartscript = {
        "schema_version": "1.0",
        "name": "verify-python-unit",
        "description": "Execute pytest on targeted test modules.",
        "steps": [{"id": "run_pytest", "command": "python -m pytest -q"}],
        "score": 0.85,
    }
    (scripts_dir / "verify_python.json").write_text(
        json.dumps(smartscript, indent=2), encoding="utf-8"
    )

    probe = {
        "schema_version": "1.0",
        "probe_id": "probe-no-empty-output",
        "title": "Verify non-empty verification receipt",
        "kind": "invariant",
        "check": "output_non_empty",
    }
    (spec_dir / "probes.jsonl").write_text(json.dumps(probe) + "\n", encoding="utf-8")
    return repo_root


def _make_source_repo(repo_root: Path) -> list[Path]:
    repo_root.mkdir(parents=True, exist_ok=True)
    (repo_root / "core").mkdir(parents=True, exist_ok=True)
    core_a = repo_root / "core" / "hub.py"
    core_a.write_text(
        "def dispatch(items):\n"
        "    return [transform(x) for x in items if x is not None]\n\n"
        "def transform(value):\n"
        "    return value * 2 if isinstance(value, int) else str(value)\n",
        encoding="utf-8",
    )
    leaf_b = repo_root / "core" / "helper.py"
    leaf_b.write_text(
        "from core.hub import dispatch\n\n"
        "def run_all(batch):\n"
        "    return dispatch(batch)\n",
        encoding="utf-8",
    )
    leaf_c = repo_root / "core" / "constants.py"
    leaf_c.write_text("DEFAULT_LABEL = 'alpha'\n", encoding="utf-8")
    return [core_a, leaf_b, leaf_c]


# ---------------------------------------------------------------------------
# 1. fractalpus.economics
# ---------------------------------------------------------------------------


def test_economics_reexports_and_auction_scheduler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops = _make_ops_dir(tmp_path, monkeypatch, "ops_auction")
    organ = "fractalpus.economics.auction_scheduler"

    # Re-exports resolve to canonical objects in auction_scheduler.
    expected_reexports = {
        "ActiveLease": ActiveLease,
        "BidScore": BidScore,
        "ConflictCone": ConflictCone,
        "ContinuousAuctionScheduler": ContinuousAuctionScheduler,
        "HostResourceTelemetry": HostResourceTelemetry,
        "TaskBid": TaskBid,
        "bid_from_dict": bid_from_dict,
        "estimate_bid_jev_overhead_usd": estimate_bid_jev_overhead_usd,
        "globs_overlap": globs_overlap,
        "lease_to_dict": lease_to_dict,
        "refine_bid_urgency_with_jev": refine_bid_urgency_with_jev,
        "score_to_dict": score_to_dict,
        "symbols_overlap": symbols_overlap,
        "telemetry_from_dict": telemetry_from_dict,
    }
    for name, obj in expected_reexports.items():
        assert hasattr(economics, name)
        assert getattr(economics, name) is obj
        assert getattr(auction_scheduler, name) is obj

    assert globs_overlap("src/*.py", "src/app.py") is True
    assert globs_overlap("src/*.py", "src/*.md") is False
    assert symbols_overlap("Foo.bar", "Foo.bar") is True
    assert symbols_overlap("Foo.bar", "Baz.qux") is False

    sched = ContinuousAuctionScheduler()
    sched.submit_bid(
        TaskBid(
            task_id="task-a",
            expected_value=10.0,
            estimated_cost_usd=0.05,
            conflict_cone=ConflictCone(owned_globs=("pkg/a.py",), ast_symbols=("alpha",)),
            priority=2.0,
        )
    )
    sched.submit_bid(
        TaskBid(
            task_id="task-b",
            expected_value=8.0,
            estimated_cost_usd=0.05,
            conflict_cone=ConflictCone(owned_globs=("pkg/a.py",), ast_symbols=("alpha",)),
            priority=1.0,
        )
    )
    sched.submit_bid(
        TaskBid(
            task_id="task-c",
            expected_value=6.0,
            estimated_cost_usd=0.04,
            conflict_cone=ConflictCone(owned_globs=("pkg/c.py",), ast_symbols=("gamma",)),
            priority=1.0,
        )
    )
    telemetry = HostResourceTelemetry(free_ram_gb=16.0, cpu_headroom_pct=80.0)

    first = sched.claim_next(telemetry)
    assert isinstance(first, ActiveLease)
    assert first.task_id == "task-a"

    # Releasing and requeueing task-a makes it claimable again; clear_batch claims disjoint tasks.
    assert sched.release_lease("task-a", completed=False, requeue=True) is True
    assert sched.release_lease("missing-task") is False

    claimed = sched.clear_batch(telemetry)
    claimed_ids = {lease.task_id for lease in claimed}
    assert "task-a" in claimed_ids
    assert "task-c" in claimed_ids
    assert "task-b" not in claimed_ids  # conflicts on pkg/a.py with task-a

    for task_id in claimed_ids:
        assert sched.release_lease(task_id, completed=True) is True

    # Remaining blocked task-b is now claimable!
    last = sched.claim_next(telemetry)
    assert last is not None and last.task_id == "task-b"

    # Verify telemetry on isolated ledger (all claim_next / release_lease calls above were effective).
    _assert_paired_effective(
        _events_for_organ(ops, organ, action="release_lease"),
        organ_id=organ,
        label="release_lease",
    )
    claim_events = _events_for_organ(ops, organ, action="claim_next")
    assert any(e.get("event_type") == "effective" for e in claim_events)
    clear_events = _events_for_organ(ops, organ, action="clear_batch")
    _assert_paired_effective(clear_events, organ_id=organ, label="clear_batch")


def test_economics_cage_cal_behavioral_and_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops = _make_ops_dir(tmp_path, monkeypatch, "ops_cage_cal")
    organ = "fractalpus.economics.cage_cal"

    voters = [
        VoterRecord(
            voter_id="v1",
            pre_vote="branch_a",
            pre_confidence=0.8,
            post_vote="branch_a",
            post_confidence=0.85,
            model_family="alpha-1",
            rationale="strong invariants",
            evidence_refs=("file:a.py:10",),
        ),
        VoterRecord(
            voter_id="v2",
            pre_vote="branch_b",
            pre_confidence=0.65,
            post_vote="branch_a",
            post_confidence=0.9,
            model_family="beta-1",
            rationale="adopted branch_a after reading v1",
            evidence_refs=(),
        ),
        VoterRecord(
            voter_id="v3",
            pre_vote="branch_a",
            pre_confidence=0.75,
            post_vote="branch_a",
            post_confidence=0.8,
            model_family="gamma-1",
            rationale="independent check passed",
            evidence_refs=("file:a.py:22",),
        ),
    ]
    edges = [
        CommunicationEdge(
            speaker="v1",
            listener="v2",
            influence_weight=0.9,
            message="branch_a looks cleaner",
        )
    ]

    debiased = debias_communication_graph(voters, edges, use_jev=False)
    assert debiased.debiased_winner == "branch_a"
    assert "v2" in debiased.sycophantic_voters
    assert debiased.voter_weights["v2"] < debiased.voter_weights["v1"]

    ballot, quorum = build_debiased_quorum_ballot(
        debiased, voters, min_voters=2, require_diverse_models=True
    )
    assert ballot is not None
    assert quorum.winner == "branch_a"

    apsm = evaluate_apsm_round(voters, "branch_a", audit_propensity=0.8)
    assert apsm.audited_outcome == "branch_a"
    assert all(vid in apsm.pivot_scores for vid in ("v1", "v2", "v3"))

    scored_seq = score_speculative_candidates(voters, edges, use_jev=False)
    assert scored_seq["winner_branch_id"] == "branch_a"
    assert scored_seq["winner_probability"] > 0.0
    assert scored_seq["debiased_ranking"]

    scored_map = score_speculative_candidates(
        {
            "branch_a": [
                VoterRecord("m1", "approve", 0.8, "approve", 0.9, "fam_a", evidence_refs=("e1",)),
                VoterRecord("m2", "approve", 0.75, "approve", 0.85, "fam_b", evidence_refs=("e2",)),
            ],
            "branch_b": [
                VoterRecord("m1", "reject", 0.7, "reject", 0.8, "fam_a"),
            ],
        },
        use_jev=False,
    )
    assert scored_map["winner_branch_id"] == "branch_a"

    for action in (
        "debias_communication_graph",
        "build_debiased_quorum_ballot",
        "evaluate_apsm_round",
        "score_speculative_candidates",
    ):
        _assert_paired_effective(
            _events_for_organ(ops, organ, action=action),
            organ_id=organ,
            label=action,
        )


def test_economics_pareto_bandit_and_swe_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops = _make_ops_dir(tmp_path, monkeypatch, "ops_bandit_swe")

    bandit = ParetoBandit(
        [
            ArmSpec("fast_cheap", initial_cost_usd=0.005, initial_latency_ms=120.0),
            ArmSpec("slow_expensive", initial_cost_usd=0.04, initial_latency_ms=900.0),
        ],
        target_budget_per_step=0.015,
        tradeoff_vector=TradeoffVector(w_quality=0.6, w_cost=0.25, w_latency=0.15),
    )
    decision = bandit.select_arm()
    assert decision.arm_id in {"fast_cheap", "slow_expensive"}

    bandit.update("fast_cheap", direct_reward=0.92, cost_usd=0.005, latency_ms=120.0)
    bandit.update("slow_expensive", direct_reward=0.45, cost_usd=0.04, latency_ms=900.0)
    assert bandit.total_steps == 2
    assert bandit.select_arm().arm_id == "fast_cheap"

    bandit_organ = "fractalpus.economics.pareto_bandit"
    _assert_paired_effective(
        _events_for_organ(ops, bandit_organ, action="select_arm"),
        organ_id=bandit_organ,
        label="select_arm",
    )
    _assert_paired_effective(
        _events_for_organ(ops, bandit_organ, action="update"),
        organ_id=bandit_organ,
        label="update",
    )

    branches = [
        SpeculativeBranch(
            branch_id="b_win",
            strategy_name="minimal_patch",
            owned_globs=("mod_a/file.py",),
            worktree_branch="wt/b_win",
            estimated_tokens_per_step=800,
            estimated_usd_per_step=0.006,
            estimated_latency_ms=200.0,
            prior_quality=0.8,
        ),
        SpeculativeBranch(
            branch_id="b_dom",
            strategy_name="heavy_rewrite",
            owned_globs=("mod_b/file.py",),
            worktree_branch="wt/b_dom",
            estimated_tokens_per_step=3000,
            estimated_usd_per_step=0.05,
            estimated_latency_ms=1200.0,
            prior_quality=0.35,
        ),
    ]

    def _eval_step(branch: SpeculativeBranch, step: int) -> dict[str, Any]:
        if branch.branch_id == "b_win":
            return {"quality": 0.95, "cost_usd": 0.005, "latency_ms": 180.0}
        return {"quality": 0.25, "cost_usd": 0.05, "latency_ms": 1200.0}

    def _vote(
        finalists: Any, _metrics: Any
    ) -> tuple[list[VoterRecord], list[CommunicationEdge]]:
        top = finalists[0].branch_id
        return (
            [
                VoterRecord("j1", top, 0.9, top, 0.92, "fam_1", evidence_refs=("r1",)),
                VoterRecord("j2", top, 0.85, top, 0.88, "fam_2", evidence_refs=("r2",)),
            ],
            [],
        )

    search = SpeculativeTreeSearch(
        max_depth=4,
        min_steps_before_prune=2,
        target_budget_per_step=0.015,
        prune_quality_margin=0.08,
    )
    report = search.run_race(
        task_id="race-wn1-12",
        candidate_branches=branches,
        uncertainty={"uncertainty": 0.8, "should_fork": True, "recommended_fork_k": 2},
        step_evaluator=_eval_step,
        vote_provider=_vote,
        use_jev=False,
    )
    assert report.winner_branch_id == "b_win"
    assert report.pruned_branch_ids
    assert report.tokens_saved_by_pruning > 0
    assert report.quorum_summary.get("winner_branch_id") == "b_win"

    swe_organ = "fractalpus.economics.swe_search"
    _assert_synthetic_provenance(
        _events_for_organ(ops, swe_organ, action="prune_branch"),
        organ_id=swe_organ,
        label="prune_branch_offline",
    )
    _assert_synthetic_provenance(
        _events_for_organ(ops, swe_organ, action="run_race"),
        organ_id=swe_organ,
        label="run_race_offline",
    )


# ---------------------------------------------------------------------------
# 2. fractalpus.voi_planner
# ---------------------------------------------------------------------------


def test_voi_planner_allocator_and_active_inference_blueprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops = _make_ops_dir(tmp_path, monkeypatch, "ops_voi_alloc")
    organ = "fractalpus.voi_planner.allocator"

    targets = [
        ScoutTarget(
            target_id="core/hub.py",
            path_or_topic="core/hub.py",
            prior_risk_prob=0.5,
            impact_weight=2.5,
            estimated_tokens=400,
            estimated_seconds=1.0,
            neighbors=("core/helper.py",),
        ),
        ScoutTarget(
            target_id="core/helper.py",
            path_or_topic="core/helper.py",
            prior_risk_prob=0.45,
            impact_weight=1.2,
            estimated_tokens=500,
            estimated_seconds=1.5,
            neighbors=("core/hub.py",),
        ),
    ]
    allocator = VoIScoutAllocator(targets, use_jev=False)
    batch = allocator.select_next_batch(budget_tokens=1000)
    assert batch.selected
    assert batch.should_stop is False

    loop_res = allocator.run_active_inference_loop(
        lambda tgt: (0.85 if "hub" in tgt.target_id else 0.2, 0.9),
        budget_tokens=1200,
        critical_target_ids=("core/hub.py",),
    )
    assert "core/hub.py" in loop_res.scouted_target_ids
    assert loop_res.stopping_receipt.stopped is True
    assert loop_res.stopping_receipt.dependency_recall == 1.0

    # Verify Sovereign 209-Mind blueprint surface/event & paired 2-event telemetry.
    # The final stopping round inside run_active_inference_loop honestly emits
    # a no-delta INVOKED row (selected=0, changed=False, crash_count=0).
    _assert_paired_effective(
        _events_for_organ(ops, organ, action="select_next_batch"),
        organ_id=organ,
        label="select_next_batch",
        expected_surface="pre_tool_use",
        expected_event="voi_scout_allocation_decision",
        allow_extra_no_delta_invoked=True,
    )
    _assert_paired_effective(
        _events_for_organ(ops, organ, action="run_active_inference_loop"),
        organ_id=organ,
        label="run_active_inference_loop",
        expected_surface="pre_tool_use",
        expected_event="voi_scout_allocation_decision",
    )


def test_voi_planner_benchmark_blueprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops = _make_ops_dir(tmp_path, monkeypatch, "ops_voi_bench")
    organ = "fractalpus.voi_planner.benchmark"

    report = run_voi_compute_benchmark(num_tasks=2, seed=7)
    assert report.num_tasks == 2
    assert report.tasks
    assert report.total_baseline_tokens > 0

    _assert_synthetic_provenance(
        _events_for_organ(ops, organ),
        organ_id=organ,
        label="run_voi_compute_benchmark",
        expected_surface="cli_status",
        expected_event="voi_planner.benchmark.compute_report_emitted",
    )


def test_voi_planner_manifest_compiler_and_token_accounting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops = _make_ops_dir(tmp_path, monkeypatch, "ops_voi_manifest")
    repo = tmp_path / "src_repo"
    files = _make_source_repo(repo)

    count, method = count_tokens_exact("def compute_signal(alpha, beta): return alpha + beta\n")
    assert count > 0
    assert method in {"tiktoken_cl100k_base", "deterministic_bpe_proxy"}

    manifest = compile_voi_scout_manifest(
        repo,
        paths=files,
        parent_cid="cid-parent-voi",
        epic_issue=2841,
        use_jev=False,
    )
    assert manifest["parallelism_mode"] == "unlimited"
    assert manifest["conversations"]

    stage1 = run_stage1_voi_scouting(
        repo,
        target_files=files,
        epic_description="Verify hub routing invariants",
        epic_issue="#2841",
        use_jev=False,
    )
    assert stage1["total_candidate_count"] == len(files)
    assert stage1["stopping_receipt"]["stop_reason"] in {
        "all_targets_selected",
        "marginal_voi_below_cost",
        "budget_exhausted",
    }

    tok_organ = "fractalpus.voi_planner.token_accounting"
    _assert_paired_effective(
        _events_for_organ(ops, tok_organ, action="count_tokens_exact"),
        organ_id=tok_organ,
        label="count_tokens_exact",
    )
    mc_organ = "fractalpus.voi_planner.manifest_compiler"
    _assert_paired_effective(
        _events_for_organ(ops, mc_organ, action="compile_voi_scout_manifest"),
        organ_id=mc_organ,
        label="compile_voi_scout_manifest",
    )
    _assert_paired_effective(
        _events_for_organ(ops, mc_organ, action="run_stage1_voi_scouting"),
        organ_id=mc_organ,
        label="run_stage1_voi_scouting",
    )


# ---------------------------------------------------------------------------
# 3. fractalpus.cartridges
# ---------------------------------------------------------------------------


def test_cartridges_packager_verifier_composer_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ops = _make_ops_dir(tmp_path, monkeypatch, "ops_cartridges")
    repo_a = _make_sample_repo(tmp_path / "repo_a")
    repo_b = _make_sample_repo(tmp_path / "repo_b")
    target_repo = tmp_path / "target_repo"
    target_repo.mkdir(parents=True, exist_ok=True)

    # scrub_structure redacts fake credentials while keeping safe fields.
    fake_secret = _make_fake_secret_token()
    scrubbed, scrub_report = scrub_structure({"note": f"key={fake_secret}", "safe": "ok"})
    assert fake_secret not in json.dumps(scrubbed)
    assert scrubbed["safe"] == "ok"
    assert scrub_report.redactions_count >= 1

    # Sign + export + verify with AST witness replay.
    keyring = CapsuleKeyring(hmac_keys={"k1": _make_fake_hmac_secret()})
    witness = {
        "name": "double_plus_one",
        "ast": {
            "op": "add",
            "args": [
                {"op": "mul", "args": [{"op": "var", "name": "x"}, {"op": "const", "value": 2}]},
                {"op": "const", "value": 1},
            ],
        },
        "golden_vectors": [
            {"inputs": {"x": 3}, "expected": 7},
            {"inputs": {"x": 0}, "expected": 1},
        ],
    }
    witness_ok, witness_violations = replay_ast_witnesses([witness])
    assert witness_ok is True
    assert witness_violations == []

    bundle_a = tmp_path / "a.fractalpus-cartridge.json"
    cart_a = export_cartridge(
        repo_a,
        bundle_a,
        name="cart-a",
        keyring=keyring,
        key_id="k1",
        attach_merkle=True,
        ast_witnesses=[witness],
    )
    assert bundle_a.is_file()
    resigned = sign_cartridge(cart_a, keyring, "k1")
    assert resigned.signature is not None

    verified = verify_cartridge(
        bundle_a,
        keyring=keyring,
        require_signature=True,
        require_merkle_proof=True,
    )
    assert verified.ok is True
    assert verified.signature_valid is True
    assert verified.merkle_valid is True
    assert verified.witness_replay_ok is True

    # Compose two cartridges and import into a clean target repo.
    bundle_b = tmp_path / "b.fractalpus-cartridge.json"
    export_cartridge(repo_b, bundle_b, name="cart-b")
    composed_path = tmp_path / "composed.fractalpus-cartridge.json"
    composed = compose_cartridges(
        [bundle_a, bundle_b],
        composed_path,
        name="cart-composed",
        keyring=keyring,
    )
    assert composed_path.is_file()
    assert composed.bundle_sha256

    imp_report = import_cartridge(composed_path, target_repo, strategy="union")
    assert imp_report.ok is True
    assert imp_report.overlays_added >= 1

    listed = list_cartridges(repo_root=target_repo, search_dir=tmp_path)
    assert listed["imported"]
    assert listed["discovered"]

    # CLI dispatch (list + verify) via __main__.main
    rc_list = cartridges_cli.main(
        ["list", "--repo", str(target_repo), "--dir", str(tmp_path), "--json"]
    )
    assert rc_list == 0
    list_payload = json.loads(capsys.readouterr().out)
    assert list_payload["imported"]

    keyring_path = tmp_path / "keyring.json"
    keyring_path.write_text(
        json.dumps({"hmac_keys": {"k1": _make_fake_hmac_secret()}}), encoding="utf-8"
    )
    rc_verify = cartridges_cli.main(
        [
            "verify",
            str(bundle_a),
            "--keyring-json",
            str(keyring_path),
            "--require-signature",
            "--require-merkle",
            "--json",
        ]
    )
    assert rc_verify == 0
    verify_payload = json.loads(capsys.readouterr().out)
    assert verify_payload["ok"] is True

    # Direct scrub_structure redacted a fake secret (paired EFFECTIVE), while
    # internal zero-redaction scrubs during export/compose honestly emit INVOKED.
    _assert_paired_effective(
        _events_for_organ(ops, "fractalpus.cartridges.packager", action="scrub_structure"),
        organ_id="fractalpus.cartridges.packager",
        label="scrub_structure",
        allow_extra_no_delta_invoked=True,
    )
    # export_cartridge signed cart_a (unsigned -> signed, paired EFFECTIVE);
    # the explicit sign_cartridge(cart_a, keyring, "k1") call is an identical
    # re-sign and honestly emits an extra no-delta INVOKED row.
    _assert_paired_effective(
        _events_for_organ(ops, "fractalpus.cartridges.packager", action="sign_cartridge"),
        organ_id="fractalpus.cartridges.packager",
        label="sign_cartridge_plus_identical_resign",
        allow_extra_no_delta_invoked=True,
    )

    assert flush_verifier_telemetry()
    for organ, action in (
        ("fractalpus.cartridges.packager", "export_cartridge"),
        ("fractalpus.cartridges.verifier", "replay_ast_witnesses"),
        ("fractalpus.cartridges.verifier", "verify_cartridge"),
        ("fractalpus.cartridges.composer", "compose_cartridges"),
        ("fractalpus.cartridges.composer", "import_cartridge"),
        ("fractalpus.cartridges.composer", "list_cartridges"),
        ("fractalpus.cartridges.cli", "cli:list"),
        ("fractalpus.cartridges.cli", "cli:verify"),
    ):
        _assert_paired_effective(
            _events_for_organ(ops, organ, action=action),
            organ_id=organ,
            label=action,
        )


# ---------------------------------------------------------------------------
# 4. fractalpus.squads
# ---------------------------------------------------------------------------


def test_squads_catalog_and_speciation_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops = _make_ops_dir(tmp_path, monkeypatch, "ops_squads")
    repo = tmp_path / "squad_repo"
    spec_dir = repo / ".ops" / "specialization"
    spec_dir.mkdir(parents=True, exist_ok=True)
    (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")

    # Catalog listing & lane matching.
    squads = list_speciated_squads()
    assert squads
    assert any(s.get("squad_id") == "polyglot-swe-squad" for s in squads)

    matched = match_lane_to_speciated_squad(
        repo,
        lane_title="Add pytest behavioral verification for python module",
        lane_files=["tests/test_sample.py"],
        owned_globs=["tests/test_sample.py"],
        repo_stack=["python"],
    )
    assert matched["firewall_allowed"] is True
    assert matched["squad_id"]

    # SpeciationEngine lifecycle + run_speciation_cycle + resolve_squad_for_task.
    engine = SpeciationEngine()
    birthed = engine.birth_squad(
        "py-alpha-squad",
        domain_signature="python-testing",
        task_families=["testing"],
        domain_files=["tests/test_alpha.py"],
        builder_globs=["src/alpha.py"],
    )
    assert birthed.squad_id == "py-alpha-squad"

    outcomes = [
        {"squad_id": "py-alpha-squad", "verified_pass": True, "task_family": "testing"},
        {"squad_id": "py-alpha-squad", "verified_pass": True, "task_family": "testing"},
        {"squad_id": "py-alpha-squad", "verified_pass": True, "task_family": "testing"},
        {"squad_id": "py-alpha-squad", "verified_pass": True, "task_family": "testing"},
        {"squad_id": "py-alpha-squad", "verified_pass": True, "task_family": "testing"},
    ]
    fitness = engine.evaluate_squad_fitness(birthed, outcomes, min_evidence=3)
    assert fitness.n_attempts == 5
    assert fitness.pass_rate == 1.0
    assert fitness.promote_eligible is True

    outcomes_path = spec_dir / "outcomes.jsonl"
    outcomes_path.write_text(
        "\n".join(json.dumps(row) for row in outcomes) + "\n", encoding="utf-8"
    )
    cycle = run_speciation_cycle(
        repo,
        use_jev=False,
        persist=True,
        min_evidence=2,
        outcomes_path=outcomes_path,
    )
    assert cycle.persisted is True
    assert cycle.active_squad_ids or cycle.birthed_ids

    # Resolve persisted squad for a matching task.
    resolved = resolve_squad_for_task(
        repo,
        "Verify python testing suite",
        owned_globs=["src/alpha.py"],
        repo_stack=["python"],
        include_shadow=True,
    )
    assert resolved is not None

    cat_organ = "fractalpus.squads.catalog"
    _assert_paired_effective(
        _events_for_organ(ops, cat_organ, action="list_speciated_squads"),
        organ_id=cat_organ,
        label="list_speciated_squads",
    )
    _assert_paired_effective(
        _events_for_organ(ops, cat_organ, action="match_lane_to_speciated_squad"),
        organ_id=cat_organ,
        label="match_lane_to_speciated_squad",
    )

    eng_organ = "fractalpus.squads.speciation_engine"
    for action in (
        "birth_squad",
        "evaluate_squad_fitness",
        "run_speciation_cycle",
        "resolve_squad_for_task",
    ):
        _assert_paired_effective(
            _events_for_organ(ops, eng_organ, action=action),
            organ_id=eng_organ,
            label=action,
        )


# ---------------------------------------------------------------------------
# 5. Wave 3 Astra regressions
# ---------------------------------------------------------------------------


def test_regression_verifier_deadline_empty_witness_and_rejection_no_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    ops = _make_ops_dir(tmp_path, monkeypatch, "ops_verifier_regress")
    repo = _make_sample_repo(tmp_path / "repo_verifier")
    keyring = CapsuleKeyring(hmac_keys={"k1": _make_fake_hmac_secret()})
    witness = {
        "name": "linear_check",
        "ast": {
            "op": "add",
            "args": [{"op": "var", "name": "x"}, {"op": "const", "value": 5}],
        },
        "golden_vectors": [{"inputs": {"x": 2}, "expected": 7}],
    }
    bundle_path = tmp_path / "valid.fractalpus-cartridge.json"
    export_cartridge(
        repo,
        bundle_path,
        name="cart-deadline",
        keyring=keyring,
        key_id="k1",
        attach_merkle=True,
        ast_witnesses=[witness],
    )

    # 1a. Valid cartridge verification stays well under max_verification_ms=50.0.
    t0 = time.perf_counter()
    verified = verify_cartridge(
        bundle_path,
        keyring=keyring,
        require_signature=True,
        require_merkle_proof=True,
        max_verification_ms=50.0,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert verified.ok is True
    assert not any(v.code == "verification_latency_exceeded" for v in verified.violations)
    assert elapsed_ms < 50.0, f"verify_cartridge exceeded 50ms deadline: {elapsed_ms:.2f}ms"
    assert flush_verifier_telemetry()
    _assert_paired_effective(
        _events_for_organ(ops, "fractalpus.cartridges.verifier", action="verify_cartridge"),
        organ_id="fractalpus.cartridges.verifier",
        label="verify_cartridge_under_deadline",
    )

    # 1b. Empty replay_ast_witnesses([]) emits INVOKED (changed=False, crash_count=0).
    ops_empty = _make_ops_dir(tmp_path, monkeypatch, "ops_verifier_empty_w")
    w_ok, w_violations = replay_ast_witnesses([])
    assert w_ok is True
    assert w_violations == []
    assert flush_verifier_telemetry()
    _assert_invoked_no_delta(
        _events_for_organ(ops_empty, "fractalpus.cartridges.verifier", action="replay_ast_witnesses"),
        organ_id="fractalpus.cartridges.verifier",
        label="replay_ast_witnesses_empty",
    )

    # 1c. Ordinary invalid cartridge rejection emits crash_count=0 (never execution_crash_detected).
    ops_rej = _make_ops_dir(tmp_path, monkeypatch, "ops_verifier_reject")
    tampered = json.loads(bundle_path.read_text(encoding="utf-8"))
    tampered["bundle_sha256"] = "0" * 64
    rejected = verify_cartridge(tampered, keyring=keyring)
    assert rejected.ok is False
    assert any(v.code == "bundle_sha256_mismatch" for v in rejected.violations)
    assert flush_verifier_telemetry()
    _assert_invoked_no_delta(
        _events_for_organ(ops_rej, "fractalpus.cartridges.verifier", action="verify_cartridge"),
        organ_id="fractalpus.cartridges.verifier",
        label="verify_cartridge_rejection",
    )


def test_regression_offline_vs_live_provenance_propagation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    branches = [
        SpeculativeBranch(
            branch_id="b_win",
            strategy_name="minimal_patch",
            owned_globs=("mod_a/file.py",),
            worktree_branch="wt/b_win",
            estimated_tokens_per_step=800,
            estimated_usd_per_step=0.006,
            estimated_latency_ms=200.0,
            prior_quality=0.8,
        ),
        SpeculativeBranch(
            branch_id="b_dom",
            strategy_name="heavy_rewrite",
            owned_globs=("mod_b/file.py",),
            worktree_branch="wt/b_dom",
            estimated_tokens_per_step=3000,
            estimated_usd_per_step=0.05,
            estimated_latency_ms=1200.0,
            prior_quality=0.35,
        ),
    ]

    def _eval_step(branch: SpeculativeBranch, step: int) -> dict[str, Any]:
        if branch.branch_id == "b_win":
            return {"quality": 0.95, "cost_usd": 0.005, "latency_ms": 180.0}
        return {"quality": 0.25, "cost_usd": 0.05, "latency_ms": 1200.0}

    def _vote(
        finalists: Any, _metrics: Any
    ) -> tuple[list[VoterRecord], list[CommunicationEdge]]:
        top = finalists[0].branch_id
        return (
            [
                VoterRecord("j1", top, 0.9, top, 0.92, "fam_1", evidence_refs=("r1",)),
                VoterRecord("j2", top, 0.85, top, 0.88, "fam_2", evidence_refs=("r2",)),
            ],
            [],
        )

    # 2a. Offline deterministic_offline_parity race propagates synthetic_test to nested producers.
    ops_off = _make_ops_dir(tmp_path, monkeypatch, "ops_prov_offline_swe")
    offline_search = SpeculativeTreeSearch(
        max_depth=4,
        min_steps_before_prune=2,
        target_budget_per_step=0.015,
        prune_quality_margin=0.08,
        receipt_kind="deterministic_offline_parity",
    )
    offline_report = offline_search.run_race(
        task_id="race-offline",
        candidate_branches=branches,
        uncertainty={"uncertainty": 0.8, "should_fork": True, "recommended_fork_k": 2},
        step_evaluator=_eval_step,
        vote_provider=_vote,
        use_jev=False,
    )
    assert offline_report.winner_branch_id == "b_win"
    for nested_organ in (
        "fractalpus.economics.swe_search",
        "fractalpus.economics.pareto_bandit",
        "fractalpus.economics.cage_cal",
    ):
        _assert_synthetic_provenance(
            _events_for_organ(ops_off, nested_organ),
            organ_id=nested_organ,
            label="offline_race_propagation",
        )

    # 2b. Offline run_voi_compute_benchmark propagates synthetic_test to nested producers.
    ops_bench = _make_ops_dir(tmp_path, monkeypatch, "ops_prov_offline_bench")
    bench_report = run_voi_compute_benchmark(num_tasks=1, seed=11)
    assert bench_report.num_tasks == 1
    for nested_organ in (
        "fractalpus.voi_planner.benchmark",
        "fractalpus.voi_planner.allocator",
        "fractalpus.voi_planner.token_accounting",
    ):
        _assert_synthetic_provenance(
            _events_for_organ(ops_bench, nested_organ),
            organ_id=nested_organ,
            label="offline_benchmark_propagation",
        )

    # 2c. Live measured_live race emits live_execution + EFFECTIVE across nested producers.
    ops_live = _make_ops_dir(tmp_path, monkeypatch, "ops_prov_live_swe")
    live_search = SpeculativeTreeSearch(
        max_depth=4,
        min_steps_before_prune=2,
        target_budget_per_step=0.015,
        prune_quality_margin=0.08,
        receipt_kind="measured_live",
    )
    live_report = live_search.run_race(
        task_id="race-live",
        candidate_branches=branches,
        uncertainty={"uncertainty": 0.8, "should_fork": True, "recommended_fork_k": 2},
        step_evaluator=_eval_step,
        vote_provider=_vote,
        use_jev=False,
    )
    assert live_report.winner_branch_id == "b_win"
    for nested_organ in (
        "fractalpus.economics.swe_search",
        "fractalpus.economics.pareto_bandit",
        "fractalpus.economics.cage_cal",
    ):
        _assert_paired_effective(
            _events_for_organ(ops_live, nested_organ),
            organ_id=nested_organ,
            label="live_race_propagation",
        )

    # 2d. Live VoIScoutAllocator call emits live_execution + EFFECTIVE.
    ops_live_voi = _make_ops_dir(tmp_path, monkeypatch, "ops_prov_live_voi")
    live_alloc = VoIScoutAllocator(
        [
            ScoutTarget(
                target_id="pkg/entry.py",
                path_or_topic="pkg/entry.py",
                prior_risk_prob=0.5,
                impact_weight=2.0,
                estimated_tokens=300,
                estimated_seconds=1.0,
            )
        ],
        use_jev=False,
    )
    live_batch = live_alloc.select_next_batch(budget_tokens=1000)
    assert live_batch.selected
    _assert_paired_effective(
        _events_for_organ(ops_live_voi, "fractalpus.voi_planner.allocator", action="select_next_batch"),
        organ_id="fractalpus.voi_planner.allocator",
        label="live_allocator_select",
        expected_surface="pre_tool_use",
        expected_event="voi_scout_allocation_decision",
    )


def test_regression_no_fabricated_deltas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 3a. VoIScoutAllocator.run_active_inference_loop(..., max_rounds=0) -> INVOKED.
    ops_zero_rounds = _make_ops_dir(tmp_path, monkeypatch, "ops_nodelta_voi")
    alloc = VoIScoutAllocator(
        [
            ScoutTarget(
                target_id="pkg/a.py",
                path_or_topic="pkg/a.py",
                prior_risk_prob=0.5,
                impact_weight=2.0,
                estimated_tokens=200,
                estimated_seconds=1.0,
            )
        ],
        use_jev=False,
    )
    zero_res = alloc.run_active_inference_loop(lambda _t: (0.5, 0.8), max_rounds=0)
    assert not zero_res.scouted_target_ids
    _assert_invoked_no_delta(
        _events_for_organ(
            ops_zero_rounds, "fractalpus.voi_planner.allocator", action="run_active_inference_loop"
        ),
        organ_id="fractalpus.voi_planner.allocator",
        label="max_rounds_zero",
    )

    # 3b. Empty unpersisted run_speciation_cycle -> INVOKED.
    ops_empty_cycle = _make_ops_dir(tmp_path, monkeypatch, "ops_nodelta_spec")
    empty_repo = tmp_path / "empty_spec_repo"
    empty_repo.mkdir(parents=True, exist_ok=True)
    empty_report = run_speciation_cycle(empty_repo, use_jev=False, persist=False)
    assert empty_report.persisted is False
    _assert_invoked_no_delta(
        _events_for_organ(
            ops_empty_cycle, "fractalpus.squads.speciation_engine", action="run_speciation_cycle"
        ),
        organ_id="fractalpus.squads.speciation_engine",
        label="empty_unpersisted_cycle",
    )

    # 3c. Zero-redaction scrub_structure -> INVOKED.
    ops_clean_scrub = _make_ops_dir(tmp_path, monkeypatch, "ops_nodelta_scrub")
    cleaned, scrub_report = scrub_structure({"safe": "plain_value", "count": 3})
    assert cleaned == {"safe": "plain_value", "count": 3}
    assert scrub_report.redactions_count == 0
    _assert_invoked_no_delta(
        _events_for_organ(ops_clean_scrub, "fractalpus.cartridges.packager", action="scrub_structure"),
        organ_id="fractalpus.cartridges.packager",
        label="zero_redaction_scrub",
    )

    # 3d. Identical re-sign sign_cartridge -> INVOKED (use separate ops dir after export).
    _make_ops_dir(tmp_path, monkeypatch, "ops_nodelta_export")
    repo = _make_sample_repo(tmp_path / "repo_resign")
    keyring = CapsuleKeyring(hmac_keys={"k1": _make_fake_hmac_secret()})
    bundle = tmp_path / "resign.fractalpus-cartridge.json"
    cart = export_cartridge(repo, bundle, name="cart-resign", keyring=keyring, key_id="k1")
    ops_resign = _make_ops_dir(tmp_path, monkeypatch, "ops_nodelta_resign")
    resigned = sign_cartridge(cart, keyring, "k1")
    assert resigned.signature == cart.signature
    _assert_invoked_no_delta(
        _events_for_organ(ops_resign, "fractalpus.cartridges.packager", action="sign_cartridge"),
        organ_id="fractalpus.cartridges.packager",
        label="identical_resign",
    )


def test_regression_normal_negatives_not_crashes_and_numeric_task_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 4a & 5. Blocked auction claims, empty batches, and numeric task IDs.
    ops_auc = _make_ops_dir(tmp_path, monkeypatch, "ops_neg_auction")
    sched = ContinuousAuctionScheduler()
    telemetry = HostResourceTelemetry(free_ram_gb=16.0, cpu_headroom_pct=80.0)

    # Empty clear_batch -> [] and INVOKED with crash_count=0.
    assert sched.clear_batch(telemetry) == []
    _assert_invoked_no_delta(
        _events_for_organ(ops_auc, "fractalpus.economics.auction_scheduler", action="clear_batch"),
        organ_id="fractalpus.economics.auction_scheduler",
        label="empty_clear_batch",
    )

    # Numeric task IDs do not raise TypeError in batch/status/release telemetry.
    sched.submit_bid(
        TaskBid(
            task_id=101,  # type: ignore[arg-type]
            expected_value=10.0,
            estimated_cost_usd=0.05,
            conflict_cone=ConflictCone(owned_globs=("shared/mod.py",), ast_symbols=("fn",)),
            priority=2.0,
        )
    )
    sched.submit_bid(
        TaskBid(
            task_id=202,  # type: ignore[arg-type]
            expected_value=7.0,
            estimated_cost_usd=0.05,
            conflict_cone=ConflictCone(owned_globs=("shared/mod.py",), ast_symbols=("fn",)),
            priority=1.0,
        )
    )
    claimed = sched.clear_batch(telemetry)
    assert [lease.task_id for lease in claimed] == [101]

    # Conflicting bid 202 is blocked while 101 holds lease -> claim_next returns None, crash_count=0.
    ops_blocked = _make_ops_dir(tmp_path, monkeypatch, "ops_neg_blocked")
    assert sched.claim_next(telemetry) is None
    _assert_invoked_no_delta(
        _events_for_organ(ops_blocked, "fractalpus.economics.auction_scheduler", action="claim_next"),
        organ_id="fractalpus.economics.auction_scheduler",
        label="blocked_claim_next",
    )

    assert sched.release_lease(101, completed=True) is True  # type: ignore[arg-type]
    snap = sched.status_snapshot()
    assert 101 in snap["completed_tasks"]
    second = sched.claim_next(telemetry)
    assert second is not None and second.task_id == 202
    assert sched.release_lease(202, completed=True) is True  # type: ignore[arg-type]
    _assert_zero_crashes(
        _events_for_organ(ops_auc, "fractalpus.economics.auction_scheduler"),
        organ_id="fractalpus.economics.auction_scheduler",
        label="numeric_task_ids_and_negatives",
    )
    _assert_zero_crashes(
        _events_for_organ(ops_blocked, "fractalpus.economics.auction_scheduler"),
        organ_id="fractalpus.economics.auction_scheduler",
        label="numeric_release_and_blocked",
    )
    _assert_paired_effective(
        _events_for_organ(ops_blocked, "fractalpus.economics.auction_scheduler", action="release_lease"),
        organ_id="fractalpus.economics.auction_scheduler",
        label="numeric_release_leases",
    )

    # 4b. Unmatched resolve_squad_for_task (with persisted non-matching squad) -> None, INVOKED, crash_count=0.
    ops_unmatch = _make_ops_dir(tmp_path, monkeypatch, "ops_neg_unmatched_squad")
    unmatch_repo = tmp_path / "unmatch_repo"
    unmatch_spec_dir = unmatch_repo / ".ops" / "specialization"
    unmatch_spec_dir.mkdir(parents=True, exist_ok=True)
    non_matching = SpeciationEngine().birth_squad(
        "rust-kernel-squad",
        domain_signature="rust-kernel",
        task_families=["rust-kernel"],
        domain_files=["crates/kernel/lib.rs"],
        builder_globs=["crates/kernel/lib.rs"],
        state="ACTIVE",
    )
    unmatch_store = SpecializationStore(
        unmatch_spec_dir, resolve_worktree=False, auto_evolve=False, repo_root=unmatch_repo
    )
    unmatch_store.save_squads_jsonl([non_matching])
    unmatched = resolve_squad_for_task(
        unmatch_repo,
        "Unrelated task for unknown domain",
        owned_globs=["zz_nonexistent/file.xyz"],
        repo_stack=["unknown_lang"],
        include_shadow=False,
    )
    assert unmatched is None
    _assert_invoked_no_delta(
        _events_for_organ(
            ops_unmatch, "fractalpus.squads.speciation_engine", action="resolve_squad_for_task"
        ),
        organ_id="fractalpus.squads.speciation_engine",
        label="unmatched_resolve_squad",
    )


def test_regression_seeded_squad_persisted_active_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops = _make_ops_dir(tmp_path, monkeypatch, "ops_squad_promote")
    repo = tmp_path / "promote_repo"
    spec_dir = repo / ".ops" / "specialization"
    spec_dir.mkdir(parents=True, exist_ok=True)
    (repo / "pyproject.toml").write_text("[project]\nname = 'promo'\n", encoding="utf-8")

    engine = SpeciationEngine()
    seeded_id = "seeded-promo-squad"
    seeded = engine.birth_squad(
        seeded_id,
        domain_signature="seeded-promo",
        task_families=["seeded-promo"],
        domain_files=["src/promo.py"],
        builder_globs=["src/promo.py"],
        state="SHADOW_EVAL",
    )
    assert seeded.state == "SHADOW_EVAL"

    store = SpecializationStore(spec_dir, resolve_worktree=False, auto_evolve=False, repo_root=repo)
    store.save_squads_jsonl([seeded])

    outcomes = [
        {"squad_id": seeded_id, "verified_pass": True, "task_family": "seeded-promo"}
        for _ in range(5)
    ]
    outcomes_path = spec_dir / "outcomes.jsonl"
    outcomes_path.write_text(
        "\n".join(json.dumps(row) for row in outcomes) + "\n", encoding="utf-8"
    )

    cycle = run_speciation_cycle(
        repo,
        use_jev=False,
        persist=True,
        min_evidence=3,
        outcomes_path=outcomes_path,
    )
    assert cycle.persisted is True
    assert seeded_id in cycle.promoted_ids
    assert seeded_id in cycle.active_squad_ids

    persisted_by_id = {s.squad_id: s for s in store.load_squads_jsonl()}
    assert seeded_id in persisted_by_id
    assert persisted_by_id[seeded_id].state == "ACTIVE"
    assert persisted_by_id[seeded_id].evidence_count >= 5

    _assert_paired_effective(
        _events_for_organ(ops, "fractalpus.squads.speciation_engine", action="run_speciation_cycle"),
        organ_id="fractalpus.squads.speciation_engine",
        label="seeded_squad_active_promotion",
    )


# ---------------------------------------------------------------------------
# 6. Wave 5 P1 regressions
# ---------------------------------------------------------------------------


def test_wave5_replay_and_missing_evaluator_synthetic_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 6a. replay_nonstationary_trace emits synthetic_test across pareto_bandit ledger events.
    ops_trace = _make_ops_dir(tmp_path, monkeypatch, "ops_w5_trace")
    trace = [
        TraceStep(
            rewards={"arm_a": 0.9, "arm_b": 0.4},
            costs_usd={"arm_a": 0.006, "arm_b": 0.02},
            latencies_ms={"arm_a": 120.0, "arm_b": 500.0},
            surrogates={"arm_a": 0.85, "arm_b": 0.45},
        ),
        TraceStep(
            rewards={"arm_a": 0.88, "arm_b": 0.35},
            costs_usd={"arm_a": 0.007, "arm_b": 0.025},
            latencies_ms={"arm_a": 130.0, "arm_b": 520.0},
            surrogates={"arm_a": 0.82, "arm_b": 0.4},
        ),
    ]
    summary = replay_nonstationary_trace(
        trace,
        initial_arms=[
            ArmSpec("arm_a", initial_cost_usd=0.006, initial_latency_ms=120.0),
            ArmSpec("arm_b", initial_cost_usd=0.02, initial_latency_ms=500.0),
        ],
        target_budget_per_step=0.015,
    )
    assert summary.total_steps > 0
    _assert_synthetic_provenance(
        _events_for_organ(ops_trace, "fractalpus.economics.pareto_bandit"),
        organ_id="fractalpus.economics.pareto_bandit",
        label="replay_nonstationary_trace",
    )

    # 6b. replay_debate_ledger emits synthetic_test across cage_cal ledger events.
    ops_debate = _make_ops_dir(tmp_path, monkeypatch, "ops_w5_debate")
    entries = [
        LedgerReplayEntry(
            round_id="r1",
            voters=(
                VoterRecord("v1", "opt_a", 0.8, "opt_a", 0.85, "fam_a", evidence_refs=("e1",)),
                VoterRecord("v2", "opt_b", 0.6, "opt_a", 0.9, "fam_b"),
            ),
            edges=(CommunicationEdge("v1", "v2", influence_weight=0.8, message="choose opt_a"),),
            ground_truth_choice="opt_a",
        ),
    ]
    debate_report = replay_debate_ledger(entries, use_jev=False)
    assert debate_report.total_rounds > 0
    _assert_synthetic_provenance(
        _events_for_organ(ops_debate, "fractalpus.economics.cage_cal"),
        organ_id="fractalpus.economics.cage_cal",
        label="replay_debate_ledger",
    )

    # 6c. SpeculativeTreeSearch(receipt_kind="measured_live") without evaluators
    #     downgrades to synthetic_test across nested economics organs.
    ops_missing_eval = _make_ops_dir(tmp_path, monkeypatch, "ops_w5_missing_eval")
    branches = [
        SpeculativeBranch(
            branch_id="b_fast",
            strategy_name="minimal",
            owned_globs=("pkg_a/one.py",),
            worktree_branch="wt/b_fast",
            estimated_tokens_per_step=700,
            estimated_usd_per_step=0.005,
            estimated_latency_ms=150.0,
            prior_quality=0.85,
        ),
        SpeculativeBranch(
            branch_id="b_slow",
            strategy_name="heavy",
            owned_globs=("pkg_b/two.py",),
            worktree_branch="wt/b_slow",
            estimated_tokens_per_step=2400,
            estimated_usd_per_step=0.04,
            estimated_latency_ms=1000.0,
            prior_quality=0.35,
        ),
    ]
    search = SpeculativeTreeSearch(
        max_depth=4,
        min_steps_before_prune=2,
        target_budget_per_step=0.015,
        prune_quality_margin=0.08,
        receipt_kind="measured_live",
    )
    report = search.run_race(
        task_id="race-w5-missing-evaluators",
        candidate_branches=branches,
        uncertainty={"uncertainty": 0.8, "should_fork": True, "recommended_fork_k": 2},
        use_jev=False,
    )
    assert report.winner_branch_id is not None
    for nested_organ in (
        "fractalpus.economics.swe_search",
        "fractalpus.economics.pareto_bandit",
        "fractalpus.economics.cage_cal",
    ):
        _assert_synthetic_provenance(
            _events_for_organ(ops_missing_eval, nested_organ),
            organ_id=nested_organ,
            label="measured_live_missing_evaluators",
        )


def test_wave5_manifest_compiler_no_candidates_invoked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops = _make_ops_dir(tmp_path, monkeypatch, "ops_w5_no_candidates")
    empty_repo = tmp_path / "empty_voi_repo"
    empty_repo.mkdir(parents=True, exist_ok=True)
    mc_organ = "fractalpus.voi_planner.manifest_compiler"

    manifest = compile_voi_scout_manifest(empty_repo, paths=[], use_jev=False)
    assert not manifest["conversations"]
    assert manifest["allocator_summary"]["selected_count"] == 0
    assert manifest["allocator_summary"]["stop_reason"] == "marginal_voi_below_cost"
    _assert_invoked_no_delta(
        _events_for_organ(ops, mc_organ, action="compile_voi_scout_manifest"),
        organ_id=mc_organ,
        label="compile_voi_scout_manifest_no_candidates",
    )

    stage1 = run_stage1_voi_scouting(empty_repo, target_files=[], use_jev=False)
    assert stage1["total_candidate_count"] == 0
    assert stage1["stopping_receipt"]["stop_reason"] == "no_candidates"
    assert stage1["stopping_receipt"]["should_stop"] is True
    _assert_invoked_no_delta(
        _events_for_organ(ops, mc_organ, action="run_stage1_voi_scouting"),
        organ_id=mc_organ,
        label="run_stage1_voi_scouting_no_candidates",
    )


def test_wave5_cartridge_idempotent_reimport_and_invalid_flows_no_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    src_repo = _make_sample_repo(tmp_path / "w5_src_repo")
    target_repo = tmp_path / "w5_target_repo"
    target_repo.mkdir(parents=True, exist_ok=True)
    keyring = CapsuleKeyring(hmac_keys={"k1": _make_fake_hmac_secret()})

    bundle = tmp_path / "w5_valid.fractalpus-cartridge.json"
    export_cartridge(src_repo, bundle, name="w5-cart", keyring=keyring, key_id="k1")

    # 6e. Idempotent union reimport: first import is effective, second is INVOKED no-delta.
    ops_first = _make_ops_dir(tmp_path, monkeypatch, "ops_w5_imp_first")
    first_report = import_cartridge(bundle, target_repo, strategy="union", keyring=keyring)
    assert first_report.ok is True
    assert first_report.overlays_added >= 1
    _assert_paired_effective(
        _events_for_organ(ops_first, "fractalpus.cartridges.composer", action="import_cartridge"),
        organ_id="fractalpus.cartridges.composer",
        label="first_union_import",
    )

    ops_second = _make_ops_dir(tmp_path, monkeypatch, "ops_w5_imp_second")
    second_report = import_cartridge(bundle, target_repo, strategy="union", keyring=keyring)
    assert second_report.ok is True
    assert second_report.overlays_added == 0
    assert second_report.overlays_updated == 0
    _assert_invoked_no_delta(
        _events_for_organ(ops_second, "fractalpus.cartridges.composer", action="import_cartridge"),
        organ_id="fractalpus.cartridges.composer",
        label="idempotent_union_reimport",
    )

    # 6f. Invalid CLI and composer flows reject cleanly with crash_count=0.
    ops_invalid = _make_ops_dir(tmp_path, monkeypatch, "ops_w5_invalid")
    missing_bundle = tmp_path / "does_not_exist.fractalpus-cartridge.json"
    tampered_bundle = tmp_path / "w5_tampered.fractalpus-cartridge.json"
    tampered_data = json.loads(bundle.read_text(encoding="utf-8"))
    tampered_data["bundle_sha256"] = "0" * 64
    tampered_bundle.write_text(json.dumps(tampered_data), encoding="utf-8")

    # Invalid CLI: missing bundle and tampered bundle return non-zero, crash_count=0.
    rc_missing = cartridges_cli.main(["verify", str(missing_bundle), "--json"])
    assert rc_missing != 0
    capsys.readouterr()

    rc_tampered_verify = cartridges_cli.main(["verify", str(tampered_bundle), "--json"])
    assert rc_tampered_verify != 0
    capsys.readouterr()

    rc_tampered_import = cartridges_cli.main(
        ["import", str(tampered_bundle), "--repo", str(target_repo), "--json"]
    )
    assert rc_tampered_import != 0
    capsys.readouterr()

    # Invalid composer: tampered bundle raises ValueError and emits INVOKED with crash_count=0.
    with pytest.raises(ValueError, match="verification failed"):
        import_cartridge(tampered_bundle, target_repo, strategy="union")

    with pytest.raises(ValueError, match="verification failed"):
        compose_cartridges(
            [tampered_bundle],
            tmp_path / "w5_bad_composed.fractalpus-cartridge.json",
            name="bad-composed",
        )

    assert flush_verifier_telemetry()
    cli_events = _events_for_organ(ops_invalid, "fractalpus.cartridges.cli")
    _assert_invoked_no_delta(
        cli_events,
        organ_id="fractalpus.cartridges.cli",
        label="invalid_cli_verify_and_import",
    )
    composer_events = _events_for_organ(ops_invalid, "fractalpus.cartridges.composer")
    _assert_invoked_no_delta(
        composer_events,
        organ_id="fractalpus.cartridges.composer",
        label="invalid_composer_import_and_compose",
    )
    _assert_zero_crashes(
        _events_for_organ(ops_invalid, "fractalpus.cartridges.verifier"),
        organ_id="fractalpus.cartridges.verifier",
        label="invalid_verifier_telemetry",
    )
