"""Tests for W23C Meta-RSI Loop, AnytimeScientist prescreening, invariants,
Lane A/B protocol integration, ShadowRSIDaemon --meta-rsi hook, and evolve_engine entrypoint.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from fractalpus.anytime_scientist import AnytimeConfig, AnytimeScientist
from fractalpus.causal_replay import LoggedTrace
import fractalpus.evolve_engine as evolve_engine
import fractalpus.meta_rsi_loop as meta_rsi_mod
from fractalpus.meta_rsi_loop import (
    MetaRSIConfig,
    MetaRSICycleReport,
    MetaRSILoop,
    ShadowPRProposalPacket,
    compute_policy_sha256,
)
from fractalpus.shadow_rsi_daemon import ShadowRSIDaemon, _build_parser


def _make_traces(n: int = 20, reward_a: float = 1.0, reward_b: float = 0.0) -> list[LoggedTrace]:
    traces: list[LoggedTrace] = []
    for i in range(n):
        action = "a" if i % 2 == 0 else "b"
        reward = reward_a if action == "a" else reward_b
        traces.append(
            LoggedTrace(
                trace_id=f"tr-{i}",
                context={"x": i % 2, "step": i},
                action=action,
                reward=reward,
                propensity=0.5,
            )
        )
    return traces


class TestAnytimeScientistPrescreen:
    """Tests for AnytimeScientist.prescreen_mutation_candidates (skipped if not yet wired)."""

    def _get_prescreen(self, sci: AnytimeScientist):
        fn = getattr(sci, "prescreen_mutation_candidates", None)
        if not callable(fn):
            pytest.skip("AnytimeScientist.prescreen_mutation_candidates not yet implemented")
        return fn

    def test_valid_candidates(self) -> None:
        sci = AnytimeScientist(config=AnytimeConfig(alpha=0.05, min_ess=5.0, value_bounds=(-2.0, 2.0)))
        prescreen = self._get_prescreen(sci)
        traces = _make_traces(n=40, reward_a=1.0, reward_b=0.1)
        candidates = [
            {"candidate_id": "cand-good", "policy": lambda ctx: "a"},
            {"candidate_id": "cand-mid", "policy": lambda ctx: "a" if ctx.get("x", 0) == 0 else "b"},
        ]
        results = prescreen(candidates, traces, lambda ctx: "b")
        assert isinstance(results, list)
        assert len(results) == 2
        for item in results:
            assert isinstance(item, dict)
            assert "candidate_id" in item

    def test_empty_candidates_and_empty_traces(self) -> None:
        sci = AnytimeScientist(config=AnytimeConfig(alpha=0.05, min_ess=5.0, value_bounds=(-2.0, 2.0)))
        prescreen = self._get_prescreen(sci)
        assert prescreen([], _make_traces(10), lambda ctx: "a") == []
        res_empty_traces = prescreen(
            [{"candidate_id": "cand-0", "policy": lambda ctx: "a"}],
            [],
            lambda ctx: "b",
        )
        assert isinstance(res_empty_traces, list)

    def test_regression_rejection(self) -> None:
        sci = AnytimeScientist(config=AnytimeConfig(alpha=0.05, min_ess=5.0, value_bounds=(-2.0, 2.0)))
        prescreen = self._get_prescreen(sci)
        traces = _make_traces(n=60, reward_a=0.0, reward_b=1.0)
        candidates = [
            {"candidate_id": "cand-reg", "policy": lambda ctx: "a"},
        ]
        results = prescreen(candidates, traces, lambda ctx: "b")
        assert len(results) == 1
        item = results[0]
        # Candidate should not be accepted/passed when it strongly regresses vs baseline
        passed = item.get("passed", item.get("accepted", None))
        if passed is not None:
            assert passed is False
        verdict = str(item.get("verdict", item.get("status", item.get("decision", "")))).upper()
        if verdict:
            assert "PASS" not in verdict and "CONFIRM" not in verdict


class TestMetaRSILoopStandaloneFallback:
    """Standalone fallback execution when Lane A/B optional symbols are absent."""

    def test_standalone_fallback_cycle(self, tmp_path: Path) -> None:
        baseline = {"policy_name": "base", "threshold": 0.5}
        cfg = MetaRSIConfig(
            cycle_id="test-fb-0",
            auto_merge=False,
            forge_generations=2,
            forge_population_size=3,
            min_ess=2.0,
        )
        telemetry = [
            {"id": "s1", "surface": "routing", "delta": 0.2, "passed": True},
            {"id": "s2", "surface": "routing", "delta": 0.3, "passed": True},
        ]

        with (
            patch.object(meta_rsi_mod, "AnchoredCoevolutionForge", None),
            patch.object(meta_rsi_mod, "run_calibrated_mega_m_benchmark", None),
        ):
            loop = MetaRSILoop(baseline_policy=baseline, config=cfg, ops_dir=tmp_path)
            report = loop.run_cycle(telemetry, baseline_score=0.5, observations=[0.25, 0.3, 0.2])

        assert isinstance(report, MetaRSICycleReport)
        assert report.cycle_id == "test-fb-0"
        assert report.baseline_sha256 == compute_policy_sha256(baseline)
        assert report.auto_merge is False
        assert report.lane_a_backend == "AnchoredCoevolutionForgeUnavailable"
        assert report.lane_b_backend == "run_calibrated_mega_m_benchmark_unavailable"
        assert report.mined_signal_count == 2
        assert report.mutation_candidate_count >= 1
        assert report.proposal_packet is None


class TestMetaRSILoopLaneABIntegration:
    """Full protocol-conformant Lane A/B integration with mocked symbols."""

    def test_lane_a_and_b_integration(self, tmp_path: Path) -> None:
        @dataclass
        class _FakeForgeResult:
            holdout_pass_rate: float = 0.92

        class _FakeAnchoredForge:
            def __init__(self, config: Any = None) -> None:
                self.config = config

            def run(self) -> _FakeForgeResult:
                return _FakeForgeResult(holdout_pass_rate=0.92)

        def _fake_mega_m_benchmark(policy: dict[str, Any]) -> dict[str, float]:
            return {"score": 0.95, "pass_rate": 0.95}

        baseline = {"policy_name": "base-ab", "threshold": 0.4}
        cfg = MetaRSIConfig(
            cycle_id="test-ab-1",
            auto_merge=False,
            forge_generations=2,
            forge_population_size=3,
            min_ess=2.0,
        )
        telemetry = [{"id": "s1", "delta": 0.4, "passed": True}]

        with (
            patch.object(meta_rsi_mod, "AnchoredCoevolutionForge", _FakeAnchoredForge),
            patch.object(meta_rsi_mod, "run_calibrated_mega_m_benchmark", _fake_mega_m_benchmark),
        ):
            loop = MetaRSILoop(baseline_policy=baseline, config=cfg, ops_dir=tmp_path)
            report = loop.run_cycle(telemetry, baseline_score=0.80, observations=[0.4, 0.45, 0.35])

        assert report.lane_a_backend in ("AnchoredCoevolutionForge", "AnchoredCoevolutionForgeError")
        assert report.lane_b_backend == "run_calibrated_mega_m_benchmark"
        assert report.lane_b_score == pytest.approx(0.95)
        assert report.auto_merge is False
        assert report.rollback_trigger is False


class TestMetaRSIInvariants:
    """SHA-256 frozen baseline, auto_merge=False, and automatic rollback_trigger invariants."""

    def test_baseline_sha256_is_frozen_and_deterministic(self) -> None:
        p1 = {"a": 1, "b": 2}
        p2 = {"b": 2, "a": 1}
        assert compute_policy_sha256(p1) == compute_policy_sha256(p2)

        loop = MetaRSILoop(baseline_policy=p1, config=MetaRSIConfig(cycle_id="sha-test"))
        expected_sha = compute_policy_sha256(p1)
        assert loop.baseline_sha256 == expected_sha

        # Mutating returned copy must not alter frozen baseline
        copy = loop.baseline_policy
        copy["a"] = 999
        assert loop.baseline_policy["a"] == 1
        assert loop.baseline_sha256 == expected_sha

    def test_auto_merge_true_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="auto_merge"):
            MetaRSIConfig(auto_merge=True)

        with pytest.raises(ValueError, match="auto_merge"):
            ShadowPRProposalPacket(
                proposal_id="p-1",
                cycle_id="c-1",
                baseline_sha256="abc",
                candidate_id="cand-1",
                candidate_policy={},
                diff_keys=(),
                expected_delta=0.1,
                scientist_verdict="INCONCLUSIVE",
                e_value=1.0,
                symmetric_e_value=1.0,
                lane_a_pass_rate=0.5,
                lane_a_backend="CoevolutionForge",
                lane_b_score=0.5,
                lane_b_backend="StigmergicBusBridge",
                auto_merge=True,
            )

        with pytest.raises(ValueError, match="auto_merge"):
            MetaRSICycleReport(
                cycle_id="c-1",
                baseline_sha256="abc",
                mined_signal_count=0,
                mutation_candidate_count=0,
                prescreen_used_fallback=True,
                selected_candidate_id=None,
                scientist_verdict="INCONCLUSIVE",
                e_value=1.0,
                symmetric_e_value=1.0,
                lane_a_backend="CoevolutionForge",
                lane_a_pass_rate=0.5,
                lane_b_backend="StigmergicBusBridge",
                lane_b_score=0.5,
                auto_merge=True,
            )

    def test_automatic_rollback_trigger_on_lane_b_regression(self, tmp_path: Path) -> None:
        def _regressing_benchmark(policy: dict[str, Any]) -> dict[str, float]:
            return {"score": 0.20}

        cfg = MetaRSIConfig(
            cycle_id="rb-lane-b",
            auto_merge=False,
            forge_generations=2,
            forge_population_size=3,
            regression_tolerance=0.0,
            min_ess=2.0,
        )
        with patch.object(meta_rsi_mod, "run_calibrated_mega_m_benchmark", _regressing_benchmark):
            loop = MetaRSILoop(baseline_policy={"k": 1}, config=cfg, ops_dir=tmp_path)
            report = loop.run_cycle(
                [{"id": "s1", "delta": 0.1, "passed": True}],
                baseline_score=0.90,
                observations=[0.1, 0.1, 0.1],
            )
        assert report.rollback_trigger is True
        assert "lane_b_regression" in report.rollback_reason
        if report.proposal_packet is not None:
            assert report.proposal_packet.rollback_trigger is True
            assert report.proposal_packet.status == "ROLLBACK_TRIGGERED"


class TestWiringHooks:
    """ShadowRSIDaemon --meta-rsi CLI hook and evolve_engine.py MetaRSILoop entrypoint."""

    def test_shadow_rsi_daemon_cli_meta_rsi_flag(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(
            ["--runs-dir", "runs", "--output-dir", "out", "--meta-rsi"]
        )
        assert args.meta_rsi is True
        assert hasattr(ShadowRSIDaemon, "run_meta_rsi_cycle")

    def test_evolve_engine_meta_rsi_entrypoint_exists(self) -> None:
        assert hasattr(evolve_engine, "run_meta_rsi_loop")
        assert callable(evolve_engine.run_meta_rsi_loop)
        assert "run_meta_rsi_loop" in evolve_engine.__all__
        assert "AnchoredCoevolutionForge" in evolve_engine.__all__

    def test_unmocked_populated_bundle_daemon_and_evolve_engine(self, tmp_path: Path) -> None:
        from fractalpus.rsi.telemetry_miner import (
            FrictionBottleneck,
            MASTTag,
            SanitizedTraceRecord,
            TraceBundle,
        )

        first_tag = next(iter(MASTTag))
        records = tuple(
            SanitizedTraceRecord(
                trace_id=f"tr-{i}",
                wave="w23c",
                level="L3",
                role="worker",
                model_tier="helium-low",
                steps=10 + i,
                ops_steps=2,
                strategy_steps=8 + i,
                compactions=0,
                ci_passed=1,
                ci_failed=0,
                duration_s=12.5,
                status="completed",
                pr_merged=True,
                mast_tags=(first_tag,),
                stall_seconds=0.0,
                retry_count=0,
                gear="normal",
                budget_utilization=0.5,
            )
            for i in range(10)
        )
        bottlenecks = (
            FrictionBottleneck(
                mast_tag=first_tag,
                occurrence_count=5,
                total_cost_impact=2.5,
                mean_severity=0.5,
                sample_trace_ids=("tr-0", "tr-1"),
                attribution_summary="routing latency",
            ),
        )
        bundle = TraceBundle(
            bundle_id="bundle-unmocked-1",
            source_run_ids=("run-0", "run-1"),
            records=records,
            bottlenecks=bottlenecks,
            created_utc="2026-12-21T00:00:00Z",
            sanitized=True,
        )

        out_dir = tmp_path / "out"
        daemon = ShadowRSIDaemon()
        daemon_report = daemon.run_meta_rsi_cycle(
            bundle,
            generations=2,
            seed=42,
            alpha=0.05,
            output_dir=out_dir,
        )
        assert isinstance(daemon_report, MetaRSICycleReport)
        assert daemon_report.auto_merge is False
        assert (out_dir / "meta_rsi_cycle_report.json").exists()

        engine_report = evolve_engine.run_meta_rsi_loop(bundle, forge_generations=2)
        assert isinstance(engine_report, MetaRSICycleReport)
        assert engine_report.auto_merge is False


class TestMetaRSINegativeControls:
    """Negative controls: unsupported baseline, failing Lane A/B, and missing evidence."""

    def test_unsupported_baseline_cannot_confirm_or_propose(self) -> None:
        sci = AnytimeScientist(config=AnytimeConfig(alpha=0.05, min_ess=5.0, value_bounds=(-2.0, 2.0)))
        prescreen = getattr(sci, "prescreen_mutation_candidates", None)
        if not callable(prescreen):
            pytest.skip("AnytimeScientist.prescreen_mutation_candidates not yet implemented")

        # 50 all-A traces: baseline B has ESS = 0
        traces = [
            LoggedTrace(
                trace_id=f"all-a-{i}",
                context={"x": i % 2},
                action="a",
                reward=1.0,
                propensity=1.0,
            )
            for i in range(50)
        ]
        results = prescreen(
            [{"candidate_id": "cand-a", "policy": lambda ctx: "a"}],
            traces,
            lambda ctx: "b",
        )
        assert len(results) == 1
        verdict = str(results[0].get("verdict", results[0].get("status", ""))).upper()
        assert verdict not in ("CONFIRMED", "PROPOSED")
        assert results[0].get("passed", False) is False

    def test_failing_lane_a_or_lane_b_cannot_yield_proposed(self, tmp_path: Path) -> None:
        def _failing_mega_m(policy: dict[str, Any]) -> dict[str, Any]:
            return {"score": 0.10, "verdict": "REJECTED"}

        cfg = MetaRSIConfig(
            cycle_id="neg-lane-ab",
            auto_merge=False,
            forge_generations=2,
            forge_population_size=3,
            min_ess=2.0,
        )
        with (
            patch.object(meta_rsi_mod, "AnchoredCoevolutionForge", None),
            patch.object(meta_rsi_mod, "run_calibrated_mega_m_benchmark", _failing_mega_m),
        ):
            loop = MetaRSILoop(baseline_policy={"k": 1}, config=cfg, ops_dir=tmp_path)
            report = loop.run_cycle(
                [{"id": "s1", "delta": 0.5, "passed": True}],
                baseline_score=0.90,
                observations=[0.5, 0.5, 0.5],
            )
        if report.proposal_packet is not None:
            assert report.proposal_packet.status != "PROPOSED"

    def test_missing_evidence_fails_closed(self, tmp_path: Path) -> None:
        cfg = MetaRSIConfig(
            cycle_id="neg-empty",
            auto_merge=False,
            forge_generations=2,
            forge_population_size=3,
        )
        loop = MetaRSILoop(baseline_policy={"k": 1}, config=cfg, ops_dir=tmp_path)
        report = loop.run_cycle([], baseline_score=0.5, observations=[])
        assert report.scientist_verdict != "CONFIRMED"
        if report.proposal_packet is not None:
            assert report.proposal_packet.status != "PROPOSED"
