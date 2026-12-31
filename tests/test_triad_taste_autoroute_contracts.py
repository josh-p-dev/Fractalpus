"""Behavioral contracts for triad_composer, taste_sauce_compiler, and model_autoroute_pack."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.model_autoroute_pack import (
    build_model_autoroute_manifest,
    materialize_model_autoroute_smartscript,
    validate_model_autoroute_manifest,
)
from fractalpus.smartscripts.taste_sauce_compiler import (
    compile_taste_sauce_trajectory,
    scan_and_compile_taste_sauce,
)
from fractalpus.smartscripts.triad_composer import (
    TriadComposerEngine,
    TriadComposerError,
)
from scripts.config_loader import (
    CANONICAL_UNIVERSAL_BANNED_SUBSTRINGS,
)


def _all_clear_judge(_payload: dict[str, Any]) -> dict[str, Any]:
    return {"verdict": "approve", "covers_goal": True}


def test_triad_composer_s0_early_exit_cost_and_path() -> None:
    manifest = {
        "skill_id": "s0-only-test",
        "steps": [
            {
                "id": "prep",
                "tier": "S0",
                "default_output": {"ok": True, "confidence": 0.99},
            }
        ],
    }
    engine = TriadComposerEngine()
    receipt = engine.execute(manifest)
    data = receipt.to_dict()

    assert receipt.early_exit_tier == "S0"
    assert receipt.escalation_path == ["S0"]
    assert data["escalation_path"] == ["S0"]
    assert receipt.estimated_cost_usd == 0.0
    assert receipt.tier_cost_usd == {"S0": 0.0, "S1": 0.0, "S2": 0.0}
    assert data["tier_cost_usd"] == {"S0": 0.0, "S1": 0.0, "S2": 0.0}


def test_triad_composer_full_cascade_compounds_tier_costs() -> None:
    manifest = {
        "skill_id": "full-cascade-test",
        "steps": [
            {
                "id": "prep",
                "tier": "S0",
                "default_output": {"ambiguous": True},
            },
            {
                "id": "gate",
                "tier": "S1",
                "step_kind": "jev_s1_gate",
            },
            {
                "id": "resolve",
                "tier": "S2",
                "step_kind": "s2_llm",
            },
        ],
    }
    engine = TriadComposerEngine(
        jev_ask_fn=lambda _state, _qs: {"tri_state": "escalate"},
        s2_client=lambda **_kwargs: {"result": "resolved"},
    )
    receipt = engine.execute(manifest)

    assert receipt.early_exit_tier == "S2"
    assert receipt.escalation_path == ["S0", "S1", "S2"]
    assert receipt.tier_cost_usd["S0"] == 0.0
    assert receipt.tier_cost_usd["S1"] > 0.0
    assert receipt.tier_cost_usd["S2"] > 0.0
    assert sum(receipt.tier_cost_usd.values()) == pytest.approx(receipt.estimated_cost_usd)


def test_triad_composer_rejects_invalid_tier_and_threshold() -> None:
    engine = TriadComposerEngine()
    with pytest.raises(TriadComposerError):
        engine.execute(
            {
                "skill_id": "bad-tier",
                "steps": [{"id": "x", "tier": "S9"}],
            }
        )
    with pytest.raises(TriadComposerError):
        engine.execute(
            {
                "skill_id": "bad-threshold",
                "triad_meta": {"s1_act_threshold": 1.5},
                "steps": [],
            }
        )


def test_taste_sauce_compiler_is_deterministic_and_fail_closed() -> None:
    traj = {
        "trajectory_id": "det-check",
        "asked": "run checks and review security",
        "steps": [
            {"command": "git status", "description": "check status"},
            {"command": "review security policy", "description": "security review"},
        ],
    }
    first = compile_taste_sauce_trajectory(traj, judge_fn=_all_clear_judge)
    second = compile_taste_sauce_trajectory(traj, judge_fn=_all_clear_judge)

    assert first["dag_sha256"] == second["dag_sha256"]
    assert first["compiled_smartscript"] == second["compiled_smartscript"]
    assert len(first["prep_steps"]) == 1
    assert len(first["taste_checkpoints"]) == 1

    bad_sv = compile_taste_sauce_trajectory(
        {"trajectory_id": "bad-sv", "schema_version": "", "steps": [{"command": "git status"}]},
        judge_fn=_all_clear_judge,
    )
    assert bad_sv["decision"] == "escalate"
    assert bad_sv["reason"] == "invalid_schema_version"

    bad_payload = compile_taste_sauce_trajectory("not-a-mapping", judge_fn=_all_clear_judge)  # type: ignore[arg-type]
    assert bad_payload["decision"] == "escalate"
    assert bad_payload["reason"] == "invalid_trajectory_payload"


def test_taste_sauce_scan_orders_files_stably(tmp_path: Path) -> None:
    trace_a = tmp_path / "cognitive_traces.jsonl"
    trace_b = tmp_path / "traces.jsonl"
    trace_a.write_text(
        json.dumps({"trajectory_id": "a1", "steps": [{"command": "git status"}]}) + "\n",
        encoding="utf-8",
    )
    trace_b.write_text(
        json.dumps({"trajectory_id": "b1", "steps": [{"command": "pytest"}]}) + "\n",
        encoding="utf-8",
    )

    result = scan_and_compile_taste_sauce(tmp_path, judge_fn=_all_clear_judge)
    ids = [entry["trajectory_id"] for entry in result["compiled"]]
    assert ids == ["a1", "b1"]


def test_model_autoroute_manifest_gating_and_materialize(tmp_path: Path) -> None:
    manifest = build_model_autoroute_manifest()
    validated = validate_model_autoroute_manifest(manifest)
    assert validated["id"] == "model-whitelist-autoroute"

    # Reject missing required tier
    with pytest.raises(ValueError, match="tier"):
        validate_model_autoroute_manifest(manifest, required_tiers=("l0",))

    # Accept when required tier is present and allowed
    with_tier = dict(manifest)
    with_tier["model_tiers"] = {"l0": "deepseek/deepseek-v4.1-flash-1214"}
    assert validate_model_autoroute_manifest(with_tier, required_tiers=("l0",))["id"] == manifest["id"]

    # Reject banned model using canonical banned list
    banned_token = next(iter(CANONICAL_UNIVERSAL_BANNED_SUBSTRINGS))
    with_banned = dict(manifest)
    with_banned["model_tiers"] = {"l0": f"vendor/{banned_token}-model"}
    with pytest.raises(ValueError, match="banned"):
        validate_model_autoroute_manifest(with_banned)

    # Materialize respects overwrite=False
    first = materialize_model_autoroute_smartscript(tmp_path)
    second = materialize_model_autoroute_smartscript(tmp_path, overwrite=False)
    assert first["changed"] is True
    assert second["changed"] is False
    assert Path(first["path"]).is_file()
