"""Tests for benchmarks/anti_fractalpus_sim.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SIM_PATH = REPO_ROOT / "benchmarks" / "anti_fractalpus_sim.py"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.anti_fractalpus_sim import run_simulation  # noqa: E402

EXPECTED_METRIC_KEYS = {
    "regime",
    "architecture",
    "seed",
    "budget",
    "tasks_completed",
    "tasks_total",
    "coordination_turns_wasted",
    "wall_clock_seconds",
    "failure_retries",
    "retry_amplification",
    "registry_drift_risk",
    "throughput_per_100_budget",
}


def test_determinism_and_seed_validity() -> None:
    run_a = run_simulation(seed=42, budget=200, regime="all")
    run_b = run_simulation(seed=42, budget=200, regime="all")
    assert run_a == run_b

    run_other = run_simulation(seed=99, budget=200, regime="all")
    assert set(run_other["results"].keys()) == {"disjoint_microtasks", "coupled_ambiguous_epic"}
    for reg_data in run_other["results"].values():
        assert set(reg_data.keys()) == {"fractalpus_4tier", "flat_dag_successor"}
        for metrics in reg_data.values():
            assert EXPECTED_METRIC_KEYS.issubset(metrics.keys())
            assert 0.0 <= metrics["registry_drift_risk"] <= 1.0


def test_disjoint_microtasks_flat_dag_wins() -> None:
    payload = run_simulation(seed=42, budget=200, regime="disjoint_microtasks")
    res = payload["results"]["disjoint_microtasks"]
    flat = res["flat_dag_successor"]
    hier = res["fractalpus_4tier"]

    assert flat["throughput_per_100_budget"] > hier["throughput_per_100_budget"]
    assert flat["coordination_turns_wasted"] < hier["coordination_turns_wasted"]
    assert flat["wall_clock_seconds"] < hier["wall_clock_seconds"]


def test_coupled_ambiguous_epic_hierarchy_contains_retries() -> None:
    payload = run_simulation(seed=42, budget=200, regime="coupled_ambiguous_epic")
    res = payload["results"]["coupled_ambiguous_epic"]
    flat = res["flat_dag_successor"]
    hier = res["fractalpus_4tier"]

    assert hier["retry_amplification"] < flat["retry_amplification"]
    assert hier["tasks_completed"] >= flat["tasks_completed"]


@pytest.mark.parametrize("fmt", ["json", "text"])
def test_cli_runs_with_empty_pythonpath(fmt: str) -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = ""
    proc = subprocess.run(
        [sys.executable, str(SIM_PATH), "--seed", "42", "--budget", "200", "--format", fmt],
        env=env,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.returncode == 0
    if fmt == "json":
        parsed = json.loads(proc.stdout)
        assert parsed["seed"] == 42
        assert parsed["budget"] == 200
        assert set(parsed["results"].keys()) == {"disjoint_microtasks", "coupled_ambiguous_epic"}
        for arch_map in parsed["results"].values():
            for metrics in arch_map.values():
                assert EXPECTED_METRIC_KEYS.issubset(metrics.keys())
    else:
        assert "Anti-Fractalpus Simulation" in proc.stdout
        assert "disjoint_microtasks" in proc.stdout
        assert "coupled_ambiguous_epic" in proc.stdout
