"""Behavioral tests for P47-4 (#5298): Event-Driven CI/Release Watcher & Autopilot RPC Verifier."""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.supervisor import autopilot_rpc_verifier as verifier
from fractalpus.supervisor import event_ci_release_watcher as watcher


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _write_json(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _is_sha256_hex(val: Any) -> bool:
    return isinstance(val, str) and len(val) == 64 and all(c in "0123456789abcdef" for c in val)


def _setup_healthy_ops(repo: Path, *, now_s: float) -> None:
    _write_json(
        repo / ".ops" / "autopilot_daemon.pid",
        {"pid": os.getpid(), "started_utc": _iso_utc(now_s - 30.0), "repo_dir": str(repo)},
    )
    _write_json(
        repo / ".ops" / "autopilot_daemon.json",
        {
            "pid": os.getpid(),
            "status": "running",
            "tick_count": 12,
            "last_tick_utc": _iso_utc(now_s - 5.0),
            "subsystems": {"heartbeat": {"ok": True, "duration_ms": 4.2}},
            "last_errors": [],
        },
    )
    _write_json(
        repo / ".ops" / "autopilot" / "heartbeat_state.json",
        {
            "updated_at": _iso_utc(now_s - 4.0),
            "updated_ts": now_s - 4.0,
            "lanes": {},
        },
    )


# ---------------------------------------------------------------------------
# 1. Reactive PR CI Check Completion Transitions + [scar-84a25f9c95ad] + Receipts
# ---------------------------------------------------------------------------


def test_pr_ci_transitions_sha_reset_and_cryptographic_receipt() -> None:
    state = watcher.empty_watcher_state()

    ev1 = watcher.diff_pr_ci_transitions(
        [{"pr_number": 5298, "head_sha": "sha_alpha", "ci_state": "PENDING"}],
        state,
        now_utc="2026-12-30T10:00:00Z",
    )
    assert len(ev1) == 1
    assert ev1[0]["transition"] == "UNKNOWN->PENDING"
    assert ev1[0]["scar_guard"] == "scar-84a25f9c95ad"
    assert _is_sha256_hex(ev1[0]["receipt_sha256"])

    ev2 = watcher.diff_pr_ci_transitions(
        [{"pr_number": 5298, "head_sha": "sha_alpha", "ci_state": "SUCCESS"}],
        state,
        now_utc="2026-12-30T10:01:00Z",
    )
    assert len(ev2) == 1
    assert ev2[0]["transition"] == "PENDING->GREEN"
    assert _is_sha256_hex(ev2[0]["receipt_sha256"])
    assert ev2[0]["receipt_sha256"] != ev1[0]["receipt_sha256"]

    # [scar-84a25f9c95ad] New SHA resets cleanly from UNKNOWN
    ev3 = watcher.diff_pr_ci_transitions(
        [{"pr_number": 5298, "head_sha": "sha_beta", "ci_state": "FAILURE"}],
        state,
        now_utc="2026-12-30T10:02:00Z",
    )
    assert len(ev3) == 1
    assert ev3[0]["sha_reset"] is True
    assert ev3[0]["from_state"] == "UNKNOWN"
    assert ev3[0]["to_state"] == "FAILED"
    assert ev3[0]["previous_head_sha"] == "sha_alpha"
    assert _is_sha256_hex(ev3[0]["receipt_sha256"])

    # build_transition_receipt is deterministic
    r_a = watcher.build_transition_receipt({"k": 1, "b": 2}, exit_code=0)
    r_b = watcher.build_transition_receipt({"b": 2, "k": 1}, exit_code=0)
    assert r_a["receipt_sha256"] == r_b["receipt_sha256"]
    assert r_a["exit_code"] == 0
    assert r_a["generated_utc"]


# ---------------------------------------------------------------------------
# 2. Reactive Release-Tag Trigger Transitions + Receipts
# ---------------------------------------------------------------------------


def test_release_workflow_transition_to_release_published_with_receipt() -> None:
    state = watcher.empty_watcher_state()

    ev1 = watcher.diff_release_workflow_transitions(
        [{"release_tag": "v7.64.0", "workflow_run_id": 9001, "status": "in_progress"}],
        state,
        now_utc="2026-12-30T11:00:00Z",
    )
    assert len(ev1) == 1
    assert ev1[0]["event_type"] == "release_workflow_transition"
    assert ev1[0]["transition"] == "UNKNOWN->PENDING"
    assert _is_sha256_hex(ev1[0]["receipt_sha256"])

    ev2 = watcher.diff_release_workflow_transitions(
        [{"release_tag": "v7.64.0", "workflow_run_id": 9001, "status": "published"}],
        state,
        now_utc="2026-12-30T11:05:00Z",
    )
    assert len(ev2) == 1
    assert ev2[0]["event_type"] == "release_published"
    assert ev2[0]["transition"] == "PENDING->RELEASE_PUBLISHED"
    assert _is_sha256_hex(ev2[0]["receipt_sha256"])


# ---------------------------------------------------------------------------
# 3. Bounded Backoff, Retry-After, Transient Error Resilience & Zero Runaway Loops
# ---------------------------------------------------------------------------


def test_poll_conditional_endpoint_retry_after_and_transient_errors() -> None:
    state = watcher.empty_watcher_state()

    # 429 with numeric Retry-After bounded by ceiling_seconds
    res_429 = watcher.poll_conditional_endpoint(
        "https://api.example.invalid/checks",
        resource_key="pr:5298",
        state=state,
        fetcher=lambda _u, _h: (429, {"Retry-After": "90"}, b""),
        base_seconds=10.0,
        ceiling_seconds=60.0,
        jitter_ratio=0.0,
    )
    assert res_429["status_code"] == 429
    assert res_429["retry_after_s"] == pytest.approx(60.0)
    assert res_429["next_delay_s"] == pytest.approx(60.0)

    # 503 with Retry-After below ceiling
    res_503 = watcher.poll_conditional_endpoint(
        "https://api.example.invalid/checks",
        resource_key="pr:5298",
        state=state,
        fetcher=lambda _u, _h: (503, {"retry-after": "25"}, b""),
        base_seconds=10.0,
        ceiling_seconds=60.0,
        jitter_ratio=0.0,
    )
    assert res_503["status_code"] == 503
    assert res_503["next_delay_s"] == pytest.approx(25.0)

    # Transient URLError / TimeoutError / OSError do not crash
    for exc in (urllib.error.URLError("dns fail"), TimeoutError("timed out"), OSError("reset")):
        def _raise(_u: str, _h: dict[str, str], _e: Exception = exc) -> Any:
            raise _e

        res_err = watcher.poll_conditional_endpoint(
            "https://api.example.invalid/checks",
            resource_key="pr:5298",
            state=state,
            fetcher=_raise,
            base_seconds=10.0,
            ceiling_seconds=60.0,
            jitter_ratio=0.0,
        )
        assert res_err["status_code"] == 0
        assert res_err["error"] == type(exc).__name__
        assert 0.0 <= res_err["next_delay_s"] <= 60.0


def test_run_reactive_watch_cycle_bounded_callbacks_and_circuit_breaker(tmp_path: Path) -> None:
    # A. Bounded cycles + reactive on_transition callback
    state_path = tmp_path / "watch_state.json"
    received: list[dict[str, Any]] = []
    sleeps: list[float] = []
    call_idx = 0

    def _fetcher(_url: str, _headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            return 200, {"ETag": '"e1"'}, json.dumps({"ci": "GREEN"}).encode("utf-8")
        return 304, {"ETag": '"e1"'}, b""

    res = watcher.run_reactive_watch_cycle(
        "https://api.example.invalid/pr/5298",
        resource_key="pr:5298",
        state_path=state_path,
        fetcher=_fetcher,
        transition_fn=lambda data: [{"event_type": "pr_ci_transition", "to_state": data["ci"]}] if data else [],
        on_transition=received.append,
        max_cycles=2,
        base_seconds=5.0,
        ceiling_seconds=30.0,
        jitter_ratio=0.0,
        rng=random.Random(1),
        sleep_fn=sleeps.append,
    )
    assert res["cycles_run"] == 2
    assert res["halted_reason"] == "max_cycles_reached"
    assert res["exit_code"] == 0
    assert _is_sha256_hex(res["receipt_sha256"])
    assert len(received) == 1
    assert _is_sha256_hex(received[0]["receipt_sha256"])
    assert len(sleeps) == 1
    assert state_path.is_file()

    # B. Error circuit breaker halts early (zero runaway loops)
    def _always_timeout(_url: str, _headers: dict[str, str]) -> Any:
        raise TimeoutError("transient timeout")

    res_cb = watcher.run_reactive_watch_cycle(
        "https://api.example.invalid/pr/5298",
        resource_key="pr:5298:err",
        fetcher=_always_timeout,
        max_cycles=10,
        max_consecutive_errors=2,
        base_seconds=5.0,
        ceiling_seconds=30.0,
        jitter_ratio=0.0,
    )
    assert res_cb["cycles_run"] == 2
    assert res_cb["halted_reason"] == "error_circuit_breaker"
    assert res_cb["exit_code"] == 1
    assert _is_sha256_hex(res_cb["receipt_sha256"])


# ---------------------------------------------------------------------------
# 4. Autopilot RPC Liveness Probe (healthy, degraded, non-zero exit, timeout)
# ---------------------------------------------------------------------------


def test_probe_autopilot_rpc_health_variants(tmp_path: Path) -> None:
    # Healthy via real subprocess command
    healthy = verifier.probe_autopilot_rpc_health(
        tmp_path,
        probe_cmd=[sys.executable, "-c", "print('ok')"],
        timeout_s=10.0,
    )
    assert healthy["ok"] is True
    assert healthy["status"] == "healthy"
    assert healthy["exit_code"] == 0
    assert healthy["read_only"] is True
    assert healthy["latency_ms"] >= 0.0
    assert _is_sha256_hex(healthy["receipt_sha256"])

    # Non-zero exit via real subprocess command
    failing = verifier.probe_autopilot_rpc_health(
        tmp_path,
        probe_cmd=[sys.executable, "-c", "import sys; sys.exit(3)"],
        timeout_s=10.0,
    )
    assert failing["ok"] is False
    assert failing["status"] == "unhealthy"
    assert failing["exit_code"] == 3
    assert "rpc_probe_exit_3" in failing["issues"]
    assert _is_sha256_hex(failing["receipt_sha256"])

    # Degraded via probe_fn
    degraded = verifier.probe_autopilot_rpc_health(
        tmp_path,
        probe_fn=lambda _r: {"ok": True, "status": "degraded", "exit_code": 0, "warnings": ["high_latency"]},
    )
    assert degraded["ok"] is True
    assert degraded["status"] == "degraded"
    assert degraded["exit_code"] == 0
    assert "high_latency" in degraded["warnings"]
    assert _is_sha256_hex(degraded["receipt_sha256"])

    # Timeout via probe_fn
    def _timeout_probe(_r: Path) -> Any:
        raise TimeoutError("rpc timed out")

    timed_out = verifier.probe_autopilot_rpc_health(tmp_path, probe_fn=_timeout_probe)
    assert timed_out["ok"] is False
    assert timed_out["status"] == "unhealthy"
    assert timed_out["exit_code"] == 124
    assert "rpc_probe_timeout" in timed_out["issues"]
    assert _is_sha256_hex(timed_out["receipt_sha256"])


# ---------------------------------------------------------------------------
# 5. Degraded-Daemon Detection & Reactive Health Transitions
# ---------------------------------------------------------------------------


def test_detect_degraded_daemon_and_diff_health_transition(tmp_path: Path) -> None:
    now_s = 1_700_001_000.0
    _setup_healthy_ops(tmp_path, now_s=now_s)

    # Healthy baseline
    rep_ok = verifier.detect_degraded_daemon(
        tmp_path,
        pid_alive_fn=lambda _pid: True,
        now_s=now_s,
    )
    assert rep_ok["degraded"] is False
    assert rep_ok["severity"] == "healthy"
    assert rep_ok["exit_code"] == 0
    assert rep_ok["reasons"] == []
    assert _is_sha256_hex(rep_ok["receipt_sha256"])

    # Degraded via RPC probe warning
    rep_deg = verifier.detect_degraded_daemon(
        tmp_path,
        pid_alive_fn=lambda _pid: True,
        now_s=now_s,
        probe_fn=lambda _r: {"ok": True, "status": "degraded", "exit_code": 0, "warnings": ["slow_tick"]},
    )
    assert rep_deg["degraded"] is True
    assert rep_deg["severity"] == "degraded"
    assert rep_deg["exit_code"] == 1
    assert "slow_tick" in rep_deg["reasons"]

    # Unhealthy via stale PID lock
    rep_bad = verifier.detect_degraded_daemon(
        tmp_path,
        pid_alive_fn=lambda _pid: False,
        now_s=now_s,
    )
    assert rep_bad["degraded"] is True
    assert rep_bad["severity"] == "unhealthy"
    assert rep_bad["exit_code"] == 1
    assert "pid_lock_stale" in rep_bad["reasons"]

    # Reactive health transitions
    t1 = verifier.diff_health_transition("healthy", rep_deg, now_utc="2026-12-30T12:00:00Z")
    assert t1["changed"] is True
    assert t1["transition"] == "healthy->degraded"
    assert _is_sha256_hex(t1["receipt_sha256"])

    t2 = verifier.diff_health_transition("degraded", rep_bad, now_utc="2026-12-30T12:01:00Z")
    assert t2["changed"] is True
    assert t2["transition"] == "degraded->unhealthy"

    t3 = verifier.diff_health_transition("unhealthy", rep_ok, now_utc="2026-12-30T12:02:00Z")
    assert t3["changed"] is True
    assert t3["transition"] == "unhealthy->healthy"
    assert t3["exit_code"] == 0

    t_same = verifier.diff_health_transition("healthy", rep_ok, now_utc="2026-12-30T12:03:00Z")
    assert t_same["changed"] is False
    assert t_same["transition"] == "healthy->healthy"


# ---------------------------------------------------------------------------
# 6. Real Live Entrypoint Dispatch Verification
# ---------------------------------------------------------------------------


def test_live_entrypoints_dispatch_watcher_and_verifier(tmp_path: Path) -> None:
    # Watcher entrypoints
    diff_res = watcher.run_diff_transitions(
        pr_observations=[{"pr_number": 5298, "head_sha": "deadbeef", "ci_state": "GREEN"}],
        release_observations=[{"release_tag": "v7.64.0", "workflow_run_id": 1, "status": "PUBLISHED"}],
        state_path=tmp_path / "watcher_state.json",
    )
    assert diff_res["exit_code"] == 0
    assert _is_sha256_hex(diff_res["receipt_sha256"])
    assert len(diff_res["transitions"]) == 2

    st_res = watcher.run_self_test()
    assert st_res["ok"] is True

    # Verifier entrypoints
    now_s = 1_700_001_000.0
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-b", "main"],
        cwd=repo,
        capture_output=True,
        check=True,
        **windows_silent_subprocess_kwargs(),
    )
    _setup_healthy_ops(repo, now_s=now_s)

    lock_res = verifier.verify_locks_only(repo, pid_alive_fn=lambda _pid: True)
    assert lock_res["ok"] is True
    assert lock_res["read_only"] is True

    probe_res = verifier.probe_autopilot_rpc_health(repo)
    assert probe_res["read_only"] is True
    assert _is_sha256_hex(probe_res["receipt_sha256"])

    parity_res = verifier.verify_workspace_parity(
        repo,
        now_s=now_s,
        pid_alive_fn=lambda _pid: True,
        run_selftest=False,
        run_canary=False,
    )
    assert parity_res["read_only"] is True
    assert parity_res["checks"]["pid_lock"]["ok"] is True
