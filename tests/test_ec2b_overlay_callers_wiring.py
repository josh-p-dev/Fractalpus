"""Behavioral wiring tests for EC-2b (#8739) overlay_id propagation callers."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.bus import launch as bus_launch
from fractalpus.bus_cells import (
    role_routing_cell,
    routing_telemetry_cell,
    specialist_capsule_cell,
)
from fractalpus.vitals.live_reality_census import run_live_reality_census
from scripts.config_loader import MODEL_SLUG_GEMINI_HELIUM_MEDIUM


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _check_by_id(report: dict[str, Any], check_id: str) -> dict[str, Any]:
    for check in report["checks"]:
        if check["id"] == check_id:
            return check
    raise AssertionError(f"Missing census check: {check_id}")


def test_emit_launch_routing_receipt_writes_overlay_id_from_kwarg_and_policy(
    tmp_path: Path,
) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()

    r_kwarg = routing_telemetry_cell._emit_launch_routing_receipt(
        ops_dir=ops,
        conversation_id="cid-kwarg",
        slot="ec2b-kwarg",
        level="l3",
        role="builder",
        model=MODEL_SLUG_GEMINI_HELIUM_MEDIUM,
        overlay_id="squad:alpha",
    )
    r_bind = routing_telemetry_cell._emit_launch_routing_receipt(
        ops_dir=ops,
        conversation_id="cid-bind",
        slot="ec2b-bind",
        level="l3",
        role="builder",
        model=MODEL_SLUG_GEMINI_HELIUM_MEDIUM,
        dispatch_policy={
            "pre_dispatch_binding": {"overlay_id": "role:builder"},
            "selection_receipt": {"overlay_id": ""},
        },
    )
    r_sr = routing_telemetry_cell._emit_launch_routing_receipt(
        ops_dir=ops,
        conversation_id="cid-sr",
        slot="ec2b-sr",
        level="l3",
        role="verifier",
        model=MODEL_SLUG_GEMINI_HELIUM_MEDIUM,
        dispatch_policy={
            "selection_receipt": {"overlay_id": "cartridge:py-clean"},
        },
    )

    assert r_kwarg is not None
    assert r_bind is not None
    assert r_sr is not None

    rows = _read_jsonl(ops / "routing_ledger.jsonl")
    assert len(rows) == 3
    assert rows[0]["input_features"]["overlay_id"] == "squad:alpha"
    assert rows[0]["selected"]["overlay_id"] == "squad:alpha"
    assert rows[1]["input_features"]["overlay_id"] == "role:builder"
    assert rows[1]["selected"]["overlay_id"] == "role:builder"
    assert rows[2]["input_features"]["overlay_id"] == "cartridge:py-clean"
    assert rows[2]["selected"]["overlay_id"] == "cartridge:py-clean"

    census = _check_by_id(run_live_reality_census(tmp_path), "overlay_coverage")
    assert census["status"] == "pass"
    assert census["evidence"]["with_overlay_id"] == 3
    assert census["evidence"]["total_records"] == 3


def test_emit_launch_routing_receipt_does_not_invent_overlay_id_when_absent(
    tmp_path: Path,
) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()

    rec = routing_telemetry_cell._emit_launch_routing_receipt(
        ops_dir=ops,
        conversation_id="cid-none",
        slot="ec2b-none",
        level="l3",
        role="builder",
        model=MODEL_SLUG_GEMINI_HELIUM_MEDIUM,
        dispatch_policy={"selection_receipt": {"overlay_id": ""}},
    )
    assert rec is not None
    rows = _read_jsonl(ops / "routing_ledger.jsonl")
    assert len(rows) == 1
    assert "overlay_id" not in rows[0].get("input_features", {})
    assert "overlay_id" not in rows[0].get("selected", {})

    census = _check_by_id(run_live_reality_census(tmp_path), "overlay_coverage")
    assert census["status"] == "fail"
    assert census["evidence"]["with_overlay_id"] == 0


def test_role_routing_selection_receipt_inherits_overlay_id_without_inventing(
    tmp_path: Path,
) -> None:
    prev_dp = role_routing_cell._LAST_DISPATCH_POLICY
    try:
        role_routing_cell._LAST_DISPATCH_POLICY = {}
        role_routing_cell.route_model_for_role(
            level="l3",
            role="builder",
            explicit=MODEL_SLUG_GEMINI_HELIUM_MEDIUM,
            cwd=tmp_path,
            emit_ledger=False,
            task_context={
                "pre_dispatch_binding": {"overlay_id": "role:builder"},
            },
        )
        dp_with = role_routing_cell.get_last_dispatch_policy()
        assert dp_with is not None
        assert dp_with["selection_receipt"]["overlay_id"] == "role:builder"
        assert dp_with["overlay_id"] == "role:builder"

        role_routing_cell._LAST_DISPATCH_POLICY = {}
        role_routing_cell.route_model_for_role(
            level="l3",
            role="builder",
            explicit=MODEL_SLUG_GEMINI_HELIUM_MEDIUM,
            cwd=tmp_path,
            emit_ledger=False,
            task_context={},
        )
        dp_without = role_routing_cell.get_last_dispatch_policy()
        assert dp_without is not None
        assert dp_without["selection_receipt"]["overlay_id"] == ""
    finally:
        role_routing_cell._LAST_DISPATCH_POLICY = prev_dp


def test_specialist_capsule_build_and_stamp_propagate_overlay_id_only_when_present(
    tmp_path: Path,
) -> None:
    card_path = tmp_path / "pcp_card.json"
    card_data: dict[str, Any] = {
        "level": "l3",
        "role": "builder",
        "model": MODEL_SLUG_GEMINI_HELIUM_MEDIUM,
        "pre_dispatch_binding": {"overlay_id": "role:builder"},
        "dispatch_policy": {"selection_receipt": {"overlay_id": ""}},
    }
    card_path.write_text(json.dumps(card_data), encoding="utf-8")

    built = specialist_capsule_cell.build_selection_receipt(card=card_data)
    assert built["overlay_id"] == "role:builder"

    stamped = specialist_capsule_cell.stamp_selection_receipt_into_card(
        card_path,
        {**built, "overlay_id": ""},
    )
    assert stamped["overlay_id"] == "role:builder"
    persisted = json.loads(card_path.read_text(encoding="utf-8"))
    assert persisted["overlay_id"] == "role:builder"
    assert persisted["pre_dispatch_binding"]["overlay_id"] == "role:builder"
    assert persisted["selection_receipt"]["overlay_id"] == "role:builder"
    dp_sr = persisted["dispatch_policy"]["selection_receipt"]
    assert dp_sr["overlay_id"] == "role:builder"

    empty_card_path = tmp_path / "empty_card.json"
    empty_card_data: dict[str, Any] = {
        "level": "l3",
        "role": "builder",
        "model": MODEL_SLUG_GEMINI_HELIUM_MEDIUM,
    }
    empty_card_path.write_text(json.dumps(empty_card_data), encoding="utf-8")
    empty_built = specialist_capsule_cell.build_selection_receipt(
        card=empty_card_data,
        dispatch_policy={"selection_receipt": {"overlay_id": ""}},
    )
    assert empty_built["overlay_id"] == ""
    empty_stamped = specialist_capsule_cell.stamp_selection_receipt_into_card(
        empty_card_path,
        empty_built,
    )
    assert empty_stamped["overlay_id"] == ""
    persisted_empty = json.loads(empty_card_path.read_text(encoding="utf-8"))
    assert "overlay_id" not in persisted_empty


def test_bus_launch_propagates_overlay_id_in_launch_result_without_inventing() -> None:
    assert callable(bus_launch.propagate_overlay_id)
    args = argparse.Namespace(level="l3", role="builder")

    result_with = {
        "pre_dispatch_binding": {"overlay_id": "role:builder"},
        "selection_receipt": {"overlay_id": ""},
        "pcp_card": {"overlay_id": "", "pre_dispatch_binding": {"overlay_id": ""}},
    }
    out_with = bus_launch._propagate_result_overlay_id(result_with, args)
    assert out_with["overlay_id"] == "role:builder"
    assert out_with["selection_receipt"]["overlay_id"] == "role:builder"
    assert out_with["pcp_card"]["overlay_id"] == "role:builder"
    assert out_with["pcp_card"]["pre_dispatch_binding"]["overlay_id"] == "role:builder"

    result_without = {
        "pre_dispatch_binding": {},
        "selection_receipt": {"overlay_id": ""},
    }
    out_without = bus_launch._propagate_result_overlay_id(result_without, args)
    assert "overlay_id" not in out_without
    assert out_without["selection_receipt"]["overlay_id"] == ""
