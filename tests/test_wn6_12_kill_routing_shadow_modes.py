"""Behavioral tests for WN6-12 (#3060): Kill hardcoded shadow_mode=True across routing."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from fractalpus.bus_cells.routing_telemetry_cell import (
    _emit_launch_routing_receipt,
    _record_launch_specialization,
    _record_role_outcome_event,
    _resolve_live_policy_mode,
)
from fractalpus.commands.cli_cells._config_defaults import _FALLBACK_DEFAULT_CONFIG
from fractalpus.routing_economy import (
    ArmSpec,
    HarnessKind,
    RoutingDecisionReceiptV1,
    RoutingEconomy,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.routing_bandit import (  # noqa: E402
    rank_specialization_triples,
    recommend_tier,
    record_outcome,
)

_WORKER_MODEL = _FALLBACK_DEFAULT_CONFIG["models"]["worker"]
_L2_MODEL = _FALLBACK_DEFAULT_CONFIG["models"]["l2"]


def test_recommend_tier_defaults_active_and_honors_explicit_shadow_opt_in(tmp_path: Path) -> None:
    ledger = tmp_path / "routing_ledger.jsonl"
    for _ in range(6):
        record_outcome(
            ledger,
            task_features={"domain": "cli", "complexity": "low", "file_count": 1},
            model_tier="worker",
            pass_first_try=True,
            steps=10,
            token_estimate=4000,
        )

    active_rec = recommend_tier(ledger, {"domain": "cli", "complexity": "low", "file_count": 1})
    assert active_rec["shadow_mode"] is False
    assert active_rec["recommended_tier"] == "worker"

    explicit_shadow = recommend_tier(
        ledger,
        {"domain": "cli", "complexity": "low", "file_count": 1},
        shadow_mode=True,
    )
    assert explicit_shadow["shadow_mode"] is True

    cfg_shadow = recommend_tier(
        ledger,
        {"domain": "cli", "complexity": "low", "file_count": 1},
        config={"adaptive_routing": {"mode": "shadow"}},
    )
    assert cfg_shadow["shadow_mode"] is True

    cfg_off = recommend_tier(
        ledger,
        {"domain": "cli", "complexity": "low", "file_count": 1},
        config={"adaptive_routing": {"mode": "off"}},
    )
    assert cfg_off["shadow_mode"] is True


def test_recommend_tier_and_routing_economy_enforce_banned_models_fail_closed(tmp_path: Path) -> None:
    ledger = tmp_path / "routing_ledger.jsonl"
    for _ in range(6):
        record_outcome(
            ledger,
            task_features={"domain": "api", "complexity": "medium"},
            model_tier="worker",
            pass_first_try=True,
            steps=8,
            token_estimate=3000,
        )
        record_outcome(
            ledger,
            task_features={"domain": "api", "complexity": "medium"},
            model_tier="l2",
            pass_first_try=True,
            steps=15,
            token_estimate=8000,
        )

    # Universal ban on worker model -> fail-closed filter selects non-banned tier
    rec_uni = recommend_tier(
        ledger,
        {"domain": "api", "complexity": "medium"},
        config={
            "models": {
                "worker": "claude-sonnet-4",
                "l2": _L2_MODEL,
                "l3": _WORKER_MODEL,
            },
            "banned_models": {
                "universal_substrings": ["claude", "flash_lite", "hydrogen"],
                "child_only_substrings": ["restricted-child-model"],
            },
        },
        is_child=True,
    )
    assert rec_uni["shadow_mode"] is False
    assert rec_uni["tier_scores"]["worker"]["eligible"] is False
    assert rec_uni["recommended_tier"] != "worker"

    # Child-only ban on worker model when is_child=True
    rec_child = recommend_tier(
        ledger,
        {"domain": "api", "complexity": "medium"},
        config={
            "models": {
                "worker": "restricted-child-model",
                "l2": _L2_MODEL,
            },
            "banned_models": {
                "universal_substrings": ["claude", "flash_lite", "hydrogen"],
                "child_only_substrings": ["restricted-child-model"],
            },
        },
        is_child=True,
    )
    assert rec_child["tier_scores"]["worker"]["eligible"] is False
    assert rec_child["recommended_tier"] != "worker"

    # RoutingEconomy active by default + fail-closed banned_models filtering
    arms = (
        ArmSpec(
            arm_id="banned_claude",
            harness=HarnessKind.GEMINI,
            model_or_tool="claude-opus-4",
            cost_units=0.1,
            base_quality=0.95,
            min_risk_floor=0.0,
            max_risk_ceiling=1.0,
        ),
        ArmSpec(
            arm_id="allowed_helium",
            harness=HarnessKind.GEMINI,
            model_or_tool=_L2_MODEL,
            cost_units=1.0,
            base_quality=0.80,
            min_risk_floor=0.0,
            max_risk_ceiling=1.0,
        ),
    )
    econ = RoutingEconomy(arms=arms, banned_substrings=["claude", "flash_lite", "hydrogen"])
    assert econ.mode == "active"
    decision = econ.select_arm({"complexity": "medium", "risk": 0.4}, is_child=True)
    assert decision.shadow_mode is False
    assert decision.arm_id == "allowed_helium"
    assert decision.model_or_tool == _L2_MODEL

    # Explicit shadow opt-in still honored
    econ_shadow = RoutingEconomy(arms=arms, mode="shadow", banned_substrings=["claude"])
    assert econ_shadow.select_arm({"complexity": "medium"}, is_child=True).shadow_mode is True


def test_defaults_and_live_policy_mode_are_active_with_explicit_opt_in() -> None:
    assert _FALLBACK_DEFAULT_CONFIG["adaptive_routing"]["mode"] == "active"
    assert RoutingDecisionReceiptV1().policy_mode == "active"

    assert _resolve_live_policy_mode(None, None, {}) == "active"
    assert _resolve_live_policy_mode("shadow", None, {}) == "shadow"
    assert _resolve_live_policy_mode("off", None, {}) == "off"
    assert _resolve_live_policy_mode(None, None, {"adaptive_routing": {"mode": "shadow"}}) == "shadow"
    assert _resolve_live_policy_mode(None, None, {"routing": {"mode": "off"}}) == "off"


def test_rank_specialization_triples_defaults_active_and_supports_shadow_opt_in(tmp_path: Path) -> None:
    ledger = tmp_path / "routing_ledger.jsonl"
    for _ in range(4):
        record_outcome(
            ledger,
            task_features={"domain": "api", "complexity": "medium"},
            model_tier="worker",
            pass_first_try=True,
            steps=10,
            token_estimate=5000,
        )
    res_active = rank_specialization_triples(
        {"domain": "api", "complexity": "medium"},
        [{"role": "builder", "overlay_ids": ["py_strict"], "tags": ["api"]}],
        ledger_path=ledger,
        task_text="implement api endpoint",
        task_family="api",
        model_tiers=("worker", "l3"),
        config={"models": {"worker": _WORKER_MODEL, "l3": _L2_MODEL}},
    )
    assert res_active["shadow_mode"] is False

    res_shadow = rank_specialization_triples(
        {"domain": "api", "complexity": "medium"},
        [{"role": "builder", "overlay_ids": ["py_strict"], "tags": ["api"]}],
        ledger_path=ledger,
        task_text="implement api endpoint",
        task_family="api",
        model_tiers=("worker", "l3"),
        shadow_mode=True,
    )
    assert res_shadow["shadow_mode"] is True


def test_retire_outcome_loop_emits_role_outcome_and_updates_economy_state(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    cid = "conv-wn6-12-test"

    launch_receipt = _emit_launch_routing_receipt(
        ops_dir=ops_dir,
        conversation_id=cid,
        slot="sniper-wn6-12",
        level="L2",
        role="coder",
        model=_L2_MODEL,
        active_gear="cruise",
    )
    assert launch_receipt is not None
    assert launch_receipt["policy_mode"] == "active"

    spec_meta = _record_launch_specialization(
        ops_dir=ops_dir,
        conversation_id=cid,
        task_text="kill hardcoded shadow mode in routing",
        task_family="routing",
        level="L2",
        role="coder",
        tags=["routing"],
        use_jev=False,
    )
    assert spec_meta.get("selection_receipt_id")

    recorded = _record_role_outcome_event(
        ops_dir=ops_dir,
        conversation_id=cid,
        role_id="coder",
        task_family="routing",
        outcome_link_id=spec_meta.get("outcome_link_id", ""),
        receipt_id=spec_meta.get("selection_receipt_id", ""),
        verified_pass=True,
        first_pass_merge=True,
        ci_passed=True,
        independent_verifier_passed=True,
        token_cost_usd=0.05,
        latency_sec=42.0,
        outcome_verified=True,
        active_gear="cruise",
    )
    assert recorded is True
    outcomes_file = ops_dir / "specialization" / "role_outcomes.jsonl"
    assert outcomes_file.is_file()
    rows = [json.loads(line) for line in outcomes_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    assert rows[0]["conversation_id"] == cid
    assert rows[0]["outcome_verified"] is True

    state_path = ops_dir / "routing_economy.json"
    econ = RoutingEconomy(state_path=state_path)
    assert econ.mode == "active"
    dec = econ.select_arm({"complexity": "medium", "risk": 0.3}, is_child=True)
    assert dec.shadow_mode is False
    econ.record_outcome({"complexity": "medium", "risk": 0.3}, dec.arm_id, quality=1.0, actual_usd=0.05)
    econ.save(state_path)

    reloaded = RoutingEconomy(state_path=state_path)
    assert reloaded.mode == "active"
    assert reloaded.dual.spent_usd >= 0.049
