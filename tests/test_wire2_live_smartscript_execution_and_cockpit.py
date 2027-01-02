"""End-to-end on-disk verification for WIRE-2 (#9847): live SmartScript telemetry & cockpit."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.bus.launch_cells.telemetry import record_worktree_forge_receipt
from fractalpus.commands.fleet_pack_heal_cmd import (
    DEPOT_CI_FAILURE_TRIAGE_URI,
    DEPOT_HYGIENE_SCRUBBER_URI,
    run_depot_3gear_hooks,
)
from fractalpus.depot.ssdepot_library_importer import BASELINE_DEPOT_URIS
from fractalpus.smartscripts.ledger_bridge import (
    record_execution_outcome,
    sync_receipts_to_ledger,
)
from fractalpus.smartscripts.recorder import emit_capability_ledger_event
from fractalpus.vitals.foom_receipt_compiler import compile_foom_receipt
from fractalpus.vitals.live_hud_receipt_generator import (
    generate_smartscript_adoption_cockpit,
)


def test_ledger_bridge_emits_top_level_gear_and_nonzero_baseline_ms(tmp_path: Path) -> None:
    """record_execution_outcome writes top-level gear and baseline_ms > 0 on disk."""
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    receipt = {
        "receipt_id": "rcpt-wire2-001",
        "execution_id": "exec-wire2-001",
        "skill_id": "pre-pr-verify",
        "version": 1,
        "execution_mode": "system1_hit",
        "success": True,
        "provenance": "live_execution",
        "latency_ms": 120.5,
        "baseline_latency_ms": 0.0,
        "tokens_saved_est": 450,
    }
    outcome = record_execution_outcome(tmp_path, receipt, ledger_path=ledger_path)
    assert "effective" in outcome["emitted_states"]
    assert outcome["savings"]["baseline_ms"] > 0.0

    rows = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) >= 1
    effective_rows = [r for r in rows if r.get("state") == "effective"]
    assert len(effective_rows) == 1
    eff = effective_rows[0]
    assert eff["gear"] == "S0"
    assert eff["baseline_ms"] > 0.0
    assert eff["pareto_token_uplift"] == 450.0
    assert eff["pareto_usd_uplift"] > 0.0
    assert eff["detail"]["gear"] == "S0"
    assert eff["detail"]["baseline_ms"] > 0.0


def test_sync_receipts_bridges_live_and_skips_dry_run(tmp_path: Path) -> None:
    """sync_receipts_to_ledger bridges live receipts with gear/baseline and skips dry-run."""
    receipts_path = tmp_path / ".ops" / "smartscripts" / "exec_receipts.jsonl"
    receipts_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"

    live_rec = {
        "receipt_id": "rcpt-live-s1",
        "execution_id": "exec-live-s1",
        "skill_id": "merge-closeout",
        "execution_mode": "system1_jev",
        "success": True,
        "provenance": "live_execution",
        "latency_ms": 80.0,
        "tokens_saved_est": 300,
    }
    dry_rec = {
        "receipt_id": "rcpt-dry-001",
        "execution_id": "exec-dry-001",
        "skill_id": "retire-and-prune",
        "execution_mode": "dry_run",
        "success": True,
        "provenance": "dry_run",
        "dry_run": True,
        "tokens_saved_est": 0,
    }
    receipts_path.write_text(
        json.dumps(live_rec) + "\n" + json.dumps(dry_rec) + "\n",
        encoding="utf-8",
    )

    first = sync_receipts_to_ledger(
        tmp_path,
        ledger_path=ledger_path,
        receipts_path=receipts_path,
    )
    assert first["bridged"] == 1
    assert first["skipped_ineligible"] == 1

    # Second run is idempotent.
    second = sync_receipts_to_ledger(
        tmp_path,
        ledger_path=ledger_path,
        receipts_path=receipts_path,
    )
    assert second["bridged"] == 0
    assert second["skipped_existing"] == 1

    rows = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    effective_rows = [r for r in rows if r.get("state") == "effective"]
    assert len(effective_rows) == 1
    assert effective_rows[0]["gear"] == "S1"
    assert effective_rows[0]["baseline_ms"] > 0.0


def test_cockpit_and_foom_receipt_reconcile_exec_receipts_and_cursor(tmp_path: Path) -> None:
    """Cockpit and FOOM_RECEIPT.md flip from UNMEASURED to MEASURED from real on-disk files."""
    ops_dir = tmp_path / ".ops"
    ss_dir = ops_dir / "smartscripts"
    ss_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = ops_dir / "capability_ledger.jsonl"

    # 1. Ledger event with explicit S2 gear + crystallization flag.
    emit_capability_ledger_event(
        ledger_path,
        capability_id="ci-unblock",
        state="effective",
        kind="smartscript",
        execution_id="exec-ledger-s2",
        gear="S2",
        baseline_ms=4500.0,
        pareto_token_uplift=600.0,
        pareto_usd_uplift=0.0018,
        newly_crystallized=True,
        event="smartscript_crystallized",
    )

    # 2. Live worktree-forge receipt in exec_receipts.jsonl (plus duplicate of ledger exec_id).
    wt_receipt = record_worktree_forge_receipt(
        ops_dir=ops_dir,
        succeeded=True,
        dry_run=False,
        execution_id="exec-wt-s0",
        tokens_saved_est=120,
    )
    assert wt_receipt["gear"] == "S0"
    assert wt_receipt["baseline_latency_ms"] > 0.0

    # Dry-run worktree-forge receipt must NOT inflate baseline or counts.
    dry_wt = record_worktree_forge_receipt(
        ops_dir=ops_dir,
        succeeded=False,
        dry_run=True,
        execution_id="exec-wt-dry",
    )
    assert dry_wt["baseline_latency_ms"] == 0.0

    # Duplicate exec_id already in capability_ledger.jsonl must not double-count.
    with (ss_dir / "exec_receipts.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "execution_id": "exec-ledger-s2",
                    "skill_id": "ci-unblock",
                    "execution_mode": "system2_deepseek",
                    "success": True,
                }
            )
            + "\n"
        )

    # 3. Secondary receipts.jsonl with S1 execution.
    (ss_dir / "receipts.jsonl").write_text(
        json.dumps(
            {
                "receipt_id": "rcpt-secondary-s1",
                "skill_id": "pre-pr-verify",
                "execution_mode": "system1_jev",
                "success": True,
                "tokens_saved_est": 200,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # 4. Crystallizer cursor file.
    (ss_dir / "crystallizer_cursor.json").write_text(
        json.dumps({"newly_crystallized_names": ["auto-pre-pr-guard"]}),
        encoding="utf-8",
    )

    # Intentionally DO NOT create dead smartscript_adoption_receipt.json.
    assert not (ops_dir / "smartscript_adoption_receipt.json").exists()

    cockpit = generate_smartscript_adoption_cockpit(tmp_path)
    assert cockpit["status"] == "MEASURED"
    assert cockpit["ss_hits"] == 3
    assert cockpit["adoption_pct"] > 0.0
    assert cockpit["tier_mix"] == {"S0": 1, "S1": 1, "S2": 1}
    assert cockpit["pareto_token_uplift"] == 920.0
    assert cockpit["pareto_usd_uplift"] > 0.0
    assert "auto-pre-pr-guard" in cockpit["newly_crystallized_names"]
    assert "ci-unblock" in cockpit["newly_crystallized_names"]

    # End-to-end compile_foom_receipt must also surface the MEASURED cockpit.
    compiled = compile_foom_receipt(ops_dir=ops_dir, repo_root=tmp_path, strict_sealed=False)
    foom_cockpit = compiled["payload"]["smartscript_adoption_cockpit"]
    assert foom_cockpit["status"] == "MEASURED"
    assert foom_cockpit["ss_hits"] == 3
    assert foom_cockpit["adoption_pct"] > 0.0
    assert foom_cockpit["tier_mix"] == {"S0": 1, "S1": 1, "S2": 1}
    md_text = Path(compiled["out_md"]).read_text(encoding="utf-8")
    assert "**SS Hits:** `3`" in md_text


def test_baseline_depot_uris_and_3gear_hooks(tmp_path: Path) -> None:
    """BASELINE_DEPOT_URIS registers both hygiene & release verifiers; hooks stay honest."""
    assert "depot://library/public-hygiene-scrubber" in BASELINE_DEPOT_URIS
    assert "depot://library/release-asset-verifier" in BASELINE_DEPOT_URIS

    res = run_depot_3gear_hooks(tmp_path)
    assert res["ok"] is True
    by_uri = {h["uri"]: h for h in res["hooks"]}
    assert DEPOT_HYGIENE_SCRUBBER_URI in by_uri
    assert DEPOT_CI_FAILURE_TRIAGE_URI in by_uri
    for item in by_uri.values():
        assert item["s0_status"] == "ok"
        assert "depot_pack_executed" in item
        assert item["s1_executed_locally"] is False
        assert item["s2_executed_locally"] is False

    missing = run_depot_3gear_hooks(tmp_path / "missing-dir")
    assert missing["ok"] is False
