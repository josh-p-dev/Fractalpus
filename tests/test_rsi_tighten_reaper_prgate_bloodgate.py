"""Behavioral + temp-worktree regression tests for RSI tightening fixes:
1. Autopilot `reap_orphans` & `heartbeat_supervisor` premature-reaping safety:
   - Shift-rotation grace window (>= 900s / 15 min) via `successor_cid` or recent `retired_utc`
   - `UNKNOWN` / `ERR(...)` run_state fail-safe (never auto-reap)
   - `zombie_stale_idle` >= 120 min default, `@cos-*` / pinned coordinator protection,
     and dirty/unpushed worktree (< 60 min) preservation
   - `heartbeat_supervisor` timeout resilience on `fractalpus bus retire`
2. `hooks/guards/pr_verify_gate.py` cross-worktree HEAD resolution:
   - `cd` / `Set-Location` / `git -C` / `--head <branch>` / hook `cwd`
   - End-to-end verification against real linked git worktrees
3. `scripts/blood_pre_pr_gate.py` Shift-Left Blood Adversarial Pre-PR Gate:
   - Catches all 5 deterministic defect classes with exact `file:line` hints
   - Passes clean Blood crates and quarantined `sys_ffi` crates
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import types
from typing import Any

from fractalpus.autopilot.heartbeat_supervisor import (
    ACTIVE_SUBPROCESS_NAMES,
    DynamicResourceGovernor,
    HeartbeatSupervisorDaemon,
)
from fractalpus.bus import reap_orphans


def _iso_offset(*, seconds: int = 0, minutes: int = 0, hours: int = 0) -> str:
    dt = datetime.now(timezone.utc) + timedelta(
        seconds=seconds, minutes=minutes, hours=hours
    )
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git {args} failed in {cwd}: {proc.stderr}"
    return proc


def _init_temp_git_repo_with_worktree(
    tmp_path: Path, branch_name: str = "feat/wt-test"
) -> tuple[Path, Path]:
    """Create a real git repo with origin/main and a linked git worktree."""
    origin = tmp_path / "origin.git"
    origin.mkdir(parents=True, exist_ok=True)
    _git(origin, "init", "--bare")

    primary = tmp_path / "primary"
    primary.mkdir()
    _git(primary, "init", "-b", "main")
    _git(primary, "config", "user.email", "test@example.com")
    _git(primary, "config", "user.name", "Test Bot")
    (primary / "README.md").write_text("# base\n", encoding="utf-8")
    _git(primary, "add", "README.md")
    _git(primary, "commit", "-m", "initial commit")
    _git(primary, "remote", "add", "origin", str(origin))
    _git(primary, "push", "-u", "origin", "main")

    wt = tmp_path / "wt-feature"
    _git(primary, "worktree", "add", "-b", branch_name, str(wt), "origin/main")
    return primary, wt


def _load_module(name: str, file_path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, str(file_path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_pr_verify_gate() -> tuple[Any, Any]:
    repo_root = Path(__file__).resolve().parent.parent
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    import hooks.guards as guards_mod
    import hooks.guards.pr_verify_gate as pr_gate_mod

    return guards_mod, pr_gate_mod


# ---------------------------------------------------------------------------
# 1. Autopilot reap_orphans + heartbeat_supervisor safety invariants
# ---------------------------------------------------------------------------


def test_reap_orphans_shift_rotation_grace_window_protects_children(
    tmp_path: Path,
) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)

    # Case A: Parent retired 4 seconds ago (within 900s grace) with successor_cid
    _write_json(
        shifts_dir / "l0-s32.json",
        {
            "conversation_id": "l0-s32",
            "level": "L0",
            "retired": True,
            "status": "retired",
            "retired_utc": _iso_offset(seconds=-4),
            "successor_cid": "l0-s33",
            "launch_utc": _iso_offset(hours=-2),
        },
    )
    # Case B: Parent retired 30 seconds ago WITHOUT successor_cid yet (still < 900s)
    _write_json(
        shifts_dir / "l0-recent-no-succ.json",
        {
            "conversation_id": "l0-recent-no-succ",
            "level": "L0",
            "retired": True,
            "status": "retired",
            "retired_utc": _iso_offset(seconds=-30),
            "launch_utc": _iso_offset(hours=-2),
        },
    )
    # Case C: Parent retired 2 hours ago WITHOUT successor_cid (> 900s grace expired)
    _write_json(
        shifts_dir / "l0-ancient.json",
        {
            "conversation_id": "l0-ancient",
            "level": "L0",
            "retired": True,
            "status": "retired",
            "retired_utc": _iso_offset(hours=-2),
            "launch_utc": _iso_offset(hours=-4),
        },
    )
    # Active L0 successor
    _write_json(
        shifts_dir / "l0-s33.json",
        {
            "conversation_id": "l0-s33",
            "level": "L0",
            "status": "active",
            "pinned": True,
            "launch_utc": _iso_offset(seconds=-3),
        },
    )
    # Active children under rotating parents -> MUST BE PROTECTED
    _write_json(
        shifts_dir / "child-under-s32.json",
        {
            "conversation_id": "child-under-s32",
            "parent_conversation_id": "l0-s32",
            "level": "L2",
            "launch_utc": _iso_offset(minutes=-10),
        },
    )
    _write_json(
        shifts_dir / "l1-under-s32.json",
        {
            "conversation_id": "l1-under-s32",
            "parent_conversation_id": "l0-s32",
            "level": "L1",
            "launch_utc": _iso_offset(minutes=-15),
        },
    )
    _write_json(
        shifts_dir / "child-under-recent.json",
        {
            "conversation_id": "child-under-recent",
            "parent_conversation_id": "l0-recent-no-succ",
            "level": "L2",
            "launch_utc": _iso_offset(minutes=-5),
        },
    )
    # Truly orphaned child under ancient retired parent -> SHOULD BE REAPED
    _write_json(
        shifts_dir / "child-under-ancient.json",
        {
            "conversation_id": "child-under-ancient",
            "parent_conversation_id": "l0-ancient",
            "level": "L2",
            "launch_utc": _iso_offset(hours=-3),
        },
    )

    live_states = {
        "l0-s32": "IDLE",
        "l0-recent-no-succ": "IDLE",
        "l0-ancient": "IDLE",
        "l0-s33": "RUNNING",
        "child-under-s32": "IDLE",
        "l1-under-s32": "IDLE",
        "child-under-recent": "IDLE",
        "child-under-ancient": "IDLE",
    }
    pin_calls: list[tuple[str, bool, bool]] = []
    fake_ob = types.SimpleNamespace(
        get_conv_state=lambda cid: live_states.get(cid, "UNKNOWN"),
        _apply_conversation_pin=lambda cid, pinned=False, archived=True, **k: pin_calls.append(
            (cid, bool(pinned), bool(archived))
        ),
    )

    res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        dry_run=False,
        include_workspace_sweep=False,
        org_bus_mod=fake_ob,
    )
    reaped_cids = {r["conversation_id"] for r in res["reaped"]}
    assert "child-under-s32" not in reaped_cids
    assert "l1-under-s32" not in reaped_cids
    assert "child-under-recent" not in reaped_cids
    assert "child-under-s32" in res["skipped_rotation_grace"]
    assert "l1-under-s32" in res["skipped_rotation_grace"]
    assert "child-under-recent" in res["skipped_rotation_grace"]
    # Expired-grace orphan IS reaped
    assert "child-under-ancient" in reaped_cids


def test_reap_orphans_never_reaps_unknown_run_state_or_cos_or_dirty_worktree(
    tmp_path: Path,
) -> None:
    _, dirty_wt = _init_temp_git_repo_with_worktree(tmp_path, "feat/dirty-sniper")
    # Create a fresh uncommitted edit in the worktree (< 60 min old)
    (dirty_wt / "wip_change.txt").write_text("in-progress work\n", encoding="utf-8")

    _, unpushed_wt = _init_temp_git_repo_with_worktree(
        tmp_path / "repo2", "feat/unpushed-sniper"
    )
    (unpushed_wt / "committed.txt").write_text("unpushed commit\n", encoding="utf-8")
    _git(unpushed_wt, "add", "committed.txt")
    _git(unpushed_wt, "commit", "-m", "local unpushed work")

    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)

    cards = [
        # Active L0
        {
            "conversation_id": "l0-live",
            "level": "L0",
            "pinned": True,
            "launch_utc": _iso_offset(hours=-1),
        },
        # UNKNOWN run_state sniper (even 5 hours old!) -> MUST NEVER BE REAPED
        {
            "conversation_id": "sniper-unknown",
            "level": "L2",
            "parent_conversation_id": "l0-live",
            "launch_utc": _iso_offset(hours=-5),
        },
        # IDLE sniper at 35 minutes -> MUST NOT BE REAPED (threshold >= 120 min!)
        {
            "conversation_id": "sniper-idle-35m",
            "level": "L2",
            "parent_conversation_id": "l0-live",
            "launch_utc": _iso_offset(minutes=-35),
        },
        # chief_of_staff (@cos-2) IDLE for 4 hours -> MUST NEVER BE REAPED
        {
            "conversation_id": "cos-2-lane",
            "level": "L2",
            "role": "chief_of_staff",
            "slot": "@cos-2",
            "parent_conversation_id": "l0-live",
            "launch_utc": _iso_offset(hours=-4),
        },
        # IDLE sniper > 120 min WITH dirty worktree -> MUST BE PRESERVED
        {
            "conversation_id": "sniper-dirty-wt",
            "level": "L2",
            "parent_conversation_id": "l0-live",
            "worktree": str(dirty_wt),
            "launch_utc": _iso_offset(minutes=-150),
        },
        # IDLE sniper > 120 min WITH unpushed commit < 60 min old -> MUST BE PRESERVED
        {
            "conversation_id": "sniper-unpushed-wt",
            "level": "L2",
            "parent_conversation_id": "l0-live",
            "worktree": str(unpushed_wt),
            "launch_utc": _iso_offset(minutes=-150),
        },
        # Truly stale IDLE sniper > 120 min with no worktree -> SHOULD BE REAPED
        {
            "conversation_id": "sniper-truly-dead",
            "level": "L2",
            "parent_conversation_id": "l0-live",
            "launch_utc": _iso_offset(minutes=-150),
        },
    ]
    for c in cards:
        _write_json(shifts_dir / f"{c['conversation_id']}.json", c)

    live_states = {
        "l0-live": "RUNNING",
        "sniper-unknown": "UNKNOWN",
        "sniper-idle-35m": "IDLE",
        "cos-2-lane": "IDLE",
        "sniper-dirty-wt": "IDLE",
        "sniper-unpushed-wt": "IDLE",
        "sniper-truly-dead": "IDLE",
    }

    def _fake_call_cs(method: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if method == "ListConversations":
            return {
                "conversations": [
                    {
                        "conversationId": "ws-unknown-orphan",
                        "workspaceRoot": str(tmp_path),
                        "annotations": {"title": "[Sniper] rpc unknown", "archived": False},
                        "state": {"runState": "RUN_STATE_UNKNOWN"},
                    }
                ]
            }
        return {}

    reaped_calls: list[str] = []
    fake_ob = types.SimpleNamespace(
        get_conv_state=lambda cid: live_states.get(cid, "UNKNOWN"),
        call_cs=_fake_call_cs,
        _apply_conversation_pin=lambda cid, pinned=False, archived=True, **k: reaped_calls.append(
            cid
        ),
    )

    res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        dry_run=False,
        include_workspace_sweep=True,
        org_bus_mod=fake_ob,
    )
    reaped_cids = {r["conversation_id"] for r in res["reaped"]}
    assert reaped_cids == {"sniper-truly-dead"}
    assert "sniper-unknown" in res["skipped_unknown"]
    assert "ws-unknown-orphan" not in reaped_cids
    assert "sniper-idle-35m" not in reaped_cids
    assert "cos-2-lane" not in reaped_cids
    assert "sniper-dirty-wt" in res["skipped_dirty_worktree"]
    assert "sniper-unpushed-wt" in res["skipped_dirty_worktree"]


def test_heartbeat_supervisor_protects_unknown_dirty_wt_and_handles_retire_timeout(
    tmp_path: Path,
) -> None:
    _, dirty_wt = _init_temp_git_repo_with_worktree(tmp_path, "feat/hb-dirty")
    (dirty_wt / "active_edit.py").write_text("x = 1\n", encoding="utf-8")

    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)
    now = 1_800_000_000.0
    # Ensure dirty file mtime is fresh relative to fake clock `now`
    os.utime(dirty_wt / "active_edit.py", (now - 10, now - 10))

    # 1. Lane with UNKNOWN run_state (already nudged, past rescue_sec) -> skip_unknown_run_state
    _write_json(
        shifts_dir / "lane-unknown.json",
        {
            "conversation_id": "lane-unknown",
            "level": "L2",
            "run_state": "UNKNOWN",
            "last_activity_epoch": now - 300,
        },
    )
    # 2. Lane with dirty worktree (already nudged, past rescue_sec) -> skip_dirty_worktree
    _write_json(
        shifts_dir / "lane-dirty.json",
        {
            "conversation_id": "lane-dirty",
            "level": "L2",
            "worktree": str(dirty_wt),
            "last_activity_epoch": now - 300,
        },
    )
    # 3. Stalled clean lane (with a clean worktree) whose retire command times out -> must NOT crash
    _, clean_wt = _init_temp_git_repo_with_worktree(tmp_path / "repo_clean", "feat/hb-clean")
    _write_json(
        shifts_dir / "lane-timeout.json",
        {
            "conversation_id": "lane-timeout",
            "level": "L2",
            "worktree": str(clean_wt),
            "last_activity_epoch": now - 300,
        },
    )

    # 4. Lane with live ConversationService runState == RUNNING -> MUST skip_live_running BEFORE nudge!
    _write_json(
        shifts_dir / "lane-live-running.json",
        {
            "conversation_id": "lane-live-running",
            "level": "L2",
            "last_activity_epoch": now - 300,
        },
    )
    # 5. Lane where rescue_cmd FAILS (rc=2) -> MUST NOT run retire_cmd!
    _write_json(
        shifts_dir / "lane-rescue-fails.json",
        {
            "conversation_id": "lane-rescue-fails",
            "level": "L2",
            "worktree": str(clean_wt),
            "last_activity_epoch": now - 300,
        },
    )
    # 6. Lane with null worktree -> MUST skip launch-sniper & skip retire, escalate to parent!
    _write_json(
        shifts_dir / "lane-null-wt.json",
        {
            "conversation_id": "lane-null-wt",
            "level": "L2",
            "parent_cid": "parent-l0",
            "last_activity_epoch": now - 300,
        },
    )
    # 7. Un-nudged IDLE lane -> nudge must use `--to` (NOT broken `--cid`)!
    _write_json(
        shifts_dir / "lane-needs-nudge.json",
        {
            "conversation_id": "lane-needs-nudge",
            "level": "L2",
            "last_activity_epoch": now - 150,
        },
    )
    # 8. Confirmed dead clean lane -> retires and writes reap_audit.jsonl!
    _write_json(
        shifts_dir / "lane-audit-reap.json",
        {
            "conversation_id": "lane-audit-reap",
            "level": "L2",
            "worktree": str(clean_wt),
            "last_activity_epoch": now - 300,
        },
    )

    state_path = tmp_path / ".ops" / "autopilot" / "heartbeat_state.json"
    _write_json(
        state_path,
        {
            "lanes": {
                "lane-unknown": {"nudged_at": now - 200},
                "lane-dirty": {"nudged_at": now - 200},
                "lane-timeout": {"nudged_at": now - 200},
                "lane-rescue-fails": {"nudged_at": now - 200},
                "lane-null-wt": {"nudged_at": now - 200},
                "lane-audit-reap": {"nudged_at": now - 200},
            }
        },
    )

    all_cmds: list[list[str]] = []
    retire_invocations: list[list[str]] = []
    parent_pushes: list[tuple[str, dict[str, Any]]] = []

    def _runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        all_cmds.append(list(cmd))
        if "launch-sniper" in cmd and any("lane-rescue-fails" in arg for arg in cmd):
            return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="launch failed")
        if "retire" in cmd:
            retire_invocations.append(list(cmd))
            if "lane-timeout" in cmd:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=60)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    live_map = {
        "lane-unknown": "UNKNOWN",
        "lane-dirty": "IDLE",
        "lane-timeout": "IDLE",
        "lane-live-running": "RUNNING",
        "lane-rescue-fails": "IDLE",
        "lane-null-wt": "IDLE",
        "lane-needs-nudge": "IDLE",
        "lane-audit-reap": "IDLE",
    }

    gov = DynamicResourceGovernor(
        repo_root=tmp_path,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 10.0,
        worktree_probe=lambda: 1,
        clock=lambda: now,
    )
    daemon = HeartbeatSupervisorDaemon(
        repo_root=tmp_path,
        shifts_dir=shifts_dir,
        state_path=state_path,
        events_path=tmp_path / ".ops" / "autopilot" / "events.jsonl",
        nudge_sec=120,
        rescue_sec=240,
        use_jev=False,
        governor=gov,
        subprocess_runner=_runner,
        active_process_checker=lambda _wt: False,
        live_state_checker=lambda cid: live_map.get(cid, "IDLE"),
        parent_push_dispatcher=lambda pcid, payload: parent_pushes.append((pcid, payload)),
        clock=lambda: now,
    )

    assert {"blood", "codex", "rustc", "cl", "link", "powershell", "pwsh", "cmd"}.issubset(
        ACTIVE_SUBPROCESS_NAMES
    )

    summary = daemon.run_once()
    assert summary["ok"] is True
    by_cid = {ev["cid"]: ev for ev in summary["actions"] if "cid" in ev}
    assert by_cid["lane-unknown"]["action"] == "skip_unknown_run_state"
    assert by_cid["lane-dirty"]["action"] == "skip_dirty_worktree"
    assert by_cid["lane-live-running"]["action"] == "skip_live_running"
    assert by_cid["lane-rescue-fails"]["action"] == "rescue_and_retire"
    assert by_cid["lane-rescue-fails"]["rescue_returncode"] == 2
    assert by_cid["lane-rescue-fails"]["retire_skipped"] is True
    assert not any("lane-rescue-fails" in cmd for cmd in retire_invocations)
    # Null worktree skips launch-sniper and retire, escalates to parent
    assert by_cid["lane-null-wt"]["rescue_skipped"] is True
    assert by_cid["lane-null-wt"]["retire_skipped"] is True
    assert not any("lane-null-wt" in cmd for cmd in retire_invocations)
    assert any(p[0] == "parent-l0" and p[1]["child_cid"] == "lane-null-wt" for p in parent_pushes)
    # Nudge uses `--to` (NOT `--cid`)
    nudge_cmds = [c for c in all_cmds if "send" in c and "lane-needs-nudge" in c]
    assert len(nudge_cmds) == 1
    assert "--to" in nudge_cmds[0] and "--cid" not in nudge_cmds[0]
    # Timeout on retire is caught cleanly
    assert by_cid["lane-timeout"]["action"] == "rescue_and_retire"
    assert by_cid["lane-timeout"]["retire_returncode"] == 124
    # Successful reap writes reap_audit.jsonl
    audit_path = tmp_path / ".ops" / "autopilot" / "reap_audit.jsonl"
    assert audit_path.is_file()
    audit_lines = [json.loads(ln) for ln in audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert any(rec["cid"] == "lane-audit-reap" and rec["retire_returncode"] == 0 for rec in audit_lines)


# ---------------------------------------------------------------------------
# 2. hooks/guards/pr_verify_gate.py cross-worktree HEAD resolution
# ---------------------------------------------------------------------------


def test_pr_verify_gate_resolves_cross_worktree_head_cleanly(tmp_path: Path) -> None:
    guards_mod, pr_gate_mod = _load_pr_verify_gate()
    primary, wt = _init_temp_git_repo_with_worktree(tmp_path, "feat/wt-pr-gate")

    # 1. `Set-Location` / `cd` / `git -C` / `--head` / hook `cwd` resolution
    assert (
        pr_gate_mod._resolve_pr_target_repo_root(
            f'Set-Location "{wt}"; gh pr create --title "t" --body "b"',
            primary,
        ).resolve()
        == wt.resolve()
    )
    assert (
        pr_gate_mod._resolve_pr_target_repo_root(
            f'cd "{wt}" && gh pr create --title "t" --body "b"',
            primary,
        ).resolve()
        == wt.resolve()
    )
    assert (
        pr_gate_mod._resolve_pr_target_repo_root(
            f'git -C "{wt}" status; gh pr create --title "t" --body "b"',
            primary,
        ).resolve()
        == wt.resolve()
    )
    assert (
        pr_gate_mod._resolve_pr_target_repo_root(
            'gh pr create --head feat/wt-pr-gate --title "t" --body "b"',
            primary,
        ).resolve()
        == wt.resolve()
    )
    sub_dir = wt / "nested"
    sub_dir.mkdir()
    assert (
        pr_gate_mod._resolve_pr_target_repo_root(
            'gh pr create --title "t" --body "b"',
            primary,
            hook_cwd=sub_dir,
        ).resolve()
        == wt.resolve()
    )

    # 2. End-to-end check_pr_verify_gate: primary repo has a blocking immutable-rail
    #    mutation, while linked worktree has a clean README diff. `gh pr create` targeting
    #    the linked worktree MUST BE ALLOWED (proves it reads worktree HEAD, not primary HEAD!).
    bad_rail_primary = primary / "fractalpus" / "rsi" / "immutable_rails.py"
    bad_rail_primary.parent.mkdir(parents=True, exist_ok=True)
    bad_rail_primary.write_text("# forbidden mutation on primary\n", encoding="utf-8")
    _git(primary, "add", "fractalpus/rsi/immutable_rails.py")
    _git(primary, "commit", "-m", "bad immutable rail mutation on primary")

    (wt / "notes.md").write_text("clean worktree change\n", encoding="utf-8")
    _git(wt, "add", "notes.md")
    _git(wt, "commit", "-m", "clean change in worktree")

    ctx_wt = guards_mod.GuardContext(
        payload={"cwd": str(wt)},
        ws_root=primary,
        topo={},
        tool_name="run_command",
        args={"CommandLine": f'Set-Location "{wt}"; gh pr create --title "clean" --body "ok"'},
        harness="antigravity",
        level="L2",
        velocity_tier="GREEN",
        forbid_edit_levels=set(),
        law_val="",
        l2_mode="strict",
        sniper_max_files=20,
        is_cmd=True,
        cmd_text=f'Set-Location "{wt}"; gh pr create --title "clean" --body "ok"',
    )
    assert pr_gate_mod.check_pr_verify_gate(ctx_wt) is None

    # 3. Conversely, when the worktree itself has a blocking immutable-rail mutation,
    #    targeting the worktree via `--head feat/wt-pr-gate` MUST BLOCK!
    bad_rail_wt = wt / "fractalpus" / "rsi" / "immutable_rails.py"
    bad_rail_wt.parent.mkdir(parents=True, exist_ok=True)
    bad_rail_wt.write_text("# forbidden mutation in worktree\n", encoding="utf-8")
    _git(wt, "add", "fractalpus/rsi/immutable_rails.py")
    _git(wt, "commit", "-m", "inject immutable rail mutation in worktree")

    ctx_wt_block = guards_mod.GuardContext(
        payload={},
        ws_root=primary,
        topo={},
        tool_name="run_command",
        args={"CommandLine": 'gh pr create --head feat/wt-pr-gate --title "bad" --body "bad"'},
        harness="antigravity",
        level="L2",
        velocity_tier="GREEN",
        forbid_edit_levels=set(),
        law_val="",
        l2_mode="strict",
        sniper_max_files=20,
        is_cmd=True,
        cmd_text='gh pr create --head feat/wt-pr-gate --title "bad" --body "bad"',
    )
    deny = pr_gate_mod.check_pr_verify_gate(ctx_wt_block)
    assert deny is not None
    assert "PR-VERIFY-GATE" in json.dumps(deny)


# ---------------------------------------------------------------------------
# 3. scripts/blood_pre_pr_gate.py Shift-Left Blood Adversarial Pre-PR Gate
# ---------------------------------------------------------------------------


def test_blood_pre_pr_gate_catches_all_five_defect_classes_and_passes_clean_crate(
    tmp_path: Path,
) -> None:
    gate_path = Path(__file__).resolve().parent.parent / "scripts" / "blood_pre_pr_gate.py"
    gate = _load_module("blood_pre_pr_gate_under_test", gate_path)

    # Inject all 5 defect classes into a temp Blood workspace
    bad_unsafe = tmp_path / "crates" / "core_logic" / "src" / "lib.blood"
    bad_unsafe.parent.mkdir(parents=True)
    bad_unsafe.write_text(
        "use std.Unsafe;\nfn run() -> i32 { 0 }\n",
        encoding="utf-8",
    )

    bad_cli = tmp_path / "crates" / "cli" / "src" / "cli_dispatch.blood"
    bad_cli.parent.mkdir(parents=True)
    bad_cli.write_text(
        'fn dispatch(cmd: str) -> i32 {\n    match cmd {\n        "help" => 0,\n        _ => 0,\n    }\n}\n',
        encoding="utf-8",
    )

    # Construct machine-local path & fake token dynamically so this test file stays hygiene-clean
    local_path_sample = "C:" + "\\" + "Users" + "\\" + "fixture_dev" + "\\" + "repo"
    fake_secret = "ghp_" + "A1B2C3D4E5F6G7H8I9J0K1L2M3"
    bad_paths = tmp_path / "crates" / "core_logic" / "src" / "paths.blood"
    bad_paths.write_text(
        f'const ROOT: str = "{local_path_sample}";\n'
        f'const TOK: str = "{fake_secret}";\n'
        'fn sanitize_path(p: str) -> bool {\n'
        '    if p.contains("../") {\n'
        "        return false;\n"
        "    }\n"
        "    true\n"
        "}\n",
        encoding="utf-8",
    )

    bad_test = tmp_path / "crates" / "core_logic" / "tests" / "test_theater.blood"
    bad_test.parent.mkdir(parents=True)
    bad_test.write_text(
        "@test\nfn test_tautology() {\n    assert(true);\n}\n\n"
        "@test\nfn test_empty() {\n    let x = 1 + 1;\n}\n",
        encoding="utf-8",
    )

    bad_files = [
        "crates/core_logic/src/lib.blood",
        "crates/cli/src/cli_dispatch.blood",
        "crates/core_logic/src/paths.blood",
        "crates/core_logic/tests/test_theater.blood",
    ]
    report = gate.run_blood_pre_pr_gate(
        tmp_path,
        files=bad_files,
        run_blood_lint=False,
    )
    assert report["ok"] is False
    assert report["decision"] == "block"
    rule_ids = {f["rule_id"] for f in report["findings"]}
    assert rule_ids == {
        "unsafe_outside_ffi",
        "silent_unknown_verb_fallthrough",
        "machine_local_path_or_secret",
        "tdd_theater",
        "windows_path_traversal_gap",
    }
    # Every finding has exact file and positive line number
    for finding in report["findings"]:
        assert finding["file"]
        assert int(finding["line"]) >= 1
        assert finding["remediation"]

    # Clean Blood crate + quarantined sys_ffi crate MUST PASS with exit code 0
    clean_root = tmp_path / "clean_repo"
    ffi_file = clean_root / "crates" / "sys_ffi" / "src" / "win32.blood"
    ffi_file.parent.mkdir(parents=True)
    ffi_file.write_text(
        "use std.Unsafe;\nfn raw_handle() -> i32 { 42 }\n",
        encoding="utf-8",
    )
    clean_cli = clean_root / "crates" / "cli" / "src" / "cli_dispatch.blood"
    clean_cli.parent.mkdir(parents=True)
    clean_cli.write_text(
        'fn dispatch(cmd: str) -> i32 {\n'
        '    match cmd {\n'
        '        "help" => 0,\n'
        '        _ => 2,\n'
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    clean_path = clean_root / "crates" / "core" / "src" / "path_guard.blood"
    clean_path.parent.mkdir(parents=True)
    clean_path.write_text(
        'fn sanitize_path(p: str) -> bool {\n'
        '    let norm = p.replace("\\\\", "/");\n'
        '    !norm.contains("../")\n'
        "}\n",
        encoding="utf-8",
    )
    clean_test = clean_root / "crates" / "core" / "tests" / "test_path_guard.blood"
    clean_test.parent.mkdir(parents=True)
    clean_test.write_text(
        "@test\nfn test_rejects_traversal() {\n"
        '    assert_eq(sanitize_path("../etc/passwd"), false);\n'
        '    assert_eq(sanitize_path("a\\\\..\\\\b"), false);\n'
        '    assert_eq(sanitize_path("src/main.blood"), true);\n'
        "}\n",
        encoding="utf-8",
    )

    rc = gate.main(
        [
            "--repo-root",
            str(clean_root),
            "--files",
            "crates/sys_ffi/src/win32.blood",
            "crates/cli/src/cli_dispatch.blood",
            "crates/core/src/path_guard.blood",
            "crates/core/tests/test_path_guard.blood",
            "--no-blood-lint",
            "--json",
        ]
    )
    assert rc == 0
