"""End-to-end live integration tests for EC-2 #8721 census telemetry seam."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.bus.launch_cells.context_binding import (
    _bind_pre_dispatch_context,
    propagate_overlay_id,
)
from fractalpus.octopus_ledger.ledger_schema_v2 import append_capability_event
from fractalpus.smartscripts.exec_receipt_guard import write_exec_receipt
from fractalpus.vitals.live_reality_census import run_live_reality_census


class _StubOverlayHost:
    """Minimal host supplying empty overlay/capsule hooks without mocking census or writers."""

    def _resolve_auto_specialist_overlay(self, **_kwargs: Any) -> tuple[Any, str]:
        return None, ""

    def _load_verified_capsule_injection(self, **_kwargs: Any) -> str:
        return ""


def _check_by_id(report: dict[str, Any], check_id: str) -> dict[str, Any]:
    for check in report["checks"]:
        if check["id"] == check_id:
            return check
    raise AssertionError(f"Missing census check: {check_id}")


def test_overlay_coverage_transitions_from_fail_to_pass_with_card_persistence(
    tmp_path: Path,
) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    routing_ledger = ops / "routing_ledger.jsonl"
    routing_ledger.write_text(
        json.dumps({"receipt_id": "rdr-empty", "overlay_id": ""}) + "\n",
        encoding="utf-8",
    )

    before = _check_by_id(run_live_reality_census(tmp_path), "overlay_coverage")
    assert before["status"] == "fail"
    assert before["evidence"]["rate"] == 0.0
    assert before["evidence"]["with_overlay_id"] == 0

    _prompt, binding_meta, _ov, resolved_overlay_id = _bind_pre_dispatch_context(
        _StubOverlayHost(),
        prompt_text="Close EC-2 overlay telemetry seam",
        slot="ec2-8721",
        level="L3",
        role="builder",
        norm_bus_lvl="l3",
        task_family="bugfix",
        tags=["census"],
        title="EC-2 overlay seam",
        owned_globs=["fractalpus/vitals/live_reality_census.py"],
        resolved_cwd=tmp_path,
        ops_dir=ops,
        no_auto_overlay=True,
    )
    assert resolved_overlay_id == "role:builder"

    # Mirror the exact live pcp_card.json shape observed in ec1-8719 / ec2-8721:
    # dispatch_policy.selection_receipt.overlay_id == "" while pre_dispatch_binding has "role:builder".
    card_path = ops / "shifts" / "ec2-8721" / "pcp_card.json"
    pcp_card: dict[str, Any] = {
        "slot": "ec2-8721",
        "pre_dispatch_binding": dict(binding_meta),
        "dispatch_policy": {
            "selection_receipt": {
                "role": "builder",
                "level": "l3",
                "overlay_id": "",
            }
        },
        "selection_receipt": {"role": "builder", "overlay_id": ""},
    }
    selection_receipt: dict[str, Any] = {"role": "builder", "overlay_id": ""}
    routing_row: dict[str, Any] = {
        "receipt_id": "rdr-live",
        "input_features": {"slot": "ec2-8721", "level": "L3", "role": "builder"},
    }

    propagated = propagate_overlay_id(
        pre_dispatch_binding=binding_meta,
        pcp_card=pcp_card,
        pcp_card_path=card_path,
        selection_receipt=selection_receipt,
        routing_ledger_row=routing_row,
        routing_ledger_path=routing_ledger,
        role="builder",
        is_coordinator=False,
    )
    assert propagated == "role:builder"
    assert selection_receipt["overlay_id"] == "role:builder"
    assert pcp_card["overlay_id"] == "role:builder"
    assert pcp_card["dispatch_policy"]["selection_receipt"]["overlay_id"] == "role:builder"

    persisted_card = json.loads(card_path.read_text(encoding="utf-8"))
    assert persisted_card["overlay_id"] == "role:builder"
    assert persisted_card["dispatch_policy"]["selection_receipt"]["overlay_id"] == "role:builder"
    assert persisted_card["selection_receipt"]["overlay_id"] == "role:builder"

    after = _check_by_id(run_live_reality_census(tmp_path), "overlay_coverage")
    assert after["status"] == "pass"
    assert after["evidence"]["with_overlay_id"] == 1
    assert after["evidence"]["total_records"] == 2
    assert after["evidence"]["rate"] == 0.5


def test_overlay_coverage_accepts_nested_non_empty_overlay_id_only(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    ledger = ops / "routing_ledger.jsonl"
    ledger.write_text(
        "\n".join(
            [
                json.dumps({"selection_receipt": {"overlay_id": "   "}}),
                json.dumps({"input_features": {"overlay_id": ""}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    fail_chk = _check_by_id(run_live_reality_census(tmp_path), "overlay_coverage")
    assert fail_chk["status"] == "fail"
    assert fail_chk["evidence"]["with_overlay_id"] == 0

    with ledger.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps({"pre_dispatch_binding": {"overlay_id": "squad:godot-gdscript-squad"}})
            + "\n"
        )
    pass_chk = _check_by_id(run_live_reality_census(tmp_path), "overlay_coverage")
    assert pass_chk["status"] == "pass"
    assert pass_chk["evidence"]["with_overlay_id"] == 1
    assert pass_chk["evidence"]["total_records"] == 3


def test_capability_ledger_transitions_fail_to_pass_and_excludes_failed_runs(
    tmp_path: Path,
) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    cap_ledger = ops / "capability_ledger.jsonl"
    exec_receipts = ops / "exec_receipts.jsonl"

    # Seed with only unverified/pending and failed rows -> MUST fail census.
    append_capability_event(
        cap_ledger,
        capability_id="cap-pending",
        stage="invoked",
        ok=True,
        verified=False,
        effective=False,
    )
    ev_failed = append_capability_event(
        cap_ledger,
        capability_id="cap-fail-nonzero",
        stage="verified",
        ok=True,
        verified=True,
        effective=True,
        exit_code=1,
    )
    assert ev_failed.ok is False
    assert ev_failed.verified is False
    assert ev_failed.effective is False

    rec_failed = write_exec_receipt(
        exec_receipts,
        skill_id="ec2-verify",
        ok=True,
        verified=True,
        effective=True,
        exit_code=2,
        stderr="command failed",
    )
    assert rec_failed["ok"] is False
    assert rec_failed["verified"] is False
    assert rec_failed["effective"] is False
    assert rec_failed["stage"] == "failed"

    before = _check_by_id(run_live_reality_census(tmp_path), "capability_ledger_verification")
    assert before["status"] == "fail"
    assert before["evidence"]["verified"] == 0
    assert before["evidence"]["effective"] == 0
    assert before["evidence"]["failed_excluded"] == 1
    assert before["evidence"]["exec_receipts_verified"] == 0
    assert before["evidence"]["exec_receipts_effective"] == 0

    # Append genuine passing events with exit_code=0 -> MUST pass census with verified > 0 & effective > 0.
    ev_ok = append_capability_event(
        cap_ledger,
        capability_id="cap-pass-live",
        stage="executed",
        ok=True,
        exit_code=0,
        tokens_saved_est=120,
    )
    assert ev_ok.verified is True
    assert ev_ok.effective is True

    rec_ok = write_exec_receipt(
        exec_receipts,
        skill_id="ec2-verify",
        ok=True,
        exit_code=0,
        tokens_saved_est=80,
    )
    assert rec_ok["verified"] is True
    assert rec_ok["effective"] is True

    after = _check_by_id(run_live_reality_census(tmp_path), "capability_ledger_verification")
    assert after["status"] == "pass"
    assert after["evidence"]["verified"] == 1
    assert after["evidence"]["effective"] == 1
    assert after["evidence"]["failed_excluded"] == 1
    assert after["evidence"]["exec_receipts_verified"] == 1
    assert after["evidence"]["exec_receipts_effective"] == 1


def test_capability_ledger_counts_live_v1_outcome_verified_and_rejects_spoofed_failures(
    tmp_path: Path,
) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    cap_ledger = ops / "capability_ledger.jsonl"

    rows = [
        {
            "schema_version": "1.0",
            "capability_id": "fractalpus.bus.launch",
            "event_type": "invoked",
            "effectiveness_state": "executed",
            "stage": "invoked",
            "state": "invoked",
        },
        {
            "schema_version": "1.0",
            "capability_id": "spoofed-failed-exit",
            "stage": "effective",
            "effectiveness_state": "outcome_verified",
            "verified": True,
            "exit_code": 1,
        },
        {
            "schema_version": "1.0",
            "capability_id": "spoofed-failed-ok",
            "stage": "verified",
            "verified": True,
            "ok": False,
        },
    ]
    cap_ledger.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )

    fail_chk = _check_by_id(run_live_reality_census(tmp_path), "capability_ledger_verification")
    assert fail_chk["status"] == "fail"
    assert fail_chk["evidence"]["verified"] == 0
    assert fail_chk["evidence"]["effective"] == 0
    assert fail_chk["evidence"]["failed_excluded"] == 2

    with cap_ledger.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "capability_id": "fractalpus.bus.launch",
                    "event_type": "effective",
                    "effectiveness_state": "outcome_verified",
                    "stage": "effective",
                    "state": "effective",
                }
            )
            + "\n"
        )

    pass_chk = _check_by_id(run_live_reality_census(tmp_path), "capability_ledger_verification")
    assert pass_chk["status"] == "pass"
    assert pass_chk["evidence"]["verified"] == 1
    assert pass_chk["evidence"]["effective"] == 1
    assert pass_chk["evidence"]["failed_excluded"] == 2
