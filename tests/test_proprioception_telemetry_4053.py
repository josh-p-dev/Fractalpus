"""Regression tests for #4053 board_audit_cache schema alignment and proprioception telemetry."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from fractalpus.autopilot.proprioception.probes import collect_proprioception_snapshot
from fractalpus.autopilot.proprioception.release_stall_probe import (
    probe_main_ci_red_release_stall,
)
from fractalpus.vitals.reporting import _parse_board_audit_payload

FIXED_NOW = datetime(2026, 12, 29, 3, 30, 0, tzinfo=timezone.utc)


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _write_jsonl(path: Path, records: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")


def _signal_map(repo_root: Path) -> dict[str, object]:
    snap = collect_proprioception_snapshot(repo_root, now_utc=FIXED_NOW)
    return {s.probe: s for s in snap.signals}


def test_parse_board_audit_payload_emits_liveness_fields() -> None:
    raw = {
        "summary": {
            "total_findings": 3,
            "open_issues": 14,
            "recent_merged_prs": 5,
            "by_kind": {"stale_in_progress": 1, "mega_epic_starvation": 0},
        },
        "findings": [
            {"kind": "stale_in_progress", "number": 4053},
            {"kind": "merged_pr_unclosed_issue", "number": 4100},
        ],
    }
    parsed = _parse_board_audit_payload(raw)
    assert parsed["active_board_issues"] == 14
    assert parsed["recent_merged_prs"] == 5
    assert isinstance(parsed["last_board_update_utc"], str)
    assert parsed["last_board_update_utc"].endswith("Z")
    assert parsed["generated_at_epoch"] > 0


def test_parse_board_audit_payload_derives_from_findings_when_summary_minimal() -> None:
    raw = {
        "findings": [
            {"kind": "stale_in_progress", "number": 101},
            {"kind": "merged_pr_unclosed_issue", "number": 102},
        ]
    }
    parsed = _parse_board_audit_payload(raw)
    assert parsed["active_board_issues"] == 2
    assert parsed["recent_merged_prs"] == 1
    assert parsed["last_board_update_utc"].endswith("Z")


def test_board_truth_liveness_handles_legacy_board_audit_cache_v1(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    _write_json(ops / "shifts" / "a1.json", {"conversation_id": "a1", "tier": "L1", "status": "active"})
    _write_json(ops / "shifts" / "a2.json", {"conversation_id": "a2", "tier": "L2", "status": "active"})
    _write_json(
        ops / "board_audit_cache.json",
        {
            "schema": "board_audit_cache.v1",
            "generated_at": "2026-12-29T01:30:00+00:00",
            "generated_at_epoch": 1798507800.0,
            "stale_in_progress": 0,
            "total_findings": 12,
        },
    )

    smap = _signal_map(tmp_path)
    sig = smap["board_truth_liveness"]
    assert sig.metrics["active_agents"] == 2
    assert sig.metrics["active_board_issues"] == 12
    assert sig.metrics["hours_since_last_board_update"] == 2.0
    assert sig.metrics["blind_board"] is False
    assert sig.severity_hint == "info"


def test_board_truth_liveness_handles_epoch_only_fallback(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    epoch_one_hour_ago = FIXED_NOW.timestamp() - 3600.0
    _write_json(
        ops / "board_audit_cache.json",
        {
            "schema": "board_audit_cache.v1",
            "generated_at_epoch": epoch_one_hour_ago,
            "active_board_issues": 4,
            "recent_merged_prs": 2,
        },
    )
    smap = _signal_map(tmp_path)
    sig = smap["board_truth_liveness"]
    assert sig.metrics["hours_since_last_board_update"] == 1.0
    assert sig.metrics["active_board_issues"] == 4
    assert sig.metrics["recent_merged_prs"] == 2


def test_tool_amnesia_reads_live_autopilot_daemon_json(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    _write_json(
        ops / "autopilot_daemon.json",
        {
            "status": "degraded",
            "duration_ms": 412.5,
            "last_tick_utc": "2026-12-29T03:29:00Z",
            "subsystems": {
                "proprioception": {
                    "duration_ms": 38.2,
                    "ran_utc": "2026-12-29T03:29:00Z",
                }
            },
        },
    )
    snap = collect_proprioception_snapshot(tmp_path, now_utc=FIXED_NOW)
    smap = {s.probe: s for s in snap.signals}

    friction = smap["tool_amnesia_friction"]
    assert friction.metrics["autopilot_current_status"] == "degraded"
    assert friction.metrics["autopilot_consecutive_degraded_ticks"] >= 1

    latency = smap["continuous_latency_telemetry"]
    assert latency.metrics["autopilot_count"] == 2
    assert latency.metrics["autopilot_p95_ms"] > 0
    assert len(snap.latencies) == 1
    assert snap.latencies[0].operation == "autopilot"


def test_latency_telemetry_discovers_rsi_events_jsonl(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    _write_jsonl(
        ops / "rsi" / "events.jsonl",
        [
            {
                "operation": "bus launch",
                "duration_ms": 150.0,
                "timestamp_utc": "2026-12-29T03:20:00Z",
            },
            {
                "operation": "doctor",
                "elapsed_ms": 85.0,
                "timestamp_utc": "2026-12-29T03:25:00Z",
            },
        ],
    )
    snap = collect_proprioception_snapshot(tmp_path, now_utc=FIXED_NOW)
    ops_seen = {lat.operation for lat in snap.latencies}
    assert "bus launch" in ops_seen
    assert "doctor" in ops_seen


def test_release_stall_probe_reads_top_level_ci_conclusion_fallback(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    _write_json(
        ops / "release_train_subsystem_state.json",
        {
            "ci_conclusion": "success",
            "head_sha": "abc123def456",
            "next_version": "5.4.5",
            "oldest_user_facing_age_minutes": 12.0,
            "ci_status": {"status": "skipped", "conclusion": None},
        },
    )
    sig = probe_main_ci_red_release_stall(ops, dedup_set=set())
    assert sig.metrics["ci_conclusion"] == "success"
    assert sig.metrics["head_sha"] == "abc123def456"
    assert sig.metrics["alert_fired"] is False
