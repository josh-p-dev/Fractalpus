#!/usr/bin/env python3
"""Stdlib-only unit tests for org_vitals remediation hints in JSON/CLI output."""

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


class TestOrgVitalsRemediationHints(unittest.TestCase):
    def test_hollow_telephone_chain_hint_present(self) -> None:
        hint = org_vitals.get_remediation_hint("HOLLOW_TELEPHONE_CHAIN")
        self.assertTrue(hint)
        self.assertIn("launch-sniper", hint)

    def test_unknown_code_returns_empty_hint(self) -> None:
        self.assertEqual(org_vitals.get_remediation_hint("UNKNOWN_NONEXISTENT_CODE"), "")
        self.assertEqual(org_vitals.get_remediation_hint(""), "")

    def test_core_alarm_codes_have_non_empty_hints(self) -> None:
        required_codes = (
            "HOLLOW_TELEPHONE_CHAIN",
            "COORDINATOR_SERIAL_CHURN",
            "SERIAL_WATERFALL_WAVE",
            "L3_SOLO_BUILDER",
            "CONFIG_KEY_TYPO",
            "SUBSYSTEM_DORMANT",
            "REGISTRY_WORKTREE_HYGIENE",
            "OBSERVER_MISSED_EVENT",
            "TELEMETRY_UNKNOWN",
        )
        for code in required_codes:
            self.assertIn(code, org_vitals.ALARM_REMEDIATION_HINTS)
            self.assertTrue(org_vitals.ALARM_REMEDIATION_HINTS[code].strip())

    def test_format_vitals_banner_empty_when_no_alarms(self) -> None:
        self.assertEqual(org_vitals.format_vitals_banner({"alarms": []}), "")
        self.assertEqual(org_vitals.format_vitals_banner({}), "")

    def test_format_vitals_banner_includes_fix_line_for_known_alarm(self) -> None:
        report = {
            "alarms": [
                {
                    "code": "HOLLOW_TELEPHONE_CHAIN",
                    "severity": "alarm",
                    "detail": "Hollow telephone chain detected (chain=a->b->c).",
                }
            ]
        }
        banner = org_vitals.format_vitals_banner(report)
        self.assertIn("[META-RSI VITALS]", banner)
        self.assertIn("- [ALARM] HOLLOW_TELEPHONE_CHAIN: Hollow telephone chain detected (chain=a->b->c).", banner)
        self.assertIn("  -> Fix: ", banner)
        self.assertIn("launch-sniper", banner)

    def test_format_vitals_banner_respects_custom_remediation_override(self) -> None:
        report = {
            "alarms": [
                {
                    "code": "CUSTOM_ALARM",
                    "severity": "warning",
                    "detail": "Something happened.",
                    "remediation": "Do the custom fix.",
                }
            ]
        }
        banner = org_vitals.format_vitals_banner(report)
        self.assertIn("- [WARNING] CUSTOM_ALARM: Something happened.", banner)
        self.assertIn("  -> Fix: Do the custom fix.", banner)

    def test_format_vitals_banner_omits_fix_line_for_unknown_alarm_without_hint(self) -> None:
        report = {
            "alarms": [
                {
                    "code": "MYSTERY_CODE",
                    "severity": "warning",
                    "detail": "Unknown detail.",
                }
            ]
        }
        banner = org_vitals.format_vitals_banner(report)
        self.assertEqual(
            banner,
            "[META-RSI VITALS]\n- [WARNING] MYSTERY_CODE: Unknown detail.",
        )

    def test_run_vitals_enriches_json_and_preserves_backward_compat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ops = root / ".ops"
            shifts = ops / "shifts"
            (shifts / "l0").mkdir(parents=True)
            (shifts / "l1").mkdir(parents=True)
            (shifts / "l2").mkdir(parents=True)

            # Construct a minimal 1->1->1 hollow telephone chain.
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

            report = org_vitals.run_vitals(
                repo_root=root,
                fast_local_only=True,
                shifts_dir=shifts,
            )

            # Backward-compatible top-level keys remain intact.
            for key in ("status", "health_state", "alarms", "checks", "elapsed_ms"):
                self.assertIn(key, report)

            self.assertEqual(report["status"], "alarm")
            self.assertIn("remediation_hints", report)
            self.assertIn("HOLLOW_TELEPHONE_CHAIN", report["remediation_hints"])

            hollow_alarms = [
                a for a in report["alarms"] if a.get("code") == "HOLLOW_TELEPHONE_CHAIN"
            ]
            self.assertTrue(hollow_alarms)
            self.assertEqual(
                hollow_alarms[0]["remediation"],
                org_vitals.get_remediation_hint("HOLLOW_TELEPHONE_CHAIN"),
            )

            banner = org_vitals.format_vitals_banner(report)
            self.assertIn("HOLLOW_TELEPHONE_CHAIN", banner)
            self.assertIn("  -> Fix: ", banner)

    def test_cli_json_emits_remediation_hints_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "org_vitals.py"),
                    "--json",
                    "--repo-root",
                    tmp,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertIn("remediation_hints", payload)
            self.assertIsInstance(payload["remediation_hints"], dict)
            self.assertIn("alarms", payload)


if __name__ == "__main__":
    unittest.main()
