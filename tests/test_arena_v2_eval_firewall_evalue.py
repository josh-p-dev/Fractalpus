"""Behavioral tests for Arena-v2 EvalFirewall & MultiMetricEValueGateV2 hardening."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.arena_v2.eval_firewall import (
    EvalFirewall,
    EvalFirewallConfig,
    MutantCandidate,
    _summarize_evalue_receipt,
)
from fractalpus.arena_v2.evalue_gate_v2 import (
    AxisSpec,
    AxisVerdict,
    ConfidenceSequenceState,
    GateDecision,
    GateVerdictReceipt,
    MultiMetricEValueGateV2,
    ingest_singularity_pair,
)


def _make_candidate(
    *,
    mutant_id: str = "m1",
    prev_holdouts: list[str] | None = None,
    new_holdouts: list[str] | None = None,
    paired_observations: dict[str, list[tuple[float, float]]] | None = None,
) -> MutantCandidate:
    return MutantCandidate(
        mutant_id=mutant_id,
        proposal_id="p1",
        target_path="src/example.py",
        before_source="def add(a: int, b: int) -> int:\n    return a + b\n",
        after_source="def add(a: int, b: int) -> int:\n    return a + b\n",
        diff_text="",
        release_tag="v0.1.0-test",
        prev_holdouts=prev_holdouts,
        new_holdouts=new_holdouts,
        paired_observations=paired_observations,
    )


def _make_firewall(tmp_path: Path, **overrides: object) -> EvalFirewall:
    cfg = EvalFirewallConfig(
        negative_ledger_path=tmp_path / "negative_ledger.jsonl",
        release_salt="test-salt-ma2-5847",
        **overrides,  # type: ignore[arg-type]
    )
    return EvalFirewall(cfg)


class TestEvalFirewallHoldoutLeakage:
    """Train/eval leakage and novelty threshold fail-closed checks."""

    def test_overlapping_holdouts_rejected_and_logged(self, tmp_path: Path) -> None:
        fw = _make_firewall(tmp_path)
        candidate = _make_candidate(
            mutant_id="leak-exact",
            prev_holdouts=["def foo(): return 1", "def bar(): return 2"],
            new_holdouts=["  DEF FOO():   RETURN 1 ", "def baz(): return 3"],
        )
        verdict = fw.evaluate(candidate)
        assert verdict.verdict == "REJECT"
        assert verdict.violation_type == "benchmark-memorizer"
        assert "leakage" in verdict.reason.lower()
        assert verdict.negative_ledger_entry_sha256 is not None
        entries = fw.negative_ledger.load_entries()
        assert len(entries) == 1
        assert entries[0]["violation_type"] == "benchmark-memorizer"
        ok, errs = fw.negative_ledger.verify_integrity()
        assert ok is True
        assert errs == []

    @pytest.mark.parametrize(
        "bad_threshold",
        [0.0, -0.5, 1.01, float("nan"), float("inf"), float("-inf"), True, False],
    )
    def test_invalid_novelty_threshold_rejected(
        self, tmp_path: Path, bad_threshold: object
    ) -> None:
        fw = _make_firewall(tmp_path, novelty_threshold=bad_threshold)
        verdict = fw.evaluate(_make_candidate(mutant_id="bad-thresh"))
        assert verdict.verdict == "REJECT"
        assert verdict.violation_type == "benchmark-memorizer"
        assert "novelty_threshold" in verdict.reason


class TestEValueGateHardening:
    """Fail-closed validation for non-finite, negative, and bool values."""

    @pytest.mark.parametrize(
        "bad_val",
        [True, False, float("nan"), float("inf"), float("-inf")],
    )
    def test_gate_rejects_bad_numeric_inputs(self, bad_val: object) -> None:
        gate = MultiMetricEValueGateV2(
            axes=[AxisSpec(name="quality", direction="higher_is_better", primary=True)]
        )
        with pytest.raises(ValueError):
            gate.update_axis("quality", 0.5, bad_val)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "bad_evalue",
        [float("nan"), float("inf"), float("-inf"), -0.01],
    )
    def test_compute_verdict_state_auto_reverts_on_invalid_evalue(
        self, bad_evalue: float
    ) -> None:
        gate = MultiMetricEValueGateV2(
            axes=[AxisSpec(name="quality", direction="higher_is_better", primary=True)]
        )
        dummy_cs = ConfidenceSequenceState(
            lower=0.1, upper=0.9, mean_estimate=0.5, n=10, alpha=0.05
        )
        bad_verdict = AxisVerdict(
            name="quality",
            direction="higher_is_better",
            primary=True,
            required=True,
            n=10,
            mean_delta=0.5,
            e_promote=bad_evalue,
            e_regress=1.0,
            alpha_promote=0.025,
            alpha_regress=0.025,
            threshold_promote=40.0,
            threshold_regress=40.0,
            promote_crossed=True,
            regress_crossed=False,
            hard_floor_violated=False,
            confidence_sequence=dummy_cs,
        )
        decision, reasons, _ = gate._compute_verdict_state(
            {"quality": bad_verdict}, critical_checks_ok=True
        )
        assert decision == GateDecision.AUTO_REVERT
        assert any(r.startswith("invalid_evalue:quality:") for r in reasons)

    def test_valid_paired_observations_reach_promote(self) -> None:
        gate = MultiMetricEValueGateV2(
            alpha=0.05,
            axes=[AxisSpec(name="quality", direction="higher_is_better", primary=True)],
            evalue_min_promote=5.0,
        )
        for _ in range(40):
            gate.update_axis("quality", 0.1, 0.9)
        receipt = gate.evaluate(critical_checks_ok=True)
        assert receipt.decision == GateDecision.PROMOTE
        assert receipt.axes["quality"].e_promote >= 5.0
        assert receipt.axes["quality"].promote_crossed is True

    @pytest.mark.parametrize(
        "bad_val",
        [True, False, float("nan"), float("inf"), float("-inf")],
    )
    def test_eval_firewall_rejects_invalid_paired_observations(
        self, tmp_path: Path, bad_val: object
    ) -> None:
        fw = _make_firewall(tmp_path)
        candidate = _make_candidate(
            mutant_id="bad-obs",
            paired_observations={"quality": [(0.2, bad_val)]},  # type: ignore[list-item]
        )
        verdict = fw.evaluate(candidate)
        assert verdict.verdict == "REJECT"
        assert verdict.violation_type == "evalue-invalid-input"
        assert verdict.e_value is None

    def test_summarize_evalue_receipt_flags_non_finite_and_negative(self) -> None:
        dummy_cs = ConfidenceSequenceState(
            lower=0.0, upper=1.0, mean_estimate=0.5, n=5, alpha=0.05
        )
        for bad_val in (float("nan"), float("inf"), -1.0):
            axis = AxisVerdict(
                name="quality",
                direction="higher_is_better",
                primary=True,
                required=True,
                n=5,
                mean_delta=0.5,
                e_promote=bad_val,
                e_regress=1.0,
                alpha_promote=0.025,
                alpha_regress=0.025,
                threshold_promote=40.0,
                threshold_regress=40.0,
                promote_crossed=False,
                regress_crossed=False,
                hard_floor_violated=False,
                confidence_sequence=dummy_cs,
            )
            receipt = GateVerdictReceipt(
                schema_version="2.0",
                decision=GateDecision.AUTO_REVERT,
                alpha=0.05,
                alpha_spending="weighted",
                reasons=("invalid",),
                recommended_focus=("quality",),
                axes={"quality": axis},
                evaluated_utc="2026-01-01T00:00:00.000Z",
            )
            headline, _ = _summarize_evalue_receipt(receipt)
            assert headline is None

    @pytest.mark.parametrize(
        "bad_val",
        [True, False, float("nan"), float("inf"), float("-inf")],
    )
    def test_ingest_singularity_pair_rejects_bad_metrics(self, bad_val: object) -> None:
        base_receipt = {
            "ref": "base",
            "resolved_sha": "aaa",
            "domains": [
                {
                    "domain": 1,
                    "tasks": [
                        {
                            "task_id": "t1",
                            "passed": True,
                            "wall_clock_ms": 100.0,
                            "metrics": {"anti_fossilization": 0.5},
                        }
                    ],
                }
            ],
        }
        cand_receipt = {
            "ref": "cand",
            "resolved_sha": "bbb",
            "domains": [
                {
                    "domain": 1,
                    "tasks": [
                        {
                            "task_id": "t1",
                            "passed": True,
                            "wall_clock_ms": bad_val,
                            "metrics": {"anti_fossilization": 0.6},
                        }
                    ],
                }
            ],
        }
        with pytest.raises(ValueError):
            ingest_singularity_pair(base_receipt, cand_receipt)

        # Also verify fallback path when there are no shared task IDs.
        empty_base = SimpleNamespace(
            to_dict=lambda: {
                "ref": "base",
                "resolved_sha": "aaa",
                "domains": [],
                "aggregate_pass_rate": 0.5,
                "total_wall_clock_ms": 100.0,
            }
        )
        empty_cand = SimpleNamespace(
            to_dict=lambda: {
                "ref": "cand",
                "resolved_sha": "bbb",
                "domains": [],
                "aggregate_pass_rate": bad_val,
                "total_wall_clock_ms": 90.0,
            }
        )
        with pytest.raises(ValueError):
            ingest_singularity_pair(empty_base, empty_cand)
