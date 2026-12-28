"""Behavioral tests for System-0 autopilot proprioception probes and models."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from fractalpus.autopilot.proprioception import (
    CriticVerdict,
    HumanCorrectionCandidate,
    LatencyStats,
    ProbeSignal,
    ProprioceptionSnapshot,
    ReflexActionReceipt,
    collect_proprioception_snapshot,
)

FIXED_NOW = datetime(2026, 12, 28, 19, 0, 0, tzinfo=timezone.utc)


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _write_jsonl(path: Path, records: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(r) for r in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _signal_map(snapshot: ProprioceptionSnapshot) -> dict[str, ProbeSignal]:
    return {s.probe: s for s in snapshot.signals}


def _populate_realistic_ops(repo_root: Path) -> None:
    ops = repo_root / ".ops"

    # Active L1 shift with zero children and elapsed=6.0m (role inversion / ceremony thrash).
    _write_json(
        ops / "shifts" / "l1-thrash.json",
        {
            "conversation_id": "l1-thrash-001",
            "tier": "L1",
            "status": "active",
            "started_at": "2026-12-28T18:54:00Z",
            "children_spawned": 0,
            "plan_council_calls": 2,
        },
    )
    # Active L2 shift with healthy child.
    _write_json(
        ops / "shifts" / "l2-healthy.json",
        {
            "conversation_id": "l2-healthy-002",
            "tier": "L2",
            "parent_tier": "L1",
            "status": "active",
            "started_at": "2026-12-28T18:55:00Z",
            "children": ["l3-worker-1"],
        },
    )
    # Two active chief_of_staff shards (outnumbering the 1 active domain L1).
    _write_json(
        ops / "shifts" / "cos-1.json",
        {
            "conversation_id": "cos-001",
            "role": "chief_of_staff",
            "status": "active",
        },
    )
    _write_json(
        ops / "shifts" / "cos-2.json",
        {
            "conversation_id": "cos-002",
            "role": "chief_of_staff",
            "status": "active",
        },
    )
    # Active L0-direct sniper.
    _write_json(
        ops / "shifts" / "sniper-1.json",
        {
            "conversation_id": "sniper-001",
            "role": "sniper",
            "parent_tier": "L0",
            "status": "active",
        },
    )
    # Completed unarchived shift (bus tidy candidate).
    _write_json(
        ops / "shifts" / "old-done.json",
        {
            "conversation_id": "old-done-001",
            "tier": "L2",
            "status": "completed",
            "archived": False,
        },
    )

    # Board audit cache: 0 active issues while multiple agents are active.
    _write_json(
        ops / "board_audit_cache.json",
        {
            "active_board_issues": 0,
            "recent_merged_prs": 3,
            "last_board_update_utc": "2026-12-28T14:00:00Z",
        },
    )

    # Autopilot status + history with 3 consecutive degraded ticks.
    _write_json(
        ops / "autopilot_status.json",
        {"status": "degraded"},
    )
    _write_jsonl(
        ops / "autopilot_history.jsonl",
        [
            {"status": "ok", "timestamp_utc": "2026-12-28T18:40:00Z"},
            {"status": "degraded", "timestamp_utc": "2026-12-28T18:45:00Z"},
            {"status": "degraded", "timestamp_utc": "2026-12-28T18:50:00Z"},
            {"status": "degraded", "timestamp_utc": "2026-12-28T18:55:00Z"},
        ],
    )

    # Telemetry records covering ceremony thrash, --no-gh-issue, friction, and latency.
    _write_jsonl(
        ops / "bus_telemetry.jsonl",
        [
            {
                "conversation_id": "l1-thrash-001",
                "command": "fractalpus plan-council --check",
                "timestamp_utc": "2026-12-28T18:56:00Z",
            },
            {
                "conversation_id": "l1-thrash-001",
                "command": "fractalpus plan-council --status",
                "timestamp_utc": "2026-12-28T18:57:00Z",
            },
            {
                "command": "fractalpus bus launch --no-gh-issue",
                "duration_ms": 100.0,
                "timestamp_utc": "2026-12-28T18:50:00Z",
            },
            {
                "command": "fractalpus bus launch",
                "duration_ms": 200.0,
                "timestamp_utc": "2026-12-28T18:51:00Z",
            },
            {
                "command": "fractalpus bus retire",
                "duration_ms": 300.0,
                "timestamp_utc": "2026-12-28T18:52:00Z",
            },
            {
                "command": "fractalpus doctor --help",
                "duration_ms": 50.0,
                "timestamp_utc": "2026-12-28T18:53:00Z",
            },
            {
                "command": "fractalpus autopilot tick",
                "duration_ms": 400.0,
                "timestamp_utc": "2026-12-28T18:54:00Z",
            },
            {
                "event": "hook_denied",
                "message": "hook denied direct edit on protected path",
                "timestamp_utc": "2026-12-28T18:55:00Z",
            },
        ],
    )

    # Human message candidates with secrets and absolute paths that must be scrubbed.
    _write_jsonl(
        ops / "comms" / "human_messages.jsonl",
        [
            {
                "conversation_id": "l1-thrash-001",
                "role": "founder",
                "timestamp_utc": "2026-12-28T18:58:00Z",
                "turn_index": 4,
                "text": (
                    f"Check {'sk'}-{'proj1234567890abcdef'} and api_key=SUPERSECRETVALUE99 "
                    f"in C:\\{'Users'}\\alice\\secrets\\env.txt and /{'Users'}/alice/.env please."
                ),
            },
            {
                "conversation_id": "l1-thrash-001",
                "role": "assistant",
                "timestamp_utc": "2026-12-28T18:58:30Z",
                "text": "Assistant message should be ignored.",
            },
        ],
    )

    # RSI events: 2 matching active shift, 1 for an unrelated inactive shift.
    _write_jsonl(
        ops / "rsi" / "events.jsonl",
        [
            {
                "event_type": "HUMAN_INTERVENTION_ESCAPED_DETECTION",
                "shift_id": "l1-thrash-001",
            },
            {
                "event_type": "HUMAN_INTERVENTION_ESCAPED_DETECTION",
                "shift_id": "l2-healthy-002",
            },
            {
                "event_type": "HUMAN_INTERVENTION_ESCAPED_DETECTION",
                "shift_id": "archived-old-999",
            },
            {
                "event_type": "OTHER_EVENT",
                "shift_id": "l1-thrash-001",
            },
        ],
    )


def test_empty_repo_resilience(tmp_path: Path) -> None:
    snap = collect_proprioception_snapshot(tmp_path, now_utc=FIXED_NOW)
    assert isinstance(snap, ProprioceptionSnapshot)
    assert snap.repo_root == str(tmp_path)
    assert snap.timestamp_utc == "2026-12-28T19:00:00Z"
    assert len(snap.signals) == 8
    assert snap.latencies == []
    assert snap.human_correction_candidates == []
    assert snap.founder_interventions_per_shift == 0
    assert snap.raw_counts["shift_cards"] == 0
    assert snap.raw_counts["telemetry_records"] == 0


def test_all_six_probes_with_realistic_ops(tmp_path: Path) -> None:
    _populate_realistic_ops(tmp_path)
    snap = collect_proprioception_snapshot(tmp_path, now_utc=FIXED_NOW)
    smap = _signal_map(snap)

    expected_probes = {
        "role_inversion_ceremony_thrash",
        "org_shape_sidebar_hygiene",
        "board_truth_liveness",
        "tool_amnesia_friction",
        "continuous_latency_telemetry",
        "human_correction_escaped_detection",
        "proprioception_ci_latency_gate",
        "main_ci_red_release_stall",
    }
    assert set(smap.keys()) == expected_probes

    # 1. role_inversion_ceremony_thrash
    role_sig = smap["role_inversion_ceremony_thrash"]
    assert role_sig.severity_hint in ("warn", "high")
    assert "l1-thrash-001" in role_sig.affected_cids
    assert role_sig.metrics["flagged_shifts"] == 1
    assert role_sig.metrics["plan_council_calls"] >= 4
    assert any("elapsed=6.0m" in ev and "children_spawned=0" in ev for ev in role_sig.evidence)

    # 2. org_shape_sidebar_hygiene
    org_sig = smap["org_shape_sidebar_hygiene"]
    assert org_sig.severity_hint == "warn"
    assert org_sig.metrics["active_chief_of_staff"] == 2
    assert org_sig.metrics["active_domain_l1"] == 1
    assert org_sig.metrics["l0_direct_snipers"] == 1
    assert org_sig.metrics["l1_delegations"] == 1
    assert org_sig.metrics["unarchived_completed_count"] == 1
    assert "old-done-001" in org_sig.affected_cids

    # 3. board_truth_liveness
    board_sig = smap["board_truth_liveness"]
    assert board_sig.severity_hint == "warn"
    assert board_sig.metrics["blind_board"] is True
    assert board_sig.metrics["active_board_issues"] == 0
    assert board_sig.metrics["no_gh_issue_count"] == 1
    assert board_sig.metrics["hours_since_last_board_update"] == 5.0
    assert board_sig.metrics["recent_merged_prs"] == 3

    # 4. tool_amnesia_friction
    friction_sig = smap["tool_amnesia_friction"]
    assert friction_sig.severity_hint == "high"
    assert friction_sig.metrics["autopilot_consecutive_degraded_ticks"] == 3
    assert friction_sig.metrics["help_calls"] == 1
    assert friction_sig.metrics["hook_denials"] == 1

    # 5. continuous_latency_telemetry
    lat_sig = smap["continuous_latency_telemetry"]
    assert lat_sig.metrics["bus_launch_count"] == 2
    assert len(snap.latencies) == 4
    assert {stat.operation for stat in snap.latencies} == {
        "bus launch",
        "bus retire",
        "autopilot",
        "doctor",
    }

    # 6. human_correction_escaped_detection
    human_sig = smap["human_correction_escaped_detection"]
    assert human_sig.severity_hint == "warn"
    assert human_sig.metrics["founder_interventions_per_shift"] == 2
    assert human_sig.metrics["candidates_extracted"] == 1
    assert snap.founder_interventions_per_shift == 2


def test_latency_percentile_math_accuracy(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    # 10 evenly spaced samples: 10, 20, ..., 100 ms.
    records = [
        {
            "command": "fractalpus bus launch",
            "duration_ms": float(i * 10),
            "timestamp_utc": f"2026-12-28T18:{i:02d}:00Z",
        }
        for i in range(1, 11)
    ]
    _write_jsonl(ops / "bus_telemetry.jsonl", records)

    snap = collect_proprioception_snapshot(tmp_path, now_utc=FIXED_NOW)
    assert len(snap.latencies) == 1
    stats = snap.latencies[0]
    assert stats.operation == "bus launch"
    assert stats.count == 10
    # Linear interpolation on [10..100]: p50 -> index 4.5 = 55.0, p95 -> index 8.55 = 95.5.
    assert stats.p50_ms == 55.0
    assert stats.p95_ms == 95.5
    assert stats.max_ms == 100.0
    assert stats.sample_window_sec == 540


def test_founder_interventions_kpi_counting(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    _write_json(
        ops / "shifts" / "s1.json",
        {"conversation_id": "shift-active-1", "tier": "L1", "status": "active"},
    )
    _write_jsonl(
        ops / "rsi" / "events.jsonl",
        [
            {"event_type": "HUMAN_INTERVENTION_ESCAPED_DETECTION", "shift_id": "shift-active-1"},
            {"type": "HUMAN_INTERVENTION_ESCAPED_DETECTION", "conversation_id": "shift-active-1"},
            {"event": "HUMAN_INTERVENTION_ESCAPED_DETECTION"},  # unscoped -> counted
            {"event_type": "HUMAN_INTERVENTION_ESCAPED_DETECTION", "shift_id": "shift-other-9"},
            {"event_type": "UNRELATED_EVENT", "shift_id": "shift-active-1"},
        ],
    )
    snap = collect_proprioception_snapshot(tmp_path, now_utc=FIXED_NOW)
    assert snap.founder_interventions_per_shift == 3


def test_human_candidate_privacy_sanitization(tmp_path: Path) -> None:
    _populate_realistic_ops(tmp_path)
    snap = collect_proprioception_snapshot(tmp_path, now_utc=FIXED_NOW)
    assert len(snap.human_correction_candidates) == 1
    excerpt = snap.human_correction_candidates[0].excerpt_sanitized

    assert f"{'sk'}-{'proj1234567890abcdef'}" not in excerpt
    assert "SUPERSECRETVALUE99" not in excerpt
    assert f"C:\\{'Users'}\\alice" not in excerpt
    assert f"/{'Users'}/alice/.env" not in excerpt
    assert "[REDACTED_SECRET]" in excerpt
    assert "[REDACTED]" in excerpt
    assert "[REDACTED_PATH]" in excerpt


def test_snapshot_under_50ms_budget(tmp_path: Path) -> None:
    _populate_realistic_ops(tmp_path)
    t0 = time.perf_counter()
    snap = collect_proprioception_snapshot(tmp_path, now_utc=FIXED_NOW)
    wall_ms = (time.perf_counter() - t0) * 1000.0
    assert snap.elapsed_ms < 50.0
    assert wall_ms < 50.0


def test_models_to_dict_json_round_trip() -> None:
    sig = ProbeSignal(
        probe="board_truth_liveness",
        severity_hint="warn",
        summary="blind board",
        metrics={"active_agents": 3},
        evidence=["active_board_issues=0"],
        affected_cids=["cid-1"],
    )
    lat = LatencyStats(
        operation="bus launch",
        count=5,
        p50_ms=120.5,
        p95_ms=240.0,
        max_ms=260.2,
        sample_window_sec=60.0,
    )
    cand = HumanCorrectionCandidate(
        conversation_id="cid-1",
        role="founder",
        timestamp_utc="2026-12-28T18:58:00Z",
        excerpt_sanitized="Please check [REDACTED_PATH]",
        turn_index=2,
    )
    snap = ProprioceptionSnapshot(
        timestamp_utc="2026-12-28T19:00:00Z",
        repo_root="/repo",
        elapsed_ms=4.2,
        signals=[sig],
        latencies=[lat],
        human_correction_candidates=[cand],
        founder_interventions_per_shift=1,
        raw_counts={"shift_cards": 2},
    )
    verdict = CriticVerdict(
        classification="blind_board",
        confidence=0.92,
        root_cause="active shifts without board issues",
        corrective_action="sync board",
        escaped_detections=["cid-1"],
        model_receipts=[{"model": "jev-1.16.0", "ok": True}],
        degraded_reason=None,
    )
    receipt = ReflexActionReceipt(
        action="emit_alert",
        target="board_truth_liveness",
        status="ok",
        detail="logged warning",
        timestamp_utc="2026-12-28T19:00:01Z",
    )

    for model in (sig, lat, cand, snap, verdict, receipt):
        dumped = model.to_dict()
        encoded = json.dumps(dumped)
        decoded = json.loads(encoded)
        assert decoded == dumped


def test_external_shifts_dir_discovery_and_dedup(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    ops = repo / ".ops"
    ext_ops = tmp_path / "ext_ops"

    # Local shift card (completed / older)
    _write_json(
        ops / "shifts" / "dup.json",
        {"conversation_id": "dup-cid-1", "tier": "L1", "status": "completed"},
    )
    # External shift card with same cid (active -> wins dedup)
    _write_json(
        ext_ops / "shifts" / "dup.json",
        {"conversation_id": "dup-cid-1", "tier": "L1", "status": "active"},
    )
    # External-only shift card
    _write_json(
        ext_ops / "shifts" / "ext-only.json",
        {"conversation_id": "ext-cid-2", "tier": "L2", "status": "active"},
    )

    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ext_ops))
    monkeypatch.delenv("FRACTALPUS_SHIFTS_DIR", raising=False)

    snap = collect_proprioception_snapshot(repo, now_utc=FIXED_NOW)
    assert snap.raw_counts["shift_cards"] == 2
    assert snap.raw_counts["active_shifts"] == 2


def test_ci_latency_gate_probe_healthy_and_bloated(tmp_path: Path) -> None:
    # 1. Healthy: 1 PR workflow with 2 jobs and 35s median duration.
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "pr-gate.yml").write_text(
        "name: PR Gate\n"
        "on:\n"
        "  pull_request:\n"
        "jobs:\n"
        "  lint:\n"
        "    runs-on: ubuntu-latest\n"
        "  test:\n"
        "    runs-on: ubuntu-latest\n",
        encoding="utf-8",
    )
    _write_json(
        tmp_path / ".ops" / "ci_latency_cache.json",
        {"checks": [{"name": "lint", "duration_s": 20.0}, {"name": "test", "duration_s": 50.0}]},
    )
    snap_ok = collect_proprioception_snapshot(tmp_path, now_utc=FIXED_NOW)
    sig_ok = _signal_map(snap_ok)["proprioception_ci_latency_gate"]
    assert sig_ok.severity_hint == "info"
    assert sig_ok.metrics["pr_job_count"] == 2
    assert sig_ok.metrics["median_pr_gate_s"] == 35.0
    assert sig_ok.metrics["breaches"] == []

    # 2. Bloated: add a 3rd PR job + slow median >60s -> high alert.
    (wf_dir / "extra.yml").write_text(
        "name: Extra\n"
        "on: [push, pull_request]\n"
        "jobs:\n"
        "  slow:\n"
        "    runs-on: ubuntu-latest\n",
        encoding="utf-8",
    )
    _write_json(
        tmp_path / ".ops" / "ci_latency_cache.json",
        {"durations_s": [80.0, 95.0, 120.0]},
    )
    snap_bad = collect_proprioception_snapshot(tmp_path, now_utc=FIXED_NOW)
    sig_bad = _signal_map(snap_bad)["proprioception_ci_latency_gate"]
    assert sig_bad.severity_hint == "high"
    assert sig_bad.metrics["pr_job_count"] == 3
    assert sig_bad.metrics["median_pr_gate_s"] == 95.0
    assert len(sig_bad.metrics["breaches"]) == 2
