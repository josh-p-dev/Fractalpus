"""Behavioral and parity tests for Pure-Blood S0 ``share_hit_s0``."""

from __future__ import annotations

import json
import math
import subprocess
import sys
from pathlib import Path

from fractalpus.world_fabric.native_share_hit_bridge import (
    score_ledger_summary,
    score_share_hit,
    score_share_hit_stdlib,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "share_hit_s0"


def test_crate_files_exist_without_bom() -> None:
    pkg = CRATE_DIR / "package.blood"
    src = CRATE_DIR / "src" / "main.blood"
    assert pkg.is_file()
    assert src.is_file()
    assert not pkg.read_bytes().startswith(b"\xef\xbb\xbf")
    assert not src.read_bytes().startswith(b"\xef\xbb\xbf")
    assert "test_cli_live_entrypoint" in src.read_text(encoding="utf-8")


def test_registered_in_workspace_and_cli() -> None:
    ws = (REPO_ROOT / "fractalpus-native" / "workspace.blood").read_text(encoding="utf-8")
    cli = (REPO_ROOT / "fractalpus-native" / "cli" / "package.blood").read_text(encoding="utf-8")
    assert '"share_hit_s0"' in ws
    assert 'name: "share_hit_s0"' in cli


def test_score_stdlib_behavioral_metrics() -> None:
    payload = {
        "total_lookups": 10,
        "hits": 8,
        "stale_read_faults": 1,
        "cross_agent_reuse_hits": 5,
        "solo_hits": 2,
        "active_agents": 4,
        "unique_keys": 2,
        "total_latency_ms": 20.0,
        "total_cold_latency_ms": 100.0,
        "total_cost_usd": 0.25,
        "total_cold_cost_usd": 1.0,
        "bytes_served": 300,
        "cold_baseline_bytes": 1000,
    }
    res = score_share_hit_stdlib(payload)
    assert res["ok"] is True
    assert res["backend"] == "python_stdlib_fallback"
    assert res["valid_hits"] == 7
    assert math.isclose(res["hit_rate_n"], 0.7)
    assert math.isclose(res["hit_rate_1"], 0.2)
    assert math.isclose(res["read_share_lift"], 0.5)
    assert math.isclose(res["cross_agent_reuse_ratio"], 0.625)
    assert math.isclose(res["fan_out_multiplier"], 3.5)
    assert math.isclose(res["latency_reduction_pct"], 80.0)
    assert math.isclose(res["cost_reduction_pct"], 75.0)
    assert math.isclose(res["coherency_fault_rate"], 0.125)
    assert res["coherency_verified"] is False
    assert res["bytes_saved"] == 700


def test_score_zero_and_coherency_verified() -> None:
    res = score_ledger_summary({})
    assert res["ok"] is True
    assert res["valid_hits"] == 0
    assert res["hit_rate_n"] == 0.0
    assert res["fan_out_multiplier"] == 1.0
    assert res["coherency_verified"] is True
    assert res["bytes_saved"] == 0


def test_native_bridge_matches_stdlib_when_available() -> None:
    payload = {
        "total_lookups": 4,
        "hits": 3,
        "stale_read_faults": 0,
        "cross_agent_reuse_hits": 2,
        "solo_hits": 1,
        "active_agents": 3,
        "unique_keys": 2,
        "total_latency_ms": 10.0,
        "total_cold_latency_ms": 50.0,
        "total_cost_usd": 0.1,
        "total_cold_cost_usd": 0.5,
        "bytes_served": 100,
        "cold_baseline_bytes": 400,
    }
    res = score_share_hit(payload, prefer_native=False)
    assert res["ok"] is True
    assert res["coherency_verified"] is True
    assert math.isclose(res["fan_out_multiplier"], 2.0)
    assert res["bytes_saved"] == 300


def test_windows_create_no_window_constant_defined() -> None:
    code = (
        "from fractalpus.world_fabric import native_share_hit_bridge as b; "
        "import json; print(json.dumps({'has_flag': isinstance(b._CREATE_NO_WINDOW, int)}))"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(proc.stdout)["has_flag"] is True


def test_read_share_ledger_summarize_scaling_uses_bridge() -> None:
    from fractalpus.world_fabric.read_share_metrics import ReadShareLedger

    ledger = ReadShareLedger()
    ledger.record_lookup("agent-a", "k1", hit=False, latency_ms=10.0, cold_baseline_latency_ms=10.0)
    ledger.record_lookup("agent-b", "k1", hit=True, latency_ms=1.0, cold_baseline_latency_ms=10.0)
    summary = ledger.summarize_scaling()
    assert summary.total_lookups == 2
    assert summary.hits == 1
    assert summary.cross_agent_reuse_hits == 1
    assert summary.coherency_verified is True
    assert math.isclose(summary.hit_rate_n, 0.5)

