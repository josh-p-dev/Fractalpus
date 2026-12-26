"""Behavioral tests for EpistemicComputeRouter and calibrated auto-transmission feedback loops."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus import auto_transmission as at
from fractalpus import gear_shifting as gs
from fractalpus import routing_economy as re_mod
from fractalpus._paths import load_plugin_script
from fractalpus.routing.thompson_bandit import ContextualThompsonBandit
from fractalpus.topology_router import (
    EpistemicComputeRouter,
    route_epistemic_compute,
)


def _load_cfg() -> dict[str, Any]:
    """Load merged plugin configuration dynamically with zero hardcoded model IDs."""
    cl = load_plugin_script("config_loader")
    return copy.deepcopy(cl.load_config())


def _all_model_tiers() -> tuple[str, ...]:
    return ("l0", "l1", "l2", "l3", "worker", "peer_sniper")


def _all_gears() -> tuple[str, ...]:
    return ("eco", "cruise", "high", "overdrive")


def _first_universal_banned_token(cfg: dict[str, Any]) -> str:
    tokens = cfg.get("banned_models", {}).get("universal_substrings", [])
    assert tokens, "config must define at least one universal banned substring"
    return str(tokens[0]).strip().lower()


def _first_child_only_banned_token(cfg: dict[str, Any]) -> str:
    tokens = cfg.get("banned_models", {}).get("child_only_substrings", [])
    assert tokens, "config must define at least one child_only banned substring"
    return str(tokens[0]).strip().lower()


def _sample_child_model(cfg: dict[str, Any], tier: str) -> str:
    allowed = cfg.get("models", {}).get("allowed_child_models", [])
    if allowed:
        return str(allowed[0])
    return str(cfg.get("models", {}).get(tier, ""))


def test_routing_ledger_ingestion_skips_decision_only_and_malformed(tmp_path: Path) -> None:
    cfg = _load_cfg()
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = ops_dir / "routing_ledger.jsonl"

    # Write a decision-only row, blank lines, and malformed JSON.
    ledger_path.write_text(
        "\n".join(
            [
                "",
                json.dumps(
                    {
                        "schema": "transmission_decision_v1",
                        "active_gear": "cruise",
                        "input_features": {"level": "worker", "role": "worker"},
                    }
                ),
                "{not valid json",
                "   ",
                json.dumps({"schema": "routing_outcome_v1", "gear": "unknown_gear", "passed": True}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    sample_model = _sample_child_model(cfg, "worker")
    rec_pass = at.record_routing_outcome(
        ledger_path,
        gear="eco",
        level="worker",
        role="worker",
        passed=True,
        selected_model=sample_model,
        actual_usd=0.002,
        latency_ms=450.0,
    )
    rec_fail = at.record_routing_outcome(
        ledger_path,
        gear="cruise",
        level="worker",
        role="worker",
        passed=False,
        selected_model=sample_model,
        actual_usd=0.015,
        latency_ms=2200.0,
    )
    assert rec_pass["schema"] == "routing_outcome_v1"
    assert rec_pass["passed"] is True
    assert rec_fail["passed"] is False

    bandit_direct = ContextualThompsonBandit()
    count = bandit_direct.ingest_routing_ledger(ledger_path)
    assert count == 2
    assert bandit_direct.routing_ledger_samples == 2

    bandit_ops = ContextualThompsonBandit()
    ops_count = bandit_ops.ingest_ops_dir(ops_dir)
    assert ops_count >= 2
    assert bandit_ops.routing_ledger_samples == 2


def test_routing_ledger_feedback_shifts_up_on_failures(tmp_path: Path) -> None:
    cfg = _load_cfg()
    cfg["gear_state"] = {
        **cfg.get("gear_state", {}),
        "auto_transmission": True,
        "default": "eco",
        "min_gear": "eco",
        "max_gear": "overdrive",
    }
    ops_dir = tmp_path / ".ops"
    ledger_path = ops_dir / "routing_ledger.jsonl"
    sample_model = _sample_child_model(cfg, "worker")

    for _ in range(18):
        at.record_routing_outcome(
            ledger_path,
            gear="eco",
            level="worker",
            role="worker",
            passed=False,
            selected_model=sample_model,
            actual_usd=0.02,
            latency_ms=3000.0,
            complexity_bucket="medium",
        )
        at.record_routing_outcome(
            ledger_path,
            gear="cruise",
            level="worker",
            role="worker",
            passed=False,
            selected_model=sample_model,
            actual_usd=0.03,
            latency_ms=3500.0,
            complexity_bucket="medium",
        )
    for _ in range(18):
        at.record_routing_outcome(
            ledger_path,
            gear="high",
            level="worker",
            role="worker",
            passed=True,
            selected_model=sample_model,
            actual_usd=0.025,
            latency_ms=1200.0,
            complexity_bucket="medium",
        )

    decision = at.select_transmission_gear_and_model(
        level="worker",
        role="worker",
        title="update helper utility",
        brief_text="small refactor in module",
        owned_globs=["src/helper.py"],
        cfg=cfg,
        cwd=tmp_path,
        ops_dir=ops_dir,
        use_jev=False,
        use_bandit=True,
        emit_ledger=False,
    )
    assert decision.routing_ledger_samples >= 36
    assert decision.selected_gear in ("high", "overdrive")


def test_routing_ledger_feedback_shifts_down_on_passing_eco(tmp_path: Path) -> None:
    cfg = _load_cfg()
    cfg["gear_state"] = {
        **cfg.get("gear_state", {}),
        "auto_transmission": True,
        "default": "cruise",
        "min_gear": "eco",
        "max_gear": "overdrive",
    }
    ops_dir = tmp_path / ".ops"
    ledger_path = ops_dir / "routing_ledger.jsonl"
    sample_model = _sample_child_model(cfg, "worker")

    for _ in range(25):
        at.record_routing_outcome(
            ledger_path,
            gear="eco",
            level="worker",
            role="worker",
            passed=True,
            selected_model=sample_model,
            actual_usd=0.001,
            latency_ms=250.0,
            complexity_bucket="low",
        )
    for _ in range(12):
        at.record_routing_outcome(
            ledger_path,
            gear="high",
            level="worker",
            role="worker",
            passed=True,
            selected_model=sample_model,
            actual_usd=0.12,
            latency_ms=4500.0,
            complexity_bucket="low",
        )

    decision = at.select_transmission_gear_and_model(
        level="worker",
        role="worker",
        title="fix docs typo",
        brief_text="simple readme markdown typo fix",
        owned_globs=["docs/README.md"],
        cfg=cfg,
        cwd=tmp_path,
        ops_dir=ops_dir,
        use_jev=False,
        use_bandit=True,
        epistemic_uncertainty=0.10,
        emit_ledger=False,
    )
    assert decision.routing_ledger_samples >= 37
    assert decision.selected_gear == "eco"
    assert decision.speculative_fork_k == 1


def test_epistemic_uncertainty_shifting_fork_k_and_clamping(tmp_path: Path) -> None:
    cfg = _load_cfg()
    cfg["gear_state"] = {
        **cfg.get("gear_state", {}),
        "auto_transmission": True,
        "default": "cruise",
        "min_gear": "eco",
        "max_gear": "high",
    }
    ops_dir = tmp_path / ".ops"
    ledger_path = ops_dir / "routing_ledger.jsonl"
    sample_model = _sample_child_model(cfg, "worker")
    at.record_routing_outcome(
        ledger_path,
        gear="eco",
        level="worker",
        role="worker",
        passed=True,
        selected_model=sample_model,
        actual_usd=0.002,
        latency_ms=300.0,
    )

    low_u = at.select_transmission_gear_and_model(
        level="worker",
        role="worker",
        title="minor tweak",
        brief_text="docs typo update",
        owned_globs=["docs/notes.md"],
        cfg=cfg,
        cwd=tmp_path,
        ops_dir=ops_dir,
        use_jev=False,
        use_bandit=True,
        epistemic_uncertainty=0.15,
        emit_ledger=False,
    )
    high_u = at.select_transmission_gear_and_model(
        level="worker",
        role="worker",
        title="minor tweak",
        brief_text="docs typo update",
        owned_globs=["docs/notes.md"],
        cfg=cfg,
        cwd=tmp_path,
        ops_dir=ops_dir,
        use_jev=False,
        use_bandit=True,
        epistemic_uncertainty=0.85,
        emit_ledger=False,
    )
    assert low_u.speculative_fork_k == 1
    assert high_u.speculative_fork_k in (2, 3)
    assert high_u.speculative_fork_k == 3
    gear_order = list(gs.get_gear_order(cfg))
    assert gear_order.index(high_u.selected_gear) >= gear_order.index(low_u.selected_gear)
    assert gear_order.index(high_u.selected_gear) <= gear_order.index("high")

    resolved_clamped = gs.resolve_gear_with_bandit(
        cfg,
        level="worker",
        role="worker",
        epistemic_uncertainty=0.95,
        routing_ledger_path=ledger_path,
    )
    assert gear_order.index(resolved_clamped["gear"]) <= gear_order.index("high")
    assert gear_order.index(resolved_clamped["gear"]) >= gear_order.index("eco")


def test_zero_banned_model_violations_across_all_tiers_and_gears(tmp_path: Path) -> None:
    cfg = _load_cfg()
    univ_tok = _first_universal_banned_token(cfg)
    child_tok = _first_child_only_banned_token(cfg)
    adv_univ = f"synth-{univ_tok}-adversarial"
    adv_child = f"synth-{child_tok}-adversarial"

    # Inject adversarial banned models across all gears and model config.
    for gear in _all_gears():
        gmodels = cfg.setdefault("gears", {}).setdefault(gear, {}).setdefault("models", {})
        for tier in _all_model_tiers():
            existing = list(gmodels.get(tier, []))
            gmodels[tier] = [adv_univ, adv_child, *existing]
    cfg["models"]["worker"] = adv_univ
    cfg["models"]["l2"] = adv_child

    for gear in _all_gears():
        resolved = gs.resolve_gear(cfg, requested_gear=gear, override=True)
        for tier in _all_model_tiers():
            allow_l0 = tier in ("l0", "peer_sniper")
            for model_name in resolved["models"].get(tier, []):
                assert gs.find_banned_substring(model_name, cfg, allow_l0=allow_l0) is None, (
                    f"Banned leak in resolve_gear({gear}).{tier}: {model_name}"
                )

    for tier in _all_model_tiers():
        dec = at.select_transmission_gear_and_model(
            level=tier,
            role=tier,
            title="safety clamp test",
            brief_text="adversarial pin check",
            owned_globs=["src/app.py"],
            cfg=cfg,
            cwd=tmp_path,
            ops_dir=tmp_path / ".ops",
            explicit_model=adv_univ,
            use_jev=False,
            emit_ledger=False,
        )
        assert adv_univ.lower() != dec.selected_model.lower()
        allowed_univ, _ = at._is_model_allowed(adv_univ, level=tier, cfg=cfg)
        assert allowed_univ is False
        if tier not in ("l0", "peer_sniper"):
            allowed_child, _ = at._is_model_allowed(adv_child, level=tier, cfg=cfg)
            assert allowed_child is False
            assert adv_child.lower() != dec.selected_model.lower()
        if dec.selected_model:
            allowed_sel, _ = at._is_model_allowed(dec.selected_model, level=tier, cfg=cfg)
            assert allowed_sel is True


def test_routing_economy_gears_child_only_unban_and_allow_overrides() -> None:
    cfg = _load_cfg()
    univ_tok = _first_universal_banned_token(cfg)
    child_tok = _first_child_only_banned_token(cfg)
    gear_pool_model = f"synth-pool-{child_tok}-ok"
    banned_model = f"synth-bad-{univ_tok}-leak"

    cfg["banned_models"]["child_only_unban_substrings"] = [child_tok]
    cfg["banned_models"]["allow_overrides"] = {"l2": [gear_pool_model]}
    cfg["gears"]["high"]["models"]["l2"].append(gear_pool_model)
    cfg["gears"]["high"]["models"]["l2"].append(banned_model)

    arms = re_mod.build_config_driven_arms(cfg, is_child=True)
    arm_models = {a.model_or_tool.lower() for a in arms}
    assert banned_model.lower() not in arm_models
    assert gear_pool_model.lower() in arm_models

    # filter_allowed_arms must still drop universal banned model even if injected directly.
    test_arms = [
        re_mod.ArmSpec(
            arm_id="adv_banned",
            harness=re_mod.HarnessKind.GEMINI,
            model_or_tool=banned_model,
            cost_units=0.1,
            base_quality=0.9,
            min_risk_floor=0.0,
            max_risk_ceiling=1.0,
        ),
        re_mod.ArmSpec(
            arm_id="allowed_pool",
            harness=re_mod.HarnessKind.GEMINI,
            model_or_tool=gear_pool_model,
            cost_units=0.5,
            base_quality=0.8,
            min_risk_floor=0.0,
            max_risk_ceiling=1.0,
        ),
    ]
    filtered = re_mod.filter_allowed_arms(test_arms, is_child=True, config=cfg)
    filtered_models = {a.model_or_tool.lower() for a in filtered}
    assert banned_model.lower() not in filtered_models
    assert gear_pool_model.lower() in filtered_models


def test_epistemic_compute_router_end_to_end_receipts(tmp_path: Path) -> None:
    cfg = _load_cfg()
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    router = EpistemicComputeRouter(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        cfg=cfg,
        use_jev=False,
    )

    small_res = router.route(
        {
            "level": "worker",
            "role": "worker",
            "title": "small isolated edit",
            "file_count": 5,
            "owned_globs": [f"src/f{i}.py" for i in range(5)],
            "epistemic_uncertainty": 0.2,
        }
    )
    for key in (
        "topology",
        "transmission",
        "epistemic_uncertainty",
        "speculative_fork_k",
        "should_fork",
        "voi_summary",
        "needs_partition",
        "recommended_partitioner",
        "receipt_kind",
    ):
        assert key in small_res
    assert isinstance(small_res["topology"], dict)
    assert small_res["receipt_kind"] == "deterministic_offline_parity"
    assert small_res["needs_partition"] is False
    assert small_res["recommended_partitioner"] is None
    assert 1 <= small_res["speculative_fork_k"] <= 3
    assert small_res["should_fork"] is (small_res["speculative_fork_k"] > 1)
    assert isinstance(small_res["voi_summary"], dict)
    assert "available" in small_res["voi_summary"]

    large_res = route_epistemic_compute(
        {
            "level": "l2",
            "role": "coordinator",
            "title": "large cross-module migration",
            "file_count": 16,
            "epistemic_uncertainty": 0.8,
        },
        repo_root=tmp_path,
        ops_dir=ops_dir,
        cfg=cfg,
        use_jev=False,
    )
    assert large_res["needs_partition"] is True
    assert large_res["recommended_partitioner"] == "fractalpus.architect.wave_partitioner"
    assert 1 <= large_res["speculative_fork_k"] <= 3
    assert large_res["should_fork"] is True
    assert large_res["receipt_kind"] == "deterministic_offline_parity"
