"""Behavioral contract tests for SmartScript crucible & graduation live-verify gates (#7026)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.smartscripts.depot_v040_crucible import run_depot_v040_e2e_crucible
from fractalpus.smartscripts.graduation import COMPILER_ABI_V2, prepare_graduation
from fractalpus.smartscripts.graduation_pipeline import (
    validate_graduation_promotion_gate,
)


def _write_active_store(tmp_path: Path, skill_id: str, meta: dict[str, object]) -> Path:
    store = tmp_path / "store"
    store.mkdir(parents=True, exist_ok=True)
    active = {"skills": {skill_id: meta}}
    (store / "active.json").write_text(json.dumps(active), encoding="utf-8")
    return store


def _healthy_live_meta(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "skill_id": "demo-live-skill",
        "description": "Runs targeted repository checks safely.",
        "provenance": "live_execution",
        "live_pass_count": 12,
        "distinct_sessions": 4,
        "pass_rate": 1.0,
        "consecutive_failures": 0,
        "tokens_saved_est": 250.0,
        "compiler_abi": COMPILER_ABI_V2,
        "health_state": "healthy",
    }
    base.update(overrides)
    return base


def test_graduation_promotion_gate_rejects_shadow_mismatches_and_canary_rollback() -> None:
    base = {
        "skill_id": "wal-motif-7026",
        "status": "graduated",
        "shadow_verify": {"passed": True, "rolled_back": False, "mismatches": []},
        "canary_receipt": {"passed": True, "rolled_back": False},
    }
    assert validate_graduation_promotion_gate(base) == (True, "ok")

    bad_shadow = {
        **base,
        "shadow_verify": {
            "passed": True,
            "rolled_back": False,
            "mismatches": ["exit code mismatch: live=[0], shadow=[1]"],
        },
    }
    assert validate_graduation_promotion_gate(bad_shadow) == (
        False,
        "shadow_verify_has_mismatches",
    )

    bad_canary = {
        **base,
        "canary_receipt": {"passed": True, "rolled_back": True},
    }
    assert validate_graduation_promotion_gate(bad_canary) == (
        False,
        "canary_receipt_rolled_back",
    )


@pytest.mark.parametrize(
    "bad_state",
    ["degraded", "quarantined", "retired", "disabled", "inactive", "broken", "failed"],
)
def test_prepare_graduation_rejects_unhealthy_states(tmp_path: Path, bad_state: str) -> None:
    store = _write_active_store(
        tmp_path,
        "demo-live-skill",
        _healthy_live_meta(health_state=bad_state),
    )
    result = prepare_graduation("demo-live-skill", store_dir=store, dry_run=True)
    assert result["eligible"] is False
    assert f"unhealthy_state:{bad_state}" in result["blocking_reasons"]


def test_prepare_graduation_rejects_schema_abi_mismatch_deopt(tmp_path: Path) -> None:
    store = _write_active_store(
        tmp_path,
        "demo-live-skill",
        _healthy_live_meta(last_deopt_code="SCHEMA_ABI_MISMATCH"),
    )
    result = prepare_graduation("demo-live-skill", store_dir=store, dry_run=True)
    assert result["eligible"] is False
    assert "deopt_abi_mismatch" in result["blocking_reasons"]


def test_prepare_graduation_accepts_healthy_live_skill(tmp_path: Path) -> None:
    store = _write_active_store(tmp_path, "demo-live-skill", _healthy_live_meta())
    result = prepare_graduation("demo-live-skill", store_dir=store, dry_run=True)
    assert result["eligible"] is True
    assert result["blocking_reasons"] == []


def test_crucible_sterile_fallback_never_claims_live_roundtrip_passed() -> None:
    receipt = run_depot_v040_e2e_crucible(sterile_temp=True, simulate_depot_absent=True)
    assert receipt["ok"] is True
    assert receipt["calls_ssdepot"] is False
    assert receipt["vision_motor_roundtrip_ok"] is False
    assert receipt["stages"]["depot_v040_substrate"]["status"] == "skipped_depot_absent"
    assert receipt["stages"]["vision_motor_roundtrip"]["status"] == "skipped_depot_absent"
