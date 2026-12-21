"""Unit tests for ci_local --compare-summary markdown formatter (stdlib unittest)."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from fractalpus.ci_local import (
    RECEIPT_SCHEMA_VERSION,
    compare_receipts,
    format_comparison_markdown,
    main,
)


def _receipt(**overrides) -> dict:
    data = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "base_ref": "origin/main",
        "changed_files": ["fractalpus/ci_local.py"],
        "pytest_targets": ["tests/test_ci_local_compare_summary.py"],
        "dry_run": False,
        "passed": True,
        "status": "pass",
        "total_duration_seconds": 1.0,
        "steps": [
            {"name": "public_hygiene", "exit_code": 0, "duration_seconds": 0.5},
            {"name": "pytest", "exit_code": 0, "duration_seconds": 0.5},
        ],
    }
    data.update(overrides)
    return data


class TestCiLocalCompareSummary(unittest.TestCase):
    def test_regression_case(self) -> None:
        base = _receipt(
            status="pass",
            passed=True,
            total_duration_seconds=1.0,
            steps=[
                {"name": "public_hygiene", "exit_code": 0, "duration_seconds": 0.5},
                {"name": "pytest", "exit_code": 0, "duration_seconds": 0.5},
            ],
        )
        curr = _receipt(
            status="fail",
            passed=False,
            total_duration_seconds=2.5,
            steps=[
                {"name": "public_hygiene", "exit_code": 0, "duration_seconds": 0.5},
                {"name": "pytest", "exit_code": 1, "duration_seconds": 2.0},
            ],
        )
        comp = compare_receipts(base, curr, baseline_source="base.json")
        self.assertTrue(comp["regressed"])
        self.assertEqual(comp["duration_seconds"]["delta"], 1.5)

        md = format_comparison_markdown(comp)
        self.assertIn("### CI-Local Receipt Comparison", md)
        self.assertIn("REGRESSED", md)
        self.assertIn("slower", md)
        self.assertIn("+1.500", md)
        self.assertIn("#### Regressions", md)
        self.assertIn("pytest", md)

    def test_improvement_case(self) -> None:
        base = _receipt(
            status="fail",
            passed=False,
            total_duration_seconds=3.0,
            steps=[
                {"name": "public_hygiene", "exit_code": 0, "duration_seconds": 0.5},
                {"name": "pytest", "exit_code": 1, "duration_seconds": 2.5},
            ],
        )
        curr = _receipt(
            status="pass",
            passed=True,
            total_duration_seconds=1.2,
            steps=[
                {"name": "public_hygiene", "exit_code": 0, "duration_seconds": 0.5},
                {"name": "pytest", "exit_code": 0, "duration_seconds": 0.7},
            ],
        )
        comp = compare_receipts(base, curr, baseline_source="base.json")
        self.assertFalse(comp["regressed"])
        self.assertTrue(comp["improvements"])
        self.assertEqual(comp["duration_seconds"]["delta"], -1.8)

        md = format_comparison_markdown(comp)
        self.assertIn("IMPROVED", md)
        self.assertIn("faster", md)
        self.assertIn("-1.800", md)
        self.assertIn("#### Improvements", md)

    def test_deterministic_markdown_output(self) -> None:
        base = _receipt(total_duration_seconds=1.0)
        curr = _receipt(total_duration_seconds=1.5)

        comp1 = compare_receipts(base, curr, baseline_source="base.json")
        md1 = format_comparison_markdown(comp1)

        comp2 = compare_receipts(base, curr, baseline_source="base.json")
        md2 = format_comparison_markdown(comp2)

        self.assertEqual(md1, md2)
        self.assertEqual(md1.encode("utf-8"), md2.encode("utf-8"))

    def test_error_markdown_output(self) -> None:
        md = format_comparison_markdown({"error": "missing file"})
        self.assertIn("ERROR", md)
        self.assertIn("missing file", md)

    def test_cli_compare_summary_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_path = Path(tmp) / "base.json"
            base_path.write_text(json.dumps(_receipt(dry_run=True)), encoding="utf-8")

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main(["--dry-run", "--compare-receipt", str(base_path), "--compare-summary"])

            self.assertEqual(rc, 0)
            stdout = buf.getvalue()
            self.assertIn("### CI-Local Receipt Comparison", stdout)
            self.assertIn("| Metric | Baseline | Current | Delta | Status |", stdout)


if __name__ == "__main__":
    unittest.main()
