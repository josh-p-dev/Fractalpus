"""Behavioral parity and strangler-fig verification for SING-37A (#9931).

Covers:
- Facade LOC budget (<= 950 LOC) and supervisor_cells package layout
- Lock/PID lifecycle (acquire, idempotent active lock, stale recovery, release, stop)
- Tick scheduling, cadence skip, lease eviction, and phase timing aggregation
- Recovery policy (self re-exec dry-run, serving generation ack, hook watchdog skip)
- Telemetry snapshots (status, backpressure, lease_health, live config hot-reload)
- Facade monkeypatch parity (patching collaborators on ``daemon_supervisor`` affects cells)
- Zero invented concurrency caps across supervisor_cells
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.autopilot import daemon_supervisor
from fractalpus.autopilot.cross_os_proc import ProcessIdentity
from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
from fractalpus.autopilot.supervisor_cells import (
    get_facade,
    lock_and_pid_cell,
    recovery_policy_cell,
    subsystem_runners_cell,
    telemetry_status_cell,
    tick_scheduler_cell,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FACADE_PATH = REPO_ROOT / "fractalpus" / "autopilot" / "daemon_supervisor.py"
CELLS_DIR = REPO_ROOT / "fractalpus" / "autopilot" / "supervisor_cells"


class _StubGovernor:
    min_ram_headroom_gb: float = 2.0
    cpu_pause_threshold: float = 90.0

    def __init__(self, payload: dict[str, Any] | None = None) -> None:
        self._payload = payload or {
            "can_spawn": True,
            "free_ram_gb": 16.0,
            "min_ram_headroom_gb": 2.0,
            "cpu_percent": 15.0,
            "active_worktrees": 1,
            "retry_after_sec": 0.0,
            "recommended_delta": 1,
            "reason": "headroom_available",
        }

    def evaluate(self) -> dict[str, Any]:
        return dict(self._payload)


def _fake_identity(pid: int) -> ProcessIdentity | None:
    return ProcessIdentity(
        pid=pid,
        create_time=1234.0,
        cmdline=("python", "-m", "fractalpus", "autopilot", "start", "--foreground"),
    )


def _make_sup(tmp_path: Path, **kwargs: Any) -> AutopilotDaemonSupervisor:
    now = {"t": 1_700_000_000.0}
    defaults: dict[str, Any] = {
        "repo_dir": tmp_path,
        "interval_seconds": 1.0,
        "subsystems": ("merge_train", "cerebellum"),
        "governor": _StubGovernor(),
        "clock": lambda: now["t"],
        "sleep_fn": lambda _s: None,
        "pid_alive_checker": lambda pid: pid == os.getpid(),
        "identity_fn": _fake_identity,
    }
    defaults.update(kwargs)
    return AutopilotDaemonSupervisor(**defaults)


def test_facade_loc_budget_and_cells_exist() -> None:
    loc = len(FACADE_PATH.read_text(encoding="utf-8").splitlines())
    assert loc <= 950, f"daemon_supervisor.py must stay <= 950 LOC, got {loc}"

    for expected_cell in (
        "__init__.py",
        "lock_and_pid_cell.py",
        "tick_scheduler_cell.py",
        "recovery_policy_cell.py",
        "telemetry_status_cell.py",
        "subsystem_runners_cell.py",
    ):
        cell_path = CELLS_DIR / expected_cell
        assert cell_path.is_file(), f"missing cell: {cell_path}"

    assert get_facade() is daemon_supervisor
    for cell_mod in (
        lock_and_pid_cell,
        tick_scheduler_cell,
        recovery_policy_cell,
        telemetry_status_cell,
        subsystem_runners_cell,
    ):
        assert cell_mod.get_facade() is daemon_supervisor


def test_no_invented_caps_in_supervisor_cells() -> None:
    banned = re.compile(r"\b(?:HARD_CAP_\w+|MAX_WORKERS|MAX_TABS)\b")
    for cell_path in sorted(CELLS_DIR.glob("*.py")):
        src = cell_path.read_text(encoding="utf-8")
        assert not banned.search(src), f"invented cap token found in {cell_path.name}"


def test_lock_and_pid_lifecycle_and_stale_recovery(tmp_path: Path) -> None:
    sup = _make_sup(tmp_path)

    # First acquire writes lock owned by current PID.
    first = sup.acquire_pid_lock()
    assert first.pid == os.getpid()
    assert first.already_running is False
    assert first.stale_recovered is False
    assert sup.pid_path.is_file()

    # Second acquire sees active lock owned by same PID -> idempotent already_running.
    second = sup.acquire_pid_lock()
    assert second.already_running is True
    assert second.pid == os.getpid()

    # Release removes lock owned by current PID.
    sup.release_pid_lock()
    assert not sup.pid_path.exists()

    # Write a stale lock for a dead PID and verify recovery.
    sup.pid_path.parent.mkdir(parents=True, exist_ok=True)
    sup.pid_path.write_text(json.dumps({"pid": 999999, "repo_dir": str(tmp_path)}), encoding="utf-8")
    recovered = sup.acquire_pid_lock()
    assert recovered.stale_recovered is True
    assert recovered.already_running is False
    assert recovered.pid == os.getpid()

    # Stop cleans up own lock and marks status stopped.
    stopped = sup.stop(timeout=0.1)
    assert stopped["ok"] is True
    assert stopped["status"] == "stopped"
    assert not sup.pid_path.exists()


def test_tick_scheduling_cadence_and_phase_timings(tmp_path: Path) -> None:
    now = {"t": 1_700_000_000.0}
    sup = _make_sup(tmp_path, clock=lambda: now["t"], cadences={"merge_train": 60.0, "cerebellum": 60.0})

    tick1 = sup.tick(dry_run=True, force_all=True)
    assert tick1["status"] == "running"
    assert tick1["tick_count"] == 1
    assert set(tick1["phase_timings_ms"]) == {"hud_ms", "smartscript_ms", "ci_ms", "release_ms"}
    assert tick1["subsystems"]["merge_train"]["status"] == "dry_run"

    # Second tick before cadence expires should skip non-forced subsystems.
    now["t"] += 5.0
    tick2 = sup.tick(dry_run=True, force_all=False)
    assert tick2["tick_count"] == 2
    assert tick2["subsystems"]["merge_train"]["status"] == "skipped"
    assert tick2["subsystems"]["merge_train"]["summary"]["reason"] == "cadence_not_elapsed"


def test_expired_lease_eviction_and_health_snapshot(tmp_path: Path) -> None:
    sup = _make_sup(tmp_path)
    done_evt = threading.Event()
    gate_evt = threading.Event()

    def _blocker() -> None:
        gate_evt.wait(timeout=2.0)
        done_evt.set()

    worker = threading.Thread(target=_blocker, daemon=True)
    worker.start()
    past_mono = time.monotonic() - 10.0
    with sup._in_flight_lock:
        sup._in_flight["merge_train"] = {
            "name": "merge_train",
            "t0_mono": past_mono,
            "lease_ttl_s": 0.1,
            "lease_expires_mono": past_mono + 0.1,
            "thread": worker,
            "done": done_evt,
            "cancel_event": threading.Event(),
            "evicted": False,
        }

    health_before = sup.lease_health()
    assert health_before["active_leases"]["merge_train"]["expired"] is True

    evicted = sup.evict_expired_in_flight()
    assert evicted == ["merge_train"]

    health_after = sup.lease_health()
    assert health_after["total_evicted"] == 1
    assert "merge_train" not in health_after["active_leases"]
    gate_evt.set()
    worker.join(timeout=1.0)


def test_recovery_policy_re_exec_ack_and_hook_watchdog(tmp_path: Path) -> None:
    sup = _make_sup(tmp_path)

    re_exec = sup.trigger_self_re_exec(dry_run=True)
    assert re_exec["ok"] is True
    assert re_exec["re_exec_triggered"] is False
    assert re_exec["status"] == "dry_run_re_exec_skipped"
    assert "autopilot" in re_exec["cmd"]

    ack = sup.ack_serving_generation(
        loaded_generation=7,
        commit_sha="abc123def456",
        version="9.9.9",
        resolve_git_sha=False,
    )
    assert ack["loaded_generation"] == 7
    assert sup._last_activated_artifact_sha == "abc123def456"

    missing_plugin = tmp_path / "does-not-exist-plugin"
    hook_res = sup.check_and_heal_plugin_hooks(installed_plugin_dir=missing_plugin)
    assert hook_res == {"status": "skipped"}


def test_telemetry_status_and_live_config_hot_reload(tmp_path: Path) -> None:
    sup = _make_sup(tmp_path)
    cfg_path = tmp_path / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps({"autopilot": {"ci_triage": False}}), encoding="utf-8")

    live_cfg = sup._load_live_autopilot_config()
    disabled, reason = sup._is_subsystem_disabled_by_config("ci_triage", live_cfg)
    assert disabled is True
    assert reason == "autopilot.ci_triage=false"

    snap = sup.status()
    assert snap["status"] == "stopped"
    assert snap["alive"] is False
    assert "lease_health" in snap
    assert "backpressure" in snap
    assert telemetry_status_cell.compute_phase_timings_ms(
        {"heartbeat": {"duration_ms": 1.25}, "merge_train": {"duration_ms": 2.5}}
    ) == {
        "hud_ms": 1.25,
        "smartscript_ms": 0.0,
        "ci_ms": 0.0,
        "release_ms": 2.5,
    }


def test_facade_monkeypatch_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sup = _make_sup(tmp_path)

    # 1. Patching evaluate_wave_admission on the facade reaches telemetry_status_cell.
    sentinel_admission = {"admit": True, "source": "facade_patch"}
    monkeypatch.setattr(
        daemon_supervisor,
        "evaluate_wave_admission",
        lambda **_kw: sentinel_admission,
    )
    bp = sup.evaluate_backpressure()
    assert bp["wave_admission"] == sentinel_admission

    # 2. Patching MergeTrainDaemonV2 on the facade reaches subsystem_runners_cell.
    class _FakeMergeTrain:
        def __init__(self, **_kw: Any) -> None:
            pass

        def run_once(self) -> Any:
            return SimpleNamespace(to_dict=lambda: {"patched": True, "merged_prs": []})

    monkeypatch.setattr(daemon_supervisor, "MergeTrainDaemonV2", _FakeMergeTrain)
    out = sup._run_merge_train(dry_run=False)
    assert out == {"patched": True, "merged_prs": []}

    # 3. Patching windows_pythonw_executable on the facade reaches recovery_policy_cell.
    monkeypatch.setattr(
        daemon_supervisor,
        "windows_pythonw_executable",
        lambda _exe: "patched-pythonw",
    )
    re_exec = sup.trigger_self_re_exec(dry_run=True)
    assert re_exec["cmd"][0] == "patched-pythonw"

    # 4. Patching build_pid_lock_payload on the facade reaches lock_and_pid_cell.
    payload_calls: list[int] = []
    real_builder = daemon_supervisor.build_pid_lock_payload

    def _spy_builder(pid: int, **kw: Any) -> dict[str, Any]:
        payload_calls.append(pid)
        return real_builder(pid, **kw)

    monkeypatch.setattr(daemon_supervisor, "build_pid_lock_payload", _spy_builder)
    sup.acquire_pid_lock()
    assert payload_calls == [os.getpid()]
