"""Tests for DW-3 #8652: honest verified/effective receipts, BOM stripper, JSONL compactor, and SmartScript version sweeper."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.octopus_ledger.ledger_schema_v2 import (
    CapabilityLedgerEventV2,
    append_capability_event,
    normalize_legacy_row,
)
from fractalpus.smartscripts.exec_receipt_guard import write_exec_receipt
from fractalpus.vitals.bom_and_jsonl_compactor import (
    UTF8_BOM,
    compact_jsonl_rows,
    run_bom_and_jsonl_compaction,
    strip_utf8_boms,
    sweep_smartscript_versions,
)


def test_exec_receipt_default_passing_is_effective_not_verified(tmp_path: Path) -> None:
    path = tmp_path / "exec_receipts.jsonl"
    rec = write_exec_receipt(path, skill_id="pre-pr-verify", ok=True, tokens_saved_est=120)
    assert rec["ok"] is True
    assert rec["effective"] is True
    assert rec["verified"] is False
    assert rec["stage"] == "effective"
    row = json.loads(path.read_text(encoding="utf-8").strip())
    assert row["effective"] is True
    assert row["verified"] is False
    assert row["stage"] == "effective"


def test_exec_receipt_verified_passing(tmp_path: Path) -> None:
    path = tmp_path / "exec_receipts.jsonl"
    rec = write_exec_receipt(path, skill_id="pre-pr-verify", ok=True, verified=True)
    assert rec["ok"] is True
    assert rec["effective"] is True
    assert rec["verified"] is True
    assert rec["stage"] == "verified"


def test_exec_receipt_failed_run_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "exec_receipts.jsonl"
    rec = write_exec_receipt(
        path,
        skill_id="pre-pr-verify",
        ok=False,
        effective=True,
        verified=True,
        stage="verified",
        stderr="boom",
    )
    assert rec["ok"] is False
    assert rec["effective"] is False
    assert rec["verified"] is False
    assert rec["stage"] == "failed"
    assert rec["stderr_tail"] == "boom"


@pytest.mark.parametrize("bad_skill", ["", "   ", "unknown", "UNKNOWN"])
def test_exec_receipt_rejects_blank_or_unknown_skill_id(tmp_path: Path, bad_skill: str) -> None:
    path = tmp_path / "exec_receipts.jsonl"
    with pytest.raises(ValueError, match="skill_id"):
        write_exec_receipt(path, skill_id=bad_skill, ok=True)
    assert not path.exists()


def test_ledger_schema_v2_effective_and_verified_semantics(tmp_path: Path) -> None:
    ledger = tmp_path / "capability_ledger.jsonl"

    ev_eff = append_capability_event(ledger, capability_id="cap-a", stage="effective", ok=True)
    assert ev_eff.effective is True
    assert ev_eff.verified is False

    ev_ver = append_capability_event(ledger, capability_id="cap-b", stage="verified", ok=True)
    assert ev_ver.effective is True
    assert ev_ver.verified is True

    ev_fail = append_capability_event(
        ledger,
        capability_id="cap-c",
        stage="verified",
        ok=False,
        verified=True,
        effective=True,
    )
    assert ev_fail.ok is False
    assert ev_fail.verified is False
    assert ev_fail.effective is False

    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["effective"] is True
    assert rows[0]["verified"] is False
    assert rows[1]["effective"] is True
    assert rows[1]["verified"] is True
    assert rows[2]["effective"] is False
    assert rows[2]["verified"] is False


def test_ledger_schema_v2_normalize_legacy_row_fails_closed() -> None:
    failed_row = normalize_legacy_row(
        {
            "organ_id": "legacy-organ",
            "status": "failed",
            "verified": True,
            "effective": True,
            "ts_utc": "2027-01-01T00:00:00Z",
        }
    )
    assert isinstance(failed_row, CapabilityLedgerEventV2)
    assert failed_row.ok is False
    assert failed_row.verified is False
    assert failed_row.effective is False

    ok_row = normalize_legacy_row(
        {
            "organ_id": "legacy-organ",
            "status": "effective",
            "ts_utc": "2027-01-01T00:00:00Z",
        }
    )
    assert ok_row.ok is True
    assert ok_row.effective is True
    assert ok_row.verified is False


def test_strip_utf8_boms_dry_run_and_apply(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    json_file = ops / "state.json"
    jsonl_file = ops / "events.jsonl"
    bad_json = ops / "corrupt.json"
    top_cfg = tmp_path / "fractalpus.config.json"

    json_file.write_bytes(UTF8_BOM + b'{"ok": true}\n')
    jsonl_file.write_bytes(UTF8_BOM + b'{"id": 1}\n{"id": 2}\n')
    bad_json.write_bytes(UTF8_BOM + b"{not-valid-json")
    top_cfg.write_bytes(UTF8_BOM + b'{"version": "1.0"}\n')

    dry = strip_utf8_boms(tmp_path, dry_run=True)
    assert dry["bom_found"] == 4
    assert dry["stripped"] == 3
    assert dry["skipped"] == 1
    assert json_file.read_bytes().startswith(UTF8_BOM)

    applied = strip_utf8_boms(tmp_path, dry_run=False)
    assert applied["bom_found"] == 4
    assert applied["stripped"] == 3
    assert applied["skipped"] == 1
    assert not json_file.read_bytes().startswith(UTF8_BOM)
    assert not jsonl_file.read_bytes().startswith(UTF8_BOM)
    assert not top_cfg.read_bytes().startswith(UTF8_BOM)
    assert json.loads(json_file.read_text(encoding="utf-8")) == {"ok": True}
    assert bad_json.read_bytes().startswith(UTF8_BOM)


def test_compact_jsonl_rows_enforces_4kb_limit(tmp_path: Path) -> None:
    spec_dir = tmp_path / ".ops" / "specialization"
    spec_dir.mkdir(parents=True)
    overlays = spec_dir / "overlays.jsonl"
    squads = spec_dir / "squads.jsonl"

    big_blob = "x" * 12000
    overlay_row = {
        "overlay_id": "ov-123",
        "role": "builder",
        "status": "active",
        "notes": big_blob,
    }
    squad_row = {
        "squad_id": "sq-999",
        "name": "blood-native-squad",
        "status": "active",
        "history": [big_blob, big_blob],
    }
    overlays.write_text(json.dumps(overlay_row) + "\n", encoding="utf-8")
    squads.write_text(json.dumps(squad_row) + "\n", encoding="utf-8")

    dry = compact_jsonl_rows(overlays, max_row_bytes=4096, dry_run=True)
    assert dry["rows_compacted"] == 1
    assert len(overlays.read_bytes()) > 4096

    res_ov = compact_jsonl_rows(overlays, max_row_bytes=4096, dry_run=False)
    res_sq = compact_jsonl_rows(squads, max_row_bytes=4096, dry_run=False)
    assert res_ov["max_row_bytes_after"] <= 4096
    assert res_sq["max_row_bytes_after"] <= 4096

    ov_parsed = json.loads(overlays.read_text(encoding="utf-8").strip())
    sq_parsed = json.loads(squads.read_text(encoding="utf-8").strip())
    assert ov_parsed["overlay_id"] == "ov-123"
    assert ov_parsed["_compacted"] is True
    assert sq_parsed["squad_id"] == "sq-999"
    assert sq_parsed["_compacted"] is True


def test_sweep_smartscript_versions_and_orchestrator(tmp_path: Path) -> None:
    ss_dir = tmp_path / ".ops" / "smartscripts"
    ss_dir.mkdir(parents=True)
    receipts = ss_dir / "exec_receipts.jsonl"
    receipts.write_text('{"ok":true}\n', encoding="utf-8")

    for wf_idx in range(10):
        for ver in range(1, 23):
            (ss_dir / f"wf_{wf_idx}.v{ver}.json").write_text(
                json.dumps({"wf": wf_idx, "ver": ver}),
                encoding="utf-8",
            )

    dry = sweep_smartscript_versions(ss_dir, max_files=199, keep_versions=2, dry_run=True)
    assert dry["files_before"] == 221
    assert dry["files_after"] < 200
    assert (ss_dir / "wf_0.v1.json").exists()

    applied = run_bom_and_jsonl_compaction(
        tmp_path,
        dry_run=False,
        max_row_bytes=4096,
        max_smartscript_files=199,
        keep_versions=2,
    )
    sweep = applied["smartscript_sweep"]
    assert sweep["files_after"] == 21
    assert receipts.exists()
    assert (ss_dir / "wf_0.v22.json").exists()
    assert (ss_dir / "wf_0.v21.json").exists()
    assert not (ss_dir / "wf_0.v1.json").exists()


def test_ops_bloat_gc_wires_bom_and_jsonl_compaction(tmp_path: Path) -> None:
    from fractalpus.scale_ops.ops_bloat_gc import BloatGcConfig, run_ops_bloat_gc

    ops = tmp_path / ".ops"
    ops.mkdir()
    bom_file = ops / "sample.json"
    bom_file.write_bytes(UTF8_BOM + b'{"hello":"world"}\n')

    receipt = run_ops_bloat_gc(ops, config=BloatGcConfig(dry_run=False, repo_root=tmp_path))
    data = receipt.to_dict()
    assert "bom_and_jsonl_compaction" in data
    assert data["bom_and_jsonl_compaction"]["bom_strip"]["stripped"] == 1
    assert not bom_file.read_bytes().startswith(UTF8_BOM)
