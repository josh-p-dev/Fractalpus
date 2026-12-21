"""Stdlib-only unit tests for AlchemyGrid-N held-out generalization probe."""

from __future__ import annotations

from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import io
import json
import unittest
from contextlib import redirect_stdout

from benchmarks.alchemy_grid import (
    SHIFT_TYPES,
    PublicWorldView,
    _sample_public_signature,
    canonical_json,
    generate_world,
    main,
    run_generalization_probe,
    run_self_test,
)


class TestAlchemyGridGeneralizationProbe(unittest.TestCase):
    def test_determinism_canonical_json_and_sha256(self) -> None:
        report_a = run_generalization_probe(seeds=[11, 22, 33])
        report_b = run_generalization_probe(seeds=[11, 22, 33])
        self.assertTrue(report_a["ok"])
        self.assertEqual(canonical_json(report_a), canonical_json(report_b))
        self.assertEqual(report_a["summary_sha256"], report_b["summary_sha256"])
        self.assertEqual(len(report_a["summary_sha256"]), 64)

    def test_zero_evaluator_leakage_and_all_shift_types_detected(self) -> None:
        world = generate_world(101)
        view = PublicWorldView(world)
        for hidden in ("valences", "catalyst_set", "catalyst_direction", "theta_c", "modulus"):
            with self.assertRaises(AttributeError):
                getattr(view, hidden)

        samples = _sample_public_signature(view)
        self.assertGreater(len(samples), 0)
        for sample in samples:
            for hidden in ("valences", "catalyst_set", "catalyst_direction", "theta_c", "modulus"):
                self.assertNotIn(hidden, sample)

        report = run_generalization_probe(seeds=[101, 202, 303])
        self.assertTrue(report["ok"])
        self.assertFalse(report["evaluator_state_leaked"])
        self.assertTrue(report["all_shifts_detected"])
        self.assertEqual(tuple(report["shift_types"]), SHIFT_TYPES)
        for entry in report["per_seed"]:
            self.assertTrue(entry["ok"])
            for st in SHIFT_TYPES:
                shift_entry = entry["shifts"][st]
                self.assertTrue(shift_entry["shift_detected"], f"shift {st} not detected for seed {entry['seed']}")
                self.assertGreater(shift_entry["reaction_delta_count"], 0)
                self.assertNotEqual(shift_entry["shifted_public_sha256"], entry["base_public_sha256"])

    def test_cross_seed_generalization_uniqueness(self) -> None:
        report = run_generalization_probe(seeds=[7, 13, 19, 29, 37])
        self.assertTrue(report["ok"])
        self.assertTrue(report["cross_seed_unique"])
        self.assertEqual(report["public_unique_count"], 5)
        self.assertEqual(report["unique_seed_count"], 5)

    def test_cli_generalization_probe_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["--generalization-probe", "--json", "--suite-seeds", "5,10,15"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue().strip())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["seeds"], [5, 10, 15])
        self.assertEqual(payload["seed_count"], 3)
        self.assertEqual(tuple(payload["shift_types"]), SHIFT_TYPES)
        self.assertTrue(payload["all_shifts_detected"])
        self.assertTrue(payload["cross_seed_unique"])
        self.assertFalse(payload["evaluator_state_leaked"])
        self.assertEqual(len(payload["summary_sha256"]), 64)

    def test_existing_self_test_regression(self) -> None:
        report = run_self_test(n_seeds=12, n_resamples=200)
        self.assertTrue(report["ok"])


if __name__ == "__main__":
    unittest.main()
