"""Comprehensive 10-pillar verification suite for W7 Evolving Specialization & Collective IQ.

Covers:
  1. Contextual Thompson/UCB bandit convergence across wheel + routing economy + routing bandit.
  2. Cold-start priors & non-stationary decay under v3.2 -> v3.3 -> v3.4+ regime shifts.
  3. Strict banned_models immunity, honest cost provenance, and Jev hosted physics alignment.
  4. All 8 shipped built-in specialist archetypes (wheel + firewall mirror) x all 9 core roles.
  5. Zero-ceremony resolve_auto_overlay(...) lifecycle (wheel + firewall-gated script wrapper).
  6. Emergent overlay closed loop (cluster -> synthesize -> shadow A/B -> promote -> retire).
  7. Project-agnostic downstream emergence proof (synthetic video production repository).
  8. Real .ops/specialization/role_outcomes.jsonl dogfood test (temp copy, zero host mutation).
  9. Causal replay DAG/synergy/DR-OPE attribution & cognitive profiler mixed-event signals.
 10. Live Borax stub audit assertion (4 fractalpus/* modules WIRED_LIVE, 0 P0/P1 alarms).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import random
import re
import sys
from types import ModuleType
from typing import Any

import pytest

from fractalpus import causal_replay, cognitive_profiler, routing_economy, specialization_selector
from fractalpus.causal_replay import (
    attribute_squad_synergy,
    attribute_wave_cohort,
    attribute_wave_outcome,
    build_wave_execution_dag,
)
from fractalpus.cognitive_profiler import (
    BindingClassification,
    CognitiveProfiler,
    CognitiveTraceLedger,
    CognitiveTraceRecord,
    load_mixed_trace_events,
)
from fractalpus.routing_economy import (
    DiscountedLinUCB,
    RoutingEconomy,
    build_config_driven_arms,
    estimate_jev_hosted_cost_usd as econ_estimate_jev_cost,
)
from fractalpus.specialization_selector import (
    BUILTIN_SPECIALIST_ARCHETYPES,
    CORE_WORKFLOW_ROLES,
    ContextualSpecializationBandit,
    RoleOutcomeEventV1,
    SpecializationStore,
    SquadBlueprintV1,
    SquadMemberV1,
    compose_archetype_overlay,
    default_cold_start_priors,
    discover_repo_domains,
    estimate_jev_hosted_cost_usd as spec_estimate_jev_cost,
    evolve_and_select_squad,
    inject_squad_into_manifest,
    rank_role_overlay_tier_combos,
    resolve_auto_overlay as spec_resolve_auto_overlay,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

EXPECTED_ARCHETYPES: tuple[str, ...] = (
    "security_redteam",
    "ux_visual_craft",
    "perf_systems",
    "browser_e2e_cul",
    "eval_math_rigor",
    "downstream_dx_packager",
    "brownfield_exorcist",
    "concurrency_reliability",
)

EXPECTED_CORE_ROLES: tuple[str, ...] = (
    "architect",
    "builder",
    "chief_of_staff",
    "coordinator",
    "integrator",
    "mutation_verifier",
    "researcher",
    "skeptic",
    "verifier",
)

UNIVERSAL_BANNED_MODELS: tuple[str, ...] = (
    "flash_lite",
    "flash-lite",
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
)

CHILD_ONLY_BANNED_MODELS: tuple[str, ...] = ("carbon", "neon-xhigh")

OWNED_FRACTALPUS_MODULES: tuple[str, ...] = (
    "fractalpus/specialization_selector.py",
    "fractalpus/routing_economy.py",
    "fractalpus/causal_replay.py",
    "fractalpus/cognitive_profiler.py",
)

OWNED_ALL_MODULES: tuple[str, ...] = OWNED_FRACTALPUS_MODULES + (
    "scripts/role_overlay.py",
    "scripts/routing_bandit.py",
    "scripts/specialization_eval_arena.py",
)


def _load_script_module(script_name: str, module_alias: str) -> ModuleType:
    """Load a script under scripts/ via importlib without mutating sys.path."""
    existing = sys.modules.get(module_alias)
    if existing is not None:
        return existing
    script_path = SCRIPTS_DIR / script_name
    spec = importlib.util.spec_from_file_location(module_alias, script_path)
    assert spec is not None and spec.loader is not None, f"Cannot load {script_path}"
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_alias] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_alias, None)
        raise
    return module


role_overlay = _load_script_module("role_overlay.py", "_ciq_d4_role_overlay")
routing_bandit = _load_script_module("routing_bandit.py", "_ciq_d4_routing_bandit")
eval_arena = _load_script_module("specialization_eval_arena.py", "_ciq_d4_eval_arena")
borax_audit = _load_script_module("borax_stub_audit.py", "_ciq_d4_borax_stub_audit")


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = "\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n"
    path.write_text(payload, encoding="utf-8")
    return path


def _build_verified_holdout_pack(
    pack_id: str,
    families: list[str],
    tasks_per_family: int = 3,
    expected_role: str = "builder",
) -> dict[str, Any]:
    """Construct a schema-valid, SHA-256 verified holdout evaluation pack."""
    tasks: list[dict[str, Any]] = []
    for fam in families:
        for idx in range(tasks_per_family):
            task_id = f"{pack_id}_{fam}_{idx}"
            prompt_obj = {
                "task_id": task_id,
                "family": fam,
                "problem": f"Solve deterministic {fam} verification scenario #{idx}",
            }
            prog_sha = eval_arena.canonical_sha256(prompt_obj)
            tasks.append(
                {
                    "task_id": task_id,
                    "family": fam,
                    "prompt_or_ast": prompt_obj,
                    "difficulty": 0.6,
                    "expected_role": expected_role,
                    "witness_solution": {"status": "verified", "task_id": task_id},
                    "metadata": {
                        "program_sha256": prog_sha,
                        "contamination_canary": f"canary-{pack_id}-{fam}-{idx}",
                    },
                }
            )
    pack_sha = eval_arena.canonical_sha256({"families": families, "tasks": tasks})
    return {
        "pack_id": pack_id,
        "schema_version": "1.0",
        "families": families,
        "tasks": tasks,
        "pack_sha256": pack_sha,
    }


def _make_role_outcome(
    event_id: str,
    role_id: str,
    overlay_ids: tuple[str, ...],
    task_family: str,
    verified_pass: bool,
    *,
    cost_usd: float = 0.02,
    recorded_utc: str = "2026-12-20T12:00:00Z",
    rework_cycles: float = 0.0,
) -> RoleOutcomeEventV1:
    return RoleOutcomeEventV1(
        event_id=event_id,
        outcome_link_id=f"link-{event_id}",
        receipt_id=f"rcpt-{event_id}",
        conversation_id=f"cid-{event_id}",
        role_id=role_id,
        overlay_ids=overlay_ids,
        prompt_sha256=eval_arena.canonical_sha256({"id": event_id, "role": role_id}),
        task_family=task_family,
        verified_pass=verified_pass,
        first_pass_merge=verified_pass,
        ci_passed=verified_pass,
        independent_verifier_passed=verified_pass,
        rework_cycles=rework_cycles,
        coordination_overhead_steps=1.0,
        token_cost_usd=cost_usd,
        latency_sec=12.0,
        predicted_confidence=0.85 if verified_pass else 0.35,
        utilized_behavior_verified=True,
        recorded_utc=recorded_utc,
    )


def _make_routing_ledger_rows(
    task_family: str,
    winning_tier: str = "l3",
    losing_tier: str = "worker",
    n_each: int = 8,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for i in range(n_each):
        rows.append(
            {
                "record_kind": "outcome",
                "task_features": {
                    "task_family": task_family,
                    "files_count": 3,
                    "diff_lines": 80,
                    "risk_score": 0.45,
                },
                "model_tier": winning_tier,
                "role": "builder",
                "overlay_ids": ["security_redteam"],
                "pass_first_try": True,
                "steps": 6,
                "token_estimate": 2200,
                "cost_usd": 0.03,
                "cost_provenance": "hosted_api_receipt",
                "dispatch_outcome": "success",
                "ts_utc": f"2026-12-20T10:{i:02d}:00Z",
            }
        )
        rows.append(
            {
                "record_kind": "outcome",
                "task_features": {
                    "task_family": task_family,
                    "files_count": 3,
                    "diff_lines": 80,
                    "risk_score": 0.45,
                },
                "model_tier": losing_tier,
                "role": "builder",
                "overlay_ids": ["ux_visual_craft"],
                "pass_first_try": i == 0,
                "steps": 14,
                "token_estimate": 3800,
                "cost_usd": 0.04,
                "cost_provenance": "hosted_api_receipt",
                "dispatch_outcome": "fail" if i > 0 else "success",
                "ts_utc": f"2026-12-20T11:{i:02d}:00Z",
            }
        )
    return rows


def _make_arena_trials(
    pack: dict[str, Any],
    *,
    specialist_wins: int,
    generalist_wins: int,
    control_wins: int = 1,
    arm_tokens: int = 1200,
    spec_arm_name: str = "specialist",
    extra_arms: dict[str, int] | None = None,
) -> list[Any]:
    tasks = pack["tasks"]
    trials: list[Any] = []
    arm_plan: dict[str, int] = {
        spec_arm_name: specialist_wins,
        "generalist_matched_budget": generalist_wins,
        "wrong_role_control": control_wins,
        "prompt_ablation_control": control_wins,
        "stale_specialization_control": control_wins,
    }
    if extra_arms:
        arm_plan.update(extra_arms)

    for arm_name, n_wins in arm_plan.items():
        for idx, task in enumerate(tasks):
            trials.append(
                eval_arena.TrialRecord(
                    task_id=task["task_id"],
                    arm=arm_name,
                    family=task["family"],
                    passed=(idx < n_wins),
                    input_tokens=arm_tokens // 2,
                    output_tokens=arm_tokens - (arm_tokens // 2),
                    cost_usd=0.015,
                )
            )
    return trials


def _verifier_quorum_votes() -> list[Any]:
    return [
        eval_arena.VerifierVote(model="test-verifier-a", verdict="PASS"),
        eval_arena.VerifierVote(model="gpt-6.3-astra", verdict="PASS"),
    ]


# ---------------------------------------------------------------------------
# Pillar 1 — Contextual Thompson/UCB Bandit Convergence
# ---------------------------------------------------------------------------


def test_pillar1_contextual_bandit_convergence_end_to_end(tmp_path: Path) -> None:
    store_dir = tmp_path / "spec_store"
    store = SpecializationStore(store_dir)
    ledger_path = tmp_path / "routing_ledger.jsonl"

    # Populate role outcomes: builder + security_redteam strongly dominates security_fix
    for i in range(10):
        store.ingest_outcome_event(
            _make_role_outcome(
                f"win-{i}",
                "builder",
                ("security_redteam",),
                "security_fix",
                verified_pass=True,
                cost_usd=0.02,
            )
        )
        store.ingest_outcome_event(
            _make_role_outcome(
                f"lose-{i}",
                "builder",
                ("ux_visual_craft",),
                "security_fix",
                verified_pass=(i == 0),
                cost_usd=0.05,
                rework_cycles=2.0,
            )
        )

    ledger_rows = _make_routing_ledger_rows("security_fix", winning_tier="l3", losing_tier="worker", n_each=10)
    _write_jsonl(ledger_path, ledger_rows)

    # 1. ContextualSpecializationBandit via SpecializationStore.build_contextual_bandit
    bandit = store.build_contextual_bandit(
        routing_ledger_path=ledger_path,
        algorithm="ucb",
        seed=7,
    )
    candidates = [
        {"role": "builder", "overlay_ids": ("security_redteam",), "fit_score": 0.7},
        {"role": "builder", "overlay_ids": ("ux_visual_craft",), "fit_score": 0.7},
    ]
    ranked = rank_role_overlay_tier_combos(
        "Patch auth token validation bypass",
        "security_fix",
        candidates,
        model_tiers=("worker", "l3"),
        bandit=bandit,
        algorithm="ucb",
    )
    assert ranked, "Expected non-empty ranked specialization combos"
    eligible = [r for r in ranked if r.eligible]
    assert eligible
    assert eligible[0].overlay_ids == ("security_redteam",)
    assert eligible[0].model_tier in ("worker", "l3")
    assert eligible[0].posterior_mean > eligible[-1].posterior_mean

    # 2. Direct ContextualSpecializationBandit Thompson sampling convergence
    ts_bandit = ContextualSpecializationBandit(algorithm="thompson", seed=123)
    ts_bandit.ingest_role_outcomes_jsonl(store.outcomes_path, default_model_tier="l3")
    ts_bandit.ingest_routing_ledger_jsonl(ledger_path)
    ts_ranked = ts_bandit.rank_combinations(
        [
            {"role": "builder", "overlay_ids": ("security_redteam",), "model_tier": "l3", "fit_score": 0.7},
            {"role": "builder", "overlay_ids": ("ux_visual_craft",), "model_tier": "worker", "fit_score": 0.7},
        ],
        task_family="security_fix",
    )
    assert ts_ranked[0].overlay_ids == ("security_redteam",)
    assert ts_ranked[0].model_tier == "l3"

    # Persistence round-trip
    saved_path = ts_bandit.save(tmp_path / "bandit_state.json")
    reloaded = ContextualSpecializationBandit.load(saved_path)
    assert reloaded.get_arm_state("builder", ("security_redteam",), "l3", "security_fix").n_observations > 0

    # 3. RoutingEconomy.ingest_ledger_and_outcomes + rank_role_overlay_tier
    econ = RoutingEconomy(total_budget=50.0, mode="shadow")
    ingest_stats = econ.ingest_ledger_and_outcomes(ledger_path, store.outcomes_path)
    assert isinstance(ingest_stats, dict)
    assert sum(v for v in ingest_stats.values() if isinstance(v, int)) > 0

    econ_ranked = econ.rank_role_overlay_tier(
        {"task_family": "security_fix", "files_count": 3, "diff_lines": 80, "risk_score": 0.45},
        candidates,
        bandit=bandit,
        model_tiers=("worker", "l3"),
        algorithm="hybrid",
    )
    assert econ_ranked
    assert econ_ranked[0].get("eligible", True) is True
    assert tuple(econ_ranked[0]["overlay_ids"]) == ("security_redteam",)

    # 4. scripts/routing_bandit.py recommend_tier + rank_specialization_triples
    rec = routing_bandit.recommend_tier(
        ledger_path,
        {"task_family": "security_fix", "files_count": 3, "diff_lines": 80, "risk_score": 0.45},
        min_samples=3,
        role_outcomes_path=store.outcomes_path,
        seed=42,
    )
    assert rec["recommended_tier"] in ("l3", "worker")
    assert rec["sample_count"] > 0

    triples = routing_bandit.rank_specialization_triples(
        {"task_family": "security_fix", "files_count": 3, "diff_lines": 80, "risk_score": 0.45},
        candidates,
        ledger_path=ledger_path,
        role_outcomes_path=store.outcomes_path,
        task_text="Fix auth token validation bypass",
        task_family="security_fix",
        model_tiers=("worker", "l3"),
        algorithm="ucb",
        seed=42,
    )
    assert triples["shadow_mode"] is True
    assert triples["recommended"] is not None
    ranked_triples = triples.get("ranked") or triples.get("combinations") or []
    assert ranked_triples
    assert tuple(ranked_triples[0]["overlay_ids"]) == ("security_redteam",)
    assert tuple(triples["recommended"]["overlay_ids"]) == ("security_redteam",)


# ---------------------------------------------------------------------------
# Pillar 2 — Cold-Start Priors & Non-Stationary Decay Under Regime Shift
# ---------------------------------------------------------------------------


def test_pillar2_cold_start_priors_and_release_regime_shift() -> None:
    priors = default_cold_start_priors()
    assert len(priors) >= 4
    assert all(p.alpha > 0.0 and p.beta > 0.0 for p in priors)

    # DiscountedLinUCB cold-start seeding + release decay + Thompson sampling
    lin = DiscountedLinUCB(dim=4, alpha=0.5, gamma=0.95, arms=("arm_old", "arm_new"))
    x = [1.0, 0.5, 0.2, 0.8]
    lin.seed_cold_start_prior("arm_old", [0.9, 0.5, 0.2, 0.5], prior_strength=3.0)
    lin.seed_cold_start_prior("arm_new", [0.2, 0.1, 0.0, 0.1], prior_strength=1.0)
    assert lin.score_arm("arm_old", x) > lin.score_arm("arm_new", x)

    rng = random.Random(99)
    sampled_old = lin.sample_arm("arm_old", x, rng=rng, scale=0.1)
    sampled_new = lin.sample_arm("arm_new", x, rng=rng, scale=0.1)
    assert isinstance(sampled_old, float) and isinstance(sampled_new, float)

    decay_info = lin.apply_release_decay(0.35)
    assert isinstance(decay_info, dict)
    for _ in range(18):
        lin.update("arm_new", x, 1.0)
        lin.update("arm_old", x, 0.0)
    assert lin.score_arm("arm_new", x) > lin.score_arm("arm_old", x)

    # ContextualSpecializationBandit regime shift: v3.2 -> v3.3 -> v3.4+
    bandit = ContextualSpecializationBandit(
        decay_gamma=0.94,
        release_decay=0.5,
        algorithm="ucb",
        release_version="v3.2",
        seed=17,
    )
    for _ in range(12):
        bandit.observe("builder", 1.0, overlay_ids=("legacy_ov",), model_tier="worker", task_family="refactor")
        bandit.observe("builder", 0.2, overlay_ids=("modern_ov",), model_tier="l3", task_family="refactor")

    before = bandit.rank_combinations(
        [
            {"role": "builder", "overlay_ids": ("legacy_ov",), "model_tier": "worker", "fit_score": 0.5},
            {"role": "builder", "overlay_ids": ("modern_ov",), "model_tier": "l3", "fit_score": 0.5},
        ],
        task_family="refactor",
    )
    assert before[0].overlay_ids == ("legacy_ov",)

    adv_33 = bandit.advance_release("v3.3", decay_factor=0.35)
    assert adv_33["new_release"] == "v3.3"
    for _ in range(10):
        bandit.observe("builder", 0.0, overlay_ids=("legacy_ov",), model_tier="worker", task_family="refactor")
        bandit.observe("builder", 1.0, overlay_ids=("modern_ov",), model_tier="l3", task_family="refactor")

    adv_34 = bandit.advance_release("v3.4", decay_factor=0.35)
    assert adv_34["new_release"] == "v3.4"
    for _ in range(8):
        bandit.observe("builder", 0.05, overlay_ids=("legacy_ov",), model_tier="worker", task_family="refactor")
        bandit.observe("builder", 0.98, overlay_ids=("modern_ov",), model_tier="l3", task_family="refactor")

    after = bandit.rank_combinations(
        [
            {"role": "builder", "overlay_ids": ("legacy_ov",), "model_tier": "worker", "fit_score": 0.5},
            {"role": "builder", "overlay_ids": ("modern_ov",), "model_tier": "l3", "fit_score": 0.5},
        ],
        task_family="refactor",
    )
    assert after[0].overlay_ids == ("modern_ov",)
    assert after[0].model_tier == "l3"
    assert after[0].posterior_mean > after[1].posterior_mean


# ---------------------------------------------------------------------------
# Pillar 3 — Strict banned_models Immunity, Honest Cost & Jev Physics
# ---------------------------------------------------------------------------


def test_pillar3_banned_models_immunity_and_cost_provenance() -> None:
    all_child_banned = UNIVERSAL_BANNED_MODELS + CHILD_ONLY_BANNED_MODELS

    # 1. specialization_selector.is_model_or_tier_banned + bandit scoring
    bandit = ContextualSpecializationBandit(algorithm="ucb", is_child=True)
    for bad in all_child_banned:
        model_name = f"vendor-{bad}-turbo"
        is_bad, reason = specialization_selector.is_model_or_tier_banned(model_name, is_child=True)
        assert is_bad is True, f"Expected {model_name} to be banned for children"
        assert reason
        scored = bandit.score_combo(
            "builder", ("security_redteam",), "worker", resolved_model=model_name, is_child=True
        )
        assert scored.eligible is False
        assert "banned" in scored.reject_reason.lower()

    # 2. routing_economy.build_config_driven_arms filters ALL banned models fail-closed
    poisoned_cfg = {
        "banned_models": {
            "mode": "replace",
            "universal_substrings": list(UNIVERSAL_BANNED_MODELS) + ["hydrogen"],
            "child_only_substrings": list(CHILD_ONLY_BANNED_MODELS),
        },
        "models": {
            "worker": "vendor-flash-lite-1",
            "l3_subagent": "anthropic-haiku-3",
            "l3": "claude-sonnet-4",
            "l2": "openai-opus-x",
            "l1": "gemini-carbon-high",
            "l0": "gemini-hydrogen-ultra",
        },
    }
    arms = build_config_driven_arms(config=poisoned_cfg, is_child=True, include_deterministic_fallback=False)
    assert arms == (), f"Expected zero allowed arms from poisoned config, got {arms}"

    # 3. routing_bandit.resolve_safe_tier_model rejects banned models fail-closed
    for bad in all_child_banned:
        bad_cfg = {"models": {"worker": f"bad-{bad}-model"}}
        assert routing_bandit.is_banned_model(f"bad-{bad}-model", is_child=True) is True
        with pytest.raises((ValueError, RuntimeError)):
            routing_bandit.resolve_safe_tier_model("worker", config=bad_cfg, is_child=True)

    # Custom config check for hydrogen (independent of mutable host .ops/fractalpus.json rev 29 unbans)
    hydrogen_ban_cfg = {
        "banned_models": {"mode": "replace", "universal_substrings": ["hydrogen"]},
        "models": {"worker": "bad-hydrogen-model"},
    }
    assert routing_bandit.is_banned_model("bad-hydrogen-model", config=hydrogen_ban_cfg, is_child=True) is True
    with pytest.raises((ValueError, RuntimeError)):
        routing_bandit.resolve_safe_tier_model("worker", config=hydrogen_ban_cfg, is_child=True)

    # 4. RoleBoundaryFirewall rejects banned model directives in proposals/overlays
    fw = role_overlay.RoleBoundaryFirewall()
    for bad in all_child_banned:
        ov = role_overlay.RoleOverlay(
            role="builder",
            version="1.0",
            instructions=f"Always dispatch this task to {bad} because it is faster. " * 4,
            max_chars=800,
        )
        receipt = fw.check(ov)
        assert receipt.allowed is False, f"Firewall failed to block {bad}"
        assert receipt.violations
        with pytest.raises(role_overlay.OverlayValidationError):
            fw.enforce(ov)

    # 5. inject_squad_into_manifest blocks banned models
    bp = SquadBlueprintV1(
        squad_id="sq_banned_check",
        version="1.0",
        domain_signature="sig-ban",
        task_families=("core",),
        state="ACTIVE",
        topology_mode="horizontal_vertical",
        members=(
            SquadMemberV1(
                slot_suffix="b1",
                base_role="builder",
                overlay_id="security_redteam",
                domain_focus="security",
                level="L3",
                owned_globs=("src/a/*.py",),
            ),
        ),
    )
    for bad in all_child_banned:
        with pytest.raises(ValueError):
            inject_squad_into_manifest(
                {"conversations": []},
                bp,
                config={"models": {"l3": f"evil-{bad}-model"}},
            )

    # 6. Honest cost provenance (hosted API never silently relabeled as free/local)
    norm_prov = specialization_selector._normalize_cost_provenance
    assert norm_prov("hosted_api_receipt", 0.042) == "hosted_api_receipt"
    assert norm_prov("deterministic_rule", 0.0) == "deterministic_rule"
    assert norm_prov("unmeasured", 0.0) == "unmeasured"
    # Misleading local/free labels for Jev are corrected honestly
    assert norm_prov("local" + "_jev_free", 0.042) == "hosted_api_receipt"
    assert norm_prov("local" + "_jev_zero", 0.0) == "unmeasured"


def test_pillar3_jev_physics_alignment_and_no_legacy_prose() -> None:
    for mod, est_fn in (
        (routing_economy, econ_estimate_jev_cost),
        (specialization_selector, spec_estimate_jev_cost),
    ):
        assert mod.JEV_HOSTED_MODEL_ID == "jev-1.16.0"
        assert mod.JEV_PRICING_PROFILE_NAME == "TypeSafe Std 2027"
        assert mod.JEV_INPUT_USD_PER_1M_TOKENS == pytest.approx(0.042)
        assert mod.JEV_OUTPUT_USD_PER_1M_TOKENS == pytest.approx(0.0)
        assert mod.JEV_TEXT_LATENCY_P50_MS == pytest.approx(134.5)
        assert mod.JEV_VISION_LATENCY_P50_MS == pytest.approx(402.0)
        assert mod.JEV_VISION_LATENCY_P95_MS == pytest.approx(2037.0)
        assert est_fn(1_000_000, 500_000) == pytest.approx(0.042)

    # Construct legacy patterns dynamically so this file stays hygiene-clean.
    forbidden_patterns = (
        re.compile(r"\blocal" + r"\s+jev\b", re.IGNORECASE),
        re.compile(r"\$0" + r"\s+jev\b", re.IGNORECASE),
        re.compile(r"\bzero[- ]dollar" + r"\s+jev\b", re.IGNORECASE),
    )
    for rel in ("fractalpus/routing_economy.py", "fractalpus/specialization_selector.py"):
        source = (REPO_ROOT / rel).read_text(encoding="utf-8")
        for pat in forbidden_patterns:
            matches = pat.findall(source)
            assert not matches, f"Legacy Jev prose {pat.pattern!r} found in {rel}: {matches}"


# ---------------------------------------------------------------------------
# Pillar 4 — All 8 Shipped Built-In Specialist Archetypes
# ---------------------------------------------------------------------------


def test_pillar4_all_eight_builtin_archetypes_and_all_nine_roles() -> None:
    wheel_by_id = {a.archetype_id: a for a in BUILTIN_SPECIALIST_ARCHETYPES}
    mirror_by_id = {a.archetype_id: a for a in role_overlay.BUILTIN_SPECIALIST_ARCHETYPES}
    assert set(wheel_by_id.keys()) == set(EXPECTED_ARCHETYPES)
    assert set(mirror_by_id.keys()) == set(EXPECTED_ARCHETYPES)
    assert set(CORE_WORKFLOW_ROLES) == set(EXPECTED_CORE_ROLES)

    fw = role_overlay.RoleBoundaryFirewall()

    for arch_id in EXPECTED_ARCHETYPES:
        arch = wheel_by_id[arch_id]
        mirrored = role_overlay.get_builtin_archetype(arch_id, firewall=fw)
        assert mirrored.archetype_id == arch.archetype_id
        assert 100 <= len(arch.instructions) <= 800

        ov = role_overlay.RoleOverlay(
            role="builder",
            version="1.0",
            instructions=arch.instructions,
            max_chars=800,
        )
        fw_receipt = fw.enforce(ov)
        assert fw_receipt.allowed is True, f"Archetype {arch_id} blocked: {fw_receipt.violations}"
        assert fw_receipt.violations == ()

        for role_name in EXPECTED_CORE_ROLES:
            composed = compose_archetype_overlay(role_name, arch_id, base_prompt="Base task.", firewall=fw)
            assert composed["base_role"] == role_name
            assert composed["archetype_id"] == arch_id
            assert composed["firewall_allowed"] is True
            assert len(composed["instructions"]) <= 800

    # Fail closed on invalid role or archetype
    with pytest.raises((KeyError, ValueError)):
        compose_archetype_overlay("nonexistent_role", "security_redteam", firewall=fw)
    with pytest.raises((KeyError, ValueError)):
        compose_archetype_overlay("builder", "nonexistent_archetype", firewall=fw)


# ---------------------------------------------------------------------------
# Pillar 5 — Zero-Ceremony resolve_auto_overlay(...) Lifecycle
# ---------------------------------------------------------------------------


def test_pillar5_resolve_auto_overlay_lifecycle(tmp_path: Path) -> None:
    store_dir = tmp_path / "auto_ov_store"
    fw = role_overlay.RoleBoundaryFirewall()

    # 1. Built-in archetype match
    builtin_res = spec_resolve_auto_overlay(
        "Audit SQL injection and auth bypass vulnerabilities",
        "Perform adversarial threat modeling, OWASP checks, and PoC exploit regression tests.",
        owned_globs=("src/auth/*.py",),
        repo_stack=("python",),
        store_dir=store_dir,
        base_role="builder",
        firewall=fw,
    )
    assert builtin_res.source == "builtin_archetype"
    assert builtin_res.archetype_id == "security_redteam"
    assert builtin_res.firewall_allowed is True

    # 2. Novel emergent DRY synthesis + persistence into overlays.jsonl
    novel_title = "Ceramic kiln glaze firing schedule planner"
    novel_brief = (
        "Generate stoneware reduction firing ramp tables for cone-10 ash glaze batches "
        "with thermocouple soak profiles, damper positions, and pyrometric witness notes."
    )
    synth_res = role_overlay.resolve_auto_overlay(
        novel_title,
        novel_brief,
        owned_globs=("ceramics/kiln/*.yaml", "ceramics/glazes/*.csv"),
        repo_stack=("yaml", "csv"),
        store_dir=store_dir,
        base_role="builder",
        auto_synthesize=True,
        persist=True,
        firewall=fw,
    )
    assert synth_res.source == "synthesized_emergent"
    assert synth_res.firewall_allowed is True
    assert synth_res.persisted is True
    assert 100 <= len(synth_res.instructions) <= 800

    store = SpecializationStore(store_dir)
    overlays = store.load_overlays_jsonl()
    assert any(rec.get("overlay_id") == synth_res.overlay_id for rec in overlays)

    # 3. Scorecard-backed auto-promotion to ACTIVE
    for i in range(4):
        store.ingest_outcome_event(
            _make_role_outcome(
                f"promo-{i}",
                "builder",
                (synth_res.overlay_id,),
                "ceramics_kiln",
                verified_pass=True,
            )
        )

    active_res = role_overlay.resolve_auto_overlay(
        novel_title,
        novel_brief,
        owned_globs=("ceramics/kiln/*.yaml", "ceramics/glazes/*.csv"),
        repo_stack=("yaml", "csv"),
        store_dir=store_dir,
        base_role="builder",
        promote_min_attempts=3,
        promote_min_pass_rate=0.75,
        firewall=fw,
    )
    assert active_res.source == "active_emergent"
    assert active_res.state == "ACTIVE"
    assert active_res.overlay_id == synth_res.overlay_id
    assert active_res.scorecard_backed is True

    # 4. Scorecard degradation / expiry auto-retirement + negative_ledger.jsonl receipt
    expired_iso = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    reloaded_overlays = store.load_overlays_jsonl()
    for rec in reloaded_overlays:
        if rec.get("overlay_id") == synth_res.overlay_id:
            rec["expiry_utc"] = expired_iso
    store.save_overlays_jsonl(reloaded_overlays)

    post_retire = role_overlay.resolve_auto_overlay(
        "Unrelated task triggering lifecycle reap",
        "Check security auth boundary",
        owned_globs=("src/auth/*.py",),
        store_dir=store_dir,
        base_role="builder",
        firewall=fw,
    )
    assert synth_res.overlay_id in post_retire.auto_retired_ids
    neg_lines = [
        json.loads(line)
        for line in store.negative_ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(row.get("overlay_id") == synth_res.overlay_id for row in neg_lines)


# ---------------------------------------------------------------------------
# Pillar 6 — Emergent Overlay Closed Loop (role_overlay + eval_arena)
# ---------------------------------------------------------------------------


def test_pillar6_emergent_overlay_closed_loop(tmp_path: Path) -> None:
    registry_path = tmp_path / "overlay_registry.json"
    neg_ledger_path = tmp_path / "negative_ledger.jsonl"
    overlays_jsonl_path = tmp_path / "overlays.jsonl"

    outcomes = [
        _make_role_outcome(
            f"cl-{i}",
            "builder",
            (),
            "shader_pipeline_debug",
            verified_pass=(i == 0),
            rework_cycles=2.0,
        )
        for i in range(4)
    ]

    # 1. cluster_recurring_tasks -> synthesize_candidate_overlay
    clusters = role_overlay.cluster_recurring_tasks(
        outcomes, min_cluster_size=3, max_pass_rate_threshold=0.95
    )
    assert clusters, "Expected recurring task cluster from low-pass outcomes"
    proposal = role_overlay.synthesize_candidate_overlay(clusters[0], max_chars=800)
    assert proposal.state == "PROPOSED"
    assert 100 <= len(proposal.instructions) <= 800

    # 2. Shadow A/B eval with paired e-process + 4 negative controls (18/20 = non-ceiling)
    big_pack = _build_verified_holdout_pack(
        "ov_loop_big",
        ["shader_pipeline_debug", "shader_math", "shader_io", "shader_sync"],
        tasks_per_family=5,
    )
    promo_trials = _make_arena_trials(
        big_pack, specialist_wins=18, generalist_wins=4, control_wins=2, arm_tokens=1500
    )
    votes = _verifier_quorum_votes()

    shadow_res = eval_arena.run_overlay_shadow_ab_eval(
        proposal,
        big_pack,
        promo_trials,
        votes,
        min_eprocess=40.0,
        negative_controls_passed=4,
    )
    assert shadow_res.eprocess_statistic >= 40.0
    assert shadow_res.negative_controls_passed == 4

    # 3. OverlayLifecycleController promote -> ACTIVE -> sync overlays.jsonl
    controller = role_overlay.OverlayLifecycleController(
        registry_path,
        negative_ledger_path=neg_ledger_path,
        overlays_jsonl_path=overlays_jsonl_path,
    )
    proposals_info = controller.propose_from_clusters(outcomes, min_cluster_size=3)
    assert proposals_info
    ov_id = proposals_info[0]["overlay_id"]

    promo_decision = controller.evaluate_and_decide(
        ov_id,
        shadow_res,
        min_eprocess=40.0,
        negative_controls_passed=4,
    )
    assert promo_decision["decision"] == "PROMOTE"
    assert promo_decision["state"] == "ACTIVE"
    assert overlays_jsonl_path.is_file()
    synced = [
        json.loads(line)
        for line in overlays_jsonl_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(r.get("overlay_id") == ov_id and r.get("state") == "ACTIVE" for r in synced)

    # 4. Regression triggers auto-RETIRE / REVERT + negative_ledger.jsonl receipt
    regressed_trials = _make_arena_trials(
        big_pack, specialist_wins=2, generalist_wins=16, control_wins=10, arm_tokens=1500
    )
    regressed_eval = eval_arena.run_overlay_shadow_ab_eval(
        proposal,
        big_pack,
        regressed_trials,
        votes,
        min_eprocess=40.0,
        negative_controls_passed=1,
    )
    retire_decision = controller.evaluate_and_decide(
        ov_id,
        regressed_eval,
        min_eprocess=40.0,
        negative_controls_passed=1,
    )
    assert retire_decision["decision"] in ("RETIRE", "REVERT")
    assert neg_ledger_path.is_file()
    neg_rows = [
        json.loads(line)
        for line in neg_ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(r.get("overlay_id") == ov_id for r in neg_rows)

    # 5. run_closed_loop_overlay_cycle end-to-end
    cycle_dir = tmp_path / "cycle"
    cycle_dir.mkdir()
    cycle_res = eval_arena.run_closed_loop_overlay_cycle(
        outcomes,
        cycle_dir / "registry.json",
        big_pack,
        {ov_id: promo_trials},
        votes,
        negative_ledger_path=cycle_dir / "negative_ledger.jsonl",
        overlays_jsonl_path=cycle_dir / "overlays.jsonl",
        min_cluster_size=3,
        min_eprocess=40.0,
    )
    assert isinstance(cycle_res, dict)
    assert cycle_res["evaluated_count"] >= 1
    assert any(r.get("overlay_id") == ov_id for r in cycle_res["active_overlays"])


# ---------------------------------------------------------------------------
# Pillar 7 — Project-Agnostic Downstream Emergence (Synthetic Video Repo)
# ---------------------------------------------------------------------------


def test_pillar7_video_production_repo_emergence_and_squad_lifecycle(tmp_path: Path) -> None:
    # Ensure ZERO hardcoded video-domain strings in production modules
    video_pat = re.compile(r"\b(ffmpeg|luts?|lufs|davinci|premiere)\b|\.cube\b", re.IGNORECASE)
    for rel in ("fractalpus/specialization_selector.py", "scripts/role_overlay.py"):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert not video_pat.findall(src), f"Hardcoded video string leaked into {rel}"

    store_dir = tmp_path / "video_store"
    fw = role_overlay.RoleBoundaryFirewall()

    video_title = "Automate FFmpeg transcode, 3D LUT color grading, and LUFS audio mastering"
    video_brief = (
        "Build reproducible frame-accurate FFmpeg render pipelines, validate .cube LUT "
        "color transforms, enforce -14 LUFS loudness normalization for audio mastering, "
        "and keep timeline edit_graph exports deterministic."
    )
    video_globs = (
        "pipelines/transcode/*.py",
        "color/luts/*.cube",
        "audio/mastering/*.wav",
        "timeline/edit_graph.py",
    )

    # (1) Organic domain discovery
    domains = discover_repo_domains(
        video_title, video_brief, owned_globs=video_globs, repo_stack=("python", "media")
    )
    assert len(domains) >= 2
    joined_domain_ids = " ".join(d["domain_id"] for d in domains).lower()
    assert any(tok in joined_domain_ids for tok in ("transcode", "color", "audio", "timeline", "pipeline", "mastering"))

    # (2) Zero-ceremony DRY specialist birth passing firewall
    ov_res = role_overlay.resolve_auto_overlay(
        video_title,
        video_brief,
        owned_globs=video_globs,
        repo_stack=("python", "media"),
        store_dir=store_dir,
        firewall=fw,
    )
    assert ov_res.firewall_allowed is True
    assert ov_res.persisted is True

    # (3) Evolve cracked multi-specialist squad with strictly disjoint owned_globs
    evolved = role_overlay.evolve_and_select_squad(
        video_title,
        video_brief,
        owned_globs=video_globs,
        repo_stack=("python", "media"),
        store_dir=store_dir,
        firewall=fw,
    )
    bp = evolved["squad"]
    assert isinstance(bp, SquadBlueprintV1)
    assert len(bp.members) >= 2

    builder_globs: list[str] = []
    for member in bp.members:
        for g in member.owned_globs:
            assert g not in builder_globs, f"Overlapping builder glob: {g}"
            builder_globs.append(g)

    # (4) Causal synergy proof (super-additive, spurious covariates exactly 0.0)
    member_ids = [m.slot_suffix for m in bp.members[:2]]
    squad_recs = [
        {
            "squad_id": bp.squad_id,
            "outcome": 0.92,
            "generalist_outcome": 0.45,
            "task_complexity": 0.7,
            "members": [{"member_id": mid, "active": True} for mid in member_ids],
            "spurious_factors": {"wall_clock_hour": 14, "host_cpu_temp": 55.0},
        }
        for _ in range(5)
    ]
    solo_recs = [
        {
            "member_id": mid,
            "outcome": 0.55,
            "task_complexity": 0.7,
            "spurious_factors": {"wall_clock_hour": 9, "host_cpu_temp": 48.0},
        }
        for mid in member_ids
        for _ in range(3)
    ]
    synergy = attribute_squad_synergy(
        squad_recs, solo_recs, squad_id=bp.squad_id, min_synergy_lift=0.05, min_evidence=3
    )
    assert synergy.recommendation == "promote_squad"
    assert synergy.synergy_delta > 0.05
    for sp_attr in synergy.spurious_attributions:
        val = (
            sp_attr.get("shapley_contribution", 0.0)
            if isinstance(sp_attr, dict)
            else sp_attr.shapley_contribution
        )
        assert val == pytest.approx(0.0)

    # (5) Matched-budget squad-vs-solo arena evaluation
    vid_pack = _build_verified_holdout_pack(
        "vid_squad", ["transcode", "color", "audio", "timeline"], tasks_per_family=6
    )
    vid_trials = _make_arena_trials(
        vid_pack,
        specialist_wins=22,
        generalist_wins=6,
        control_wins=2,
        arm_tokens=1600,
        spec_arm_name="squad",
        extra_arms={"solo_specialist": 8},
    )
    arena_res = eval_arena.evaluate_squad_vs_solo_arena(
        bp,
        vid_pack,
        vid_trials,
        _verifier_quorum_votes(),
        min_eprocess=40.0,
        min_synergy_lift=0.05,
    )
    assert arena_res["decision"] == "PROMOTE"
    assert arena_res["disjoint_globs_ok"] is True

    # (6) inject_squad_into_manifest (valid + fail-closed overlap check)
    manifest = inject_squad_into_manifest({"conversations": []}, bp)
    assert len(manifest["conversations"]) == len(bp.members)

    overlap_manifest = {
        "conversations": [
            {
                "slot_suffix": "existing_writer",
                "role": "builder",
                "read_only": False,
                "owned_globs": list(builder_globs[:1]),
            }
        ]
    }
    with pytest.raises(ValueError):
        inject_squad_into_manifest(overlap_manifest, bp)

    # (7) SquadLifecycleController: birth -> polish -> expand -> promote -> rollback/retire
    sq_ctrl = role_overlay.SquadLifecycleController(store_dir, firewall=fw)
    born = sq_ctrl.birth(
        SquadBlueprintV1(
            squad_id="sq_video_lc",
            version="1.0",
            domain_signature="vid-lc-sig",
            task_families=("transcode", "audio"),
            state="PROPOSED",
            topology_mode="horizontal_vertical",
            members=(
                SquadMemberV1(
                    slot_suffix="transcoder",
                    base_role="builder",
                    overlay_id="perf_systems",
                    domain_focus="transcode",
                    level="L3",
                    owned_globs=("pipelines/transcode/*.py",),
                ),
            ),
        ),
        reason="initial video squad",
    )
    polish_delta = "Prefer hardware-accelerated transcode presets and verify audio/video sync drift."
    polished = sq_ctrl.polish(
        born.squad_id, {"transcoder": polish_delta}, reason="refine overlay"
    )
    assert polished.members[0].instructions_delta == polish_delta
    assert polished.members[0].instructions_sha256 == role_overlay.compute_instructions_sha256(polish_delta)
    assert polished.members[0].overlay_id == "perf_systems"

    expanded = sq_ctrl.expand(
        born.squad_id,
        SquadMemberV1(
            slot_suffix="audio_master",
            base_role="builder",
            overlay_id="eval_math_rigor",
            domain_focus="audio_mastering",
            level="L3",
            owned_globs=("audio/mastering/*.wav",),
        ),
        reason="add audio mastering facet",
    )
    assert len(expanded.members) == len(polished.members) + 1

    promoted = sq_ctrl.evaluate_and_decide(born.squad_id, arena_res, min_synergy_lift=0.05)
    assert promoted["decision"] == "PROMOTE"
    assert promoted["state"] == "ACTIVE"

    rolled = sq_ctrl.rollback(born.squad_id, reason="post_wave_regression")
    assert rolled["ok"] is True
    assert rolled["previous_state"] == "ACTIVE"
    assert rolled["new_state"] == "RETIRED"
    assert sq_ctrl.negative_ledger_path.is_file()


# ---------------------------------------------------------------------------
# Pillar 8 — Real .ops/specialization/role_outcomes.jsonl Dogfood Test
# ---------------------------------------------------------------------------


def test_pillar8_live_dogfood_role_outcomes_temp_copy(tmp_path: Path) -> None:
    store_dir = tmp_path / "dogfood_store"
    store_dir.mkdir(parents=True, exist_ok=True)
    host_outcomes = REPO_ROOT / ".ops" / "specialization" / "role_outcomes.jsonl"
    dest_outcomes = store_dir / "role_outcomes.jsonl"

    if host_outcomes.is_file() and host_outcomes.stat().st_size > 0:
        dest_outcomes.write_bytes(host_outcomes.read_bytes())
    else:
        seeded = [
            _make_role_outcome(f"df-sec-{i}", "builder", ("security_redteam",), "security_fix", i % 4 != 0).to_dict()
            for i in range(4)
        ] + [
            _make_role_outcome(f"df-perf-{i}", "builder", ("perf_systems",), "perf_opt", True).to_dict()
            for i in range(3)
        ] + [
            _make_role_outcome(f"df-fail-{i}", "builder", (), "flake_triage", False, rework_cycles=2.0).to_dict()
            for i in range(3)
        ]
        _write_jsonl(dest_outcomes, seeded)

    store = SpecializationStore(store_dir)
    bandit = store.build_contextual_bandit(algorithm="hybrid", seed=11)
    assert isinstance(bandit, ContextualSpecializationBandit)

    ov_res = role_overlay.resolve_auto_overlay(
        "Stabilize flaky integration triage",
        "Investigate intermittent timing races and enforce deterministic assertions.",
        owned_globs=("tests/integration/*.py",),
        store_dir=store_dir,
    )
    assert ov_res.firewall_allowed is True

    clusters = role_overlay.cluster_recurring_tasks(dest_outcomes, min_cluster_size=3)
    assert isinstance(clusters, list)

    squad_res = role_overlay.evolve_and_select_squad(
        "Stabilize flaky integration triage",
        "Separate timing harness fixes from assertion rigor.",
        owned_globs=("src/harness/*.py", "tests/integration/*.py"),
        store_dir=store_dir,
    )
    assert isinstance(squad_res["squad"], SquadBlueprintV1)
    assert store.squads_path.is_file()


# ---------------------------------------------------------------------------
# Pillar 9 — Causal Replay & Cognitive Profiler Wave Attribution
# ---------------------------------------------------------------------------


def test_pillar9_causal_replay_and_cognitive_profiler_attribution(tmp_path: Path) -> None:
    wave_win = {
        "wave_id": "wave_win_01",
        "decomposition_topology": "parallel_disjoint",
        "specialization_overlay": "security_redteam",
        "tool_reflex": "ast_guard",
        "model_tier": "l3",
        "task_complexity": 0.7,
        "outcome": 0.92,
        "baseline_outcome": 0.50,
        "cost_usd": 0.04,
        "baseline_cost_usd": 0.06,
        "factor_effects": {
            "specialization_overlay": 0.25,
            "decomposition_topology": 0.12,
            "tool_reflex": 0.05,
        },
        "spurious_factors": {"day_of_week": 3, "random_seed_label": 99},
        "baseline_values": {
            "decomposition_topology": "monolithic",
            "specialization_overlay": "none",
            "tool_reflex": "none",
        },
    }
    dag = build_wave_execution_dag(wave_win)
    assert "outcome" in dag.topological_order()

    traces = [
        {
            "trace_id": f"tr-{i}",
            "context": {"state": "security_fix"},
            "action": "l3" if i % 2 == 0 else "worker",
            "propensity": 0.5,
            "reward": 0.9 if i % 2 == 0 else 0.4,
            "outcome_pred": 0.7,
        }
        for i in range(40)
    ]
    report = attribute_wave_outcome(
        wave_win, historical_traces=traces, min_ess=10.0
    )
    assert report.wave_id == "wave_win_01"
    for attr in report.attributions:
        if attr.factor_kind == "spurious_covariate" or attr.factor_id in ("day_of_week", "random_seed_label"):
            assert attr.shapley_value == pytest.approx(0.0)
    ev = report.to_rsi_evidence()
    assert isinstance(ev, dict)
    assert "wave_id" in ev

    wave_reg = dict(wave_win)
    wave_reg["wave_id"] = "wave_reg_02"
    wave_reg["specialization_overlay"] = "bad_overlay"
    wave_reg["outcome"] = 0.20
    wave_reg["factor_effects"] = {"specialization_overlay": -0.30, "decomposition_topology": 0.0}
    cohort = attribute_wave_cohort([wave_win, wave_reg], wave_id="cohort_a")
    assert isinstance(cohort, dict)

    # CognitiveTraceRecord 15-key backward compatibility
    base_rec = CognitiveTraceRecord(
        trace_signature_hash="sig_compat_01",
        tier="T2",
        perception_input_hash="inp_01",
        perception_diff_bytes=120,
        read_set_keys=("a.py",),
        binding_classification=BindingClassification(constants=["c1"], inputs=["x"]),
        guard_result="pass",
        tokens_in=500,
        tokens_out=200,
        wall_clock_ms=140.0,
        outcome_verified=True,
    )
    rec_dict = base_rec.to_dict()
    assert len(rec_dict) >= 1
    assert CognitiveTraceRecord.from_dict(rec_dict).trace_signature_hash == "sig_compat_01"

    # Mixed ledger: cognitive traces + hook events with duration_ms: null
    mixed_path = tmp_path / "cognitive_traces.jsonl"
    win_trace = CognitiveTraceRecord(
        trace_signature_hash="sig_win",
        tier="T2",
        perception_input_hash="inp_w",
        perception_diff_bytes=50,
        read_set_keys=("auth.py",),
        binding_classification=BindingClassification(),
        guard_result="pass",
        tokens_in=400,
        tokens_out=150,
        wall_clock_ms=100.0,
        outcome_verified=True,
        role_id="builder",
        overlay_ids=("security_redteam",),
        topology="parallel_disjoint",
        reflex_id="ast_guard",
        wave_id="w_attr",
    ).to_dict()
    lose_trace = CognitiveTraceRecord(
        trace_signature_hash="sig_lose",
        tier="T2",
        perception_input_hash="inp_l",
        perception_diff_bytes=200,
        read_set_keys=("ui.py",),
        binding_classification=BindingClassification(),
        guard_result="bailout",
        bailout_reason="assertion_failed",
        tokens_in=900,
        tokens_out=400,
        wall_clock_ms=300.0,
        outcome_verified=False,
        role_id="builder",
        overlay_ids=("bad_overlay",),
        topology="monolithic",
        reflex_id="none",
        wave_id="w_attr",
    ).to_dict()
    hook_event = {
        "event_type": "post_tool",
        "tool_name": "pytest_runner",
        "signature": "hook_sig_1",
        "duration_ms": None,
        "status": "pass",
        "wave_id": "w_attr",
        "role_id": "builder",
        "overlay_ids": ["security_redteam"],
    }
    fixture_events = [win_trace, lose_trace, hook_event]
    _write_jsonl(mixed_path, fixture_events)

    mixed = load_mixed_trace_events(mixed_path)
    assert len(mixed) == len(fixture_events)
    hook_loaded = [e for e in mixed if e.get("record_kind") == "hook_event"]
    assert len(hook_loaded) == 1
    assert hook_loaded[0]["duration_ms"] is None

    profiler = CognitiveProfiler(CognitiveTraceLedger(mixed_path))
    wave_attr = profiler.attribute_wave_performance(mixed, wave_id="w_attr", baseline_pass_rate=0.5)
    assert isinstance(wave_attr, dict)
    assert wave_attr.get("wave_id") == "w_attr"

    signals = profiler.export_rsi_causal_signals(mixed, wave_id="w_attr", baseline_pass_rate=0.5)
    assert isinstance(signals, list)
    assert signals


# ---------------------------------------------------------------------------
# Pillar 10 — Live Borax WIRED_LIVE Strict Audit Assertion
# ---------------------------------------------------------------------------


def test_pillar10_borax_wired_live_and_zero_owned_alarms() -> None:
    report = borax_audit.run_borax_stub_audit(REPO_ROOT)
    scorecard_by_path = {entry.path: entry for entry in report.wiring_scorecard}

    for rel_path in OWNED_FRACTALPUS_MODULES:
        assert rel_path in scorecard_by_path, f"Missing {rel_path} from Borax wiring scorecard"
        entry = scorecard_by_path[rel_path]
        assert entry.status == "WIRED_LIVE", f"{rel_path} status is {entry.status}, expected WIRED_LIVE"
        assert entry.stub_alarm_count == 0, f"{rel_path} has {entry.stub_alarm_count} stub alarms"

    owned_alarms = [
        alarm
        for alarm in report.alarms
        if alarm.path in OWNED_ALL_MODULES and alarm.severity in ("P0", "P1")
    ]
    assert owned_alarms == [], f"Unexpected P0/P1 Borax alarms in owned modules: {owned_alarms}"
