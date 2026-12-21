"""Stdlib-only unit tests for AlchemyGrid-N deterministic baseline evaluator."""

from __future__ import annotations

from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import hashlib
import io
import json
import unittest
from contextlib import redirect_stdout

from benchmarks.alchemy_grid import (
    canonical_json,
    format_baseline_eval_summary_table,
    main,
    run_baseline_eval,
)


class TestAlchemyGridBaselineEval(unittest.TestCase):
    def test_determinism_identical_seeds(self) -> None:
        r1 = run_baseline_eval([42, 43, 44])
        r2 = run_baseline_eval([42, 43, 44])
        self.assertEqual(canonical_json(r1), canonical_json(r2))
        self.assertEqual(r1["receipt_sha256"], r2["receipt_sha256"])

    def test_cross_seed_isolation(self) -> None:
        r1 = run_baseline_eval([42, 43, 44])
        r2 = run_baseline_eval([100, 101, 102])
        self.assertNotEqual(r1["receipt_sha256"], r2["receipt_sha256"])

    def test_schema_completeness_and_bounds(self) -> None:
        report = run_baseline_eval(n_seeds=5, start_seed=42)
        for key in (
            "schema_version",
            "ok",
            "seed_count",
            "seeds",
            "accuracy",
            "train_accuracy",
            "eval_accuracy",
            "generalization_gap",
            "zero_evaluator_state_leakage",
            "receipt_sha256",
            "per_seed",
        ):
            self.assertIn(key, report)

        self.assertTrue(report["ok"])
        self.assertTrue(report["zero_evaluator_state_leakage"])
        self.assertEqual(report["seed_count"], 5)
        self.assertEqual(report["seeds"], [42, 43, 44, 45, 46])
        self.assertEqual(len(report["per_seed"]), 5)

        for metric in ("accuracy", "train_accuracy", "eval_accuracy"):
            self.assertIsInstance(report[metric], float)
            self.assertGreaterEqual(report[metric], 0.0)
            self.assertLessEqual(report[metric], 1.0)

        self.assertAlmostEqual(
            report["generalization_gap"],
            round(report["train_accuracy"] - report["eval_accuracy"], 6),
            places=6,
        )
        self.assertEqual(len(report["receipt_sha256"]), 64)

    def test_receipt_sha256_integrity(self) -> None:
        report = run_baseline_eval([7, 8, 9])
        expected_sha = report["receipt_sha256"]
        payload = {k: v for k, v in report.items() if k != "receipt_sha256"}
        computed_sha = hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
        self.assertEqual(expected_sha, computed_sha)

    def test_cli_baseline_eval_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["--baseline-eval", "--json", "--suite-seeds", "42,43,44"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue().strip())
        self.assertTrue(parsed["ok"])
        self.assertTrue(parsed["zero_evaluator_state_leakage"])
        self.assertEqual(parsed["seed_count"], 3)
        self.assertEqual(parsed["seeds"], [42, 43, 44])
        self.assertEqual(len(parsed["receipt_sha256"]), 64)

    def test_zero_evaluator_state_leakage(self) -> None:
        report = run_baseline_eval([42, 43])
        self.assertTrue(report["zero_evaluator_state_leakage"])
        forbidden_keys = {"theta_c", "modulus", "valences", "catalyst_set", "catalyst_direction"}
        for entry in report["per_seed"]:
            self.assertTrue(entry["zero_evaluator_state_leakage"])
            self.assertTrue(forbidden_keys.isdisjoint(entry.keys()))

    def test_summary_table_determinism_and_format(self) -> None:
        report = run_baseline_eval([42, 43])
        t1 = format_baseline_eval_summary_table(report)
        t2 = format_baseline_eval_summary_table(report)
        self.assertEqual(t1, t2)
        self.assertIn("| Seed | World | Baseline | Train Acc | Eval Acc | Gap | Zero Leakage |", t1)
        self.assertIn("| 42 | alchemy_w_42 |", t1)
        self.assertIn("| 43 | alchemy_w_43 |", t1)
        self.assertIn("| **Aggregate (2)** |", t1)
        self.assertIn(report["receipt_sha256"], t1)

    def test_cli_baseline_eval_summary_table(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["--baseline-eval", "--summary-table", "--suite-seeds", "42,43"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("### AlchemyGrid-N Baseline Eval (PASS)", out)
        self.assertIn("| **Aggregate (2)** |", out)
        self.assertIn("Receipt: `", out)


if __name__ == "__main__":
    unittest.main()
