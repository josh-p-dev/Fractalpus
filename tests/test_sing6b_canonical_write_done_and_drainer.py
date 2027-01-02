"""Tests for SING-6B (#9728): canonical schema v2.0 write-done & recheck queue drainer."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.bus.finish import atomic_write_done_json, normalize_done_payload
from fractalpus.bus_cells.done_cmd_cell import (
    drain_done_audit_recheck_queue,
    register_subparser,
)
from fractalpus.bus_cells.done_honesty_cell import (
    DONE_SCHEMA_VERSION,
    canonicalize_done_payload,
    validate_done_board_closeout,
    write_done_json_atomic,
)
from fractalpus.commands.cli_cells.done_write_cell import write_done_atomic


def test_canonicalize_done_payload_v2_aliases_and_receipts() -> None:
    raw = {
        "schema_version": "1.0",
        "status": "completed",
        "commit_sha": "abc1234def5678",
        "pr_url": "https://github.com/org/repo/pull/42",
        "completed_utc": "2027-01-01T12:00:00Z",
        "verification": {"command": "pytest -q", "exit_code": 0, "tests_passed": 5, "tests_failed": 0},
    }
    canon = canonicalize_done_payload(raw)
    assert canon["schema_version"] == DONE_SCHEMA_VERSION == "2.0"
    assert canon["head_sha"] == "abc1234def5678"
    assert canon["commit_sha"] == "abc1234def5678"
    assert canon["completed_at_utc"] == "2027-01-01T12:00:00Z"
    assert canon["completed_utc"] == "2027-01-01T12:00:00Z"
    assert canon["verification_receipt"]["exit_code"] == 0
    assert isinstance(canon["receipts"], dict)
    assert canon["receipts"]["pr_url"] == "https://github.com/org/repo/pull/42"
    assert canon["receipts"]["head_sha"] == "abc1234def5678"


def test_canonicalize_preserves_conflicting_shas_for_validator() -> None:
    raw = {
        "ticket_issue": 9728,
        "gh_issue_updated": True,
        "pr_number": 100,
        "pr_url": "https://github.com/org/repo/pull/100",
        "commit_sha": "1111111aaaa",
        "head_sha": "2222222bbbb",
    }
    canon = canonicalize_done_payload(raw)
    assert canon["commit_sha"] == "1111111aaaa"
    assert canon["head_sha"] == "2222222bbbb"
    board = validate_done_board_closeout(canon)
    assert board["drift_detected"] is True
    assert any("pr_sha_mismatch" in e for e in board["errors"])


def test_done_write_atomic_delegates_to_canonical_v2(tmp_path: Path) -> None:
    out = tmp_path / "slot-a" / "DONE.json"
    res = write_done_atomic(
        out,
        status="completed",
        conversation_id="cid-9728",
        gh_issue_updated=True,
        extra={
            "commit_sha": "deadbeef1234",
            "pr_url": "https://github.com/org/repo/pull/7",
        },
    )
    assert res["ok"] is True
    on_disk = json.loads(out.read_text(encoding="utf-8"))
    assert on_disk["schema_version"] == "2.0"
    assert on_disk["head_sha"] == "deadbeef1234"
    assert on_disk["commit_sha"] == "deadbeef1234"
    assert on_disk["completed_at_utc"] == on_disk["completed_utc"]
    assert isinstance(on_disk["receipts"], dict)
    assert on_disk["receipts"]["commit_sha"] == "deadbeef1234"


def test_bus_finish_delegates_to_canonical_v2(tmp_path: Path) -> None:
    out = tmp_path / "DONE.json"
    payload = normalize_done_payload(
        {
            "status": "done",
            "issue": 9728,
            "pr_number": 99,
            "pr_url": "https://github.com/org/repo/pull/99",
            "commit_sha": "cafebabe5678",
            "gh_issue_updated": True,
        },
        output_path=out,
    )
    assert payload["schema_version"] == "2.0"
    assert payload["head_sha"] == "cafebabe5678"
    assert isinstance(payload["receipts"], dict)

    written_path = atomic_write_done_json(out, payload)
    assert written_path == out
    on_disk = json.loads(out.read_text(encoding="utf-8"))
    assert on_disk["schema_version"] == "2.0"
    assert on_disk["head_sha"] == "cafebabe5678"
    assert on_disk["completed_at_utc"] == on_disk["completed_utc"]

    with pytest.raises(ValueError, match="Non-finite JSON constant"):
        atomic_write_done_json(out, {**payload, "score": float("nan")})


def test_write_done_json_atomic_returns_v2_metadata(tmp_path: Path) -> None:
    out = tmp_path / "DONE.json"
    res = write_done_json_atomic(
        out,
        {
            "ticket_issue": 9728,
            "gh_issue_updated": True,
            "pr_number": 123,
            "pr_url": "https://github.com/org/repo/pull/123",
            "head_sha": "abcdef123456",
        },
    )
    assert res["written"] is True
    assert res["schema_version"] == "2.0"
    assert res["payload"]["commit_sha"] == "abcdef123456"
    assert res["payload"]["head_sha"] == "abcdef123456"


def test_register_subparser_exposes_write_done_and_drainer() -> None:
    parser = argparse.ArgumentParser(prog="bus")
    sub = parser.add_subparsers(dest="bus_cmd", required=True)
    dummy_mod = SimpleNamespace(
        _add_telemetry_cli_args=lambda p: None,
        cmd_validate=lambda a: 0,
        cmd_done=lambda a: 0,
    )
    register_subparser(sub, dummy_mod)
    assert "done" in sub.choices
    assert "write-done" in sub.choices
    assert "drain-recheck-queue" in sub.choices


def test_drain_done_audit_recheck_queue_missing_file(tmp_path: Path) -> None:
    report = drain_done_audit_recheck_queue(tmp_path / ".ops")
    assert report["ok"] is True
    assert report["total_seen"] == 0
    assert report["drained_count"] == 0
    assert report["remaining_count"] == 0


def test_drain_done_audit_recheck_queue_classifies_and_archives_atomically(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    rsi_dir = ops_dir / "rsi"
    rsi_dir.mkdir(parents=True)
    queue_path = rsi_dir / "done_audit_recheck_queue.jsonl"
    archive_path = rsi_dir / "done_audit_recheck_archive.jsonl"

    unreadable = tmp_path / "unreadable_DONE.json"
    unreadable.write_text("{bad json", encoding="utf-8")

    honest_downgraded = tmp_path / "downgraded_DONE.json"
    honest_downgraded.write_text(
        json.dumps({"verification_tier": "unit_verified", "activated_live": False}),
        encoding="utf-8",
    )

    with_receipts = tmp_path / "receipts_DONE.json"
    with_receipts.write_text(
        json.dumps(
            {
                "pr_url": "https://github.com/org/repo/pull/55",
                "commit_sha": "1234567890ab",
                "verification": {"command": "pytest -q", "exit_code": 0, "tests_failed": 0},
            }
        ),
        encoding="utf-8",
    )

    unresolved_done = tmp_path / "unresolved_DONE.json"
    unresolved_done.write_text(json.dumps({"status": "completed"}), encoding="utf-8")

    rows = [
        "not valid json at all",
        json.dumps({"file": str(tmp_path / "gone_DONE.json"), "claims_match_receipts": False}),
        json.dumps({"file": str(unreadable), "claims_match_receipts": False}),
        json.dumps({"file": str(honest_downgraded), "unit_only_claiming_live": True}),
        json.dumps({"file": str(with_receipts), "claims_match_receipts": False}),
        json.dumps({"file": str(unresolved_done), "claims_match_receipts": False, "slot": "keep-me"}),
    ]
    queue_path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    dry = drain_done_audit_recheck_queue(ops_dir, dry_run=True)
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert dry["total_seen"] == 6
    assert dry["drained_count"] == 5
    assert dry["remaining_count"] == 1
    assert not archive_path.exists()

    live = drain_done_audit_recheck_queue(ops_dir)
    assert live["ok"] is True
    assert live["dry_run"] is False
    assert live["total_seen"] == 6
    assert live["drained_count"] == 5
    assert live["remaining_count"] == 1
    assert live["counts_by_classification"] == {
        "resolved_malformed": 1,
        "resolved_missing_file": 1,
        "resolved_unreadable": 1,
        "resolved_downgraded_honest": 1,
        "resolved_receipts_present": 1,
        "unresolved": 1,
    }

    archived_entries = [
        json.loads(line)
        for line in archive_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    expected_archived = len(rows) - 1
    assert len(archived_entries) == expected_archived
    assert all("drainer_classification" in e and "drained_utc" in e for e in archived_entries)

    remaining_entries = [
        json.loads(line)
        for line in queue_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(remaining_entries) == 1
    assert remaining_entries[0]["slot"] == "keep-me"
    assert list(rsi_dir.glob("*.tmp")) == []
