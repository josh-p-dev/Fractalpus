"""Behavioral and adversarial falsification tests for P0-RUC-4 (#10008).

Verifies honest ``engine`` / ``routing_engine`` telemetry across:
- ``NativeCircuitBreaker`` (CLOSED allow/success -> ``native``;
  OPEN/failure -> ``python_fallback``)
- ``NativeHotPathDispatcher`` (native execution -> ``native``;
  fallback -> ``python_fallback``)
- ``single_prepare._run_route_model_bounded`` (live verified native -> ``native``;
  direct fallback / timeout -> ``python_fallback`` receipt)
- ``compounding_vitality_probe._evaluate_loop4_native_routing`` parity.
"""

from __future__ import annotations

import json
import threading
import types
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus.launch_cells import single_prepare
from fractalpus.native_cutover.circuit_breaker import CircuitState, NativeCircuitBreaker
from fractalpus.native_cutover.dispatcher import (
    NativeHotPathDispatcher,
    emit_native_dispatch_ledger,
)
from fractalpus.organ_probes.compounding_vitality_probe import (
    _evaluate_loop4_native_routing,
)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def test_circuit_breaker_closed_allow_and_success_tag_native_and_loop4_healthy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    monkeypatch.setenv("FRACTALPUS_CUTOVER_ORACLE_S0_BIN", "0")
    monkeypatch.delenv("FRACTALPUS_DISABLE_LEDGER", raising=False)

    cb = NativeCircuitBreaker(
        ops_dir / "cb.json", failure_threshold=2, cooldown_seconds=60.0
    )
    assert cb.allow_native("status") is True
    assert cb.last_engine == "python_fallback"
    cb.record_success("status")

    events = _read_jsonl(ops_dir / "capability_ledger.jsonl")
    allow_events = [
        e for e in events if (e.get("detail") or {}).get("action") == "allow_native_noop"
    ]
    success_events = [
        e for e in events if (e.get("detail") or {}).get("action") == "record_success"
    ]
    assert allow_events
    assert success_events
    for evt in allow_events + success_events:
        detail = evt["detail"]
        assert detail["engine"] == "native"
        assert detail["breaker_eval_engine"] == "python_fallback"

    loop4 = _evaluate_loop4_native_routing(ops_dir, min_native_hit_rate=0.5)
    assert loop4["status"] == "HEALTHY"
    assert loop4["native_hits"] >= 2
    assert loop4["python_fallback_hits"] == 0
    assert loop4["native_hit_rate"] == 1.0


def test_circuit_breaker_failure_and_open_dispatcher_fallback_honestly_tag_fallback(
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
    tripped = dispatcher.breaker.trip_open("status", "native_crash")
    assert tripped.state == CircuitState.OPEN
    assert dispatcher.breaker.allow_native("status") is False

    res = dispatcher._run_fallback(
        domain="status",
        reason="circuit_breaker_open",
        fallback_fn=lambda: {"ok": True, "source": "python"},
        t0=0.0,
    )
    assert res.used_native is False
    assert res.fallback_used is True

    events = _read_jsonl(ops_dir / "capability_ledger.jsonl")
    assert events
    failure_events = [
        e for e in events if (e.get("detail") or {}).get("action") == "record_failure"
    ]
    assert failure_events
    assert all(e["detail"]["engine"] == "python_fallback" for e in failure_events)

    dispatcher_fallback_events = [
        e
        for e in events
        if (e.get("detail") or {}).get("fallback_reason") == "circuit_breaker_open"
    ]
    assert dispatcher_fallback_events
    assert all(
        e["detail"]["engine"] == "python_fallback" for e in dispatcher_fallback_events
    )

    loop4 = _evaluate_loop4_native_routing(ops_dir, min_native_hit_rate=0.5)
    assert loop4["status"] == "UNHEALTHY"
    assert loop4["native_hits"] == 0
    assert loop4["python_fallback_hits"] >= 2
    assert loop4["native_hit_rate"] == 0.0


def test_emit_native_dispatch_ledger_tags_honest_engine(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    ledger = ops_dir / "capability_ledger.jsonl"

    emit_native_dispatch_ledger(
        ledger, domain="status", used_native=True, elapsed_ms=1.2
    )
    emit_native_dispatch_ledger(
        ledger,
        domain="status",
        used_native=False,
        elapsed_ms=5.4,
        fallback_reason="native_timeout",
    )

    rows = _read_jsonl(ledger)
    native_rows = [r for r in rows if r.get("used_native") is True]
    fallback_rows = [r for r in rows if r.get("used_native") is False]
    assert native_rows
    assert fallback_rows
    assert all(r["detail"]["engine"] == "native" for r in native_rows)
    assert all(r["detail"]["engine"] == "python_fallback" for r in fallback_rows)

    loop4 = _evaluate_loop4_native_routing(ops_dir, min_native_hit_rate=0.5)
    assert loop4["status"] == "HEALTHY"
    assert loop4["native_hits"] == len(native_rows)
    assert loop4["python_fallback_hits"] == len(fallback_rows)
    assert loop4["native_hit_rate"] == 0.5


def test_single_prepare_emits_live_native_route_receipt_without_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    monkeypatch.setattr(
        single_prepare._route_cache,
        "resolve_active_binary_sha256",
        lambda _cwd: "abc123def456",
    )
    monkeypatch.setattr(
        single_prepare._route_cache,
        "resolve_config_fingerprint",
        lambda _cwd: "cfg01",
    )
    monkeypatch.setattr(
        single_prepare._route_cache,
        "load_cached_route_decision",
        lambda **_kw: None,
    )
    single_prepare._ROUTE_MEMO_CACHE.clear()

    def _fake_route(*_args: Any, **_kwargs: Any) -> tuple[str, dict[str, Any]]:
        return "model-native-v1", {
            "routing_engine": "native",
            "binary_sha256": "abc123def456",
            "selection_receipt": {
                "engine": "native",
                "topology": "sniper",
                "binary_sha256": "abc123def456",
            },
        }

    lf = types.SimpleNamespace(_route_launch_model=_fake_route)
    model, policy = single_prepare._run_route_model_bounded(
        lf,
        ob=object(),
        pcp_level="L3",
        norm_bus_lvl="l3",
        pcp_role="builder",
        explicit="",
        tags=[],
        cwd=tmp_path,
        title="t",
        brief_text="b",
        owned_globs=[],
        slot="p0-ruc-4",
        epic="10000",
        disable_cache=True,
    )
    assert model == "model-native-v1"
    assert isinstance(policy, dict)

    receipts = _read_jsonl(ops_dir / "bus_routing_receipts.jsonl")
    assert len(receipts) == 1
    assert receipts[0]["routing_engine"] == "native"
    assert receipts[0]["engine"] == "native"
    assert receipts[0]["cache_hit"] is False
    assert receipts[0]["source"] == "single_prepare_live"
    assert receipts[0]["binary_sha256"] == "abc123def456"

    loop4 = _evaluate_loop4_native_routing(ops_dir, min_native_hit_rate=0.5)
    assert loop4["status"] == "HEALTHY"
    assert loop4["native_hits"] == 1
    assert loop4["python_fallback_hits"] == 0
    assert loop4["native_hit_rate"] == 1.0


def test_single_prepare_emits_honest_python_fallback_receipt_on_fallback_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"models": {"l3": "model-timeout-fb"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        single_prepare._route_cache,
        "resolve_active_binary_sha256",
        lambda _cwd: "",
    )
    monkeypatch.setattr(
        single_prepare._route_cache,
        "resolve_config_fingerprint",
        lambda _cwd: "cfg01",
    )
    monkeypatch.setattr(
        single_prepare._route_cache,
        "load_cached_route_decision",
        lambda **_kw: None,
    )
    single_prepare._ROUTE_MEMO_CACHE.clear()

    def _fake_fallback_route(*_args: Any, **_kwargs: Any) -> tuple[str, dict[str, Any]]:
        return "model-py-fb", {
            "routing_engine": "python_fallback",
            "fallback_reason": "native_binary_missing",
        }

    lf_fb = types.SimpleNamespace(_route_launch_model=_fake_fallback_route)
    model_fb, _ = single_prepare._run_route_model_bounded(
        lf_fb,
        ob=object(),
        pcp_level="L3",
        norm_bus_lvl="l3",
        pcp_role="builder",
        explicit="",
        tags=[],
        cwd=tmp_path,
        title="t",
        brief_text="b",
        owned_globs=[],
        slot="p0-ruc-4-fb",
        epic="10000",
        disable_cache=True,
    )
    assert model_fb == "model-py-fb"

    release = threading.Event()
    monkeypatch.setenv("FRACTALPUS_LAUNCH_ROUTE_BUDGET_S", "0.05")

    def _slow_route(*_args: Any, **_kwargs: Any) -> tuple[str, dict[str, Any]]:
        release.wait(timeout=2.0)
        return "model-late", {"routing_engine": "native"}

    lf_slow = types.SimpleNamespace(_route_launch_model=_slow_route)
    try:
        model_to, policy_to = single_prepare._run_route_model_bounded(
            lf_slow,
            ob=object(),
            pcp_level="L3",
            norm_bus_lvl="l3",
            pcp_role="builder",
            explicit="",
            tags=[],
            cwd=tmp_path,
            title="t",
            brief_text="b",
            owned_globs=[],
            slot="p0-ruc-4-to",
            epic="10000",
            disable_cache=True,
        )
    finally:
        release.set()

    assert model_to == "model-timeout-fb"
    assert isinstance(policy_to, dict)
    assert policy_to["fallback_reason"] == "route_budget_exceeded"
    receipts = _read_jsonl(ops_dir / "bus_routing_receipts.jsonl")
    assert len(receipts) == 2
    assert receipts[0]["routing_engine"] == "python_fallback"
    assert receipts[0]["fallback_reason"] == "native_binary_missing"
    assert receipts[1]["routing_engine"] == "python_fallback"
    assert receipts[1]["fallback_reason"] == "route_budget_exceeded"

    loop4 = _evaluate_loop4_native_routing(ops_dir, min_native_hit_rate=0.5)
    assert loop4["status"] == "UNHEALTHY"
    assert loop4["native_hits"] == 0
    assert loop4["python_fallback_hits"] == 2
