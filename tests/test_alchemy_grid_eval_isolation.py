"""Stdlib unit tests for AlchemyGrid-N multi-seed evaluator-separation suite."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.alchemy_grid import (  # noqa: E402
    SCHEMA_VERSION,
    canonical_json,
    generate_world,
    main,
    run_eval_isolation_suite,
    verify_evaluator_separation,
)


class TestAlchemyGridEvalIsolationSuite(unittest.TestCase):
    def test_verify_evaluator_separation_single_world(self) -> None:
        world = generate_world(42)
        sep = verify_evaluator_separation(world)
        self.assertTrue(sep["separated"])
        self.assertEqual(sep["leaked_attrs"], [])
        self.assertTrue(sep["oracle_ok"])
        self.assertTrue(sep["read_only"])

    def test_suite_explicit_seeds_passes_and_is_deterministic(self) -> None:
        seeds = [101, 202, 303, 404]
        report_a = run_eval_isolation_suite(seeds)
        report_b = run_eval_isolation_suite(seeds)

        self.assertEqual(report_a["schema_version"], SCHEMA_VERSION)
        self.assertTrue(report_a["ok"])
        self.assertEqual(report_a["seeds"], seeds)
        self.assertEqual(report_a["seed_count"], 4)
        self.assertEqual(report_a["unique_seed_count"], 4)
        self.assertTrue(report_a["all_evaluator_separated"])
        self.assertTrue(report_a["all_deterministic"])
        self.assertTrue(report_a["cross_seed_isolated"])
        self.assertTrue(report_a["all_distinct_public"])
        self.assertTrue(report_a["all_distinct_sealed"])
        self.assertEqual(report_a["public_unique_count"], 4)
        self.assertEqual(report_a["sealed_unique_count"], 4)
        self.assertEqual(len(report_a["per_seed"]), 4)
        self.assertEqual(len(report_a["summary_sha256"]), 64)
        self.assertEqual(canonical_json(report_a), canonical_json(report_b))

        for entry in report_a["per_seed"]:
            self.assertTrue(entry["ok"])
            self.assertTrue(entry["evaluator_separated"])
            self.assertTrue(entry["deterministic"])
            self.assertEqual(entry["leaked_attrs"], [])
            self.assertEqual(entry["leaked_public_keys"], [])

    def test_suite_default_seed_range(self) -> None:
        report = run_eval_isolation_suite(n_seeds=3, start_seed=50)
        self.assertTrue(report["ok"])
        self.assertEqual(report["seeds"], [50, 51, 52])
        self.assertEqual(report["seed_count"], 3)

    def test_suite_rejects_invalid_seeds(self) -> None:
        with self.assertRaises(ValueError):
            run_eval_isolation_suite([])
        with self.assertRaises(ValueError):
            run_eval_isolation_suite([True])  # type: ignore[list-item]
        with self.assertRaises(ValueError):
            run_eval_isolation_suite(n_seeds=0)
        with self.assertRaises(ValueError):
            run_eval_isolation_suite(start_seed=False)  # type: ignore[arg-type]

    def test_cli_eval_isolation_suite_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["--eval-isolation-suite", "--suite-seeds", "7,8,9", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["seeds"], [7, 8, 9])
        self.assertTrue(payload["all_evaluator_separated"])
        self.assertTrue(payload["cross_seed_isolated"])
        self.assertEqual(len(payload["summary_sha256"]), 64)


if __name__ == "__main__":
    unittest.main()
