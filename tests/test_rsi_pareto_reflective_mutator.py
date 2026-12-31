"""Behavioral tests for fractalpus.rsi.reflective_mutator and fractalpus.rsi.pareto_evolver."""

from __future__ import annotations

import math

import pytest

from fractalpus.rsi.immutable_rails import ImmutableRailViolation
from fractalpus.rsi.pareto_evolver import (
    JevReflectionResult,
    TraceReflectionBundle,
    enforce_mutation_firewall,
    reflect_with_jev,
)
from fractalpus.rsi.reflective_mutator import (
    ReflectiveCandidate,
    enforce_budget_feasible,
    gepa_merge,
    gepa_reflect,
    is_dominated,
    pareto_frontier,
)


def _make_candidate(
    candidate_id: str = "c1",
    *,
    target_path: str = "pcp/roles/builder.md",
    content: str = "# Builder Role\nKeep changes minimal.\n",
    metrics: dict[str, object] | None = None,
    mast_codes: tuple[str, ...] = (),
) -> ReflectiveCandidate:
    return ReflectiveCandidate(
        candidate_id=candidate_id,
        parent_ids=(),
        target_path=target_path,
        content=content,
        metrics=(
            {"verified_pass_rate": 0.8, "coordinator_steps": 10.0}
            if metrics is None
            else metrics  # type: ignore[arg-type]
        ),
        diff_text="",
        rationale="test candidate",
        mast_codes=mast_codes,
    )


def _make_bundle() -> TraceReflectionBundle:
    return TraceReflectionBundle(
        repo_root="repo",
        ops_dir="repo/.ops",
        cognitive_traces=(),
        role_outcomes=(),
        graveyard_entries=(),
        failed_holdout_diagnostics=(),
        trace_count=0,
        summary="Empty trace bundle.",
    )


class TestReflectiveMutator:
    @pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf, True, False])
    @pytest.mark.parametrize(
        "metric_key", ["verified_pass_rate", "coordinator_steps", "char_budget", "custom_score"]
    )
    def test_candidate_rejects_non_finite_and_bool_metrics(
        self, metric_key: str, bad_value: object
    ) -> None:
        with pytest.raises(ValueError):
            _make_candidate(metrics={metric_key: bad_value})

    def test_candidate_accepts_valid_finite_metrics(self) -> None:
        content = "Keep changes minimal.\n"
        cand = _make_candidate(
            content=content,
            metrics={"verified_pass_rate": 0.9, "coordinator_steps": 5, "custom": 1.25},
        )
        assert cand.metrics["verified_pass_rate"] == pytest.approx(0.9)
        assert cand.metrics["coordinator_steps"] == pytest.approx(5.0)
        assert cand.metrics["custom"] == pytest.approx(1.25)
        assert cand.metrics["char_budget"] == pytest.approx(float(len(content)))

    def test_is_dominated_and_budget_feasibility(self) -> None:
        best = _make_candidate(
            "best",
            content="a" * 20,
            metrics={"verified_pass_rate": 0.9, "coordinator_steps": 4.0},
        )
        worse = _make_candidate(
            "worse",
            content="a" * 30,
            metrics={"verified_pass_rate": 0.7, "coordinator_steps": 8.0},
        )
        tradeoff = _make_candidate(
            "tradeoff",
            content="a" * 10,
            metrics={"verified_pass_rate": 0.85, "coordinator_steps": 3.0},
        )
        over_budget = _make_candidate(
            "over",
            content="a" * 100,
            metrics={"verified_pass_rate": 1.0, "coordinator_steps": 1.0},
        )

        assert is_dominated(worse, best, max_pcp_chars=50) is True
        assert is_dominated(best, worse, max_pcp_chars=50) is False
        assert is_dominated(best, tradeoff, max_pcp_chars=50) is False
        assert is_dominated(tradeoff, best, max_pcp_chars=50) is False
        assert is_dominated(over_budget, best, max_pcp_chars=50) is True
        assert is_dominated(best, over_budget, max_pcp_chars=50) is False

        feasible = enforce_budget_feasible([best, worse, tradeoff, over_budget], max_pcp_chars=50)
        assert [c.candidate_id for c in feasible] == ["best", "worse", "tradeoff"]

        frontier = pareto_frontier([worse, tradeoff, best, over_budget], max_pcp_chars=50)
        assert [c.candidate_id for c in frontier] == ["best", "tradeoff"]

    @pytest.mark.parametrize("bad_budget", [-1, -100, True, False])
    def test_budget_functions_reject_negative_or_bool_max_pcp_chars(
        self, bad_budget: object
    ) -> None:
        a = _make_candidate("a")
        b = _make_candidate("b")
        with pytest.raises(ValueError):
            is_dominated(a, b, max_pcp_chars=bad_budget)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            enforce_budget_feasible([a, b], max_pcp_chars=bad_budget)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            pareto_frontier([a, b], max_pcp_chars=bad_budget)  # type: ignore[arg-type]

    def test_gepa_reflect_rejects_immutable_rail_paths(self) -> None:
        env_cand = _make_candidate("env", target_path=".env", content="KEY=val\n")
        with pytest.raises(ImmutableRailViolation):
            gepa_reflect(
                [{"mast_code": "FM-1.1", "summary": "Missed contract"}],
                env_cand,
                no_jev=True,
            )

    def test_gepa_reflect_produces_bounded_candidate_on_safe_path(self) -> None:
        base = _make_candidate(
            "base",
            target_path="pcp/roles/builder.md",
            content="# Builder\nVerify edits.\n",
        )
        max_chars = 512
        reflected = gepa_reflect(
            [{"mast_code": "FM-3.2", "summary": "Missing test receipt"}],
            base,
            no_jev=True,
            max_pcp_chars=max_chars,
        )
        assert reflected.parent_ids == (base.candidate_id,)
        assert "FM-3.2" in reflected.mast_codes
        assert reflected.char_budget <= max_chars
        assert reflected.metrics["char_budget"] == pytest.approx(float(reflected.char_budget))
        assert "## RSI Guardrails" in reflected.content

    def test_gepa_merge_merges_non_conflicting_wins(self) -> None:
        cand_a = _make_candidate(
            "a",
            content="# Role\n- [FM-1.1] Restate acceptance criteria.\n",
            metrics={"verified_pass_rate": 0.8, "coordinator_steps": 6.0},
            mast_codes=("FM-1.1",),
        )
        cand_b = _make_candidate(
            "b",
            content="# Role\n- [FM-3.2] Run targeted tests.\n",
            metrics={"verified_pass_rate": 0.9, "coordinator_steps": 8.0},
            mast_codes=("FM-3.2",),
        )
        merged = gepa_merge(cand_a, cand_b, max_pcp_chars=512)
        assert merged.parent_ids == ("a", "b")
        assert "[FM-1.1]" in merged.content
        assert "[FM-3.2]" in merged.content
        assert merged.metrics["verified_pass_rate"] == pytest.approx(0.9)
        assert merged.metrics["coordinator_steps"] == pytest.approx(6.0)
        assert merged.mast_codes == ("FM-1.1", "FM-3.2")

    def test_gepa_merge_rejects_conflicting_key_values(self) -> None:
        cand_a = _make_candidate("a", content="mode: strict\n")
        cand_b = _make_candidate("b", content="mode: loose\n")
        with pytest.raises(ValueError, match="conflict"):
            gepa_merge(cand_a, cand_b, max_pcp_chars=512)

    def test_gepa_merge_rejects_out_of_budget_merge(self) -> None:
        cand_a = _make_candidate("a", content="- [FM-1.1] Keep edits scoped to assigned slice.\n")
        cand_b = _make_candidate("b", content="- [FM-3.2] Verify all changed behavior with pytest.\n")
        with pytest.raises(ValueError, match="max_pcp_chars"):
            gepa_merge(cand_a, cand_b, max_pcp_chars=40)


class TestParetoEvolver:
    @pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf, True, False])
    def test_jev_reflection_result_rejects_bad_latency_and_cost(
        self, bad_value: object
    ) -> None:
        with pytest.raises(ValueError):
            JevReflectionResult(
                evidence_class="deterministic_fallback",
                call_id=None,
                model=None,
                status="skipped_no_jev",
                input_tokens=None,
                output_tokens=None,
                est_cost_usd=0.0,
                latency_ms=bad_value,  # type: ignore[arg-type]
                rationale="test",
                recommended_axis="clarity",
                recommended_action="clarify_instructions",
            )
        with pytest.raises(ValueError):
            JevReflectionResult(
                evidence_class="deterministic_fallback",
                call_id=None,
                model=None,
                status="skipped_no_jev",
                input_tokens=None,
                output_tokens=None,
                est_cost_usd=bad_value,  # type: ignore[arg-type]
                latency_ms=1.0,
                rationale="test",
                recommended_axis="clarity",
                recommended_action="clarify_instructions",
            )

    @pytest.mark.parametrize("bad_timeout", [math.nan, math.inf, -math.inf, 0.0, -1.0])
    def test_reflect_with_jev_rejects_invalid_timeout(self, bad_timeout: float) -> None:
        with pytest.raises(ValueError):
            reflect_with_jev(_make_bundle(), no_jev=True, timeout_s=bad_timeout)

    @pytest.mark.parametrize("bad_budget", [-1, -10, True, False])
    def test_firewall_rejects_negative_or_bool_max_char_budget(
        self, bad_budget: object
    ) -> None:
        with pytest.raises(ValueError):
            enforce_mutation_firewall(
                "pcp/roles/builder.md",
                before_text="",
                after_text="ok\n",
                max_char_budget=bad_budget,  # type: ignore[arg-type]
            )

    def test_firewall_blocks_privacy_eval_duplicate_and_budget(self) -> None:
        env_res = enforce_mutation_firewall(".env", before_text="", after_text="A=1\n")
        assert env_res.allowed is False
        assert env_res.privacy_blocked is True

        eval_res = enforce_mutation_firewall(
            "tests/foo.py", before_text="", after_text="x = 1\n"
        )
        assert eval_res.allowed is False
        assert eval_res.eval_harness_blocked is True

        valid_text = "# Safe\nKeep edits minimal.\n"
        valid_res = enforce_mutation_firewall(
            "pcp/roles/builder.md",
            before_text="",
            after_text=valid_text,
            max_char_budget=128,
        )
        assert valid_res.allowed is True
        assert valid_res.violations == ()

        dup_res = enforce_mutation_firewall(
            "pcp/roles/builder.md",
            before_text="",
            after_text=valid_text,
            rejected_patch_hashes={valid_res.patch_sha256},
            max_char_budget=128,
        )
        assert dup_res.allowed is False
        assert dup_res.duplicate_rejected is True

        budget_res = enforce_mutation_firewall(
            "pcp/roles/builder.md",
            before_text="",
            after_text="x" * 64,
            max_char_budget=16,
        )
        assert budget_res.allowed is False
        assert budget_res.char_budget_exceeded is True
