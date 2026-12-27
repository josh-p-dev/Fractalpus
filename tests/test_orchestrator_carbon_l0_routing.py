"""Behavioral tests for first-class Orchestrator (Carbon) L0 routing & auto-rotation."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import org_bus  # noqa: E402
import org_bus_supervisor  # noqa: E402
from fractalpus.bus_cells import (  # noqa: E402
    _shared,
    conversation_create_cell,
    role_routing_cell,
)
from scripts import config_loader  # noqa: E402
from scripts.config_loader import (  # noqa: E402
    MODEL_SLUG_GEMINI_4_CARBON_HIGH,
    MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    MODEL_SLUG_ORCHESTRATOR_CARBON,
    MODEL_SLUG_ORCHESTRATOR_NEON,
)

_CHILD_SAFE_HIGH = "synth-child-high"
_CHILD_SAFE_MED = "synth-child-med"
_CHILD_SAFE_LOW = "synth-child-low"


@pytest.fixture(autouse=True)
def _bind_org_bus_module():
    prev = _shared.get_org_bus()
    _shared.set_org_bus_module(org_bus)
    try:
        yield
    finally:
        _shared.set_org_bus_module(prev)


def _clear_org_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in (
        "FRACTALPUS_MODEL_L0",
        "FRACTALPUS_MODEL_L1",
        "FRACTALPUS_MODEL_L2",
        "FRACTALPUS_MODEL_L3",
        "FRACTALPUS_MODEL_L3_SUBAGENT",
        "FRACTALPUS_MODEL_WORKER",
        "FRACTALPUS_MODEL_SUBAGENT",
        "FRACTALPUS_BANNED_MODELS",
        "FRACTALPUS_BANNED_MODELS_MODE",
        "FRACTALPUS_UNBAN_MODELS",
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_MODEL_LOCK",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no_user_cfg.json"))
    monkeypatch.setenv("FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT", "1")


def _write_synthetic_repo(
    repo: Path,
    *,
    l0_model: str = MODEL_SLUG_ORCHESTRATOR_CARBON,
    child_only_substrings: list[str] | None = None,
    include_goal_mission: bool = False,
) -> None:
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    bans = ["carbon", "neon-xhigh"] if child_only_substrings is None else list(child_only_substrings)
    cfg = {
        "schema_version": "1.0",
        "models": {
            "l0": l0_model,
            "l1": _CHILD_SAFE_HIGH,
            "l2": _CHILD_SAFE_MED,
            "l3": _CHILD_SAFE_MED,
            "l3_subagent": _CHILD_SAFE_LOW,
            "worker": _CHILD_SAFE_LOW,
            "subagent": _CHILD_SAFE_LOW,
            "allowed_l0_models": [
                MODEL_SLUG_ORCHESTRATOR_CARBON,
                MODEL_SLUG_ORCHESTRATOR_NEON,
                MODEL_SLUG_GEMINI_4_CARBON_HIGH,
                MODEL_SLUG_GEMINI_4_NEON_XHIGH,
            ],
            "allowed_child_models": [
                _CHILD_SAFE_HIGH,
                _CHILD_SAFE_MED,
                _CHILD_SAFE_LOW,
            ],
            "aliases": {},
            "role_overrides": {},
        },
        "banned_models": {
            "mode": "replace",
            "universal_substrings": ["flash_lite", "claude"],
            "child_only_substrings": bans,
            "unban_substrings": [],
            "child_only_unban_substrings": [],
            "allow_overrides": [],
        },
        "gear_state": {
            "auto_transmission": False,
            "default": "cruise",
        },
    }
    (ops / "fractalpus.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    if include_goal_mission:
        mission = {
            "status": "active",
            "superseded_by": None,
            "revision": 74,
            "project": "Fractalpus",
            "scope_repo": "josh-p-dev/Fractalpus",
            "goal_mode": True,
            "carry_goal_across_l0_shifts": True,
            "l0_invoke_slash_goal_on_start": True,
            "stop_condition": "Complete Rev 74 Orchestrator Carbon L0 routing verification.",
            "founder_rev74_contract": {
                "l0_model": l0_model,
                "l0_goal_session_start_invariant": "Preserve Orchestrator Carbon L0 across shift rotations.",
            },
        }
        (ops / "MISSION.json").write_text(json.dumps(mission, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. SSOT exports & resolve_model_alias wire normalization
# ---------------------------------------------------------------------------


def test_orchestrator_constants_and_alias_wire_normalization() -> None:
    assert MODEL_SLUG_ORCHESTRATOR_CARBON == "Orchestrator (Carbon)"
    assert MODEL_SLUG_ORCHESTRATOR_NEON == "Orchestrator (Neon)"

    empty_cfg: dict[str, Any] = {"models": {"aliases": {}}}
    for carbon_alias in (
        MODEL_SLUG_ORCHESTRATOR_CARBON,
        "orchestrator (carbon)",
        "orchestrator-carbon",
        "orchestrator-carbon-high",
        "orchestrator_carbon",
        "orchestrator_carbon_high",
        "Orchestrator · Carbon High",
    ):
        assert config_loader.resolve_model_alias(carbon_alias, empty_cfg) == MODEL_SLUG_GEMINI_4_CARBON_HIGH

    for neon_alias in (
        MODEL_SLUG_ORCHESTRATOR_NEON,
        "orchestrator (neon)",
        "orchestrator-neon",
        "orchestrator-neon-xhigh",
        "orchestrator_neon",
    ):
        assert config_loader.resolve_model_alias(neon_alias, empty_cfg) == MODEL_SLUG_GEMINI_4_NEON_XHIGH

    # Chained user alias -> orchestrator-carbon -> wire slug
    chained_cfg = {"models": {"aliases": {"founder-l0": "orchestrator-carbon"}}}
    assert config_loader.resolve_model_alias("founder-l0", chained_cfg) == MODEL_SLUG_GEMINI_4_CARBON_HIGH

    # Explicit user override still takes precedence over built-in mapping
    override_cfg = {"models": {"aliases": {"orchestrator-carbon": "custom-carbon-wire"}}}
    assert config_loader.resolve_model_alias("orchestrator-carbon", override_cfg) == "custom-carbon-wire"


# ---------------------------------------------------------------------------
# 2. L0 allowlist acceptance & child hard rejection (Carbon + Neon)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "alias",
    [
        MODEL_SLUG_ORCHESTRATOR_CARBON,
        "orchestrator-carbon",
        "orchestrator-carbon-high",
        "orchestrator_carbon",
        MODEL_SLUG_ORCHESTRATOR_NEON,
        "orchestrator-neon",
    ],
)
def test_orchestrator_models_allowed_for_l0_and_hard_blocked_for_children(
    alias: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo_orch"
    _write_synthetic_repo(repo)
    cfg = config_loader.load_config(repo)

    # L0 allowed
    banned_l0, _ = config_loader.is_model_banned(alias, allow_l0=True, cfg=cfg)
    assert banned_l0 is False
    role_routing_cell.validate_child_model(alias, allow_l0=True, cwd=repo)

    # Child tiers hard-rejected
    banned_child, hit = config_loader.is_model_banned(alias, allow_l0=False, cfg=cfg)
    assert banned_child is True
    assert hit in ("carbon", "neon-xhigh", "orchestrator")
    with pytest.raises(ValueError, match="forbidden"):
        role_routing_cell.validate_child_model(alias, allow_l0=False, cwd=repo)


def test_orchestrator_neon_blocked_for_children_even_without_neon_xhigh_ban_and_child_models_intact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo_minimal_bans"
    _write_synthetic_repo(repo, child_only_substrings=["carbon"])
    cfg = config_loader.load_config(repo)

    # Child-safe models remain allowed
    for safe_m in (_CHILD_SAFE_HIGH, _CHILD_SAFE_MED, _CHILD_SAFE_LOW):
        assert config_loader.is_model_banned(safe_m, allow_l0=False, cfg=cfg) == (False, None)
        role_routing_cell.validate_child_model(safe_m, allow_l0=False, cwd=repo)

    # Orchestrator (Neon) / orchestrator-neon remain blocked on children while allowed on L0
    for neon_orch in (MODEL_SLUG_ORCHESTRATOR_NEON, "orchestrator-neon"):
        assert config_loader.is_model_banned(neon_orch, allow_l0=True, cfg=cfg) == (False, None)
        banned, hit = config_loader.is_model_banned(neon_orch, allow_l0=False, cfg=cfg)
        assert banned is True
        assert hit == "orchestrator"
        with pytest.raises(ValueError, match="forbidden"):
            role_routing_cell.validate_child_model(neon_orch, allow_l0=False, cwd=repo)


def test_validate_effective_config_accepts_l0_orchestrator_and_rejects_child_orchestrator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo_val"
    _write_synthetic_repo(repo, l0_model=MODEL_SLUG_ORCHESTRATOR_CARBON)
    cfg = config_loader.load_config(repo)

    ok_res = config_loader.validate_effective_config(cfg)
    assert ok_res["ok"] is True

    bad_cfg = json.loads(json.dumps(cfg))
    bad_cfg["models"]["l1"] = MODEL_SLUG_ORCHESTRATOR_CARBON
    bad_cfg["models"]["l2"] = MODEL_SLUG_ORCHESTRATOR_NEON
    bad_res = config_loader.validate_effective_config(bad_cfg)
    assert bad_res["ok"] is False
    bad_paths = {c["path"] for c in bad_res["contradictions"]}
    assert "models.l1" in bad_paths
    assert "models.l2" in bad_paths


# ---------------------------------------------------------------------------
# 3. _l0_models_equivalent, post-create verification & wire translation
# ---------------------------------------------------------------------------


def test_l0_models_equivalent_and_post_create_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo_equiv"
    _write_synthetic_repo(repo, l0_model=MODEL_SLUG_ORCHESTRATOR_CARBON, include_goal_mission=True)

    # Equivalence checks
    for carbon_variant in (
        MODEL_SLUG_ORCHESTRATOR_CARBON,
        "orchestrator (carbon)",
        "orchestrator-carbon",
        "orchestrator-carbon-high",
        "orchestrator_carbon",
    ):
        assert conversation_create_cell._l0_models_equivalent(
            carbon_variant, MODEL_SLUG_GEMINI_4_CARBON_HIGH
        ) is True
        assert conversation_create_cell._l0_models_equivalent(
            MODEL_SLUG_GEMINI_4_CARBON_HIGH, carbon_variant
        ) is True
        # Silent downgrade to non-carbon must still fail equivalence
        assert conversation_create_cell._l0_models_equivalent(
            carbon_variant, MODEL_SLUG_GEMINI_4_NEON_XHIGH
        ) is False

    # Post-create verification succeeds when requested is Orchestrator (Carbon) and server echoes wire slug
    conversation_create_cell._verify_returned_model(
        {"id": "cid-l0-ok", "model": MODEL_SLUG_GEMINI_4_CARBON_HIGH},
        MODEL_SLUG_ORCHESTRATOR_CARBON,
        allow_l0=True,
        level="L0",
        cwd=repo,
    )
    # Post-create verification rejects silent downgrade to Neon xhigh
    with pytest.raises(conversation_create_cell.PostCreateVerificationError, match="downgraded or mismatched"):
        conversation_create_cell._verify_returned_model(
            {"id": "cid-l0-downgrade", "model": MODEL_SLUG_GEMINI_4_NEON_XHIGH},
            MODEL_SLUG_ORCHESTRATOR_CARBON,
            allow_l0=True,
            level="L0",
            cwd=repo,
        )

    # create_full_conversation translates Orchestrator (Carbon) to accepted wire slug and preserves /goal
    captured_payloads: list[dict[str, Any]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "UpdateConversation":
            return {"ok": True}
        captured_payloads.append(payload)
        return {"conversation": {"id": "cid-l0-wire", "model": MODEL_SLUG_GEMINI_4_CARBON_HIGH}}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    conv, used_model = conversation_create_cell.create_full_conversation(
        project_id="proj-rev74",
        title="[L0] Orchestrator Carbon Rotation",
        model=MODEL_SLUG_ORCHESTRATOR_CARBON,
        tags=["l0"],
        prompt_text="# Shift Handoff\nContinue mission.",
        level="L0",
        cwd=repo,
    )
    assert conv["id"] == "cid-l0-wire"
    assert used_model == MODEL_SLUG_GEMINI_4_CARBON_HIGH
    assert captured_payloads[0]["model"] == MODEL_SLUG_GEMINI_4_CARBON_HIGH
    assert captured_payloads[0]["prompt"][0]["text"].startswith("/goal ")

    # Child tiers reject Orchestrator (Carbon) and orchestrator-carbon before any RPC
    for lvl in ("L1", "L2", "L3", "worker"):
        for forbidden_model in (MODEL_SLUG_ORCHESTRATOR_CARBON, "orchestrator-carbon"):
            with pytest.raises(ValueError, match="forbidden"):
                conversation_create_cell.create_full_conversation(
                    project_id="proj-rev74",
                    title=f"[{lvl}] Forbidden Carbon",
                    model=forbidden_model,
                    tags=[lvl.lower()],
                    prompt_text="/swarm\nDo work.",
                    level=lvl,
                    cwd=repo,
                )


# ---------------------------------------------------------------------------
# 4. role_routing_cell L0 pin preservation & L0 rotation continuity
# ---------------------------------------------------------------------------


def test_role_routing_cell_preserves_l0_orchestrator_carbon_pin_without_wire_mesh_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo_pin"
    _write_synthetic_repo(repo, l0_model=MODEL_SLUG_ORCHESTRATOR_CARBON, include_goal_mission=True)
    cfg = config_loader.load_config(repo)

    # Even if a fake native dispatcher would try to override L0 to Neon, _dispatch_wire_mesh_route pins Carbon
    class _ExplodingNativeDispatcher:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise AssertionError("Native wire-mesh must not override pinned L0 Carbon/Orchestrator!")

    monkeypatch.setattr(role_routing_cell, "_NativeHotPathDispatcher", _ExplodingNativeDispatcher)

    for carbon_model in (
        MODEL_SLUG_ORCHESTRATOR_CARBON,
        "orchestrator-carbon",
        "orchestrator-carbon-high",
        MODEL_SLUG_GEMINI_4_CARBON_HIGH,
    ):
        mesh_res = role_routing_cell._dispatch_wire_mesh_route(
            norm_lvl="l0",
            gear="overdrive",
            model=carbon_model,
            owned_globs=None,
            risk_high=False,
            shared_contracts=False,
            allow_l0=True,
            cfg=cfg,
            cwd=repo,
            validate_fn=role_routing_cell.validate_child_model,
            emit_ledger=True,
        )
        assert mesh_res["engine"] == "python"
        assert mesh_res["fallback_reason"] == "l0_rev64_carbon_tier_pin"
        assert mesh_res["selected_model"] == carbon_model

    # route_model_for_role for L0 resolves Orchestrator (Carbon) cleanly to wire slug and keeps pin
    routed_l0 = role_routing_cell.route_model_for_role(
        "L0",
        "coordinator",
        cwd=repo,
        title="L0 Shift Rotation",
        brief_text="Maintain Orchestrator Carbon",
        use_jev=False,
        emit_ledger=True,
    )
    assert routed_l0 == MODEL_SLUG_GEMINI_4_CARBON_HIGH
    policy = role_routing_cell.get_last_dispatch_policy()
    assert policy["wire_mesh"]["fallback_reason"] == "l0_rev64_carbon_tier_pin"

    # Child tiers cannot request Orchestrator (Carbon) via explicit pin
    for child_lvl in ("L1", "L2", "L3", "worker"):
        with pytest.raises(ValueError, match="forbidden"):
            role_routing_cell.route_model_for_role(
                child_lvl,
                "builder",
                explicit=MODEL_SLUG_ORCHESTRATOR_CARBON,
                cwd=repo,
                use_jev=False,
                emit_ledger=False,
            )

    # L0 rotation continuity resolves models.l0 == "Orchestrator (Carbon)" cleanly
    cont = org_bus_supervisor.resolve_l0_rotation_continuity(repo)
    assert cont["allow_l0"] is True
    assert cont["model"] == MODEL_SLUG_GEMINI_4_CARBON_HIGH
    assert cont["goal_mode"] is True
    assert cont["slash_goal_line_1"].startswith("/goal ")
