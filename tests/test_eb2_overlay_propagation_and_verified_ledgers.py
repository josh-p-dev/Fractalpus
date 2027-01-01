"""Behavioral tests for EB-2 #8709: live overlay_id propagation and verified/effective receipts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.bus.launch_cells.context_binding import (
    _bind_pre_dispatch_context,
    propagate_overlay_id,
)
from fractalpus.octopus_ledger.ledger_schema_v2 import (
    CapabilityLedgerEventV2,
    append_capability_event,
    normalize_legacy_row,
)
from fractalpus.smartscripts.exec_receipt_guard import write_exec_receipt
from fractalpus.vitals.live_reality_census import (
    _check_capability_ledger_verification,
    _check_overlay_coverage,
)


class _DummyOrchestrator:
    """Minimal orchestrator stub for _bind_pre_dispatch_context without overlay files."""

    def _resolve_auto_specialist_overlay(self, **_kwargs: Any) -> tuple[Any, str]:
        return None, ""

    def _load_verified_capsule_injection(self, **_kwargs: Any) -> str:
        return ""


def test_bind_pre_dispatch_context_returns_resolved_overlay_id_as_fourth_element(
    tmp_path: Path,
) -> None:
    ob = _DummyOrchestrator()

    _prompt_b, meta_b, _ov_b, resolved_b = _bind_pre_dispatch_context(
        ob,
        prompt_text="Implement scoped fix",
        slot="slot-eb2-b1",
        level="L3",
        role="builder",
        norm_bus_lvl="l3",
        task_family="bugfix",
        tags=["routing"],
        title="EB-2 builder overlay",
        owned_globs=["fractalpus/bus/launch_cells/context_binding.py"],
        resolved_cwd=tmp_path,
        ops_dir=tmp_path / ".ops",
        no_auto_overlay=True,
    )
    assert resolved_b == "role:builder"
    assert meta_b["overlay_id"] == resolved_b

    _prompt_c, meta_c, _ov_c, resolved_c = _bind_pre_dispatch_context(
        ob,
        prompt_text="Coordinate EB-2",
        slot="slot-eb2-c1",
        level="L2",
        role="coordinator",
        norm_bus_lvl="l2",
        task_family="orchestration",
        tags=[],
        title="EB-2 coordinator overlay",
        owned_globs=[],
        resolved_cwd=tmp_path,
        ops_dir=tmp_path / ".ops",
    )
    assert resolved_c == "coord:coordinator"
    assert meta_c["overlay_id"] == resolved_c


def test_propagate_overlay_id_updates_receipt_card_and_routing_ledger(tmp_path: Path) -> None:
    routing_ledger = tmp_path / ".ops" / "routing_ledger.jsonl"
    binding = {"overlay_id": "coord:coordinator"}
    selection_receipt: dict[str, Any] = {"role": "coordinator"}
    card_receipt: dict[str, Any] = {"gear": "cruise"}
    pcp_card: dict[str, Any] = {"selection_receipt": card_receipt}
    ledger_row: dict[str, Any] = {"role": "coordinator", "gear": "cruise", "passed": True}

    resolved = propagate_overlay_id(
        pre_dispatch_binding=binding,
        pcp_card=pcp_card,
        selection_receipt=selection_receipt,
        routing_ledger_row=ledger_row,
        routing_ledger_path=routing_ledger,
        role="coordinator",
        is_coordinator=True,
    )

    assert resolved == "coord:coordinator"
    assert selection_receipt["overlay_id"] == "coord:coordinator"
    assert pcp_card["overlay_id"] == "coord:coordinator"
    assert pcp_card["selection_receipt"]["overlay_id"] == "coord:coordinator"
    assert ledger_row["overlay_id"] == "coord:coordinator"

    rows = [json.loads(line) for line in routing_ledger.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert rows[0]["overlay_id"] == "coord:coordinator"

    coverage = _check_overlay_coverage(tmp_path)
    assert coverage["status"] == "pass"
    assert coverage["evidence"]["with_overlay_id"] == 1
    assert coverage["evidence"]["rate"] == 1.0


def test_propagate_overlay_id_priority_and_non_empty_fallback() -> None:
    assert (
        propagate_overlay_id(
            pre_dispatch_binding={"routing_arm": {"overlay_id": "arm:ov-1"}},
            role="builder",
        )
        == "arm:ov-1"
    )
    assert (
        propagate_overlay_id(
            pcp_card={"pre_dispatch_binding": {"overlay_id": "card-bind:ov-2"}},
            role="builder",
        )
        == "card-bind:ov-2"
    )
    assert propagate_overlay_id(role="My Role!", is_coordinator=True) == "coord:my_role"
    assert propagate_overlay_id(role="   ", is_coordinator=False) == "role:default"


def test_append_capability_event_zero_exit_code_verifies_and_passes_census(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"

    ev = append_capability_event(
        ledger,
        capability_id="cap-eb2-ok",
        stage="executed",
        ok=True,
        exit_code=0,
        tokens_saved_est=250,
    )
    assert ev.ok is True
    assert ev.verified is True
    assert ev.effective is True
    assert ev.stage == "verified"
    assert ev.metadata["exit_code"] == 0

    census = _check_capability_ledger_verification(tmp_path)
    assert census["status"] == "pass"
    assert census["evidence"]["verified"] >= 1


def test_append_capability_event_nonzero_exit_code_and_false_ok_fail_closed(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"

    ev_nonzero = append_capability_event(
        ledger,
        capability_id="cap-eb2-nonzero",
        stage="verified",
        ok=True,
        verified=True,
        effective=True,
        exit_code=1,
    )
    assert ev_nonzero.ok is False
    assert ev_nonzero.verified is False
    assert ev_nonzero.effective is False
    assert ev_nonzero.stage == "failed"
    assert ev_nonzero.metadata["exit_code"] == 1

    ev_false = append_capability_event(
        ledger,
        capability_id="cap-eb2-false",
        stage="verified",
        ok=False,
        verified=True,
        effective=True,
    )
    assert ev_false.ok is False
    assert ev_false.verified is False
    assert ev_false.effective is False

    ev_meta_nonzero = CapabilityLedgerEventV2(
        capability_id="cap-eb2-meta",
        stage="verified",
        ok=True,
        verified=True,
        effective=True,
        metadata={"exit_code": 2},
    )
    assert ev_meta_nonzero.ok is False
    assert ev_meta_nonzero.verified is False
    assert ev_meta_nonzero.effective is False


def test_capability_ledger_event_live_verified_and_bool_exit_code_guard() -> None:
    ev_live = CapabilityLedgerEventV2(
        capability_id="cap-eb2-live",
        stage="executed",
        ok=True,
        metadata={"live_verified": True},
    )
    assert ev_live.verified is True
    assert ev_live.effective is True

    # bool must not be coerced as exit_code == 0 or non-zero int
    ev_bool = CapabilityLedgerEventV2(
        capability_id="cap-eb2-bool",
        stage="effective",
        ok=True,
        metadata={"exit_code": False},
    )
    assert ev_bool.ok is True
    assert ev_bool.effective is True
    assert ev_bool.verified is False


def test_write_exec_receipt_exit_code_zero_and_nonzero(tmp_path: Path) -> None:
    receipt_path = tmp_path / "exec_receipts.jsonl"

    rec_ok = write_exec_receipt(
        receipt_path,
        skill_id="pre-pr-verify",
        ok=True,
        exit_code=0,
        tokens_saved_est=180,
    )
    assert rec_ok["ok"] is True
    assert rec_ok["effective"] is True
    assert rec_ok["verified"] is True
    assert rec_ok["stage"] == "verified"
    assert rec_ok["exit_code"] == 0

    rec_custom = write_exec_receipt(
        receipt_path,
        skill_id="pre-pr-verify",
        ok=True,
        exit_code=0,
        stage="live_checked",
    )
    assert rec_custom["verified"] is True
    assert rec_custom["effective"] is True
    assert rec_custom["stage"] == "live_checked"
    assert rec_custom["exit_code"] == 0

    rec_nonzero = write_exec_receipt(
        receipt_path,
        skill_id="pre-pr-verify",
        ok=True,
        verified=True,
        effective=True,
        exit_code=2,
        stderr="gate failed",
    )
    assert rec_nonzero["ok"] is False
    assert rec_nonzero["effective"] is False
    assert rec_nonzero["verified"] is False
    assert rec_nonzero["stage"] == "failed"
    assert rec_nonzero["exit_code"] == 2
    assert rec_nonzero["stderr_tail"] == "gate failed"

    rec_false = write_exec_receipt(
        receipt_path,
        skill_id="pre-pr-verify",
        ok=False,
        verified=True,
        effective=True,
    )
    assert rec_false["ok"] is False
    assert rec_false["effective"] is False
    assert rec_false["verified"] is False
    assert rec_false["stage"] == "failed"

    rows = [json.loads(line) for line in receipt_path.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["exit_code"] == 0
    assert rows[2]["exit_code"] == 2


def test_normalize_legacy_row_never_backfills_verified_on_failed_history() -> None:
    failed = normalize_legacy_row(
        {
            "organ_id": "legacy-cap",
            "status": "failed",
            "verified": True,
            "live_verified": True,
            "effective": True,
            "exit_code": 1,
            "ts_utc": "2027-01-01T00:00:00Z",
        }
    )
    assert failed.ok is False
    assert failed.verified is False
    assert failed.effective is False

    nonzero_no_status = normalize_legacy_row(
        {
            "organ_id": "legacy-cap-2",
            "ok": True,
            "verified": True,
            "exit_code": 3,
            "ts_utc": "2027-01-01T00:00:00Z",
        }
    )
    assert nonzero_no_status.ok is False
    assert nonzero_no_status.verified is False
    assert nonzero_no_status.effective is False
