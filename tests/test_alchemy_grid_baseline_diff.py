"""Stdlib-only unit tests for AlchemyGrid-N deterministic baseline eval diffing."""

from __future__ import annotations

from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import copy
import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout

from benchmarks.alchemy_grid import (
    canonical_json,
    diff_baseline_eval,
    main,
    run_baseline_eval,
)


class TestAlchemyGridBaselineDiff(unittest.TestCase):
    def test_identical_pass(self) -> None:
        baseline = run_baseline_eval([42, 43])
        diff = diff_baseline_eval(baseline, copy.deepcopy(baseline))
        self.assertTrue(diff["ok"])
        self.assertFalse(diff["has_regression"])
        self.assertEqual(diff["regressions"], [])
        self.assertEqual(diff["improvements"], [])
        self.assertEqual(len(diff["summary_sha256"]), 64)

        payload = {k: v for k, v in diff.items() if k != "summary_sha256"}
        expected_sha = hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
        self.assertEqual(diff["summary_sha256"], expected_sha)

    def test_improvement_case(self) -> None:
        baseline = run_baseline_eval([42, 43])
        candidate = copy.deepcopy(baseline)
        candidate["eval_accuracy"] = round(min(1.0, candidate["eval_accuracy"] + 0.1), 6)
        candidate["accuracy"] = round(min(1.0, candidate["accuracy"] + 0.1), 6)
        candidate["generalization_gap"] = round(max(0.0, candidate["generalization_gap"] - 0.1), 6)

        diff = diff_baseline_eval(baseline, candidate)
        self.assertTrue(diff["ok"])
        self.assertFalse(diff["has_regression"])
        self.assertTrue(len(diff["improvements"]) > 0)
        self.assertEqual(diff["regressions"], [])

    def test_regression_case(self) -> None:
        baseline = run_baseline_eval([42, 43])
        candidate = copy.deepcopy(baseline)
        candidate["eval_accuracy"] = round(max(0.0, candidate["eval_accuracy"] - 0.1), 6)
        candidate["generalization_gap"] = round(candidate["generalization_gap"] + 0.1, 6)

        diff = diff_baseline_eval(baseline, candidate)
        self.assertFalse(diff["ok"])
        self.assertTrue(diff["has_regression"])
        self.assertTrue(len(diff["regressions"]) > 0)

    def test_determinism_sorted_keys(self) -> None:
        baseline = run_baseline_eval([42, 43])
        candidate = copy.deepcopy(baseline)
        candidate["eval_accuracy"] = round(min(1.0, candidate["eval_accuracy"] + 0.05), 6)

        out1 = canonical_json(diff_baseline_eval(baseline, candidate))
        out2 = canonical_json(diff_baseline_eval(baseline, candidate))
        self.assertEqual(out1, out2)

        parsed_keys = list(json.loads(out1).keys())
        self.assertEqual(parsed_keys, sorted(parsed_keys))

    def test_missing_and_added_seeds(self) -> None:
        baseline = run_baseline_eval([42, 43, 44])
        candidate = run_baseline_eval([43, 45, 46])

        diff = diff_baseline_eval(baseline, candidate)
        self.assertEqual(diff["missing_in_candidate"], [42, 44])
        self.assertEqual(diff["added_in_candidate"], [45, 46])

    def test_cli_baseline_diff_pass_and_regression(self) -> None:
        baseline = run_baseline_eval([42, 43])
        improved = copy.deepcopy(baseline)
        improved["eval_accuracy"] = round(min(1.0, improved["eval_accuracy"] + 0.1), 6)
        improved["accuracy"] = round(min(1.0, improved["accuracy"] + 0.1), 6)
        improved["generalization_gap"] = round(max(0.0, improved["generalization_gap"] - 0.1), 6)

        regressed = copy.deepcopy(baseline)
        regressed["eval_accuracy"] = round(max(0.0, regressed["eval_accuracy"] - 0.1), 6)
        regressed["generalization_gap"] = round(regressed["generalization_gap"] + 0.1, 6)

        with tempfile.TemporaryDirectory() as tmpdir:
            base_path = Path(tmpdir) / "baseline.json"
            pass_path = Path(tmpdir) / "improved.json"
            fail_path = Path(tmpdir) / "regressed.json"
            base_path.write_text(canonical_json(baseline), encoding="utf-8")
            pass_path.write_text(canonical_json(improved), encoding="utf-8")
            fail_path.write_text(canonical_json(regressed), encoding="utf-8")

            buf_pass = io.StringIO()
            with redirect_stdout(buf_pass):
                rc_pass = main(["--baseline-diff", str(base_path), str(pass_path)])
            self.assertEqual(rc_pass, 0)

            buf_fail = io.StringIO()
            with redirect_stdout(buf_fail):
                rc_fail = main(["--baseline-diff", str(base_path), str(fail_path)])
            self.assertEqual(rc_fail, 1)


if __name__ == "__main__":
    unittest.main()
