"""Unit tests for brier_score, ece_10bin, and CalibrationStore locking/compaction."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
import warnings

import pytest

from fractalpus.evolve_calibration import (
    CalibrationStatus,
    CalibrationStore,
    OutcomeLabel,
    brier_score,
    ece_10bin,
)


class TestBrierScore:
    def test_exact_math_and_edge_cases(self) -> None:
        assert brier_score([0.0, 1.0], [0, 1]) == pytest.approx(0.0)
        assert brier_score([1.0, 0.0], [0, 1]) == pytest.approx(1.0)
        assert brier_score([0.5, 0.5], [0.0, 1.0]) == pytest.approx(0.25)
        # ((0.2-0)^2 + (0.8-1)^2 + (0.9-0)^2 + (0.1-1)^2) / 4 = (0.04+0.04+0.81+0.81)/4
        assert brier_score([0.2, 0.8, 0.9, 0.1], [0, 1, 0, 1]) == pytest.approx(0.425)

    def test_integer_probabilities_allowed(self) -> None:
        assert brier_score([0, 1, 1], [0, 1, 0]) == pytest.approx(1.0 / 3.0)

    def test_empty_and_mismatched_lengths_raise(self) -> None:
        with pytest.raises(ValueError, match="non-empty"):
            brier_score([], [])
        with pytest.raises(ValueError, match="equal length"):
            brier_score([0.5, 0.6], [1])

    @pytest.mark.parametrize(
        "bad_pred",
        [True, False, float("nan"), float("inf"), float("-inf"), -0.01, 1.01, "0.5", None],
    )
    def test_invalid_predictions_raise(self, bad_pred: object) -> None:
        with pytest.raises(ValueError):
            brier_score([bad_pred], [1])  # type: ignore[list-item]

    @pytest.mark.parametrize(
        "bad_outcome",
        [True, False, float("nan"), float("inf"), float("-inf"), 0.5, -1, 2, "1", None],
    )
    def test_invalid_outcomes_raise(self, bad_outcome: object) -> None:
        with pytest.raises(ValueError):
            brier_score([0.5], [bad_outcome])  # type: ignore[list-item]


class TestEce10Bin:
    def test_ten_bin_structure_and_boundary_placement(self) -> None:
        preds = [0.0, 0.05, 0.25, 0.95, 1.0]
        outcomes = [0, 0, 1, 1, 1]
        result = ece_10bin(preds, outcomes)

        assert set(result.keys()) == {"ece", "n", "bins"}
        assert result["n"] == 5
        bins = result["bins"]
        assert len(bins) >= 1

        for idx, b in enumerate(bins):
            assert b["bin_idx"] == idx
            assert b["lower"] == pytest.approx(idx / 10.0)
            assert b["upper"] == pytest.approx((idx + 1) / 10.0)

        # Bin 0: [0.0, 0.05] -> outcomes [0, 0]
        assert bins[0]["count"] == 2
        assert bins[0]["mean_pred"] == pytest.approx(0.025)
        assert bins[0]["empirical_rate"] == pytest.approx(0.0)
        assert bins[0]["abs_gap"] == pytest.approx(0.025)

        # Bin 2: [0.25] -> outcome [1]
        assert bins[2]["count"] == 1
        assert bins[2]["mean_pred"] == pytest.approx(0.25)
        assert bins[2]["empirical_rate"] == pytest.approx(1.0)
        assert bins[2]["abs_gap"] == pytest.approx(0.75)

        # Bin 9: [0.95, 1.0] (inclusive of 1.0) -> outcomes [1, 1]
        assert bins[9]["count"] == 2
        assert bins[9]["mean_pred"] == pytest.approx(0.975)
        assert bins[9]["empirical_rate"] == pytest.approx(1.0)
        assert bins[9]["abs_gap"] == pytest.approx(0.025)

        # Empty bins have None for mean_pred, empirical_rate, abs_gap
        for empty_idx in (1, 3, 4, 5, 6, 7, 8):
            assert bins[empty_idx]["count"] == 0
            assert bins[empty_idx]["mean_pred"] is None
            assert bins[empty_idx]["empirical_rate"] is None
            assert bins[empty_idx]["abs_gap"] is None

        expected_ece = (2 / 5) * 0.025 + (1 / 5) * 0.75 + (2 / 5) * 0.025
        assert result["ece"] == pytest.approx(expected_ece)

    def test_custom_n_bins(self) -> None:
        result = ece_10bin([0.2, 0.8], [0, 1], n_bins=2)
        assert len(result["bins"]) >= 2
        assert result["bins"][0]["count"] == 1
        assert result["bins"][1]["count"] == 1
        assert result["ece"] == pytest.approx(0.2)

    @pytest.mark.parametrize("bad_bins", [0, -1, True, False, 2.5])
    def test_invalid_n_bins_raises(self, bad_bins: object) -> None:
        with pytest.raises(ValueError):
            ece_10bin([0.5], [1], n_bins=bad_bins)  # type: ignore[arg-type]

    def test_invalid_inputs_raise(self) -> None:
        with pytest.raises(ValueError):
            ece_10bin([], [])
        with pytest.raises(ValueError):
            ece_10bin([0.5], [1, 0])
        with pytest.raises(ValueError):
            ece_10bin([True], [1])  # type: ignore[list-item]
        with pytest.raises(ValueError):
            ece_10bin([0.5], [True])  # type: ignore[list-item]
        with pytest.raises(ValueError):
            ece_10bin([math.nan], [0])
        with pytest.raises(ValueError):
            ece_10bin([1.01], [1])


class TestCalibrationStoreLockingAndCompaction:
    def test_concurrent_multithread_appends_preserve_integrity(self, tmp_path: Path) -> None:
        jsonl_path = tmp_path / "cal.jsonl"
        store = CalibrationStore(jsonl_path, baseline_threshold=0.5, min_samples=10)

        n_threads = 8
        per_thread = 15

        def _worker(tid: int) -> None:
            for i in range(per_thread):
                conf = ((tid * per_thread + i) % 101) / 100.0
                outcome = OutcomeLabel.TP if i % 2 == 0 else OutcomeLabel.TN
                store.record(
                    evaluator_id=f"eval_{tid}",
                    raw_output=f"t{tid}-i{i}",
                    confidence=conf,
                    outcome=outcome,
                )

        with ThreadPoolExecutor(max_workers=n_threads) as pool:
            list(pool.map(_worker, range(n_threads)))

        assert Path(f"{jsonl_path}.lock").exists()

        raw_lines = [ln for ln in jsonl_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(raw_lines) == n_threads * per_thread
        for line in raw_lines:
            parsed = json.loads(line)
            assert parsed["status"] == CalibrationStatus.ACCEPTED.value

        loaded = store.load_records()
        assert len(loaded) == n_threads * per_thread
        assert store.last_skipped_lines == []

    def test_compact_atomic_rewrite_and_cleanup(self, tmp_path: Path) -> None:
        jsonl_path = tmp_path / "cal.jsonl"
        store = CalibrationStore(jsonl_path, baseline_threshold=0.5, min_samples=2)

        assert store.compact() == 0

        store.record("e1", "ok1", 0.9, OutcomeLabel.TP)
        store.record("e1", "bad_nan", float("nan"), OutcomeLabel.FP)
        with jsonl_path.open("a", encoding="utf-8") as handle:
            handle.write("{corrupted json\n")
        store.record("e1", "ok2", 0.1, OutcomeLabel.TN)

        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always")
            kept_with_suspicious = store.compact(keep_suspicious=True)
        assert kept_with_suspicious == 3
        assert len(store.load_records(include_suspicious=True)) == kept_with_suspicious
        assert len(store.load_records(include_suspicious=False)) >= 1

        kept_accepted = store.compact(keep_suspicious=False)
        assert kept_accepted == 2
        assert len(store.load_records(include_suspicious=True)) == kept_accepted
        assert store.last_skipped_lines == []

        # Ensure no leftover .tmp files in the directory.
        leftover_tmp = list(tmp_path.glob("*.tmp"))
        assert leftover_tmp == []

    def test_existing_threshold_api_compatibility(self, tmp_path: Path) -> None:
        jsonl_path = tmp_path / "cal.jsonl"
        store = CalibrationStore(jsonl_path, baseline_threshold=0.5, min_samples=4)

        store.record("judge", "p1", 0.9, OutcomeLabel.TP)
        store.record("judge", "p2", 0.8, OutcomeLabel.TP)
        store.record("judge", "n1", 0.2, OutcomeLabel.TN)
        store.record("judge", "n2", 0.1, OutcomeLabel.TN)

        result = store.compute_threshold(evaluator_id="judge")
        assert result.updated is True
        assert result.sample_count == 4
        assert 0.2 <= result.threshold <= 0.8
        assert store.current_threshold == result.threshold
