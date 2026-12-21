"""Stdlib-only unit tests for --fail-on-regression and --regression-tolerance in AlchemyGrid-N."""

from __future__ import annotations

from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import copy
import io
import json
import math
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from benchmarks.alchemy_grid import (
    canonical_json,
    diff_baseline_eval,
    main,
    run_baseline_eval,
)


class TestAlchemyGridFailOnRegression(unittest.TestCase):
    def _write_receipts(
        self,
        tmpdir: str,
        baseline: dict,
        candidate: dict,
    ) -> tuple[Path, Path]:
        base_path = Path(tmpdir) / "baseline.json"
        cand_path = Path(tmpdir) / "candidate.json"
        base_path.write_text(canonical_json(baseline), encoding="utf-8")
        cand_path.write_text(canonical_json(candidate), encoding="utf-8")
        return base_path, cand_path

    def test_no_regression_with_fail_on_regression_exits_zero(self) -> None:
        baseline = run_baseline_eval([42, 43])
        candidate = copy.deepcopy(baseline)

        diff = diff_baseline_eval(baseline, candidate)
        self.assertTrue(diff["ok"])
        self.assertFalse(diff["has_regression"])
        self.assertEqual(diff["regressions"], [])

        with tempfile.TemporaryDirectory() as tmpdir:
            base_path, cand_path = self._write_receipts(tmpdir, baseline, candidate)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["--baseline-diff", str(base_path), str(cand_path), "--fail-on-regression"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertFalse(payload["has_regression"])

    def test_regression_default_tolerance_with_fail_on_regression_exits_two(self) -> None:
        baseline = run_baseline_eval([42, 43])
        candidate = copy.deepcopy(baseline)
        candidate["eval_accuracy"] = round(max(0.0, candidate["eval_accuracy"] - 0.1), 6)
        candidate["generalization_gap"] = round(candidate["generalization_gap"] + 0.1, 6)

        diff = diff_baseline_eval(baseline, candidate)
        self.assertFalse(diff["ok"])
        self.assertTrue(diff["has_regression"])

        with tempfile.TemporaryDirectory() as tmpdir:
            base_path, cand_path = self._write_receipts(tmpdir, baseline, candidate)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["--baseline-diff", str(base_path), str(cand_path), "--fail-on-regression"])
            self.assertEqual(rc, 2)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["has_regression"])

    def test_regression_within_tolerance_passes(self) -> None:
        baseline = run_baseline_eval([42, 43])
        candidate = copy.deepcopy(baseline)
        candidate["eval_accuracy"] = round(max(0.0, candidate["eval_accuracy"] - 0.02), 6)

        diff = diff_baseline_eval(baseline, candidate, regression_tolerance=0.05)
        self.assertTrue(diff["ok"])
        self.assertFalse(diff["has_regression"])
        self.assertEqual(diff["regressions"], [])

        with tempfile.TemporaryDirectory() as tmpdir:
            base_path, cand_path = self._write_receipts(tmpdir, baseline, candidate)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(
                    [
                        "--baseline-diff",
                        str(base_path),
                        str(cand_path),
                        "--fail-on-regression",
                        "--regression-tolerance",
                        "0.05",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertFalse(payload["has_regression"])
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["regressions"], [])

    def test_regression_exceeding_nonzero_tolerance_exits_two(self) -> None:
        baseline = run_baseline_eval([42, 43])
        candidate = copy.deepcopy(baseline)
        candidate["eval_accuracy"] = round(max(0.0, candidate["eval_accuracy"] - 0.06), 6)

        diff = diff_baseline_eval(baseline, candidate, regression_tolerance=0.05)
        self.assertFalse(diff["ok"])
        self.assertTrue(diff["has_regression"])

        with tempfile.TemporaryDirectory() as tmpdir:
            base_path, cand_path = self._write_receipts(tmpdir, baseline, candidate)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(
                    [
                        "--baseline-diff",
                        str(base_path),
                        str(cand_path),
                        "--fail-on-regression",
                        "--regression-tolerance",
                        "0.05",
                    ]
                )
            self.assertEqual(rc, 2)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["has_regression"])

    def test_without_fail_on_regression_returns_exit_one(self) -> None:
        baseline = run_baseline_eval([42, 43])
        candidate = copy.deepcopy(baseline)
        candidate["eval_accuracy"] = round(max(0.0, candidate["eval_accuracy"] - 0.1), 6)
        candidate["generalization_gap"] = round(candidate["generalization_gap"] + 0.1, 6)

        with tempfile.TemporaryDirectory() as tmpdir:
            base_path, cand_path = self._write_receipts(tmpdir, baseline, candidate)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["--baseline-diff", str(base_path), str(cand_path)])
            self.assertEqual(rc, 1)

    def test_invalid_regression_tolerance_rejected(self) -> None:
        baseline = run_baseline_eval([42, 43])
        candidate = copy.deepcopy(baseline)

        for bad_value in (-0.01, math.nan, math.inf, -math.inf):
            with self.subTest(regression_tolerance=bad_value):
                with self.assertRaises(ValueError):
                    diff_baseline_eval(baseline, candidate, regression_tolerance=bad_value)

        with tempfile.TemporaryDirectory() as tmpdir:
            base_path, cand_path = self._write_receipts(tmpdir, baseline, candidate)
            for bad_str in ("-0.01", "nan", "inf", "-inf"):
                with self.subTest(mode="baseline-diff", bad_str=bad_str):
                    out, err = io.StringIO(), io.StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        try:
                            rc = main(
                                [
                                    "--baseline-diff",
                                    str(base_path),
                                    str(cand_path),
                                    "--regression-tolerance",
                                    bad_str,
                                ]
                            )
                        except SystemExit as exc:
                            rc = exc.code if isinstance(exc.code, int) else 2
                    self.assertNotEqual(rc, 0)

                with self.subTest(mode="dry-run", bad_str=bad_str):
                    out, err = io.StringIO(), io.StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        try:
                            rc = main(["--dry-run", "--regression-tolerance", bad_str])
                        except SystemExit as exc:
                            rc = exc.code if isinstance(exc.code, int) else 2
                    self.assertNotEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
