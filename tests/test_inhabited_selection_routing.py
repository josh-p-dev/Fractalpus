"""Behavioral tests for Stage-2 Lane S2-3: Unified wire-mesh router & honest bandit credit."""
from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from fractalpus.bus_cells import role_routing_cell, specialist_capsule_cell
from fractalpus.jev_features import (
    RoutingFeatureVectorV1,
    compute_action_propensity,
    extract_routing_feature_vector,
)
from fractalpus.routing.thompson_bandit import ContextualThompsonBandit
from fractalpus.specialization.bandit import (
    ContextualSpecializationBandit,
    _compute_outcome_composite_reward,
    _extract_ledger_reward,
)
from fractalpus.specialization.models import RoleOutcomeEventV1, RoleScorecardV1
from fractalpus.topology_router import route_topology


def test_utilized_behavior_verified_defaults_to_false() -> None:
    evt = RoleOutcomeEventV1()
    assert evt.utilized_behavior_verified is False

    evt_from_dict = RoleOutcomeEventV1.from_dict({"role_id": "builder", "verified_pass": True})
    assert evt_from_dict.utilized_behavior_verified is False

    sc = RoleScorecardV1()
    assert sc.utilized_behavior_verified is False

    sc_from_dict = RoleScorecardV1.from_dict({"role_id": "builder", "n_verified": 3})
    assert sc_from_dict.utilized_behavior_verified is False

    # String "false" (or any non-True truthy value) must NOT verify utilization.
    assert RoleOutcomeEventV1.from_dict({"utilized_behavior_verified": "false"}).utilized_behavior_verified is False
    assert RoleScorecardV1.from_dict({"utilized_behavior_verified": "false"}).utilized_behavior_verified is False


def test_unconsumed_overlay_gets_zero_bandit_reward() -> None:
    reward_unverified = _compute_outcome_composite_reward(
        verified_pass=True,
        ci_passed=True,
        first_pass_merge=True,
        independent_verifier_passed=True,
        utilized_behavior_verified=False,
        rework_cycles=0.0,
        overhead_steps=0.0,
        token_cost_usd=0.0,
    )
    assert reward_unverified == 0.0

    reward_verified = _compute_outcome_composite_reward(
        verified_pass=True,
        ci_passed=True,
        first_pass_merge=True,
        independent_verifier_passed=True,
        utilized_behavior_verified=True,
        rework_cycles=0.0,
        overhead_steps=0.0,
        token_cost_usd=0.0,
    )
    assert reward_verified == pytest.approx(1.0)

    # Explicit numeric reward without utilized_behavior_verified is True must return 0.0.
    assert _extract_ledger_reward({"reward": 0.9}) == 0.0
    assert _extract_ledger_reward({"reward_scalar": 0.8, "utilized_behavior_verified": "false"}) == 0.0
    assert _extract_ledger_reward({"reward": 0.9, "utilized_behavior_verified": True}) == pytest.approx(0.9)
    # Pre-dispatch records (no outcome/reward keys) still return None.
    assert _extract_ledger_reward({"conversation_id": "c-1", "role": "builder"}) is None

    # Ledger record missing utilized_behavior_verified must default to False -> 0.0 reward.
    assert _extract_ledger_reward(
        {
            "verified_pass": True,
            "ci_passed": True,
            "first_pass_merge": True,
            "independent_verifier_passed": True,
        }
    ) == 0.0
    assert (
        _extract_ledger_reward(
            {
                "verified_pass": True,
                "ci_passed": True,
                "first_pass_merge": True,
                "independent_verifier_passed": True,
                "utilized_behavior_verified": True,
            }
        )
        == pytest.approx(1.0)
    )

    bandit = ContextualSpecializationBandit()
    arm_unverified = bandit.observe_outcome_event(
        {
            "role_id": "builder",
            "overlay_ids": ["ov-unconsumed"],
            "task_family": "routing",
            "verified_pass": True,
            "ci_passed": True,
            "first_pass_merge": True,
            "independent_verifier_passed": True,
        }
    )
    assert arm_unverified.reward_sum == 0.0
    assert arm_unverified.mean_reward == 0.0

    arm_verified = bandit.observe_outcome_event(
        RoleOutcomeEventV1(
            role_id="builder",
            overlay_ids=("ov-consumed",),
            task_family="routing",
            verified_pass=True,
            ci_passed=True,
            first_pass_merge=True,
            independent_verifier_passed=True,
            utilized_behavior_verified=True,
        )
    )
    assert arm_verified.reward_sum == pytest.approx(1.0)
    assert arm_verified.mean_reward == pytest.approx(1.0)


def test_routing_feature_vector_and_propensity_bounds() -> None:
    task = {
        "title": "Refactor distributed scheduler lock contract",
        "owned_globs": ["fractalpus/a.py", "fractalpus/b.py", "fractalpus/c.py"],
        "edges": [("a", "b"), ("b", "c")],
        "retries": 1,
    }
    rfv1 = extract_routing_feature_vector(task)
    rfv2 = extract_routing_feature_vector(task)
    assert isinstance(rfv1, RoutingFeatureVectorV1)
    assert rfv1.feature_hash() == rfv2.feature_hash()
    assert len(rfv1.feature_hash()) == 64
    assert len(rfv1.to_topology_vec()) == 5
    assert len(rfv1.to_context_vector()) == 7

    # Propensity sums to 1.0 across arms and is strictly in (0, 1].
    scores = {"eco": 0.2, "cruise": 0.8, "high": 0.5, "overdrive": 0.1}
    probs = [compute_action_propensity(scores, k) for k in scores]
    assert all(0.0 < p <= 1.0 and math.isfinite(p) for p in probs)
    assert sum(probs) == pytest.approx(1.0, abs=1e-4)

    # Edge cases: single candidate, extreme gap (must stay > 0 even after rounding), NaN/Inf, unknown key.
    assert compute_action_propensity({"only": 0.4}, "only") == 1.0
    p_extreme = compute_action_propensity({"a": 1000.0, "b": -1000.0}, "b")
    assert 0.0 < p_extreme <= 1.0
    p_tiny = compute_action_propensity({"a": 100.0, "b": 0.0}, "b", min_propensity=1e-6)
    assert p_tiny >= 1e-6
    p_nan = compute_action_propensity({"a": float("nan"), "b": float("inf")}, "a")
    assert 0.0 < p_nan <= 1.0
    p_missing = compute_action_propensity([0.1, 0.9], 99)
    assert 0.0 < p_missing <= 1.0


def test_thompson_bandit_and_topology_router_log_unified_vector_and_propensity() -> None:
    task = {
        "title": "Wire calibrated wire-mesh router",
        "owned_globs": ["fractalpus/routing/thompson_bandit.py", "fractalpus/topology_router.py"],
        "file_count": 2,
        "edges": [("a", "b")],
    }
    expected_rfv = extract_routing_feature_vector(task)

    bandit = ContextualThompsonBandit()
    sel = bandit.select(
        level="l2",
        role="builder",
        complexity_bucket="medium",
        repo_stack="python",
        seed=42,
        task_spec=task,
        feature_vector=expected_rfv,
    )
    assert 0.0 < sel.propensity <= 1.0
    assert sel.feature_hash == expected_rfv.feature_hash()
    assert sel.feature_vector == expected_rfv.to_dict()
    sel_dict = sel.to_dict()
    assert sel_dict["propensity"] == sel.propensity
    assert sel_dict["feature_hash"] == expected_rfv.feature_hash()

    # Passing task_spec without feature_vector must match topology_router hash identically.
    sel_auto_rfv = bandit.select(
        level="l2",
        role="builder",
        complexity_bucket="high",
        repo_stack="python",
        seed=42,
        task_spec=task,
    )
    assert sel_auto_rfv.feature_hash == expected_rfv.feature_hash()
    assert 0.0 < sel_auto_rfv.propensity <= 1.0

    # Uncertainty-shifted path must still produce bounded propensity in (0, 1].
    sel_u = bandit.select(
        level="l2",
        role="builder",
        complexity_bucket="medium",
        repo_stack="python",
        epistemic_uncertainty=0.85,
        seed=42,
        task_spec=task,
    )
    assert 0.0 < sel_u.propensity <= 1.0
    assert len(sel_u.feature_hash) == 64

    topo = route_topology(task)
    # Deterministic argmax policy reports exact propensity 1.0.
    assert topo.propensity == 1.0
    assert topo.feature_hash == expected_rfv.feature_hash()
    assert topo.feature_vector == expected_rfv.to_dict()


def test_role_routing_wire_mesh_native_and_fail_closed_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    role_routing_cell.reset_dispatch_policy_state()

    # 1. Eligible child route uses verified native wire-mesh when available.
    class _FakeNativeDispatcher:
        def __init__(self, repo_root: Path, timeout_s: float = 2.0) -> None:
            self.repo_root = repo_root
            self.timeout_s = timeout_s

        def dispatch(self, domain: str, argv: list[str], *, fallback_fn, parse_json: bool = True):
            assert domain == "wire-mesh"
            assert argv[0] == "route"
            # Automatic routes must omit --model so Blood selects the model itself.
            assert "--model" not in argv
            return SimpleNamespace(
                used_native=True,
                value={
                    "topology": "TwoTierLean",
                    "selected_model": "gemini-helium-low",
                    "tier": "L2",
                    "gear": "cruise",
                },
                reason="ok",
                binary_sha256="abc123",
            )

    monkeypatch.setattr(role_routing_cell, "_NativeHotPathDispatcher", _FakeNativeDispatcher)
    model_native = role_routing_cell.route_model_for_role(
        "l2",
        "builder",
        title="Update router",
        owned_globs=["fractalpus/topology_router.py"],
        cwd=tmp_path,
        use_jev=False,
        emit_ledger=False,
    )
    assert model_native == "gemini-helium-low"
    dp_native = role_routing_cell.get_last_dispatch_policy()
    sr_native = dp_native["selection_receipt"]
    assert sr_native["engine"] == "native"
    assert sr_native["binary_sha256"] == "abc123"
    assert sr_native["topology"] == "TwoTierLean"
    assert 0.0 < sr_native["propensity"] <= 1.0
    assert len(sr_native["feature_hash"]) == 64

    # 2. If native wire-mesh returns a banned/child-disallowed model, fail closed to Python!
    class _BadNativeDispatcher:
        def __init__(self, repo_root: Path, timeout_s: float = 2.0) -> None:
            pass

        def dispatch(self, domain: str, argv: list[str], *, fallback_fn, parse_json: bool = True):
            return SimpleNamespace(
                used_native=True,
                value={
                    "topology": "TwoTierLean",
                    "selected_model": "gemini-4-carbon-high",
                },
                reason="ok",
                binary_sha256="bad000",
            )

    role_routing_cell.reset_dispatch_policy_state()
    monkeypatch.setattr(role_routing_cell, "_NativeHotPathDispatcher", _BadNativeDispatcher)
    model_safe = role_routing_cell.route_model_for_role(
        "l2",
        "builder",
        title="Update router",
        owned_globs=["fractalpus/topology_router.py"],
        cwd=tmp_path,
        use_jev=False,
        emit_ledger=False,
    )
    assert "carbon" not in model_safe.lower()
    sr_fb = role_routing_cell.get_last_dispatch_policy()["selection_receipt"]
    assert sr_fb["engine"] == "python"
    assert sr_fb["fallback_reason"] == "native_model_failed_policy_validation"
    assert 0.0 < sr_fb["propensity"] <= 1.0

    # 3. Rev 64 model tiers: gemini-4-carbon-high allowed strictly at L0, banned for children.
    with patch.object(role_routing_cell.config_loader, "load_config") as mock_cfg:
        mock_cfg.return_value = {
            "models": {
                "l0": "gemini-4-carbon-high",
                "l1": "gemini-4-neon-medium",
                "l2": "gemini-helium-high",
                "l3": "gemini-helium-medium",
                "worker": "gemini-helium-medium",
                "banned_substrings": ["flash_lite", "flash-lite", "claude", "anthropic", "opus", "sonnet", "haiku", "hydrogen"],
                "child_banned_substrings": ["carbon", "neon-xhigh"],
                "allowed_models": [
                    "gemini-4-carbon-high",
                    "gemini-4-neon-medium",
                    "gemini-helium-high",
                    "gemini-helium-medium",
                ],
            }
        }
        l0_model = role_routing_cell.route_model_for_role("l0", "coordinator", cwd=tmp_path, use_jev=False, emit_ledger=False)
        assert l0_model == "gemini-4-carbon-high"
        sr_l0 = role_routing_cell.get_last_dispatch_policy()["selection_receipt"]
        assert sr_l0["engine"] == "python"
        assert sr_l0["fallback_reason"] == "l0_rev64_carbon_tier_pin"
        with pytest.raises(ValueError, match="forbidden"):
            role_routing_cell.validate_child_model("gemini-4-carbon-high", allow_l0=False, cwd=tmp_path)
        with pytest.raises(ValueError, match="forbidden"):
            role_routing_cell.validate_child_model("claude-opus-4", allow_l0=True, cwd=tmp_path)

    # 4. Explicit pin must NOT populate auto_transmission.
    role_routing_cell.reset_dispatch_policy_state()
    pinned = role_routing_cell.route_model_for_role(
        "l2",
        "builder",
        explicit="gemini-helium-low",
        cwd=tmp_path,
        use_jev=False,
        emit_ledger=False,
    )
    assert pinned == "gemini-helium-low"
    dp_pin = role_routing_cell.get_last_dispatch_policy()
    assert "auto_transmission" not in dp_pin
    assert dp_pin["selection_receipt"]["fallback_reason"] == "explicit_pin"
    assert dp_pin["selection_receipt"]["propensity"] == 1.0

    # 5. Python fallback mirrors Blood high-risk gate (single-subsystem R3 -> Heterogeneous4Tier).
    monkeypatch.setattr(role_routing_cell, "_NativeHotPathDispatcher", None)
    fb_high_risk = role_routing_cell._dispatch_wire_mesh_route(
        norm_lvl="l2",
        gear="cruise",
        model="gemini-helium-low",
        owned_globs=["fractalpus/topology_router.py"],
        risk_high=True,
        shared_contracts=False,
        allow_l0=False,
        cfg={},
        cwd=tmp_path,
        validate_fn=role_routing_cell.validate_child_model,
    )
    assert fb_high_risk["topology"] == "Heterogeneous4Tier"
    assert fb_high_risk["engine"] == "python"


def test_selection_receipt_stamped_into_pcp_card_without_cross_lane_bleed(tmp_path: Path) -> None:
    role_routing_cell.reset_dispatch_policy_state()
    card_path = tmp_path / "pcp_card.json"
    card_data = {
        "conversation_id": "conv-s2-3",
        "level": "l2",
        "role": "builder",
        "model": "gemini-helium-medium",
    }
    card_path.write_text(json.dumps(card_data, indent=2), encoding="utf-8")

    matching_dp = {
        "routing_engine": "native",
        "selection_receipt": {
            "schema_version": "1.0",
            "level": "l2",
            "role": "builder",
            "model": "gemini-helium-medium",
            "gear": "cruise",
            "propensity": 0.42,
            "overlay_id": "",
            "feature_hash": "f" * 64,
            "engine": "native",
            "topology": "TwoTierLean",
            "fallback_reason": None,
            "binary_sha256": "deadbeef",
        },
    }
    receipt = specialist_capsule_cell.build_selection_receipt(
        card=card_data,
        dispatch_policy=matching_dp,
        overlay={"overlay_id": "ov-routing-v1", "cartridge_overlay": {"cartridge_id": "cart-1"}},
        prompt_sha256="p" * 64,
    )
    assert receipt["overlay_id"] == "ov-routing-v1"
    assert receipt["engine"] == "native"
    assert receipt["propensity"] == pytest.approx(0.42)
    assert receipt["feature_hash"] == "f" * 64
    assert receipt["prompt_sha256"] == "p" * 64

    specialist_capsule_cell.stamp_selection_receipt_into_card(card_path, receipt)
    persisted = json.loads(card_path.read_text(encoding="utf-8"))
    assert persisted["selection_receipt"]["overlay_id"] == "ov-routing-v1"
    assert persisted["selection_receipt"]["engine"] == "native"
    assert 0.0 < persisted["selection_receipt"]["propensity"] <= 1.0

    # Cross-lane bleed guard: policy for l1/researcher must NOT be reused for l2/builder.
    role_routing_cell._LAST_DISPATCH_POLICY.clear()
    role_routing_cell._LAST_DISPATCH_POLICY.update(
        {
            "routing_engine": "native",
            "selection_receipt": {
                "level": "l1",
                "role": "researcher",
                "model": "gemini-4-neon-medium",
                "propensity": 0.33,
                "feature_hash": "a" * 64,
                "engine": "native",
            },
        }
    )
    isolated = specialist_capsule_cell.build_selection_receipt(
        card={"level": "l2", "role": "builder", "model": "gemini-helium-medium"},
    )
    assert isolated["engine"] == "python"
    assert isolated["fallback_reason"] == "no_dispatch_policy"
    assert isolated["feature_hash"] != "a" * 64
    assert 0.0 < isolated["propensity"] <= 1.0

    # Same (level, role) with different model must also refuse stale global policy.
    role_routing_cell._LAST_DISPATCH_POLICY.clear()
    role_routing_cell._LAST_DISPATCH_POLICY.update(
        {
            "routing_engine": "native",
            "selection_receipt": {
                "level": "l2",
                "role": "builder",
                "model": "gemini-helium-high",
                "propensity": 0.55,
                "feature_hash": "b" * 64,
                "engine": "native",
            },
        }
    )
    diff_model = specialist_capsule_cell.build_selection_receipt(
        card={"level": "l2", "role": "builder", "model": "gemini-helium-low"},
    )
    assert diff_model["fallback_reason"] == "no_dispatch_policy"
    assert diff_model["feature_hash"] != "b" * 64

    # Rejected overlay render fallback must clear overlay_id in selection_receipt.
    def _fake_render_fail_overlay(*, card, card_source, workspace_root, overlay=None):
        if overlay is not None:
            raise ValueError("overlay rejected")
        return {"prompt_sha256": "c" * 64}

    fake_pcp = SimpleNamespace(render_pcp=_fake_render_fail_overlay)
    orig_ob_attr = specialist_capsule_cell._ob_attr

    def _fake_ob_attr(name: str, default=None):
        if name == "pcp_engine":
            return fake_pcp
        return orig_ob_attr(name, default)

    with patch.object(specialist_capsule_cell, "_ob_attr", _fake_ob_attr):
        res_hashes = specialist_capsule_cell._render_launch_pcp_hashes(
            card={"level": "l2", "role": "builder", "model": "gemini-helium-low"},
            overlay={"overlay_id": "ov-rejected", "instructions": "bad"},
        )
    assert res_hashes["prompt_sha256"] == "c" * 64
    assert "overlay_receipt_sha256" not in res_hashes
    assert res_hashes["selection_receipt"]["overlay_id"] == ""
