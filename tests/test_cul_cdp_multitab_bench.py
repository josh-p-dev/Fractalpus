"""Pure-unit tests for benchmarks/cul/cul_cdp_multitab_bench.py."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cul.cdp_channel import CDPChannelManager, TargetAllowlist
from fractalpus.cul.errors import KillSwitchError

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT_PATH = _REPO_ROOT / "benchmarks" / "cul" / "cul_cdp_multitab_bench.py"


def test_old_script_removed() -> None:
    assert not (_REPO_ROOT / "scripts" / "cul_cdp_multitab_bench.py").exists()
    assert _SCRIPT_PATH.is_file()


def _load_bench_module():
    spec = importlib.util.spec_from_file_location("cul_cdp_multitab_bench", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_cli_mock_writes_valid_schema(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bench = _load_bench_module()
    out_file = tmp_path / "bench.json"
    rc = bench.main(
        ["--mode", "mock", "--tabs", "1,2,4", "--commands-per-tab", "5", "--output", str(out_file)]
    )
    assert rc == 0
    assert out_file.is_file()

    payload: dict[str, Any] = json.loads(out_file.read_text(encoding="utf-8"))
    printed: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert payload == printed

    for key in (
        "benchmark",
        "mode",
        "browser_path",
        "timestamp_utc",
        "platform",
        "python_version",
        "cpu_count",
        "commands_per_tab",
        "tiers",
    ):
        assert key in payload

    assert payload["benchmark"] == "cul_cdp_multitab_bench"
    assert payload["mode"] == "mock"
    assert payload["browser_path"] is None
    assert payload["commands_per_tab"] == 5
    assert [t["tabs"] for t in payload["tiers"]] == [1, 2, 4]


def test_mock_scaling_metrics_and_concurrency() -> None:
    bench = _load_bench_module()
    payload = bench.run_benchmark(
        tab_counts=[1, 2, 4],
        commands_per_tab=4,
        mode="mock",
        mock_delay_ms=5.0,
    )
    assert payload["mode"] == "mock"
    for tier in payload["tiers"]:
        n = tier["tabs"]
        assert tier["commands_total"] == n * 4
        assert tier["commands_succeeded"] == n * 4
        assert tier["errors"] == 0
        assert tier["throughput_cmds_per_sec"] > 0.0
        assert tier["per_tab_isolation_ok"] is True
        assert tier["max_in_flight"] == n
        assert set(tier["latency_ms"].keys()) == {"min", "p50", "p95", "p99", "max"}
        assert len(tier["per_tab"]) == n
        assert all(tab["succeeded"] == 4 and tab["errors"] == 0 for tab in tier["per_tab"])


def test_kill_switch_halts_dispatch_in_measure_tier() -> None:
    bench = _load_bench_module()
    transport = bench.MockCDPTransport()
    allowlist = TargetAllowlist(allowed_origins=("about:blank",))
    mgr = CDPChannelManager(transport, allowlist)
    mgr.register_tab("t-0", "s-0", "about:blank", url="about:blank")
    mgr.engage_kill_switch("emergency bench stop")

    with pytest.raises(KillSwitchError, match="emergency bench stop"):
        asyncio.run(bench._measure_tier(mgr, [(0, "t-0", "s-0")], commands_per_tab=3))
    assert transport.total_sent == 0


def test_auto_mode_falls_back_to_mock_when_no_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    bench = _load_bench_module()
    monkeypatch.setattr(bench, "find_browser_binary", lambda override="": None)

    payload = bench.run_benchmark(tab_counts=[1, 2], commands_per_tab=2, mode="auto")
    assert payload["mode"] == "mock"
    assert payload["browser_path"] is None
    assert len(payload["tiers"]) == 2


def test_live_mode_raises_when_no_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    bench = _load_bench_module()
    monkeypatch.setattr(bench, "find_browser_binary", lambda override="": None)

    with pytest.raises(RuntimeError, match="No Chromium/Edge binary found"):
        bench.run_benchmark(tab_counts=[1], commands_per_tab=1, mode="live")


def test_summarize_latencies_ms_edge_cases() -> None:
    bench = _load_bench_module()
    assert bench.summarize_latencies_ms([]) == {
        "min": 0.0,
        "p50": 0.0,
        "p95": 0.0,
        "p99": 0.0,
        "max": 0.0,
    }
    assert bench.summarize_latencies_ms([1.23456]) == {
        "min": 1.235,
        "p50": 1.235,
        "p95": 1.235,
        "p99": 1.235,
        "max": 1.235,
    }
    summary = bench.summarize_latencies_ms([10.0, 2.0, 4.0, 8.0, 6.0])
    assert summary["min"] == 2.0
    assert summary["p50"] == 6.0
    assert summary["max"] == 10.0
    assert summary["p50"] <= summary["p95"] <= summary["p99"] <= summary["max"]


def test_mock_16_and_32_tabs_dom_isolation() -> None:
    bench = _load_bench_module()
    payload = bench.run_benchmark(
        tab_counts=[16, 32],
        commands_per_tab=3,
        mode="mock",
        mock_delay_ms=2.0,
    )
    assert payload["mode"] == "mock"
    assert [t["tabs"] for t in payload["tiers"]] == [16, 32]
    for tier in payload["tiers"]:
        n = tier["tabs"]
        assert tier["commands_total"] == n * 3
        assert tier["commands_succeeded"] == n * 3
        assert tier["errors"] == 0
        assert tier["per_tab_isolation_ok"] is True
        assert tier["max_in_flight"] == n
        assert tier["throughput_cmds_per_sec"] > 0.0
        assert set(tier["latency_ms"].keys()) == {"min", "p50", "p95", "p99", "max"}


def test_per_tab_dom_isolation_detects_cross_tab_leak() -> None:
    bench = _load_bench_module()

    class LeakyTransport:
        async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
            return {
                "id": payload["id"],
                "sessionId": payload.get("sessionId", ""),
                "result": {"result": {"type": "string", "value": "leaked-wrong-tab-token"}},
            }

    allowlist = TargetAllowlist(allowed_origins=("about:blank",))
    mgr = CDPChannelManager(LeakyTransport(), allowlist)
    mgr.register_tab("t-0", "s-0", "about:blank", url="about:blank")
    mgr.register_tab("t-1", "s-1", "about:blank", url="about:blank")

    tier, _lat, total_errors = asyncio.run(
        bench._measure_tier(mgr, [(0, "t-0", "s-0"), (1, "t-1", "s-1")], commands_per_tab=2)
    )
    assert tier["per_tab_isolation_ok"] is False
    assert total_errors == 4
    assert tier["errors"] == 4
    assert tier["commands_succeeded"] == 0
