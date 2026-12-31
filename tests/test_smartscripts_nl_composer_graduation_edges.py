"""Behavioral edge-hardening tests for SmartScripts NL composer v2 & graduation pipeline.

Covers UC-3 (#6748):
1. Empty / whitespace / malformed prompts and non-string / non-mapping inputs.
2. Invalid step graphs (missing/duplicate step IDs, dangling dependencies, cycles, malformed steps).
3. Non-finite confidence / pass-rate / error-rate metrics (NaN, inf, -inf, out-of-range, bool-as-number).
4. Corrupt graduation records (non-dict/non-LiveTrajectory entries, non-sequence steps, bad status).
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.graduation_pipeline import (
    crystallize_live_trajectories,
    validate_graduation_promotion_gate,
)
from fractalpus.smartscripts.nl_composer_v2 import (
    DeoptPolicy,
    DeoptPolicyError,
    UnsafeIntentError,
    compose_nl_to_dag,
    normalize_deopt_policy,
    validate_composed_dag,
    validate_safety_rails,
)
from fractalpus.smartscripts.port_graph import PLAN_SCHEMA_VERSION


def _valid_receipt(**overrides: Any) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "status": "graduated",
        "pass_rate": 1.0,
        "error_rate": 0.0,
        "confidence": 0.95,
        "shadow_verify": {"passed": True, "rolled_back": False, "duration_ms": 12.5},
        "canary_receipt": {"passed": True, "confidence": 0.92, "pass_rate": 1.0},
    }
    receipt.update(overrides)
    return receipt


# ---------------------------------------------------------------------------
# 1. Empty / whitespace / malformed prompts & non-string / non-mapping inputs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_intent", ["", "   ", "\t\n  ", None, 123, ["build"], {"a": 1}])
def test_compose_nl_to_dag_rejects_empty_or_non_string_intent(bad_intent: Any) -> None:
    with pytest.raises(UnsafeIntentError):
        compose_nl_to_dag(bad_intent, catalog=[], fail_closed=True)

    result = compose_nl_to_dag(bad_intent, catalog=[], fail_closed=False)
    assert result.ok is False
    assert result.errors


@pytest.mark.parametrize("bad_dag", [None, "dag", 42, [], ("a",)])
def test_validate_composed_dag_rejects_non_mapping(bad_dag: Any) -> None:
    res = validate_composed_dag(bad_dag)
    assert res["ok"] is False
    assert any("mapping" in err for err in res["errors"])


@pytest.mark.parametrize("bad_target", [None, 99, ["step"], object()])
def test_validate_safety_rails_flags_non_string_non_mapping(bad_target: Any) -> None:
    checks = validate_safety_rails(bad_target)
    assert any(c["status"] == "fail" for c in checks)


@pytest.mark.parametrize("bad_on_error", [123, True, ["bailout"], {"mode": "bailout"}])
def test_deopt_policy_rejects_non_string_on_error(bad_on_error: Any) -> None:
    with pytest.raises(DeoptPolicyError):
        DeoptPolicy(on_error=bad_on_error)


def test_normalize_deopt_policy_rejects_invalid_types_and_bool_retries() -> None:
    with pytest.raises(DeoptPolicyError):
        normalize_deopt_policy("bailout")  # type: ignore[arg-type]
    with pytest.raises(DeoptPolicyError):
        normalize_deopt_policy({"on_error": "retry", "max_retries": True})


# ---------------------------------------------------------------------------
# 2. Invalid step graphs (missing/duplicate IDs, dangling deps, cycles, bad steps)
# ---------------------------------------------------------------------------


def test_validate_composed_dag_rejects_missing_and_duplicate_step_ids() -> None:
    dag = {
        "schema_version": PLAN_SCHEMA_VERSION,
        "deopt": {"on_error": "bailout"},
        "steps": [
            {"id": "", "uses": "local/a"},
            {"id": "step_1", "uses": "local/a"},
            {"id": "step_1", "uses": "local/b"},
            "not-a-mapping",
        ],
    }
    res = validate_composed_dag(dag)
    assert res["ok"] is False
    joined = " | ".join(res["errors"])
    assert "missing non-empty string 'id'" in joined
    assert "Duplicate step id" in joined
    assert "must be a mapping" in joined


def test_validate_composed_dag_rejects_dangling_dependency() -> None:
    dag = {
        "schema_version": PLAN_SCHEMA_VERSION,
        "deopt": {"on_error": "bailout"},
        "steps": [
            {"id": "a", "uses": "local/a", "depends_on": ["missing_step"]},
        ],
    }
    res = validate_composed_dag(dag)
    assert res["ok"] is False
    assert any("unknown step" in err for err in res["errors"])


def test_validate_composed_dag_rejects_cycle_and_self_cycle() -> None:
    cycle_dag = {
        "schema_version": PLAN_SCHEMA_VERSION,
        "deopt": {"on_error": "bailout"},
        "steps": [
            {"id": "a", "uses": "local/a", "depends_on": ["b"]},
            {"id": "b", "uses": "local/b", "depends_on": ["a"]},
        ],
    }
    res = validate_composed_dag(cycle_dag)
    assert res["ok"] is False
    assert any("cycle" in err.lower() for err in res["errors"])

    self_cycle_dag = {
        "schema_version": PLAN_SCHEMA_VERSION,
        "deopt": {"on_error": "bailout"},
        "steps": [
            {"id": "a", "uses": "local/a", "depends_on": ["a"]},
        ],
    }
    res_self = validate_composed_dag(self_cycle_dag)
    assert res_self["ok"] is False
    assert any("cycle" in err.lower() for err in res_self["errors"])


def test_validate_composed_dag_accepts_valid_minimal_dag() -> None:
    dag = {
        "schema_version": PLAN_SCHEMA_VERSION,
        "deopt": {"on_error": "bailout"},
        "steps": [
            {"id": "a", "uses": "local/a", "depends_on": []},
            {"id": "b", "uses": "local/b", "depends_on": ["a"]},
        ],
    }
    res = validate_composed_dag(dag)
    assert res["ok"] is True
    assert res["topo_order"] == ["a", "b"]


# ---------------------------------------------------------------------------
# 3. Non-finite confidence / pass-rate / error-rate metrics
# ---------------------------------------------------------------------------


def test_graduation_gate_accepts_valid_receipt() -> None:
    ok, reason = validate_graduation_promotion_gate(_valid_receipt())
    assert ok is True
    assert reason == "ok"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("confidence", math.nan),
        ("confidence", math.inf),
        ("confidence", -math.inf),
        ("confidence", -0.01),
        ("confidence", 1.01),
        ("confidence", True),
        ("pass_rate", math.nan),
        ("pass_rate", math.inf),
        ("pass_rate", 1.5),
        ("pass_rate", False),
        ("error_rate", -math.inf),
        ("error_rate", -0.1),
        ("error_rate", True),
    ],
)
def test_graduation_gate_rejects_bad_top_level_metrics(field: str, value: Any) -> None:
    ok, reason = validate_graduation_promotion_gate(_valid_receipt(**{field: value}))
    assert ok is False
    assert reason != "ok"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("confidence", math.nan),
        ("confidence", 1.2),
        ("confidence", True),
        ("pass_rate", -0.5),
        ("error_rate", math.inf),
    ],
)
def test_graduation_gate_rejects_bad_canary_metrics(field: str, value: Any) -> None:
    receipt = _valid_receipt(canary_receipt={"passed": True, field: value})
    ok, reason = validate_graduation_promotion_gate(receipt)
    assert ok is False
    assert "canary" in reason


# ---------------------------------------------------------------------------
# 4. Corrupt graduation records
# ---------------------------------------------------------------------------


def test_crystallize_skips_corrupt_entries_and_string_steps(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    report = crystallize_live_trajectories(
        [
            None,  # type: ignore[list-item]
            "not-a-trajectory",  # type: ignore[list-item]
            123,  # type: ignore[list-item]
            {"session_id": "s1", "verified": True, "steps": "echo hi"},
            {"session_id": "s2", "verified": True, "steps": ["echo a", "echo b"], "exit_codes": [True, 0]},
        ],
        store_dir=store_dir,
        repo_root=repo_root,
        min_occurrences=1,
        min_steps=2,
    )
    assert report.trajectories_analyzed == 5
    assert report.recurring_candidates == 0
    assert report.graduated_count == 0
