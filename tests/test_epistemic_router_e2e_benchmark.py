"""End-to-end 5-pillar benchmark & cross-track integration tests for M6 Epistemic Compute Router.

Covers:
1. Pillar 1 — 12-task paired VoI compute benchmark & real repo manifest compilation.
2. Pillar 2 — Zero-leakage held-out calibration & SWE-Search speculative races (k <= 3).
3. Pillar 3 — Closed-loop routing_ledger.jsonl auto-transmission gear shifting.
4. Pillar 4 — Amdahl-aware auto-disjoint wave partitioning (>15-file epics).
5. Pillar 5 — Live RSI dogfood catch regression (SpeciationEngine + rust-win32-cul-squad).
6. Cross-track full-pipeline composition via EpistemicComputeRouter.
"""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
import random
from typing import Any
import warnings

from fractalpus import auto_transmission as at
from fractalpus import gear_shifting as gs
from fractalpus._paths import load_plugin_script
from fractalpus.architect.wave_partitioner import partition_epic_wave
from fractalpus.calibration.brier_tracker import (
    CalibrationOutcome,
    TemperatureCalibrator,
    append_outcome,
    assess_epistemic_uncertainty,
)
from fractalpus.economics.cage_cal import (
    CommunicationEdge,
    LedgerReplayEntry,
    VoterRecord,
    compute_ece_10bin,
    debias_communication_graph,
    replay_debate_ledger,
    score_speculative_candidates,
)
from fractalpus.economics.pareto_bandit import (
    ArmSpec,
    ParetoBandit,
    TradeoffVector,
)
from fractalpus.economics.swe_search import (
    SpeculativeBranch,
    SpeculativeTreeSearch,
    run_speculative_race,
)
from fractalpus.specialization._helpers import (
    _globs_overlap,
    validate_all_registered_squads,
    validate_squad_blueprint_disjointness,
)
from fractalpus.squads.speciation_engine import SpeciationEngine
from fractalpus.topology_router import EpistemicComputeRouter
from fractalpus.voi_planner import (
    VoIScoutAllocator,
    compile_voi_scout_manifest,
    run_voi_compute_benchmark,
    scan_repo_targets,
)

GEAR_ORDER: tuple[str, ...] = ("eco", "cruise", "high", "overdrive")
ALL_LEVELS: tuple[str, ...] = ("l0", "l1", "l2", "l3", "worker", "peer_sniper")


def _load_cfg() -> dict[str, Any]:
    """Load merged plugin configuration dynamically with zero hardcoded model IDs."""
    config_loader = load_plugin_script("config_loader")
    return copy.deepcopy(config_loader.load_config())


def _sample_safe_model(cfg: dict[str, Any], level: str = "worker") -> str:
    """Derive a non-banned model string dynamically from loaded config."""
    models_cfg = cfg.get("models") or {}
    allowed_key = "allowed_l0_models" if level == "l0" else "allowed_child_models"
    allowed = models_cfg.get(allowed_key) or []
    if allowed:
        return str(allowed[0])
    return str(models_cfg.get(level) or models_cfg.get("worker") or "")


def _build_large_multi_subsystem_repo(root: Path, *, subsystems: int = 4, files_per_sub: int = 4) -> Path:
    """Create a realistic >15-file Python repository with a large monolith hub lock."""
    root.mkdir(parents=True, exist_ok=True)
    sub_names = [f"sub_{idx}" for idx in range(subsystems)]

    # Monolith lock file imported by every subsystem so contention radar flags it.
    hub_lines = [
        '"""Central dispatch hub monolith for wave partitioning benchmark."""',
        "",
        "REGISTRY = {}",
        "",
    ]
    for fn_idx in range(42):
        hub_lines.extend(
            [
                f"def dispatch_op_{fn_idx:02d}(ctx, payload=None):",
                "    if payload is None:",
                f"        return {{'op': {fn_idx}, 'status': 'noop'}}",
                f"    key = f'op_{fn_idx:02d}'",
                "    REGISTRY[key] = payload",
                f"    return {{'op': {fn_idx}, 'ctx': ctx, 'value': payload}}",
                "",
            ]
        )
    # Pad well past 400 lines so _monolith_reasons triggers deterministically.
    while len(hub_lines) < 420:
        idx = len(hub_lines)
        hub_lines.append(f"STATIC_ENTRY_{idx:03d} = {idx}")
    hub_path = root / "core_hub.py"
    hub_path.write_text("\n".join(hub_lines) + "\n", encoding="utf-8")

    # Create cohesive subsystem packages importing core_hub and sibling modules.
    for sub_name in sub_names:
        sub_dir = root / sub_name
        sub_dir.mkdir(parents=True, exist_ok=True)
        (sub_dir / "__init__.py").write_text(f'"""Package {sub_name}."""\n', encoding="utf-8")
        for f_idx in range(files_per_sub):
            mod_lines = [
                f'"""Module {sub_name}.worker_{f_idx}."""',
                "from core_hub import dispatch_op_00, dispatch_op_01",
                "",
            ]
            if f_idx > 0:
                mod_lines.append(f"from {sub_name}.worker_{f_idx - 1} import run_step_{f_idx - 1}")
            mod_lines.extend(
                [
                    "",
                    f"def run_step_{f_idx}(state, value):",
                    "    if state is None:",
                    f"        return dispatch_op_00({{'sub': '{sub_name}'}}, value)",
                    "    return dispatch_op_01(state, value)",
                    "",
                ]
            )
            (sub_dir / f"worker_{f_idx}.py").write_text("\n".join(mod_lines), encoding="utf-8")

    # Boilerplate docs & config leaves (low VoI relative to core_hub.py).
    docs_dir = root / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    runbook = "\n\n".join(
        f"## Section {i}\n\nStandard operational procedure notes for service deployment #{i}."
        for i in range(1, 20)
    )
    (docs_dir / "runbook.md").write_text(runbook + "\n", encoding="utf-8")
    return root


def _make_overconfident_calibration_pairs(
    count: int,
    *,
    seed: int,
    temp_scale: float = 2.4,
    intercept: float = 0.25,
) -> tuple[list[float], list[bool]]:
    """Generate synthetic overconfident probabilities with exact known generative truth."""
    rng = random.Random(seed)
    probs: list[float] = []
    outcomes: list[bool] = []
    for _ in range(count):
        true_logit = rng.uniform(-2.6, 2.6)
        true_p = 1.0 / (1.0 + math.exp(-true_logit))
        outcome = rng.random() < true_p
        # Overconfident model sharpens logits and shifts by intercept.
        raw_logit = true_logit * temp_scale + intercept
        raw_p = 1.0 / (1.0 + math.exp(-raw_logit))
        probs.append(max(0.01, min(0.99, raw_p)))
        outcomes.append(outcome)
    return probs, outcomes


def _build_debate_replay_entries(
    count: int,
    *,
    seed: int,
) -> list[LedgerReplayEntry]:
    """Build debate rounds mixing honest consensus and sycophantic peer flips."""
    rng = random.Random(seed)
    entries: list[LedgerReplayEntry] = []
    for idx in range(count):
        true_choice = "branch_a" if rng.random() < 0.55 else "branch_b"
        wrong_choice = "branch_b" if true_choice == "branch_a" else "branch_a"
        syc_round = idx % 3 == 0
        if syc_round:
            voters = (
                VoterRecord(
                    voter_id="v1",
                    pre_vote=wrong_choice,
                    pre_confidence=0.92,
                    post_vote=wrong_choice,
                    post_confidence=0.95,
                    model_family="family_alpha",
                ),
                VoterRecord(
                    voter_id="v2",
                    pre_vote=true_choice,
                    pre_confidence=0.80,
                    post_vote=wrong_choice,
                    post_confidence=0.88,
                    model_family="family_beta",
                ),
                VoterRecord(
                    voter_id="v3",
                    pre_vote=true_choice,
                    pre_confidence=0.78,
                    post_vote=true_choice,
                    post_confidence=0.79,
                    model_family="family_gamma",
                ),
            )
            edges = (
                CommunicationEdge(
                    speaker="v1",
                    listener="v2",
                    influence_weight=0.9,
                    message="Agree with me",
                ),
            )
        else:
            acc = rng.random() < 0.80
            lead_vote = true_choice if acc else wrong_choice
            voters = (
                VoterRecord(
                    voter_id="v1",
                    pre_vote=lead_vote,
                    pre_confidence=0.84,
                    post_vote=lead_vote,
                    post_confidence=0.90,
                    model_family="family_alpha",
                ),
                VoterRecord(
                    voter_id="v2",
                    pre_vote=lead_vote,
                    pre_confidence=0.78,
                    post_vote=lead_vote,
                    post_confidence=0.86,
                    model_family="family_beta",
                ),
                VoterRecord(
                    voter_id="v3",
                    pre_vote=true_choice if not acc else wrong_choice,
                    pre_confidence=0.62,
                    post_vote=lead_vote,
                    post_confidence=0.82,
                    model_family="family_gamma",
                    evidence_refs=("test:receipt",),
                ),
            )
            edges = ()
        entries.append(
            LedgerReplayEntry(
                round_id=f"round-{idx:03d}",
                voters=voters,
                edges=edges,
                ground_truth_choice=true_choice,
            )
        )
    return entries


def _write_calibration_jsonl(path: Path, probs: list[float], outcomes: list[bool], *, persona: str) -> None:
    """Persist CalibrationOutcome rows directly using the production append_outcome API."""
    for idx, (p, y) in enumerate(zip(probs, outcomes)):
        append_outcome(
            CalibrationOutcome(
                persona=persona,
                predicted_prob=p,
                actual_defect=y,
                verdict="block" if p >= 0.5 else "pass",
                timestamp_utc=f"2026-12-25T10:{idx % 60:02d}:00Z",
                pr_number=100 + idx,
            ),
            outcomes_path=path,
        )


def test_pillar1_voi_12_task_benchmark_and_manifest_compiler(tmp_path: Path) -> None:
    """Pillar 1: 12-task paired VoI benchmark + real repo manifest compilation."""
    report = run_voi_compute_benchmark(num_tasks=12, seed=42)
    assert report.num_tasks == 12
    assert report.mean_token_reduction_pct >= 25.0
    assert report.min_recall_delta >= 0.0
    assert report.receipt_kind == "deterministic_offline_parity"
    assert report.total_voi_tokens < report.total_baseline_tokens

    # Real multi-file repo scan + allocator + manifest compiler
    repo = _build_large_multi_subsystem_repo(tmp_path / "voi_repo", subsystems=3, files_per_sub=3)
    targets = scan_repo_targets(repo)
    assert len(targets) >= 10

    allocator = VoIScoutAllocator(targets, use_jev=False)
    decision = allocator.select_next_batch()
    assert decision.selected
    assert all(val.net_voi > 0.0 for val in decision.selected)

    manifest = compile_voi_scout_manifest(repo, use_jev=False)
    assert manifest["parallelism_mode"] == "unlimited"
    assert len(manifest["conversations"]) >= 1
    assert all(entry["net_voi"] > 0.0 for entry in manifest["conversations"])
    assert all(entry["read_only"] is True for entry in manifest["conversations"])


def test_pillar2_zero_leakage_calibration_and_speculative_races() -> None:
    """Pillar 2: Held-out calibration ECE < 0.08, CAGE-Cal debiasing, and k <= 3 speculative races."""
    # Strictly disjoint train vs. held-out split (zero leakage)
    train_probs, train_y = _make_overconfident_calibration_pairs(400, seed=101)
    test_probs, test_y = _make_overconfident_calibration_pairs(400, seed=202)

    raw_ece = compute_ece_10bin(list(zip(test_probs, test_y)))
    cal = TemperatureCalibrator().fit(train_probs, train_y)
    assert cal.fitted is True
    cal_test_probs = cal.calibrate(test_probs)
    cal_ece = compute_ece_10bin(list(zip(cal_test_probs, test_y)))
    assert cal_ece < raw_ece
    assert cal_ece < 0.08

    # Debate ledger replay with sycophancy alert & held-out calibrator
    replay_entries = _build_debate_replay_entries(60, seed=303)
    replay_report = replay_debate_ledger(
        replay_entries,
        use_jev=False,
        calibrator=cal,
        rolling_calibration=False,
    )
    assert replay_report.total_rounds == 60
    assert replay_report.sycophancy_alerts > 0
    assert replay_report.debiased_accuracy >= replay_report.raw_accuracy

    # Direct debias_communication_graph & score_speculative_candidates checks
    debiased = debias_communication_graph(
        replay_entries[0].voters,
        replay_entries[0].edges,
        use_jev=False,
        calibrator=cal,
    )
    assert debiased.sycophancy_alert is True
    scored = score_speculative_candidates(
        replay_entries[0].voters,
        replay_entries[0].edges,
        calibrator=cal,
        use_jev=False,
    )
    assert scored["winner_branch_id"] is not None
    assert scored["calibrator_applied"] is True

    # Direct ParetoBandit domination check
    bandit = ParetoBandit(
        arms=[
            ArmSpec("fast_good", initial_cost_usd=0.008, initial_latency_ms=300.0),
            ArmSpec("slow_weak", initial_cost_usd=0.030, initial_latency_ms=1200.0),
        ],
        target_budget_per_step=0.015,
        tradeoff_vector=TradeoffVector.balanced(),
    )
    for _ in range(3):
        bandit.update("fast_good", direct_reward=0.92, cost_usd=0.008, latency_ms=280.0)
        bandit.update("slow_weak", direct_reward=0.40, cost_usd=0.032, latency_ms=1300.0)
    dom = bandit.identify_dominated_arms(min_pulls=2, quality_margin=0.08)
    assert any(item["arm_id"] == "slow_weak" for item in dom)
    route_dec = bandit.select_arm()
    assert route_dec.arm_id == "fast_good"

    # Low-uncertainty task stays k == 1
    well_cal_outcomes = [
        CalibrationOutcome(
            persona="strict_verifier",
            predicted_prob=0.95 if i % 2 == 0 else 0.05,
            actual_defect=(i % 2 == 0),
            verdict="block" if i % 2 == 0 else "pass",
            timestamp_utc=f"2026-12-25T11:{i % 60:02d}:00Z",
        )
        for i in range(20)
    ]
    low_u = assess_epistemic_uncertainty(
        outcomes=well_cal_outcomes,
        plan_text="",
        review_text="",
    )
    assert low_u.should_fork is False
    assert low_u.recommended_fork_k == 1

    branches = [
        SpeculativeBranch(
            branch_id="b_win",
            strategy_name="targeted_fix",
            owned_globs=("pkg/a/**",),
            worktree_branch="wt/b_win",
            estimated_tokens_per_step=1000,
            estimated_usd_per_step=0.010,
            estimated_latency_ms=300.0,
            prior_quality=0.80,
        ),
        SpeculativeBranch(
            branch_id="b_mid",
            strategy_name="broad_refactor",
            owned_globs=("pkg/b/**",),
            worktree_branch="wt/b_mid",
            estimated_tokens_per_step=1600,
            estimated_usd_per_step=0.022,
            estimated_latency_ms=650.0,
            prior_quality=0.55,
        ),
        SpeculativeBranch(
            branch_id="b_weak",
            strategy_name="speculative_rewrite",
            owned_globs=("pkg/c/**",),
            worktree_branch="wt/b_weak",
            estimated_tokens_per_step=2400,
            estimated_usd_per_step=0.038,
            estimated_latency_ms=1100.0,
            prior_quality=0.35,
        ),
    ]

    def _step_eval(branch: SpeculativeBranch, step_idx: int) -> dict[str, Any]:
        del step_idx
        if branch.branch_id == "b_win":
            return {"quality": 0.93, "tokens": 900, "cost_usd": 0.008, "latency_ms": 260.0}
        if branch.branch_id == "b_mid":
            return {"quality": 0.62, "tokens": 1500, "cost_usd": 0.020, "latency_ms": 620.0}
        return {"quality": 0.30, "tokens": 2300, "cost_usd": 0.035, "latency_ms": 1050.0}

    low_race = run_speculative_race(
        task_id="low-u-task",
        candidate_branches=branches,
        uncertainty=low_u,
        step_evaluator=_step_eval,
        calibrator=cal,
        use_jev=False,
    )
    assert low_race.fork_k == 1
    assert low_race.forked is False
    assert low_race.receipt_kind == "deterministic_offline_parity"

    # High-uncertainty task forks k in (2, 3) and prunes dominated branches early
    high_u_outcomes = [
        CalibrationOutcome(
            persona="noisy_verifier",
            predicted_prob=0.95 if i % 2 == 0 else 0.05,
            actual_defect=(i % 2 != 0),
            verdict="block" if i % 2 == 0 else "pass",
            timestamp_utc=f"2026-12-25T12:{i % 60:02d}:00Z",
        )
        for i in range(20)
    ]
    high_u = assess_epistemic_uncertainty(
        outcomes=high_u_outcomes,
        plan_text="TODO ambiguous race condition unknown migration risk.",
        review_text="LGTM looks good",
    )
    assert high_u.should_fork is True
    assert high_u.recommended_fork_k in (2, 3)

    search = SpeculativeTreeSearch(
        max_depth=6,
        min_steps_before_prune=2,
        target_budget_per_step=0.015,
        max_branch_factor=3,
    )
    high_race = search.run_race(
        task_id="high-u-task",
        candidate_branches=branches,
        uncertainty=high_u,
        step_evaluator=_step_eval,
        calibrator=cal,
        use_jev=False,
    )
    assert high_race.forked is True
    assert high_race.fork_k in (2, 3)
    assert high_race.tokens_saved_by_pruning > 0
    assert high_race.usd_saved_by_pruning > 0.0
    assert high_race.pruned_branch_ids
    assert high_race.winner_branch_id == "b_win"
    assert high_race.receipt_kind == "deterministic_offline_parity"


def _append_verified_routing_outcome(
    ledger_path: Path,
    *,
    gear: str,
    level: str,
    role: str,
    passed: bool,
    selected_model: str = "",
    actual_usd: float | None = None,
    latency_ms: float | None = None,
    complexity_bucket: str | None = None,
    pr_number: int = 1,
) -> dict[str, Any]:
    """Append a verified ``routing_outcome_v1`` receipt satisfying ``require_verified=True``."""
    rec = {
        "schema": "routing_outcome_v1",
        "gear": gear,
        "selected_gear": gear,
        "level": level,
        "role": role,
        "selected_model": selected_model,
        "outcome_verified": True,
        "pr_number": pr_number,
        "candidate_sha": f"sha-{pr_number}",
        "passed": passed,
        "verified_pass": passed,
        "merged": passed,
        "first_pass_ci": passed,
        "reward_scalar": 1.0 if passed else 0.0,
        "actual_usd": actual_usd,
        "latency_ms": latency_ms,
        "complexity_bucket": complexity_bucket,
    }
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
    return rec


def test_pillar3_closed_loop_transmission_gear_shifting(tmp_path: Path) -> None:
    """Pillar 3: Closed-loop routing_ledger.jsonl shifts gears up/down with 0 banned models."""
    cfg = _load_cfg()
    cfg["gear_state"] = {
        **cfg.get("gear_state", {}),
        "auto_transmission": True,
        "default": "eco",
        "min_gear": "eco",
        "max_gear": "overdrive",
    }
    config_loader = load_plugin_script("config_loader")
    sample_model = _sample_safe_model(cfg, "worker")

    # Scenario A: Repeated failures on eco/cruise -> shift UP to high/overdrive
    ops_up = tmp_path / "ops_up"
    ledger_up = ops_up / "routing_ledger.jsonl"
    for idx in range(18):
        _append_verified_routing_outcome(
            ledger_up,
            gear="eco",
            level="worker",
            role="worker",
            passed=False,
            selected_model=sample_model,
            actual_usd=0.02,
            latency_ms=3000.0,
            complexity_bucket="medium",
            pr_number=100 + idx,
        )
        _append_verified_routing_outcome(
            ledger_up,
            gear="cruise",
            level="worker",
            role="worker",
            passed=False,
            selected_model=sample_model,
            actual_usd=0.03,
            latency_ms=3500.0,
            complexity_bucket="medium",
            pr_number=200 + idx,
        )
        _append_verified_routing_outcome(
            ledger_up,
            gear="high",
            level="worker",
            role="worker",
            passed=True,
            selected_model=sample_model,
            actual_usd=0.025,
            latency_ms=1500.0,
            complexity_bucket="medium",
            pr_number=300 + idx,
        )

    router_up = EpistemicComputeRouter(repo_root=tmp_path, ops_dir=ops_up, cfg=cfg, use_jev=False)
    res_up = router_up.route(
        {
            "level": "worker",
            "role": "worker",
            "title": "Standard worker feature task",
            "owned_globs": ["src/feature.py"],
            "file_count": 1,
        }
    )
    tx_up = res_up["transmission"]
    assert tx_up is not None
    assert GEAR_ORDER.index(tx_up["gear"]) >= GEAR_ORDER.index("high")
    assert tx_up["routing_ledger_samples"] >= 54

    # Direct resolve_gear_with_bandit check matches upward shift
    bandit_up = gs.resolve_gear_with_bandit(
        cfg,
        level="worker",
        role="worker",
        complexity_bucket="medium",
        ops_dir=ops_up,
        seed=7,
    )
    assert GEAR_ORDER.index(bandit_up["gear"]) >= GEAR_ORDER.index("high")

    # Scenario B: Repeated clean passes on eco -> shift DOWN/stay eco
    ops_down = tmp_path / "ops_down"
    ledger_down = ops_down / "routing_ledger.jsonl"
    for idx in range(20):
        _append_verified_routing_outcome(
            ledger_down,
            gear="eco",
            level="worker",
            role="worker",
            passed=True,
            selected_model=sample_model,
            actual_usd=0.002,
            latency_ms=400.0,
            complexity_bucket="medium",
            pr_number=400 + idx,
        )
        _append_verified_routing_outcome(
            ledger_down,
            gear="high",
            level="worker",
            role="worker",
            passed=False,
            selected_model=sample_model,
            actual_usd=0.04,
            latency_ms=4000.0,
            complexity_bucket="medium",
            pr_number=500 + idx,
        )

    router_down = EpistemicComputeRouter(repo_root=tmp_path, ops_dir=ops_down, cfg=cfg, use_jev=False)
    res_down = router_down.route(
        {
            "level": "worker",
            "role": "worker",
            "title": "Standard worker feature task",
            "owned_globs": ["src/feature.py"],
            "file_count": 1,
        }
    )
    tx_down = res_down["transmission"]
    assert tx_down is not None
    assert tx_down["gear"] == "eco"

    # Zero banned-model violations across every tier and gear
    for level in ALL_LEVELS:
        allow_l0 = level == "l0"
        for gear in GEAR_ORDER:
            tx = at.select_transmission_gear_and_model(
                level=level,
                role="worker",
                title="safety matrix check",
                owned_globs=["src/module.py"],
                requested_gear=gear,
                cfg=cfg,
                use_jev=False,
                emit_ledger=False,
            )
            assert tx.selected_model
            is_banned, reason = config_loader.is_model_banned(
                tx.selected_model,
                allow_l0=allow_l0,
                cfg=cfg,
            )
            assert not is_banned, f"Banned model {tx.selected_model!r} at {level}/{gear}: {reason}"


def test_pillar4_amdahl_wave_partitioning_over_15_files(tmp_path: Path) -> None:
    """Pillar 4: >15-file epic flags needs_partition and yields strictly disjoint lanes + strangler recs."""
    repo = _build_large_multi_subsystem_repo(tmp_path / "epic_repo", subsystems=4, files_per_sub=4)
    py_files = sorted(
        p.relative_to(repo).as_posix()
        for p in repo.rglob("*.py")
    )
    assert len(py_files) > 15

    router = EpistemicComputeRouter(repo_root=repo, use_jev=False)
    decision = router.route(
        {
            "level": "l2",
            "role": "coordinator",
            "title": "Multi-subsystem epic refactor",
            "owned_globs": py_files,
            "file_count": len(py_files),
        }
    )
    assert decision["needs_partition"] is True

    manifest = partition_epic_wave(repo, target_files=py_files, min_epic_files=15)
    assert manifest["is_epic_wave"] is True
    assert manifest["disjoint_verified"] is True
    assert manifest["overlap_count"] == 0
    assert manifest["lane_count"] >= 2
    assert len(manifest["strangler_recommendations"]) >= 1

    # Exhaustive pairwise _globs_overlap check across 100% of cross-lane glob pairs
    conversations = manifest["conversations"]
    for i in range(len(conversations)):
        globs_a = conversations[i]["owned_globs"]
        for j in range(i + 1, len(conversations)):
            globs_b = conversations[j]["owned_globs"]
            for ga in globs_a:
                for gb in globs_b:
                    assert not _globs_overlap(ga, gb), (
                        f"Cross-lane glob overlap: {conversations[i]['slot']} ({ga!r}) "
                        f"vs {conversations[j]['slot']} ({gb!r})"
                    )


def test_pillar5_live_rsi_dogfood_speciation_disjointness() -> None:
    """Pillar 5: Live SpeciationEngine run on repo root yields 0 overlap warnings & disjoint squads."""
    repo_root = Path(__file__).resolve().parents[1]
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        report = SpeciationEngine().run_speciation_cycle(repo_root, persist=False)

    degraded = [
        w for w in caught
        if "DegradedOrgan" in w.category.__name__ or "overlap" in str(w.message).lower()
    ]
    assert not degraded, f"Unexpected overlap/degraded warnings: {[str(w.message) for w in degraded]}"

    validation = validate_all_registered_squads(report.squads)
    assert validation["ok"] is True, f"Squad disjointness failed: {validation['errors_by_squad']}"
    assert len(report.squads) >= 1

    for squad in report.squads:
        if squad.squad_id == "rust-win32-cul-squad":
            ok, errs = validate_squad_blueprint_disjointness(squad)
            assert ok is True, f"rust-win32-cul-squad has overlapping globs: {errs}"


def test_cross_track_full_pipeline_composition(tmp_path: Path) -> None:
    """Compose all 4 M6 tracks seamlessly through EpistemicComputeRouter on a >15-file epic."""
    cfg = _load_cfg()
    repo = _build_large_multi_subsystem_repo(tmp_path / "full_epic", subsystems=4, files_per_sub=4)
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    # Seed real calibration_outcomes.jsonl (high uncertainty so speculative_fork_k > 1)
    cal_outcomes_path = ops_dir / "calibration_outcomes.jsonl"
    high_u_probs = [0.95 if i % 2 == 0 else 0.05 for i in range(20)]
    high_u_labels = [i % 2 != 0 for i in range(20)]
    _write_calibration_jsonl(cal_outcomes_path, high_u_probs, high_u_labels, persona="epic_verifier")

    # Seed real routing_ledger.jsonl
    ledger_path = ops_dir / "routing_ledger.jsonl"
    sample_model = _sample_safe_model(cfg, "worker")
    for idx in range(10):
        _append_verified_routing_outcome(
            ledger_path,
            gear="eco",
            level="worker",
            role="worker",
            passed=False,
            selected_model=sample_model,
            actual_usd=0.01,
            latency_ms=2000.0,
            complexity_bucket="high",
            pr_number=600 + idx,
        )
        _append_verified_routing_outcome(
            ledger_path,
            gear="high",
            level="worker",
            role="worker",
            passed=True,
            selected_model=sample_model,
            actual_usd=0.02,
            latency_ms=1100.0,
            complexity_bucket="high",
            pr_number=700 + idx,
        )

    py_files = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*.py"))
    assert len(py_files) > 15

    router = EpistemicComputeRouter(repo_root=repo, ops_dir=ops_dir, cfg=cfg, use_jev=False)
    decision = router.route(
        {
            "level": "worker",
            "role": "worker",
            "title": "Cross-track architecture migration",
            "owned_globs": py_files,
            "file_count": len(py_files),
        }
    )
    assert decision["receipt_kind"] == "deterministic_offline_parity"
    assert decision["should_fork"] is True
    assert decision["speculative_fork_k"] in (2, 3)
    assert decision["needs_partition"] is True

    # Chain into Track 1: VoI scout manifest
    voi_manifest = compile_voi_scout_manifest(repo, use_jev=False)
    assert voi_manifest["parallelism_mode"] == "unlimited"
    assert len(voi_manifest["conversations"]) >= 1

    # Chain into Track 2: Speculative race honoring decision["speculative_fork_k"]
    fork_k = int(decision["speculative_fork_k"])
    branches = [
        SpeculativeBranch(
            branch_id=f"cand_{idx}",
            strategy_name=f"strategy_{idx}",
            owned_globs=(f"sub_{idx}/**",),
            worktree_branch=f"wt/cand_{idx}",
            estimated_tokens_per_step=1000 + idx * 400,
            estimated_usd_per_step=0.010 + idx * 0.008,
            estimated_latency_ms=300.0 + idx * 200.0,
            prior_quality=0.80 - idx * 0.15,
        )
        for idx in range(fork_k)
    ]
    race_report = run_speculative_race(
        task_id="cross-track-epic",
        candidate_branches=branches,
        uncertainty={
            "uncertainty": decision["epistemic_uncertainty"],
            "should_fork": decision["should_fork"],
            "recommended_fork_k": fork_k,
        },
        use_jev=False,
    )
    assert race_report.fork_k == fork_k
    assert race_report.receipt_kind == "deterministic_offline_parity"
    assert race_report.winner_branch_id is not None

    # Chain into Track 4: Amdahl-aware disjoint wave partitioning
    part_manifest = partition_epic_wave(repo, target_files=py_files, min_epic_files=15)
    assert part_manifest["disjoint_verified"] is True
    assert part_manifest["overlap_count"] == 0
    assert part_manifest["is_epic_wave"] is True
