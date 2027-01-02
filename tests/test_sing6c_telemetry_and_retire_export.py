"""Focused unit tests for SING-6C (#9730) telemetry & retire export fixes."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

import pytest

from fractalpus import octopus_ledger, routing_economy
from fractalpus.octopus_ledger.ledger_schema_v2 import normalize_legacy_row
from fractalpus.octopus_mesh import wire_mesh
from fractalpus.smartscripts.ledger_bridge import record_execution_outcome


def test_wire_mesh_emits_effectiveness_state_effective_and_invoked(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured: list[dict[str, Any]] = []

    def _fake_emit_decision_effect(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured.append({"fn": "emit_decision_effect", "kwargs": dict(kwargs)})
        return {"ok": True}

    fake_emitter = types.SimpleNamespace(emit_decision_effect=_fake_emit_decision_effect)
    monkeypatch.setitem(sys.modules, "fractalpus.octopus_ledger.emitter", fake_emitter)
    monkeypatch.setattr(octopus_ledger, "emitter", fake_emitter, raising=False)

    orig_detail = {"operation": "roundtrip_wire_frame"}
    wire_mesh._emit_mesh_decision_effect(
        "native_blood.wire_mesh",
        consumer_id="bus_pre_dispatch.wire_mesh_consumer",
        activation_mechanism="bus_pre_dispatch:wire_frame",
        before="raw",
        after="verified",
        receipt_id="rcpt-eff-1",
        effective=True,
        repo_root=tmp_path,
        detail=orig_detail,
    )
    assert "effectiveness_state" not in orig_detail
    assert captured[-1]["kwargs"]["detail"]["effectiveness_state"] == "EFFECTIVE"

    wire_mesh._emit_mesh_decision_effect(
        "native_blood.wire_mesh",
        consumer_id="bus_pre_dispatch.wire_mesh_consumer",
        activation_mechanism="bus_pre_dispatch:wire_frame",
        before="raw",
        after="failed",
        receipt_id="rcpt-inv-1",
        effective=False,
        repo_root=tmp_path,
        detail={"operation": "roundtrip_wire_frame"},
    )
    assert captured[-1]["kwargs"]["detail"]["effectiveness_state"] == "INVOKED"


def test_wire_mesh_fallback_record_organ_activation_emits_effectiveness_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured: list[dict[str, Any]] = []

    def _fake_record_organ_activation(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured.append({"args": args, "kwargs": dict(kwargs)})
        return {"ok": True}

    fake_emitter = types.SimpleNamespace(
        record_organ_activation=_fake_record_organ_activation
    )
    monkeypatch.setitem(sys.modules, "fractalpus.octopus_ledger.emitter", fake_emitter)
    monkeypatch.setattr(octopus_ledger, "emitter", fake_emitter, raising=False)

    wire_mesh._emit_mesh_decision_effect(
        "native_blood.wire_mesh",
        consumer_id="bus_pre_dispatch.wire_mesh_consumer",
        activation_mechanism="bus_pre_dispatch:wire_frame",
        before="raw",
        after="verified",
        receipt_id="rcpt-fb-1",
        effective=True,
        repo_root=tmp_path,
        detail={"operation": "dispatch_wire_frame"},
    )
    assert captured[0]["kwargs"]["detail"]["effectiveness_state"] == "EFFECTIVE"
    assert captured[0]["kwargs"]["decision_effect"]["claimed_state"] == "EFFECTIVE"


def test_ledger_bridge_preserves_one_token_estimate(tmp_path: Path) -> None:
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"
    res_one = record_execution_outcome(
        tmp_path,
        {
            "receipt_id": "rcpt-tok-1",
            "skill_id": "demo-skill",
            "success": True,
            "tokens_saved_est": 1,
        },
        ledger_path=ledger,
    )
    assert res_one["savings"]["tokens_saved"] == 1

    res_zero = record_execution_outcome(
        tmp_path,
        {
            "receipt_id": "rcpt-tok-0",
            "skill_id": "demo-skill",
            "success": True,
            "tokens_saved_est": 0,
        },
        ledger_path=ledger,
    )
    assert res_zero["savings"]["tokens_saved"] == 0


def test_normalize_legacy_row_jit_wal_post_canonical_capability_id() -> None:
    distilled = normalize_legacy_row(
        {
            "organ": "jit_wal_post",
            "event": "jit_smartscript_distilled",
            "invoked": True,
            "effective": True,
            "ts_utc": "2027-01-01T00:00:00Z",
        }
    )
    assert distilled.capability_id == "jit_wal_post"

    queued = normalize_legacy_row(
        {
            "event": "jit_candidate_queued",
            "invoked": True,
            "effective": False,
            "ts_utc": "2027-01-01T00:00:01Z",
        }
    )
    assert queued.capability_id == "jit_wal_post"


def test_routing_economy_exports_record_routing_economy_outcome(
    tmp_path: Path,
) -> None:
    assert "record_routing_economy_outcome" in routing_economy.__all__
    fn = routing_economy.record_routing_economy_outcome
    assert callable(fn)

    ops_dir = tmp_path / ".ops"
    result = fn(
        ops_dir=ops_dir,
        arm_id="",
        model="",
        tier="",
        quality=1.0,
        actual_usd=0.0,
        context={"source": "retire", "slot": "sing6c-9730", "role": "builder"},
    )
    assert isinstance(result, dict)
    assert "arm_id" in result
    assert "state_path" in result
