"""Fail-closed behavioral edge-case tests for canary_scorer and rollback_planner."""

from __future__ import annotations

import math

import pytest

from fractalpus.release_train.canary_scorer import (
    EVIDENCE_LIVE_VERIFIED,
    VERDICT_HEALTHY,
    VERDICT_ROLLBACK_ADVISED,
    _probe_native_self_test,
    score_release_canary,
)
from fractalpus.release_train.rollback_planner import (
    DestructivePlanError,
    build_rollback_plan,
    find_destructive_violations,
    validate_non_destructive_plan,
)


def _healthy_signals() -> dict[str, object]:
    return {
        "cli_discovery_errors": 0,
        "native_self_test": {"ok": True, "failed_checks": []},
        "wire_mesh_breaker": {"state": "closed"},
        "hook_protojson_latency_ms": 40.0,
        "wheel_sha_parity": True,
    }


class TestCanaryScorerEdges:
    def test_healthy_baseline(self) -> None:
        result = score_release_canary(_healthy_signals(), release_tag="v1.2.3")
        assert result.verdict == VERDICT_HEALTHY
        assert result.score == 100.0
        assert result.evidence_level == EVIDENCE_LIVE_VERIFIED

    @pytest.mark.parametrize("bad_bool", [True, False])
    def test_rejects_bool_budget_and_multiplier(self, bad_bool: bool) -> None:
        with pytest.raises((ValueError, TypeError), match="hook_latency_budget_ms"):
            score_release_canary(_healthy_signals(), hook_latency_budget_ms=bad_bool)
        with pytest.raises((ValueError, TypeError), match="rollback_latency_multiplier"):
            score_release_canary(_healthy_signals(), rollback_latency_multiplier=bad_bool)

    @pytest.mark.parametrize("bad_count", [True, False, "2", [], math.nan, math.inf, -1])
    def test_cli_discovery_errors_dict_rejects_invalid_count(self, bad_count: object) -> None:
        signals = _healthy_signals()
        signals["cli_discovery_errors"] = {"count": bad_count, "errors": []}
        result = score_release_canary(signals, release_tag="v1.2.4")
        assert result.signals["cli_discovery_errors"].get("invalid") is True
        assert result.signals["cli_discovery_errors"]["count"] >= 1
        assert result.score < 100.0
        assert result.verdict != VERDICT_HEALTHY

    @pytest.mark.parametrize("bad_latency", [True, False])
    def test_bool_hook_latency_fails_closed(self, bad_latency: bool) -> None:
        signals = _healthy_signals()
        signals["hook_protojson_latency_ms"] = bad_latency
        result = score_release_canary(signals, release_tag="v1.2.5")
        norm = result.signals["hook_protojson_latency_ms"]
        assert norm["present"] is True
        assert norm["invalid"] is True
        assert norm["invalid_reason"] == "bool_latency"
        assert result.verdict == VERDICT_ROLLBACK_ADVISED
        assert any("hook_protojson_latency_invalid:bool_latency" in r for r in result.rollback_reasons)

    @pytest.mark.parametrize("bad_parity", ["false", "0", "yes", 1, {"match": "false"}, {"ok": 0}])
    def test_wheel_sha_parity_fails_closed_on_non_bool(self, bad_parity: object) -> None:
        signals = _healthy_signals()
        signals["wheel_sha_parity"] = bad_parity
        result = score_release_canary(signals, release_tag="v1.2.6")
        assert result.signals["wheel_sha_parity"]["present"] is True
        assert result.signals["wheel_sha_parity"]["match"] is False
        assert result.verdict == VERDICT_ROLLBACK_ADVISED
        assert "wheel_sha_parity_mismatch" in result.rollback_reasons

    @pytest.mark.parametrize("bad_test", ["false", "0", 1, {"ok": "false"}, {"passed": 1}])
    def test_native_self_test_fails_closed_on_non_bool(self, bad_test: object) -> None:
        signals = _healthy_signals()
        signals["native_self_test"] = bad_test
        result = score_release_canary(signals, release_tag="v1.2.7")
        assert result.signals["native_self_test"]["present"] is True
        assert result.signals["native_self_test"]["ok"] is False
        assert result.verdict == VERDICT_ROLLBACK_ADVISED
        assert any("native_self_test_failed" in r for r in result.rollback_reasons)

    @pytest.mark.parametrize("bad_timeout", [True, False, 0.0, -1.0, math.nan, math.inf, -math.inf])
    def test_probe_native_self_test_rejects_invalid_timeout(self, bad_timeout: float) -> None:
        with pytest.raises((ValueError, TypeError), match="timeout_seconds"):
            _probe_native_self_test(timeout_seconds=bad_timeout)


class TestRollbackPlannerEdges:
    @pytest.mark.parametrize(
        "bad_shas",
        [
            [""],
            ["   "],
            ["abcdef1", ""],
            ["abcdef1", "  \t  "],
        ],
    )
    def test_build_rollback_plan_rejects_blank_sha_entries(self, bad_shas: list[str]) -> None:
        with pytest.raises(ValueError, match="empty or whitespace"):
            build_rollback_plan(bad_shas, release_tag="v1.0.0")

    @pytest.mark.parametrize(
        "bad_shas_tuple",
        [
            ("",),
            ("   ",),
            ("not-a-sha",),
            ("abcdef1", "ABCDEF1"),
            (123,),
        ],
    )
    def test_validate_rejects_invalid_duplicate_non_string_bad_shas(
        self, bad_shas_tuple: tuple[object, ...]
    ) -> None:
        plan = build_rollback_plan("abcdef1", release_tag="v1.0.0")
        mutated = type(plan)(
            bad_shas=bad_shas_tuple,  # type: ignore[arg-type]
            release_tag=plan.release_tag,
            next_release_tag=plan.next_release_tag,
            hotfix_branch=plan.hotfix_branch,
            affected=plan.affected,
            steps=plan.steps,
        )
        violations = find_destructive_violations(mutated)
        assert violations
        with pytest.raises(DestructivePlanError):
            validate_non_destructive_plan(mutated)
