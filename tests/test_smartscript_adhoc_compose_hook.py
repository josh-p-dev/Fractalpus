"""Real behavioral tests for SmartScript v2 ad-hoc interceptor & compose hook."""

from __future__ import annotations

import math

import pytest

from fractalpus.smartscripts import adhoc_interceptor, autonomic_compose_hook
from fractalpus.smartscripts.adhoc_interceptor import (
    build_interception_decision_receipt,
    evaluate_shell_command,
)
from fractalpus.smartscripts.autonomic_compose_hook import suggest_composition


class TestBuildInterceptionDecisionReceiptValidation:
    """Fail-closed validation for DecisionContractV1 / DecisionEffectV1 receipts."""

    @pytest.mark.parametrize("bad_action", ["", "   ", None, 123, ["deny"]])
    def test_rejects_invalid_action(self, bad_action: object) -> None:
        with pytest.raises(ValueError, match="action must be a non-empty string"):
            build_interception_decision_receipt(action=bad_action)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_num", [True, False, math.nan, math.inf, -math.inf, "1.0"])
    def test_rejects_non_finite_latency_ms(self, bad_num: object) -> None:
        with pytest.raises(ValueError, match="latency_ms must be a finite number"):
            build_interception_decision_receipt(
                action="deny",
                latency_ms=bad_num,  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("bad_num", [True, False, math.nan, math.inf, -math.inf, "2.0"])
    def test_rejects_non_finite_measured_saved_ms(self, bad_num: object) -> None:
        with pytest.raises(ValueError, match="measured_saved_ms must be a finite number"):
            build_interception_decision_receipt(
                action="deny",
                measured_saved_ms=bad_num,  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("bad_num", [True, False, math.nan, math.inf, -math.inf, "0.5"])
    def test_rejects_non_finite_estimated_usd_saved(self, bad_num: object) -> None:
        with pytest.raises(ValueError, match="estimated_usd_saved must be a finite number"):
            build_interception_decision_receipt(
                action="deny",
                estimated_usd_saved=bad_num,  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("bad_int", [True, False, 1.5, "10", math.nan])
    def test_rejects_invalid_estimated_tokens_and_ms_saved(self, bad_int: object) -> None:
        with pytest.raises(ValueError, match="estimated_tokens_saved must be an int"):
            build_interception_decision_receipt(
                action="deny",
                estimated_tokens_saved=bad_int,  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError, match="estimated_ms_saved must be an int"):
            build_interception_decision_receipt(
                action="deny",
                estimated_ms_saved=bad_int,  # type: ignore[arg-type]
            )

    def test_valid_receipt_without_consumer_stays_dry_run_invoked(self) -> None:
        receipt = build_interception_decision_receipt(
            action="deny",
            rule_id="rule-1",
            target_id="py-test",
            replacement_command="fractalpus smartscript run py-test",
            latency_ms=1.25,
            measured_saved_ms=42.0,
            estimated_usd_saved=0.01,
            estimated_tokens_saved=500,
            estimated_ms_saved=1200,
        )
        contract = receipt["decision_contract"]
        effect = receipt["decision_effect"]
        assert contract["schema_version"] == "DecisionContractV1"
        assert effect["schema_version"] == "DecisionEffectV1"
        assert effect["provenance"] == "dry_run"
        assert effect["claimed_state"] == "INVOKED"
        assert effect["behavioral_delta"]["awaiting_consumer_confirmation"] is True
        assert effect["measured_benefit"] == {"latency_ms": 1.25, "saved_ms": 42.0}

    def test_valid_receipt_with_independent_live_consumer_promotes(self) -> None:
        receipt = build_interception_decision_receipt(
            action="deny",
            rule_id="rule-1",
            target_id="py-test",
            replacement_command="fractalpus smartscript run py-test",
            consumer_receipt={
                "changed": True,
                "provenance": "live_execution",
                "certified_by": "independent_hook_runner",
                "before": "pytest -q",
                "after": "fractalpus smartscript run py-test",
            },
        )
        effect = receipt["decision_effect"]
        assert effect["provenance"] == "live_execution"
        assert effect["claimed_state"] == "EFFECTIVE"
        assert effect["behavioral_delta"]["changed"] is True


class TestSuggestCompositionValidation:
    """Fail-open input validation and finite-number guards for compose hook."""

    @pytest.mark.parametrize("bad_intent", [None, 42, "", "   ", "hello"])
    def test_rejects_empty_non_string_or_single_word_intent(self, bad_intent: object) -> None:
        assert suggest_composition(bad_intent) is None  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_min_steps", [True, False, 0, -1, 1.5, "2"])
    def test_rejects_invalid_min_steps(self, bad_min_steps: object) -> None:
        assert (
            suggest_composition(
                "fetch data and build report",
                min_steps=bad_min_steps,  # type: ignore[arg-type]
            )
            is None
        )

    @pytest.mark.parametrize("bad_catalog", ["not-a-catalog", b"bytes", 123, {"a": 1}])
    def test_rejects_invalid_catalog_container(self, bad_catalog: object) -> None:
        assert (
            suggest_composition(
                "fetch data and build report",
                catalog=bad_catalog,  # type: ignore[arg-type]
            )
            is None
        )

    @pytest.mark.parametrize("bad_root", [None, 123, ["."]])
    def test_rejects_invalid_repo_root(self, bad_root: object) -> None:
        assert (
            suggest_composition(
                "fetch data and build report",
                repo_root=bad_root,  # type: ignore[arg-type]
            )
            is None
        )

    def test_drops_plan_with_non_finite_cost_or_latency(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        class _Node:
            pack_id = "pack-a"

        class _BadPlan:
            nodes = (_Node(), _Node())
            strategy = "linear_chain"
            edges = ()
            layers = (("pack-a",), ("pack-a",))
            estimated_cost_usd = math.nan
            estimated_latency_ms = 10.0

            def to_cli_command(self, intent: str) -> str:
                return f"fractalpus compose {intent!r}"

        from fractalpus.smartscripts import auto_composer

        monkeypatch.setattr(
            auto_composer,
            "infer_goal_ports",
            lambda *a, **kw: (["GoalA", "GoalB"], []),
        )
        monkeypatch.setattr(
            autonomic_compose_hook,
            "find_composition_paths",
            lambda *a, **kw: [_BadPlan()],
        )
        assert suggest_composition("goal a and goal b", catalog=[]) is None


def test_evaluate_shell_command_benign_smoke() -> None:
    decision = evaluate_shell_command("git status -sb")
    assert decision.action == "allow"
    assert hasattr(adhoc_interceptor, "build_interception_decision_receipt")
