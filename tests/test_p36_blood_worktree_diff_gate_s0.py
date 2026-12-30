"""Tests for P36-2 Blood S0 worktree/diff/gate accelerator and Python fallback."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from fractalpus.bus import worktree_pool
from fractalpus.worktree_ops import (
    _acquire_lock,
    _release_lock,
    classify_lockfile_s0,
    classify_worktree_s0,
    find_worktree_diff_s0_binary,
    parse_porcelain_s0,
    select_diff_gates_s0,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _native_available() -> bool:
    return find_worktree_diff_s0_binary(REPO_ROOT) is not None


def test_classify_worktree_s0_protections_and_safe_prune() -> None:
    safe = classify_worktree_s0(
        path="worktrees/old-lane",
        age_hours=48.0,
        stale_hours=24.0,
        use_native=False,
    )
    assert safe == {
        "ok": True,
        "safe_to_prune": True,
        "protected": False,
        "reasons": [],
    }
    if _native_available():
        assert (
            classify_worktree_s0(
                path="worktrees/old-lane",
                age_hours=48.0,
                stale_hours=24.0,
                repo_root=REPO_ROOT,
                use_native=True,
            )
            == safe
        )

    cases = [
        ({"is_main": True}, "main_worktree"),
        ({"is_current": True}, "current_worktree"),
        ({"is_locked": True}, "locked_worktree"),
        ({"is_dirty": True}, "dirty_worktree"),
        ({"is_shift_bound": True}, "active_shift_bound"),
        ({"is_manifest_bound": True}, "manifest_bound"),
        ({"is_active_pool": True}, "active_pool_lane"),
        ({"matches_protect_glob": True}, "protected_glob"),
        ({"has_ambiguity": True}, "ambiguous_state_fail_closed"),
        ({"age_hours": 1.0, "stale_hours": 24.0}, "below_stale_threshold"),
    ]
    for kwargs, expected_reason in cases:
        merged = {"path": "worktrees/lane-x", "age_hours": 48.0, "stale_hours": 24.0, **kwargs}
        py_res = classify_worktree_s0(**merged, use_native=False)
        assert py_res["ok"] is True
        assert py_res["safe_to_prune"] is False
        assert py_res["protected"] is True
        assert expected_reason in py_res["reasons"]
        if _native_available():
            native_res = classify_worktree_s0(**merged, repo_root=REPO_ROOT, use_native=True)
            assert native_res == py_res


def test_classify_lockfile_s0_states_and_parity() -> None:
    cases = [
        ({"exists": False}, "absent", False, "lockfile_absent"),
        (
            {"exists": True, "corrupt": True, "age_seconds": 3600.0, "stale_threshold_seconds": 1800.0},
            "stale",
            True,
            "corrupt_lock_expired",
        ),
        (
            {"exists": True, "corrupt": True, "age_seconds": 10.0, "stale_threshold_seconds": 1800.0},
            "active",
            False,
            "corrupt_lock_recent_fail_closed",
        ),
        ({"exists": True, "pid": 1234, "pid_alive": True}, "active", False, "pid_alive"),
        ({"exists": True, "pid": 1234, "pid_alive": False}, "stale", True, "dead_pid"),
        (
            {"exists": True, "pid": 0, "age_seconds": 3600.0, "stale_threshold_seconds": 1800.0},
            "stale",
            True,
            "no_pid_expired",
        ),
        (
            {"exists": True, "pid": 0, "age_seconds": 5.0, "stale_threshold_seconds": 1800.0},
            "active",
            False,
            "no_pid_recent_fail_closed",
        ),
    ]
    for kwargs, exp_status, exp_stale, exp_reason in cases:
        py_res = classify_lockfile_s0(**kwargs, use_native=False)
        assert py_res == {
            "ok": True,
            "status": exp_status,
            "stale": exp_stale,
            "reason": exp_reason,
        }
        if _native_available():
            native_res = classify_lockfile_s0(**kwargs, repo_root=REPO_ROOT, use_native=True)
            assert native_res == py_res


def test_parse_porcelain_s0_counts_and_parity() -> None:
    clean = parse_porcelain_s0("!! __pycache__/x.pyc\n", use_native=False)
    assert clean == {
        "ok": True,
        "dirty": False,
        "staged_count": 0,
        "modified_count": 0,
        "untracked_count": 0,
        "conflict_count": 0,
        "total_entries": 0,
    }
    if _native_available():
        assert parse_porcelain_s0("!! __pycache__/x.pyc\n", repo_root=REPO_ROOT, use_native=True) == clean

    raw = (
        "M  fractalpus/a.py\n"
        " M fractalpus/b.py\n"
        "MM fractalpus/c.py\n"
        "?? new_file.py\n"
        "UU conflict.py\n"
        "!! ignored.log"
    )
    py_res = parse_porcelain_s0(raw, use_native=False)
    assert py_res == {
        "ok": True,
        "dirty": True,
        "staged_count": 2,
        "modified_count": 2,
        "untracked_count": 1,
        "conflict_count": 1,
        "total_entries": 5,
    }
    if _native_available():
        assert parse_porcelain_s0(raw, repo_root=REPO_ROOT, use_native=True) == py_res


def test_select_diff_gates_s0_order_and_no_file_count_cutoff() -> None:
    paths = [
        ".github/workflows/ci.yml",
        "docs/guide.md",
        "web/app.tsx",
        "crates/core/src/lib.rs",
        "kernels/fast.bld",
        "fractalpus/worktree_ops.py",
    ] + [f"fractalpus/mod_{i}.py" for i in range(400)]

    py_res = select_diff_gates_s0(paths, use_native=False)
    assert py_res == {
        "ok": True,
        "gates": ["python", "blood", "rust", "ts", "docs", "workflow"],
        "file_count": len(paths),
    }
    if _native_available():
        assert select_diff_gates_s0(paths, repo_root=REPO_ROOT, use_native=True) == py_res


def test_acquire_lock_recovers_stale_corrupt_lockfile(tmp_path: Path) -> None:
    lock_path = tmp_path / "fractalpus-worktree-gc.lock"
    lock_path.write_text("{corrupt json", encoding="utf-8")
    old_ts = time.time() - 3600.0
    os.utime(lock_path, (old_ts, old_ts))

    acquired, status = _acquire_lock(lock_path)
    try:
        assert acquired is True
        assert status == "stale_recovered"
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        assert int(data["pid"]) == os.getpid()
    finally:
        _release_lock(lock_path)


def test_cleanup_retired_lanes_skips_dirty_and_removes_clean(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    ops_dir = repo / ".ops"
    ops_dir.mkdir()
    pool_base = tmp_path / "pool"
    pool_base.mkdir()

    def _register_fake_lane(cid: str) -> Path:
        plan = worktree_pool.resolve_worktree_pool_plan(
            repo,
            slot="s1",
            worker_id=cid,
            default_pool_root=pool_base,
            record_telemetry=False,
        )
        wt = Path(plan["worktree_path"])
        wt.mkdir(parents=True, exist_ok=True)
        Path(plan["shared_cargo_target_dir"]).mkdir(parents=True, exist_ok=True)
        Path(plan["blood_db_path"]).parent.mkdir(parents=True, exist_ok=True)
        worktree_pool.register_pool_worktree(
            repo,
            slot="s1",
            conversation_id=cid,
            pool_base=str(plan["selected_writable_base"]),
            worktree_path=wt,
            branch=f"feat/{cid}",
            volume=str(plan.get("selected_volume") or ""),
            cargo_target_dir=str(plan["shared_cargo_target_dir"]),
            blood_cache_dir=str(plan["blood_cache_dir"]),
            blood_db_path=str(plan["blood_db_path"]),
            ops_dir=ops_dir,
        )
        return wt

    dirty_wt = _register_fake_lane("cid-dirty")
    clean_wt = _register_fake_lane("cid-clean")

    def _fake_cmd(cmd: list[str]) -> tuple[int, str, str]:
        if "status" in cmd:
            target = cmd[cmd.index("-C") + 1]
            if Path(target) == dirty_wt:
                return 0, " M fractalpus/dirty.py\n", ""
            return 0, "", ""
        if "remove" in cmd:
            return 0, "", ""
        return 0, "", ""

    res = worktree_pool.cleanup_retired_lanes(
        repo,
        retired_cids=("cid-dirty", "cid-clean"),
        ops_dir=ops_dir,
        dry_run=False,
        run_cmd=_fake_cmd,
        record_telemetry=False,
    )
    assert res["ok"] is True
    assert res["removed_worktrees"] == [str(clean_wt)]
    assert len(res["skipped_worktrees"]) == 1
    assert res["skipped_worktrees"][0]["path"] == str(dirty_wt)
    assert res["skipped_worktrees"][0]["reason"] == "dirty_worktree"
    assert "dirty_worktree" in res["skipped_worktrees"][0]["reasons"]
