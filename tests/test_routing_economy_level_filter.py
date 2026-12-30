"""Tests for config-driven, policy-aware, and level-filtered RoutingEconomy candidate arms."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus._paths import load_plugin_script
from fractalpus.bus_cells.role_routing_cell import (
    get_last_dispatch_policy,
    reset_dispatch_policy_state,
    route_model_for_role,
)
from fractalpus.routing.bandit_cells.economy_core import RoutingDecision, RoutingEconomy
from fractalpus.routing.bandit_cells.economy_models import (
    DEFAULT_ARMS,
    ArmSpec,
    HarnessKind,
    filter_allowed_arms,
)


def _sample_config() -> dict[str, Any]:
    cl = load_plugin_script("config_loader")
    return cl.load_config(Path("."))


def test_routing_economy_uses_config_driven_arms_and_preserves_backward_compat() -> None:
    cfg = _sample_config()
    econ_cfg = RoutingEconomy(config=cfg)
    arm_models = {a.model_or_tool for a in econ_cfg.arms}
    assert cfg["models"]["l1"] in arm_models
    assert cfg["models"]["l2"] in arm_models
    assert cfg["models"]["worker"] in arm_models

    # Backward compatibility: config=None uses DEFAULT_ARMS
    econ_default = RoutingEconomy()
    assert econ_default.arms == DEFAULT_ARMS

    # Backward compatibility: explicit arms are preserved
    custom = (ArmSpec("custom_a", HarnessKind.GEMINI, cfg["models"]["worker"], 0.2, 0.8, 0.0, 1.0),)
    econ_custom = RoutingEconomy(arms=custom, config=cfg)
    assert econ_custom.arms == custom


def test_routing_economy_merges_legacy_persisted_state_safely(tmp_path: Path) -> None:
    state_path = tmp_path / "routing_economy_state.json"
    # First save with DEFAULT_ARMS (legacy state)
    legacy = RoutingEconomy(state_path=state_path)
    legacy.record_outcome(None, "worker_default", quality=0.9, actual_usd=0.05)
    legacy.save(state_path)

    # Reload with config-driven arms
    cfg = _sample_config()
    reloaded = RoutingEconomy(state_path=state_path, config=cfg)
    for arm in reloaded.arms:
        assert arm.arm_id in reloaded._racer._arms
    # Prior stats preserved
    assert reloaded._racer._arms["worker_default"].n == 1


def test_filter_allowed_arms_harness_and_allowed_models_and_level() -> None:
    cfg = _sample_config()
    econ = RoutingEconomy(config=cfg)

    # Harness filter excludes ASTRA and LOCAL_JEV
    gemini_only = filter_allowed_arms(
        econ.arms,
        is_child=True,
        config=cfg,
        allowed_harnesses=(HarnessKind.GEMINI,),
    )
    assert gemini_only
    assert all(a.harness == HarnessKind.GEMINI for a in gemini_only)

    # Allowed models filter restricts to specified models
    allowed_l2 = [cfg["models"]["l2"], cfg["models"]["worker"]]
    model_filtered = filter_allowed_arms(
        econ.arms,
        is_child=True,
        config=cfg,
        allowed_models=allowed_l2,
        allowed_harnesses=(HarnessKind.GEMINI,),
    )
    assert {a.model_or_tool for a in model_filtered} == set(allowed_l2)

    # Level filter picks level-compatible arm dynamically from config
    dec_l1 = econ.select_arm(
        {"tier": "l1"},
        is_child=True,
        level="l1",
        allowed_models=[
            cfg["models"]["l1"],
            cfg["models"]["l2"],
            cfg["models"]["worker"],
        ],
        allowed_harnesses=(HarnessKind.GEMINI,),
    )
    assert dec_l1.harness == HarnessKind.GEMINI.value
    assert dec_l1.model_or_tool == cfg["models"]["l1"]

    dec_l2 = econ.select_arm(
        {"tier": "l2"},
        is_child=True,
        level="l2",
        allowed_models=[
            cfg["models"]["l1"],
            cfg["models"]["l2"],
            cfg["models"]["worker"],
        ],
        allowed_harnesses=(HarnessKind.GEMINI,),
    )
    assert dec_l2.harness == HarnessKind.GEMINI.value
    assert dec_l2.model_or_tool == cfg["models"]["l2"]


@pytest.mark.parametrize(
    ("level", "role"),
    [
        ("L1", "coordinator"),
        ("L2", "builder"),
        ("L3", "builder"),
    ],
)
def test_route_model_for_role_applies_routing_economy_live(
    tmp_path: Path,
    level: str,
    role: str,
) -> None:
    reset_dispatch_policy_state()
    state_path = tmp_path / "routing_economy_state.json"
    selected = route_model_for_role(
        level,
        role,
        cwd=Path("."),
        routing_state_path=state_path,
        use_jev=False,
        emit_ledger=False,
    )
    assert selected
    policy = get_last_dispatch_policy()
    econ_tel = policy.get("routing_economy")
    assert isinstance(econ_tel, dict)
    assert econ_tel["invoked"] is True
    assert econ_tel["applied"] is True
    assert econ_tel["fallback_reason"] is None
    assert econ_tel["selected_model"] == selected


def test_role_routing_legacy_select_arm_signature_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    reset_dispatch_policy_state()
    cfg = _sample_config()
    l2_model = cfg["models"]["l2"]

    class _LegacyEcon:
        mode = "active"

        def __init__(self, state_path: Any = None, config: Any = None) -> None:
            _ = (state_path, config)

        def select_arm(self, context: Any = None, *, is_child: bool = True) -> RoutingDecision:
            _ = (context, is_child)
            return RoutingDecision(
                arm_id="legacy_l2",
                model_or_tool=l2_model,
                harness="gemini",
                score=0.85,
            )

    import fractalpus.bus_cells.role_routing_cell as rrc

    monkeypatch.setattr(rrc, "RoutingEconomy", _LegacyEcon)
    selected = route_model_for_role(
        "L2",
        "builder",
        cwd=Path("."),
        routing_state_path=tmp_path / "legacy.json",
        use_jev=False,
        emit_ledger=False,
    )
    assert selected == l2_model
    econ_tel = get_last_dispatch_policy()["routing_economy"]
    assert econ_tel["invoked"] is True
    assert econ_tel["applied"] is True
    assert econ_tel["fallback_reason"] is None
