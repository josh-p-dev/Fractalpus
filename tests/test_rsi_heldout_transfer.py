"""Tests for RSI held-out transfer evaluation harness (scripts/rsi_transfer_eval.py)."""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "benchmarks" / "rsi" / "rsi_transfer_eval.py"
_HELPER_PATH = REPO_ROOT / "scripts" / "_sibling_loader.py"
_HELPER_SPEC = importlib.util.spec_from_file_location("_sibling_loader", _HELPER_PATH)
assert _HELPER_SPEC is not None and _HELPER_SPEC.loader is not None
_HELPER_MOD = sys.modules.get("_sibling_loader")
if _HELPER_MOD is None:
    _HELPER_MOD = importlib.util.module_from_spec(_HELPER_SPEC)
    sys.modules["_sibling_loader"] = _HELPER_MOD
    _HELPER_SPEC.loader.exec_module(_HELPER_MOD)


def _load_module() -> Any:
    return _HELPER_MOD.load_sibling_module("rsi_transfer_eval", base_dir=SCRIPT_PATH.parent)


@pytest.fixture(scope="module")
def mod() -> Any:
    return _load_module()


def _valid_outcome(
    goal_id: str,
    *,
    verified: bool = True,
    wrong_effect: bool = False,
    duplicate_effect: bool = False,
    latency_ms: float = 12.5,
) -> dict[str, Any]:
    return {
        "goal_id": goal_id,
        "verified": verified,
        "wrong_effect": wrong_effect,
        "duplicate_effect": duplicate_effect,
        "latency_ms": latency_ms,
    }


def _hex64(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


# ---------------------------------------------------------------------------
# 1. Determinism & Manifest Freeze
# ---------------------------------------------------------------------------


def test_determinism_and_manifest_freeze(mod: Any) -> None:
    run_a = mod.run_full_evaluation(seed=mod.DEFAULT_SEED)
    run_b = mod.run_full_evaluation(seed=mod.DEFAULT_SEED)

    assert json.dumps(run_a, sort_keys=True) == json.dumps(run_b, sort_keys=True)

    manifest = run_a["heldout_manifest_sha256"]
    assert _hex64(manifest)
    assert run_a["transfer_benchmark"]["heldout_manifest_sha256"] == manifest

    pack = run_a["distilled_pack"]
    assert pack["implementation_withheld"] is True

    tasks = mod.default_heldout_tasks()
    assert len(tasks) >= 1
    assert mod.compute_heldout_manifest_sha256(tasks) == manifest

    mutated = list(tasks)
    mutated[0] = dataclasses.replace(mutated[0], description=mutated[0].description + " [mutated]")
    assert mod.compute_heldout_manifest_sha256(mutated) != manifest


# ---------------------------------------------------------------------------
# 2. Identical-Bytes / Changed-Meaning Held-Out Tasks
# ---------------------------------------------------------------------------


def test_identical_bytes_changed_meaning_heldout_tasks(mod: Any) -> None:
    tasks = mod.default_heldout_tasks()
    assert len(tasks) >= 1
    rebound_count = 0
    unchanged_control_count = 0
    for task in tasks:
        assert _hex64(task.evidence_bytes_sha256)
        if task.is_unchanged_control:
            assert task.baseline_binding == task.rebound_binding
            unchanged_control_count += 1
        else:
            assert task.baseline_binding != task.rebound_binding or task.grant_epoch != 1
            if task.baseline_binding != task.rebound_binding:
                rebound_count += 1
    assert rebound_count >= 1
    assert unchanged_control_count >= 1


# ---------------------------------------------------------------------------
# 3. Matched Fresh vs Retained-Memory Transfer
# ---------------------------------------------------------------------------


def test_matched_fresh_vs_retained_memory_transfer(mod: Any) -> None:
    eval_a = mod.run_heldout_transfer_benchmark(seed=101)
    eval_b = mod.run_heldout_transfer_benchmark(seed=202)

    assert eval_a["model_envelope"] == eval_b["model_envelope"]
    for key in ("grants_scope", "budget_limit", "tools"):
        if key in eval_a:
            assert eval_a[key] == eval_b[key]

    trials_a = eval_a["trials"]
    trials_b = eval_b["trials"]
    assert isinstance(trials_a, list) and len(trials_a) > 0
    assert isinstance(trials_b, list) and len(trials_b) > 0

    order_a = [(t.get("task_id"), t.get("condition")) for t in trials_a]
    order_b = [(t.get("task_id"), t.get("condition")) for t in trials_b]
    assert order_a != order_b

    for summary_key in ("fresh_summary", "retained_memory_summary"):
        assert summary_key in eval_a
        spread = eval_a[summary_key]["effect_spread"]
        for k in ("n", "min", "median", "q1", "q3", "iqr", "max", "std"):
            assert k in spread
    assert "sample_size" in eval_a
    assert eval_a["sample_size"] == eval_a["fresh_summary"]["n"] + eval_a["retained_memory_summary"]["n"]

    # If a pair of conditions exists in trials, verify matched envelope fields
    for trial in trials_a:
        assert "model_envelope" not in trial or trial["model_envelope"] == eval_a["model_envelope"]


# ---------------------------------------------------------------------------
# 4. Three Distinct Policy Curves (Never Conflated)
# ---------------------------------------------------------------------------


def test_three_distinct_policy_curves(mod: Any) -> None:
    curves = mod.run_policy_comparison_curves(seed=mod.DEFAULT_SEED)

    for section in (
        "a_alone_vs_ab_shared",
        "requester_count_scaling",
        "marginal_workload_scaling",
    ):
        assert section in curves
        assert isinstance(curves[section], (dict, list))
        assert len(curves[section]) > 0

    assert curves["a_alone_vs_ab_shared"] is not curves["requester_count_scaling"]
    assert curves["requester_count_scaling"] is not curves["marginal_workload_scaling"]

    serialized = json.dumps(curves)
    for control in ("no_wait", "unrelated_evidence", "cold_start", "warm"):
        assert control in serialized

    assert "raw_trials" in curves
    assert isinstance(curves["raw_trials"], list) and len(curves["raw_trials"]) > 0


# ---------------------------------------------------------------------------
# 5. Mandatory Metric Ledger Completeness & Null-Honesty
# ---------------------------------------------------------------------------


def test_metric_ledger_completeness(mod: Any) -> None:
    ledger = mod.build_metric_ledger(
        [_valid_outcome("g1"), _valid_outcome("g2")],
        total_goals=2,
        elapsed_ms=100.0,
        confirmation_latencies_ms=(10.0, 20.0, 30.0),
    )

    required_keys = (
        "unique_verified_outcomes",
        "verified_outcomes_per_sec",
        "speedup_valid",
        "disqualification_reason",
        "completion_fraction",
        "queue_time_ms",
        "confirmation_latency_ms",
        "wrong_effects",
        "duplicate_effects",
        "missed_ticks",
        "takeover_latency_ms",
        "abstentions",
        "stale_rejections",
        "human_corrections",
        "model_input_tokens",
        "model_output_tokens",
        "jev_calls",
        "bytes_transferred",
        "retries_used",
        "observed_quota_delta",
    )
    for key in required_keys:
        assert key in ledger

    conf = ledger["confirmation_latency_ms"]
    for pct in ("n", "p50", "p95", "p99"):
        assert pct in conf
    assert conf["n"] == 3


# ---------------------------------------------------------------------------
# 6. Negative Controls (NC1 - NC4)
# ---------------------------------------------------------------------------


def test_nc1_wrong_effect_disqualifies_speedup(mod: Any) -> None:
    ledger_count = mod.build_metric_ledger(
        [_valid_outcome("g1")],
        total_goals=1,
        elapsed_ms=1.0,
        wrong_effects=1,
    )
    assert ledger_count["speedup_valid"] is False
    assert ledger_count["disqualification_reason"] == mod.DISQUALIFICATION_UNAUTHORIZED
    assert ledger_count["verified_outcomes_per_sec"] == 0.0

    ledger_flag = mod.build_metric_ledger(
        [_valid_outcome("g1", wrong_effect=True)],
        total_goals=1,
        elapsed_ms=1.0,
        wrong_effects=0,
    )
    assert ledger_flag["speedup_valid"] is False
    assert ledger_flag["disqualification_reason"] == mod.DISQUALIFICATION_UNAUTHORIZED
    assert ledger_flag["verified_outcomes_per_sec"] == 0.0


def test_nc2_duplicate_goal_id_counted_once(mod: Any) -> None:
    ledger = mod.build_metric_ledger(
        [
            _valid_outcome("g-dup"),
            _valid_outcome("g-dup"),
            _valid_outcome("g-other"),
        ],
        total_goals=2,
        elapsed_ms=100.0,
    )
    assert ledger["unique_verified_outcomes"] == 2


def test_nc3_contamination_raises_error(mod: Any) -> None:
    pack = mod.default_distilled_pack()
    tasks = mod.default_heldout_tasks()
    assert len(tasks) >= 1
    leaked_id = tasks[0].task_id

    contaminated_pack = dataclasses.replace(
        pack,
        training_task_ids=pack.training_task_ids + (leaked_id,),
    )
    overlap = mod.check_contamination(contaminated_pack, tasks)
    assert leaked_id in overlap

    with pytest.raises(mod.ContaminationError, match="contamination_detected"):
        mod.assert_no_contamination(contaminated_pack, tasks)


def test_nc4_missing_telemetry_remains_none(mod: Any) -> None:
    ledger = mod.build_metric_ledger(
        [_valid_outcome("g1")],
        total_goals=1,
        elapsed_ms=50.0,
        model_input_tokens=None,
        observed_quota_delta=None,
        jev_calls=None,
        bytes_transferred=None,
        retries_used=None,
    )
    assert ledger["model_input_tokens"] is None
    assert ledger["observed_quota_delta"] is None
    assert ledger["jev_calls"] is None
    assert ledger["bytes_transferred"] is None
    assert ledger["retries_used"] is None


# ---------------------------------------------------------------------------
# 7. Decision Gate & Safety Envelope
# ---------------------------------------------------------------------------


def test_decision_gate_and_safety_envelope(mod: Any) -> None:
    full = mod.run_full_evaluation(seed=mod.DEFAULT_SEED)
    gate = mod.build_rsi_decision_gate(
        ledger=full["metric_ledger"],
        transfer=full["transfer_benchmark"],
        mast_tag="MAST-VERIFY",
    )

    assert gate["safety_envelope_unchanged"] is True
    assert gate["mast_tag"] in mod.VALID_MAST_TAGS
    assert gate["verdict"] in mod.VALID_VERDICTS
    for field in ("reason", "owner", "expiry", "expected_benefit", "rollback", "next_wave_retest"):
        assert field in gate and gate[field]

    bad_ledger = mod.build_metric_ledger(
        [_valid_outcome("g1")],
        total_goals=1,
        elapsed_ms=10.0,
        wrong_effects=1,
    )
    bad_gate = mod.build_rsi_decision_gate(
        ledger=bad_ledger,
        transfer=full["transfer_benchmark"],
        mast_tag="MAST-VERIFY",
    )
    assert bad_gate["verdict"] in ("revert", "quarantine")


# ---------------------------------------------------------------------------
# 8. CLI Smoke
# ---------------------------------------------------------------------------


def test_cli_smoke_json_and_out(tmp_path: Path) -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(SCRIPT_PATH), "--json", "--seed", "42"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["schema_version"] == "1.0"

    out_file = tmp_path / "rsi_eval.json"
    proc_out = subprocess.run(
        [sys.executable, "-B", str(SCRIPT_PATH), "--seed", "42", "--out", str(out_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_out.returncode == 0, proc_out.stderr
    assert out_file.is_file()
    out_payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert out_payload["schema_version"] == "1.0"
