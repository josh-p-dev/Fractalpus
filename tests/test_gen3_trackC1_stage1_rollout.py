"""Behavioral tests for GEN3 Track C1 Stage 1 advisory waterjet rollout (#3954)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.do_cells import stage_controller


def _make_controller(
    tmp_path: Path,
    *,
    default_stage: int | None = None,
    cooldown_seconds: float = stage_controller.DEFAULT_DEMOTION_COOLDOWN_SECONDS,
) -> stage_controller.StageController:
    return stage_controller.StageController(
        state_path=tmp_path / "smartscripts" / "capability_stages.json",
        rsi_events_path=tmp_path / "rsi" / "events.jsonl",
        default_stage=default_stage,
        cooldown_seconds=cooldown_seconds,
    )


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _stage1_passing_metrics() -> dict[str, Any]:
    return {
        "router_loc": 210,
        "n_minus_1_pin_verified": True,
        "s0_bypass_p95_ms": 2.4,
    }


def test_default_rollout_constants_and_production_default_stage1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(stage_controller.STAGE_ENV_VAR, raising=False)
    monkeypatch.chdir(tmp_path)

    assert stage_controller.DEFAULT_ROLLOUT_STAGE == 1
    assert stage_controller.STAGE_NAMES == {
        0: "shadow_dark",
        1: "advisory_waterjet",
        2: "active_canary",
        3: "full_autonomous",
    }

    # Production default (state_path=None) defaults to Stage 1 advisory waterjet
    ctrl = stage_controller.StageController()
    status = ctrl.get_status()
    assert status["stage"] == 1
    assert status["stage_name"] == "advisory_waterjet"
    assert status["advisory_waterjet_active"] is True
    assert status["advisory_mode"] is True

    # handle({}) exposes the same Stage 1 advisory fields
    resp = stage_controller.handle({})
    assert resp["ok"] is True
    assert resp["stage"] == 1
    assert resp["stage_name"] == "advisory_waterjet"
    assert resp["advisory_waterjet_active"] is True
    assert resp["advisory_mode"] is True


def test_env_and_explicit_default_stage_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_path = tmp_path / "smartscripts" / "capability_stages.json"
    rsi_path = tmp_path / "rsi" / "events.jsonl"

    # Explicit state_path with no env var and no default_stage stays Stage 0
    monkeypatch.delenv(stage_controller.STAGE_ENV_VAR, raising=False)
    status_legacy = stage_controller.StageController(
        state_path=state_path,
        rsi_events_path=rsi_path,
    ).get_status()
    assert status_legacy["stage"] == 0
    assert status_legacy["stage_name"] == "shadow_dark"
    assert status_legacy["advisory_waterjet_active"] is False

    # Env override takes precedence over explicit state_path default 0
    monkeypatch.setenv(stage_controller.STAGE_ENV_VAR, "1")
    status_env1 = stage_controller.StageController(
        state_path=state_path,
        rsi_events_path=rsi_path,
    ).get_status()
    assert status_env1["stage"] == 1
    assert status_env1["stage_name"] == "advisory_waterjet"
    assert status_env1["advisory_waterjet_active"] is True

    # Env override to 0 overrides production default Stage 1
    monkeypatch.setenv(stage_controller.STAGE_ENV_VAR, "0")
    monkeypatch.chdir(tmp_path)
    assert stage_controller.StageController().get_status()["stage"] == 0

    # Explicit default_stage parameter beats env var
    status_explicit = stage_controller.StageController(
        state_path=state_path,
        rsi_events_path=rsi_path,
        default_stage=1,
    ).get_status()
    assert status_explicit["stage"] == 1
    assert status_explicit["advisory_mode"] is True


@pytest.mark.parametrize("bad_stage", [-1, 4, "1", True, 1.5])
def test_invalid_default_stage_and_cooldown_rejected(tmp_path: Path, bad_stage: Any) -> None:
    with pytest.raises(ValueError):
        _make_controller(tmp_path, default_stage=bad_stage)


@pytest.mark.parametrize("bad_cooldown", [-1.0, float("nan"), float("inf"), True, "900"])
def test_invalid_cooldown_rejected(tmp_path: Path, bad_cooldown: Any) -> None:
    with pytest.raises(ValueError):
        _make_controller(tmp_path, cooldown_seconds=bad_cooldown)


@pytest.mark.parametrize(
    ("ratchet_kwargs", "expected_trigger_prefix"),
    [
        ({"error_burst": stage_controller.STAGE1_MAX_ERROR_BURST}, "error_burst="),
        ({"latency_p95_ms": stage_controller.STAGE1_MAX_LATENCY_P95_MS + 1.0}, "latency_p95_ms="),
        ({"safety_violation": True}, "safety_violation=True"),
        ({"p0_rollbacks": stage_controller.STAGE1_MAX_P0_ROLLBACKS + 1}, "p0_rollbacks="),
        ({"escape_rate_24h": stage_controller.AUTO_DEMOTE_ESCAPE_THRESHOLD + 0.01}, "escape_rate_24h="),
        ({"failure_rate_24h": stage_controller.AUTO_DEMOTE_FAILURE_THRESHOLD + 0.01}, "failure_rate_24h="),
    ],
)
def test_stage1_demotion_ratchet_triggers_and_persists_receipt(
    tmp_path: Path,
    ratchet_kwargs: dict[str, Any],
    expected_trigger_prefix: str,
) -> None:
    t0 = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    ctrl = _make_controller(tmp_path, default_stage=1, cooldown_seconds=900.0)

    outcome = ctrl.evaluate_demotion_ratchet(now_utc=t0, **ratchet_kwargs)
    assert outcome["demoted"] is True
    assert outcome["ratchet"] is True
    assert outcome["from_stage"] == 1
    assert outcome["to_stage"] == 0
    assert any(t.startswith(expected_trigger_prefix) for t in outcome["triggers"])
    assert outcome["receipt_id"]
    expected_cooldown = (t0 + timedelta(seconds=900)).isoformat().replace("+00:00", "Z")
    assert outcome["cooldown_until_utc"] == expected_cooldown

    status = ctrl.get_status()
    assert status["stage"] == 0
    assert status["stage_name"] == "shadow_dark"
    assert status["advisory_waterjet_active"] is False
    assert status["advisory_mode"] is False
    assert status["cooldown_until_utc"] == expected_cooldown
    assert status["last_demotion_receipt"]["receipt_id"] == outcome["receipt_id"]
    assert status["history"][-1]["triggers"] == outcome["triggers"]

    persisted = json.loads(ctrl.state_path.read_text(encoding="utf-8"))
    assert persisted["stage"] == 0
    assert persisted["cooldown_until_utc"] == expected_cooldown
    assert persisted["last_demotion_receipt"]["receipt_id"] == outcome["receipt_id"]

    events = _read_jsonl(ctrl.rsi_events_path)
    assert len(events) == 1
    event = events[0]
    assert event["event_type"] == "stage_demoted"
    assert event["ratchet"] is True
    assert event["receipt_id"] == outcome["receipt_id"]
    assert event["from_stage"] == 1
    assert event["to_stage"] == 0
    assert event["triggers"] == outcome["triggers"]
    assert event["cooldown_until_utc"] == expected_cooldown
    assert event["mast_tag"] == "stage_controller"


def test_legacy_evaluate_auto_demotion_at_stage1_remains_noop(tmp_path: Path) -> None:
    ctrl = _make_controller(tmp_path, default_stage=1)
    result = ctrl.evaluate_auto_demotion(0.20, 0.20)
    assert result["demoted"] is False
    assert ctrl.get_status()["stage"] == 1
    assert not ctrl.rsi_events_path.exists()

    # With allow_stage1_demotion=True, Stage 1 demotes cleanly to Stage 0
    ratchet_res = ctrl.evaluate_auto_demotion(0.20, 0.20, allow_stage1_demotion=True)
    assert ratchet_res["demoted"] is True
    assert ratchet_res["ratchet"] is True
    assert ratchet_res["from_stage"] == 1
    assert ratchet_res["to_stage"] == 0
    assert ctrl.get_status()["stage"] == 0


def test_anti_flap_cooldown_blocks_then_allows_repromotion(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    ctrl = _make_controller(tmp_path, default_stage=1, cooldown_seconds=600.0)

    demotion = ctrl.evaluate_demotion_ratchet(error_burst=3, now_utc=t0)
    assert demotion["demoted"] is True
    assert ctrl.get_status()["stage"] == 0

    # Before cooldown expires, promotion is blocked
    with pytest.raises(stage_controller.StagePromotionError) as exc_info:
        ctrl.promote(
            target_stage=1,
            metrics=_stage1_passing_metrics(),
            now_utc=t0 + timedelta(seconds=599),
        )
    assert "demotion_cooldown_active" in str(exc_info.value)
    assert ctrl.get_status()["stage"] == 0

    # Once cooldown expires, promotion succeeds and clears cooldown lock
    promoted = ctrl.promote(
        target_stage=1,
        metrics=_stage1_passing_metrics(),
        now_utc=t0 + timedelta(seconds=600),
    )
    assert promoted["stage"] == 1
    assert promoted["cooldown_until_utc"] == ""
    status = ctrl.get_status()
    assert status["stage"] == 1
    assert status["advisory_waterjet_active"] is True
    assert status["cooldown_until_utc"] == ""


def test_allow_during_cooldown_overrides_anti_flap_guard(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    ctrl = _make_controller(tmp_path, default_stage=1, cooldown_seconds=600.0)
    ctrl.evaluate_demotion_ratchet(safety_violation=True, now_utc=t0)

    promoted = ctrl.promote(
        target_stage=1,
        metrics=_stage1_passing_metrics(),
        allow_during_cooldown=True,
        now_utc=t0 + timedelta(seconds=5),
    )
    assert promoted["stage"] == 1
    assert promoted["cooldown_until_utc"] == ""


def test_handle_ctx_default_stage_and_ratchet_integration(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 28, 15, 0, 0, tzinfo=timezone.utc)

    # default_stage wins over stage when both provided
    init_resp = stage_controller.handle(
        {
            "ops_dir": tmp_path,
            "default_stage": 1,
            "stage": 0,
        }
    )
    assert init_resp["ok"] is True
    assert init_resp["stage"] == 1
    assert init_resp["stage_name"] == "advisory_waterjet"
    assert init_resp["advisory_waterjet_active"] is True

    # Trigger ratchet via handle(ctx)
    ratchet_resp = stage_controller.handle(
        {
            "ops_dir": tmp_path,
            "default_stage": 1,
            "latency_p95_ms": 620.0,
            "cooldown_seconds": 300.0,
            "now_utc": t0,
        }
    )
    assert ratchet_resp["ok"] is True
    assert ratchet_resp["stage"] == 0
    assert ratchet_resp["stage_name"] == "shadow_dark"
    assert ratchet_resp["advisory_waterjet_active"] is False
    assert ratchet_resp["auto_demotion"]["demoted"] is True
    assert ratchet_resp["auto_demotion"]["ratchet"] is True
    expected_cooldown = (t0 + timedelta(seconds=300)).isoformat().replace("+00:00", "Z")
    assert ratchet_resp["cooldown_until_utc"] == expected_cooldown

    events = _read_jsonl(tmp_path / "rsi" / "events.jsonl")
    assert len(events) == 1
    assert events[0]["ratchet"] is True
    assert events[0]["to_stage"] == 0
