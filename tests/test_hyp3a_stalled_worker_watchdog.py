"""Tests for HYP-3A (#9612) non-polling stalled-worker watchdog."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.autopilot.stalled_worker_watchdog import (
    CLASSIFICATION_HEALTHY,
    CLASSIFICATION_NUDGE_REQUIRED,
    CLASSIFICATION_READY_TO_RETIRE,
    CLASSIFICATION_STALE_ORPHAN,
    NUDGE_STATE_FILENAME,
    scan_stalled_workers,
)
from fractalpus.commands import get_command_spec


def _write_card(active_dir: Path, name: str, payload: dict[str, object]) -> Path:
    active_dir.mkdir(parents=True, exist_ok=True)
    path = active_dir / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_classifies_all_four_states(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    active_dir = ops_dir / "shifts" / "active"
    now_ts = 1_700_000_000.0

    # healthy: recent activity and valid parent
    _write_card(
        active_dir,
        "healthy.json",
        {
            "conversation_id": "cid-healthy",
            "parent_conversation_id": "cid-parent",
            "level": "l3",
            "last_heartbeat_ts": now_ts - 30.0,
        },
    )
    # ready_to_retire: valid DONE.json via injectable resolver
    _write_card(
        active_dir,
        "done_receipt.json",
        {
            "conversation_id": "cid-done-receipt",
            "parent_conversation_id": "cid-parent",
            "level": "l3",
            "last_heartbeat_ts": now_ts - 600.0,
        },
    )
    # ready_to_retire: explicit completed status
    _write_card(
        active_dir,
        "done_status.json",
        {
            "conversation_id": "cid-done-status",
            "parent_conversation_id": "cid-parent",
            "level": "l2",
            "status": "completed",
            "last_heartbeat_ts": now_ts - 600.0,
        },
    )
    # nudge_required: idle beyond stale_seconds, below orphan_seconds
    _write_card(
        active_dir,
        "nudge.json",
        {
            "conversation_id": "cid-nudge",
            "parent_conversation_id": "cid-parent",
            "level": "l3",
            "last_heartbeat_ts": now_ts - 450.0,
        },
    )
    # stale_orphan: exceeded orphan_seconds
    _write_card(
        active_dir,
        "orphan_age.json",
        {
            "conversation_id": "cid-orphan-age",
            "parent_conversation_id": "cid-parent",
            "level": "l3",
            "last_heartbeat_ts": now_ts - 2000.0,
        },
    )
    # stale_orphan: missing conversation_id
    _write_card(
        active_dir,
        "orphan_no_cid.json",
        {
            "parent_conversation_id": "cid-parent",
            "level": "l3",
            "last_heartbeat_ts": now_ts - 10.0,
        },
    )
    # stale_orphan: missing parent for non-L0 card
    _write_card(
        active_dir,
        "orphan_no_parent.json",
        {
            "conversation_id": "cid-no-parent",
            "level": "l2",
            "last_heartbeat_ts": now_ts - 10.0,
        },
    )

    def resolver(card: dict[str, object], _ops: Path, _path: Path | None) -> dict[str, object] | None:
        if card.get("conversation_id") == "cid-done-receipt":
            return {"ok": True}
        return None

    report = scan_stalled_workers(
        ops_dir,
        stale_seconds=300.0,
        orphan_seconds=1800.0,
        now_ts=now_ts,
        done_resolver=resolver,
    )

    assert report["total_lanes"] == 7
    assert isinstance(report["elapsed_ms"], float)
    assert report["counts"] == {
        CLASSIFICATION_HEALTHY: 1,
        CLASSIFICATION_READY_TO_RETIRE: 2,
        CLASSIFICATION_NUDGE_REQUIRED: 1,
        CLASSIFICATION_STALE_ORPHAN: 3,
    }
    by_file = {lane["card_file"]: lane["classification"] for lane in report["lanes"]}
    assert by_file["healthy.json"] == CLASSIFICATION_HEALTHY
    assert by_file["done_receipt.json"] == CLASSIFICATION_READY_TO_RETIRE
    assert by_file["done_status.json"] == CLASSIFICATION_READY_TO_RETIRE
    assert by_file["nudge.json"] == CLASSIFICATION_NUDGE_REQUIRED
    assert by_file["orphan_age.json"] == CLASSIFICATION_STALE_ORPHAN
    assert by_file["orphan_no_cid.json"] == CLASSIFICATION_STALE_ORPHAN
    assert by_file["orphan_no_parent.json"] == CLASSIFICATION_STALE_ORPHAN


def test_nudge_deduplication_is_idempotent(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    active_dir = ops_dir / "shifts" / "active"
    now_ts = 1_700_000_100.0

    _write_card(
        active_dir,
        "stalled.json",
        {
            "conversation_id": "cid-stalled",
            "parent_conversation_id": "cid-parent",
            "level": "l3",
            "last_heartbeat_ts": now_ts - 400.0,
        },
    )

    # dry-run does not persist state
    dry_report = scan_stalled_workers(
        ops_dir,
        stale_seconds=300.0,
        orphan_seconds=1800.0,
        nudge=True,
        dry_run=True,
        now_ts=now_ts,
    )
    assert len(dry_report["nudges"]) == 1
    assert dry_report["nudges"][0]["dry_run"] is True
    assert not (ops_dir / NUDGE_STATE_FILENAME).exists()

    # first live pass emits nudge and persists dedup state
    first = scan_stalled_workers(
        ops_dir,
        stale_seconds=300.0,
        orphan_seconds=1800.0,
        nudge=True,
        dry_run=False,
        now_ts=now_ts,
    )
    assert len(first["nudges"]) == 1
    assert first["nudges"][0]["conversation_id"] == "cid-stalled"
    assert first["nudges_skipped_dedup"] == 0
    assert (ops_dir / NUDGE_STATE_FILENAME).is_file()

    # repeated pass in same window bucket deduplicates
    second = scan_stalled_workers(
        ops_dir,
        stale_seconds=300.0,
        orphan_seconds=1800.0,
        nudge=True,
        dry_run=False,
        now_ts=now_ts + 10.0,
    )
    assert second["nudges"] == []
    assert second["nudges_skipped_dedup"] == 1

    # next window bucket emits a fresh nudge
    next_window = scan_stalled_workers(
        ops_dir,
        stale_seconds=300.0,
        orphan_seconds=1800.0,
        nudge=True,
        dry_run=False,
        now_ts=now_ts + 300.0,
    )
    assert len(next_window["nudges"]) == 1


def test_empty_or_missing_active_dir(tmp_path: Path) -> None:
    missing_ops = tmp_path / "missing_ops"
    report = scan_stalled_workers(missing_ops)
    assert report["total_lanes"] == 0
    assert report["lanes"] == []
    assert report["nudges"] == []
    assert report["counts"] == {
        CLASSIFICATION_HEALTHY: 0,
        CLASSIFICATION_READY_TO_RETIRE: 0,
        CLASSIFICATION_NUDGE_REQUIRED: 0,
        CLASSIFICATION_STALE_ORPHAN: 0,
    }


def test_cli_handler_json_output(tmp_path: Path, capsys) -> None:
    ops_dir = tmp_path / ".ops"
    active_dir = ops_dir / "shifts" / "active"
    _write_card(
        active_dir,
        "l0.json",
        {
            "conversation_id": "cid-l0",
            "level": "l0",
            "status": "completed",
        },
    )

    spec = get_command_spec("watchdog")
    assert spec is not None
    assert spec.name == "watchdog"

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    spec.register_parser(sub)
    args = parser.parse_args(
        [
            "watchdog",
            "--ops-dir",
            str(ops_dir),
            "--stale-seconds",
            "120",
            "--orphan-seconds",
            "600",
            "--nudge",
            "--dry-run",
            "--json",
        ]
    )

    rc = spec.handler(args)
    assert rc == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["total_lanes"] == 1
    assert payload["counts"][CLASSIFICATION_READY_TO_RETIRE] == 1
    assert payload["dry_run"] is True
    assert payload["nudge_enabled"] is True
