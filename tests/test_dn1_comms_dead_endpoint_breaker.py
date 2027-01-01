"""Tests for DN-1 #8591 dead-endpoint circuit breaker and lifecycle KeyError fix."""
from __future__ import annotations

import urllib.error
from pathlib import Path
from typing import Any

from fractalpus.comms import push as comms_push_mod
from fractalpus.comms import router as comms_router_mod
from fractalpus.comms.dead_endpoint_breaker import (
    DeadEndpointCircuitBreaker,
    get_default_breaker,
    is_connection_refused_error,
)
from fractalpus.comms.push import comms_push
from fractalpus.supervisor.lifecycle import retire_conversation_tree


def test_is_connection_refused_error_variants() -> None:
    assert is_connection_refused_error(ConnectionRefusedError("refused")) is True
    assert is_connection_refused_error(urllib.error.URLError(ConnectionRefusedError("nope"))) is True
    assert is_connection_refused_error({"error": "[WinError 10061] connection refused"}) is True
    assert is_connection_refused_error("ECONNREFUSED 127.0.0.1:9999") is True
    assert is_connection_refused_error(TimeoutError("timed out")) is False
    assert is_connection_refused_error(None) is False


def test_push_twenty_times_trips_after_threshold_and_short_circuits() -> None:
    endpoint = "http://127.0.0.1:59999"
    breaker = DeadEndpointCircuitBreaker(failure_threshold=3, base_ttl_s=30.0, max_ttl_s=120.0)
    dial_count = 0

    def _dead_dial(_ep: str, _payload: Any) -> None:
        nonlocal dial_count
        dial_count += 1
        raise ConnectionRefusedError("[WinError 10061] No connection could be made")

    results = [
        comms_push(endpoint, {"n": i}, dial_fn=_dead_dial, breaker=breaker, now=100.0)
        for i in range(20)
    ]

    assert dial_count == 3
    assert results[0]["status"] == "connection_refused"
    assert results[0]["circuit_opened"] is False
    assert results[1]["circuit_opened"] is False
    assert results[2]["circuit_opened"] is True
    for r in results[3:]:
        assert r["status"] == "circuit_open"
        assert r["dialed"] is False
        assert r["circuit_open"] is True


def test_half_open_probe_closes_on_success_and_backs_off_on_failure() -> None:
    endpoint = "http://127.0.0.1:58888"
    breaker = DeadEndpointCircuitBreaker(failure_threshold=1, base_ttl_s=10.0, max_ttl_s=60.0)

    def _fail(_ep: str, _payload: Any) -> None:
        raise ConnectionRefusedError("ECONNREFUSED")

    def _ok(_ep: str, _payload: Any) -> dict[str, bool]:
        return {"accepted": True}

    r1 = comms_push(endpoint, {}, dial_fn=_fail, breaker=breaker, now=100.0)
    assert r1["status"] == "connection_refused"
    assert r1["open_until"] == 110.0

    # Still open before cooldown elapses.
    r2 = comms_push(endpoint, {}, dial_fn=_ok, breaker=breaker, now=105.0)
    assert r2["status"] == "circuit_open"

    # Cooldown elapsed -> half-open probe fails -> re-opens with exponential backoff (20s).
    r3 = comms_push(endpoint, {}, dial_fn=_fail, breaker=breaker, now=110.0)
    assert r3["status"] == "connection_refused"
    assert r3["open_until"] == 130.0

    # Second cooldown elapsed -> half-open probe succeeds -> breaker clears.
    r4 = comms_push(endpoint, {}, dial_fn=_ok, breaker=breaker, now=130.0)
    assert r4["status"] == "sent"
    assert r4["ok"] is True
    assert breaker.get_state(endpoint) is None


def test_evict_stale_removes_expired_entries() -> None:
    breaker = DeadEndpointCircuitBreaker(
        failure_threshold=1,
        base_ttl_s=10.0,
        max_ttl_s=20.0,
        stale_after_s=15.0,
    )
    breaker.record_failure("http://127.0.0.1:50001", "10061", now=100.0)
    breaker.record_failure("http://127.0.0.1:50002", "10061", now=120.0)

    # At t=126: 50001 open_until=110 + stale=15 = 125 -> evicted; 50002 open_until=130 -> kept.
    evicted = breaker.evict_stale(now=126.0)
    assert evicted == 1
    assert breaker.tracked_endpoints() == ("http://127.0.0.1:50002",)


def test_push_and_router_share_canonical_breaker_exports() -> None:
    assert comms_push_mod.DeadEndpointCircuitBreaker is DeadEndpointCircuitBreaker
    assert comms_router_mod.DeadEndpointCircuitBreaker is DeadEndpointCircuitBreaker
    assert comms_push_mod.get_default_breaker is get_default_breaker
    assert comms_router_mod.get_default_breaker is get_default_breaker
    assert comms_push_mod.is_connection_refused_error is is_connection_refused_error
    assert comms_router_mod.is_connection_refused_error is is_connection_refused_error


def test_router_records_dead_endpoint_refusal_and_opens_circuit(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    ep_key = "http://127.0.0.1:57777"
    assert comms_router_mod.is_endpoint_circuit_open(ep_key, ops_dir=ops_dir, now=100.0) is False
    rec = comms_router_mod.record_endpoint_refusal(
        ep_key,
        ops_dir=ops_dir,
        ttl_s=60.0,
        reason="[WinError 10061] connection refused",
        now=100.0,
    )
    assert rec["refusal_count"] == 1
    assert comms_router_mod.is_endpoint_circuit_open(ep_key, ops_dir=ops_dir, now=120.0) is True
    assert comms_router_mod.is_endpoint_circuit_open(ep_key, ops_dir=ops_dir, now=161.0) is False


def test_retire_conversation_tree_handles_missing_new_title(tmp_path: Path) -> None:
    def _fake_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        # Simulate ConversationService returning 404/not-found so _retire_conversation_quiet
        # returns a pruned_not_found payload without "new_title" (reproducing KeyError).
        if method == "GetConversation":
            raise RuntimeError(f"404 not found: {payload.get('conversationId')}")
        raise AssertionError(f"Unexpected RPC call: {method}")

    res = retire_conversation_tree(
        "cid-root-missing-title",
        archive=True,
        recursive=False,
        shifts_dir=tmp_path / "shifts",
        repo_root=tmp_path,
        now_utc="2027-01-01T00:00:00Z",
        call_cs_fn=_fake_cs,
    )
    assert res["retired"] == "cid-root-missing-title"
    assert res["new_title"] == ""
    assert res["archived"] is False
