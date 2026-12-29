"""Fault-injection behavioral tests for Track O: stuck-swarm detection, CoS failover, and zombie sweep."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.heartbeat_cells._common import _safe_inbox_cid
from fractalpus.autopilot.heartbeat_supervisor import HeartbeatSupervisorDaemon
from fractalpus.autopilot.stuck_swarm_detector import (
    StuckSwarmDetector,
    build_zombie_retire_command,
    is_cos_card,
    is_pr_green,
    parse_pr_age_sec,
    resolve_gh_timeout_seconds,
)


class FakeClock:
    """Mutable deterministic clock for fault-injection time progression."""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


def _write_card(shifts_dir: Path, filename: str, card: dict[str, Any]) -> Path:
    shifts_dir.mkdir(parents=True, exist_ok=True)
    path = shifts_dir / filename
    path.write_text(json.dumps(card, indent=2), encoding="utf-8")
    return path


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            records.append(json.loads(line))
    return records


def _inbox_path(repo_root: Path, cid: str) -> Path:
    return repo_root / ".ops" / "bus_inbox" / f"{_safe_inbox_cid(cid)}.jsonl"


def _make_green_pr(number: int, age_sec: float, **overrides: Any) -> dict[str, Any]:
    pr: dict[str, Any] = {
        "number": number,
        "title": f"PR #{number}",
        "url": f"https://github.com/example/repo/pull/{number}",
        "mergeable": "MERGEABLE",
        "age_sec": age_sec,
        "statusCheckRollup": [
            {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "lint", "status": "COMPLETED", "conclusion": "NEUTRAL"},
        ],
    }
    pr.update(overrides)
    return pr


def _ok_completed_process(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")


def _setup_detector_env(tmp_path: Path) -> tuple[Path, Path, Path, FakeClock]:
    repo_root = tmp_path / "repo"
    shifts_dir = repo_root / ".ops" / "shifts"
    state_path = repo_root / ".ops" / "autopilot" / "stuck_swarm_state.json"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    clock = FakeClock(1_700_000_000.0)
    return repo_root, shifts_dir, state_path, clock


# ---------------------------------------------------------------------------
# 1. 120s Nudge -> 240s Dual Parent + @l0 Escalation
# ---------------------------------------------------------------------------


class TestStuckSwarmNudgeAndDualEscalation:
    def test_125s_nudge_cooldown_and_245s_dual_escalation(self, tmp_path: Path) -> None:
        repo_root, shifts_dir, state_path, clock = _setup_detector_env(tmp_path)
        t0 = clock.now
        wt = tmp_path / "wt-child"
        wt.mkdir()

        l0_cid = "l0-primary-001"
        parent_cid = "l1-parent-001"
        child_cid = "worker-child-001"

        _write_card(
            shifts_dir,
            f"{l0_cid}.json",
            {
                "cid": l0_cid,
                "level": "L0",
                "role": "l0_coordinator",
                "slot": "@l0",
                "status": "active",
                "run_state": "RUN_STATE_RUNNING",
                "last_activity_epoch": t0,
            },
        )
        _write_card(
            shifts_dir,
            f"{parent_cid}.json",
            {
                "cid": parent_cid,
                "level": "L1",
                "role": "domain_lead",
                "slot": "l1-lead",
                "status": "active",
                "run_state": "RUN_STATE_RUNNING",
                "parent_cid": l0_cid,
                "last_activity_epoch": t0,
            },
        )
        _write_card(
            shifts_dir,
            f"{child_cid}.json",
            {
                "cid": child_cid,
                "level": "L3",
                "role": "worker",
                "slot": "trackO-worker",
                "status": "active",
                "run_state": "RUN_STATE_IDLE",
                "parent_cid": parent_cid,
                "worktree": str(wt),
                "issue": 42,
                "last_activity_epoch": t0,
            },
        )

        sent: list[tuple[str, str, Any]] = []

        def bus_sender(target: str, kind: str, payload: Any) -> None:
            sent.append((target, kind, payload))

        detector = StuckSwarmDetector(
            repo_root=repo_root,
            shifts_dir=shifts_dir,
            state_path=state_path,
            clock=clock,
            bus_sender=bus_sender,
            active_process_checker=lambda _wt: False,
            live_state_checker=lambda cid: "IDLE" if cid == child_cid else "RUNNING",
        )

        # At t = 125s: child receives auto-nudge, NO escalation yet.
        clock.advance(125.0)
        events_125 = detector.sweep(check_prs=False)
        nudges_125 = [e for e in events_125 if e.get("action") == "stuck_swarm_nudge"]
        escs_125 = [e for e in events_125 if e.get("action") == "stuck_swarm_escalate"]
        assert len(nudges_125) == 1
        assert nudges_125[0]["cid"] == child_cid
        assert len(escs_125) == 0
        assert [t for t, _k, _p in sent] == [child_cid]
        child_inbox = _read_jsonl(_inbox_path(repo_root, child_cid))
        assert len(child_inbox) == 1

        # Second tick at t = 140s (within 120s cooldown): NO duplicate nudge, NO escalation.
        clock.advance(15.0)
        events_140 = detector.sweep(check_prs=False)
        assert [e for e in events_140 if e.get("action") == "stuck_swarm_nudge"] == []
        assert [e for e in events_140 if e.get("action") == "stuck_swarm_escalate"] == []
        assert len(sent) == 1

        # At t = 245s: BOTH parent_cid AND @l0 receive escalation with full structured payload.
        clock.advance(105.0)
        sent.clear()
        events_245 = detector.sweep(check_prs=False)
        escs_245 = [e for e in events_245 if e.get("action") == "stuck_swarm_escalate"]
        assert len(escs_245) == 1

        sent_targets = {t for t, _k, _p in sent}
        assert parent_cid in sent_targets
        assert l0_cid in sent_targets
        assert len(sent_targets) == 2

        required_fields = {
            "cid",
            "slot",
            "level",
            "role",
            "idle_age_sec",
            "run_state",
            "worktree",
            "issue",
            "nudge_count",
        }
        for target, _kind, payload in sent:
            assert isinstance(payload, dict)
            missing = required_fields - set(payload.keys())
            assert not missing, f"Missing stall payload fields for {target}: {missing}"
            assert payload["cid"] == child_cid
            assert payload["slot"] == "trackO-worker"
            assert payload["level"] == "L3"
            assert payload["role"] == "worker"
            assert float(payload["idle_age_sec"]) >= 245.0
            assert "IDLE" in str(payload["run_state"]).upper()
            assert str(payload["worktree"]) == str(wt)
            assert payload["issue"] == 42
            assert int(payload["nudge_count"]) >= 1

        # Durable inbox write to both parent and @l0.
        parent_inbox = _read_jsonl(_inbox_path(repo_root, parent_cid))
        l0_inbox = _read_jsonl(_inbox_path(repo_root, l0_cid))
        assert len(parent_inbox) == 1
        assert len(l0_inbox) == 1

    def test_dual_escalation_deduplicates_when_parent_is_l0(self, tmp_path: Path) -> None:
        repo_root, shifts_dir, state_path, clock = _setup_detector_env(tmp_path)
        t0 = clock.now
        l0_cid = "l0-single-owner"
        child_cid = "child-under-l0"

        _write_card(
            shifts_dir,
            f"{l0_cid}.json",
            {
                "cid": l0_cid,
                "level": "L0",
                "role": "l0_coordinator",
                "slot": "@l0",
                "status": "active",
                "run_state": "RUN_STATE_RUNNING",
                "last_activity_epoch": t0,
            },
        )
        _write_card(
            shifts_dir,
            f"{child_cid}.json",
            {
                "cid": child_cid,
                "level": "L1",
                "role": "domain_lead",
                "slot": "l1-child",
                "status": "active",
                "run_state": "RUN_STATE_IDLE",
                "parent_cid": l0_cid,
                "last_activity_epoch": t0,
            },
        )

        sent: list[tuple[str, str, Any]] = []
        detector = StuckSwarmDetector(
            repo_root=repo_root,
            shifts_dir=shifts_dir,
            state_path=state_path,
            clock=clock,
            bus_sender=lambda t, k, p: sent.append((t, k, p)),
            active_process_checker=lambda _wt: False,
            live_state_checker=lambda cid: "IDLE" if cid == child_cid else "RUNNING",
        )

        clock.advance(250.0)
        events = detector.sweep(check_prs=False)
        escs = [e for e in events if e.get("action") == "stuck_swarm_escalate"]
        assert len(escs) == 1
        esc_targets = [t for t, _k, _p in sent if t == l0_cid]
        assert len(esc_targets) == 1
        assert len(_read_jsonl(_inbox_path(repo_root, l0_cid))) == 1

    def test_running_or_active_subprocess_not_flagged(self, tmp_path: Path) -> None:
        repo_root, shifts_dir, state_path, clock = _setup_detector_env(tmp_path)
        t0 = clock.now
        wt_busy = tmp_path / "wt-busy"
        wt_busy.mkdir()

        _write_card(
            shifts_dir,
            "running-card.json",
            {
                "cid": "worker-running",
                "level": "L3",
                "role": "worker",
                "slot": "running-slot",
                "status": "active",
                "run_state": "RUN_STATE_RUNNING",
                "last_activity_epoch": t0,
            },
        )
        _write_card(
            shifts_dir,
            "busy-subprocess.json",
            {
                "cid": "worker-busy-proc",
                "level": "L3",
                "role": "worker",
                "slot": "busy-proc-slot",
                "status": "active",
                "run_state": "RUN_STATE_IDLE",
                "worktree": str(wt_busy),
                "last_activity_epoch": t0,
            },
        )

        sent: list[tuple[str, str, Any]] = []
        detector = StuckSwarmDetector(
            repo_root=repo_root,
            shifts_dir=shifts_dir,
            state_path=state_path,
            clock=clock,
            bus_sender=lambda t, k, p: sent.append((t, k, p)),
            active_process_checker=lambda wt: bool(wt and Path(str(wt)) == wt_busy),
            live_state_checker=lambda cid: "RUNNING" if cid == "worker-running" else "IDLE",
        )

        clock.advance(300.0)
        events = detector.sweep(check_prs=False)
        assert [e for e in events if e.get("action") in {"stuck_swarm_nudge", "stuck_swarm_escalate"}] == []
        assert sent == []


# ---------------------------------------------------------------------------
# 2. Unmerged GREEN PR Backlog (>=3 green PRs aged >5m) -> [COS_FAILOVER_ALERT]
# ---------------------------------------------------------------------------


class TestGreenPrBacklogFailover:
    def test_three_aged_green_prs_trigger_cos_failover_and_cooldown(self, tmp_path: Path) -> None:
        repo_root, shifts_dir, state_path, clock = _setup_detector_env(tmp_path)
        l0_cid = "l0-primary"
        l0_4_cid = "l0-4-release-velocity"

        _write_card(
            shifts_dir,
            f"{l0_cid}.json",
            {
                "cid": l0_cid,
                "level": "L0",
                "slot": "@l0",
                "role": "l0_coordinator",
                "status": "active",
                "run_state": "RUN_STATE_RUNNING",
            },
        )
        _write_card(
            shifts_dir,
            f"{l0_4_cid}.json",
            {
                "cid": l0_4_cid,
                "level": "L0",
                "slot": "l0_4",
                "title": "L0 #4 Release/Velocity",
                "role": "l0_release",
                "status": "active",
                "run_state": "RUN_STATE_RUNNING",
            },
        )

        prs = [
            _make_green_pr(101, age_sec=360.0),
            _make_green_pr(102, age_sec=420.0),
            _make_green_pr(103, age_sec=510.0),
        ]
        sent: list[tuple[str, str, Any]] = []
        detector = StuckSwarmDetector(
            repo_root=repo_root,
            shifts_dir=shifts_dir,
            state_path=state_path,
            clock=clock,
            bus_sender=lambda t, k, p: sent.append((t, k, p)),
            pr_backlog_checker=lambda: prs,
            failover_l0_cids=[l0_4_cid],
        )

        events = detector.sweep(check_prs=True)
        alerts = [e for e in events if e.get("action") == "cos_failover_alert"]
        assert len(alerts) == 1
        assert alerts[0].get("tag") == "[COS_FAILOVER_ALERT]"
        assert alerts[0].get("reason") == "green_pr_backlog"

        sent_targets = {t for t, _k, _p in sent}
        assert l0_cid in sent_targets
        assert l0_4_cid in sent_targets

        # Verify PR numbers and ages appear in serialized payload.
        for _target, _kind, payload in sent:
            text = json.dumps(payload)
            assert "101" in text and "102" in text and "103" in text
            assert "360" in text or "420" in text or "510" in text

        assert len(_read_jsonl(_inbox_path(repo_root, l0_cid))) == 1
        assert len(_read_jsonl(_inbox_path(repo_root, l0_4_cid))) == 1

        # Second tick within 300s cooldown must NOT spam.
        clock.advance(60.0)
        sent.clear()
        events_cool = detector.sweep(check_prs=True)
        assert [e for e in events_cool if e.get("action") == "cos_failover_alert"] == []
        assert sent == []

    @pytest.mark.parametrize(
        "prs",
        [
            # Fewer than 3 PRs.
            [_make_green_pr(1, 400.0), _make_green_pr(2, 400.0)],
            # Aged < 300s.
            [_make_green_pr(1, 120.0), _make_green_pr(2, 200.0), _make_green_pr(3, 299.0)],
            # One CONFLICTING PR drops green count below 3.
            [
                _make_green_pr(1, 400.0),
                _make_green_pr(2, 400.0),
                _make_green_pr(3, 400.0, mergeable="CONFLICTING"),
            ],
            # One failing check drops green count below 3.
            [
                _make_green_pr(1, 400.0),
                _make_green_pr(2, 400.0),
                _make_green_pr(
                    3,
                    400.0,
                    statusCheckRollup=[
                        {"name": "ci", "status": "COMPLETED", "conclusion": "FAILURE"}
                    ],
                ),
            ],
            # One pending/in-progress check drops green count below 3.
            [
                _make_green_pr(1, 400.0),
                _make_green_pr(2, 400.0),
                _make_green_pr(
                    3,
                    400.0,
                    statusCheckRollup=[
                        {"name": "ci", "status": "IN_PROGRESS", "conclusion": ""}
                    ],
                ),
            ],
        ],
    )
    def test_non_qualifying_prs_produce_zero_alerts(
        self, tmp_path: Path, prs: list[dict[str, Any]]
    ) -> None:
        repo_root, shifts_dir, state_path, clock = _setup_detector_env(tmp_path)
        _write_card(
            shifts_dir,
            "l0.json",
            {"cid": "l0-main", "level": "L0", "slot": "@l0", "status": "active"},
        )
        sent: list[tuple[str, str, Any]] = []
        detector = StuckSwarmDetector(
            repo_root=repo_root,
            shifts_dir=shifts_dir,
            state_path=state_path,
            clock=clock,
            bus_sender=lambda t, k, p: sent.append((t, k, p)),
            pr_backlog_checker=lambda: prs,
        )
        events = detector.sweep(check_prs=True)
        assert [e for e in events if e.get("action") == "cos_failover_alert"] == []
        assert sent == []

    def test_pr_helpers_edge_cases(self) -> None:
        assert is_pr_green(_make_green_pr(1, 350.0)) is True
        assert is_pr_green({"mergeable": "CONFLICTING", "checks_passing": True}) is False
        assert is_pr_green({"mergeable": "MERGEABLE", "statusCheckRollup": []}) is False
        assert parse_pr_age_sec({"age_sec": 42}, 1000.0) == 42.0
        assert parse_pr_age_sec({"updatedAt": "2023-11-14T22:10:00Z"}, 1_700_000_000.0) > 100.0


# ---------------------------------------------------------------------------
# 3. Wedged Chief-of-Staff (>180s idle) -> [COS_FAILOVER_ALERT]
# ---------------------------------------------------------------------------


class TestWedgedCosFailover:
    def test_wedged_cos_triggers_failover_alert(self, tmp_path: Path) -> None:
        repo_root, shifts_dir, state_path, clock = _setup_detector_env(tmp_path)
        t0 = clock.now
        l0_cid = "l0-primary"
        l0_4_cid = "l0-4-failover"
        cos_cid = "cos-wedged-001"

        _write_card(
            shifts_dir,
            f"{l0_cid}.json",
            {"cid": l0_cid, "level": "L0", "slot": "@l0", "status": "active", "run_state": "RUN_STATE_RUNNING"},
        )
        _write_card(
            shifts_dir,
            f"{l0_4_cid}.json",
            {"cid": l0_4_cid, "level": "L0", "slot": "l0-4", "status": "active", "run_state": "RUN_STATE_RUNNING"},
        )
        _write_card(
            shifts_dir,
            f"{cos_cid}.json",
            {
                "cid": cos_cid,
                "level": "L1",
                "role": "chief_of_staff",
                "slot": "@cos",
                "status": "active",
                "run_state": "RUN_STATE_IDLE",
                "last_activity_epoch": t0,
            },
        )

        sent: list[tuple[str, str, Any]] = []
        detector = StuckSwarmDetector(
            repo_root=repo_root,
            shifts_dir=shifts_dir,
            state_path=state_path,
            clock=clock,
            bus_sender=lambda t, k, p: sent.append((t, k, p)),
            active_process_checker=lambda _wt: False,
            live_state_checker=lambda cid: "IDLE" if cid == cos_cid else "RUNNING",
            failover_l0_cids=[l0_4_cid],
        )

        clock.advance(185.0)
        events = detector.sweep(check_prs=False)
        alerts = [e for e in events if e.get("action") == "cos_failover_alert"]
        assert len(alerts) == 1
        assert alerts[0].get("tag") == "[COS_FAILOVER_ALERT]"
        assert alerts[0].get("reason") == "wedged_cos"

        sent_targets = {t for t, _k, _p in sent}
        assert l0_cid in sent_targets
        assert l0_4_cid in sent_targets
        assert len(_read_jsonl(_inbox_path(repo_root, l0_cid))) == 1
        assert len(_read_jsonl(_inbox_path(repo_root, l0_4_cid))) == 1

    def test_cos_under_threshold_or_running_produces_zero_alerts(self, tmp_path: Path) -> None:
        repo_root, shifts_dir, state_path, clock = _setup_detector_env(tmp_path)
        t0 = clock.now
        _write_card(
            shifts_dir,
            "l0.json",
            {"cid": "l0-main", "level": "L0", "slot": "@l0", "status": "active"},
        )
        _write_card(
            shifts_dir,
            "cos-fresh.json",
            {
                "cid": "cos-fresh",
                "role": "chief_of_staff",
                "status": "active",
                "run_state": "RUN_STATE_IDLE",
                "last_activity_epoch": t0,
            },
        )
        _write_card(
            shifts_dir,
            "cos-running.json",
            {
                "cid": "cos-running",
                "role": "chief_of_staff",
                "status": "active",
                "run_state": "RUN_STATE_RUNNING",
                "last_activity_epoch": t0 - 500.0,
            },
        )

        sent: list[tuple[str, str, Any]] = []
        detector = StuckSwarmDetector(
            repo_root=repo_root,
            shifts_dir=shifts_dir,
            state_path=state_path,
            clock=clock,
            bus_sender=lambda t, k, p: sent.append((t, k, p)),
            active_process_checker=lambda _wt: False,
            live_state_checker=lambda cid: "RUNNING" if cid == "cos-running" else "IDLE",
        )

        clock.advance(120.0)
        events = detector.sweep(check_prs=False)
        assert [e for e in events if e.get("action") == "cos_failover_alert"] == []
        assert sent == []

    def test_is_cos_card_avoids_cosmetic_false_positive(self) -> None:
        assert is_cos_card({"role": "chief_of_staff"}) is True
        assert is_cos_card({"slot": "@cos"}) is True
        assert is_cos_card({"slot": "cos-main"}) is True
        assert is_cos_card({"title": "cosmetic UI cleanup", "role": "worker"}) is False


# ---------------------------------------------------------------------------
# 4. Completed Unarchived Zombie Sweep (DONE.json aged >5m)
# ---------------------------------------------------------------------------


class TestZombieArchiveSweep:
    def test_only_aged_completed_unarchived_leaf_is_retired(self, tmp_path: Path) -> None:
        repo_root, shifts_dir, state_path, clock = _setup_detector_env(tmp_path)
        now = clock.now

        def _make_done_dir(name: str, age_sec: float) -> Path:
            out_dir = tmp_path / name
            out_dir.mkdir()
            done_file = out_dir / "DONE.json"
            done_file.write_text(json.dumps({"ok": True}), encoding="utf-8")
            ts = now - age_sec
            os.utime(done_file, (ts, ts))
            return out_dir

        # (a) Completed leaf aged 360s -> MUST be retired.
        old_dir = _make_done_dir("done-old", 360.0)
        old_cid = "leaf-done-360s"
        _write_card(
            shifts_dir,
            f"{old_cid}.json",
            {"cid": old_cid, "level": "L3", "role": "worker", "output_dir": str(old_dir)},
        )

        # (b) Fresh completed leaf aged 60s -> MUST NOT be retired.
        fresh_dir = _make_done_dir("done-fresh", 60.0)
        _write_card(
            shifts_dir,
            "leaf-done-60s.json",
            {"cid": "leaf-done-60s", "level": "L3", "role": "worker", "output_dir": str(fresh_dir)},
        )

        # (c) Pinned L0 card -> MUST NEVER be retired.
        l0_dir = _make_done_dir("done-l0", 600.0)
        _write_card(
            shifts_dir,
            "pinned-l0.json",
            {
                "cid": "pinned-l0",
                "level": "L0",
                "pinned": True,
                "output_dir": str(l0_dir),
            },
        )

        # (d) Pinned L1 card -> MUST NEVER be retired.
        l1_dir = _make_done_dir("done-l1", 600.0)
        _write_card(
            shifts_dir,
            "pinned-l1.json",
            {
                "cid": "pinned-l1",
                "level": "L1",
                "annotations": {"pinned": True},
                "output_dir": str(l1_dir),
            },
        )

        # (e) Already-archived leaf -> MUST NOT be retired.
        arch_dir = _make_done_dir("done-archived", 600.0)
        _write_card(
            shifts_dir,
            "leaf-archived.json",
            {
                "cid": "leaf-archived",
                "level": "L3",
                "archived": True,
                "status": "archived",
                "output_dir": str(arch_dir),
            },
        )

        retire_cmds: list[list[str]] = []
        detector = StuckSwarmDetector(
            repo_root=repo_root,
            shifts_dir=shifts_dir,
            state_path=state_path,
            clock=clock,
            retire_runner=lambda cmd: retire_cmds.append(list(cmd)) or _ok_completed_process(cmd),
        )

        events = detector.sweep(check_prs=False)
        sweeps = [e for e in events if e.get("action") == "archive_zombie_sweep"]
        assert len(sweeps) == 1
        assert sweeps[0].get("tag") == "[ARCHIVE_ZOMBIE_SWEEP]"
        assert sweeps[0]["cid"] == old_cid

        expected_cmd = [
            "fractalpus",
            "bus",
            "retire",
            "--conversation-id",
            old_cid,
            "--archive",
            "--no-recursive",
            "--no-reap-orphans",
            "--no-worktree-cleanup",
        ]
        assert retire_cmds == [expected_cmd]
        assert build_zombie_retire_command(old_cid) == expected_cmd


# ---------------------------------------------------------------------------
# 5. HeartbeatSupervisorDaemon Integration, Timeout Upgrade & _RescueMixin
# ---------------------------------------------------------------------------


class TestDaemonIntegrationAndTimeoutUpgrade:
    def test_resolve_gh_timeout_seconds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FRACTALPUS_GH_TIMEOUT_SEC", raising=False)
        assert resolve_gh_timeout_seconds() >= 30.0

        monkeypatch.setenv("FRACTALPUS_GH_TIMEOUT_SEC", "45")
        assert resolve_gh_timeout_seconds() == 45.0

        monkeypatch.setenv("FRACTALPUS_GH_TIMEOUT_SEC", "10")
        assert resolve_gh_timeout_seconds() >= 30.0

    def test_heartbeat_daemon_run_once_end_to_end(self, tmp_path: Path) -> None:
        repo_root, shifts_dir, _state_path, clock = _setup_detector_env(tmp_path)
        events_path = repo_root / ".ops" / "autopilot" / "heartbeat_events.jsonl"
        t0 = clock.now
        l0_cid = "l0-daemon-001"
        l0_4_cid = "l0-4-daemon"
        child_cid = "child-daemon-idle"

        _write_card(
            shifts_dir,
            f"{l0_cid}.json",
            {"cid": l0_cid, "level": "L0", "slot": "@l0", "status": "active", "run_state": "RUN_STATE_RUNNING"},
        )
        _write_card(
            shifts_dir,
            f"{l0_4_cid}.json",
            {"cid": l0_4_cid, "level": "L0", "slot": "l0-4", "status": "active", "run_state": "RUN_STATE_RUNNING"},
        )
        _write_card(
            shifts_dir,
            f"{child_cid}.json",
            {
                "cid": child_cid,
                "level": "L3",
                "role": "worker",
                "slot": "daemon-worker",
                "status": "active",
                "run_state": "RUN_STATE_IDLE",
                "parent_cid": l0_cid,
                "last_activity_epoch": t0,
            },
        )

        # Also inject a 360s completed zombie leaf.
        zombie_dir = tmp_path / "zombie-out"
        zombie_dir.mkdir()
        done_file = zombie_dir / "DONE.json"
        done_file.write_text("{}", encoding="utf-8")
        os.utime(done_file, (t0 - 360.0, t0 - 360.0))
        zombie_cid = "zombie-daemon-leaf"
        _write_card(
            shifts_dir,
            f"{zombie_cid}.json",
            {"cid": zombie_cid, "level": "L3", "role": "worker", "output_dir": str(zombie_dir)},
        )

        recorded_cmds: list[list[str]] = []

        def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            recorded_cmds.append(list(cmd))
            return _ok_completed_process(cmd)

        daemon = HeartbeatSupervisorDaemon(
            repo_root=repo_root,
            shifts_dir=shifts_dir,
            events_path=events_path,
            clock=clock,
            subprocess_runner=fake_runner,
            active_process_checker=lambda _wt: False,
            live_state_checker=lambda cid: "IDLE" if cid == child_cid else "RUNNING",
            pr_backlog_checker=lambda: [
                _make_green_pr(201, 400.0),
                _make_green_pr(202, 410.0),
                _make_green_pr(203, 420.0),
            ],
            failover_l0_cids=[l0_4_cid],
        )

        clock.advance(130.0)
        result = daemon.run_once()
        stuck_events = result.get("stuck_swarm_events", [])
        actions = {e.get("action") for e in stuck_events}
        assert "stuck_swarm_nudge" in actions
        assert "cos_failover_alert" in actions
        assert "archive_zombie_sweep" in actions

        # Verify heartbeat_events.jsonl recorded the structured events.
        emitted = _read_jsonl(events_path)
        emitted_actions = {rec.get("action") for rec in emitted}
        assert "stuck_swarm_nudge" in emitted_actions
        assert "cos_failover_alert" in emitted_actions
        assert "archive_zombie_sweep" in emitted_actions

        # Verify exact zombie retire command was invoked through daemon's runner.
        expected_retire = build_zombie_retire_command(zombie_cid)
        assert expected_retire in recorded_cmds

    def test_rescue_mixin_new_helpers_directly(self, tmp_path: Path) -> None:
        repo_root, shifts_dir, _state_path, clock = _setup_detector_env(tmp_path)
        recorded_cmds: list[list[str]] = []

        daemon = HeartbeatSupervisorDaemon(
            repo_root=repo_root,
            shifts_dir=shifts_dir,
            clock=clock,
            subprocess_runner=lambda cmd: recorded_cmds.append(list(cmd)) or _ok_completed_process(cmd),
            active_process_checker=lambda _wt: False,
            live_state_checker=lambda _cid: "IDLE",
        )

        # 1. _dispatch_child_auto_nudge
        nudge_res = daemon._dispatch_child_auto_nudge(
            cid="child-1",
            idle_age_sec=130.0,
            payload={"cid": "child-1", "idle_age_sec": 130.0},
        )
        assert isinstance(nudge_res, dict)
        assert len(_read_jsonl(_inbox_path(repo_root, "child-1"))) >= 1

        # 2. _dispatch_dual_stall_escalation
        esc_res = daemon._dispatch_dual_stall_escalation(
            cid="child-1",
            recipients=["parent-1", "l0-1"],
            payload={"cid": "child-1", "nudge_count": 1},
        )
        assert isinstance(esc_res, dict)
        assert len(_read_jsonl(_inbox_path(repo_root, "parent-1"))) >= 1
        assert len(_read_jsonl(_inbox_path(repo_root, "l0-1"))) >= 1

        # 3. _dispatch_cos_failover_alert
        cos_res = daemon._dispatch_cos_failover_alert(
            reason="green_pr_backlog",
            recipients=["l0-1", "l0-4"],
            payload={"reason": "green_pr_backlog", "pr_numbers": [1, 2, 3]},
        )
        assert isinstance(cos_res, dict)
        assert len(_read_jsonl(_inbox_path(repo_root, "l0-4"))) >= 1

        # 4. _dispatch_zombie_archive_retire
        recorded_cmds.clear()
        zombie_res = daemon._dispatch_zombie_archive_retire(
            cid="zombie-99",
            done_age_sec=400.0,
        )
        assert isinstance(zombie_res, dict)
        assert build_zombie_retire_command("zombie-99") in recorded_cmds
