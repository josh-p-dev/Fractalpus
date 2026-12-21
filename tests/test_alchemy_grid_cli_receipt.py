"""Unit tests for AlchemyGrid-N CLI reproducibility receipt and cross-seed verification."""

from __future__ import annotations

from pathlib import Path
import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stdout

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.alchemy_grid import (  # noqa: E402
    build_reproducibility_receipt,
    generate_world,
    main,
)


class TestAlchemyGridCliReceipt(unittest.TestCase):
    """CLI tests for --receipt, --reproducibility-receipt, --seed, and --verify-cross-seed."""

    def _run_main(self, argv: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(argv)
        return rc, buf.getvalue().strip()

    def test_receipt_json_has_expected_keys(self) -> None:
        rc, out = self._run_main(["--receipt", "--seed", "42", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        expected = build_reproducibility_receipt(generate_world(42))
        self.assertEqual(payload, expected)
        for key in (
            "schema_version",
            "world_id",
            "world_seed",
            "public_behavior_sha256",
            "sealed_mechanism_sha256",
            "evaluator_separation",
        ):
            self.assertIn(key, payload)
        self.assertEqual(payload["world_seed"], 42)
        self.assertTrue(payload["evaluator_separation"]["separated"])

    def test_reproducibility_receipt_alias_matches_receipt(self) -> None:
        rc1, out1 = self._run_main(["--receipt", "--seed", "7", "--json"])
        rc2, out2 = self._run_main(["--reproducibility-receipt", "--seed", "7", "--json"])
        self.assertEqual(rc1, 0)
        self.assertEqual(rc2, 0)
        self.assertEqual(out1, out2)

    def test_same_seed_is_bit_for_bit_deterministic(self) -> None:
        rc1, out1 = self._run_main(["--receipt", "--seed", "123", "--json"])
        rc2, out2 = self._run_main(["--receipt", "--seed", "123", "--json"])
        self.assertEqual(rc1, 0)
        self.assertEqual(rc2, 0)
        self.assertEqual(out1, out2)

    def test_different_seeds_produce_distinct_digests(self) -> None:
        rc1, out1 = self._run_main(["--receipt", "--seed", "42", "--json"])
        rc2, out2 = self._run_main(["--receipt", "--seed", "99", "--json"])
        self.assertEqual(rc1, 0)
        self.assertEqual(rc2, 0)
        p1 = json.loads(out1)
        p2 = json.loads(out2)
        self.assertNotEqual(p1["public_behavior_sha256"], p2["public_behavior_sha256"])
        self.assertNotEqual(p1["sealed_mechanism_sha256"], p2["sealed_mechanism_sha256"])

    def test_verify_cross_seed_passes_for_distinct_seeds(self) -> None:
        rc, out = self._run_main(["--seed", "42", "--verify-cross-seed", "99", "--json"])
        self.assertEqual(rc, 0)
        report = json.loads(out)
        self.assertTrue(report["ok"])
        self.assertTrue(report["deterministic"])
        self.assertTrue(report["public_isolated"])
        self.assertTrue(report["sealed_isolated"])
        self.assertTrue(report["cross_seed_isolated"])

    def test_verify_cross_seed_fails_for_identical_seeds(self) -> None:
        rc, out = self._run_main(["--seed", "42", "--verify-cross-seed", "42", "--json"])
        self.assertEqual(rc, 1)
        report = json.loads(out)
        self.assertFalse(report["ok"])
        self.assertTrue(report["deterministic"])
        self.assertFalse(report["cross_seed_isolated"])

    def test_subprocess_module_invocation(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "benchmarks.alchemy_grid", "--receipt", "--seed", "42", "--json"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        payload = json.loads(proc.stdout.strip())
        self.assertEqual(payload["world_seed"], 42)
        self.assertIn("public_behavior_sha256", payload)
        self.assertIn("sealed_mechanism_sha256", payload)


if __name__ == "__main__":
    unittest.main()
