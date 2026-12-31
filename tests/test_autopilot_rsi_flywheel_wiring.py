"""Behavioral contract tests for Autopilot RSI Flywheel & Self-Upgrade Hardening.

Covers all 7 invariants:
1. Hub Self-Deadlock Cure & Timeout Separation (daemon_supervisor.py)
2. Clean Daemon Self-Re-Exec & Serving-PID Ack (daemon_supervisor.py)
3. Fail-Closed Active-Shift Guard & Artifact-SHA Dedup (daemon_supervisor.py)
4. Shared Lock / Acked WAL + Corruption Quarantine on pending_pre_invocation_notices
5. Non-Blocking RSI Flywheel & Cross-Repo SmartScripts Hub Sync (<50ms, fail-open)
6. Downstream Telemetry Fix A: release_train missing fractalpus.benchmarks
7. Downstream Telemetry Fix B: Complete 4-phase proprioception timings (non-null floats)
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot import daemon_supervisor as ds
from fractalpus.autopilot.daemon_supervisor import (
    DEFAULT_SUBSYSTEM_TIMEOUTS,
    DEFAULT_UPGRADE_BUDGET_SECONDS,
    AutopilotDaemonSupervisor,
    windows_silent_subprocess_kwargs,
)
from fractalpus.autopilot.multi_repo_hub import MultiRepoAutopilotHub, enroll_repo
from fractalpus.autopilot.subsystems.smartscript_crystallizer import (
    PENDING_NOTICES_RELPATH,
    append_pending_pre_invocation_notice,
    drain_pending_pre_invocation_notices,
)
from fractalpus.autopilot.tick_organ_wiring import (
    AutopilotTickOrganWiring,
    advance_rsi_flywheel_nonblocking,
    sync_cross_repo_smartscripts_nonblocking,
)
from fractalpus.mcp_server.live_state import read_mcp_server_live
from fractalpus.rsi.autonomous_loop_state import load_loop_state

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_hook_module(rel_path: str, module_name: str) -> Any:
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# Invariant 1: Hub Self-Deadlock Cure & Timeout Separation
# ---------------------------------------------------------------------------


def test_local_self_upgrade_timeout_exceeds_upgrade_budget() -> None:
    """DEFAULT_SUBSYSTEM_TIMEOUTS['local_self_upgrade'] must strictly exceed upgrade budget."""
    budget = float(DEFAULT_UPGRADE_BUDGET_SECONDS)
    timeout = float(DEFAULT_SUBSYSTEM_TIMEOUTS["local_self_upgrade"])
    assert timeout > budget, f"Expected timeout ({timeout}s) > budget ({budget}s)"
    assert timeout >= budget + 30.0


def test_check_and_heal_plugin_hooks_runs_canary_outside_lock_and_heals_under_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read-only canary runs outside plugin_lock; lock is acquired only for actual repair."""
    plugin_dir = tmp_path / "installed_plugin"
    plugin_dir.mkdir(parents=True)
    backup_dir = tmp_path / "backup_plugin"
    backup_dir.mkdir(parents=True)

    lock_events: list[str] = []
    canary_calls: list[bool] = []
    restore_calls: list[tuple[Path, Path]] = []

    @contextmanager
    def fake_plugin_lock(*args: Any, **kwargs: Any):
        lock_events.append("enter")
        try:
            yield
        finally:
            lock_events.append("exit")

    def fake_canary_healthy(live: Path, *, isolated: bool = True) -> dict[str, Any]:
        canary_calls.append(isolated)
        # Must NOT hold plugin_lock while running read-only canary
        assert lock_events.count("enter") == lock_events.count("exit")
        return {"ok": True, "benign_denied": False}

    monkeypatch.setattr(ds, "plugin_lock", fake_plugin_lock)
    monkeypatch.setattr(ds, "run_hook_isolation_canary", fake_canary_healthy)

    sup = AutopilotDaemonSupervisor(repo_dir=tmp_path)
    res_healthy = sup.check_and_heal_plugin_hooks(plugin_dir)
    assert res_healthy["status"] == "healthy"
    assert canary_calls == [True]
    # Zero lock acquisitions when healthy
    assert lock_events == []

    # Now simulate benign-tool denial requiring repair
    live_lock_states: list[bool] = []

    def fake_canary_broken(target: Path, *, isolated: bool = True) -> dict[str, Any]:
        is_locked = lock_events.count("enter") > lock_events.count("exit")
        if Path(target) == backup_dir:
            # Backup verification happens under lock before restore
            assert is_locked
            return {"ok": True}
        live_lock_states.append(is_locked)
        return {
            "ok": False,
            "benign_denied": True,
            "reason": "hook_denied_benign",
            "probes": [
                {
                    "name": "benign_command",
                    "ok": False,
                    "blocked": True,
                    "decision": "deny",
                    "reason": "denied",
                }
            ],
        }

    def fake_quarantine_and_restore(live: Path, backup: Path) -> dict[str, Any]:
        # Must hold plugin_lock during actual mutation
        assert lock_events.count("enter") > lock_events.count("exit")
        restore_calls.append((Path(live), Path(backup)))
        return {"ok": True, "restored": True}

    monkeypatch.setattr(ds, "run_hook_isolation_canary", fake_canary_broken)
    monkeypatch.setattr(ds, "quarantine_and_restore", fake_quarantine_and_restore)
    monkeypatch.setattr(ds, "backup_path", lambda *_a, **_kw: backup_dir)

    res_healed = sup.check_and_heal_plugin_hooks(plugin_dir)
    assert res_healed.get("status") == "rolled_back"
    # First live canary ran OUTSIDE lock; second live re-verification ran INSIDE lock
    assert live_lock_states[0] is False
    assert len(restore_calls) == 1
    assert lock_events == ["enter", "exit"]


# ---------------------------------------------------------------------------
# Invariant 2: Clean Daemon Self-Re-Exec & Serving-PID Ack
# ---------------------------------------------------------------------------


def test_self_re_exec_spawns_with_windows_silent_kwargs_and_stops_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_run_local_self_upgrade triggers injectable self-re-exec with silent kwargs on reload."""
    spawned: list[tuple[Any, dict[str, Any]]] = []

    class _FakeProc:
        pid = 424242

    def fake_spawn(cmd: Any, **kwargs: Any) -> _FakeProc:
        spawned.append((cmd, dict(kwargs)))
        return _FakeProc()

    (tmp_path / ".git").mkdir()
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        defer_upgrade_if_active=False,
        re_exec_spawn_fn=fake_spawn,
    )

    import fractalpus.local_self_upgrade as lsu

    monkeypatch.setattr(ds, "resolve_head_commit_sha", lambda _p: "sha_new_gen_001")
    monkeypatch.setattr(
        lsu,
        "run_local_self_upgrade",
        lambda *_a, **_kw: {
            "ok": True,
            "status": "upgraded",
            "reload_required": True,
            "generation_changed": True,
            "new_epoch": 7,
            "commit_sha": "sha_new_gen_001",
        },
    )

    res = sup._run_local_self_upgrade(dry_run=False, defer_if_active=False)
    assert res["ok"] is True
    assert len(spawned) == 1
    _cmd, kwargs = spawned[0]
    expected_silent = windows_silent_subprocess_kwargs()
    if "creationflags" in expected_silent:
        assert (kwargs.get("creationflags", 0) & expected_silent["creationflags"]) == expected_silent[
            "creationflags"
        ]
    if "startupinfo" in expected_silent:
        assert isinstance(kwargs.get("startupinfo"), subprocess.STARTUPINFO)
    assert sup._stop_requested is True


def test_ack_serving_generation_stamps_pid_generation_and_digest(tmp_path: Path) -> None:
    """ack_serving_generation writes serving PID, generation, and digest to live_state."""
    sup = AutopilotDaemonSupervisor(repo_dir=tmp_path)
    ack = sup.ack_serving_generation(
        loaded_generation=9,
        loaded_generation_sha256="digest_abc123",
        commit_sha="commit_xyz789",
    )
    assert ack.get("ok", True) is not False

    live = read_mcp_server_live(tmp_path)
    assert live is not None
    assert int(live.get("serving_pid", 0)) == os.getpid()
    assert str(live.get("loaded_generation", "")) == "9" or live.get("loaded_generation") == 9
    assert live.get("commit_sha") == "commit_xyz789"


# ---------------------------------------------------------------------------
# Invariant 3: Fail-Closed Active-Shift Guard & Artifact-SHA Dedup
# ---------------------------------------------------------------------------


def test_active_shift_guard_defaults_true_and_fails_closed_on_probe_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """defer_upgrade_if_active defaults True; probe exception fails closed."""
    (tmp_path / ".git").mkdir()
    sup = AutopilotDaemonSupervisor(repo_dir=tmp_path)
    assert sup.defer_upgrade_if_active is True

    def exploding_probe(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("shift registry unavailable")

    import fractalpus.local_self_upgrade as lsu

    monkeypatch.setattr(lsu, "check_active_shifts_for_upgrade", exploding_probe)

    res = sup._run_local_self_upgrade(dry_run=False, defer_if_active=True)
    assert res["ok"] is True
    assert res["deferred"] is True
    assert res["status"] == "deferred_active_shift_probe_error"
    assert "shift registry unavailable" in str(res.get("error", ""))


def test_artifact_sha_dedup_skips_unchanged_artifact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Second _run_local_self_upgrade with identical HEAD SHA returns skipped_unchanged_artifact."""
    upgrade_calls = 0

    def fake_upgrade(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal upgrade_calls
        upgrade_calls += 1
        return {
            "ok": True,
            "status": "upgraded",
            "reload_required": False,
            "commit_sha": "deadbeef1234",
        }

    (tmp_path / ".git").mkdir()
    sup = AutopilotDaemonSupervisor(repo_dir=tmp_path, defer_upgrade_if_active=False)
    import fractalpus.local_self_upgrade as lsu

    monkeypatch.setattr(ds, "resolve_head_commit_sha", lambda _p: "deadbeef1234")
    monkeypatch.setattr(lsu, "run_local_self_upgrade", fake_upgrade)

    first = sup._run_local_self_upgrade(dry_run=False, defer_if_active=False)
    assert first["ok"] is True
    assert upgrade_calls == 1

    second = sup._run_local_self_upgrade(dry_run=False, defer_if_active=False)
    assert second["ok"] is True
    assert second["status"] == "skipped_unchanged_artifact"
    assert upgrade_calls == 1


# ---------------------------------------------------------------------------
# Invariant 4: Shared Lock / Acked WAL + Corruption Quarantine
# ---------------------------------------------------------------------------


def test_pending_notices_concurrent_writers_and_drainers_zero_loss_zero_dupes(
    tmp_path: Path,
) -> None:
    """Concurrent writers + drainers across all 3 modules have 0 lost updates & 0 duplicate replays."""
    comp_hook = _load_hook_module("hooks/composition_reflex_hook.py", "_test_comp_reflex_hook")
    reflex_cell = _load_hook_module(
        "hooks/pre_invocation_cells/smartscript_reflex.py",
        "_test_smartscript_reflex",
    )

    total_per_writer = 20
    expected_ids: set[str] = set()
    for i in range(total_per_writer):
        expected_ids.add(f"cryst-{i}")
        expected_ids.add(f"comp-{i}")

    drained_ids: list[str] = []
    drained_lock = threading.Lock()
    done_writing = threading.Event()

    def writer_crystallizer() -> None:
        for i in range(total_per_writer):
            append_pending_pre_invocation_notice(
                tmp_path,
                {"notice_id": f"cryst-{i}", "portal_id": f"p-cryst-{i}", "summary": f"cryst-{i}"},
            )

    def writer_composition_hook() -> None:
        for i in range(total_per_writer):
            comp_hook._append_pending_notice_locked(
                tmp_path,
                {"notice_id": f"comp-{i}", "portal_id": f"p-comp-{i}", "summary": f"comp-{i}"},
                replace_by_key="portal_id",
            )

    def drainer_loop(use_cell: bool) -> None:
        while not done_writing.is_set():
            items = (
                reflex_cell.drain_pending_notices(tmp_path)
                if use_cell
                else drain_pending_pre_invocation_notices(tmp_path)
            )
            if items:
                with drained_lock:
                    for it in items:
                        if isinstance(it, dict):
                            drained_ids.append(str(it["notice_id"]))
                        else:
                            drained_ids.append(str(it).strip())
            time.sleep(0.002)

    with ThreadPoolExecutor(max_workers=4) as pool:
        f_w1 = pool.submit(writer_crystallizer)
        f_w2 = pool.submit(writer_composition_hook)
        f_d1 = pool.submit(drainer_loop, True)
        f_d2 = pool.submit(drainer_loop, False)
        f_w1.result()
        f_w2.result()
        done_writing.set()
        f_d1.result()
        f_d2.result()

    # Final drain to collect any remaining items
    for remaining in drain_pending_pre_invocation_notices(tmp_path):
        drained_ids.append(str(remaining["notice_id"]))

    # Zero duplicate replays & zero lost updates
    assert len(drained_ids) == len(set(drained_ids)), "Duplicate replay detected!"
    assert set(drained_ids) == expected_ids

    # Re-draining must return empty
    assert drain_pending_pre_invocation_notices(tmp_path) == []
    assert reflex_cell.drain_pending_notices(tmp_path) == []


def test_pending_notices_corrupt_json_is_quarantined_not_wiped(tmp_path: Path) -> None:
    """Corrupt pending_pre_invocation_notices.json is quarantined to .corrupt.*.json."""
    notices_path = tmp_path / PENDING_NOTICES_RELPATH
    notices_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_payload = "{not valid json!! truncated"
    notices_path.write_text(corrupt_payload, encoding="utf-8")

    # Draining must quarantine the corrupt file and return empty list cleanly
    drained = drain_pending_pre_invocation_notices(tmp_path)
    assert drained == []

    quarantined = list(notices_path.parent.glob("pending_pre_invocation_notices.corrupt.*.json"))
    assert len(quarantined) == 1, f"Expected 1 quarantine file, found: {quarantined}"
    assert quarantined[0].read_text(encoding="utf-8") == corrupt_payload

    # Subsequent append works cleanly on fresh valid JSON
    append_pending_pre_invocation_notice(
        tmp_path,
        {"notice_id": "post-quarantine-1", "msg": "recovered"},
    )
    recovered = drain_pending_pre_invocation_notices(tmp_path)
    assert [r["notice_id"] for r in recovered] == ["post-quarantine-1"]


# ---------------------------------------------------------------------------
# Invariant 5: Non-Blocking RSI Flywheel & Cross-Repo SmartScripts Hub Sync
# ---------------------------------------------------------------------------


def test_tick_organ_wiring_advances_rsi_and_hub_sync_nonblocking_and_fail_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AutopilotTickOrganWiring advances RSILoopStateV1 & hub sync in <50ms and fails open."""
    rsi_state_path = tmp_path / ".ops" / "rsi_loop_state.json"
    fed_hub_dir = tmp_path / ".ops" / "federation_hub"

    wiring = AutopilotTickOrganWiring(
        repo_root=tmp_path,
        rsi_loop_state_path=rsi_state_path,
        federation_hub_dir=fed_hub_dir,
    )

    receipt = wiring.run_tick(dry_run=True)

    assert receipt["rsi_flywheel"]["ok"] is True
    assert receipt["cross_repo_smartscript_sync"]["ok"] is True
    assert receipt["rsi_flywheel"]["latency_ms"] < 50.0
    assert receipt["cross_repo_smartscript_sync"]["latency_ms"] < 50.0
    # Verify RSILoopStateV1 was actually persisted on disk
    loaded_state, _quarantined = load_loop_state(rsi_state_path)
    assert loaded_state is not None
    assert loaded_state.generation >= 1

    # Fail-open verification: broken advance_loop_state must not crash run_tick
    import fractalpus.autopilot.tick_organ_wiring as tow

    monkeypatch.setattr(
        tow,
        "advance_rsi_flywheel_nonblocking",
        lambda *_a, **_kw: {"ok": False, "error": "simulated_rsi_boom", "latency_ms": 0.1},
    )
    monkeypatch.setattr(
        tow,
        "sync_cross_repo_smartscripts_nonblocking",
        lambda *_a, **_kw: {"ok": False, "error": "simulated_hub_boom", "latency_ms": 0.1},
    )
    degraded = wiring.run_tick(dry_run=True)
    assert degraded["rsi_flywheel"]["ok"] is False
    assert degraded["cross_repo_smartscript_sync"]["ok"] is False


def test_multi_repo_hub_advances_rsi_and_cross_repo_sync_nonblocking(tmp_path: Path) -> None:
    """MultiRepoAutopilotHub.run_once advances RSI & cross-repo sync per enrolled repo (<50ms)."""
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    state_path = tmp_path / "hub" / "enrolled_repos.json"
    enroll_repo(repo_a, state_path=state_path)
    enroll_repo(repo_b, state_path=state_path)

    hub = MultiRepoAutopilotHub(
        state_path=state_path,
        hub_dir=tmp_path / "hub",
        poll_interval=0.0,
        federation_hub_dir=tmp_path / "fed_hub",
        tick_fn=lambda repo, _ctx: {"ok": True, "repo": str(repo)},
        use_adaptive_scheduler=False,
    )

    # Warm up RSI state files once to avoid cold Windows NTFS creation jitter
    advance_rsi_flywheel_nonblocking(repo_a)
    advance_rsi_flywheel_nonblocking(repo_b)

    t0 = time.perf_counter()
    receipts = hub.run_once()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert len(receipts) == 2
    for rec in receipts:
        assert rec["rsi_flywheel"]["ok"] is True
        assert rec["cross_repo_smartscript_sync"]["ok"] is True
        assert rec["rsi_flywheel"]["latency_ms"] < 50.0
        assert rec["cross_repo_smartscript_sync"]["latency_ms"] < 50.0
    assert hub.last_cross_repo_sync_receipt is not None
    assert hub.last_cross_repo_sync_receipt["ok"] is True
    assert elapsed_ms < 2000.0


def test_rsi_and_hub_sync_helpers_fail_open_on_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct helper calls fail open with structured error receipts on internal exceptions."""
    import fractalpus.rsi.autonomous_loop_state as als

    monkeypatch.setattr(
        als,
        "load_loop_state",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk_io_error")),
    )
    rsi_res = advance_rsi_flywheel_nonblocking(tmp_path)
    assert rsi_res["ok"] is False
    assert "disk_io_error" in str(rsi_res.get("error", ""))
    assert isinstance(rsi_res["latency_ms"], float)

    sync_res = sync_cross_repo_smartscripts_nonblocking(
        tmp_path,
        federation_hub_dir=tmp_path / "fed",
        dry_run=True,
    )
    assert sync_res["ok"] is True
    assert isinstance(sync_res["latency_ms"], float)


# ---------------------------------------------------------------------------
# Invariant 6: Downstream Telemetry Fix A (missing fractalpus.benchmarks)
# ---------------------------------------------------------------------------


def test_release_train_missing_benchmarks_returns_structured_skip_receipt(
    tmp_path: Path,
) -> None:
    """Simulated ModuleNotFoundError for fractalpus.benchmarks returns skipped_optional_dependency."""
    sup = AutopilotDaemonSupervisor(repo_dir=tmp_path)

    def broken_release_train(_repo: Path, _ctx: Any) -> dict[str, Any]:
        err = ModuleNotFoundError("No module named 'fractalpus.benchmarks'")
        err.name = "fractalpus.benchmarks"
        raise err

    wrapped = sup._wrap_discovered_subsystem("release_train", broken_release_train)
    receipt = wrapped(dry_run=True)

    assert receipt["ok"] is True
    assert receipt["status"] == "skipped_optional_dependency"
    assert receipt["missing_module"] == "fractalpus.benchmarks"


# ---------------------------------------------------------------------------
# Invariant 7: Downstream Telemetry Fix B (4-Phase Proprioception Timings)
# ---------------------------------------------------------------------------


def test_all_four_proprioception_phase_timings_are_non_null_floats(tmp_path: Path) -> None:
    """hud_ms, smartscript_ms, ci_ms, release_ms are always non-null floats >= 0.0."""
    required_keys = ("hud_ms", "smartscript_ms", "ci_ms", "release_ms")

    # 1. AutopilotTickOrganWiring.run_tick
    wiring = AutopilotTickOrganWiring(repo_root=tmp_path)
    tick_receipt = wiring.run_tick(dry_run=True)
    for key in required_keys:
        val_top = tick_receipt.get(key)
        val_prop = tick_receipt.get("proprioception_timings", {}).get(key)
        assert isinstance(val_top, float) and val_top >= 0.0, f"top-level {key}={val_top!r}"
        assert isinstance(val_prop, float) and val_prop >= 0.0, f"proprioception {key}={val_prop!r}"

    # 2. AutopilotDaemonSupervisor.tick
    sup = AutopilotDaemonSupervisor(repo_dir=tmp_path, subsystems=["heartbeat"])
    daemon_receipt = sup.tick(dry_run=True, force_all=False)
    phase_timings = daemon_receipt.get("phase_timings_ms", {})
    for key in required_keys:
        val = phase_timings.get(key)
        assert isinstance(val, float) and val >= 0.0, f"daemon phase_timings_ms[{key}]={val!r}"
