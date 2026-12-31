"""Tests for World-Fabric read-share telemetry ledger, coherency witness, and Gen-3 organ."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fractalpus.mcp_server.discovery import discover_gen3_organs
from fractalpus.mcp_server.gen3_organs import world_fabric_read_share_organ
from fractalpus.world_fabric.read_share_metrics import (
    ReadShareLedger,
    verify_witness_receipt,
)


def test_concurrent_multi_agent_read_share_scaling() -> None:
    """12 concurrent agents sharing keys exhibit positive lift, reuse, and savings."""
    ledger = ReadShareLedger()
    cache_lock = threading.Lock()
    populated_keys: set[str] = set()
    keys = ("region_header", "region_nav", "region_body", "region_footer")
    num_agents = 12

    def worker(agent_idx: int) -> int:
        agent_id = f"agent_{agent_idx}"
        local_lookups = 0
        for key in keys:
            with cache_lock:
                is_hit = key in populated_keys
                if not is_hit:
                    populated_keys.add(key)
            ledger.record_lookup(
                agent_id,
                key,
                hit=is_hit,
                latency_ms=4.0 if is_hit else 120.0,
                cost_usd=0.001 if is_hit else 0.05,
                cold_baseline_latency_ms=120.0,
                cold_baseline_cost_usd=0.05,
                entry_version=1,
                current_version=1,
                write_back=not is_hit,
            )
            local_lookups += 1
        return local_lookups

    with ThreadPoolExecutor(max_workers=num_agents) as executor:
        counts = list(executor.map(worker, range(num_agents)))

    assert sum(counts) == num_agents * len(keys)
    summary = ledger.summarize_scaling()
    assert summary.total_lookups == num_agents * len(keys)
    assert summary.hits + summary.misses == summary.total_lookups
    assert summary.active_agents == num_agents
    assert summary.unique_keys == len(keys)
    assert sum(c["lookups"] for c in summary.per_agent_counts.values()) == summary.total_lookups
    assert summary.hit_rate_n > summary.hit_rate_1
    assert summary.read_share_lift > 0.0
    assert summary.cross_agent_reuse_ratio > 0.0
    assert summary.latency_reduction_pct > 0.0
    assert summary.cost_reduction_pct > 0.0
    assert summary.coherency_verified is True
    assert summary.coherency_fault_rate == 0.0
    assert len(summary.hit_rate_by_agent_count) == num_agents


def test_coherency_fault_and_witness_receipt_integrity() -> None:
    """Stale-read fault flips coherency_verified and tampering fails SHA-256 verification."""
    ledger = ReadShareLedger()
    ledger.record_lookup(
        "agent_1",
        "region_header",
        hit=False,
        latency_ms=100.0,
        cost_usd=0.04,
        cold_baseline_latency_ms=100.0,
        cold_baseline_cost_usd=0.04,
        entry_version=5,
        current_version=5,
        write_back=True,
    )
    stale_receipt = ledger.record_lookup(
        "agent_2",
        "region_header",
        hit=True,
        latency_ms=5.0,
        cost_usd=0.001,
        cold_baseline_latency_ms=100.0,
        cold_baseline_cost_usd=0.04,
        entry_version=3,
        current_version=5,
    )

    assert stale_receipt.stale_read_fault is True
    summary = ledger.summarize_scaling()
    assert summary.stale_read_faults == 1
    assert summary.coherency_fault_rate > 0.0
    assert summary.coherency_verified is False

    witness = ledger.to_witness_receipt()
    assert verify_witness_receipt(witness) is True

    tampered = dict(witness)
    tampered["coherency_verified"] = True
    assert verify_witness_receipt(tampered) is False


def test_gen3_organ_live_entrypoint_and_discovery(tmp_path: Path) -> None:
    """Organ handle supports full lifecycle and is cleanly discovered by Gen-3 loader."""
    session_id = "test_session_read_share"
    status_res = world_fabric_read_share_organ.handle(
        {"action": "status", "session_id": session_id, "reset": True},
        tmp_path,
    )
    assert status_res["ok"] is True
    assert status_res["organ"] == "world_fabric_read_share"
    assert status_res["total_lookups"] == 0
    assert status_res["coherency_verified"] is True

    miss_res = world_fabric_read_share_organ.handle(
        {
            "action": "record_lookup",
            "session_id": session_id,
            "agent_id": "agent_1",
            "cache_key": "region_header",
            "hit": False,
            "latency_ms": 90.0,
            "cost_usd": 0.03,
            "cold_baseline_latency_ms": 90.0,
            "cold_baseline_cost_usd": 0.03,
            "write_back": True,
        },
        tmp_path,
    )
    assert miss_res["ok"] is True
    assert miss_res["receipt"]["sequence"] == 1

    hit_res = world_fabric_read_share_organ.handle(
        {
            "action": "record_lookup",
            "session_id": session_id,
            "agent_id": "agent_2",
            "cache_key": "region_header",
            "hit": True,
            "latency_ms": 3.0,
            "cost_usd": 0.001,
            "cold_baseline_latency_ms": 90.0,
            "cold_baseline_cost_usd": 0.03,
        },
        tmp_path,
    )
    assert hit_res["ok"] is True
    assert hit_res["receipt"]["cross_agent_reuse"] is True

    summary_res = world_fabric_read_share_organ.handle(
        {"action": "summarize_scaling", "session_id": session_id},
        tmp_path,
    )
    assert summary_res["ok"] is True
    assert summary_res["witness_valid"] is True
    assert summary_res["summary"]["active_agents"] == 2
    assert summary_res["summary"]["cross_agent_reuse_hits"] == 1
    assert summary_res["plain_english_summary"]

    unknown_res = world_fabric_read_share_organ.handle(
        {"action": "not_a_real_action", "session_id": session_id},
        tmp_path,
    )
    assert unknown_res["ok"] is False

    errors: list[dict[str, str]] = []
    organs = discover_gen3_organs(record_errors=errors)
    assert errors == []
    by_name = {entry["name"]: entry for entry in organs}
    assert "world_fabric_read_share" in by_name
    discovered_res = by_name["world_fabric_read_share"]["handle"](
        {"action": "status", "session_id": session_id},
        tmp_path,
    )
    assert discovered_res["ok"] is True
    assert discovered_res["total_lookups"] == 2
