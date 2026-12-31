"""Behavioral edge tests for reopen_triggers and null_work_probe hardening."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.epistemic.null_work_probe import probe_custom_runtime
from fractalpus.epistemic.reopen_triggers import (
    ReopenCondition,
    ReopenTriggerRegistry,
    evaluate_effectiveness_gate,
    run_null_work_falsification_probe,
    run_probe_command,
)


def test_effectiveness_gate_rejects_bool_and_non_finite_net_benefit() -> None:
    for bad in (True, False, float("nan"), float("inf"), float("-inf"), "10", None):
        effective, reason = evaluate_effectiveness_gate(
            dry_run=False,
            exposed=True,
            decision_changed=True,
            independent_outcome_verified=True,
            net_benefit=bad,  # type: ignore[arg-type]
            emit_telemetry=False,
        )
        assert effective is False
        assert reason == "non_positive_net_benefit"


def test_reopen_condition_rejects_non_finite_comparison() -> None:
    cond = ReopenCondition(dimension="latency", operator="<", threshold=10.0, metric_key="latency_ms")
    for bad in (float("nan"), float("inf"), float("-inf")):
        matched, reason = cond.evaluate({"latency_ms": bad})
        assert matched is False
        assert reason == "non_finite_comparison:latency_ms"

    bad_thr = ReopenCondition(
        dimension="latency", operator="<", threshold=float("nan"), metric_key="latency_ms"
    )
    matched, reason = bad_thr.evaluate({"latency_ms": 1.0})
    assert matched is False
    assert reason == "non_finite_comparison:latency_ms"


def test_run_probe_command_rejects_invalid_timeout() -> None:
    for bad in (0.0, -1.0, float("nan"), float("inf"), True, "5"):
        res = run_probe_command(
            ("lease-ownership", "59"),
            dry_run=True,
            timeout_s=bad,  # type: ignore[arg-type]
        )
        assert res.executed is False
        assert res.error == "invalid_timeout"


def test_registry_reload_rejects_malformed_affordance_unlock_and_nan(tmp_path: Path) -> None:
    bad_unlock = tmp_path / "bad_unlock.jsonl"
    bad_unlock.write_text(
        json.dumps({"event": "affordance_unlock", "record": {"event_id": "e1"}}) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="malformed_affordance_unlock_record"):
        ReopenTriggerRegistry(bad_unlock)

    nan_log = tmp_path / "nan.jsonl"
    nan_log.write_text('{"event": "evaluation", "record": {"score": NaN}}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="Non-finite JSON constant"):
        ReopenTriggerRegistry(nan_log)


def test_detect_affordance_unlocks_rejects_non_finite_ttl(tmp_path: Path) -> None:
    reg = ReopenTriggerRegistry(tmp_path / "triggers.jsonl")
    for bad_ttl in (float("nan"), float("inf"), True, "60"):
        with pytest.raises(ValueError, match="Invalid ttl_seconds"):
            reg.detect_affordance_unlocks(
                (),
                (),
                ttl_seconds=bad_ttl,  # type: ignore[arg-type]
            )


def test_null_work_falsification_probe_passes(tmp_path: Path) -> None:
    out = run_null_work_falsification_probe(tmp_path / "probe")
    assert out["passed"] is True
    assert out["effective_count"] == 0


def test_null_work_probe_flags_non_dict_stats_on_dry_run(tmp_path: Path) -> None:
    class _BadStatsRuntime:
        def run(self, skill_id: str, inputs: dict[str, object], *, dry_run: bool = False) -> object:
            return SimpleNamespace(
                success=True,
                tokens_saved_est=0,
                baseline_tokens_saved=0,
                tokens_saved=0,
                step_outputs=[],
            )

        def get_stats(self) -> object:
            return None

    diff = probe_custom_runtime(lambda _store_dir: _BadStatsRuntime(), work_dir=tmp_path / "nw")
    assert diff.verdict == "BLOCKED_P0"
    assert any("non-dict" in line for line in diff.evidence)
