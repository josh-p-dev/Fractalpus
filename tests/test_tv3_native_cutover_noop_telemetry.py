"""Behavioral regression tests for TV-3 (#6706) noop telemetry integrity."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.native_cutover.circuit_breaker import CircuitState, NativeCircuitBreaker
from fractalpus.native_cutover.dispatcher import NativeHotPathDispatcher


def _read_ledger_events(ledger_path: Path, organ_id: str) -> list[dict[str, Any]]:
    if not ledger_path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        cap_id = row.get("capability_id") or row.get("organ_id") or ""
        if organ_id in str(cap_id):
            events.append(row)
    return events


def _event_outcome(event: dict[str, Any]) -> str:
    detail = event.get("detail") or event.get("details") or {}
    if isinstance(detail, dict):
        return str(detail.get("outcome") or "").strip().lower()
    return ""


def test_circuit_breaker_closed_allow_and_noop_success_emit_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    monkeypatch.setenv("FRACTALPUS_CUTOVER_ORACLE_S0_BIN", "0")
    monkeypatch.delenv("FRACTALPUS_DISABLE_LEDGER", raising=False)

    cb = NativeCircuitBreaker(ops_dir / "cb.json", failure_threshold=2, cooldown_seconds=60.0)
    assert cb.allow_native("status") is True
    cb.record_success("status")

    ledger = ops_dir / "capability_ledger.jsonl"
    events = _read_ledger_events(ledger, "fractalpus.native_cutover.circuit_breaker")
    allow_events = [
        e
        for e in events
        if (e.get("detail") or {}).get("action") == "allow_native_noop"
    ]
    success_events = [
        e
        for e in events
        if (e.get("detail") or {}).get("action") == "record_success"
    ]
    assert allow_events, "Expected allow_native_noop event on healthy closed circuit"
    assert all(_event_outcome(e) == "noop" for e in allow_events)
    assert success_events, "Expected record_success event on already-closed circuit"
    assert all(_event_outcome(e) == "noop" for e in success_events)


def test_circuit_breaker_real_failure_and_trip_do_not_emit_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    monkeypatch.setenv("FRACTALPUS_CUTOVER_ORACLE_S0_BIN", "0")
    monkeypatch.delenv("FRACTALPUS_DISABLE_LEDGER", raising=False)

    cb = NativeCircuitBreaker(ops_dir / "cb.json", failure_threshold=2, cooldown_seconds=60.0)
    st1 = cb.record_failure("status", "native_nonzero_exit:1")
    assert st1.failure_count == 1
    assert st1.state == CircuitState.CLOSED

    st2 = cb.trip_open("status", "tampered:sha256_mismatch")
    assert st2.state == CircuitState.OPEN
    assert st2.failure_count >= 2

    # Recovering from OPEN -> CLOSED is a real transition, not a noop
    st3 = cb.record_success("status")
    assert st3.state == CircuitState.CLOSED
    assert st3.failure_count == 0

    ledger = ops_dir / "capability_ledger.jsonl"
    events = _read_ledger_events(ledger, "fractalpus.native_cutover.circuit_breaker")
    failure_events = [
        e
        for e in events
        if (e.get("detail") or {}).get("action") == "record_failure"
    ]
    recovery_events = [
        e
        for e in events
        if (e.get("detail") or {}).get("action") == "record_success"
    ]
    assert failure_events, "Expected record_failure events for failure and trip_open"
    assert all(_event_outcome(e) != "noop" for e in failure_events)
    assert recovery_events, "Expected record_success event for OPEN->CLOSED recovery"
    assert all(_event_outcome(e) != "noop" for e in recovery_events)


def test_dispatcher_env_opt_out_emits_noop_and_failure_preserves_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    monkeypatch.setenv("FRACTALPUS_CUTOVER_ORACLE_S0_BIN", "0")
    monkeypatch.delenv("FRACTALPUS_DISABLE_LEDGER", raising=False)

    dispatcher = NativeHotPathDispatcher(
        tmp_path,
        install_root=tmp_path / "native_bin",
        breaker_path=ops_dir / "cb.json",
        ledger_path=ops_dir / "capability_ledger.jsonl",
        search_path=False,
    )

    # Healthy opt-out pass-through -> outcome="noop"
    res_opt_out = dispatcher._run_fallback(
        domain="status",
        reason="env_opt_out",
        fallback_fn=lambda: {"ok": True},
        t0=0.0,
    )
    assert res_opt_out.value == {"ok": True}
    assert res_opt_out.reason == "env_opt_out"

    # Real failure/timeout -> NOT outcome="noop" and records breaker failure
    res_timeout = dispatcher._run_fallback(
        domain="status",
        reason="native_timeout",
        fallback_fn=lambda: {"ok": False},
        t0=0.0,
        record_cb_failure=True,
    )
    assert res_timeout.reason == "native_timeout"
    assert dispatcher.breaker.get_state("status").failure_count == 1

    ledger = ops_dir / "capability_ledger.jsonl"
    events = _read_ledger_events(ledger, "fractalpus.native_cutover.dispatcher")
    opt_out_events = [
        e
        for e in events
        if (e.get("detail") or {}).get("fallback_reason") == "env_opt_out"
    ]
    timeout_events = [
        e
        for e in events
        if (e.get("detail") or {}).get("fallback_reason") == "native_timeout"
    ]
    assert opt_out_events, "Expected dispatcher event for env_opt_out"
    assert all(_event_outcome(e) == "noop" for e in opt_out_events)
    assert timeout_events, "Expected dispatcher event for native_timeout"
    assert all(_event_outcome(e) != "noop" for e in timeout_events)
