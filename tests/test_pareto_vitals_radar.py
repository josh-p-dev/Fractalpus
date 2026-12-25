from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    BudgetLedger,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.vitals.pareto_radar import (
    compute_pareto_radar,
    format_pareto_radar_table,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def _write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_populated_ops_pareto_jev_budget_and_shifts(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"

    _write_jsonl(
        ops_dir / "role_outcomes.jsonl",
        [
            {
                "role_id": "author",
                "verified_pass": True,
                "first_pass_merge": True,
                "ci_passed": True,
                "latency_sec": 18.0,
                "token_cost_usd": 0.08,
                "rework_cycles": 0,
                "task_family": "vitals",
                "conversation_id": "cid-role-1",
                "recorded_utc": "2026-12-25T09:00:00Z",
            },
        ],
    )

    _write_jsonl(
        ops_dir / "tier_outcomes.jsonl",
        [
            # eco: pass@1 = 0.5, avg_cost = 0.06, avg_wall = 12.0 (frontier: cheapest & fastest)
            {
                "active_gear": "eco",
                "actual_usd": 0.05,
                "cost_per_merged_pr_usd": 0.05,
                "first_pass_ci": True,
                "level": "L3",
                "merged": True,
                "model": "worker-low",
                "pr_number": 101,
                "reward_scalar": 0.8,
                "rework_rounds": 0,
                "role": "author",
                "rolled_back": False,
                "token_estimate": 5000,
                "wall_seconds": 10.0,
            },
            {
                "active_gear": "eco",
                "actual_usd": 0.07,
                "first_pass_ci": False,
                "level": "L3",
                "merged": False,
                "model": "worker-low",
                "reward_scalar": 0.1,
                "rework_rounds": 1,
                "role": "author",
                "rolled_back": False,
                "token_estimate": 7000,
                "wall_seconds": 14.0,
            },
            # cruise: pass@1 = 1.0, avg_cost = 0.10, avg_wall = 20.0 (frontier: highest pass@1)
            {
                "active_gear": "cruise",
                "actual_usd": 0.10,
                "cost_per_merged_pr_usd": 0.10,
                "first_pass_ci": True,
                "level": "L2",
                "merged": True,
                "model": "coord-medium",
                "pr_number": 102,
                "reward_scalar": 1.0,
                "rework_rounds": 0,
                "role": "coordinator",
                "rolled_back": False,
                "token_estimate": 10000,
                "wall_seconds": 20.0,
            },
            {
                "active_gear": "cruise",
                "actual_usd": 0.10,
                "cost_per_merged_pr_usd": 0.10,
                "first_pass_ci": True,
                "level": "L2",
                "merged": True,
                "model": "coord-medium",
                "pr_number": 103,
                "reward_scalar": 1.0,
                "rework_rounds": 0,
                "role": "coordinator",
                "rolled_back": False,
                "token_estimate": 10000,
                "wall_seconds": 20.0,
            },
            # high: pass@1 = 0.5, avg_cost = 0.30, avg_wall = 40.0 (dominated by eco & cruise)
            {
                "active_gear": "high",
                "actual_usd": 0.30,
                "first_pass_ci": True,
                "level": "L1",
                "merged": True,
                "model": "lead-high",
                "pr_number": 104,
                "reward_scalar": 0.6,
                "rework_rounds": 0,
                "role": "lead",
                "rolled_back": False,
                "token_estimate": 30000,
                "wall_seconds": 40.0,
            },
            {
                "active_gear": "high",
                "actual_usd": 0.30,
                "first_pass_ci": False,
                "level": "L1",
                "merged": False,
                "model": "lead-high",
                "reward_scalar": 0.0,
                "rework_rounds": 2,
                "role": "lead",
                "rolled_back": False,
                "token_estimate": 30000,
                "wall_seconds": 40.0,
            },
            # overdrive: pass@1 = 1.0, avg_cost = 0.80, avg_wall = 90.0 (dominated by cruise)
            {
                "active_gear": "overdrive",
                "actual_usd": 0.80,
                "first_pass_ci": True,
                "level": "L0",
                "merged": True,
                "model": "lead-neon",
                "pr_number": 105,
                "reward_scalar": 0.5,
                "rework_rounds": 0,
                "role": "portfolio",
                "rolled_back": False,
                "token_estimate": 80000,
                "wall_seconds": 90.0,
            },
        ],
    )

    _write_jsonl(
        ops_dir / "routing_ledger.jsonl",
        [
            {"event": "route", "source": "thompson", "action": "select", "active_gear": "eco", "level": "L3", "role": "author", "ts": 1000.0},
            {"event": "route", "source": "thompson", "action": "select", "chosen_gear": "cruise", "level": "L2", "role": "coordinator", "ts": 1001.0},
            {"event": "route", "source": "manual", "action": "override", "selected_gear": "high", "level": "L1", "role": "lead", "ts": 1002.0},
        ],
    )

    jev_uncached_cost = estimate_hosted_jev_cost_usd(1_000_000, 0, cache_hit=False)
    jev_cached_cost = estimate_hosted_jev_cost_usd(500_000, 0, cache_hit=True)
    assert jev_uncached_cost is not None
    assert jev_cached_cost == 0.0
    explicit_error_cost = 0.005

    _write_jsonl(
        ops_dir / "jev_receipts.jsonl",
        [
            {
                "answered_model": HOSTED_JEV_MODEL_ID,
                "cache_hit": False,
                "input_tokens": 1_000_000,
                "output_tokens": 0,
                "latency_ms": 40.0,
                "model": HOSTED_JEV_MODEL_ID,
                "status": "ok",
                "ts_utc": "2026-12-25T09:00:00Z",
                "caller_scope": "vitals",
            },
            {
                "answered_model": HOSTED_JEV_MODEL_ID,
                "cache_hit": True,
                "input_tokens": 500_000,
                "output_tokens": 0,
                "latency_ms": 10.0,
                "model": HOSTED_JEV_MODEL_ID,
                "status": "ok",
                "ts_utc": "2026-12-25T09:00:01Z",
                "caller_scope": "vitals",
            },
            {
                "answered_model": HOSTED_JEV_MODEL_ID,
                "cache_hit": False,
                "cost_usd_est": explicit_error_cost,
                "input_tokens": 0,
                "output_tokens": 0,
                "latency_ms": 100.0,
                "model": HOSTED_JEV_MODEL_ID,
                "status": "error",
                "ts_utc": "2026-12-25T09:00:02Z",
                "caller_scope": "vitals",
            },
        ],
    )

    ledger = BudgetLedger(ops_dir / "budget_ledger.db")
    try:
        ledger.set_cap("dogfood_run", 5.0)
        h1 = ledger.reserve("agent-1", "dogfood_run", 0.30, lease_ttl_s=300.0)
        ledger.commit(h1.reservation_id, 0.25)
        h2 = ledger.reserve("agent-2", "dogfood_run", 0.20, lease_ttl_s=300.0)
        ledger.commit(h2.reservation_id, 0.15)
        ledger.reserve("agent-3", "dogfood_run", 0.10, lease_ttl_s=300.0)
    finally:
        ledger.close()

    _write_json(
        shifts_dir / "s0_l0.json",
        {"level": "L0", "role": "portfolio", "conversation_id": "c-l0", "status": "active"},
    )
    _write_json(
        shifts_dir / "s1_l1_a.json",
        {"level": "L1", "role": "lead", "conversation_id": "c-l1-a", "parent_conversation_id": "c-l0", "status": "active"},
    )
    _write_json(
        shifts_dir / "s2_l1_b.json",
        {"level": "L1", "role": "lead", "conversation_id": "c-l1-b", "parent_conversation_id": "c-l0", "successor_cid": "c-l1-b2", "status": "rotated"},
    )
    _write_json(
        shifts_dir / "s3_l1_b2.json",
        {"level": "L1", "role": "lead", "conversation_id": "c-l1-b2", "parent_conversation_id": "c-l0", "predecessor_cid": "c-l1-b", "status": "active"},
    )
    _write_json(
        shifts_dir / "s4_l2.json",
        {"level": "L2", "role": "coord", "conversation_id": "c-l2", "parent_conversation_id": "c-l1-a", "status": "active"},
    )

    report = compute_pareto_radar(repo_root=tmp_path)

    assert report["schema"] == "pareto_vitals_radar_v1"
    assert report["cold_start"] is False
    assert report["elapsed_ms"] < 300.0
    assert report["within_300ms_slo"] is True

    per_gear = report["per_gear"]
    assert per_gear["eco"]["pass_at_1"] == pytest.approx(0.5)
    assert per_gear["eco"]["pareto_frontier"] is True
    assert per_gear["eco"]["dominated_by"] == []

    assert per_gear["cruise"]["pass_at_1"] == pytest.approx(1.0)
    assert per_gear["cruise"]["pareto_frontier"] is True
    assert per_gear["cruise"]["dominated_by"] == []

    assert per_gear["high"]["pass_at_1"] == pytest.approx(0.5)
    assert per_gear["high"]["pareto_frontier"] is False
    assert "eco" in per_gear["high"]["dominated_by"] or "cruise" in per_gear["high"]["dominated_by"]

    assert per_gear["overdrive"]["pass_at_1"] == pytest.approx(1.0)
    assert per_gear["overdrive"]["pareto_frontier"] is False
    assert "cruise" in per_gear["overdrive"]["dominated_by"]

    jev = report["jev_telemetry"]
    assert jev["model_id"] == HOSTED_JEV_MODEL_ID
    assert jev["pricing_basis"] == HOSTED_JEV_PRICING_BASIS
    assert jev["call_count"] == 3
    assert jev["ok_count"] == 2
    assert jev["error_count"] == 1
    assert jev["cache_hit_count"] == 1
    assert jev["p50_latency_ms"] == pytest.approx(40.0)
    assert jev["total_cost_usd"] == pytest.approx(jev_uncached_cost + jev_cached_cost + explicit_error_cost)

    budget = report["budget_summary"]
    assert budget["db_present"] is True
    assert budget["total_spent_usd"] == pytest.approx(0.40)
    assert budget["committed_reservations"] == 2
    assert budget["active_reserved_usd"] == pytest.approx(0.10)
    assert budget["scope_caps_count"] >= 1

    shift_eff = report["shift_efficiency"]
    assert shift_eff["total_shift_files"] == 5
    assert shift_eff["inspected_shifts"] == 5
    assert shift_eff["rotated_shifts"] >= 1
    assert shift_eff["rotation_rate"] > 0.0

    amdahl = report["amdahl_concurrency"]
    assert amdahl["fanout_cap"] is None
    assert amdahl["distinct_levels_observed"] == 4
    assert amdahl["max_observed_parallel_lanes"] >= 2

    routing = report["routing_summary"]
    assert routing["total_decisions"] == 3
    assert routing["by_source"]["thompson"] == 2
    assert routing["by_source"]["manual"] == 1

    rendered = format_pareto_radar_table(report)
    assert "eco" in rendered
    assert "cruise" in rendered
    assert HOSTED_JEV_MODEL_ID in rendered


def test_cold_start_repo_zero_fabricated_metrics(tmp_path: Path) -> None:
    report = compute_pareto_radar(repo_root=tmp_path)

    assert report["schema"] == "pareto_vitals_radar_v1"
    assert report["cold_start"] is True
    assert report["within_300ms_slo"] is True
    assert report["elapsed_ms"] < 300.0
    assert report["amdahl_concurrency"]["fanout_cap"] is None
    assert report["jev_telemetry"]["call_count"] == 0
    assert report["jev_telemetry"]["total_cost_usd"] == 0.0
    assert report["budget_summary"]["db_present"] is False
    assert report["budget_summary"]["total_spent_usd"] == 0.0
    assert report["shift_efficiency"]["total_shift_files"] == 0
    assert report["shift_efficiency"]["inspected_shifts"] == 0
    assert report["routing_summary"]["total_decisions"] == 0

    rendered = format_pareto_radar_table(report)
    assert isinstance(rendered, str)
    assert rendered.strip() != ""


def test_scale_slo_under_300ms(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    ops_dir.mkdir(parents=True, exist_ok=True)
    shifts_dir.mkdir(parents=True, exist_ok=True)

    gears = ("eco", "cruise", "high", "overdrive")
    tier_rows = [
        {
            "active_gear": gears[i % 4],
            "actual_usd": 0.05 + (i % 4) * 0.05,
            "first_pass_ci": (i % 3) != 0,
            "level": f"L{i % 4}",
            "merged": (i % 3) != 0,
            "role": "author",
            "token_estimate": 4000 + (i % 5) * 1000,
            "wall_seconds": 10.0 + (i % 7) * 5.0,
        }
        for i in range(1000)
    ]
    jev_rows = [
        {
            "answered_model": HOSTED_JEV_MODEL_ID,
            "cache_hit": (i % 5) == 0,
            "input_tokens": 1000 + (i % 10) * 200,
            "output_tokens": 0,
            "latency_ms": 15.0 + (i % 50),
            "model": HOSTED_JEV_MODEL_ID,
            "status": "ok" if (i % 20) != 0 else "error",
        }
        for i in range(1000)
    ]
    _write_jsonl(ops_dir / "tier_outcomes.jsonl", tier_rows)
    _write_jsonl(ops_dir / "jev_receipts.jsonl", jev_rows)

    for i in range(600):
        payload = {
            "level": f"L{i % 4}",
            "role": "worker",
            "conversation_id": f"cid-{i}",
            "parent_conversation_id": "cid-root" if i > 0 else None,
            "status": "rotated" if (i % 10) == 0 else "active",
            "successor_cid": f"cid-{i + 1}" if (i % 10) == 0 else None,
        }
        (shifts_dir / f"shift_{i:04d}.json").write_text(json.dumps(payload), encoding="utf-8")

    report = compute_pareto_radar(repo_root=tmp_path)

    assert report["elapsed_ms"] < 300.0
    assert report["within_300ms_slo"] is True
    assert report["shift_efficiency"]["total_shift_files"] == 600
    assert 0 < report["shift_efficiency"]["inspected_shifts"] <= 600
    assert report["amdahl_concurrency"]["fanout_cap"] is None


def test_cli_json_subprocess(tmp_path: Path) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.vitals.pareto_radar",
            "--repo-root",
            str(tmp_path),
            "--json",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    payload = json.loads(proc.stdout)
    assert payload["schema"] == "pareto_vitals_radar_v1"
    assert payload["cold_start"] is True
    assert payload["amdahl_concurrency"]["fanout_cap"] is None
