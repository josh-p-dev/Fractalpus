"""Behavioral + temp-worktree regression tests for RSI tightening fixes:
1. Autopilot `reap_orphans` & `heartbeat_supervisor` premature-reaping safety:
   - Real CLI parser validation of generated `bus send`, `launch-sniper`, and `retire` commands
   - Two-tick failure recovery (failed nudge, failed rescue, timed-out retire)
   - Terminal planner cancellation + confirmed non-running live state gate
   - Pinned L0/L1 protection before supersession, fail-closed missing live state,
     same-sweep rotation grace (iteration-order independent), and accurate
     `HEAD --not --remotes` unpushed-work detection
2. `hooks/guards/pr_verify_gate.py` cross-worktree & explicit `--head` verification:
   - Tracks ONLY preceding shell directory changes (`cd`/`Set-Location`/`Push-Location`/`popd`),
     NOT `git -C` or trailing `cd`
   - Explicit `--head` takes precedence over `cd`, resolves unlinked local branches,
     and fails closed on unverifiable refs
   - Automatic Shift-Left Blood adversarial enforcement before `gh pr create`
3. `scripts/blood_pre_pr_gate.py` Shift-Left Blood Adversarial Pre-PR Gate:
   - Individual finding assertions for all defect classes (`@unsafe`, escaped Windows paths,
     multiline C `default: return 0;`, `*_tests.blood`, comment-only assertions)
   - Fail-closed invalid `--base` and unreadable inputs with NUL-delimited Git discovery
   - Isolated `--db` passed to every `blood lint` invocation
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import types
from typing import Any

import pytest

from fractalpus.autopilot import heartbeat_supervisor
from fractalpus.autopilot.heartbeat_supervisor import (
    DynamicResourceGovernor,
    HeartbeatSupervisorDaemon,
    detect_transcript_cancellation,
)
from fractalpus.bus import reap_orphans
from fractalpus.bus.launch import register_launch_commands
from fractalpus.bus.retire import register_retire_commands
from fractalpus.bus.send import register_subcommands as register_send_subcommands
from fractalpus.comms.envelope import CommsEnvelopeV1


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


def _set_git_index_mtime(repo_or_wt: Path, epoch: float) -> None:
    """Explicitly set `.git/index` mtime for both regular repos and linked worktrees."""
    git_entry = repo_or_wt / ".git"
    if git_entry.is_dir():
        idx = git_entry / "index"
    else:
        raw = git_entry.read_text(encoding="utf-8").strip()
        assert raw.lower().startswith("gitdir:")
        gd = Path(raw.split(":", 1)[1].strip())
        if not gd.is_absolute():
            gd = (repo_or_wt / gd).resolve()
        idx = gd / "index"
    if idx.is_file():
        os.utime(idx, (epoch, epoch))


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


def _build_real_bus_parser() -> argparse.ArgumentParser:
    """Register all three production commands emitted by the supervisor."""
    parser = argparse.ArgumentParser(prog="fractalpus bus", allow_abbrev=False)
    sub = parser.add_subparsers(dest="subcmd", required=True)
    register_send_subcommands(sub)
    register_launch_commands(sub)
    register_retire_commands(sub)
    return parser


# ---------------------------------------------------------------------------
# 1. Autopilot reap_orphans safety invariants (P1 #5, #6, #7 + P2 #12)
# ---------------------------------------------------------------------------


def test_cs_pin_protects_old_coordinator_worker_and_workspace_orphan(tmp_path: Path) -> None:
    shifts = tmp_path / "shifts"
    for cid, level in (("old", "L0"), ("new", "L0"), ("worker", "L2"), ("control", "L2")):
        _write_json(shifts / f"{cid}.json", {
            "conversation_id": cid, "level": level,
            "launch_utc": _iso_offset(minutes=-5 if cid == "new" else -180),
        })

    def summary(cid: str) -> dict[str, Any]:
        return {
            "id": cid, "workspaceRoot": str(tmp_path),
            "annotations": {"pinned": cid in {"old", "worker", "untracked"}, "title": "[Sniper] task"},
            "state": {"runState": "RUN_STATE_RUNNING" if cid == "new" else "RUN_STATE_IDLE"},
        }

    def call_cs(method: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if method == "ListConversations":
            return {"conversations": [summary(cid) for cid in ("old", "new", "worker", "control", "untracked")]}
        detail = summary(payload["conversationId"])
        if detail["id"] == "old":
            detail["annotations"] = {}  # Pin is only present in ListConversations.
        return {"conversation": detail}

    bus = types.SimpleNamespace(call_cs=call_cs, get_conv_state=lambda cid: "RUNNING" if cid == "new" else "IDLE")
    result = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts), repo_root=str(tmp_path), org_bus_mod=bus, dry_run=True,
    )
    assert [c["conversation_id"] for c in result["would_reap"]] == ["control"]


def test_reap_orphans_shift_rotation_grace_window_protects_children(
    tmp_path: Path,
) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)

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
    assert "child-under-ancient" in reaped_cids


def test_reap_orphans_protects_pinned_l0_missing_live_state_and_same_sweep_grace(
    tmp_path: Path,
) -> None:
    # 1. Pinned older IDLE L0 and its child MUST NOT be reaped when a newer L0 is RUNNING (P1 #5)
    shifts_pinned = tmp_path / "pinned_shifts"
    shifts_pinned.mkdir(parents=True)
    _write_json(
        shifts_pinned / "01_l0_older_pinned.json",
        {
            "conversation_id": "l0-older-pinned",
            "level": "L0",
            "pinned": True,
            "status": "active",
            "launch_utc": _iso_offset(hours=-3),
        },
    )
    _write_json(
        shifts_pinned / "02_l0_newer_running.json",
        {
            "conversation_id": "l0-newer-running",
            "level": "L0",
            "pinned": True,
            "status": "active",
            "launch_utc": _iso_offset(minutes=-5),
        },
    )
    _write_json(
        shifts_pinned / "03_child_of_pinned_l0.json",
        {
            "conversation_id": "child-of-pinned-l0",
            "parent_conversation_id": "l0-older-pinned",
            "level": "L1",
            "launch_utc": _iso_offset(minutes=-20),
        },
    )
    live_pinned = {
        "l0-older-pinned": "IDLE",
        "l0-newer-running": "RUNNING",
        "child-of-pinned-l0": "IDLE",
    }
    res_pinned = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_pinned),
        repo_root=str(tmp_path),
        dry_run=True,
        include_workspace_sweep=False,
        org_bus_mod=types.SimpleNamespace(get_conv_state=lambda cid: live_pinned.get(cid, "UNKNOWN")),
    )
    would_reap_pinned = {c["conversation_id"] for c in res_pinned["would_reap"]}
    assert "l0-older-pinned" not in would_reap_pinned
    assert "child-of-pinned-l0" not in would_reap_pinned

    # 2. Missing live state provider MUST NOT allow archival of children of retired parents (P1 #6)
    shifts_no_cs = tmp_path / "no_cs_shifts"
    shifts_no_cs.mkdir(parents=True)
    _write_json(
        shifts_no_cs / "l1_retired.json",
        {
            "conversation_id": "l1-retired",
            "level": "L1",
            "retired": True,
            "status": "retired",
            "retired_utc": _iso_offset(hours=-4),
        },
    )
    _write_json(
        shifts_no_cs / "l2_child.json",
        {
            "conversation_id": "l2-child-no-cs",
            "parent_conversation_id": "l1-retired",
            "level": "L2",
            "launch_utc": _iso_offset(hours=-3),
        },
    )
    res_no_cs = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_no_cs),
        repo_root=str(tmp_path),
        dry_run=True,
        include_workspace_sweep=False,
        org_bus_mod=types.SimpleNamespace(),  # No get_conv_state or call_cs
    )
    assert res_no_cs["would_reap"] == []
    assert "l2-child-no-cs" in res_no_cs["skipped_unknown"]

    # 3. Same-sweep supersession starts grace at selection time, independent of card order (P1 #7)
    for child_first in (True, False):
        shifts_grace = tmp_path / f"same_sweep_{child_first}"
        shifts_grace.mkdir(parents=True)
        # Put L2 before L1 when child_first=True to verify iteration-order independence.
        l1_name = "03_l1_under_ancient.json" if child_first else "01_l1_under_ancient.json"
        l2_name = "01_l2_under_l1.json" if child_first else "03_l2_under_l1.json"
        _write_json(
            shifts_grace / "00_l0_running.json",
            {
                "conversation_id": "l0-running",
                "level": "L0",
                "pinned": True,
                "launch_utc": _iso_offset(minutes=-2),
            },
        )
        _write_json(
            shifts_grace / "02_l0_unpinned_old.json",
            {
                "conversation_id": "l0-unpinned-old",
                "level": "L0",
                "launch_utc": _iso_offset(hours=-3),
            },
        )
        _write_json(
            shifts_grace / "02b_l0_ancient_retired.json",
            {
                "conversation_id": "l0-ancient-retired",
                "level": "L0",
                "retired": True,
                "status": "retired",
                "retired_utc": _iso_offset(hours=-3),
            },
        )
        _write_json(
            shifts_grace / "04_l1_under_newly_superseded_l0.json",
            {
                "conversation_id": "l1-under-new-sup",
                "parent_conversation_id": "l0-unpinned-old",
                "level": "L1",
                "launch_utc": _iso_offset(hours=-2),
            },
        )
        _write_json(
            shifts_grace / l1_name,
            {
                "conversation_id": "l1-under-ancient",
                "parent_conversation_id": "l0-ancient-retired",
                "level": "L1",
                "launch_utc": _iso_offset(hours=-2),
            },
        )
        _write_json(
            shifts_grace / l2_name,
            {
                "conversation_id": "l2-under-l1",
                "parent_conversation_id": "l1-under-ancient",
                "level": "L2",
                "launch_utc": _iso_offset(minutes=-20),
            },
        )
        live_same = {
            "l0-running": "RUNNING",
            "l0-unpinned-old": "IDLE",
            "l0-ancient-retired": "IDLE",
            "l1-under-new-sup": "IDLE",
            "l1-under-ancient": "IDLE",
            "l2-under-l1": "IDLE",
        }
        res_same = reap_orphans.sweep_orphans(
            shifts_dir=str(shifts_grace),
            repo_root=str(tmp_path),
            dry_run=True,
            shift_rotation_grace_seconds=900.0,
            include_workspace_sweep=False,
            org_bus_mod=types.SimpleNamespace(get_conv_state=lambda cid: live_same.get(cid, "UNKNOWN")),
        )
        would_same = {c["conversation_id"] for c in res_same["would_reap"]}
        assert "l0-unpinned-old" in would_same
        assert "l1-under-ancient" in would_same
        # Children of newly superseded parents MUST enter rotation grace on this sweep!
        assert "l1-under-new-sup" not in would_same
        assert "l1-under-new-sup" in res_same["skipped_rotation_grace"]
        assert "l2-under-l1" not in would_same
        assert "l2-under-l1" in res_same["skipped_rotation_grace"]


def test_reap_orphans_never_reaps_unknown_run_state_or_cos_or_dirty_worktree(
    tmp_path: Path,
) -> None:
    primary1, dirty_wt = _init_temp_git_repo_with_worktree(tmp_path / "r1", "feat/dirty-sniper")
    (dirty_wt / "wip_change.txt").write_text("in-progress work\n", encoding="utf-8")

    primary2, unpushed_wt = _init_temp_git_repo_with_worktree(
        tmp_path / "r2", "feat/unpushed-sniper"
    )
    (unpushed_wt / "committed.txt").write_text("unpushed commit\n", encoding="utf-8")
    _git(unpushed_wt, "add", "committed.txt")
    _git(unpushed_wt, "commit", "-m", "local unpushed work")

    # P2 #12: A pushed feature branch + an unrelated unpushed commit on ANOTHER branch
    # MUST NOT falsely protect a clean worktree!
    primary3, pushed_wt = _init_temp_git_repo_with_worktree(tmp_path / "r3", "feat/pushed-sniper")
    (pushed_wt / "pushed.txt").write_text("already pushed\n", encoding="utf-8")
    _git(pushed_wt, "add", "pushed.txt")
    _git(pushed_wt, "commit", "-m", "pushed feature commit")
    _git(pushed_wt, "push", "-u", "origin", "feat/pushed-sniper")
    # Add an unrelated unpushed commit on primary3's `main` branch
    (primary3 / "unrelated.txt").write_text("unrelated branch work\n", encoding="utf-8")
    _git(primary3, "add", "unrelated.txt")
    _git(primary3, "commit", "-m", "unrelated unpushed commit on main")

    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)

    cards = [
        {
            "conversation_id": "l0-live",
            "level": "L0",
            "pinned": True,
            "launch_utc": _iso_offset(hours=-1),
        },
        {
            "conversation_id": "sniper-unknown",
            "level": "L2",
            "parent_conversation_id": "l0-live",
            "launch_utc": _iso_offset(hours=-5),
        },
        {
            "conversation_id": "sniper-idle-35m",
            "level": "L2",
            "parent_conversation_id": "l0-live",
            "launch_utc": _iso_offset(minutes=-35),
        },
        {
            "conversation_id": "cos-2-lane",
            "level": "L2",
            "role": "chief_of_staff",
            "slot": "@cos-2",
            "parent_conversation_id": "l0-live",
            "launch_utc": _iso_offset(hours=-4),
        },
        {
            "conversation_id": "sniper-dirty-wt",
            "level": "L2",
            "parent_conversation_id": "l0-live",
            "worktree": str(dirty_wt),
            "launch_utc": _iso_offset(minutes=-150),
        },
        {
            "conversation_id": "sniper-unpushed-wt",
            "level": "L2",
            "parent_conversation_id": "l0-live",
            "worktree": str(unpushed_wt),
            "launch_utc": _iso_offset(minutes=-150),
        },
        {
            "conversation_id": "sniper-pushed-wt",
            "level": "L2",
            "parent_conversation_id": "l0-live",
            "worktree": str(pushed_wt),
            "launch_utc": _iso_offset(minutes=-150),
        },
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
        "sniper-pushed-wt": "IDLE",
        "sniper-truly-dead": "IDLE",
    }

    def _fake_call_cs(method: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if method == "GetConversation":
            cid = payload["conversationId"]
            return {"conversation": {
                "id": cid, "annotations": {"pinned": False},
                "state": {"runState": "RUN_STATE_" + live_states.get(cid, "UNKNOWN")},
            }}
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
    assert reaped_cids == {"sniper-truly-dead", "sniper-pushed-wt"}
    assert "sniper-unknown" in res["skipped_unknown"]
    assert "ws-unknown-orphan" not in reaped_cids
    assert "sniper-idle-35m" not in reaped_cids
    assert "cos-2-lane" not in reaped_cids
    assert "sniper-dirty-wt" in res["skipped_dirty_worktree"]
    assert "sniper-unpushed-wt" in res["skipped_dirty_worktree"]
    assert "sniper-pushed-wt" not in res["skipped_dirty_worktree"]


# ---------------------------------------------------------------------------
# 2. HeartbeatSupervisorDaemon real-parser, cancellation & two-tick recovery
# ---------------------------------------------------------------------------


@pytest.fixture
def stalled_lane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> types.SimpleNamespace:
    """A real indexed PCP card and checkout, with only CS and bus dispatch simulated."""
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    from scripts.pcp_engine import mint_shift_card

    now = datetime.now(timezone.utc).timestamp()
    shifts = tmp_path / "shifts"
    wt = tmp_path / "checkout"
    wt.mkdir()
    _git(wt, "init", "-b", "main")
    (wt / "task.py").write_text("result = 1\n", encoding="utf-8")
    _git(wt, "add", "task.py")
    _git(wt, "-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-m", "base")
    _git(wt, "update-ref", "refs/remotes/origin/main", "HEAD")
    _set_git_index_mtime(wt, now - 500)
    card, [path] = mint_shift_card(
        conversation_id="worker", level="L2", role="sniper", workspace_root=wt,
        ticket_issue=2585, shifts_dir=shifts, strict_index=True,
    )
    transcript = tmp_path / "worker.jsonl"
    transcript.write_text('{"event":"turn","text":"working"}\n', encoding="utf-8")
    os.utime(transcript, (now - 300, now - 300))
    card.update(updated_utc=_iso_offset(hours=-3), transcript_path=str(transcript), sniper_files=["task.py"])
    _write_json(path, card)
    state = tmp_path / "state.json"
    _write_json(state, {"lanes": {"worker": {"nudged_at": now - 180}}})
    lane = types.SimpleNamespace(
        now=now, wt=wt, state=state, transcript=transcript, live="IDLE", commands=[], archived=[],
    )
    parser = _build_real_bus_parser()

    def dispatch(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        parsed = parser.parse_args(cmd[2:])
        lane.commands.append(parsed.subcmd)
        if parsed.subcmd == "launch-sniper":
            lane.launch = parsed
            if getattr(lane, "on_launch", None):
                lane.on_launch()
        if parsed.subcmd == "retire" and lane.commands.count("retire") == 1:
            raise subprocess.TimeoutExpired(cmd, 60)
        return subprocess.CompletedProcess(cmd, 0)

    bus = types.SimpleNamespace(
        get_conv_state=lambda cid: lane.live,
        _apply_conversation_pin=lambda cid, **kwargs: lane.archived.append(cid),
    )
    lane.sweep = lambda: reap_orphans.sweep_orphans(
        shifts_dir=str(shifts), repo_root=str(tmp_path), org_bus_mod=bus,
        include_workspace_sweep=False, dry_run=False,
    )
    lane.daemon = HeartbeatSupervisorDaemon(
        repo_root=tmp_path, shifts_dir=shifts, state_path=state, events_path=tmp_path / "events.jsonl",
        governor=DynamicResourceGovernor(
            repo_root=tmp_path, ram_probe=lambda: 32.0, cpu_probe=lambda: 10.0,
            worktree_probe=lambda: 1, clock=lambda: lane.now,
        ),
        use_jev=False, subprocess_runner=dispatch, active_process_checker=lambda wt: False,
        live_state_checker=lambda cid: lane.live, clock=lambda: lane.now,
    )
    return lane


def test_recovery_ends_replacement_authorization(stalled_lane: types.SimpleNamespace) -> None:
    lane = stalled_lane
    lane.daemon.run_once()
    assert lane.commands == ["launch-sniper", "retire"]
    assert Path(lane.launch.repo_root) == lane.wt and lane.launch.standalone_issue == "2585"
    lane.live = "RUNNING"
    lane.now += 10
    lane.daemon.run_once()
    assert "rescue_dispatched_at" not in json.loads(lane.state.read_text())["lanes"]["worker"]
    lane.live = "IDLE"
    os.utime(lane.transcript, (lane.now, lane.now))
    lane.daemon.run_once()
    lane.now += 150
    lane.daemon.run_once()
    lane.now += 150
    lane.daemon.run_once()
    assert lane.commands == ["launch-sniper", "retire", "send", "launch-sniper", "retire"]


def test_live_confirmation_and_activity_during_launch(stalled_lane: types.SimpleNamespace) -> None:
    lane = stalled_lane

    def unavailable(cid: str) -> str:
        raise ConnectionError(cid)

    lane.daemon.live_state_checker = unavailable
    lane.daemon.run_once()
    lane.daemon.live_state_checker = lambda cid: lane.live
    for lane.live in ("", "UNKNOWN", "STARTING"):
        lane.daemon.run_once()
    assert not lane.commands
    lane.live = "IDLE"
    lane.on_launch = lambda: os.utime(lane.transcript, (lane.now, lane.now))
    lane.daemon.run_once()
    assert lane.commands == ["launch-sniper"]
    assert "rescue_dispatched_at" not in json.loads(lane.state.read_text())["lanes"]["worker"]


def test_running_during_launch_prevents_retire(stalled_lane: types.SimpleNamespace) -> None:
    lane = stalled_lane
    lane.on_launch = lambda: setattr(lane, "live", "RUNNING")
    lane.daemon.run_once()
    assert lane.commands == ["launch-sniper"]
    assert not (lane.state.parent / ".ops" / "autopilot" / "reap_audit.jsonl").exists()


def test_both_reapers_defer_on_git_errors_and_recheck_after_probe(
    stalled_lane: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane = stalled_lane
    original = subprocess.run
    probes = []

    def intercept(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "git" and probe in cmd:
            probes.append(probe)
            if failure == "resumed":
                lane.live = "RUNNING"
            elif failure == "transcript":
                os.utime(lane.transcript, (lane.now, lane.now))
            elif failure == "timeout":
                raise subprocess.TimeoutExpired(cmd, 15)
            elif failure == "oserror":
                raise OSError("git unavailable")
            else:
                return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="invalid HEAD")
        return original(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", intercept)
    for probe, failure in (
        ("status", "oserror"), ("log", "timeout"), ("log", "exit"),
        ("status", "transcript"), ("status", "resumed"),
    ):
        lane.live = "IDLE"
        os.utime(lane.transcript, (lane.now - 7500, lane.now - 7500))
        probes.clear()
        lane.sweep()
        assert probes and not lane.archived
        lane.live = "IDLE"
        os.utime(lane.transcript, (lane.now - 300, lane.now - 300))
        probes.clear()
        lane.daemon.run_once()
        assert probes and not lane.commands
        if failure == "transcript":
            # Recovery starts a new stall. Advance through the nudge before probing again.
            os.utime(lane.transcript, (lane.now - 300, lane.now - 300))
            lane.daemon.run_once()
            assert lane.commands == ["send"]
            lane.commands.clear()


@pytest.mark.parametrize("executable", ["blood", "codex", "rustc", "cl", "link", "powershell", "pwsh", "cmd"])
def test_worktree_process_detection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, executable: str) -> None:
    workspace = tmp_path / "lane"
    info = {"name": executable.upper() + ".exe", "cwd": str(tmp_path), "cmdline": [executable]}
    process = types.SimpleNamespace(info=info)
    monkeypatch.setattr(
        heartbeat_supervisor, "psutil", types.SimpleNamespace(process_iter=lambda attrs: [process])
    )
    assert not heartbeat_supervisor._has_active_worktree_subprocess(workspace)
    info["cwd"] = str(workspace / "src")
    assert heartbeat_supervisor._has_active_worktree_subprocess(workspace)
    info["cwd"] = str(tmp_path)
    info["cmdline"].append(str(workspace / "src"))
    assert heartbeat_supervisor._has_active_worktree_subprocess(workspace)


def test_heartbeat_supervisor_real_parsers_cancellation_and_two_tick_recovery(
    tmp_path: Path,
) -> None:
    now = [1_800_000_000.0]

    _, dirty_wt = _init_temp_git_repo_with_worktree(tmp_path / "r_dirty", "feat/hb-dirty")
    (dirty_wt / "active_edit.py").write_text("x = 1\n", encoding="utf-8")
    os.utime(dirty_wt / "active_edit.py", (now[0] - 10, now[0] - 10))
    _set_git_index_mtime(dirty_wt, now[0] - 500)

    primary_clean, clean_wt = _init_temp_git_repo_with_worktree(
        tmp_path / "r_clean", "feat/hb-clean"
    )
    # Also add an unpushed commit on primary_clean's `main` to verify P2 #12 doesn't
    # falsely protect clean_wt.
    (primary_clean / "other_branch.txt").write_text("other\n", encoding="utf-8")
    _git(primary_clean, "add", "other_branch.txt")
    _git(primary_clean, "commit", "-m", "unrelated unpushed commit")
    _set_git_index_mtime(clean_wt, now[0] - 500)

    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)

    # Historical Step was canceled followed by a subsequent turn -> NOT canceled!
    hist_transcript = tmp_path / "hist_canceled.jsonl"
    hist_transcript.write_text(
        json.dumps({"event": "err", "text": "Step was canceled"})
        + "\n"
        + json.dumps({"event": "turn", "text": "recovered and kept working"})
        + "\n",
        encoding="utf-8",
    )
    os.utime(hist_transcript, (now[0] - 300, now[0] - 300))
    sig_hist = detect_transcript_cancellation(hist_transcript)
    assert sig_hist["canceled"] is False
    assert sig_hist["terminal_planner_canceled"] is False

    hist_transcript.write_text(
        json.dumps({"event": "turn", "role": "assistant", "text": "Investigating PLANNER_RESPONSE: CANCELED"}),
        encoding="utf-8",
    )
    os.utime(hist_transcript, (now[0] - 300, now[0] - 300))
    assert not detect_transcript_cancellation(hist_transcript)["terminal_planner_canceled"]

    # Terminal PLANNER_RESPONSE: CANCELED transcript
    term_transcript = tmp_path / "term_canceled.jsonl"
    term_transcript.write_text(
        json.dumps({"event": "turn", "text": "working"})
        + "\n"
        + json.dumps({"event": "err", "text": "PLANNER_RESPONSE: CANCELED"})
        + "\n",
        encoding="utf-8",
    )
    os.utime(term_transcript, (now[0] - 300, now[0] - 300))
    sig_term = detect_transcript_cancellation(term_transcript)
    assert sig_term["canceled"] is True
    assert sig_term["terminal_planner_canceled"] is True

    cards = [
        {
            "conversation_id": "lane-unknown",
            "level": "L2",
            "run_state": "UNKNOWN",
            "last_activity_epoch": now[0] - 300,
        },
        {
            "conversation_id": "lane-dirty",
            "level": "L2",
            "worktree": str(dirty_wt),
            "last_activity_epoch": now[0] - 300,
        },
        {
            "conversation_id": "lane-live-running",
            "level": "L2",
            "last_activity_epoch": now[0] - 300,
        },
        {
            "conversation_id": "lane-nudge-fail-recover",
            "level": "L2",
            "worktree": str(clean_wt),
            "last_activity_epoch": now[0] - 300,
        },
        {
            "conversation_id": "lane-rescue-fail-recover",
            "level": "L2",
            "worktree": str(clean_wt),
            "sniper_files": ["README.md"],
            "issue": 2585,
            "parent_cid": "parent-l0",
            "last_activity_epoch": now[0] - 300,
        },
        {
            "conversation_id": "lane-retire-timeout-recover",
            "level": "L2",
            "worktree": str(clean_wt),
            "sniper_files": ["README.md"],
            "last_activity_epoch": now[0] - 300,
        },
        {
            "conversation_id": "lane-hist-cancel-no-wt",
            "level": "L2",
            "parent_cid": "parent-l0",
            "transcript_path": str(hist_transcript),
            "last_activity_epoch": now[0] - 300,
        },
        {
            "conversation_id": "lane-term-cancel-unavail-cs",
            "level": "L2",
            "parent_cid": "parent-l0",
            "transcript_path": str(term_transcript),
            "last_activity_epoch": now[0] - 300,
        },
        {
            "conversation_id": "lane-term-cancel-confirmed-idle",
            "level": "L2",
            "parent_cid": "parent-l0",
            "transcript_path": str(term_transcript),
            "last_activity_epoch": now[0] - 300,
        },
    ]
    for c in cards:
        _write_json(shifts_dir / f"{c['conversation_id']}.json", c)

    state_path = tmp_path / ".ops" / "autopilot" / "heartbeat_state.json"
    _write_json(
        state_path,
        {
            "lanes": {
                "lane-unknown": {"nudged_at": now[0] - 200},
                "lane-dirty": {"nudged_at": now[0] - 200},
                "lane-rescue-fail-recover": {"nudged_at": now[0] - 200},
                "lane-retire-timeout-recover": {"nudged_at": now[0] - 200},
                "lane-hist-cancel-no-wt": {"nudged_at": now[0] - 200},
                "lane-term-cancel-unavail-cs": {"nudged_at": now[0] - 200},
                "lane-term-cancel-confirmed-idle": {"nudged_at": now[0] - 200},
            }
        },
    )

    bus_parser = _build_real_bus_parser()
    all_cmds: list[list[str]] = []
    nudge_attempts = {"lane-nudge-fail-recover": 0}
    rescue_attempts = {"lane-rescue-fail-recover": 0, "lane-retire-timeout-recover": 0}
    retire_attempts = {"lane-retire-timeout-recover": 0}
    parent_pushes: list[tuple[str, dict[str, Any]]] = []

    def _runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        all_cmds.append(list(cmd))
        # Validate EVERY emitted CLI command against the REAL `fractalpus bus` parser!
        assert cmd[:2] == ["fractalpus", "bus"]
        parsed = bus_parser.parse_args(cmd[2:])
        if parsed.subcmd == "send":
            # Also validate Comms v2 envelope construction (catches missing --kind!)
            env = CommsEnvelopeV1(to=parsed.to, kind=parsed.kind, message=parsed.message)
            assert env.kind.value == "HEARTBEAT_ALERT"
            if parsed.to == "lane-nudge-fail-recover":
                nudge_attempts["lane-nudge-fail-recover"] += 1
                if nudge_attempts["lane-nudge-fail-recover"] == 1:
                    return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="transient error")
        elif parsed.subcmd == "launch-sniper":
            assert Path(parsed.brief_file).is_file()
            assert parsed.sniper_file
            if "lane-rescue-fail-recover" in parsed.title:
                rescue_attempts["lane-rescue-fail-recover"] += 1
                if rescue_attempts["lane-rescue-fail-recover"] == 1:
                    return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="launch failed")
            if "lane-retire-timeout-recover" in parsed.title:
                rescue_attempts["lane-retire-timeout-recover"] += 1
        elif parsed.subcmd == "retire":
            assert parsed.archive and not parsed.recursive
            if parsed.conversation_id == "lane-retire-timeout-recover":
                retire_attempts["lane-retire-timeout-recover"] += 1
                if retire_attempts["lane-retire-timeout-recover"] == 1:
                    raise subprocess.TimeoutExpired(cmd=cmd, timeout=60)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    live_map = {
        "lane-unknown": "UNKNOWN",
        "lane-dirty": "IDLE",
        "lane-live-running": "RUNNING",
        "lane-nudge-fail-recover": "IDLE",
        "lane-rescue-fail-recover": "IDLE",
        "lane-retire-timeout-recover": "IDLE",
        "lane-hist-cancel-no-wt": "IDLE",
        "lane-term-cancel-unavail-cs": "",  # Unavailable live state!
        "lane-term-cancel-confirmed-idle": "IDLE",
    }

    gov = DynamicResourceGovernor(
        repo_root=tmp_path,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 10.0,
        worktree_probe=lambda: 1,
        clock=lambda: now[0],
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
        clock=lambda: now[0],
    )

    # --- TICK 1 ---
    s1 = daemon.run_once()
    assert s1["ok"] is True
    by1 = {ev["cid"]: ev for ev in s1["actions"] if "cid" in ev}
    assert by1["lane-unknown"]["action"] == "skip_unknown_run_state"
    assert by1["lane-dirty"]["action"] == "skip_dirty_worktree"
    assert by1["lane-live-running"]["action"] == "skip_live_running"

    # Failed nudge MUST NOT advance lane to nudged_at (P1 #4)
    assert by1["lane-nudge-fail-recover"]["action"] == "nudge"
    assert by1["lane-nudge-fail-recover"]["returncode"] == 2

    # Failed rescue MUST NOT retire or stamp rescued_at (P1 #4)
    assert by1["lane-rescue-fail-recover"]["rescue_returncode"] == 2
    assert by1["lane-rescue-fail-recover"]["retire_skipped"] is True

    # Timed-out retire MUST record rescue_dispatched_at but NOT rescued_at (P1 #4)
    assert by1["lane-retire-timeout-recover"]["rescue_returncode"] == 0
    assert by1["lane-retire-timeout-recover"]["retire_returncode"] == 124

    # Historical Step was canceled + null worktree MUST NOT retire (P1 #3)
    assert by1["lane-hist-cancel-no-wt"]["rescue_skipped"] is True
    assert by1["lane-hist-cancel-no-wt"]["retire_skipped"] is True

    # Terminal planner cancellation with unavailable live_state ("") MUST NOT retire (P1 #3)
    assert by1["lane-term-cancel-unavail-cs"]["rescue_skipped"] is True
    assert by1["lane-term-cancel-unavail-cs"]["retire_skipped"] is True

    # Terminal planner cancellation + confirmed IDLE live_state MAY retire & audit (P1 #3)
    assert by1["lane-term-cancel-confirmed-idle"]["rescue_skipped"] is True
    assert by1["lane-term-cancel-confirmed-idle"]["retire_skipped"] is False
    assert by1["lane-term-cancel-confirmed-idle"]["retire_returncode"] == 0

    state_after_1 = json.loads(state_path.read_text(encoding="utf-8"))
    assert "nudged_at" not in state_after_1["lanes"]["lane-nudge-fail-recover"]
    assert "rescued_at" not in state_after_1["lanes"]["lane-rescue-fail-recover"]
    assert "rescue_dispatched_at" in state_after_1["lanes"]["lane-retire-timeout-recover"]
    assert "rescued_at" not in state_after_1["lanes"]["lane-retire-timeout-recover"]
    assert "rescued_at" in state_after_1["lanes"]["lane-term-cancel-confirmed-idle"]

    # --- TICK 2 (verify two-tick failure recovery without duplicate launches) ---
    now[0] += 30.0
    s2 = daemon.run_once()
    by2 = {ev["cid"]: ev for ev in s2["actions"] if "cid" in ev}

    # Nudge retries and succeeds on tick 2 (still nudge, NOT rescue!)
    assert by2["lane-nudge-fail-recover"]["action"] == "nudge"
    assert by2["lane-nudge-fail-recover"]["returncode"] == 0
    assert nudge_attempts["lane-nudge-fail-recover"] == 2

    # Rescue retries on tick 2, succeeds, and retires cleanly
    assert by2["lane-rescue-fail-recover"]["rescue_returncode"] == 0
    assert by2["lane-rescue-fail-recover"]["retire_returncode"] == 0
    assert rescue_attempts["lane-rescue-fail-recover"] == 2

    # Timed-out retire retries ONLY retire on tick 2 (NO duplicate launch-sniper!)
    assert by2["lane-retire-timeout-recover"]["rescue_skipped"] is True
    assert by2["lane-retire-timeout-recover"]["retire_returncode"] == 0
    assert rescue_attempts["lane-retire-timeout-recover"] == 1
    assert retire_attempts["lane-retire-timeout-recover"] == 2

    # Confirmed audit log contains all three successfully retired lanes
    audit_path = tmp_path / ".ops" / "autopilot" / "reap_audit.jsonl"
    assert audit_path.is_file()
    audit_cids = {
        json.loads(ln)["cid"]
        for ln in audit_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    }
    assert {
        "lane-term-cancel-confirmed-idle",
        "lane-rescue-fail-recover",
        "lane-retire-timeout-recover",
    }.issubset(audit_cids)


# ---------------------------------------------------------------------------
# 3. hooks/guards/pr_verify_gate.py cross-worktree & explicit --head (P1 #8, #9)
# ---------------------------------------------------------------------------


def test_pr_gate_requires_verified_diff_and_readable_commit_blobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, gate = _load_pr_verify_gate()
    _, wt = _init_temp_git_repo_with_worktree(tmp_path)
    source = wt / "feature.blood"
    source.write_text("fn ok() -> i32 { 1 }\n", encoding="utf-8")
    _git(wt, "add", source.name)
    _git(wt, "commit", "-m", "add clean Blood")
    head = _git(wt, "rev-parse", "HEAD").stdout.strip()

    missing = gate.evaluate_pr_verification_gate(wt, head_ref=head)
    assert missing["blocked"] and "gate_script_missing" in str(missing["block_reasons"])
    scanner = wt / "scripts" / "blood_pre_pr_gate.py"
    scanner.parent.mkdir()
    scanner.write_bytes((Path(__file__).resolve().parents[1] / "scripts" / scanner.name).read_bytes())
    clean = gate.evaluate_pr_verification_gate(wt, head_ref=head)
    assert not clean["blocked"]
    assert clean["checks"]["blood_pre_pr_gate"]["scanned_files"] == [source.name]

    original_run = subprocess.run
    for failure in ("rev-parse", "diff", "show"):
        def fail_git(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
            if failure in cmd and cmd[0] == "git":
                return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="object unavailable")
            return original_run(cmd, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "run", fail_git)
            failed = gate.evaluate_pr_verification_gate(wt, head_ref=head)
        assert failed["blocked"] and f"git {failure}" in str(failed["block_reasons"])
        if failure == "show":
            assert failed["checks"]["blood_pre_pr_gate"]["scanned_files"] == []

    _git(wt, "rm", source.name)
    _git(wt, "commit", "-m", "delete Blood source")
    deleted = gate.evaluate_pr_verification_gate(wt, base_ref=head, head_ref="HEAD")
    assert not deleted["blocked"]
    assert source.name not in deleted["checks"]["blood_pre_pr_gate"].get("scanned_files", [])


def test_pr_verify_gate_resolves_cross_worktree_head_and_enforces_explicit_head(
    tmp_path: Path,
) -> None:
    guards_mod, pr_gate_mod = _load_pr_verify_gate()
    primary, wt = _init_temp_git_repo_with_worktree(tmp_path, "feat/wt-pr-gate")
    other_primary, other_wt = _init_temp_git_repo_with_worktree(
        tmp_path / "other_repo", "feat/other"
    )

    # 1. Preceding shell directory changes ARE tracked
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

    # 2. P1 #8: `git -C <other>` and trailing `cd <other>` MUST NOT change effective checkout!
    assert (
        pr_gate_mod._resolve_pr_target_repo_root(
            f'git -C "{other_wt}" status; gh pr create --title "t" --body "b"',
            primary,
            hook_cwd=wt,
        ).resolve()
        == wt.resolve()
    )
    assert (
        pr_gate_mod._resolve_pr_target_repo_root(
            f'gh pr create --title "t" --body "b"; cd "{other_wt}"',
            primary,
            hook_cwd=wt,
        ).resolve()
        == wt.resolve()
    )
    assert (
        pr_gate_mod._resolve_pr_target_repo_root(
            f'(cd "{other_primary}" && git status); gh pr create --title "t" --body "b"',
            primary,
            hook_cwd=wt,
        ).resolve()
        == wt.resolve()
    )

    # 3. P1 #9: Explicit `--head` MUST override preceding `cd`!
    assert (
        pr_gate_mod._resolve_pr_target_repo_root(
            f'cd "{primary}" && gh pr create --head feat/wt-pr-gate --title "t" --body "b"',
            primary,
        ).resolve()
        == wt.resolve()
    )

    # 4. End-to-end check_pr_verify_gate:
    #    - primary has a blocking immutable-rail mutation on `main`
    #    - linked worktree `wt` has a clean change -> ALLOWED when targeting `wt`
    bad_rail_primary = primary / "fractalpus" / "rsi" / "immutable_rails.py"
    bad_rail_primary.parent.mkdir(parents=True, exist_ok=True)
    bad_rail_primary.write_text("# forbidden mutation on primary\n", encoding="utf-8")
    _git(primary, "add", "fractalpus/rsi/immutable_rails.py")
    _git(primary, "commit", "-m", "bad immutable rail mutation on primary")

    (wt / "notes.md").write_text("clean worktree change\n", encoding="utf-8")
    _git(wt, "add", "notes.md")
    _git(wt, "commit", "-m", "clean change in worktree")

    def _make_ctx(cmd_line: str, cwd_val: Path | None = None) -> Any:
        return guards_mod.GuardContext(
            payload={"cwd": str(cwd_val)} if cwd_val else {},
            ws_root=primary,
            topo={},
            tool_name="run_command",
            args={"CommandLine": cmd_line},
            harness="antigravity",
            level="L2",
            velocity_tier="GREEN",
            forbid_edit_levels=set(),
            law_val="",
            l2_mode="strict",
            sniper_max_files=20,
            is_cmd=True,
            cmd_text=cmd_line,
        )

    assert (
        pr_gate_mod.check_pr_verify_gate(
            _make_ctx(f'Set-Location "{wt}"; gh pr create --title "clean" --body "ok"', wt)
        )
        is None
    )

    # 5. P1 #9: Unlinked local branch with a bad commit MUST be verified via `--head`
    #    even while `wt` has a clean checked-out HEAD!
    _git(primary, "branch", "feat/unlinked-bad", "HEAD")  # points to primary's bad commit
    deny_unlinked = pr_gate_mod.check_pr_verify_gate(
        _make_ctx(
            f'cd "{wt}" && gh pr create --head feat/unlinked-bad --title "bad" --body "bad"',
            wt,
        )
    )
    assert deny_unlinked is not None
    assert "immutable_rails[NC-RAIL-01] target=fractalpus/rsi/immutable_rails.py" in json.dumps(deny_unlinked)

    # 6. P1 #9: Unresolvable `--head` MUST FAIL CLOSED (never fall back to clean checkout HEAD!)
    deny_missing_head = pr_gate_mod.check_pr_verify_gate(
        _make_ctx(
            f'cd "{wt}" && gh pr create --head feat/does-not-exist-999 --title "x" --body "x"',
            wt,
        )
    )
    assert deny_missing_head is not None
    assert "feat/does-not-exist-999" in json.dumps(deny_missing_head)

    for flags, unresolved in (
        ('--title "verify --head feat/wt-pr-gate here" --head missing', "missing"),
        ("--body 'try -H feat/wt-pr-gate' -H missing", "missing"),
        ('--title "verify --base main here" --base=absent', "absent"),
        ("--body 'use -B main' -B absent", "absent"),
        ("--head other:feat/wt-pr-gate", "other"),
    ):
        denial = pr_gate_mod.check_pr_verify_gate(_make_ctx("gh pr create " + flags, wt))
        assert denial is not None and unresolved in json.dumps(denial), flags

    _git(primary, "remote", "set-url", "origin", "git@github.com:team/repo.git")
    for owner, allowed in (("TEAM", True), ("other", False)):
        result = pr_gate_mod.check_pr_verify_gate(_make_ctx(f"gh pr create -H {owner}:feat/wt-pr-gate", wt))
        assert (result is None) == allowed, result

    # 7. Automatic Blood adversarial gate enforcement via `pr_verify_gate`!
    repo_root = Path(__file__).resolve().parent.parent
    gate_src = (repo_root / "scripts" / "blood_pre_pr_gate.py").read_text(encoding="utf-8")
    (wt / "scripts").mkdir(parents=True, exist_ok=True)
    (wt / "scripts" / "blood_pre_pr_gate.py").write_text(gate_src, encoding="utf-8")
    bad_blood = wt / "crates" / "core_logic" / "src" / "bad.blood"
    bad_blood.parent.mkdir(parents=True, exist_ok=True)
    bad_blood.write_text("@unsafe\nfn danger() -> i32 { 0 }\n", encoding="utf-8")
    _git(wt, "add", "crates/core_logic/src/bad.blood")
    _git(wt, "commit", "-m", "add unsafe blood outside ffi")

    bad_blood.write_text("fn safe() -> i32 { 1 }\n", encoding="utf-8")
    deny_blood = pr_gate_mod.check_pr_verify_gate(
        _make_ctx('gh pr create --head feat/wt-pr-gate --title "blood" --body "b"', primary)
    )
    assert deny_blood is not None
    assert "unsafe_outside_ffi" in json.dumps(deny_blood)


# ---------------------------------------------------------------------------
# 4. scripts/blood_pre_pr_gate.py (P1 #10, #11 + P2 #13, #14, #15)
# ---------------------------------------------------------------------------


def test_native_blood_tests_and_lint_flag_conflict(tmp_path: Path) -> None:
    from scripts import blood_pre_pr_gate as gate

    native = tmp_path / "feature_tests.blood"
    native.write_text(
        'test "empty" {}\n'
        'test "trivial" { assert true }\n'
        'test "paren" { assert(true); }\n'
        'test "comment" { /* assert value.ok */ }\n'
        'test "nested" { if ready { assert state.ok } }\n'
        'test "match" { match value { Ok(_) => assert true, Err(_) => assert false } }\n',
        encoding="utf-8",
    )
    report = gate.run_blood_pre_pr_gate(tmp_path, files=[native.name], run_blood_lint=False)
    assert {f["line"] for f in report["findings"] if f["rule_id"] == "tdd_theater"} == {1, 2, 3, 4}
    with pytest.raises(SystemExit) as conflict:
        gate.main(["--repo-root", str(tmp_path), "--require-blood-lint", "--no-blood-lint"])
    assert conflict.value.code == 2


def test_blood_pre_pr_gate_individual_findings_fail_closed_and_db_isolation(
    tmp_path: Path,
) -> None:
    gate_path = Path(__file__).resolve().parent.parent / "scripts" / "blood_pre_pr_gate.py"
    gate = _load_module("blood_pre_pr_gate_under_test", gate_path)

    # 1. Inject EVERY defect class + P2 #13/#14 edge cases and assert INDIVIDUAL findings!
    bad_unsafe = tmp_path / "crates" / "core_logic" / "src" / "lib.blood"
    bad_unsafe.parent.mkdir(parents=True)
    bad_unsafe.write_text(
        "use std.Unsafe;\n@unsafe\nfn run() -> i32 { 0 }\n",
        encoding="utf-8",
    )

    bad_cli = tmp_path / "crates" / "cli" / "src" / "cli_dispatch.blood"
    bad_cli.parent.mkdir(parents=True)
    bad_cli.write_text(
        'fn dispatch(cmd: str) -> i32 {\n    match cmd {\n        "help" => 0,\n        _ => 0,\n    }\n}\n',
        encoding="utf-8",
    )

    bad_c_dispatch = tmp_path / "crates" / "cli" / "src" / "c_router.c"
    bad_c_dispatch.write_text(
        "int route(int cmd) {\n"
        "    switch (cmd) {\n"
        "        case 1: return 1;\n"
        "        default:\n"
        "            return 0;\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    # Dynamic construction keeps this test file public-hygiene clean.
    escaped_win_path = "C:" + "\\\\" + "Users" + "\\\\" + "fixture_dev" + "\\\\" + "repo"
    fake_secret = "ghp_" + "A1B2C3D4E5F6G7H8I9J0K1L2M3"
    bad_paths = tmp_path / "crates" / "core_logic" / "src" / "paths.blood"
    bad_paths.write_text(
        f'const ROOT: str = "{escaped_win_path}";\n'
        f'const TOK: str = "{fake_secret}";\n'
        'fn sanitize_path(p: str) -> bool {\n'
        '    if p.contains("../") {\n'
        "        return false;\n"
        "    }\n"
        "    true\n"
        "}\n",
        encoding="utf-8",
    )

    # P2 #13: `*_tests.blood` naming + comment-only assertions + variable named `verify`
    bad_test = tmp_path / "crates" / "core_logic" / "src" / "feature_tests.blood"
    bad_test.write_text(
        "@test\nfn test_tautology() {\n    assert(true);\n}\n\n"
        "@test\nfn test_comment_fake_assert() {\n"
        "    // assert(x == 1)\n"
        "    let verify = 1;\n"
        "    let check = 2;\n"
        "}\n",
        encoding="utf-8",
    )

    bad_files = [
        "crates/core_logic/src/lib.blood",
        "crates/cli/src/cli_dispatch.blood",
        "crates/cli/src/c_router.c",
        "crates/core_logic/src/paths.blood",
        "crates/core_logic/src/feature_tests.blood",
    ]
    report = gate.run_blood_pre_pr_gate(
        tmp_path,
        files=bad_files,
        run_blood_lint=False,
    )
    assert report["ok"] is False
    assert report["decision"] == "block"

    by_file_rule_line = {(f["file"], f["rule_id"], f["line"]) for f in report["findings"]}
    # Both `std.Unsafe` (line 1) AND `@unsafe` (line 2) individually caught!
    assert ("crates/core_logic/src/lib.blood", "unsafe_outside_ffi", 1) in by_file_rule_line
    assert ("crates/core_logic/src/lib.blood", "unsafe_outside_ffi", 2) in by_file_rule_line
    # Both Blood `_ => 0` AND multiline C `default:\n return 0;` individually caught!
    assert ("crates/cli/src/cli_dispatch.blood", "silent_unknown_verb_fallthrough", 4) in by_file_rule_line
    assert ("crates/cli/src/c_router.c", "silent_unknown_verb_fallthrough", 4) in by_file_rule_line
    # Both escaped Windows path (line 1), secret (line 2), and traversal gap (line 3) individually caught!
    assert ("crates/core_logic/src/paths.blood", "machine_local_path_or_secret", 1) in by_file_rule_line
    assert ("crates/core_logic/src/paths.blood", "machine_local_path_or_secret", 2) in by_file_rule_line
    assert ("crates/core_logic/src/paths.blood", "windows_path_traversal_gap", 3) in by_file_rule_line
    # Both tautology (line 3) AND comment-only test (line 6) in `*_tests.blood` individually caught!
    assert ("crates/core_logic/src/feature_tests.blood", "tdd_theater", 3) in by_file_rule_line
    assert ("crates/core_logic/src/feature_tests.blood", "tdd_theater", 6) in by_file_rule_line

    # 2. P1 #10: Nonexistent `--base` MUST FAIL CLOSED (exit 1, block, git_discovery_error)
    primary_git, _ = _init_temp_git_repo_with_worktree(tmp_path / "git_gate", "feat/blood-gate")
    rc_bad_base = gate.main(
        [
            "--repo-root",
            str(primary_git),
            "--base",
            "refs/heads/nonexistent-base-ref-xyz",
            "--no-blood-lint",
        ]
    )
    assert rc_bad_base == 1
    bad_base_rep = gate.run_blood_pre_pr_gate(
        primary_git,
        base_ref="refs/heads/nonexistent-base-ref-xyz",
        run_blood_lint=False,
    )
    assert bad_base_rep["ok"] is False
    assert bad_base_rep["decision"] == "block"
    assert any(f["rule_id"] == "git_discovery_error" for f in bad_base_rep["findings"])

    # 3. P1 #10: Missing explicit input file MUST FAIL CLOSED (unreadable_input)
    missing_rep = gate.run_blood_pre_pr_gate(
        primary_git,
        files=["crates/missing/nonexistent.blood"],
        run_blood_lint=False,
    )
    assert missing_rep["ok"] is False
    assert any(f["rule_id"] == "unreadable_input" for f in missing_rep["findings"])

    # 4. P1 #11: `blood lint` invocations MUST pass `--db <isolated_db>`
    clean_root = tmp_path / "clean_repo"
    ffi_file = clean_root / "crates" / "sys_ffi" / "src" / "win32.blood"
    ffi_file.parent.mkdir(parents=True)
    ffi_file.write_text("use std.Unsafe;\nfn raw_handle() -> i32 { 42 }\n", encoding="utf-8")
    clean_cli = clean_root / "crates" / "cli" / "src" / "cli_dispatch.blood"
    clean_cli.parent.mkdir(parents=True)
    clean_cli.write_text(
        'fn dispatch(cmd: str) -> i32 {\n    match cmd {\n        "help" => 0,\n        _ => 2,\n    }\n}\n',
        encoding="utf-8",
    )
    clean_path = clean_root / "crates" / "core" / "src" / "path_guard.blood"
    clean_path.parent.mkdir(parents=True)
    clean_path.write_text(
        'fn sanitize_path(p: str) -> bool {\n    let norm = p.replace("\\\\", "/");\n    !norm.contains("../")\n}\n',
        encoding="utf-8",
    )
    clean_test = clean_root / "crates" / "core" / "tests" / "path_guard_tests.blood"
    clean_test.parent.mkdir(parents=True)
    clean_test.write_text(
        "@test\nfn test_rejects_traversal() {\n"
        '    assert_eq(sanitize_path("../etc/passwd"), false);\n'
        '    assert_eq(sanitize_path("a\\\\..\\\\b"), false);\n'
        '    assert_eq(sanitize_path("src/main.blood"), true);\n'
        "}\n",
        encoding="utf-8",
    )

    captured_lint_cmds: list[list[str]] = []
    orig_which = gate.shutil.which
    orig_run = gate.subprocess.run
    try:
        gate.shutil.which = lambda name: "/fake/blood" if name == "blood" else orig_which(name)

        def _fake_lint_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            captured_lint_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        gate.subprocess.run = _fake_lint_run
        explicit_db = tmp_path / "worker_iso" / "lint.db"
        lint_rep = gate.run_blood_pre_pr_gate(
            clean_root,
            files=[
                "crates/sys_ffi/src/win32.blood",
                "crates/cli/src/cli_dispatch.blood",
                "crates/core/src/path_guard.blood",
                "crates/core/tests/path_guard_tests.blood",
            ],
            run_blood_lint=True,
            blood_db=explicit_db,
        )
        assert lint_rep["ok"] is True
        assert lint_rep["blood_lint"]["status"] == "passed"
        assert len(captured_lint_cmds) == 4
        for lcmd in captured_lint_cmds:
            assert "--db" in lcmd
            db_idx = lcmd.index("--db")
            assert Path(lcmd[db_idx + 1]).resolve() == explicit_db.resolve()

        # Also verify auto-allocated isolated temp DB when --blood-db is omitted
        captured_lint_cmds.clear()
        auto_rep = gate.run_blood_pre_pr_gate(
            clean_root,
            files=["crates/core/src/path_guard.blood"],
            run_blood_lint=True,
        )
        assert auto_rep["ok"] is True
        assert len(captured_lint_cmds) == 1
        assert "--db" in captured_lint_cmds[0]
        assert "blood_pre_pr_db_" in captured_lint_cmds[0][captured_lint_cmds[0].index("--db") + 1]
    finally:
        gate.shutil.which = orig_which
        gate.subprocess.run = orig_run

    rc = gate.main(
        [
            "--repo-root",
            str(clean_root),
            "--files",
            "crates/sys_ffi/src/win32.blood",
            "crates/cli/src/cli_dispatch.blood",
            "crates/core/src/path_guard.blood",
            "crates/core/tests/path_guard_tests.blood",
            "--no-blood-lint",
            "--json",
        ]
    )
    assert rc == 0
