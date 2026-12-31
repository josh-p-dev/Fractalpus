"""Behavioral tests for autopilot TickLatencyGuard and StuckSwarmDetector."""

from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any

from fractalpus.autopilot.stuck_swarm_detector import StuckSwarmDetector
from fractalpus.autopilot.tick_latency_guard import (
    CIRCUIT_CLOSED,
    CIRCUIT_HALF_OPEN,
    CIRCUIT_OPEN,
    CLASS_ERROR,
    CLASS_OK,
    CLASS_SKIPPED_CIRCUIT_OPEN,
    CLASS_SLOW_LIVE,
    CLASS_STALE_POST_RESTART,
    CLASS_TIMEOUT,
    TickLatencyGuard,
    classify_latency,
    inspect_autopilot_health,
)


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ---------------------------------------------------------------------------
# TickLatencyGuard tests
# ---------------------------------------------------------------------------


def test_tick_latency_guard_classifications() -> None:
    guard = TickLatencyGuard(default_budget_ms=100.0, stale_threshold_ms=5_000.0)

    ok_res = guard.run_tick("fast", lambda: 42)
    assert ok_res.ok is True
    assert ok_res.classification == CLASS_OK
    assert ok_res.value == 42

    slow_res = guard.run_tick("slow", lambda: time.sleep(0.06), budget_ms=30.0)
    assert slow_res.ok is False
    assert slow_res.classification in (CLASS_SLOW_LIVE, CLASS_TIMEOUT)

    timeout_res = guard.run_tick("hang", lambda: time.sleep(0.5), budget_ms=25.0)
    assert timeout_res.ok is False
    assert timeout_res.timed_out is True
    assert timeout_res.classification == CLASS_TIMEOUT

    def _boom() -> None:
        raise RuntimeError("boom")

    err_res = guard.run_tick("err", _boom, budget_ms=200.0)
    assert err_res.ok is False
    assert err_res.classification == CLASS_ERROR
    assert "RuntimeError" in (err_res.error or "")


def test_tick_latency_guard_circuit_breaker_transitions() -> None:
    clock = _FakeClock()
    guard = TickLatencyGuard(
        default_budget_ms=100.0,
        failure_threshold=2,
        cooldown_s=10.0,
        max_cooldown_s=60.0,
        clock=clock,
    )

    def _fail() -> None:
        raise ValueError("fail")

    r1 = guard.run_tick("sub", _fail)
    assert r1.circuit_state == CIRCUIT_CLOSED
    r2 = guard.run_tick("sub", _fail)
    assert r2.circuit_state == CIRCUIT_OPEN

    skipped = guard.run_tick("sub", lambda: "ok")
    assert skipped.skipped_circuit_open is True
    assert skipped.classification == CLASS_SKIPPED_CIRCUIT_OPEN
    assert skipped.circuit_state == CIRCUIT_OPEN

    # Advance past initial cooldown -> HALF_OPEN -> failure re-opens with backoff
    clock.advance(11.0)
    reopen = guard.run_tick("sub", _fail)
    assert reopen.circuit_state == CIRCUIT_OPEN
    tel = guard.telemetry("sub")
    assert tel.backoff_level == 2
    assert tel.cooldown_remaining_s > 10.0

    # Still open after 15s because backoff doubled cooldown to 20s
    clock.advance(15.0)
    still_open = guard.run_tick("sub", lambda: "ok")
    assert still_open.skipped_circuit_open is True

    # Past 20s backoff cooldown -> HALF_OPEN -> success closes circuit
    clock.advance(6.0)
    recovered = guard.run_tick("sub", lambda: "ok")
    assert recovered.ok is True
    assert recovered.circuit_state == CIRCUIT_CLOSED
    assert guard.telemetry("sub").backoff_level == 0
    assert CIRCUIT_HALF_OPEN not in (recovered.circuit_state,)


def test_classify_latency_invalid_and_stale() -> None:
    assert classify_latency(-1.0, budget_ms=100.0, stale_threshold_ms=1000.0) == CLASS_STALE_POST_RESTART
    assert classify_latency(math.nan, budget_ms=100.0, stale_threshold_ms=1000.0) == CLASS_STALE_POST_RESTART
    assert classify_latency(math.inf, budget_ms=100.0, stale_threshold_ms=1000.0) == CLASS_STALE_POST_RESTART
    assert classify_latency(1000.0, budget_ms=100.0, stale_threshold_ms=1000.0) == CLASS_STALE_POST_RESTART
    assert classify_latency(10.0, budget_ms=-5.0, stale_threshold_ms=1000.0) == CLASS_STALE_POST_RESTART
    assert classify_latency(10.0, budget_ms=math.nan, stale_threshold_ms=1000.0) == CLASS_STALE_POST_RESTART
    assert classify_latency(10.0, budget_ms=math.inf, stale_threshold_ms=1000.0) == CLASS_STALE_POST_RESTART


def test_inspect_autopilot_health_fails_closed_on_malformed_telemetry(tmp_path: Path) -> None:
    status_file = tmp_path / "autopilot_daemon.json"

    cases: list[str] = [
        "{not valid json",
        json.dumps(["not", "a", "dict"]),
        json.dumps({"subsystems": ["not", "a", "dict"]}),
        json.dumps({"subsystems": {"hb": "not-a-dict"}}),
        json.dumps({"subsystems": {"hb": {"sample_count": "oops"}}}),
        json.dumps({"subsystems": {"hb": {"breach_count": True}}}),
        json.dumps({"subsystems": {"hb": {"stale_count": "nan"}}}),
    ]

    for payload in cases:
        status_file.write_text(payload, encoding="utf-8")
        report = inspect_autopilot_health(tmp_path, status_path=status_file)
        assert report["healthy"] is False
        assert report["status"] == "degraded"
        assert report["issues"]


# ---------------------------------------------------------------------------
# StuckSwarmDetector tests
# ---------------------------------------------------------------------------


def _make_detector(
    tmp_path: Path,
    clock: _FakeClock,
    *,
    merged_pr_checker: Any = None,
    retire_runner: Any = None,
) -> tuple[StuckSwarmDetector, list[tuple[str, str, dict[str, Any]]]]:
    sent: list[tuple[str, str, dict[str, Any]]] = []

    def _bus_sender(target: str, kind: str, payload: dict[str, Any]) -> None:
        sent.append((target, kind, payload))

    det = StuckSwarmDetector(
        repo_root=tmp_path,
        shifts_dir=tmp_path / "shifts",
        state_path=tmp_path / "state.json",
        clock=clock,
        bus_sender=_bus_sender,
        pr_backlog_checker=lambda: [],
        retire_runner=retire_runner,
        merged_pr_checker=merged_pr_checker,
        nudge_threshold_sec=120.0,
        escalate_threshold_sec=240.0,
        zombie_archive_age_sec=300.0,
    )
    return det, sent


def test_stuck_swarm_suppresses_when_done_json_exists(tmp_path: Path) -> None:
    clock = _FakeClock(2000.0)
    wt_root = tmp_path / "wt1"
    wt_ops = tmp_path / "wt2"
    (wt_root).mkdir(parents=True)
    (wt_ops / ".ops").mkdir(parents=True)
    (wt_root / "DONE.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")
    (wt_ops / ".ops" / "DONE.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")

    det, sent = _make_detector(tmp_path, clock)
    cards = {
        "l0": {"cid": "l0", "level": "L0", "status": "RUNNING"},
        "c1": {"cid": "c1", "level": "L2", "status": "IDLE", "idle_age_sec": 300.0, "worktree": str(wt_root)},
        "c2": {"cid": "c2", "level": "L2", "status": "IDLE", "idle_age_sec": 300.0, "worktree": str(wt_ops)},
    }
    events = det.sweep(cards, check_prs=False)
    assert [e for e in events if e["action"] in {"stuck_swarm_nudge", "stuck_swarm_escalate"}] == []
    assert sent == []


def test_stuck_swarm_suppresses_when_pr_merged(tmp_path: Path) -> None:
    clock = _FakeClock(2000.0)
    det, sent = _make_detector(
        tmp_path,
        clock,
        merged_pr_checker=lambda c: c.get("cid") == "c3",
    )
    cards = {
        "l0": {"cid": "l0", "level": "L0", "status": "RUNNING"},
        "c1": {"cid": "c1", "level": "L2", "status": "IDLE", "idle_age_sec": 300.0, "pr_state": "MERGED"},
        "c2": {"cid": "c2", "level": "L2", "status": "IDLE", "idle_age_sec": 300.0, "pr_merged": True},
        "c3": {"cid": "c3", "level": "L2", "status": "IDLE", "idle_age_sec": 300.0},
    }
    events = det.sweep(cards, check_prs=False)
    assert [e for e in events if e["action"] in {"stuck_swarm_nudge", "stuck_swarm_escalate"}] == []
    assert sent == []


def test_stuck_swarm_nudges_and_escalates_genuinely_stuck_lanes(tmp_path: Path) -> None:
    clock = _FakeClock(2000.0)
    det, _ = _make_detector(tmp_path, clock)
    cards = {
        "l0": {"cid": "l0", "level": "L0", "status": "RUNNING"},
        "nudge_me": {"cid": "nudge_me", "level": "L2", "status": "IDLE", "idle_age_sec": 150.0, "parent_cid": "l0"},
        "esc_me": {"cid": "esc_me", "level": "L2", "status": "IDLE", "idle_age_sec": 300.0, "parent_cid": "l0"},
    }
    events = det.sweep(cards, check_prs=False)
    actions = {e["cid"]: e["action"] for e in events}
    assert actions.get("nudge_me") == "stuck_swarm_nudge"
    assert actions.get("esc_me") == "stuck_swarm_escalate"


def test_stuck_swarm_handles_corrupt_state_json(tmp_path: Path) -> None:
    clock = _FakeClock(2000.0)
    state_path = tmp_path / "state.json"
    state_path.write_text("{corrupt", encoding="utf-8")
    det, _ = _make_detector(tmp_path, clock)
    events = det.sweep({}, check_prs=False)
    assert events == []


def test_zombie_sweeper_protects_pinned_and_l0_l1(tmp_path: Path) -> None:
    clock = _FakeClock(5000.0)
    retired: list[list[str]] = []

    def _retire(cmd: list[str]) -> Any:
        retired.append(cmd)
        return type("Res", (), {"returncode": 0})()

    det, _ = _make_detector(tmp_path, clock, retire_runner=_retire)
    old_ts = clock.now - 1000.0
    cards = {
        "l0": {"cid": "l0", "level": "L0", "status": "completed", "done": True, "done_at": old_ts},
        "l1": {"cid": "l1", "level": "L1", "status": "completed", "done": True, "done_at": old_ts},
        "pinned": {"cid": "pinned", "level": "L2", "pinned": True, "status": "completed", "done": True, "done_at": old_ts},
        "z_ok": {"cid": "z_ok", "level": "L2", "status": "completed", "done": True, "done_at": old_ts},
    }
    events = det.sweep(cards, check_prs=False)
    swept = [e["cid"] for e in events if e["action"] == "archive_zombie_sweep"]
    assert swept == ["z_ok"]
    assert len(retired) == 1
