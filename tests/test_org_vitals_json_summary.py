#!/usr/bin/env python3
"""Stdlib-only unit tests for org_vitals --json-summary output."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import org_vitals  # noqa: E402

EXPECTED_KEYS = [
    "alarm_codes",
    "alarm_count",
    "recommended_action",
    "remediation_count",
    "status",
]


def _write_hollow_telephone_chain(root: Path) -> None:
    """Construct a minimal 1->1->1 hollow telephone chain to trigger an alarm."""
    shifts = root / ".ops" / "shifts"
    (shifts / "l0").mkdir(parents=True)
    (shifts / "l1").mkdir(parents=True)
    (shifts / "l2").mkdir(parents=True)
    (shifts / "l0" / "shift.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-l0",
                "level": "L0",
                "slot": "l0",
                "child_cids": ["cid-l1"],
            }
        ),
        encoding="utf-8",
    )
    (shifts / "l1" / "shift.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-l1",
                "parent_cid": "cid-l0",
                "level": "L1",
                "slot": "l1",
                "child_cids": ["cid-l2"],
            }
        ),
        encoding="utf-8",
    )
    (shifts / "l2" / "shift.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-l2",
                "parent_cid": "cid-l1",
                "level": "L2",
                "slot": "l2",
                "child_cids": [],
            }
        ),
        encoding="utf-8",
    )


class TestOrgVitalsJsonSummary(unittest.TestCase):
    def test_format_vitals_json_summary_clean(self) -> None:
        report = {
            "status": "ok",
            "health_state": "healthy",
            "alarms": [],
        }
        summary = org_vitals.format_vitals_json_summary(report)
        self.assertEqual(list(summary.keys()), EXPECTED_KEYS)
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["alarm_count"], 0)
        self.assertEqual(summary["alarm_codes"], [])
        self.assertEqual(summary["remediation_count"], 0)
        self.assertEqual(summary["recommended_action"], "continue")

    def test_format_vitals_json_summary_alarm_state(self) -> None:
        report = {
            "status": "alarm",
            "health_state": "degraded",
            "alarms": [
                {
                    "code": "HOLLOW_TELEPHONE_CHAIN",
                    "severity": "alarm",
                    "detail": "Hollow chain a->b->c",
                },
                {
                    "code": "CUSTOM_CODE",
                    "severity": "warning",
                    "detail": "Custom warning",
                    "remediation": "Run custom fix.",
                },
                {
                    "code": "HOLLOW_TELEPHONE_CHAIN",
                    "severity": "alarm",
                    "detail": "Duplicate hollow chain entry",
                },
                {
                    "code": "ASTRA_COVERAGE_ADVISORY",
                    "severity": "advisory",
                    "detail": "Advisory note.",
                },
            ],
        }
        summary = org_vitals.format_vitals_json_summary(report)
        self.assertEqual(list(summary.keys()), EXPECTED_KEYS)
        self.assertEqual(summary["status"], "alarm")
        self.assertEqual(
            summary["alarm_codes"],
            ["ASTRA_COVERAGE_ADVISORY", "CUSTOM_CODE", "HOLLOW_TELEPHONE_CHAIN"],
        )
        self.assertEqual(summary["alarm_count"], 4)
        self.assertEqual(summary["remediation_count"], 3)
        self.assertEqual(summary["recommended_action"], "remediate")

    def test_format_vitals_json_summary_advisory_only(self) -> None:
        report = {
            "status": "alarm",
            "health_state": "healthy",
            "alarms": [
                {
                    "code": "ASTRA_COVERAGE_ADVISORY",
                    "severity": "advisory",
                    "detail": "Run peer sniper on high-risk PRs.",
                },
            ],
        }
        summary = org_vitals.format_vitals_json_summary(report)
        self.assertEqual(list(summary.keys()), EXPECTED_KEYS)
        self.assertEqual(summary["recommended_action"], "review_advisories")
        self.assertEqual(summary["alarm_count"], 1)
        self.assertEqual(summary["alarm_codes"], ["ASTRA_COVERAGE_ADVISORY"])

    def test_cli_json_summary_clean_and_alarm_and_determinism(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cmd = [
                sys.executable,
                str(SCRIPTS_DIR / "org_vitals.py"),
                "--json-summary",
                "--repo-root",
                str(root),
            ]
            proc1 = subprocess.run(cmd, capture_output=True, text=True, check=False)
            proc2 = subprocess.run(cmd, capture_output=True, text=True, check=False)
            self.assertEqual(proc1.returncode, 0, msg=proc1.stderr)
            self.assertEqual(proc2.returncode, 0, msg=proc2.stderr)
            self.assertEqual(proc1.stdout, proc2.stdout)

            payload_clean = json.loads(proc1.stdout)
            self.assertIsInstance(payload_clean, dict)
            self.assertEqual(list(payload_clean.keys()), sorted(payload_clean.keys()))
            self.assertEqual(list(payload_clean.keys()), EXPECTED_KEYS)

            _write_hollow_telephone_chain(root)
            proc_alarm1 = subprocess.run(cmd, capture_output=True, text=True, check=False)
            proc_alarm2 = subprocess.run(cmd, capture_output=True, text=True, check=False)
            self.assertEqual(proc_alarm1.returncode, 0, msg=proc_alarm1.stderr)
            self.assertEqual(proc_alarm2.returncode, 0, msg=proc_alarm2.stderr)
            self.assertEqual(proc_alarm1.stdout, proc_alarm2.stdout)

            payload_alarm = json.loads(proc_alarm1.stdout)
            self.assertIsInstance(payload_alarm, dict)
            self.assertEqual(list(payload_alarm.keys()), sorted(payload_alarm.keys()))
            self.assertEqual(list(payload_alarm.keys()), EXPECTED_KEYS)
            self.assertEqual(payload_alarm["status"], "alarm")
            self.assertIn("HOLLOW_TELEPHONE_CHAIN", payload_alarm["alarm_codes"])
            self.assertEqual(payload_alarm["recommended_action"], "remediate")


if __name__ == "__main__":
    unittest.main()
