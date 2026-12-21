"""Unit tests for ci_local --compare-receipt receipt diffing (stdlib unittest)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from fractalpus.ci_local import (
    RECEIPT_SCHEMA_VERSION,
    apply_receipt_comparison,
    compare_receipts,
    format_comparison_summary,
    format_github_step_summary,
    load_receipt,
    main,
)


def _base_receipt(**overrides) -> dict:
    data = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "base_ref": "origin/main",
        "changed_files": ["fractalpus/ci_local.py"],
        "pytest_targets": ["tests/test_ci_local_receipt_diff.py"],
        "dry_run": False,
        "passed": True,
        "status": "pass",
        "steps": [
            {"name": "public_hygiene", "exit_code": 0, "duration_seconds": 0.1},
            {"name": "pytest", "exit_code": 0, "duration_seconds": 0.5},
        ],
        "elegance": {
            "elegance_score": 90,
            "p1_count": 0,
            "p2_count": 2,
            "files_checked": 1,
            "strict": False,
            "ok": True,
        },
        "run_tests": {
            "total": 4,
            "passed": 4,
            "failed": 0,
            "timed_out": 0,
            "ok": True,
        },
    }
    data.update(overrides)
    return data


class TestCiLocalReceiptDiff(unittest.TestCase):
    def test_identical_receipts_no_regression(self) -> None:
        base = _base_receipt()
        curr = _base_receipt()
        comp = compare_receipts(base, curr, baseline_source="base.json")
        self.assertFalse(comp["regressed"])
        self.assertEqual(comp["regressions"], [])
        self.assertEqual(comp["elegance"]["score_delta"], 0)
        self.assertEqual(comp["elegance"]["p1_delta"], 0)
        self.assertEqual(comp["elegance"]["p2_delta"], 0)
        self.assertEqual(comp["run_tests"]["passed_delta"], 0)
        self.assertEqual(comp["run_tests"]["failed_delta"], 0)
        self.assertEqual(comp["run_tests"]["timed_out_delta"], 0)
        self.assertIn("OK", format_comparison_summary(comp))

    def test_improvement_no_regression(self) -> None:
        base = _base_receipt(
            elegance={"elegance_score": 80, "p1_count": 2, "p2_count": 3},
            run_tests={"total": 5, "passed": 3, "failed": 2, "timed_out": 0},
        )
        curr = _base_receipt(
            elegance={"elegance_score": 95, "p1_count": 0, "p2_count": 1},
            run_tests={"total": 5, "passed": 5, "failed": 0, "timed_out": 0},
        )
        comp = compare_receipts(base, curr)
        self.assertFalse(comp["regressed"])
        self.assertEqual(comp["elegance"]["score_delta"], 15)
        self.assertEqual(comp["elegance"]["p1_delta"], -2)
        self.assertEqual(comp["run_tests"]["passed_delta"], 2)
        self.assertEqual(comp["run_tests"]["failed_delta"], -2)

    def test_elegance_score_drop_regression(self) -> None:
        base = _base_receipt(elegance={"elegance_score": 95, "p1_count": 0, "p2_count": 0})
        curr = _base_receipt(elegance={"elegance_score": 85, "p1_count": 0, "p2_count": 2})
        comp = compare_receipts(base, curr)
        self.assertTrue(comp["regressed"])
        self.assertTrue(comp["elegance"]["regressed"])
        self.assertEqual(comp["elegance"]["score_delta"], -10)
        self.assertTrue(any("elegance score regressed" in r for r in comp["regressions"]))
        self.assertIn("REGRESSED", format_comparison_summary(comp))

    def test_elegance_p1_increase_regression(self) -> None:
        base = _base_receipt(elegance={"elegance_score": 90, "p1_count": 0, "p2_count": 1})
        curr = _base_receipt(elegance={"elegance_score": 90, "p1_count": 1, "p2_count": 1})
        comp = compare_receipts(base, curr)
        self.assertTrue(comp["regressed"])
        self.assertTrue(comp["elegance"]["regressed"])
        self.assertEqual(comp["elegance"]["p1_delta"], 1)
        self.assertTrue(any("p1_count increased" in r for r in comp["regressions"]))

    def test_run_tests_failed_and_timeout_regression(self) -> None:
        base = _base_receipt(run_tests={"total": 4, "passed": 4, "failed": 0, "timed_out": 0})
        curr = _base_receipt(run_tests={"total": 4, "passed": 2, "failed": 1, "timed_out": 1})
        comp = compare_receipts(base, curr)
        self.assertTrue(comp["regressed"])
        self.assertTrue(comp["run_tests"]["regressed"])
        self.assertEqual(comp["run_tests"]["failed_delta"], 1)
        self.assertEqual(comp["run_tests"]["timed_out_delta"], 1)
        self.assertTrue(any("failed increased" in r for r in comp["regressions"]))
        self.assertTrue(any("timed_out increased" in r for r in comp["regressions"]))

    def test_status_and_step_regression(self) -> None:
        base = _base_receipt(status="pass", passed=True)
        curr = _base_receipt(
            status="fail",
            passed=False,
            steps=[
                {"name": "public_hygiene", "exit_code": 0, "duration_seconds": 0.1},
                {"name": "pytest", "exit_code": 1, "duration_seconds": 0.5},
            ],
        )
        comp = compare_receipts(base, curr)
        self.assertTrue(comp["regressed"])
        self.assertTrue(any("status regressed" in r for r in comp["regressions"]))
        self.assertTrue(any("step 'pytest' regressed" in r for r in comp["regressions"]))

    def test_load_receipt_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            data, err = load_receipt(tmp_root / "missing.json")
            self.assertIsNone(data)
            self.assertIn("not found", err or "")

            bad_json = tmp_root / "bad.json"
            bad_json.write_text("{not valid json", encoding="utf-8")
            data, err = load_receipt(bad_json)
            self.assertIsNone(data)
            self.assertIn("parse", err or "")

            bad_schema = tmp_root / "old.json"
            bad_schema.write_text(json.dumps({"schema_version": "0.9"}), encoding="utf-8")
            data, err = load_receipt(bad_schema)
            self.assertIsNone(data)
            self.assertIn("schema_version", err or "")

            receipt, ok = apply_receipt_comparison(_base_receipt(), bad_schema)
            self.assertFalse(ok)
            self.assertIn("error", receipt["comparison"])
            self.assertIn("ERROR", format_comparison_summary(receipt["comparison"]))

    def test_github_summary_includes_comparison(self) -> None:
        receipt = _base_receipt()
        receipt["comparison"] = compare_receipts(_base_receipt(), _base_receipt())
        md = format_github_step_summary(receipt)
        self.assertIn("Receipt comparison | OK", md)

    def test_cli_dry_run_backward_compat_and_compare(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_path = Path(tmp) / "base.json"
            # Without --compare-receipt: backward-compatible exit 0
            rc_compat = main(["--dry-run", "--output-json", str(base_path)])
            self.assertEqual(rc_compat, 0)
            saved = json.loads(base_path.read_text(encoding="utf-8"))
            self.assertNotIn("comparison", saved)

            # With --compare-receipt against identical dry-run baseline: exit 0
            out_path = Path(tmp) / "curr.json"
            rc_same = main(["--dry-run", "--compare-receipt", str(base_path), "--output-json", str(out_path)])
            self.assertEqual(rc_same, 0)
            curr = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertIn("comparison", curr)
            self.assertFalse(curr["comparison"]["regressed"])

            # With --compare-receipt against missing file: exit 1
            rc_missing = main(["--dry-run", "--compare-receipt", str(Path(tmp) / "nope.json")])
            self.assertEqual(rc_missing, 1)


if __name__ == "__main__":
    unittest.main()
