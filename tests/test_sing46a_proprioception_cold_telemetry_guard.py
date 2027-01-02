"""Behavioral & falsification tests for SING-46A (#10091) cold-telemetry alarm guard."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.proprioception.reflexes import apply_reflexes


def _read_events(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


@pytest.mark.parametrize("health_state", ["critical_org_failure", "drift_warning"])
def test_cold_snapshot_downgrades_to_observability_cold_without_paging_l0(
    tmp_path: Path,
    health_state: str,
) -> None:
    ops_dir = tmp_path / ".ops"
    state_path = ops_dir / "proprioception_state.json"
    rsi_path = ops_dir / "rsi" / "events.jsonl"
    sent: list[tuple[str, str]] = []

    snapshot = {
        "shift_id": "current",
        "raw_counts": {
            "telemetry_records": 0,
            "active_shifts": 0,
            "shift_cards": 0,
            "latency_operations": 0,
        },
        "signals": [
            {
                "probe": "main_ci_red_release_stall",
                "severity_hint": "info",
                "summary": "No release stall",
                "metrics": {"alert_fired": False, "ci_conclusion": "unknown"},
            }
        ],
    }
    verdict = {
        "health_state": health_state,
        "diagnosis": "telemetry_records=0, active_shifts=0",
        "corrective_action": "Populate telemetry ingestion.",
        "escaped_detections": [],
    }

    outcome = apply_reflexes(
        snapshot,
        verdict,
        ops_dir=ops_dir,
        state_path=state_path,
        rsi_events_path=rsi_path,
        cooldown_s=900.0,
        transport_fn=lambda cid, msg: sent.append((cid, msg)) or {"ok": True},
        l0_cid="cid-l0-live",
        now_ts=1000.0,
    )

    assert sent == []
    assert outcome.alarms_sent == []
    assert outcome.nudges_sent == []
    assert outcome.rsi_events_written == 1
    assert any(a["action"] == "observability_cold" for a in outcome.actions_taken)
    cold_action = next(a for a in outcome.actions_taken if a["action"] == "observability_cold")
    assert cold_action["health_state"] == "observability_cold"
    assert cold_action["original_health_state"] == health_state
    assert cold_action["paged_l0"] is False

    events = _read_events(rsi_path)
    assert len(events) == 1
    assert events[0]["event_type"] == "PROPRIOCEPTION_OBSERVABILITY_COLD"
    assert events[0]["health_state"] == "observability_cold"
    assert events[0]["original_health_state"] == health_state
    assert events[0]["paged_l0"] is False


def test_cold_flat_snapshot_keys_also_downgrade(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    sent: list[tuple[str, str]] = []

    outcome = apply_reflexes(
        {"shift_id": "s-flat", "telemetry_records": 0, "active_shifts": 0},
        {"health_state": "critical_org_failure", "diagnosis": "cold start"},
        ops_dir=ops_dir,
        transport_fn=lambda cid, msg: sent.append((cid, msg)) or {"ok": True},
        l0_cid="cid-l0-live",
        now_ts=1000.0,
    )

    assert sent == []
    assert outcome.alarms_sent == []
    assert outcome.actions_taken[0]["action"] == "observability_cold"


@pytest.mark.parametrize(
    ("raw_counts", "signals"),
    [
        ({"telemetry_records": 5, "active_shifts": 0}, []),
        ({"telemetry_records": 0, "active_shifts": 2}, []),
        (
            {"telemetry_records": 0, "active_shifts": 0},
            [
                {
                    "probe": "main_ci_red_release_stall",
                    "severity_hint": "critical",
                    "summary": "main CI red blocking release",
                    "metrics": {
                        "alert_fired": True,
                        "ci_conclusion": "failure",
                        "head_sha": "deadbeef",
                    },
                }
            ],
        ),
        (
            {"telemetry_records": 0, "active_shifts": 0},
            [
                {
                    "probe": "main_ci_red_release_stall",
                    "severity_hint": "high",
                    "summary": "main CI failure detected",
                    "metrics": {"ci_conclusion": "failure"},
                }
            ],
        ),
    ],
)
def test_populated_or_concrete_receipt_still_pages_l0_immediately(
    tmp_path: Path,
    raw_counts: dict[str, int],
    signals: list[dict[str, Any]],
) -> None:
    ops_dir = tmp_path / ".ops"
    rsi_path = ops_dir / "rsi" / "events.jsonl"
    sent: list[tuple[str, str]] = []

    outcome = apply_reflexes(
        {"shift_id": "current", "raw_counts": raw_counts, "signals": signals},
        {
            "health_state": "critical_org_failure",
            "diagnosis": "Real failure requiring L0 triage.",
            "corrective_action": "Unblock release train.",
        },
        ops_dir=ops_dir,
        rsi_events_path=rsi_path,
        cooldown_s=900.0,
        transport_fn=lambda cid, msg: sent.append((cid, msg)) or {"ok": True},
        l0_cid="cid-l0-live",
        now_ts=2000.0,
    )

    assert len(sent) == 1
    assert sent[0][0] == "cid-l0-live"
    assert "[ORG_PROPRIOCEPTION_ALARM]" in sent[0][1]
    assert len(outcome.alarms_sent) == 1

    events = _read_events(rsi_path)
    assert len(events) == 1
    assert events[0]["event_type"] == "PROPRIOCEPTION_DRIFT_ALARM"
    assert events[0]["health_state"] == "critical_org_failure"


def test_observability_cold_deduplicates_within_cooldown_and_rearms_after(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    state_path = ops_dir / "proprioception_state.json"
    rsi_path = ops_dir / "rsi" / "events.jsonl"
    sent: list[tuple[str, str]] = []

    snapshot = {
        "shift_id": "current",
        "raw_counts": {"telemetry_records": 0, "active_shifts": 0},
    }
    verdict = {"health_state": "critical_org_failure", "diagnosis": "cold"}

    out1 = apply_reflexes(
        snapshot,
        verdict,
        ops_dir=ops_dir,
        state_path=state_path,
        rsi_events_path=rsi_path,
        cooldown_s=600.0,
        transport_fn=lambda cid, msg: sent.append((cid, msg)) or {"ok": True},
        l0_cid="cid-l0-live",
        now_ts=1000.0,
    )
    out2 = apply_reflexes(
        snapshot,
        verdict,
        ops_dir=ops_dir,
        state_path=state_path,
        rsi_events_path=rsi_path,
        cooldown_s=600.0,
        transport_fn=lambda cid, msg: sent.append((cid, msg)) or {"ok": True},
        l0_cid="cid-l0-live",
        now_ts=1200.0,
    )
    out3 = apply_reflexes(
        snapshot,
        verdict,
        ops_dir=ops_dir,
        state_path=state_path,
        rsi_events_path=rsi_path,
        cooldown_s=600.0,
        transport_fn=lambda cid, msg: sent.append((cid, msg)) or {"ok": True},
        l0_cid="cid-l0-live",
        now_ts=1700.0,
    )

    assert sent == []
    assert out1.rsi_events_written == 1
    assert out2.rsi_events_written == 0
    assert any(
        s["failure_family"] == "observability_cold:critical_org_failure"
        for s in out2.skipped_by_cooldown
    )
    assert out3.rsi_events_written == 1
    assert len(_read_events(rsi_path)) == 2


def test_real_alarm_deduplicates_within_cooldown(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    state_path = ops_dir / "proprioception_state.json"
    rsi_path = ops_dir / "rsi" / "events.jsonl"
    sent: list[tuple[str, str]] = []

    snapshot = {
        "shift_id": "current",
        "raw_counts": {"telemetry_records": 12, "active_shifts": 1},
    }
    verdict = {"health_state": "critical_org_failure", "diagnosis": "real outage"}

    out1 = apply_reflexes(
        snapshot,
        verdict,
        ops_dir=ops_dir,
        state_path=state_path,
        rsi_events_path=rsi_path,
        cooldown_s=600.0,
        transport_fn=lambda cid, msg: sent.append((cid, msg)) or {"ok": True},
        l0_cid="cid-l0-live",
        now_ts=3000.0,
    )
    out2 = apply_reflexes(
        snapshot,
        verdict,
        ops_dir=ops_dir,
        state_path=state_path,
        rsi_events_path=rsi_path,
        cooldown_s=600.0,
        transport_fn=lambda cid, msg: sent.append((cid, msg)) or {"ok": True},
        l0_cid="cid-l0-live",
        now_ts=3100.0,
    )

    assert len(sent) == 1
    assert out1.rsi_events_written == 1
    assert out2.rsi_events_written == 0
    assert any(
        s["failure_family"] == "org_alarm:critical_org_failure"
        for s in out2.skipped_by_cooldown
    )


def test_cold_snapshot_dry_run_has_no_side_effects(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    state_path = ops_dir / "proprioception_state.json"
    rsi_path = ops_dir / "rsi" / "events.jsonl"

    outcome = apply_reflexes(
        {"shift_id": "current", "raw_counts": {"telemetry_records": 0, "active_shifts": 0}},
        {"health_state": "critical_org_failure", "diagnosis": "cold"},
        ops_dir=ops_dir,
        state_path=state_path,
        rsi_events_path=rsi_path,
        dry_run=True,
        transport_fn=lambda _cid, _msg: pytest.fail("must not send in dry_run"),
        l0_cid="cid-l0-live",
        now_ts=4000.0,
    )

    assert outcome.dry_run is True
    assert outcome.alarms_sent == []
    assert outcome.rsi_events_written == 0
    assert outcome.actions_taken[0]["action"] == "observability_cold"
    assert not state_path.exists()
    assert not rsi_path.exists()
