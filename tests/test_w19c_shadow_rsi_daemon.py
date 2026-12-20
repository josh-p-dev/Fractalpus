"""Unit tests for W19-C Shadow RSI Daemon and anytime-valid e-process gating."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest


def test_symmetric_eprocess_reexport() -> None:
    from fractalpus.eval_firewall import SymmetricEProcess as DirectSymmetricEProcess
    from fractalpus.evolve_calibration import SymmetricEProcess as ReexportedSymmetricEProcess

    assert ReexportedSymmetricEProcess is DirectSymmetricEProcess


def test_evaluate_paired_eprocess_promote() -> None:
    from fractalpus.evolve_calibration import EProcessVerdict, evaluate_paired_eprocess

    outcomes = [(True, False, False)] * 15
    verdict = evaluate_paired_eprocess(outcomes, alpha=0.05, p1=0.75)

    assert isinstance(verdict, EProcessVerdict)
    assert verdict.verdict == "PROMOTE"
    assert verdict.wins == 15
    assert verdict.losses == 0
    assert verdict.ties == 0
    assert verdict.e_value >= 20.0
    assert verdict.p_anytime <= 0.05
    assert verdict.effect_size == pytest.approx(1.0)
    assert 0.0 < verdict.ci_95[0] < verdict.ci_95[1] <= 1.0


def test_evaluate_paired_eprocess_reject() -> None:
    from fractalpus.evolve_calibration import evaluate_paired_eprocess

    outcomes = [(False, True, False)] * 15
    verdict = evaluate_paired_eprocess(outcomes, alpha=0.05, p1=0.75)

    assert verdict.verdict == "REJECT"
    assert verdict.wins == 0
    assert verdict.losses == 15
    assert verdict.ties == 0
    assert verdict.demotion_e_value >= 20.0
    assert verdict.effect_size == pytest.approx(-1.0)
    assert 0.0 <= verdict.ci_95[0] < verdict.ci_95[1] < 1.0


def test_evaluate_paired_eprocess_inconclusive_and_zero_decisive_ci() -> None:
    from fractalpus.evolve_calibration import evaluate_paired_eprocess

    # Small sample
    small = evaluate_paired_eprocess([(True, False, False), (False, True, False)], alpha=0.05)
    assert small.verdict == "INCONCLUSIVE"
    assert small.wins == 1
    assert small.losses == 1
    assert small.effect_size == pytest.approx(0.0)

    # Zero decisive pairs (all ties)
    all_ties = evaluate_paired_eprocess([(False, False, True)] * 5, alpha=0.05)
    assert all_ties.verdict == "INCONCLUSIVE"
    assert all_ties.wins == 0
    assert all_ties.losses == 0
    assert all_ties.ties == 5
    assert all_ties.effect_size == pytest.approx(0.0)
    assert all_ties.ci_95 == (0.0, 1.0)


def test_shadow_proposal_and_cycle_report_serialization() -> None:
    from fractalpus.shadow_rsi_daemon import ShadowCycleReport, ShadowProposal

    proposal = ShadowProposal(
        proposal_id="prop-001",
        surface="WATCH_BACKOFF",
        program_id="prog-001",
        parent_id="base-001",
        diff="--- a/policy.py\n+++ b/policy.py\n@@ -1 +1 @@\n-return 1\n+return 2\n",
        e_value=25.0,
        p_anytime=0.04,
        verdict="PROMOTE",
        effect_size=0.9,
        ci_95=(0.65, 0.98),
        reason_and_expiry="W19-C shadow promotion; expires 2027-01-01",
        quality_lift=0.8,
        cost_efficiency=0.7,
        complexity_parsimony=0.9,
        borax_ok=True,
    )
    prop_dict = proposal.to_dict()
    assert prop_dict["proposal_id"] == "prop-001"
    assert prop_dict["verdict"] == "PROMOTE"
    assert prop_dict["borax_ok"] is True
    assert list(prop_dict["ci_95"]) == [0.65, 0.98]

    report = ShadowCycleReport(
        cycle_id="cycle-001",
        bundle_id="bundle-001",
        record_count=10,
        bottlenecks=(),
        archive_occupancy={"filled": 1, "capacity": 64},
        proposals=(proposal,),
        promoted_count=1,
        rejected_count=0,
        inconclusive_count=0,
        created_utc="2026-12-20T00:00:00Z",
    )
    report_dict = report.to_dict()
    assert report_dict["cycle_id"] == "cycle-001"
    assert report_dict["promoted_count"] == 1
    assert len(report_dict["proposals"]) == 1
    assert report_dict["proposals"][0]["program_id"] == "prog-001"


@dataclass(frozen=True)
class _SyntheticTraceRecord:
    trace_id: str = "tr-1"
    wave: str = "w18"
    level: str = "L2"
    role: str = "coordinator"
    model_tier: str = "low"
    steps: int = 12
    ops_steps: int = 4
    strategy_steps: int = 8
    compactions: int = 0
    ci_passed: int = 1
    ci_failed: int = 0
    duration_s: float = 30.0
    status: str = "ok"
    pr_merged: bool = True
    mast_tags: tuple[str, ...] = ("WATCH_STALL",)
    stall_seconds: float = 5.0
    retry_count: int = 1
    gear: str = "eco"
    budget_utilization: float = 0.4


@dataclass(frozen=True)
class _SyntheticTraceBundle:
    bundle_id: str = "synthetic-bundle-001"
    source_run_ids: tuple[str, ...] = ("run-001",)
    records: tuple[Any, ...] = (_SyntheticTraceRecord(),)
    bottlenecks: tuple[Any, ...] = ()
    created_utc: str = "2026-12-20T00:00:00Z"
    sanitized: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "bundle_id": self.bundle_id,
            "source_run_ids": list(self.source_run_ids),
            "records": [{"trace_id": r.trace_id} for r in self.records],
            "bottlenecks": [],
            "created_utc": self.created_utc,
            "sanitized": self.sanitized,
        }


def test_shadow_rsi_daemon_run_cycle_outputs(tmp_path: Path) -> None:
    from fractalpus.shadow_rsi_daemon import ShadowCycleReport, ShadowRSIDaemon

    try:
        from fractalpus.rsi.telemetry_miner import SanitizedTraceRecord, TraceBundle

        bundle: Any = TraceBundle(
            bundle_id="real-bundle-001",
            source_run_ids=("run-001",),
            records=(
                SanitizedTraceRecord(
                    trace_id="tr-1",
                    wave="w18",
                    level="L2",
                    role="coordinator",
                    model_tier="low",
                    steps=12,
                    ops_steps=4,
                    strategy_steps=8,
                    compactions=0,
                    ci_passed=1,
                    ci_failed=0,
                    duration_s=30.0,
                    status="ok",
                    pr_merged=True,
                    mast_tags=(),
                    stall_seconds=5.0,
                    retry_count=1,
                    gear="eco",
                    budget_utilization=0.4,
                ),
            ),
            bottlenecks=(),
            created_utc="2026-12-20T00:00:00Z",
            sanitized=True,
        )
    except ImportError:
        bundle = _SyntheticTraceBundle()

    daemon = ShadowRSIDaemon()
    out_dir = tmp_path / "shadow_out"
    report = daemon.run_cycle(bundle, generations=1, seed=42, alpha=0.05, output_dir=out_dir)

    assert isinstance(report, ShadowCycleReport)
    assert (out_dir / "shadow_cycle_report.json").is_file()
    assert (out_dir / "trace_bundle.json").is_file()

    report_json = json.loads((out_dir / "shadow_cycle_report.json").read_text(encoding="utf-8"))
    assert report_json["bundle_id"] == bundle.bundle_id

    proposals_dir = out_dir / "proposals"
    if report.proposals:
        assert proposals_dir.is_dir()
        for prop in report.proposals:
            assert prop.borax_ok is True
            assert "---" in prop.diff and "+++" in prop.diff
            assert (proposals_dir / f"{prop.proposal_id}.json").is_file()
