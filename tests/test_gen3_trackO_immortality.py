"""Fault-injection behavioral proofs for autopilot immortality & watchdog."""

from __future__ import annotations

import argparse
import ast
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.autopilot import immortality
from fractalpus.commands import get_command_spec


def _write_daemon_state(repo_root: Path, payload: dict[str, Any]) -> Path:
    state_path = repo_root / immortality.DAEMON_STATE_REL_PATH
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return state_path


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _make_tick13_state(dead_pid: int) -> dict[str, Any]:
    return {
        "pid": dead_pid,
        "status": "degraded",
        "last_tick_utc": "2026-01-01T00:00:00+00:00",
        "tick": 13,
        "last_errors": [
            "gh pr list timed out after 10.0s",
            "merge_train lease expired: 988.883s > 60.0s",
        ],
        "backpressure": {
            "cpu_percent": 100.0,
            "free_ram_gb": 6.9,
        },
        "subsystems": {
            "merge_train": {
                "lease_elapsed_s": 988.883,
                "lease_ttl_s": 60.0,
                "evicted": False,
                "evicted_count": 0,
            },
            "heartbeat": {
                "lease_elapsed_s": 105.986,
                "lease_ttl_s": 60.0,
                "evicted": False,
                "evicted_count": 0,
            },
            "proprioception": {
                "lease_elapsed_s": 110.019,
                "lease_ttl_s": 50.0,
                "evicted": False,
                "evicted_count": 0,
            },
        },
    }


def _make_healthy_state(pid: int) -> dict[str, Any]:
    now_utc = datetime.now(timezone.utc).isoformat()
    return {
        "pid": pid,
        "status": "running",
        "last_tick_utc": now_utc,
        "tick": 42,
        "last_errors": [],
        "backpressure": {"cpu_percent": 18.0, "free_ram_gb": 24.0},
        "subsystems": {
            "merge_train": {
                "lease_elapsed_s": 4.2,
                "lease_ttl_s": 60.0,
                "evicted": False,
                "evicted_count": 0,
            }
        },
    }


def test_tick13_dead_daemon_evicts_real_sleeper_and_logs_postmortem(tmp_path: Path) -> None:
    sleeper = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=(os.name != "nt"),
    )
    try:
        assert sleeper.poll() is None
        dead_pid = 999999
        state_path = _write_daemon_state(tmp_path, _make_tick13_state(dead_pid))

        spawn_calls: list[list[str]] = []

        def fake_spawn(cmd: list[str], **kwargs: Any) -> immortality.SpawnReceipt:
            spawn_calls.append(list(cmd))
            return immortality.SpawnReceipt(
                ok=True,
                pid=424242,
                escape_method="win32_breakaway",
                breakaway_requested=True,
                breakaway_applied=True,
                job_independent=True,
                command=list(cmd),
                attempts=[],
            )

        now_epoch = time.time()
        result = immortality.ensure_autopilot_alive(
            tmp_path,
            evict_expired_leases=True,
            process_map={"merge_train": sleeper.pid},
            pid_alive_fn=lambda pid: False if pid == dead_pid else immortality.is_pid_alive(pid),
            spawn_fn=fake_spawn,
            now_epoch=now_epoch,
        )

        # Real sleeper child subprocess must be terminated by lease eviction.
        exit_code = sleeper.wait(timeout=5)
        assert exit_code is not None
        assert sleeper.poll() is not None

        assert result["action"] == "respawned"
        assert result["ok"] is True
        assert len(spawn_calls) == 1

        updated_state = _read_json(state_path)
        merge_train = updated_state["subsystems"]["merge_train"]
        assert merge_train["evicted"] is True
        assert merge_train["evicted_count"] >= 1
        assert sleeper.pid in merge_train["terminated_pids"]

        postmortem_path = tmp_path / immortality.POSTMORTEM_REL_PATH
        assert postmortem_path.is_file()
        records = _read_jsonl(postmortem_path)
        assert len(records) >= 1
        record = records[-1]
        serialized = json.dumps(record)
        assert str(dead_pid) in serialized
        assert "merge_train" in serialized
        assert "100.0" in serialized
        assert "6.9" in serialized
        assert record.get("failure_class")
    finally:
        if sleeper.poll() is None:
            sleeper.kill()
            sleeper.wait(timeout=5)


def test_spawn_win32_tier1_breakaway_independent() -> None:
    proc = SimpleNamespace(pid=1010, _handle=2020)
    terminated: list[int] = []

    receipt = immortality.spawn_immortal_process(
        ["python", "-m", "autopilot"],
        platform="win32",
        popen_fn=lambda cmd, **kw: proc,
        job_check_fn=lambda pid, handle: False,
        terminate_fn=lambda pid: (terminated.append(pid) or True, None),
    )

    assert receipt.ok is True
    assert receipt.pid == 1010
    assert receipt.escape_method == "win32_breakaway"
    assert receipt.breakaway_requested is True
    assert receipt.breakaway_applied is True
    assert receipt.job_independent is True
    assert terminated == []


def test_spawn_win32_tier1_access_denied_falls_back_to_cim_broker() -> None:
    def raise_access_denied(cmd: list[str], **kw: Any) -> Any:
        err = PermissionError(5, "Access is denied")
        err.winerror = 5  # type: ignore[attr-defined]
        raise err

    receipt = immortality.spawn_immortal_process(
        ["python", "-m", "autopilot"],
        platform="win32",
        popen_fn=raise_access_denied,
        job_check_fn=lambda pid, handle: False,
        cim_broker_fn=lambda cmd, cwd: 2222,
        schtasks_broker_fn=lambda cmd, cwd: (_ for _ in ()).throw(AssertionError("should not be called")),
    )

    assert receipt.ok is True
    assert receipt.pid == 2222
    assert receipt.escape_method == "win32_cim_broker"
    assert receipt.job_independent is True


def test_spawn_win32_tier1_in_job_terminates_doomed_child_then_uses_cim() -> None:
    proc = SimpleNamespace(pid=3333, _handle=4444)
    terminated: list[int] = []

    def check_job(pid: int | None, handle: Any) -> bool | None:
        if pid == 3333:
            return True
        return False

    receipt = immortality.spawn_immortal_process(
        ["python", "-m", "autopilot"],
        platform="win32",
        popen_fn=lambda cmd, **kw: proc,
        job_check_fn=check_job,
        terminate_fn=lambda pid: (terminated.append(pid) or True, None),
        cim_broker_fn=lambda cmd, cwd: 5555,
    )

    assert 3333 in terminated
    assert receipt.ok is True
    assert receipt.pid == 5555
    assert receipt.escape_method == "win32_cim_broker"
    assert receipt.job_independent is True


def test_spawn_win32_cim_failure_falls_back_to_schtasks_broker() -> None:
    def raise_access_denied(cmd: list[str], **kw: Any) -> Any:
        err = PermissionError(5, "Access is denied")
        err.winerror = 5  # type: ignore[attr-defined]
        raise err

    receipt = immortality.spawn_immortal_process(
        ["python", "-m", "autopilot"],
        platform="win32",
        popen_fn=raise_access_denied,
        job_check_fn=lambda pid, handle: False,
        cim_broker_fn=lambda cmd, cwd: None,
        schtasks_broker_fn=lambda cmd, cwd: 6666,
    )

    assert receipt.ok is True
    assert receipt.pid == 6666
    assert receipt.escape_method == "win32_schtasks_broker"
    assert receipt.job_independent is True


def test_spawn_win32_all_brokers_fail_reports_honest_in_job_fallback() -> None:
    calls = {"count": 0}

    def popen_side_effect(cmd: list[str], **kw: Any) -> Any:
        calls["count"] += 1
        if calls["count"] == 1:
            err = PermissionError(5, "Access is denied")
            err.winerror = 5  # type: ignore[attr-defined]
            raise err
        return SimpleNamespace(pid=7777, _handle=8888)

    receipt = immortality.spawn_immortal_process(
        ["python", "-m", "autopilot"],
        platform="win32",
        popen_fn=popen_side_effect,
        job_check_fn=lambda pid, handle: True,
        cim_broker_fn=lambda cmd, cwd: None,
        schtasks_broker_fn=lambda cmd, cwd: None,
    )

    assert receipt.ok is True
    assert receipt.pid == 7777
    assert receipt.escape_method == "win32_detached_in_job"
    assert receipt.breakaway_applied is False
    assert receipt.job_independent is False


def test_spawn_posix_setsid_is_job_independent() -> None:
    captured_kwargs: dict[str, Any] = {}

    def fake_popen(cmd: list[str], **kw: Any) -> Any:
        captured_kwargs.update(kw)
        return SimpleNamespace(pid=8888)

    receipt = immortality.spawn_immortal_process(
        ["python3", "-m", "autopilot"],
        platform="linux",
        popen_fn=fake_popen,
    )

    assert captured_kwargs.get("start_new_session") is True
    assert receipt.ok is True
    assert receipt.pid == 8888
    assert receipt.escape_method == "posix_setsid"
    assert receipt.job_independent is True


def test_exponential_backoff_circuit_breaker_and_healthy_reset(tmp_path: Path) -> None:
    dead_pid = 888888
    _write_daemon_state(tmp_path, _make_tick13_state(dead_pid))

    spawn_count = 0

    def fake_spawn(cmd: list[str], **kw: Any) -> immortality.SpawnReceipt:
        nonlocal spawn_count
        spawn_count += 1
        return immortality.SpawnReceipt(
            ok=True,
            pid=9000 + spawn_count,
            escape_method="posix_setsid",
            breakaway_requested=False,
            breakaway_applied=True,
            job_independent=True,
            command=list(cmd),
            attempts=[],
        )

    t0 = 1_700_000_000.0
    common_kw: dict[str, Any] = {
        "evict_expired_leases": False,
        "backoff_base_sec": 5.0,
        "backoff_max_sec": 300.0,
        "max_restarts_per_window": 3,
        "window_sec": 60.0,
        "pid_alive_fn": lambda pid: False,
        "spawn_fn": fake_spawn,
    }

    # Restart 1 at t0 -> backoff 5s (next allowed = t0 + 5)
    r1 = immortality.ensure_autopilot_alive(tmp_path, now_epoch=t0, **common_kw)
    assert r1["action"] == "respawned"
    s1 = immortality.load_watchdog_state(tmp_path)
    assert s1.consecutive_failures == 1
    assert s1.next_allowed_restart_epoch == pytest.approx(t0 + 5.0)

    # Premature attempt at t0 + 2 -> backoff_wait
    blocked1 = immortality.ensure_autopilot_alive(tmp_path, now_epoch=t0 + 2.0, **common_kw)
    assert blocked1["action"] == "backoff_wait"
    assert blocked1["ok"] is False
    assert spawn_count == 1

    # Restart 2 at t0 + 5 -> backoff 10s (next allowed = t0 + 15)
    r2 = immortality.ensure_autopilot_alive(tmp_path, now_epoch=t0 + 5.0, **common_kw)
    assert r2["action"] == "respawned"
    s2 = immortality.load_watchdog_state(tmp_path)
    assert s2.consecutive_failures == 2
    assert s2.next_allowed_restart_epoch == pytest.approx(t0 + 15.0)

    # Premature attempt at t0 + 10 -> backoff_wait
    blocked2 = immortality.ensure_autopilot_alive(tmp_path, now_epoch=t0 + 10.0, **common_kw)
    assert blocked2["action"] == "backoff_wait"
    assert spawn_count == 2

    # Restart 3 at t0 + 15 -> backoff 20s (next allowed = t0 + 35)
    r3 = immortality.ensure_autopilot_alive(tmp_path, now_epoch=t0 + 15.0, **common_kw)
    assert r3["action"] == "respawned"
    s3 = immortality.load_watchdog_state(tmp_path)
    assert s3.consecutive_failures == 3
    assert s3.next_allowed_restart_epoch == pytest.approx(t0 + 35.0)

    # 4th attempt within 60s window hits crash-loop circuit breaker
    circuit = immortality.ensure_autopilot_alive(tmp_path, now_epoch=t0 + 40.0, **common_kw)
    assert circuit["action"] == "crash_loop_circuit_open"
    assert circuit["ok"] is False
    assert spawn_count == 3

    # Once window_sec passes, circuit closes and restart succeeds
    recovered = immortality.ensure_autopilot_alive(tmp_path, now_epoch=t0 + 100.0, **common_kw)
    assert recovered["action"] == "respawned"
    assert spawn_count == 4

    # When daemon reports healthy, consecutive_failures resets to 0
    _write_daemon_state(tmp_path, _make_healthy_state(os.getpid()))
    healthy = immortality.ensure_autopilot_alive(
        tmp_path,
        evict_expired_leases=False,
        pid_alive_fn=lambda pid: True,
        spawn_fn=fake_spawn,
        now_epoch=t0 + 105.0,
    )
    assert healthy["action"] == "healthy"
    s_reset = immortality.load_watchdog_state(tmp_path)
    assert s_reset.consecutive_failures == 0
    assert s_reset.next_allowed_restart_epoch == 0.0


@pytest.mark.parametrize(
    ("backpressure", "env", "expected"),
    [
        ({"cpu_percent": 20.0, "free_ram_gb": 24.0}, {}, 10.0),
        ({"cpu_percent": 100.0, "free_ram_gb": 24.0}, {}, 30.0),
        ({"cpu_percent": 20.0, "free_ram_gb": 6.9}, {}, 30.0),
        ({"cpu_percent": 100.0, "free_ram_gb": 6.9}, {}, 30.0),
        ({"cpu_percent": 20.0, "free_ram_gb": 24.0}, {"FRACTALPUS_GH_TIMEOUT_SEC": "45"}, 45.0),
    ],
)
def test_resolve_gh_timeout_seconds(
    backpressure: dict[str, float],
    env: dict[str, str],
    expected: float,
) -> None:
    assert immortality.resolve_gh_timeout_seconds(backpressure, env=env) == pytest.approx(expected)


@pytest.mark.parametrize("bad_pid", [0, -1, True])
def test_terminate_process_tree_rejects_invalid_pids(bad_pid: Any) -> None:
    called = False

    def runner(cmd: list[str], **kw: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError(f"OS kill runner must not be called for invalid pid {bad_pid!r}")

    ok, err = immortality.terminate_process_tree(bad_pid, platform="win32", runner_fn=runner)
    assert ok is False
    assert err
    assert called is False


def test_terminate_process_tree_posix_same_pgid_uses_single_pid_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_pid = os.getpid() + 10000
    shared_pgid = 4242
    kill_calls: list[tuple[int, int]] = []

    monkeypatch.setattr(os, "getpgid", lambda pid: shared_pgid, raising=False)
    monkeypatch.setattr(os, "getpgrp", lambda: shared_pgid, raising=False)
    monkeypatch.setattr(
        os,
        "killpg",
        lambda pgid, sig: (_ for _ in ()).throw(
            AssertionError(f"os.killpg must not be called on caller's pgid ({pgid}, {sig})")
        ),
        raising=False,
    )
    monkeypatch.setattr(os, "kill", lambda pid, sig: kill_calls.append((pid, sig)))
    monkeypatch.setattr(immortality, "is_pid_alive", lambda pid, platform=None: False)

    ok, err = immortality.terminate_process_tree(target_pid, platform="linux", timeout=0.2)
    assert ok is True
    assert err is None
    assert kill_calls == [(target_pid, signal.SIGTERM)]

    # Self-PID must always be refused before touching OS kill APIs
    self_ok, self_err = immortality.terminate_process_tree(os.getpid(), platform="linux")
    assert self_ok is False
    assert self_err == "refused_self_pid"


def test_watchdog_cli_lazy_imports_and_end_to_end(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cmd_path = (
        Path(__file__).resolve().parent.parent
        / "fractalpus"
        / "commands"
        / "autopilot_watchdog_cmd.py"
    )
    tree = ast.parse(cmd_path.read_text(encoding="utf-8"), filename=str(cmd_path))
    top_level_imports: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            top_level_imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level_imports.append(node.module)
    assert not any(
        mod == "fractalpus.autopilot.immortality"
        or mod.startswith("fractalpus.autopilot.immortality.")
        for mod in top_level_imports
    ), f"Top-level import violated lazy-import gate: {top_level_imports}"

    spec = get_command_spec("autopilot-watchdog")
    assert spec is not None
    assert spec.register_parser is not None
    assert spec.handler is not None

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    spec.register_parser(subparsers)

    # Dead daemon -> check exits 1
    _write_daemon_state(tmp_path, _make_tick13_state(999999))
    dead_args = parser.parse_args(["autopilot-watchdog", "check", "--repo-root", str(tmp_path), "--json"])
    assert spec.handler(dead_args) == 1
    dead_payload = json.loads(capsys.readouterr().out)
    assert dead_payload["healthy"] is False

    # ensure --dry-run -> exits 0
    ensure_args = parser.parse_args(
        ["autopilot-watchdog", "ensure", "--repo-root", str(tmp_path), "--dry-run", "--json"]
    )
    assert spec.handler(ensure_args) == 0
    ensure_payload = json.loads(capsys.readouterr().out)
    assert ensure_payload["ok"] is True

    # status --limit 5 -> exits 0
    status_args = parser.parse_args(
        ["autopilot-watchdog", "status", "--repo-root", str(tmp_path), "--limit", "5", "--json"]
    )
    assert spec.handler(status_args) == 0
    status_payload = json.loads(capsys.readouterr().out)
    assert "health" in status_payload or "state" in status_payload

    # Healthy daemon with current PID -> check exits 0
    _write_daemon_state(tmp_path, _make_healthy_state(os.getpid()))
    healthy_args = parser.parse_args(["autopilot-watchdog", "check", "--repo-root", str(tmp_path), "--json"])
    assert spec.handler(healthy_args) == 0
    healthy_payload = json.loads(capsys.readouterr().out)
    assert healthy_payload["healthy"] is True
