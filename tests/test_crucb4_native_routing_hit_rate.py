"""Adversarial falsification tests for CRUCB-4 (#10068): native routing cutover hit rate."""

from __future__ import annotations

import json
import pathlib
import sys
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from fractalpus.bus.launch_cells import route_cache_cell as rc
from fractalpus.bus.launch_cells import single_prepare as sp
from fractalpus.organ_probes.compounding_vitality_probe import (
    DEFAULT_NATIVE_ROUTING_WINDOW_HOURS,
    _seed_healthy_ops,
    evaluate_compounding_vitality,
)


def _setup_fake_native_bin(tmp_path: pathlib.Path, content: bytes = b"crucb4-bin-v1") -> pathlib.Path:
    bin_path = tmp_path / "bin" / "fractalpus-native.exe"
    bin_path.parent.mkdir(parents=True, exist_ok=True)
    bin_path.write_bytes(content)
    return bin_path


def _make_stub_ob() -> SimpleNamespace:
    return SimpleNamespace(
        _last_policy=None,
        get_last_dispatch_policy=lambda: None,
    )


def _make_lf(route_fn) -> SimpleNamespace:
    return SimpleNamespace(_route_launch_model=route_fn)


def _read_receipts(repo_root: pathlib.Path) -> list[dict]:
    path = rc.resolve_route_receipts_path(repo_root)
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _write_jsonl(path: pathlib.Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_warm_native_reuse_emits_native_receipts_and_passes_loop4(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_LAUNCH_ROUTE_BUDGET_S", raising=False)
    monkeypatch.delenv("FRACTALPUS_ROUTE_CACHE_TTL_S", raising=False)
    fake_bin = _setup_fake_native_bin(tmp_path, b"crucb4-warm-native")
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(fake_bin))
    monkeypatch.setenv("FRACTALPUS_GEAR", "cruise")
    sp._ROUTE_MEMO_CACHE.clear()

    sha = rc.resolve_active_binary_sha256(tmp_path)
    assert sha
    assert rc.resolve_route_cache_ttl_s() >= 1800.0

    calls = {"n": 0}

    def _native_router(*_a, **_kw):
        calls["n"] += 1
        return (
            "native-crucb4-model",
            {
                "routing_engine": "native",
                "binary_sha256": sha,
                "selection_receipt": {
                    "engine": "native",
                    "topology": "SingleAgent",
                    "fallback_reason": None,
                    "binary_sha256": sha,
                },
            },
        )

    lf = _make_lf(_native_router)
    ob = _make_stub_ob()

    # 1. Cold call executes native router and persists to both memo and disk cache.
    model1, pol1 = sp._run_route_model_bounded(
        lf,
        ob,
        pcp_level="L2",
        norm_bus_lvl="l2",
        pcp_role="builder",
        explicit="auto",
        tags=["l2", "builder"],
        cwd=tmp_path,
        title="crucb4 cold",
        brief_text="test",
        owned_globs=[],
        slot="crucb4_1",
        epic="10064",
        disable_cache=False,
    )
    assert model1 == "native-crucb4-model"
    assert pol1 is not None and pol1["routing_engine"] == "native"
    assert calls["n"] == 1

    # 2. Same-process warm reuse hits in-process memo and records an honest native receipt.
    model2, pol2 = sp._run_route_model_bounded(
        lf,
        ob,
        pcp_level="L2",
        norm_bus_lvl="l2",
        pcp_role="builder",
        explicit="auto",
        tags=["l2", "builder"],
        cwd=tmp_path,
        title="crucb4 memo",
        brief_text="test",
        owned_globs=[],
        slot="crucb4_2",
        epic="10064",
        disable_cache=False,
    )
    assert model2 == "native-crucb4-model"
    assert pol2 is not None and pol2["cache_hit"] is True
    assert pol2["cache_source"] == "in_process_route_memo"
    assert calls["n"] == 1

    # 3. Fresh-process warm reuse hits persistent disk cache and records an honest native receipt.
    sp._ROUTE_MEMO_CACHE.clear()
    model3, pol3 = sp._run_route_model_bounded(
        lf,
        ob,
        pcp_level="L2",
        norm_bus_lvl="l2",
        pcp_role="builder",
        explicit="auto",
        tags=["l2", "builder"],
        cwd=tmp_path,
        title="crucb4 disk",
        brief_text="test",
        owned_globs=[],
        slot="crucb4_3",
        epic="10064",
        disable_cache=False,
    )
    assert model3 == "native-crucb4-model"
    assert pol3 is not None and pol3["cache_hit"] is True
    assert pol3["cache_source"] == "persistent_route_cache"
    assert calls["n"] == 1

    receipts = _read_receipts(tmp_path)
    assert len(receipts) == 3
    assert [r["source"] for r in receipts] == [
        "single_prepare_live",
        "in_process_route_memo",
        "persistent_route_cache",
    ]
    assert all(r["routing_engine"] == "native" for r in receipts)

    report = evaluate_compounding_vitality(tmp_path, strict=False)
    loop4 = report["loops"]["native_routing_cutover"]
    assert loop4["healthy"] is True
    assert loop4["status"] == "HEALTHY"
    assert loop4["native_hits"] == 3
    assert loop4["python_fallback_hits"] == 0
    assert loop4["native_hit_rate"] == 1.0


def test_forced_native_failure_is_not_cached_and_fails_loop4(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_bin = _setup_fake_native_bin(tmp_path, b"crucb4-fallback-bin")
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(fake_bin))
    monkeypatch.setenv("FRACTALPUS_GEAR", "cruise")
    sp._ROUTE_MEMO_CACHE.clear()

    calls = {"n": 0}

    def _failing_router(*_a, **_kw):
        calls["n"] += 1
        return (
            "fallback-model",
            {
                "routing_engine": "python_fallback",
                "fallback_reason": "native_crash",
            },
        )

    lf = _make_lf(_failing_router)
    ob = _make_stub_ob()

    for idx in range(2):
        model, pol = sp._run_route_model_bounded(
            lf,
            ob,
            pcp_level="L2",
            norm_bus_lvl="l2",
            pcp_role="builder",
            explicit="auto",
            tags=["l2", "builder"],
            cwd=tmp_path,
            title=f"fail-{idx}",
            brief_text="test",
            owned_globs=[],
            slot=f"crucb4_fail_{idx}",
            epic="10064",
            disable_cache=False,
        )
        assert model == "fallback-model"
        assert pol is not None and pol["routing_engine"] == "python_fallback"

    # Neither in-process memo nor disk cache may store python_fallback decisions.
    assert calls["n"] == 2
    assert not sp._ROUTE_MEMO_CACHE
    assert not rc.resolve_route_cache_path(tmp_path).exists()

    receipts = _read_receipts(tmp_path)
    assert len(receipts) == 2
    assert all(r["routing_engine"] == "python_fallback" for r in receipts)

    report = evaluate_compounding_vitality(tmp_path, strict=False)
    loop4 = report["loops"]["native_routing_cutover"]
    assert loop4["healthy"] is False
    assert loop4["status"] == "UNHEALTHY"
    assert loop4["native_hits"] == 0
    assert loop4["python_fallback_hits"] == 2
    assert loop4["native_hit_rate"] == 0.0


def test_real_timeout_emits_honest_python_fallback_receipt(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_bin = _setup_fake_native_bin(tmp_path, b"crucb4-timeout-bin")
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(fake_bin))
    monkeypatch.setenv("FRACTALPUS_GEAR", "cruise")
    monkeypatch.setenv("FRACTALPUS_LAUNCH_ROUTE_BUDGET_S", "0.05")
    sp._ROUTE_MEMO_CACHE.clear()

    release = threading.Event()

    def _slow_router(*_a, **_kw):
        release.wait(timeout=2.0)
        return ("late-model", {"routing_engine": "native"})

    try:
        _, pol = sp._run_route_model_bounded(
            _make_lf(_slow_router),
            _make_stub_ob(),
            pcp_level="L2",
            norm_bus_lvl="l2",
            pcp_role="builder",
            explicit="auto",
            tags=[],
            cwd=tmp_path,
            title="timeout",
            brief_text="test",
            owned_globs=[],
            slot="crucb4_timeout",
            epic="10064",
            disable_cache=False,
        )
    finally:
        release.set()

    assert pol is not None and pol["fallback_reason"] == "route_budget_exceeded"
    receipts = _read_receipts(tmp_path)
    assert len(receipts) == 1
    assert receipts[0]["routing_engine"] == "python_fallback"
    assert receipts[0]["fallback_reason"] == "route_budget_exceeded"


def test_os_route_budgets_avoid_spurious_cold_start_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_LAUNCH_ROUTE_BUDGET_S", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    assert sp._get_route_budget_s() >= 8.0
    monkeypatch.setattr(sys, "platform", "linux")
    assert sp._get_route_budget_s() >= 5.0


def test_loop4_recency_window_excludes_old_fallbacks_and_catches_recent_regression(
    tmp_path: pathlib.Path,
) -> None:
    now = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)
    old_ts = (now - timedelta(hours=DEFAULT_NATIVE_ROUTING_WINDOW_HOURS + 6.0)).isoformat()
    recent_ts = (now - timedelta(minutes=15)).isoformat()

    _seed_healthy_ops(tmp_path, now_utc=now)
    # Remove untimestamped seed rows' routing impact by replacing capability_ledger with timestamped rows.
    _write_jsonl(
        tmp_path / ".ops" / "capability_ledger.jsonl",
        [
            {"kind": "smartscript", "organ": "pre-pr-verify"},
            {"kind": "specialization", "organ": "specialization_selector"},
        ],
    )

    # Case A: 24 pre-fix historical fallbacks + 5 recent native hits -> HEALTHY inside trailing window.
    old_fallbacks = [
        {"ts_utc": old_ts, "routing_engine": "python_fallback", "fallback_reason": "route_budget_exceeded"}
        for _ in range(24)
    ]
    recent_natives = [
        {"ts_utc": recent_ts, "routing_engine": "native", "source": "persistent_route_cache"}
        for _ in range(5)
    ]
    _write_jsonl(tmp_path / ".ops" / "bus_routing_receipts.jsonl", old_fallbacks + recent_natives)

    report_healthy = evaluate_compounding_vitality(tmp_path, strict=True, now_utc=now)
    loop4_h = report_healthy["loops"]["native_routing_cutover"]
    assert loop4_h["healthy"] is True
    assert loop4_h["status"] == "HEALTHY"
    assert loop4_h["native_hits"] == 5
    assert loop4_h["python_fallback_hits"] == 0
    assert loop4_h["native_hit_rate"] == 1.0
    assert loop4_h["historical_excluded_events"] == 24

    # All-time mode (window_hours=0) honestly sees the historical 5/29 = 0.1724 ratio as UNHEALTHY.
    report_alltime = evaluate_compounding_vitality(
        tmp_path,
        strict=True,
        now_utc=now,
        native_routing_window_hours=0,
    )
    loop4_all = report_alltime["loops"]["native_routing_cutover"]
    assert loop4_all["healthy"] is False
    assert loop4_all["native_hits"] == 5
    assert loop4_all["python_fallback_hits"] == 24
    assert loop4_all["native_hit_rate"] == 0.1724

    # Case B: Recent regression to python_fallback immediately triggers UNHEALTHY even with old native hits.
    old_natives = [
        {"ts_utc": old_ts, "routing_engine": "native"}
        for _ in range(20)
    ]
    recent_regression = [
        {"ts_utc": recent_ts, "routing_engine": "native"},
        {"ts_utc": recent_ts, "routing_engine": "python_fallback"},
        {"ts_utc": recent_ts, "routing_engine": "python_fallback"},
    ]
    _write_jsonl(tmp_path / ".ops" / "bus_routing_receipts.jsonl", old_natives + recent_regression)

    report_reg = evaluate_compounding_vitality(tmp_path, strict=True, now_utc=now)
    loop4_reg = report_reg["loops"]["native_routing_cutover"]
    assert loop4_reg["healthy"] is False
    assert loop4_reg["status"] == "UNHEALTHY"
    assert loop4_reg["native_hits"] == 1
    assert loop4_reg["python_fallback_hits"] == 2
    assert loop4_reg["native_hit_rate"] == 0.3333
    assert loop4_reg["historical_excluded_events"] == 20
