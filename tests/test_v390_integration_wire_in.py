"""Real behavioral tests for v3.9.0 Integration Wire-In & Live Heartbeat Hardening (#2280)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
import uuid

import pytest

from fractalpus.autopilot.daemon_supervisor import (
    SUBSYSTEM_NAMES,
    AutopilotDaemonSupervisor,
    _resolve_default_shifts_dir,
)
from fractalpus.autopilot.heartbeat_supervisor import (
    DynamicResourceGovernor,
    HeartbeatSupervisorDaemon,
    _is_card_inactive,
)
from fractalpus.commands import autopilot_cmd
from fractalpus.comms import EnvelopeKind, make_envelope, register_entry, spool_to_inbox
from fractalpus.mcp_server import tools as mcp_tools
from hooks import pcp_recovery_hook, post_tool_use_dispatcher, session_start
from hooks.guards import GuardContext
from hooks.guards.schedule_guard import (
    _BUS_CHILD_WAIT_SCHEDULE_BLOCK_REASON,
    check_bus_child_wait_schedule,
)

WORKTREE_ROOT = Path(__file__).resolve().parent.parent


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def _set_mtime(path: Path, mtime: float) -> None:
    os.utime(path, (mtime, mtime))


# ---------------------------------------------------------------------------
# 1. HeartbeatSupervisorDaemon Historical-Card Storm Guard
# ---------------------------------------------------------------------------


def test_heartbeat_skips_inactive_l0_done_orphan_and_ancient_cards_while_nudging_live_stalled(
    tmp_path: Path,
) -> None:
    now = 1_750_000_000.0
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    brain_dir = tmp_path / "brain"
    brain_dir.mkdir()

    # Inactive cards via every supported marker
    assert _is_card_inactive({"status": "retired"}) is True
    assert _is_card_inactive({"retired": True}) is True
    assert _is_card_inactive({"archived": True}) is True
    assert _is_card_inactive({"done": True}) is True
    assert _is_card_inactive({"active": False}) is True
    assert _is_card_inactive({"retired_utc": "2026-12-25T10:00:00Z"}) is True
    assert _is_card_inactive({"title": "[SHIFT-ENDED] Old L1"}) is True
    assert _is_card_inactive({"status": "active", "title": "Live L2"}) is False

    _write_json(shifts_dir / "retired.json", {"cid": "cid-retired", "retired": True, "level": "L2"})
    _write_json(shifts_dir / "archived.json", {"cid": "cid-archived", "archived": True, "level": "L2"})
    _write_json(
        shifts_dir / "retired_utc.json",
        {"cid": "cid-retired-utc", "retired_utc": "2026-12-25T00:00:00Z", "level": "L2"},
    )
    _write_json(
        shifts_dir / "shift_ended.json",
        {"cid": "cid-shift-ended", "title": "[SHIFT-ENDED] Finished lane", "level": "L1"},
    )

    # Child whose parent is [SHIFT-ENDED] must also be skipped
    _write_json(
        shifts_dir / "orphan_child.json",
        {
            "cid": "cid-orphan-child",
            "parent_conversation_id": "cid-shift-ended",
            "level": "L2",
            "title": "Child of ended parent",
        },
    )

    # L0 orchestrator must NEVER be nudged or retired
    l0_card = _write_json(
        shifts_dir / "l0_active.json",
        {"cid": "cid-l0", "level": "L0", "title": "Pinned L0"},
    )
    _set_mtime(l0_card, now - 500.0)

    # Done via done_sentinel on disk
    sentinel_file = tmp_path / "run1" / "DONE.json"
    _write_json(sentinel_file, {"status": "done"})
    _write_json(
        shifts_dir / "done_sentinel.json",
        {"cid": "cid-done-sentinel", "level": "L2", "done_sentinel": str(sentinel_file)},
    )

    # Done via output_dir/DONE.json on disk
    out_dir = tmp_path / "run2"
    _write_json(out_dir / "DONE.json", {"status": "done"})
    _write_json(
        shifts_dir / "done_outdir.json",
        {"cid": "cid-done-outdir", "level": "L2", "output_dir": str(out_dir)},
    )

    # Ancient historical card (age > max_watch_age_sec=3600)
    ancient_card = _write_json(
        shifts_dir / "ancient.json",
        {"cid": "cid-ancient", "level": "L2", "title": "Ancient historical card"},
    )
    _set_mtime(ancient_card, now - 20_000.0)

    # Live stalled L2 card (nudge_sec <= age <= max_watch_age_sec)
    live_card = _write_json(
        shifts_dir / "live_stalled.json",
        {
            "cid": "cid-live-stalled",
            "parent_cid": "cid-l0",
            "level": "L2",
            "title": "Live stalled L2",
        },
    )
    _set_mtime(live_card, now - 180.0)

    recorded_cmds: list[list[str]] = []
    escalations: list[tuple[str, dict[str, Any]]] = []

    def _runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    current_time = [now]
    gov = DynamicResourceGovernor(
        repo_root=tmp_path,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 15.0,
        worktree_probe=lambda: 2,
        clock=lambda: current_time[0],
    )
    daemon = HeartbeatSupervisorDaemon(
        repo_root=tmp_path,
        shifts_dir=shifts_dir,
        brain_dir=brain_dir,
        nudge_sec=120,
        rescue_sec=240,
        max_watch_age_sec=3600.0,
        dry_run=False,
        use_jev=False,
        governor=gov,
        subprocess_runner=_runner,
        active_process_checker=lambda _wt: False,
        parent_push_dispatcher=lambda pcid, payload: escalations.append((pcid, payload)),
        clock=lambda: current_time[0],
    )

    # Pass 1: only cid-live-stalled is nudged; cid-ancient is counted in skipped_stale_history
    res1 = daemon.run_once()
    assert res1["ok"] is True
    assert res1["scanned_cards"] == 2  # cid-ancient + cid-live-stalled
    assert res1["skipped_stale_history"] == 1
    assert len(res1["actions"]) == 1
    assert res1["actions"][0]["action"] == "nudge"
    assert res1["actions"][0]["cid"] == "cid-live-stalled"

    # Pass 2: advance clock by 120s -> age=300s >= rescue_sec(240s) -> rescue + parent escalation
    current_time[0] = now + 120.0
    res2 = daemon.run_once()
    assert res2["skipped_stale_history"] == 1
    assert len(res2["actions"]) == 1
    assert res2["actions"][0]["action"] == "rescue_and_retire"
    assert res2["actions"][0]["cid"] == "cid-live-stalled"
    assert len(escalations) == 1
    assert escalations[0][0] == "cid-l0"
    assert escalations[0][1]["child_cid"] == "cid-live-stalled"


# ---------------------------------------------------------------------------
# 2. Singleton Subsystem Filter & Configured shifts_dir
# ---------------------------------------------------------------------------


def test_autopilot_subsystem_filter_shifts_dir_resolution_and_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Sibling <repo>-ops/shifts auto-resolution when .ops/shifts is absent
    repo_dir = tmp_path / "MyRepo"
    repo_dir.mkdir()
    ext_shifts = tmp_path / "MyRepo-ops" / "shifts"
    ext_shifts.mkdir(parents=True)
    assert _resolve_default_shifts_dir(repo_dir) == ext_shifts

    # If .ops/shifts has a json file, it wins over sibling
    local_shifts = repo_dir / ".ops" / "shifts"
    _write_json(local_shifts / "card.json", {"cid": "c1", "level": "L2"})
    assert _resolve_default_shifts_dir(repo_dir) == local_shifts

    # Subsystem validation rejects unknown and empty lists
    with pytest.raises(ValueError, match="Unknown autopilot subsystem"):
        AutopilotDaemonSupervisor(repo_dir=repo_dir, subsystems=["heartbeat", "bogus_sub"])
    with pytest.raises(ValueError, match="At least one autopilot subsystem"):
        AutopilotDaemonSupervisor(repo_dir=repo_dir, subsystems=[])

    # Filtered tick runs ONLY heartbeat
    sup = AutopilotDaemonSupervisor(
        repo_dir=repo_dir,
        shifts_dir=ext_shifts,
        subsystems=["heartbeat", "heartbeat"],
    )
    assert sup.active_subsystems == ("heartbeat",)
    assert sup.shifts_dir == ext_shifts

    tick_res = sup.tick(dry_run=True, force_all=True)
    assert "heartbeat" in tick_res["subsystems"]
    assert "merge_train" not in tick_res["subsystems"]
    assert "ci_triage" not in tick_res["subsystems"]
    assert tick_res["subsystems"]["heartbeat"]["ok"] is True

    st = sup.status()
    assert st["active_subsystems"] == ["heartbeat"]
    assert st["shifts_dir"] == str(ext_shifts)

    # CLI tick with --subsystems heartbeat --shifts-dir
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="cmd")
    autopilot_cmd.register_parser(subparsers)

    args_ok = parser.parse_args(
        [
            "autopilot",
            "tick",
            "--repo",
            str(repo_dir),
            "--dry-run",
            "--json",
            "--subsystems",
            "heartbeat",
            "--shifts-dir",
            str(ext_shifts),
        ]
    )
    rc_ok = autopilot_cmd.cmd_autopilot(args_ok)
    assert rc_ok == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert "heartbeat" in out_ok["subsystems"]
    assert "merge_train" not in out_ok["subsystems"]

    # CLI tick with invalid subsystem returns exit code 2
    args_bad = parser.parse_args(
        [
            "autopilot",
            "tick",
            "--repo",
            str(repo_dir),
            "--dry-run",
            "--json",
            "--subsystems",
            "nonexistent",
        ]
    )
    rc_bad = autopilot_cmd.cmd_autopilot(args_bad)
    assert rc_bad == 2
    out_bad = json.loads(capsys.readouterr().out)
    assert out_bad["ok"] is False
    assert "nonexistent" in out_bad["error"]

    # Verify start(background=True) propagates --subsystems and --shifts-dir
    args_start = parser.parse_args(
        [
            "autopilot",
            "start",
            "--repo",
            str(repo_dir),
            "--foreground",
            "--dry-run",
            "--max-ticks",
            "1",
            "--json",
            "--subsystems",
            "heartbeat",
            "--shifts-dir",
            str(ext_shifts),
        ]
    )
    rc_start = autopilot_cmd.cmd_autopilot(args_start)
    assert rc_start == 0
    out_start = json.loads(capsys.readouterr().out)
    assert out_start["active_subsystems"] == ["heartbeat"]
    assert out_start["shifts_dir"] == str(ext_shifts)
    assert "heartbeat" in out_start["last_tick"]["subsystems"]
    assert "merge_train" not in out_start["last_tick"]["subsystems"]
    assert "heartbeat" in SUBSYSTEM_NAMES


# ---------------------------------------------------------------------------
# 3. E7 Comms v2 Stop/PostToolUse Hook Live Wire-In
# ---------------------------------------------------------------------------


def test_post_tool_use_dispatcher_wires_stop_push_hook_and_stays_clean_on_unrelated_tools(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    parent_cid = str(uuid.uuid4())
    child_cid = str(uuid.uuid4())

    # Register @cos so PR_READY / DONE auto-push routes cleanly into .ops/bus_inbox
    register_entry(
        role_key="@cos",
        conversation_id=parent_cid,
        role="chief_of_staff",
        ops_dir=ops_dir,
    )

    # Unrelated tool call must return clean {} (no commsPush noise)
    unrelated_payload = {
        "hook_event_name": "PostToolUse",
        "tool_name": "read_file",
        "tool_input": {"Path": str(tmp_path / "README.md")},
        "cwd": str(tmp_path),
        "conversation_id": child_cid,
    }
    res_unrelated = post_tool_use_dispatcher.dispatch_post_tool_use(unrelated_payload)
    assert "commsPush" not in res_unrelated
    assert res_unrelated == {}

    # Real DONE.json write event triggers _stop_push_hook -> commsPush + spooled inbox receipt
    done_path = tmp_path / "run_out" / "DONE.json"
    _write_json(
        done_path,
        {
            "status": "done",
            "conversation_id": child_cid,
            "parent_conversation_id": parent_cid,
            "summary": "Sniper complete",
        },
    )
    done_payload = {
        "hook_event_name": "PostToolUse",
        "tool_name": "write_file",
        "tool_input": {"Path": str(done_path)},
        "cwd": str(tmp_path),
        "conversation_id": child_cid,
    }
    res_done = post_tool_use_dispatcher.dispatch_post_tool_use(done_payload)
    assert "commsPush" in res_done
    assert res_done["commsPush"]["triggered"] is True
    assert res_done["commsPush"]["ok"] is True

    # Real gh pr create event also triggers Comms v2 PR_READY auto-push
    pr_payload = {
        "hook_event_name": "PostToolUse",
        "tool_name": "run_command",
        "tool_input": {"CommandLine": "gh pr create --title 'Test PR'"},
        "tool_output": "https://github.com/josh-p-dev/Fractalpus/pull/9999\n",
        "cwd": str(tmp_path),
        "conversation_id": child_cid,
    }
    res_pr = post_tool_use_dispatcher.dispatch_post_tool_use(pr_payload)
    assert "commsPush" in res_pr
    assert res_pr["commsPush"]["triggered"] is True
    assert res_pr["commsPush"]["ok"] is True


# ---------------------------------------------------------------------------
# 4. E7 Comms v2 Inbox Auto-Drain + Rev 43 Push-First Copy
# ---------------------------------------------------------------------------


def test_session_start_drains_comms_v2_inbox_and_emits_push_first_guidance(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    cid = str(uuid.uuid4())

    # Active MISSION.json so SessionStart injects live mission context
    _write_json(
        ops_dir / "MISSION.json",
        {
            "status": "active",
            "revision": 43,
            "authorized_by": "test",
            "updated_utc": "2026-12-25T20:00:00Z",
            "scope_repo": str(tmp_path),
            "superseded_by": None,
        },
    )
    (ops_dir / "CURRENT.md").write_text("# Live Board\nAll green.\n", encoding="utf-8")

    # Active bus watch file to verify Rev 43 Push-First Comms v2 copy (no stale bus watch polling)
    _write_json(
        ops_dir / "bus_watches.json",
        {
            "watches": [
                {
                    "id": "watch-1",
                    "conversation_id": str(uuid.uuid4()),
                    "status": "active",
                    "created_ts": time.time(),
                }
            ]
        },
    )

    # Spool a Comms v2 envelope into .ops/bus_inbox/
    env = make_envelope(
        cid,
        EnvelopeKind.PR_READY,
        message="PR #2280 ready for review",
        sender_cid="child-cid-123",
    )
    spool_to_inbox(cid, env, ops_dir=ops_dir)

    resp = session_start.build_session_injection(
        {
            "cwd": str(tmp_path),
            "workspacePaths": [str(tmp_path)],
            "conversationId": cid,
            "hook_event_name": "SessionStart",
        }
    )
    msg = json.dumps(resp)
    assert "[COMMS V2 INBOX]" in msg
    assert "PR #2280 ready for review" in msg
    assert "Rev 43 Push-First Comms v2" in msg
    assert "fractalpus autopilot start --background --subsystems heartbeat" in msg
    assert "fractalpus bus watch --cid" not in msg

    # Verify pcp_recovery_hook emits Rev 43 Push-First Comms v2 copy too
    pcp_watches_block = pcp_recovery_hook._check_bus_watches(
        {"cwd": str(tmp_path), "workspacePaths": [str(tmp_path)]}
    )
    assert "Rev 43 Push-First Comms v2" in pcp_watches_block
    assert "fractalpus autopilot start --background --subsystems heartbeat" in pcp_watches_block
    assert "fractalpus bus watch --cid" not in pcp_watches_block

    # Verify schedule_guard still denies blind schedule() waits on bus children with Rev 43 guidance
    assert "Rev 43 Push-First Comms v2" in _BUS_CHILD_WAIT_SCHEDULE_BLOCK_REASON
    assert "fractalpus autopilot start --background --subsystems heartbeat" in _BUS_CHILD_WAIT_SCHEDULE_BLOCK_REASON
    assert "fractalpus bus watch" not in _BUS_CHILD_WAIT_SCHEDULE_BLOCK_REASON

    ctx = GuardContext(
        tool_name="schedule",
        args={"DurationSeconds": 120, "Prompt": "check child DONE.json"},
        payload={"tool_name": "schedule"},
        level="L1",
        harness="antigravity",
        ws_root=tmp_path,
        topo={},
        velocity_tier="normal",
        forbid_edit_levels={"L0", "L1"},
        law_val="",
        l2_mode="strict",
        sniper_max_files=20,
    )
    decision = check_bus_child_wait_schedule(ctx)
    assert decision is not None
    reason_blob = json.dumps(decision)
    assert "Rev 43 Push-First Comms v2" in reason_blob


# ---------------------------------------------------------------------------
# 5. Auto-Register E7 Comms v2 MCP Tools
# ---------------------------------------------------------------------------


def test_mcp_tools_auto_registers_comms_v2_and_preserves_unregister_isolation(
    tmp_path: Path,
) -> None:
    tool_names = {entry["name"] for entry in mcp_tools.list_tools()}
    assert {"bus_send", "bus_directory", "bus_inbox"}.issubset(tool_names)
    assert mcp_tools.get_tool("bus_send") is not None
    assert mcp_tools.get_tool("bus_directory") is not None
    assert mcp_tools.get_tool("bus_inbox") is not None

    # Live call_tool works directly via tools.py without manual register_comms_tools()
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    res = mcp_tools.call_tool("bus_directory", {"action": "list", "ops_dir": ".ops"}, repo_root=tmp_path)
    assert res["action"] == "list"
    assert "directory" in res

    # unregister_mcp_tool still works cleanly for test isolation
    saved = mcp_tools.get_tool("bus_inbox")
    assert saved is not None
    try:
        assert mcp_tools.unregister_mcp_tool("bus_inbox") is True
        assert mcp_tools.get_tool("bus_inbox") is None
        assert "bus_inbox" not in {entry["name"] for entry in mcp_tools.list_tools()}
    finally:
        mcp_tools._TOOL_REGISTRY["bus_inbox"] = saved


# ---------------------------------------------------------------------------
# 6. Lazy Single-Module CLI Passthrough
# ---------------------------------------------------------------------------


def test_lazy_single_module_command_loading_avoids_eager_full_discovery() -> None:
    probe_script = """
import json, sys
from fractalpus.commands import get_command_spec, _DISCOVERED_DEFAULT

spec = get_command_spec("bus")
loaded_cmds = sorted(m for m in sys.modules if m.startswith("fractalpus.commands."))
result = {
    "spec_name": spec.name if spec else None,
    "discovered_after_single": _DISCOVERED_DEFAULT,
    "loaded_cmds": loaded_cmds,
}
# Fallback discovery for a non-standard / alias command still succeeds
fallback_spec = get_command_spec("doctor")
result["fallback_name"] = fallback_spec.name if fallback_spec else None
print(json.dumps(result))
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(WORKTREE_ROOT)
    proc = subprocess.run(
        [sys.executable, "-c", probe_script],
        cwd=str(WORKTREE_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["spec_name"] == "bus"
    assert data["discovered_after_single"] is False
    assert "fractalpus.commands.bus_cmd" in data["loaded_cmds"]
    assert "fractalpus.commands.autopilot_cmd" not in data["loaded_cmds"]
    assert "fractalpus.commands.doctor_cmd" not in data["loaded_cmds"]
    assert data["fallback_name"] == "doctor"


# ---------------------------------------------------------------------------
# 7. Autopilot Chaos Suite Wire-In (L1 Addendum)
# ---------------------------------------------------------------------------


def test_autopilot_chaos_suite_runtime_and_cli_dry_run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sup = AutopilotDaemonSupervisor(repo_dir=tmp_path)
    dry_res = sup.run_chaos_suite(dry_run=True)
    assert dry_res["ok"] is True
    assert dry_res["dry_run"] is True
    assert dry_res["total_scenarios"] >= 9
    assert "stalled_worker_heartbeat_rescue" in dry_res["scenarios"]

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="cmd")
    autopilot_cmd.register_parser(subparsers)
    args_chaos = parser.parse_args(
        ["autopilot", "chaos", "--dry-run", "--json", "--repo", str(tmp_path)]
    )
    rc = autopilot_cmd.cmd_autopilot(args_chaos)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["dry_run"] is True
    assert out["total_scenarios"] >= 9

