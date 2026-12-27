"""Behavioral acceptance tests for Stage-2 Lane S2-4.

Covers:
1. done_cmd_cell write-after-validate fix (never leaves poison DONE.json on disk).
2. 4-Gate DecisionContractV1/DecisionEffectV1 enforcement across effective_work,
   done_honesty_cell, and octopus_ledger.emitter.
3. Canonical string provenance enforcement ("live_execution"|"dry_run"|"synthetic_test").
4. Durable org-owned .ops/integration_backlog.json persistence across census,
   organ_activation_audit, and worker retirement (Pillar 4: operational_credit == 0.0).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import org_bus  # noqa: E402
from fractalpus.bus_cells import done_cmd_cell, done_honesty_cell  # noqa: E402
from fractalpus.effective_work import (  # noqa: E402
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
    STATUS_INTEGRATION_GAP,
    STATUS_STAGED_DEPENDENCY,
    STATUS_UNREALIZED_POTENTIAL,
    evaluate_decision_effect_gates,
    load_integration_backlog,
    upsert_integration_backlog,
)
from fractalpus.octopus_ledger.census import run_organ_census  # noqa: E402
from fractalpus.octopus_ledger.emitter import (  # noqa: E402
    LEDGER_FILENAME,
    PROVENANCE_DRY_RUN,
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
    emit_organ_event,
    read_ledger_events,
    record_organ_activation,
)
from fractalpus.organ_activation_audit import run_organ_activation_audit  # noqa: E402


def _make_done_args(tmp_path: Path, **overrides: Any) -> argparse.Namespace:
    defaults: dict[str, Any] = {
        "slot": "s2_4_slot",
        "file": "",
        "out": str(tmp_path / "DONE.json"),
        "cid": "cid-s2-4-001",
        "deliverable": str(tmp_path / "deliverable.md"),
        "status": "completed",
        "verify_cmd": "pytest -q",
        "verify_exit_code": 0,
        "tests_passed": 5,
        "tests_failed": 0,
        "expected_deliverable": [],
        "no_change_justified": False,
        "no_change_rationale": "",
        "gh_issue_updated": True,
        "pr_url": "",
        "commit_sha": "",
        "repo_root": str(tmp_path),
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _full_4gate_contract_and_effect(**overrides: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    contract: dict[str, Any] = {
        "schema_version": DECISION_CONTRACT_SCHEMA,
        "producer_id": "organ.producer",
        "identified_consumer": "organ.consumer",
        "activation_mechanism": "hooks/pre_tool_use.py",
        "default_on": True,
    }
    effect: dict[str, Any] = {
        "schema_version": DECISION_EFFECT_SCHEMA,
        "producer_id": "organ.producer",
        "claimed_state": "EFFECTIVE",
        "provenance": PROVENANCE_LIVE,
        "crash_count": 0,
        "behavioral_delta": {"changed": True, "before": "raw", "after": "routed", "receipt_id": "rx-42"},
    }
    for k, v in overrides.items():
        if k in contract:
            contract[k] = v
        else:
            effect[k] = v
    return contract, effect


def test_done_cmd_invalid_never_writes_poison_done_or_mutates_shift_card(tmp_path: Path) -> None:
    shift_dir = tmp_path / ".ops" / "shifts"
    shift_dir.mkdir(parents=True)
    shift_card = shift_dir / "cid-s2-4-001.json"
    shift_card.write_text(json.dumps({"conversation_id": "cid-s2-4-001", "status": "active", "slot": "s2_4_slot"}), encoding="utf-8")
    out_path = tmp_path / "DONE.json"
    # Missing deliverable -> strict validation fails.
    rc = done_cmd_cell.cmd_done(_make_done_args(tmp_path, deliverable=str(tmp_path / "missing.md")))
    assert rc == 1
    assert not out_path.exists()
    assert list(tmp_path.glob("*.tmp")) == []
    assert json.loads(shift_card.read_text(encoding="utf-8"))["status"] == "active"

    # Pre-existing valid sentinel must NOT be overwritten by a failing invocation.
    sentinel_text = '{"preserved": true}\n'
    out_path.write_text(sentinel_text, encoding="utf-8")
    rc2 = done_cmd_cell.cmd_done(_make_done_args(tmp_path, deliverable=str(tmp_path / "missing.md"), status="bogus"))
    assert rc2 == 1
    assert out_path.read_text(encoding="utf-8") == sentinel_text

    # Valid invocation atomically writes DONE.json and updates shift card.
    deliv = tmp_path / "deliverable.md"
    deliv.write_text("git sha deadbeef1\n5 passed\n", encoding="utf-8")
    # Coincident output and deliverable path must be rejected before overwriting.
    assert done_cmd_cell.cmd_done(_make_done_args(tmp_path, out=str(deliv), deliverable=str(deliv))) == 1
    assert deliv.read_text(encoding="utf-8") == "git sha deadbeef1\n5 passed\n"
    rc3 = done_cmd_cell.cmd_done(_make_done_args(tmp_path, deliverable=str(deliv)))
    assert rc3 == 0
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["status"] == "completed"
    assert json.loads(shift_card.read_text(encoding="utf-8"))["status"] == "completed"


def test_4gate_decision_effect_rejects_self_cert_and_missing_gates() -> None:
    contract, effect = _full_4gate_contract_and_effect()
    ok = evaluate_decision_effect_gates({"organ_id": "organ.producer", "invoked": True}, contract=contract, effect=effect)
    assert ok["effective_state"] == "EFFECTIVE"
    assert ok["operational_credit"] == 1.0
    assert ok["downgraded"] is False

    # Producer self-certified EFFECTIVE -> downgraded to INVOKED with credit 0.0.
    bad_self = evaluate_decision_effect_gates(
        {"organ_id": "organ.producer", "invoked": True},
        contract=contract,
        effect={**effect, "self_certified": True},
    )
    assert bad_self["effective_state"] == "INVOKED"
    assert bad_self["operational_credit"] == 0.0
    assert bad_self["downgraded"] is True
    assert bad_self["self_certified_rejected"] is True

    # Missing consumer, shadow activation, dry_run, crash, and missing delta each downgrade.
    cases = [
        ({"identified_consumer": "organ.producer"}, "consumer_matches_producer"),
        ({"default_on": False}, "missing_default_on_activation"),
        ({"provenance": PROVENANCE_DRY_RUN}, "non_live_provenance:dry_run"),
        ({"crash_count": 1}, "execution_crash_detected"),
        ({"behavioral_delta": {"changed": False}}, "missing_behavioral_delta_receipt"),
    ]
    for override, expected_failure in cases:
        c, e = _full_4gate_contract_and_effect(**override)
        res = evaluate_decision_effect_gates({"organ_id": "organ.producer", "invoked": True}, contract=c, effect=e)
        assert res["downgraded"] is True
        assert res["effective_state"] == "INVOKED"
        assert res["operational_credit"] == 0.0
        assert expected_failure in res["gate_failures"]

    # Honest producer recording INVOKED with behavioral_delta passes with credit 0.0.
    honest = evaluate_decision_effect_gates(
        {"organ_id": "organ.producer", "invoked": True},
        effect={"claimed_state": "INVOKED", "provenance": PROVENANCE_LIVE, "behavioral_delta": {"changed": True}},
    )
    assert honest["downgraded"] is False
    assert honest["effective_state"] == "INVOKED"
    assert honest["operational_credit"] == 0.0

    # Astra Pass-1 cures: receipt-level self-cert, conflicting producer/provenance/claim, explicit invoked=0 veto.
    rcpt_self = evaluate_decision_effect_gates(
        {"organ_id": "organ.producer", "invoked": True},
        contract=contract,
        effect={**effect, "behavioral_delta": {"changed": True, "self_certified": True}},
    )
    assert rcpt_self["downgraded"] is True and rcpt_self["operational_credit"] == 0.0
    conflict_prod = evaluate_decision_effect_gates(
        {"organ_id": "organ.real", "invoked": True}, contract=contract, effect=effect
    )
    assert "conflicting_producer_id" in conflict_prod["gate_failures"] and conflict_prod["operational_credit"] == 0.0
    override_default_off = evaluate_decision_effect_gates(
        {"organ_id": "organ.producer", "invoked": True},
        contract={**contract, "default_on": False},
        effect={**effect, "default_on": True},
    )
    assert override_default_off["downgraded"] is True and override_default_off["operational_credit"] == 0.0
    conflict_prov = evaluate_decision_effect_gates(
        {"organ_id": "organ.producer", "invoked": True, "provenance": PROVENANCE_DRY_RUN},
        contract=contract,
        effect=effect,
    )
    assert conflict_prov["downgraded"] is True and "conflicting_provenance" in conflict_prov["gate_failures"]
    zero_inv = evaluate_decision_effect_gates(
        {"organ_id": "organ.producer", "invoked": 0}, contract=contract, effect=effect
    )
    assert zero_inv["downgraded"] is True and "zero_invocations_cannot_earn_credit" in zero_inv["gate_failures"]


def test_done_honesty_rejects_self_certified_effective_and_accepts_4gate(tmp_path: Path) -> None:
    deliv = tmp_path / "deliverable.md"
    deliv.write_text("deadbeef1 2 passed\n", encoding="utf-8")
    base = {
        "slot": "s2_4_slot",
        "role": "builder",
        "level": "L2",
        "model": "gemini-helium-high",
        "status": "completed",
        "conversation_id": "cid-123",
        "deliverable_path": str(deliv),
        "completed_utc": "2026-12-27T05:00:00Z",
        "gh_issue_updated": True,
    }
    bad_path = tmp_path / "DONE_bad.json"
    bad_path.write_text(
        json.dumps({**base, "decision_effect": {"claimed_state": "EFFECTIVE", "self_certified": True}}),
        encoding="utf-8",
    )
    bad_report = done_honesty_cell.validate_done_sentinel(bad_path, strict=True)
    assert bad_report["valid"] is False
    assert any("decision_effect_self_certified_rejected" in e for e in bad_report["errors"])

    # decision_state="CONSUMED" and conflicting outer/inner claims must be rejected.
    ds_path = tmp_path / "DONE_ds.json"
    ds_path.write_text(json.dumps({**base, "decision_state": "CONSUMED"}), encoding="utf-8")
    assert done_honesty_cell.validate_done_sentinel(ds_path, strict=True)["valid"] is False

    contract, effect = _full_4gate_contract_and_effect()
    good_path = tmp_path / "DONE_good.json"
    good_path.write_text(json.dumps({**base, "decision_contract": contract, "decision_effect": effect}), encoding="utf-8")
    good_report = done_honesty_cell.validate_done_sentinel(good_path, strict=True)
    assert good_report["valid"] is True
    assert good_report["honesty_score"]["decision_effect"]["effective_state"] == "EFFECTIVE"

    # Plural decision_contracts + decision_effects pairing works cleanly.
    plural_path = tmp_path / "DONE_plural.json"
    plural_path.write_text(json.dumps({**base, "decision_contracts": [contract], "decision_effects": [effect]}), encoding="utf-8")
    assert done_honesty_cell.validate_done_sentinel(plural_path, strict=True)["valid"] is True
    assert org_bus.validate_json_packet(bad_path, "done", strict=True)


def test_emitter_enforces_canonical_provenance_and_downgrades_unverified_effective(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()

    # Non-string / invalid provenance is rejected on write.
    with pytest.raises(ValueError):
        emit_organ_event("organ.x", "invoked", provenance={"source": "live_execution"}, ops_dir=ops_dir)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        emit_organ_event("organ.x", "invoked", provenance="bogus_source", ops_dir=ops_dir)

    # Dry-run / synthetic / self-certified effective claims downgrade strictly to invoked (credit 0.0).
    rec_dry = emit_organ_event("organ.dry", "effective", provenance=PROVENANCE_DRY_RUN, tokens_saved_est=99, ops_dir=ops_dir)
    assert rec_dry is not None and rec_dry["event_type"] == "invoked"
    assert rec_dry["provenance"] == PROVENANCE_DRY_RUN
    assert rec_dry["tokens_saved_est"] == 0
    assert rec_dry["detail"]["operational_credit"] == 0.0

    rec_self = record_organ_activation(
        "organ.self",
        invoked=True,
        effective=True,
        provenance=PROVENANCE_LIVE,
        decision_effect={"claimed_state": "EFFECTIVE", "self_certified": True},
        ops_dir=ops_dir,
    )
    assert rec_self is not None and rec_self["event_type"] == "invoked"
    assert rec_self["detail"]["downgraded_from"] == "effective"
    assert rec_self["detail"]["operational_credit"] == 0.0
    assert len([e for e in read_ledger_events(ops_dir=ops_dir) if e["organ_id"] == "organ.self"]) == 1

    # Full 4-gate contract permits EFFECTIVE emission with canonical provenance.
    contract, effect = _full_4gate_contract_and_effect()
    rec_ok = record_organ_activation(
        "organ.producer",
        invoked=True,
        effective=True,
        provenance=PROVENANCE_LIVE,
        decision_contract=contract,
        decision_effect=effect,
        ops_dir=ops_dir,
    )
    assert rec_ok is not None and rec_ok["event_type"] == "effective"
    assert rec_ok["detail"]["operational_credit"] == 1.0
    paired_inv = [e for e in read_ledger_events(ops_dir=ops_dir) if e["organ_id"] == "organ.producer" and e["event_type"] == "invoked"]
    assert paired_inv[0]["detail"]["decision_effect_state"] == "INVOKED"
    assert paired_inv[0]["detail"]["operational_credit"] == 0.0

    # Legacy dict provenance on disk normalizes to canonical string on read (fail-closed to synthetic_test).
    ledger = ops_dir / LEDGER_FILENAME
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"organ_id": "legacy.dict", "state": "invoked", "provenance": {"unknown": True}}) + "\n")
    legacy = [e for e in read_ledger_events(ops_dir=ops_dir) if e["organ_id"] == "legacy.dict"]
    assert legacy[0]["provenance"] == PROVENANCE_SYNTHETIC


def test_integration_backlog_persists_invoked_zero_and_survives_worker_retirement(tmp_path: Path) -> None:
    repo = tmp_path / "mini_repo"
    (repo / "fractalpus").mkdir(parents=True)
    (repo / "fractalpus" / "idle_organ.py").write_text("VALUE = 1\n", encoding="utf-8")
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / LEDGER_FILENAME).write_text("", encoding="utf-8")

    # Census upserts invoked==0 organ into org-owned integration_backlog.json with credit 0.0.
    report = run_organ_census(repo)
    assert report["integration_backlog_path"]
    backlog = load_integration_backlog(ops_dir)
    entry = backlog["entries"]["fractalpus.idle_organ"]
    assert entry["classification"] in {STATUS_UNREALIZED_POTENTIAL, STATUS_INTEGRATION_GAP}
    assert entry["operational_credit"] == 0.0
    assert entry["compost_eligible"] is False
    assert entry["owner"] == "org"
    assert entry["owner_scope"] == "org"
    assert entry["status"] == "open"
    assert backlog["open_count"] >= 1

    # Corrupt backlog must abort upsert rather than wiping existing file.
    corrupt_ops = tmp_path / "corrupt_ops"
    corrupt_ops.mkdir()
    corrupt_file = corrupt_ops / "integration_backlog.json"
    corrupt_file.write_text("{broken json", encoding="utf-8")
    with pytest.raises((ValueError, json.JSONDecodeError)):
        upsert_integration_backlog(corrupt_ops, [{"organ_id": "x"}], source="test")
    assert corrupt_file.read_text(encoding="utf-8") == "{broken json"

    # Worker assignment followed by retirement / org handback preserves entry and previous_owners.
    upsert_integration_backlog(
        ops_dir,
        [{"organ_id": "staged.dep", "kind": "staged_dependency", "classification": STATUS_STAGED_DEPENDENCY, "gap_type": STATUS_STAGED_DEPENDENCY, "owner": "worker:retired-1"}],
        source="worker_stage",
    )
    upsert_integration_backlog(ops_dir, [{"organ_id": "staged.dep", "owner": "org"}], source="worker_retire")
    # Partial unrelated audit preserves both existing entries!
    audit = run_organ_activation_audit(repo, include_downstream_init=False, organ_ids=["auto_transmission"], persist_backlog=True)
    assert audit["integration_backlog_path"]
    after = load_integration_backlog(ops_dir)
    assert "fractalpus.idle_organ" in after["entries"]
    assert after["entries"]["staged.dep"]["owner"] == "org"
    assert after["entries"]["staged.dep"]["previous_owners"] == ["worker:retired-1"]
    assert after["entries"]["staged.dep"]["operational_credit"] == 0.0
    assert after["entries"]["staged.dep"]["compost_eligible"] is False
    assert after["entries"]["auto_transmission"]["operational_credit"] == 0.0
    assert after["entries"]["auto_transmission"]["compost_eligible"] is False


def test_census_excludes_boilerplate_joins_aliases_and_groups_unwired_subsystems(tmp_path: Path) -> None:
    repo = tmp_path / "alias_repo"
    for rel in (
        "fractalpus/__init__.py",
        "fractalpus/_helpers.py",
        "fractalpus/architect/ast_conflict_cones.py",
        "fractalpus/mcp_server/tools.py",
        "fractalpus/smartscripts/stack_packs.py",
        "fractalpus/dormant_pkg/alpha.py",
        "fractalpus/dormant_pkg/beta.py",
    ):
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("VALUE = 1\n", encoding="utf-8")
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    events = [
        {"capability_id": "architect_cones", "state": "invoked", "provenance": PROVENANCE_LIVE},
        {"capability_id": "mcp:octopus_census", "state": "invoked", "provenance": PROVENANCE_LIVE},
        {"capability_id": "stack-python-verify", "state": "invoked", "provenance": PROVENANCE_LIVE},
        {"capability_id": "fractalpus.dormant_pkg.alpha", "state": "invoked", "provenance": PROVENANCE_DRY_RUN},
    ]
    (ops_dir / LEDGER_FILENAME).write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    report = run_organ_census(repo)
    organ_ids = {row["organ_id"] for row in report["organs"]}
    assert "fractalpus" not in organ_ids
    assert "fractalpus._helpers" not in organ_ids
    by_id = {row["organ_id"]: row for row in report["organs"]}
    assert by_id["fractalpus.architect.ast_conflict_cones"]["invoked"] == 1
    assert by_id["fractalpus.mcp_server.tools"]["invoked"] == 1
    assert by_id["fractalpus.smartscripts.stack_packs"]["invoked"] == 1
    # Dry-run event must NOT mask zero live invocation gap!
    assert by_id["fractalpus.dormant_pkg.alpha"]["invoked"] == 0

    backlog = load_integration_backlog(ops_dir)
    sub_entry = backlog["entries"]["subsystem:fractalpus.dormant_pkg"]
    assert sub_entry["gap_type"] == STATUS_INTEGRATION_GAP
    assert sub_entry["operational_credit"] == 0.0
    assert sub_entry["compost_eligible"] is False
    assert set(sub_entry["depends_on"]) == {"fractalpus.dormant_pkg.alpha", "fractalpus.dormant_pkg.beta"}
    assert "fractalpus.dormant_pkg" in report["subsystem_counts"]
