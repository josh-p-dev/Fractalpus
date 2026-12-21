#!/usr/bin/env python3
"""Stdlib-only unit tests for org_vitals --baseline-diff."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import org_vitals  # noqa: E402


class TestComputeBaselineDiff(unittest.TestCase):
    def test_added_and_resolved_alarms_and_health_changed(self) -> None:
        baseline = {
            "health_state": "healthy",
            "elapsed_ms": 100,
            "alarms": [
                {"code": "OLD_ONE"},
                {"code": "SHARED"},
            ],
        }
        current = {
            "health_state": "degraded",
            "elapsed_ms": 112.5,
            "alarms": [
                {"code": "SHARED"},
                {"code": "NEW_B"},
                {"code": "NEW_A"},
            ],
        }
        diff = org_vitals.compute_baseline_diff(current, baseline)
        self.assertEqual(diff["baseline_alarm_count"], 2)
        self.assertEqual(diff["current_alarm_count"], 3)
        self.assertEqual(diff["alarm_count_delta"], 1)
        self.assertEqual(diff["baseline_health_state"], "healthy")
        self.assertEqual(diff["current_health_state"], "degraded")
        self.assertEqual(diff["health_state_transition"], "healthy -> degraded")
        self.assertTrue(diff["health_changed"])
        self.assertEqual(diff["elapsed_ms_delta"], 12.5)
        self.assertEqual(diff["added_alarm_codes"], ["NEW_A", "NEW_B"])
        self.assertEqual(diff["resolved_alarm_codes"], ["OLD_ONE"])

    def test_health_unchanged_and_elapsed_rounding(self) -> None:
        baseline = {
            "health_state": "healthy",
            "elapsed_ms": 10.0,
            "alarms": [],
        }
        current = {
            "health_state": "healthy",
            "elapsed_ms": 10.12349,
            "alarms": [],
        }
        diff = org_vitals.compute_baseline_diff(current, baseline)
        self.assertEqual(diff["alarm_count_delta"], 0)
        self.assertEqual(diff["health_state_transition"], "unchanged")
        self.assertFalse(diff["health_changed"])
        self.assertEqual(diff["elapsed_ms_delta"], 0.123)
        self.assertEqual(diff["added_alarm_codes"], [])
        self.assertEqual(diff["resolved_alarm_codes"], [])

    def test_elapsed_ms_delta_none_for_missing_bool_or_non_numeric(self) -> None:
        cases = [
            ({}, {}),
            ({"elapsed_ms": 10}, {}),
            ({}, {"elapsed_ms": 10}),
            ({"elapsed_ms": True}, {"elapsed_ms": 10}),
            ({"elapsed_ms": 10}, {"elapsed_ms": False}),
            ({"elapsed_ms": "12"}, {"elapsed_ms": 10}),
            ({"elapsed_ms": None}, {"elapsed_ms": 10}),
        ]
        for current, baseline in cases:
            with self.subTest(current=current, baseline=baseline):
                diff = org_vitals.compute_baseline_diff(current, baseline)
                self.assertIsNone(diff["elapsed_ms_delta"])

    def test_robust_to_non_list_and_malformed_alarms(self) -> None:
        baseline = {
            "alarms": {"not": "a list"},
        }
        current = {
            "alarms": [
                "not-a-mapping",
                123,
                None,
                {"code": "  "},
                {"code": "  TRIMMED_CODE  "},
                {"no_code": True},
            ],
        }
        diff = org_vitals.compute_baseline_diff(current, baseline)
        self.assertEqual(diff["baseline_alarm_count"], 0)
        self.assertEqual(diff["baseline_health_state"], "unknown")
        self.assertEqual(diff["current_health_state"], "unknown")
        self.assertEqual(diff["health_state_transition"], "unchanged")
        self.assertFalse(diff["health_changed"])
        self.assertEqual(diff["added_alarm_codes"], ["TRIMMED_CODE"])
        self.assertEqual(diff["resolved_alarm_codes"], [])

        diff_none = org_vitals.compute_baseline_diff({"alarms": None}, {"alarms": None})
        self.assertEqual(diff_none["baseline_alarm_count"], 0)
        self.assertEqual(diff_none["current_alarm_count"], 0)
        self.assertEqual(diff_none["alarm_count_delta"], 0)


class TestFormatBaselineDiff(unittest.TestCase):
    def test_format_with_changes_and_elapsed(self) -> None:
        diff = {
            "alarm_count_delta": 1,
            "baseline_alarm_count": 0,
            "current_alarm_count": 1,
            "baseline_health_state": "healthy",
            "current_health_state": "degraded",
            "health_state_transition": "healthy -> degraded",
            "health_changed": True,
            "elapsed_ms_delta": 12,
            "added_alarm_codes": ["FOO", "BAR"],
            "resolved_alarm_codes": ["OLD"],
        }
        text = org_vitals.format_baseline_diff(diff)
        self.assertIn("baseline-diff:", text)
        self.assertIn("alarms=+1 (0->1)", text)
        self.assertIn("healthy->degraded", text)
        self.assertIn("added=FOO,BAR", text)
        self.assertIn("resolved=OLD", text)
        self.assertIn("elapsed=+12ms", text)

    def test_format_unchanged_and_no_elapsed(self) -> None:
        diff = {
            "alarm_count_delta": 0,
            "baseline_alarm_count": 1,
            "current_alarm_count": 1,
            "baseline_health_state": "healthy",
            "current_health_state": "healthy",
            "health_state_transition": "unchanged",
            "health_changed": False,
            "elapsed_ms_delta": None,
            "added_alarm_codes": [],
            "resolved_alarm_codes": [],
        }
        text = org_vitals.format_baseline_diff(diff)
        self.assertIn("baseline-diff:", text)
        self.assertIn("alarms=+0 (1->1)", text)
        self.assertIn("health=unchanged", text)
        self.assertIn("added=-", text)
        self.assertIn("resolved=-", text)
        self.assertNotIn("elapsed=", text)


class TestOrgVitalsBaselineDiffCli(unittest.TestCase):
    def _run_main(self, argv: list[str]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = org_vitals.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_missing_baseline_file_returns_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "does-not-exist.json"
            code, _out, err = self._run_main(
                ["--repo-root", str(root), "--baseline-diff", str(missing)]
            )
            self.assertEqual(code, 2)
            self.assertTrue(err.strip())

    def test_invalid_json_baseline_file_returns_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad = root / "bad.json"
            bad.write_text("{not valid json", encoding="utf-8")
            code, _out, err = self._run_main(
                ["--repo-root", str(root), "--baseline-diff", str(bad)]
            )
            self.assertEqual(code, 2)
            self.assertTrue(err.strip())

    def test_valid_baseline_with_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            baseline = root / "baseline.json"
            baseline.write_text(
                json.dumps({"health_state": "healthy", "alarms": []}),
                encoding="utf-8",
            )
            code, out, err = self._run_main(
                ["--repo-root", str(root), "--json", "--baseline-diff", str(baseline)]
            )
            self.assertEqual(code, 0, msg=err)
            payload = json.loads(out)
            self.assertIn("baseline_diff", payload)
            self.assertIsInstance(payload["baseline_diff"], dict)

    def test_valid_baseline_with_json_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            baseline = root / "baseline.json"
            baseline.write_text(
                json.dumps({"health_state": "healthy", "alarms": []}),
                encoding="utf-8",
            )
            code, out, err = self._run_main(
                [
                    "--repo-root",
                    str(root),
                    "--json-summary",
                    "--baseline-diff",
                    str(baseline),
                ]
            )
            self.assertEqual(code, 0, msg=err)
            payload = json.loads(out)
            self.assertIn("baseline_diff", payload)
            self.assertIsInstance(payload["baseline_diff"], dict)

    def test_valid_baseline_with_oneline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            baseline = root / "baseline.json"
            baseline.write_text(
                json.dumps({"health_state": "healthy", "alarms": []}),
                encoding="utf-8",
            )
            code, out, err = self._run_main(
                [
                    "--repo-root",
                    str(root),
                    "--format",
                    "oneline",
                    "--baseline-diff",
                    str(baseline),
                ]
            )
            self.assertEqual(code, 0, msg=err)
            self.assertIn("baseline-diff:", out)

    def test_omitted_baseline_diff_with_json_summary_is_backward_compatible(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            code, out, err = self._run_main(
                ["--repo-root", str(root), "--json-summary"]
            )
            self.assertEqual(code, 0, msg=err)
            payload = json.loads(out)
            self.assertNotIn("baseline_diff", payload)


if __name__ == "__main__":
    unittest.main()
