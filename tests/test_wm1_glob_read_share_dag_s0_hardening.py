"""WM-1 hardening & native CLI JSON parity tests for Blood S0 crates.

Covers:
- fractalpus-native/disjoint_glob_s0
- fractalpus-native/read_share_metrics_s0
- fractalpus-native/smartscript_dag_s0

Verifies:
1. Native CLI JSON parity vs Python reference/stdlib behavior (skipped when the
   corresponding native binary is not built on the current host).
2. Fail-closed checks on invalid/malformed inputs (bad JSON, duplicate slots,
   negative/overflow metrics, cycles, self-loops, missing deps, duplicate node IDs).
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
from pathlib import Path

import pytest

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from test_disjoint_glob_s0_parity import _CASES as GLOB_CASES
from test_disjoint_glob_s0_parity import _py_arbitrate
from test_smartscript_dag_s0_bench import (
    EDGE_CASES as DAG_EDGE_CASES,
)
from test_smartscript_dag_s0_bench import (
    ERROR_CYCLE_DETECTED,
    ERROR_DUPLICATE_NODE_ID,
    ERROR_MISSING_DEPENDENCY,
    ERROR_SELF_LOOP,
    reference_kahn_dag_s0,
)

from fractalpus.smartscripts.blood_motif_bridge import resolve_smartscript_dag_s0_binary
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.world_fabric.native_read_share_metrics_bridge import (
    score_read_share_metrics,
    score_read_share_metrics_stdlib,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _find_native_binary(crate_name: str) -> Path | None:
    for rel in (
        f"fractalpus-native/{crate_name}/build/debug/{crate_name}.exe",
        f"fractalpus-native/{crate_name}/build/release/{crate_name}.exe",
        f"fractalpus-native/{crate_name}/build/debug/{crate_name}",
        f"fractalpus-native/{crate_name}/build/release/{crate_name}",
    ):
        candidate = _REPO_ROOT / rel
        if candidate.is_file():
            return candidate
    return None


def _run_cli_json(binary: Path, raw_input: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(binary)],
        input=raw_input,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15.0,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )


def _assert_fail_closed_invalid_json(binary: Path) -> None:
    for bad_input in ("", "{not-json", "[]"):
        proc = _run_cli_json(binary, bad_input)
        if proc.returncode != 0:
            continue
        parsed = json.loads(proc.stdout)
        assert isinstance(parsed, dict)
        assert parsed.get("ok") is False, f"{binary.name} accepted invalid JSON: {bad_input!r}"


# ---------------------------------------------------------------------------
# 1. disjoint_glob_s0 hardening & parity
# ---------------------------------------------------------------------------


def test_disjoint_glob_s0_duplicate_slot_and_lock_conflict_fail_closed() -> None:
    dup_slot = {
        "op": "arbitrate",
        "lanes": [
            {"slot": "same", "files": ["src/a.py"], "owned_globs": [], "dependencies": []},
            {"slot": "same", "files": ["src/b.py"], "owned_globs": [], "dependencies": []},
        ],
        "active_locks": [],
    }
    res_dup = _py_arbitrate(dup_slot)
    assert res_dup["ok"] is True
    assert res_dup["disjoint_verified"] is False
    assert res_dup["overlap_count"] >= 1
    assert res_dup["merge_conflict_count"] >= 1

    lock_conflict = {
        "op": "arbitrate",
        "lanes": [
            {"slot": "writer", "files": ["src/locked.py"], "owned_globs": [], "dependencies": []},
        ],
        "active_locks": [{"path": "src/locked.py", "owner": "other"}],
    }
    res_lock = _py_arbitrate(lock_conflict)
    assert res_lock["ok"] is True
    assert res_lock["disjoint_verified"] is False
    assert res_lock["lock_conflict_count"] == 1


def test_disjoint_glob_s0_native_cli_parity_and_invalid_json() -> None:
    binary = _find_native_binary("disjoint_glob_s0")
    if binary is None:
        pytest.skip("disjoint_glob_s0 native binary not built on this host")

    _assert_fail_closed_invalid_json(binary)
    for case_name, payload in GLOB_CASES:
        py_res = _py_arbitrate(payload)
        proc = _run_cli_json(binary, json.dumps(payload, separators=(",", ":")))
        assert proc.returncode == 0, f"{case_name}: stderr={proc.stderr!r}"
        native_res = json.loads(proc.stdout)
        assert native_res["ok"] == py_res["ok"], case_name
        assert native_res["lane_count"] == py_res["lane_count"], case_name
        assert native_res["disjoint_verified"] == py_res["disjoint_verified"], case_name
        assert native_res["overlap_count"] == py_res["overlap_count"], case_name
        assert len(native_res["lock_conflicts"]) == py_res["lock_conflict_count"], case_name
        assert native_res["merge_conflict_count"] == py_res["merge_conflict_count"], case_name


# ---------------------------------------------------------------------------
# 2. read_share_metrics_s0 hardening & parity
# ---------------------------------------------------------------------------


def test_read_share_metrics_s0_invalid_and_overflow_inputs_clamped() -> None:
    overflow = {
        "total_lookups": 10,
        "hits": 8,
        "stale_read_faults": 12,
        "cross_agent_reuse_hits": 20,
        "solo_hits": 15,
        "active_agents": 4,
        "unique_keys": 0,
        "total_latency_ms": 50.0,
        "total_cold_latency_ms": 100.0,
        "total_cost_usd": 1.0,
        "total_cold_cost_usd": 2.0,
        "bytes_served": 2000,
        "cold_baseline_bytes": 1000,
    }
    res = score_read_share_metrics_stdlib(overflow)
    assert res["ok"] is True
    assert res["valid_hits"] == 0
    assert res["hit_rate_n"] == 0.0
    assert res["hit_rate_1"] == 1.0
    assert res["cross_agent_reuse_ratio"] == 1.0
    assert res["coherency_fault_rate"] == 1.0
    assert res["coherency_verified"] is False
    assert res["bytes_saved"] == 0

    negative = {
        "total_lookups": -1,
        "hits": -2,
        "stale_read_faults": -3,
        "cross_agent_reuse_hits": -4,
        "solo_hits": -5,
        "active_agents": -6,
        "unique_keys": -7,
        "total_latency_ms": -8.0,
        "total_cold_latency_ms": -9.0,
        "total_cost_usd": -1.0,
        "total_cold_cost_usd": -2.0,
        "bytes_served": -10,
        "cold_baseline_bytes": -20,
    }
    neg_res = score_read_share_metrics_stdlib(negative)
    assert neg_res["ok"] is False


def test_read_share_metrics_s0_native_cli_parity_and_invalid_json() -> None:
    binary = _find_native_binary("read_share_metrics_s0")
    if binary is None:
        pytest.skip("read_share_metrics_s0 native binary not built on this host")

    _assert_fail_closed_invalid_json(binary)
    payload = {
        "total_lookups": 10,
        "hits": 8,
        "stale_read_faults": 2,
        "cross_agent_reuse_hits": 4,
        "solo_hits": 3,
        "active_agents": 3,
        "unique_keys": 2,
        "total_latency_ms": 25.0,
        "total_cold_latency_ms": 100.0,
        "total_cost_usd": 1.0,
        "total_cold_cost_usd": 4.0,
        "bytes_served": 300,
        "cold_baseline_bytes": 1000,
    }
    py_res = score_read_share_metrics_stdlib(payload)
    native_res = score_read_share_metrics(payload, prefer_native=True)
    assert native_res["ok"] is True
    assert native_res["valid_hits"] == py_res["valid_hits"]
    assert native_res["coherency_verified"] is py_res["coherency_verified"]
    assert native_res["bytes_saved"] == py_res["bytes_saved"]
    for key in (
        "hit_rate_n",
        "hit_rate_1",
        "read_share_lift",
        "cross_agent_reuse_ratio",
        "fan_out_multiplier",
        "latency_reduction_pct",
        "cost_reduction_pct",
        "coherency_fault_rate",
    ):
        assert math.isclose(native_res[key], py_res[key], rel_tol=1e-6, abs_tol=1e-6), key


# ---------------------------------------------------------------------------
# 3. smartscript_dag_s0 hardening & parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case_name", "expected_error"),
    [
        ("self_loop", ERROR_SELF_LOOP),
        ("two_cycle", ERROR_CYCLE_DETECTED),
        ("three_cycle", ERROR_CYCLE_DETECTED),
        ("missing_dependency", ERROR_MISSING_DEPENDENCY),
        ("duplicate_node_id", ERROR_DUPLICATE_NODE_ID),
    ],
)
def test_smartscript_dag_s0_fail_closed_error_codes(case_name: str, expected_error: str) -> None:
    plan, _expected = DAG_EDGE_CASES[case_name]
    res = reference_kahn_dag_s0(plan)
    assert res["ok"] is False
    assert res["topo_order"] == []
    assert res["waves"] == []
    assert res["error_code"] == expected_error


def test_smartscript_dag_s0_native_cli_parity_and_invalid_json() -> None:
    bin_path, _source = resolve_smartscript_dag_s0_binary()
    if bin_path is None:
        pytest.skip("smartscript_dag_s0 native binary not built on this host")

    _assert_fail_closed_invalid_json(bin_path)
    for case_name, (plan, _expected) in sorted(DAG_EDGE_CASES.items()):
        py_res = reference_kahn_dag_s0(plan)
        proc = _run_cli_json(bin_path, json.dumps(plan))
        assert proc.returncode == 0, f"{case_name}: stderr={proc.stderr!r}"
        native_res = json.loads(proc.stdout)
        assert bool(native_res.get("ok")) == py_res["ok"], case_name
        assert list(native_res.get("topo_order", [])) == py_res["topo_order"], case_name
        assert [list(w) for w in native_res.get("waves", [])] == py_res["waves"], case_name
        assert native_res.get("error_code") == py_res["error_code"], case_name
