"""Behavioral tests for CB-2 (#8307): bounded crystallizer notices, monotonic cursors, and honest verified ledger."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.autopilot.subsystems import smartscript_crystallizer as sc
from fractalpus.smartscripts.ledger_bridge import (
    record_execution_outcome,
    summarize_capability_ledger,
    sync_receipts_to_ledger,
)

_NOTICE_BYTE_LIMIT = 256 * 1024


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def _append_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def _build_bloated_notices(count: int = 1200) -> dict[str, Any]:
    notices: list[dict[str, Any]] = []
    # Add older notices that should be evicted FIFO, plus a duplicate of an early key
    # that appears again near the end so we can verify newest-occurrence dedup.
    for i in range(count):
        notices.append(
            {
                "notice_id": f"notice-{i:05d}",
                "kind": "staged_smartscript",
                "skill_id": f"skill-{i % 400:04d}",
                "slug": f"slug-{i:05d}",
                "sha256": f"{i:064x}",
                "message": "x" * 240,
                "ts": f"2027-01-01T00:{(i // 60) % 60:02d}:{i % 60:02d}Z",
            }
        )
    # Duplicate the very first notice_id at the tail with a newer timestamp/message.
    notices.append(
        {
            "notice_id": "notice-00000",
            "kind": "staged_smartscript",
            "skill_id": "skill-dup-latest",
            "slug": "slug-dup-latest",
            "sha256": "a" * 64,
            "message": "latest-dup",
            "ts": "2027-01-01T23:59:59Z",
        }
    )
    return {
        "schema_version": sc.PENDING_NOTICES_SCHEMA_VERSION,
        "notices": notices,
        "acked_ids": [f"acked-{i:04d}" for i in range(600)],
    }


def _cursor_offsets(cursor_path: Path) -> dict[str, int]:
    data = json.loads(cursor_path.read_text(encoding="utf-8"))
    files = data.get("files") if isinstance(data, dict) else None
    if isinstance(files, dict):
        out: dict[str, int] = {}
        for key, meta in files.items():
            if isinstance(meta, dict) and isinstance(meta.get("offset"), int):
                out[key] = meta["offset"]
        return out
    return {}


def test_crystallizer_advances_cursor_and_bounds_notices_under_256kb(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    ops = repo / ".ops"
    sm_dir = ops / "smartscripts"
    ops.mkdir(parents=True, exist_ok=True)
    sm_dir.mkdir(parents=True, exist_ok=True)

    # Even with federation_opt_in = True, P0 lock (#5945) must keep it False.
    _write_json(
        ops / "fractalpus.json",
        {"smartscripts": {"auto_activate": False, "federation_opt_in": True}},
    )
    assert sc.is_federation_opt_in_enabled(repo) is False

    wal_path = ops / "trajectory_wal.jsonl"
    jit_path = ops / "jit_candidates.jsonl"
    notices_path = sm_dir / "pending_pre_invocation_notices.json"
    cursor_path = sm_dir / "crystallizer_cursor.json"

    _write_jsonl(
        wal_path,
        [
            {
                "event_type": "tool_call",
                "session_id": "s1",
                "command": "git status --short",
                "exit_code": 0,
                "ts": "2027-01-01T00:00:01Z",
            },
            {
                "event_type": "tool_call",
                "session_id": "s2",
                "command": "git status --short",
                "exit_code": 0,
                "ts": "2027-01-01T00:00:02Z",
            },
        ],
    )
    _write_jsonl(
        jit_path,
        [
            {
                "session_id": "s1",
                "command": "git status --short",
                "exit_code": 0,
                "count": 2,
            }
        ],
    )

    bloated = _build_bloated_notices(count=1200)
    _write_json(notices_path, bloated)
    assert notices_path.stat().st_size > _NOTICE_BYTE_LIMIT

    # Tick 1: compacts bloated notices and advances cursor offsets > 0.
    tick1 = sc.run_smartscript_crystallizer_tick(repo, {"dry_run": False})
    assert tick1.get("new_bytes_read", 0) > 0
    assert notices_path.is_file()
    assert notices_path.stat().st_size < _NOTICE_BYTE_LIMIT

    compacted = json.loads(notices_path.read_text(encoding="utf-8"))
    assert isinstance(compacted, dict)
    assert compacted.get("schema_version") == sc.PENDING_NOTICES_SCHEMA_VERSION
    kept_notices = compacted.get("notices")
    assert isinstance(kept_notices, list)
    kept_ids = [n.get("notice_id") for n in kept_notices if isinstance(n, dict)]
    # Dedup collapses duplicate notice-00000 to the newest occurrence.
    assert kept_ids.count("notice-00000") == 1
    dup_entries = [
        n for n in kept_notices if isinstance(n, dict) and n.get("notice_id") == "notice-00000"
    ]
    assert dup_entries[0]["message"] == "latest-dup"
    # FIFO eviction drops oldest unique notices.
    assert "notice-00001" not in kept_ids

    assert cursor_path.is_file()
    offsets_1 = _cursor_offsets(cursor_path)
    assert offsets_1
    assert all(val > 0 for val in offsets_1.values())

    # Tick 2: no new bytes -> monotonic cursor, zero new bytes read, still < 256 KB.
    tick2 = sc.run_smartscript_crystallizer_tick(repo, {"dry_run": False})
    assert tick2.get("new_bytes_read", 0) == 0
    offsets_2 = _cursor_offsets(cursor_path)
    for key, val1 in offsets_1.items():
        assert offsets_2.get(key, 0) >= val1
    assert notices_path.stat().st_size < _NOTICE_BYTE_LIMIT

    # Tick 3: append new WAL + JIT entries -> strictly increased cursor offsets.
    _append_jsonl(
        wal_path,
        [
            {
                "event_type": "tool_call",
                "session_id": "s3",
                "command": "git diff --stat",
                "exit_code": 0,
                "ts": "2027-01-01T00:01:00Z",
            }
        ],
    )
    _append_jsonl(
        jit_path,
        [
            {
                "session_id": "s3",
                "command": "git diff --stat",
                "exit_code": 0,
                "count": 1,
            }
        ],
    )
    tick3 = sc.run_smartscript_crystallizer_tick(repo, {"dry_run": False})
    assert tick3.get("new_bytes_read", 0) > 0
    offsets_3 = _cursor_offsets(cursor_path)
    assert any(offsets_3.get(key, 0) > offsets_2.get(key, 0) for key in offsets_3)

    # Direct append and drain against an oversized > 256 KB file both stay < 256 KB.
    _write_json(notices_path, _build_bloated_notices(count=1200))
    assert notices_path.stat().st_size > _NOTICE_BYTE_LIMIT
    sc.append_pending_pre_invocation_notice(
        repo,
        {
            "notice_id": "notice-append-fresh",
            "kind": "staged_smartscript",
            "skill_id": "skill-fresh",
            "slug": "slug-fresh",
            "sha256": "f" * 64,
            "message": "fresh-append",
        },
    )
    assert notices_path.stat().st_size < _NOTICE_BYTE_LIMIT
    json.loads(notices_path.read_text(encoding="utf-8"))

    _write_json(notices_path, _build_bloated_notices(count=1200))
    assert notices_path.stat().st_size > _NOTICE_BYTE_LIMIT
    drained = sc.drain_pending_pre_invocation_notices(repo)
    assert isinstance(drained, list)
    assert len(drained) > 0
    assert notices_path.stat().st_size < _NOTICE_BYTE_LIMIT
    json.loads(notices_path.read_text(encoding="utf-8"))

    assert sc.is_federation_opt_in_enabled(repo) is False


def test_ledger_bridge_records_effective_and_verified_honestly(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"
    receipts = tmp_path / ".ops" / "smartscripts" / "exec_receipts.jsonl"
    skill_id = "skill_cb2_live"

    # 1. Real verified live execution receipt.
    live_verified_receipt = {
        "receipt_id": "rcpt-live-verified-1",
        "execution_id": "exec-live-verified-1",
        "skill_id": skill_id,
        "execution_mode": "live",
        "provenance": "live",
        "success": True,
        "post_condition_passed": True,
        "step_outputs": [{"step": "s1", "exit_code": 0, "skipped": False}],
    }
    res = record_execution_outcome(tmp_path, live_verified_receipt, ledger_path=ledger)
    emitted = res.get("emitted_states") or []
    assert "effective" in emitted
    assert "verified" in emitted

    summary = summarize_capability_ledger(
        tmp_path,
        smartscripts=[],
        ledger_path=ledger,
        receipts_path=receipts,
    )
    assert summary["counts"]["effective"] == 1
    assert summary["counts"]["verified"] == 1
    assert summary["per_skill"][skill_id]["verified"] == 1

    # 2. Failed live, dry_run, and synthetic receipts MUST NOT inflate effective/verified.
    non_qualifying = [
        {
            "receipt_id": "rcpt-live-failed-1",
            "execution_id": "exec-live-failed-1",
            "skill_id": skill_id,
            "execution_mode": "live",
            "provenance": "live",
            "success": False,
            "verified": True,
        },
        {
            "receipt_id": "rcpt-dry-run-1",
            "execution_id": "exec-dry-run-1",
            "skill_id": skill_id,
            "execution_mode": "dry_run",
            "provenance": "live",
            "success": True,
            "verified": True,
        },
        {
            "receipt_id": "rcpt-synthetic-1",
            "execution_id": "exec-synthetic-1",
            "skill_id": skill_id,
            "execution_mode": "live",
            "provenance": "synthetic",
            "success": True,
            "verified": True,
        },
    ]
    for rec in non_qualifying:
        record_execution_outcome(tmp_path, rec, ledger_path=ledger)

    summary_after_noise = summarize_capability_ledger(
        tmp_path,
        smartscripts=[],
        ledger_path=ledger,
        receipts_path=receipts,
    )
    assert summary_after_noise["counts"]["effective"] == 1
    assert summary_after_noise["counts"]["verified"] == 1

    # 3. Live success=True with explicit post_condition_passed=False MUST NOT increment verified.
    unverified_live = {
        "receipt_id": "rcpt-live-unverified-1",
        "execution_id": "exec-live-unverified-1",
        "skill_id": skill_id,
        "execution_mode": "live",
        "provenance": "live",
        "success": True,
        "post_condition_passed": False,
    }
    record_execution_outcome(tmp_path, unverified_live, ledger_path=ledger)
    summary_after_unverified = summarize_capability_ledger(
        tmp_path,
        smartscripts=[],
        ledger_path=ledger,
        receipts_path=receipts,
    )
    assert summary_after_unverified["counts"]["verified"] == 1

    # 4. sync_receipts_to_ledger idempotency: syncing twice does not double-count.
    _write_jsonl(
        receipts,
        [live_verified_receipt, *non_qualifying, unverified_live],
    )
    sync_receipts_to_ledger(tmp_path, ledger_path=ledger, receipts_path=receipts)
    sync_receipts_to_ledger(tmp_path, ledger_path=ledger, receipts_path=receipts)
    summary_after_sync = summarize_capability_ledger(
        tmp_path,
        smartscripts=[],
        ledger_path=ledger,
        receipts_path=receipts,
    )
    assert summary_after_sync["counts"]["effective"] == 2
    assert summary_after_sync["counts"]["verified"] == 1

    # 5. #5945 P0 lock stays False.
    assert sc.is_federation_opt_in_enabled(tmp_path) is False
