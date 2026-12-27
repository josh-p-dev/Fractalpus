"""Lights-out PR factory heartbeat supervisor tests: config-driven shifts_dir & 100-timeline oracle.

Zero mock-only theater: every test serializes real JSON shift cards, real child_manifest
JSON files, real transcript JSONL files with real ``os.utime`` mtimes, and real
``.ops/fractalpus.json`` config files on disk.
"""

from __future__ import annotations

import inspect
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from test_rsi_tighten_reaper_prgate_bloodgate import (
    _init_temp_git_repo_with_worktree,
    _set_git_index_mtime,
)

from fractalpus.autopilot import heartbeat_supervisor as hb_mod
from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
from fractalpus.autopilot.heartbeat_supervisor import (
    DynamicResourceGovernor,
    HeartbeatSupervisorDaemon,
    resolve_default_shifts_dir,
)


def _completed(stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


def _clear_shifts_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isolate config_loader from host env vars and user-level config files."""
    for key in (
        "FRACTALPUS_SHIFTS_DIR",
        "FRACTALPUS_OPS_RUNTIME_DIR",
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_USER_CONFIG",
    ):
        monkeypatch.delenv(key, raising=False)
    # Point user config to a non-existent file so host ~/.fractalpus/config.json cannot interfere.
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "_no_user_config.json"))
    monkeypatch.setenv("FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT", "1")


def _healthy_governor(repo_root: Path, clock_fn: Any) -> DynamicResourceGovernor:
    return DynamicResourceGovernor(
        repo_root=repo_root,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 12.0,
        worktree_probe=lambda: 2,
        clock=clock_fn,
    )


# ---------------------------------------------------------------------------
# TASK 1: shifts_dir Config Resolution Unit & Integration Tests
# ---------------------------------------------------------------------------


def test_configured_paths_shifts_dir_beats_populated_repo_ops_shifts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_shifts_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo"
    (repo / ".ops" / "shifts").mkdir(parents=True)
    # Pre-populate .ops/shifts/stale.json to prove config takes precedence over local heuristic.
    (repo / ".ops" / "shifts" / "stale.json").write_text(
        json.dumps({"cid": "stale-1", "status": "active"}), encoding="utf-8"
    )
    custom_shifts = (tmp_path / "custom-ops" / "shifts").resolve()
    (repo / ".ops" / "fractalpus.json").write_text(
        json.dumps({"paths": {"shifts_dir": str(custom_shifts)}}),
        encoding="utf-8",
    )

    assert resolve_default_shifts_dir(repo) == custom_shifts

    sup = AutopilotDaemonSupervisor(
        repo_dir=repo,
        governor=_healthy_governor(repo, lambda: 1000.0),
        pid_alive_checker=lambda _pid: False,
        clock=lambda: 1000.0,
    )
    assert sup.shifts_dir == custom_shifts
    assert sup.status()["shifts_dir"] == str(custom_shifts)

    hb = HeartbeatSupervisorDaemon(
        repo_root=repo,
        governor=_healthy_governor(repo, lambda: 1000.0),
        clock=lambda: 1000.0,
    )
    assert hb.shifts_dir == custom_shifts


def test_relative_paths_shifts_dir_and_ops_runtime_dir_and_explicit_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_shifts_env(monkeypatch, tmp_path)
    repo = tmp_path / "repo_rel"
    (repo / ".ops").mkdir(parents=True)
    (repo / ".ops" / "fractalpus.json").write_text(
        json.dumps({"paths": {"shifts_dir": "custom_runtime/my_shifts"}}),
        encoding="utf-8",
    )
    expected_rel = (repo / "custom_runtime" / "my_shifts").resolve()
    assert resolve_default_shifts_dir(repo) == expected_rel
    assert HeartbeatSupervisorDaemon(repo_root=repo).shifts_dir == expected_rel

    # Explicit override always wins over config.
    explicit = tmp_path / "explicit_shifts"
    assert HeartbeatSupervisorDaemon(repo_root=repo, shifts_dir=explicit).shifts_dir == explicit
    assert (
        AutopilotDaemonSupervisor(
            repo_dir=repo,
            shifts_dir=explicit,
            governor=_healthy_governor(repo, lambda: 1000.0),
        ).shifts_dir
        == explicit
    )

    # paths.ops_runtime_dir fallback -> <ops_runtime_dir>/shifts
    repo_ops = tmp_path / "repo_ops_rt"
    (repo_ops / ".ops").mkdir(parents=True)
    ops_rt = (tmp_path / "ext_ops_rt").resolve()
    (repo_ops / ".ops" / "fractalpus.json").write_text(
        json.dumps({"paths": {"shifts_dir": "", "ops_runtime_dir": str(ops_rt)}}),
        encoding="utf-8",
    )
    assert resolve_default_shifts_dir(repo_ops) == ops_rt / "shifts"
    assert HeartbeatSupervisorDaemon(repo_root=repo_ops).shifts_dir == ops_rt / "shifts"


def test_unconfigured_repo_fallback_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_shifts_env(monkeypatch, tmp_path)

    # 1. Empty repo with no sibling -> <repo>/.ops/shifts
    repo1 = tmp_path / "alpha"
    repo1.mkdir()
    assert resolve_default_shifts_dir(repo1) == (repo1 / ".ops" / "shifts").resolve()

    # 2. Sibling <repo>-ops/shifts exists -> sibling wins over empty .ops/shifts
    sibling = tmp_path / "alpha-ops" / "shifts"
    sibling.mkdir(parents=True)
    assert resolve_default_shifts_dir(repo1) == sibling.resolve()

    # 3. Populated <repo>/.ops/shifts/*.json wins over sibling when unconfigured
    local_shifts = repo1 / ".ops" / "shifts"
    local_shifts.mkdir(parents=True)
    (local_shifts / "card1.json").write_text(json.dumps({"cid": "c1"}), encoding="utf-8")
    assert resolve_default_shifts_dir(repo1) == local_shifts.resolve()


def test_zero_hardcoded_fractalpus_ops_default_in_heartbeat_supervisor() -> None:
    src = inspect.getsource(hb_mod)
    assert "D:/Fractalpus-ops" not in src
    assert "D:\\Fractalpus-ops" not in src


# ---------------------------------------------------------------------------
# TASK 2 & 3: 100-Timeline Pure-Push Parent-Child Non-Regression Oracle
# ---------------------------------------------------------------------------


def _write_lane(
    shifts_dir: Path,
    brain_dir: Path,
    *,
    cid: str,
    silence_sec: float,
    now: float,
    role: str = "builder",
    level: str = "L2",
    status: str = "active",
    parent_cid: str = "",
    standing_by: bool = False,
    worktree: Path | None = None,
    issue: int | None = None,
    transcript_lines: list[str] | None = None,
    extra_card_fields: dict[str, Any] | None = None,
    write_card: bool = True,
) -> Path:
    shifts_dir.mkdir(parents=True, exist_ok=True)
    log_file = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    lines = transcript_lines if transcript_lines is not None else ['{"event": "turn"}']
    log_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    mtime = now - silence_sec
    os.utime(log_file, (mtime, mtime))

    card_path = shifts_dir / f"{cid}.json"
    if write_card:
        card: dict[str, Any] = {
            "cid": cid,
            "role": role,
            "level": level,
            "status": status,
        }
        if parent_cid:
            card["parent_cid"] = parent_cid
        if standing_by:
            card["standing_by"] = True
        if worktree is not None:
            worktree.mkdir(parents=True, exist_ok=True)
            card["worktree"] = str(worktree)
        if issue is not None:
            card["issue"] = issue
        if extra_card_fields:
            card.update(extra_card_fields)
        card_path.write_text(json.dumps(card), encoding="utf-8")
        os.utime(card_path, (mtime, mtime))
    return card_path


def test_100_timeline_pure_push_parent_child_non_regression_oracle(tmp_path: Path) -> None:
    """100 real-disk timelines: 0 false-reaps of waiting/standing-by parents, 100% leaf rescue."""
    total_timelines = 100
    false_reaps = 0
    false_nudges = 0
    expected_dead_leaves = 0
    nudged_dead_leaves = 0
    rescued_dead_leaves = 0
    escalated_dead_leaves = 0

    base_now = 1_700_050_000.0
    _, clean_wt = _init_temp_git_repo_with_worktree(tmp_path / "clean")
    _set_git_index_mtime(clean_wt, base_now - 500)

    for idx in range(total_timelines):
        tl_root = tmp_path / f"tl_{idx:03d}"
        shifts_dir = tl_root / "shifts"
        brain_dir = tl_root / "brain"
        clock_now = [base_now + idx * 10.0]
        invoked: list[list[str]] = []
        pushes: list[tuple[str, dict[str, Any]]] = []
        active_proc_wts: set[str] = set()

        protected_parents: set[str] = set()
        dead_leaves: dict[str, str] = {}  # leaf_cid -> expected parent_cid

        bucket = idx % 6

        if bucket == 0:
            # Multi-tier L1 -> L2 -> L3 deep tree with silent/IDLE parents (age >= 240s) & active L3 leaf
            p1 = f"l1-{idx}"
            p2 = f"l2-{idx}"
            leaf = f"l3-{idx}"
            protected_parents.update({p1, p2})
            _write_lane(
                shifts_dir, brain_dir, cid=p1, silence_sec=360.0, now=clock_now[0],
                role="coordinator", level="L1",
                transcript_lines=['{"run_state": "RUN_STATE_IDLE"}'],
            )
            _write_lane(
                shifts_dir, brain_dir, cid=p2, silence_sec=300.0, now=clock_now[0],
                role="coordinator", level="L2", parent_cid=p1,
                transcript_lines=['{"run_state": "RUN_STATE_IDLE"}'],
            )
            if idx % 12 == 0:
                wt = tl_root / "wt" / leaf
                active_proc_wts.add(str(wt))
                _write_lane(
                    shifts_dir, brain_dir, cid=leaf, silence_sec=280.0, now=clock_now[0],
                    role="worker", level="L3", parent_cid=p2, worktree=wt,
                )
            else:
                _write_lane(
                    shifts_dir, brain_dir, cid=leaf, silence_sec=30.0, now=clock_now[0],
                    role="worker", level="L3", parent_cid=p2,
                )

        elif bucket == 1:
            # child_manifest-linked active children WITHOUT parent_cid back-links
            p1 = f"l1-manifest-{idx}"
            c1 = f"child-manifest-{idx}"
            protected_parents.add(p1)
            manifest_path = tl_root / "child_manifest.json"
            if idx % 12 == 1:
                # Child has its own shift card (no parent_cid)
                _write_lane(
                    shifts_dir, brain_dir, cid=c1, silence_sec=40.0, now=clock_now[0],
                    role="builder", level="L2",
                )
                manifest_path.write_text(json.dumps({"children": [c1]}), encoding="utf-8")
            else:
                # Manifest-only child (no shift card in shifts_dir, real transcript on disk)
                _write_lane(
                    shifts_dir, brain_dir, cid=c1, silence_sec=20.0, now=clock_now[0],
                    write_card=False,
                )
                manifest_path.write_text(
                    json.dumps([{"cid": c1, "status": "active"}]), encoding="utf-8"
                )
            _write_lane(
                shifts_dir, brain_dir, cid=p1, silence_sec=350.0, now=clock_now[0],
                role="coordinator", level="L1",
                transcript_lines=['{"run_state": "RUN_STATE_IDLE"}'],
                extra_card_fields={"child_manifest": str(manifest_path)},
            )

        elif bucket == 2:
            # waiting_for_children, waiting_on_active_child, standing_by, standby, standing_by=True, cos
            variants = [
                {"role": "coordinator", "status": "waiting_for_children"},
                {"role": "coordinator", "status": "waiting_on_active_child"},
                {"role": "coordinator", "status": "standing_by"},
                {"role": "coordinator", "status": "standby"},
                {"role": "coordinator", "standing_by": True},
                {"role": "chief_of_staff", "status": "active"},
                {"role": "cos", "status": "active"},
            ]
            v = variants[(idx // 6) % len(variants)]
            p1 = f"l1-standby-{idx}"
            protected_parents.add(p1)
            _write_lane(
                shifts_dir, brain_dir, cid=p1, silence_sec=420.0, now=clock_now[0],
                role=str(v.get("role", "coordinator")),
                level="L1",
                status=str(v.get("status", "active")),
                standing_by=bool(v.get("standing_by", False)),
                transcript_lines=['{"run_state": "RUN_STATE_IDLE"}'],
            )

        elif bucket == 3:
            # Multi-child mixed done + active scenarios
            p1 = f"l1-mixed-{idx}"
            c_done = f"child-done-{idx}"
            c_active = f"child-live-{idx}"
            protected_parents.add(p1)
            done_out = tl_root / "out_done"
            done_out.mkdir(parents=True, exist_ok=True)
            (done_out / "DONE.json").write_text('{"status": "ok"}', encoding="utf-8")
            _write_lane(
                shifts_dir, brain_dir, cid=p1, silence_sec=330.0, now=clock_now[0],
                role="coordinator", level="L1",
                extra_card_fields={"children": [{"cid": c_done, "output_dir": str(done_out)}, c_active]},
            )
            _write_lane(
                shifts_dir, brain_dir, cid=c_done, silence_sec=300.0, now=clock_now[0],
                role="builder", level="L2", parent_cid=p1, status="done",
            )
            _write_lane(
                shifts_dir, brain_dir, cid=c_active, silence_sec=35.0, now=clock_now[0],
                role="builder", level="L2", parent_cid=p1, status="active",
            )

        elif bucket == 4:
            # Exact replay of 0c879dae / a8980fb0 false-reap trace
            p1 = "0c879dae"
            c1 = "a8980fb0"
            protected_parents.add(p1)
            wt = tl_root / "wt" / c1
            _write_lane(
                shifts_dir, brain_dir, cid=p1, silence_sec=310.0, now=clock_now[0],
                role="coordinator", level="L1",
                transcript_lines=['{"event": "dispatch", "child": "a8980fb0"}', '{"run_state": "RUN_STATE_IDLE"}'],
            )
            _write_lane(
                shifts_dir, brain_dir, cid=c1, silence_sec=45.0, now=clock_now[0],
                role="builder", level="L2", parent_cid=p1, worktree=wt,
            )

        else:
            # bucket == 5: Injected CANCELED or silent-dead leaves (nudge >= 120s -> rescue + escalate >= 240s)
            p1 = f"l1-esc-parent-{idx}"
            leaf = f"leaf-dead-{idx}"
            dead_leaves[leaf] = p1
            expected_dead_leaves += 1
            mode = (idx // 6) % 3
            if mode == 0:
                lines = ['{"event": "err", "msg": "PLANNER_RESPONSE: CANCELED"}']
            elif mode == 1:
                lines = ['{"event": "err", "msg": "Step was canceled"}']
            else:
                lines = ['{"event": "turn"}']
            _write_lane(
                shifts_dir, brain_dir, cid=leaf, silence_sec=135.0, now=clock_now[0],
                role="builder", level="L2", parent_cid=p1, worktree=clean_wt, issue=2299,
                transcript_lines=lines,
            )

        daemon = HeartbeatSupervisorDaemon(
            repo_root=tl_root,
            shifts_dir=shifts_dir,
            brain_dir=brain_dir,
            nudge_sec=120,
            rescue_sec=240,
            dry_run=False,
            use_jev=False,
            governor=_healthy_governor(tl_root, lambda c=clock_now: c[0]),
            subprocess_runner=lambda cmd, inv=invoked: (inv.append(cmd), _completed())[1],
            active_process_checker=lambda wt, wts=active_proc_wts: bool(wt and str(wt) in wts),
            live_state_checker=lambda _cid: "IDLE",
            parent_push_dispatcher=lambda pcid, payload, ps=pushes: ps.append((pcid, payload)),
            clock=lambda c=clock_now: c[0],
        )

        # Pass 1
        r1 = daemon.run_once()
        actions1 = {a["cid"]: a for a in r1["actions"]}
        for pcid in protected_parents:
            act = actions1.get(pcid, {}).get("action")
            if act == "nudge":
                false_nudges += 1
            if act == "rescue_and_retire":
                false_reaps += 1
        for lcid in dead_leaves:
            if actions1.get(lcid, {}).get("action") == "nudge":
                nudged_dead_leaves += 1

        # Pass 2: advance clock by 125s so dead leaves cross 240s rescue threshold
        clock_now[0] += 125.0
        # Keep live children fresh on pass 2 so parents remain genuinely waiting on active children.
        for card_file in shifts_dir.glob("*.json"):
            data = json.loads(card_file.read_text(encoding="utf-8"))
            cid = str(data.get("cid") or "")
            if cid not in protected_parents and cid not in dead_leaves and data.get("status") != "done":
                tf = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
                if tf.is_file():
                    os.utime(tf, (clock_now[0] - 10.0, clock_now[0] - 10.0))
        # Also refresh manifest-only child transcripts
        if bucket == 1 and idx % 12 != 1:
            tf = brain_dir / f"child-manifest-{idx}" / ".system_generated" / "logs" / "transcript.jsonl"
            if tf.is_file():
                os.utime(tf, (clock_now[0] - 10.0, clock_now[0] - 10.0))

        r2 = daemon.run_once()
        actions2 = {a["cid"]: a for a in r2["actions"]}
        for pcid in protected_parents:
            act = actions2.get(pcid, {}).get("action")
            if act == "nudge":
                false_nudges += 1
            if act == "rescue_and_retire":
                false_reaps += 1
        for lcid, expected_parent in dead_leaves.items():
            if actions2.get(lcid, {}).get("action") == "rescue_and_retire":
                rescued_dead_leaves += 1
            if any(p == expected_parent and pl.get("child_cid") == lcid for p, pl in pushes):
                escalated_dead_leaves += 1

    assert false_reaps == 0, f"Detected {false_reaps} false-reaps of waiting/standing-by parents"
    assert false_nudges == 0, f"Detected {false_nudges} false-nudges of waiting/standing-by parents"
    assert expected_dead_leaves > 0
    assert nudged_dead_leaves == expected_dead_leaves
    assert rescued_dead_leaves == expected_dead_leaves
    assert escalated_dead_leaves == expected_dead_leaves
