"""Behavioral tests for Awakening A2 Autopilot Spine (AutopilotDaemonSupervisor + Merkle + Semantic Gate)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
import types
from typing import Any

from fractalpus.autopilot.ci_triage_v2 import CITriageSniperV2
from fractalpus.autopilot.daemon_supervisor import (
    SUBSYSTEM_NAMES,
    AutopilotDaemonSupervisor,
)
from fractalpus.autopilot.heartbeat_supervisor import (
    DynamicResourceGovernor,
    HeartbeatSupervisorDaemon,
    detect_transcript_cancellation,
)
from fractalpus.autopilot.merge_train_v2 import MergeTrainDaemonV2
from fractalpus.merkle_provenance import verify_ledger_file

REPO_ROOT = Path(__file__).resolve().parents[1]


def _completed(args: list[str], *, returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr=stderr)


# ---------------------------------------------------------------------------
# 1. CLI `autopilot tick --dry-run --json` < 2s + atomic heartbeat status file
# ---------------------------------------------------------------------------
def test_cli_autopilot_tick_dry_run_fast_and_atomic(tmp_path: Path) -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

    t0 = time.perf_counter()
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "autopilot",
            "tick",
            "--dry-run",
            "--json",
            "--repo",
            str(tmp_path),
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    elapsed = time.perf_counter() - t0

    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout)
    assert payload["duration_ms"] < 2000.0, f"tick --dry-run duration_ms={payload['duration_ms']} (expected < 2000ms)"
    assert elapsed < 15.0, f"CLI subprocess took {elapsed:.3f}s"
    required_keys = {
        "pid",
        "status",
        "started_utc",
        "last_tick_utc",
        "tick_count",
        "backpressure",
        "subsystems",
        "last_errors",
    }
    assert required_keys.issubset(payload.keys())
    assert set(SUBSYSTEM_NAMES).issubset(payload["subsystems"].keys())
    assert payload["tick_count"] == 1
    assert payload["last_errors"] == []

    status_file = tmp_path / ".ops" / "autopilot_daemon.json"
    assert status_file.is_file()
    persisted = json.loads(status_file.read_text(encoding="utf-8"))
    assert required_keys.issubset(persisted.keys())
    assert set(SUBSYSTEM_NAMES).issubset(persisted["subsystems"].keys())
    assert persisted["status"] == "running"


# ---------------------------------------------------------------------------
# 2. PID-lock idempotency, stale PID recovery, and graceful stop()
# ---------------------------------------------------------------------------
def test_pid_lock_idempotency_stale_recovery_and_stop(tmp_path: Path) -> None:
    live_pids: set[int] = {os.getpid(), 424242}
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        pid_alive_checker=lambda pid: pid in live_pids,
        sleep_fn=lambda _s: None,
    )

    # Simulate an already-running daemon holding the PID lock.
    sup.pid_path.parent.mkdir(parents=True, exist_ok=True)
    sup.pid_path.write_text(
        json.dumps({"pid": 424242, "started_utc": "2026-01-01T00:00:00Z"}),
        encoding="utf-8",
    )
    res_dup = sup.start(dry_run=True, max_ticks=1)
    assert res_dup["already_running"] is True
    assert res_dup["pid"] == 424242
    assert res_dup["status"] == "running"

    # Simulate stale dead PID -> cleanly recovered on start().
    live_pids.discard(424242)
    res_recovered = sup.start(dry_run=True, max_ticks=1)
    assert res_recovered["already_running"] is False
    assert res_recovered["stale_recovered"] is True
    assert res_recovered["pid"] == os.getpid()
    assert res_recovered["ticks_completed"] == 1

    # Graceful stop() clears PID lock and writes status="stopped".
    sup.pid_path.write_text(
        json.dumps({"pid": os.getpid(), "started_utc": "2026-01-01T00:00:00Z"}),
        encoding="utf-8",
    )
    stop_res = sup.stop(timeout=1.0)
    assert stop_res["ok"] is True
    assert stop_res["status"] == "stopped"
    assert not sup.pid_path.exists()

    persisted = json.loads(sup.status_path.read_text(encoding="utf-8"))
    assert persisted["status"] == "stopped"


# ---------------------------------------------------------------------------
# 3. Dynamic RAM & HTTP 429 Retry-After backpressure (zero static hard caps)
# ---------------------------------------------------------------------------
def test_dynamic_backpressure_ram_and_429(tmp_path: Path) -> None:
    now = [1000.0]
    free_ram = [4.0]  # Below 10.0 GiB headroom
    cpu_pct = [25.0]

    gov = DynamicResourceGovernor(
        repo_root=tmp_path,
        min_ram_headroom_gb=10.0,
        cpu_pause_threshold=95.0,
        ram_probe=lambda: free_ram[0],
        cpu_probe=lambda: cpu_pct[0],
        worktree_probe=lambda: 2,
        clock=lambda: now[0],
    )
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        interval_seconds=5.0,
        governor=gov,
        clock=lambda: now[0],
    )

    bp_ram = sup.evaluate_backpressure()
    assert bp_ram["throttled"] is True
    assert bp_ram["backoff_sec"] > 0.0
    assert bp_ram["reason"] == "ram_below_headroom"

    # Restore RAM, then record an HTTP 429 Retry-After window.
    free_ram[0] = 32.0
    gov.record_rate_limit(17.5, source="github_api_429")
    bp_429 = sup.evaluate_backpressure()
    assert bp_429["throttled"] is True
    assert bp_429["backoff_sec"] == 17.5
    assert bp_429["reason"] == "rate_limit_backoff_active"

    # Advance past 429 window -> unthrottled.
    now[0] += 20.0
    bp_clear = sup.evaluate_backpressure()
    assert bp_clear["throttled"] is False
    assert bp_clear["backoff_sec"] == 0.0


# ---------------------------------------------------------------------------
# 4. Workspace-scoped orphan reaper preserves active L0/L1, reaps terminal L2/L3
# ---------------------------------------------------------------------------
def test_orphan_reaper_integration_preserves_l0_l1(tmp_path: Path, monkeypatch: Any) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    # Active L0 and L1 cards (protected)
    (shifts_dir / "l0_active.json").write_text(
        json.dumps({"conversation_id": "cid-l0", "level": "L0", "status": "active"}),
        encoding="utf-8",
    )
    (shifts_dir / "l1_active.json").write_text(
        json.dumps({"conversation_id": "cid-l1", "level": "L1", "status": "active"}),
        encoding="utf-8",
    )
    # Terminal L2 card (should be reaped)
    (shifts_dir / "l2_done.json").write_text(
        json.dumps({"conversation_id": "cid-l2-done", "level": "L2", "retired": True, "status": "retired"}),
        encoding="utf-8",
    )
    # Orphaned L3 child of retired L2 (should be reaped)
    (shifts_dir / "l3_orphan.json").write_text(
        json.dumps({
            "conversation_id": "cid-l3-orphan",
            "level": "L3",
            "parent_conversation_id": "cid-l2-done",
            "status": "active",
        }),
        encoding="utf-8",
    )

    pinned_calls: list[tuple[str, bool, bool]] = []

    (shifts_dir / "unknown.json").write_text(
        json.dumps({"conversation_id": "cid-unknown", "level": "L3", "retired": True}),
        encoding="utf-8",
    )

    class _FakeOrgBus:
        @staticmethod
        def get_conv_state(cid: str) -> str:
            return "UNKNOWN" if cid == "cid-unknown" else "IDLE"

        @staticmethod
        def _apply_conversation_pin(cid: str, *, pinned: bool, archived: bool) -> None:
            pinned_calls.append((cid, pinned, archived))

    import fractalpus.bus.reap_orphans as _reap_orphans

    monkeypatch.setattr(_reap_orphans, "resolve_org_bus", lambda _mod=None: _FakeOrgBus())

    sup = AutopilotDaemonSupervisor(repo_dir=tmp_path, shifts_dir=shifts_dir)
    receipt = sup._dispatch_subsystem("orphan_reaper", dry_run=False, now_ts=time.time(), force=True)

    assert receipt.ok is True
    assert receipt.summary["skipped_unknown"] == ["cid-unknown"]
    reaped_cids = {item["conversation_id"] for item in receipt.summary.get("reaped", [])}
    assert reaped_cids == {"cid-l2-done", "cid-l3-orphan"}
    assert "cid-l0" not in reaped_cids
    assert "cid-l1" not in reaped_cids
    assert {c[0] for c in pinned_calls} == {"cid-l2-done", "cid-l3-orphan"}


# ---------------------------------------------------------------------------
# 5. Real autopilot actions append valid Merkle provenance entries
# ---------------------------------------------------------------------------
def test_merkle_provenance_recorded_on_live_autopilot_actions(tmp_path: Path) -> None:
    # 5a. MergeTrainDaemonV2 live merge
    pr_payload = [
        {
            "number": 101,
            "title": "feat: clean disjoint PR",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"}],
            "headRefName": "feat/clean-pr",
            "files": [{"path": "fractalpus/demo.py"}],
            "createdAt": "2026-01-01T00:00:00Z",
            "body": "",
        }
    ]

    def _mt_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "list"]:
            return _completed(cmd, stdout=json.dumps(pr_payload))
        if cmd[:3] == ["gh", "pr", "merge"]:
            return _completed(cmd, stdout="Merged PR #101")
        if cmd[:3] == ["git", "worktree", "list"]:
            return _completed(cmd, stdout="")
        return _completed(cmd)

    mt = MergeTrainDaemonV2(repo_dir=tmp_path, dry_run=False, runner=_mt_runner)
    mt_cycle = mt.run_once()
    assert mt_cycle.merged_prs == [101]

    # 5b. HeartbeatSupervisorDaemon live rescue action
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    card_path = shifts_dir / "stalled.json"
    card_path.write_text(
        json.dumps({"cid": "cid-stalled-1", "role": "L2", "status": "active", "branch": "feat/stalled"}),
        encoding="utf-8",
    )
    old_ts = 1000.0
    os.utime(card_path, (old_ts, old_ts))

    hb_gov = DynamicResourceGovernor(
        repo_root=tmp_path,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 10.0,
        worktree_probe=lambda: 1,
        clock=lambda: 1500.0,
    )
    hb = HeartbeatSupervisorDaemon(
        repo_root=tmp_path,
        shifts_dir=shifts_dir,
        brain_dir=tmp_path / "brain_empty",
        dry_run=False,
        use_jev=False,
        governor=hb_gov,
        subprocess_runner=lambda cmd: _completed(cmd, stdout="ok"),
        active_process_checker=lambda _wt: False,
        clock=lambda: 1500.0,  # 500s silent > 240s rescue_sec
    )
    hb_res_1 = hb.run_once()
    assert any(a.get("action") == "nudge" for a in hb_res_1.get("actions", []))
    hb_res_2 = hb.run_once()
    assert any(a.get("action") == "rescue_and_retire" for a in hb_res_2.get("actions", []))

    # 5c. CITriageSniperV2 live triage dispatch
    ci_prs = [
        {
            "number": 202,
            "headRefName": "feat/failing-ci",
            "headRefOid": "deadbeef1234",
            "url": "https://github.com/org/repo/pull/202",
            "title": "fix: failing test",
            "statusCheckRollup": [
                {
                    "name": "pytest",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/999/job/888",
                }
            ],
        }
    ]

    def _ci_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "list"]:
            return _completed(cmd, stdout=json.dumps(ci_prs))
        if cmd[:3] == ["gh", "run", "view"]:
            return _completed(cmd, stdout="FAILED tests/test_demo.py::test_x - AssertionError")
        return _completed(cmd, stdout="ok")

    ci = CITriageSniperV2(
        repo_root=tmp_path,
        dry_run=False,
        use_jev=False,
        subprocess_runner=_ci_runner,
        clock=lambda: 2000.0,
    )
    ci_res = ci.run_once()
    assert any(a.get("action") == "dispatch_ci_triage_sniper" for a in ci_res.get("actions", []))

    # Verify offline Merkle ledger integrity
    ledger_path = tmp_path / ".ops" / "merkle_provenance.jsonl"
    assert ledger_path.is_file()
    audit = verify_ledger_file(ledger_path)
    assert audit.valid is True, f"Merkle audit failed: {audit}"
    assert audit.entry_count >= 3


# ---------------------------------------------------------------------------
# 6. Optional phase4_semantic_gate.verify_ast_merge lazy hook
# ---------------------------------------------------------------------------
def test_optional_semantic_gate_hook_absent_and_blocking(tmp_path: Path, monkeypatch: Any) -> None:
    pr_payload = [
        {
            "number": 303,
            "title": "feat: semantic gate check",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"}],
            "headRefName": "feat/sem-gate",
            "files": [{"path": "fractalpus/sem.py"}],
            "createdAt": "2026-01-01T00:00:00Z",
            "body": "",
        }
    ]

    def _runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "list"]:
            return _completed(cmd, stdout=json.dumps(pr_payload))
        if cmd[:3] == ["gh", "pr", "merge"]:
            return _completed(cmd, stdout="Merged PR #303")
        if cmd[:3] == ["git", "worktree", "list"]:
            return _completed(cmd, stdout="")
        return _completed(cmd)

    # 6a. Absent module -> gracefully skipped, merge proceeds.
    monkeypatch.setitem(sys.modules, "fractalpus.autopilot.phase4_semantic_gate", None)
    mt_absent = MergeTrainDaemonV2(repo_dir=tmp_path, dry_run=False, runner=_runner)
    res_absent = mt_absent.run_once()
    assert res_absent.merged_prs == [303]

    # 6b. Present module returning failure -> blocks merge.
    fake_gate = types.ModuleType("fractalpus.autopilot.phase4_semantic_gate")
    fake_gate.verify_ast_merge = lambda **_kwargs: {"ok": False, "reason": "ast_semantic_conflict"}  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.autopilot.phase4_semantic_gate", fake_gate)

    mt_blocked = MergeTrainDaemonV2(repo_dir=tmp_path, dry_run=False, runner=_runner)
    res_blocked = mt_blocked.run_once()
    assert res_blocked.merged_prs == []
    assert any(s.get("number") == 303 for s in res_blocked.skipped_prs) or bool(res_blocked.escalations)


# ---------------------------------------------------------------------------
# 7. Founder Push-Don't-Poll: transcript cancellation, silent IDLE & parent push
# ---------------------------------------------------------------------------
def test_transcript_cancellation_and_parent_push_escalation(tmp_path: Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    brain_dir = tmp_path / "brain"

    # Child 1: PLANNER_RESPONSE: CANCELED
    t1 = shifts_dir / "cid-child-planner" / "transcript.jsonl"
    t1.parent.mkdir(parents=True, exist_ok=True)
    t1.write_text(
        json.dumps({"event": "error", "text": "PLANNER_RESPONSE: CANCELED"}) + "\n",
        encoding="utf-8",
    )
    assert detect_transcript_cancellation(t1)["reason"] == "planner_response_canceled"
    assert detect_transcript_cancellation(t1)["canceled"] is True
    assert detect_transcript_cancellation(t1)["marker"] == "PLANNER_RESPONSE: CANCELED"

    # Child 2: Step was canceled
    t2 = shifts_dir / "cid-child-step" / "transcript.jsonl"
    t2.parent.mkdir(parents=True, exist_ok=True)
    t2.write_text(
        json.dumps({"event": "error", "detail": "Step was canceled by host"}) + "\n",
        encoding="utf-8",
    )
    assert detect_transcript_cancellation(t2)["reason"] == "step_was_canceled"
    assert detect_transcript_cancellation(t2)["canceled"] is True
    assert detect_transcript_cancellation(t2)["marker"] == "Step was canceled"

    # Child 3: silent IDLE (via shift card run_state)
    t3 = shifts_dir / "cid-child-idle" / "transcript.jsonl"
    t3.parent.mkdir(parents=True, exist_ok=True)
    t3.write_text(json.dumps({"event": "heartbeat", "ok": True}) + "\n", encoding="utf-8")

    old_ts = 1000.0
    for p in (t1, t2, t3):
        os.utime(p, (old_ts, old_ts))

    cards = [
        {
            "cid": "cid-child-planner",
            "parent_conversation_id": "cid-parent-l1",
            "role": "L3",
            "status": "active",
            "transcript_path": str(t1),
        },
        {
            "cid": "cid-child-step",
            "parent_conversation_id": "cid-parent-l1",
            "role": "L3",
            "status": "active",
            "transcript_path": str(t2),
        },
        {
            "cid": "cid-child-idle",
            "parent_conversation_id": "cid-parent-l1",
            "role": "L3",
            "status": "active",
            "run_state": "RUN_STATE_IDLE",
            "transcript_path": str(t3),
        },
    ]
    for card in cards:
        cpath = shifts_dir / f"{card['cid']}.json"
        cpath.write_text(json.dumps(card), encoding="utf-8")
        os.utime(cpath, (old_ts, old_ts))

    now = [1150.0]  # 150s silent (>= 120s nudge, < 240s rescue)
    dispatched_pushes: list[tuple[str, dict[str, Any]]] = []
    ran_cmds: list[list[str]] = []

    gov = DynamicResourceGovernor(
        repo_root=tmp_path,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 15.0,
        worktree_probe=lambda: 1,
        clock=lambda: now[0],
    )
    hb = HeartbeatSupervisorDaemon(
        repo_root=tmp_path,
        shifts_dir=shifts_dir,
        brain_dir=brain_dir,
        dry_run=False,
        use_jev=False,
        governor=gov,
        subprocess_runner=lambda cmd: (ran_cmds.append(cmd), _completed(cmd, stdout="ok"))[1],
        active_process_checker=lambda _wt: False,
        parent_push_dispatcher=lambda parent_cid, payload: dispatched_pushes.append((parent_cid, payload)),
        clock=lambda: now[0],
    )

    # Sweep 1 (>= 120s): nudge with cancellation / silent-idle signals
    res_nudge = hb.run_once()
    nudge_by_cid = {a["cid"]: a for a in res_nudge["actions"] if a["action"] == "nudge"}
    expected_cids = {"cid-child-planner", "cid-child-step", "cid-child-idle"}
    assert expected_cids <= set(nudge_by_cid)
    assert len(nudge_by_cid) == len(expected_cids)
    assert nudge_by_cid["cid-child-planner"]["reason"] == "planner_response_canceled"
    assert nudge_by_cid["cid-child-planner"]["canceled"] is True
    assert nudge_by_cid["cid-child-planner"]["marker"] == "PLANNER_RESPONSE: CANCELED"
    assert nudge_by_cid["cid-child-step"]["reason"] == "step_was_canceled"
    assert nudge_by_cid["cid-child-step"]["canceled"] is True
    assert nudge_by_cid["cid-child-step"]["marker"] == "Step was canceled"
    assert nudge_by_cid["cid-child-idle"]["reason"] == "silent_idle"
    assert nudge_by_cid["cid-child-idle"]["idle_silent"] is True
    assert nudge_by_cid["cid-child-idle"]["marker"] == "IDLE"
    assert dispatched_pushes == []

    # Sweep 2 (>= 240s): rescue_and_retire + parent_push_escalation
    now[0] = 1300.0  # 300s silent >= 240s
    res_rescue = hb.run_once()
    rescue_by_cid = {a["cid"]: a for a in res_rescue["actions"] if a["action"] == "rescue_and_retire"}
    assert expected_cids <= set(rescue_by_cid)
    assert len(rescue_by_cid) == len(expected_cids)
    assert len(dispatched_pushes) == 3

    expected_reasons = {
        "cid-child-planner": ("planner_response_canceled", "PLANNER_RESPONSE: CANCELED"),
        "cid-child-step": ("step_was_canceled", "Step was canceled"),
        "cid-child-idle": ("silent_idle", "IDLE"),
    }
    for parent_cid, payload in dispatched_pushes:
        assert parent_cid == "cid-parent-l1"
        child_cid = payload["child_cid"]
        exp_reason, exp_marker = expected_reasons[child_cid]
        assert payload["event"] == "parent_push_escalation"
        assert payload["parent_cid"] == "cid-parent-l1"
        assert payload["reason"] == exp_reason
        assert payload["marker"] == exp_marker
        assert payload["silence_age_sec"] == 300.0
        assert payload["recommended_action"]
        action_esc = rescue_by_cid[child_cid]["parent_push_escalation"]
        assert action_esc["dispatched"] is True
        assert action_esc["parent_cid"] == "cid-parent-l1"
        assert action_esc["reason"] == exp_reason

    # Verify Merkle provenance ledger integrity
    ledger_path = tmp_path / ".ops" / "merkle_provenance.jsonl"
    assert ledger_path.is_file()
    audit = verify_ledger_file(ledger_path)
    assert audit.valid is True, f"Merkle audit failed: {audit}"
    assert audit.entry_count >= 9  # 3 nudges + 3 rescues + 3 parent_push_escalations


# ---------------------------------------------------------------------------
# 8. Rev 43 Comms v2 fail-open router hook in HeartbeatSupervisorDaemon
# ---------------------------------------------------------------------------
def test_heartbeat_comms_v2_router_hook_and_fallback(tmp_path: Path, monkeypatch: Any) -> None:
    def _run_escalation_scenario(
        case_dir: Path,
        *,
        router_module: Any,
    ) -> tuple[dict[str, Any], list[list[str]]]:
        shifts_dir = case_dir / ".ops" / "shifts"
        shifts_dir.mkdir(parents=True, exist_ok=True)
        transcript = shifts_dir / "cid-child-1" / "transcript.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text(
            json.dumps({"event": "error", "text": "PLANNER_RESPONSE: CANCELED"}) + "\n",
            encoding="utf-8",
        )
        old_ts = 1000.0
        os.utime(transcript, (old_ts, old_ts))
        card_path = shifts_dir / "cid-child-1.json"
        card_path.write_text(
            json.dumps(
                {
                    "cid": "cid-child-1",
                    "parent_conversation_id": "cid-parent-l1",
                    "role": "L3",
                    "status": "active",
                    "transcript_path": str(transcript),
                }
            ),
            encoding="utf-8",
        )
        os.utime(card_path, (old_ts, old_ts))

        monkeypatch.setitem(sys.modules, "fractalpus.comms.router", router_module)

        now = [1150.0]
        ran_cmds: list[list[str]] = []
        gov = DynamicResourceGovernor(
            repo_root=case_dir,
            ram_probe=lambda: 32.0,
            cpu_probe=lambda: 15.0,
            worktree_probe=lambda: 1,
            clock=lambda: now[0],
        )
        hb = HeartbeatSupervisorDaemon(
            repo_root=case_dir,
            shifts_dir=shifts_dir,
            brain_dir=case_dir / "brain",
            dry_run=False,
            use_jev=False,
            governor=gov,
            subprocess_runner=lambda cmd: (ran_cmds.append(cmd), _completed(cmd, stdout="ok"))[1],
            active_process_checker=lambda _wt: False,
            clock=lambda: now[0],
        )
        hb.run_once()  # Sweep 1: nudge
        now[0] = 1300.0
        res_rescue = hb.run_once()  # Sweep 2: rescue + parent_push_escalation
        rescue_actions = [a for a in res_rescue["actions"] if a["action"] == "rescue_and_retire"]
        assert len(rescue_actions) == 1
        return rescue_actions[0], ran_cmds

    # 8a. Live Comms v2 send_comms_message present and succeeds -> uses comms_v2 without bus send fallback
    comms_calls: list[dict[str, Any]] = []
    live_router = types.ModuleType("fractalpus.comms.router")

    def _fake_send_comms_message(to: str, kind: str, **kwargs: Any) -> dict[str, Any]:
        comms_calls.append({"to": to, "kind": kind, **kwargs})
        return {"ok": True, "delivery_state": "pushed_live", "pushed_count": 1}

    live_router.send_comms_message = _fake_send_comms_message  # type: ignore[attr-defined]
    action_live, cmds_live = _run_escalation_scenario(
        tmp_path / "case_live_comms", router_module=live_router
    )
    esc_live = action_live["parent_push_escalation"]
    assert esc_live["dispatched"] is True
    assert esc_live["transport"] == "comms_v2"
    assert esc_live["returncode"] == 0
    assert len(comms_calls) == 1
    assert comms_calls[0]["to"] == "cid-parent-l1"
    assert comms_calls[0]["kind"] == "HEARTBEAT_ALERT"
    assert comms_calls[0]["sender_cid"] == "cid-child-1"
    assert comms_calls[0]["sender_role"] == "heartbeat_supervisor"
    assert comms_calls[0]["payload"]["child_cid"] == "cid-child-1"
    assert not any(
        cmd[:3] == ["fractalpus", "bus", "send"] and "cid-parent-l1" in cmd for cmd in cmds_live
    )

    # 8b. Live send_comms_message returns ok=False -> fails open to fractalpus bus send
    non_ok_router = types.ModuleType("fractalpus.comms.router")
    non_ok_router.send_comms_message = lambda *_a, **_kw: {"ok": False, "error": "down"}  # type: ignore[attr-defined]
    action_non_ok, cmds_non_ok = _run_escalation_scenario(
        tmp_path / "case_non_ok", router_module=non_ok_router
    )
    esc_non_ok = action_non_ok["parent_push_escalation"]
    assert esc_non_ok["dispatched"] is True
    assert esc_non_ok["transport"] == "bus_send"
    assert esc_non_ok["returncode"] == 0
    assert any(
        cmd[:3] == ["fractalpus", "bus", "send"] and "cid-parent-l1" in cmd
        for cmd in cmds_non_ok
    )

    # 8c. Legacy send_envelope-only stub present -> uses comms_v2 without bus send fallback
    envelopes: list[dict[str, Any]] = []
    fake_router = types.ModuleType("fractalpus.comms.router")
    fake_router.send_envelope = lambda **kwargs: envelopes.append(kwargs)  # type: ignore[attr-defined]
    action_ok, cmds_ok = _run_escalation_scenario(tmp_path / "case_ok", router_module=fake_router)
    esc_ok = action_ok["parent_push_escalation"]
    assert esc_ok["dispatched"] is True
    assert esc_ok["transport"] == "comms_v2"
    assert esc_ok["returncode"] == 0
    assert len(envelopes) == 1
    assert envelopes[0]["recipient"] == "cid-parent-l1"
    assert envelopes[0]["event"] == "HEARTBEAT_ALERT"
    assert envelopes[0]["payload"]["child_cid"] == "cid-child-1"
    assert not any(
        cmd[:3] == ["fractalpus", "bus", "send"] and "cid-parent-l1" in cmd for cmd in cmds_ok
    )

    # 8d. Comms v2 router missing -> falls back cleanly to fractalpus bus send
    action_missing, cmds_missing = _run_escalation_scenario(
        tmp_path / "case_missing", router_module=None
    )
    esc_missing = action_missing["parent_push_escalation"]
    assert esc_missing["dispatched"] is True
    assert esc_missing["transport"] == "bus_send"
    assert esc_missing["returncode"] == 0
    assert any(
        cmd[:3] == ["fractalpus", "bus", "send"] and "cid-parent-l1" in cmd
        for cmd in cmds_missing
    )

    # 8e. Comms v2 router raises -> fails open and falls back cleanly to fractalpus bus send
    failing_router = types.ModuleType("fractalpus.comms.router")

    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("comms router unavailable")

    failing_router.send_comms_message = _boom  # type: ignore[attr-defined]
    action_err, cmds_err = _run_escalation_scenario(
        tmp_path / "case_err", router_module=failing_router
    )
    esc_err = action_err["parent_push_escalation"]
    assert esc_err["dispatched"] is True
    assert esc_err["transport"] == "bus_send"
    assert esc_err["returncode"] == 0
    assert any(
        cmd[:3] == ["fractalpus", "bus", "send"] and "cid-parent-l1" in cmd for cmd in cmds_err
    )
