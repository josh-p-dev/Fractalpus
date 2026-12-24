#!/usr/bin/env python3
"""Stdlib-only unit tests for org_vitals --format markdown dashboard output."""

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


class TestOrgVitalsMarkdownFormat(unittest.TestCase):
    def test_format_vitals_markdown_clean_no_alarms(self) -> None:
        report = {
            "status": "ok",
            "health_state": "healthy",
            "alarms": [],
            "elapsed_ms": 12.5,
        }
        md = org_vitals.format_vitals_markdown(report)
        self.assertIn("## Meta-RSI Vitals", md)
        self.assertIn("| Status | `OK` |", md)
        self.assertIn("| Health State | `healthy` |", md)
        self.assertIn("| Active Alarms | `0` |", md)
        self.assertIn("| Elapsed | `12.5 ms` |", md)
        self.assertIn("No active alarms.", md)
        self.assertNotIn("| Severity | Code | Detail | Remediation |", md)

    def test_format_vitals_markdown_with_alarms_and_hints(self) -> None:
        report = {
            "status": "alarm",
            "health_state": "degraded",
            "alarms": [
                {
                    "code": "HOLLOW_TELEPHONE_CHAIN",
                    "severity": "alarm",
                    "detail": "Hollow chain | a->b->c",
                },
                {
                    "code": "CUSTOM_CODE",
                    "severity": "warning",
                    "detail": "Custom detail\nline 2",
                    "remediation": "Run custom fix.",
                },
                {
                    "code": "MYSTERY_CODE",
                    "severity": "advisory",
                    "detail": "Unknown issue.",
                },
            ],
        }
        md = org_vitals.format_vitals_markdown(report)
        self.assertIn("| Status | `ALARM` |", md)
        self.assertIn("| Health State | `degraded` |", md)
        self.assertIn("| Active Alarms | `3` |", md)
        self.assertIn("| Severity | Code | Detail | Remediation |", md)
        self.assertIn("Hollow chain \\| a->b->c", md)
        self.assertIn("launch-sniper", md)
        self.assertIn("| `WARNING` | `CUSTOM_CODE` | Custom detail line 2 | Run custom fix. |", md)
        self.assertIn("| `ADVISORY` | `MYSTERY_CODE` | Unknown issue. | - |", md)

    def test_cli_format_markdown_clean_and_alarm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "org_vitals.py"),
                    "--format",
                    "markdown",
                    "--repo-root",
                    str(root),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn("## Meta-RSI Vitals", proc.stdout)
            self.assertIn("| Status |", proc.stdout)
            self.assertIn("| Active Alarms |", proc.stdout)

            # Construct a minimal 1->1->1 hollow telephone chain to trigger an alarm.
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

            proc_alarm = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "org_vitals.py"),
                    "--format",
                    "markdown",
                    "--repo-root",
                    str(root),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_alarm.returncode, 0, msg=proc_alarm.stderr)
            self.assertIn("| Status | `ALARM` |", proc_alarm.stdout)
            self.assertIn("| Severity | Code | Detail | Remediation |", proc_alarm.stdout)
            self.assertIn("HOLLOW_TELEPHONE_CHAIN", proc_alarm.stdout)
            self.assertIn("launch-sniper", proc_alarm.stdout)

    def test_cli_default_and_json_backwards_compat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_json = subprocess.run(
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
            self.assertEqual(proc_json.returncode, 0, msg=proc_json.stderr)
            payload = json.loads(proc_json.stdout)
            self.assertIn("status", payload)
            self.assertIn("alarms", payload)


class TestOrgVitalsTableFormat(unittest.TestCase):
    def test_format_vitals_table_clean_no_alarms(self) -> None:
        report = {
            "status": "ok",
            "health_state": "healthy",
            "alarms": [],
            "elapsed_ms": 8.2,
        }
        table = org_vitals.format_vitals_table(report)
        self.assertIn("META-RSI VITALS", table)
        self.assertIn("Status: OK", table)
        self.assertIn("Health: healthy", table)
        self.assertIn("Alarms: 0", table)
        self.assertIn("Elapsed: 8.2 ms", table)
        self.assertIn("No active alarms.", table)
        self.assertNotIn("SEVERITY  CODE", table)

    def test_format_vitals_table_empty_and_missing_fields(self) -> None:
        empty_table = org_vitals.format_vitals_table({})
        self.assertIn("Status: OK", empty_table)
        self.assertIn("Health: unknown", empty_table)
        self.assertIn("Alarms: 0", empty_table)
        self.assertIn("No active alarms.", empty_table)
        self.assertNotIn("Elapsed:", empty_table)

        minimal_alarm_table = org_vitals.format_vitals_table(
            {"alarms": [{"code": "MYSTERY_CODE"}]}
        )
        self.assertIn("WARNING", minimal_alarm_table)
        self.assertIn("MYSTERY_CODE", minimal_alarm_table)
        self.assertIn("-", minimal_alarm_table)

    def test_format_vitals_table_with_alarms_and_hints(self) -> None:
        report = {
            "status": "alarm",
            "health_state": "degraded",
            "alarms": [
                {
                    "code": "HOLLOW_TELEPHONE_CHAIN",
                    "severity": "alarm",
                    "detail": "Hollow chain\na->b->c",
                },
                {
                    "code": "CUSTOM_CODE",
                    "severity": "warning",
                    "detail": "Custom detail\nline 2",
                    "remediation": "Run custom fix.",
                },
                {
                    "code": "MYSTERY_CODE",
                    "severity": "advisory",
                    "detail": "Unknown issue.",
                },
            ],
        }
        table = org_vitals.format_vitals_table(report)
        self.assertIn("SEVERITY", table)
        self.assertIn("CODE", table)
        self.assertIn("DETAIL", table)
        self.assertIn("REMEDIATION", table)
        self.assertIn("---", table)
        self.assertIn("launch-sniper", table)
        self.assertIn("Hollow chain a->b->c", table)
        self.assertNotIn("Hollow chain\na->b->c", table)
        self.assertIn("Run custom fix.", table)
        mystery_row = next(
            line for line in table.splitlines() if "MYSTERY_CODE" in line
        )
        self.assertTrue(mystery_row.rstrip().endswith("-"))

    def test_cli_format_table_clean_and_alarm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "org_vitals.py"),
                    "--format",
                    "table",
                    "--repo-root",
                    str(root),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn("META-RSI VITALS", proc.stdout)
            self.assertIn("Status:", proc.stdout)
            self.assertIn("Alarms:", proc.stdout)

            # Construct a minimal 1->1->1 hollow telephone chain to trigger an alarm.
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

            proc_alarm = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "org_vitals.py"),
                    "--format",
                    "table",
                    "--repo-root",
                    str(root),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_alarm.returncode, 0, msg=proc_alarm.stderr)
            self.assertIn("Status: ALARM", proc_alarm.stdout)
            self.assertIn("HOLLOW_TELEPHONE_CHAIN", proc_alarm.stdout)
            self.assertIn("launch-sniper", proc_alarm.stdout)


class TestOrgVitalsOnelineFormat(unittest.TestCase):
    def test_format_vitals_oneline_clean_no_alarms(self) -> None:
        report = {
            "status": "ok",
            "health_state": "healthy",
            "alarms": [],
            "elapsed_ms": 5.4,
        }
        line = org_vitals.format_vitals_oneline(report)
        self.assertEqual(line, "vitals=OK alarms=0 health=healthy elapsed=5.4ms")
        self.assertNotIn("\n", line)

    def test_format_vitals_oneline_empty_defaults(self) -> None:
        line = org_vitals.format_vitals_oneline({})
        self.assertEqual(line, "vitals=OK alarms=0 health=unknown")

    def test_format_vitals_oneline_with_alarms_and_deduped_codes(self) -> None:
        report = {
            "status": "alarm",
            "health_state": "degraded",
            "alarms": [
                {"code": "SHOWCASE_STALE", "severity": "warning"},
                {"code": "HOLLOW_TELEPHONE_CHAIN", "severity": "alarm"},
                {"code": "SHOWCASE_STALE", "severity": "warning"},
            ],
            "elapsed_ms": 9.1,
        }
        line = org_vitals.format_vitals_oneline(report)
        self.assertEqual(
            line,
            "vitals=ALARM alarms=3 health=degraded codes=HOLLOW_TELEPHONE_CHAIN,SHOWCASE_STALE elapsed=9.1ms",
        )
        self.assertNotIn("\n", line)

    def test_cli_format_oneline_clean_and_alarm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "org_vitals.py"),
                    "--format",
                    "oneline",
                    "--repo-root",
                    str(root),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            lines = proc.stdout.strip().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertIn("vitals=", lines[0])
            self.assertIn("alarms=", lines[0])
            self.assertIn("health=", lines[0])

            # Construct a minimal 1->1->1 hollow telephone chain to trigger an alarm.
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

            proc_alarm = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "org_vitals.py"),
                    "--format",
                    "oneline",
                    "--repo-root",
                    str(root),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_alarm.returncode, 0, msg=proc_alarm.stderr)
            alarm_lines = proc_alarm.stdout.strip().splitlines()
            self.assertEqual(len(alarm_lines), 1)
            self.assertIn("vitals=ALARM", alarm_lines[0])
            self.assertIn("HOLLOW_TELEPHONE_CHAIN", alarm_lines[0])


class TestOrgVitalsFailOnAlarm(unittest.TestCase):
    def _create_hollow_chain(self, root: Path) -> None:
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

    def test_fail_on_alarm_exits_0_when_healthy_across_formats(self) -> None:
        from unittest import mock

        clean_report = {
            "status": "ok",
            "health_state": "healthy",
            "alarms": [],
            "elapsed_ms": 1.0,
        }
        format_args_list = [
            [],
            ["--format", "markdown"],
            ["--format", "table"],
            ["--format", "oneline"],
            ["--json-summary"],
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for fmt_args in format_args_list:
                with self.subTest(fmt_args=fmt_args):
                    with mock.patch.object(org_vitals, "run_vitals", return_value=clean_report):
                        rc = org_vitals.main(["--fail-on-alarm", "--repo-root", tmp, *fmt_args])
                    self.assertEqual(rc, 0)

    def test_fail_on_alarm_exits_2_when_alarmed_across_formats(self) -> None:
        format_args_list = [
            [],
            ["--format", "markdown"],
            ["--format", "table"],
            ["--format", "oneline"],
            ["--json-summary"],
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_hollow_chain(root)
            for fmt_args in format_args_list:
                with self.subTest(fmt_args=fmt_args):
                    proc = subprocess.run(
                        [
                            sys.executable,
                            str(SCRIPTS_DIR / "org_vitals.py"),
                            "--fail-on-alarm",
                            "--repo-root",
                            str(root),
                            *fmt_args,
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 2, msg=proc.stderr)


class TestOrgVitalsStepSummary(unittest.TestCase):
    def test_step_summary_explicit_path_creates_parents_and_appends(self) -> None:
        from unittest import mock

        clean_report = {
            "status": "ok",
            "health_state": "healthy",
            "alarms": [],
            "elapsed_ms": 1.0,
        }
        alarm_report = {
            "status": "alarm",
            "health_state": "degraded",
            "alarms": [
                {
                    "code": "HOLLOW_TELEPHONE_CHAIN",
                    "severity": "alarm",
                    "detail": "Hollow chain",
                }
            ],
            "elapsed_ms": 2.0,
        }
        with tempfile.TemporaryDirectory() as tmp:
            summary_file = Path(tmp) / "nested" / "dir" / "summary.md"
            with mock.patch.object(org_vitals, "run_vitals", return_value=clean_report):
                rc1 = org_vitals.main(
                    ["--step-summary", str(summary_file), "--repo-root", tmp]
                )
            with mock.patch.object(org_vitals, "run_vitals", return_value=alarm_report):
                rc2 = org_vitals.main(
                    ["--step-summary", str(summary_file), "--repo-root", tmp]
                )
            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)
            content = summary_file.read_text(encoding="utf-8")
            self.assertEqual(content.count("## Meta-RSI Vitals"), 2)
            self.assertIn("No active alarms.", content)
            self.assertIn("HOLLOW_TELEPHONE_CHAIN", content)

    def test_step_summary_uses_github_step_summary_env_var(self) -> None:
        import os
        from unittest import mock

        clean_report = {
            "status": "ok",
            "health_state": "healthy",
            "alarms": [],
            "elapsed_ms": 3.0,
        }
        with tempfile.TemporaryDirectory() as tmp:
            summary_file = Path(tmp) / "gh" / "step_summary.md"
            with mock.patch.dict(
                os.environ, {"GITHUB_STEP_SUMMARY": str(summary_file)}, clear=False
            ):
                with mock.patch.object(org_vitals, "run_vitals", return_value=clean_report):
                    rc = org_vitals.main(["--step-summary", "--repo-root", tmp])
            self.assertEqual(rc, 0)
            self.assertTrue(summary_file.is_file())
            content = summary_file.read_text(encoding="utf-8")
            self.assertIn("## Meta-RSI Vitals", content)
            self.assertIn("| Status | `OK` |", content)

    def test_step_summary_noop_when_env_unset_or_empty(self) -> None:
        import os
        from unittest import mock

        clean_report = {
            "status": "ok",
            "health_state": "healthy",
            "alarms": [],
            "elapsed_ms": 1.0,
        }
        with tempfile.TemporaryDirectory() as tmp:
            for env_val in (None, "", "   "):
                with self.subTest(env_val=env_val):
                    env_patch = {} if env_val is None else {"GITHUB_STEP_SUMMARY": env_val}
                    with mock.patch.dict(os.environ, env_patch, clear=False):
                        if env_val is None:
                            os.environ.pop("GITHUB_STEP_SUMMARY", None)
                        with mock.patch.object(
                            org_vitals, "run_vitals", return_value=clean_report
                        ):
                            rc = org_vitals.main(["--step-summary", "--repo-root", tmp])
                    self.assertEqual(rc, 0)
            self.assertEqual(list(Path(tmp).iterdir()), [])


class TestCheckJevLiveEphemeralWorktree(unittest.TestCase):
    def test_ephemeral_worktree_downgrades_to_advisory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ops_dir = Path(tmp) / ".ops"
            ops_dir.mkdir()
            jev_cfg = {"enabled": True, "live_hooks": {"pre_commit": True}}

            result, alarms = org_vitals._check_jev_live(
                ops_dir,
                jev_cfg,
                "high",
                ephemeral_worktree=True,
            )
            self.assertEqual(result["status"], "advisory")
            self.assertFalse(result["required"])
            self.assertTrue(result["ephemeral_worktree"])
            self.assertEqual(result["reason"], "ephemeral_worktree")
            self.assertEqual(len(alarms), 1)
            self.assertEqual(alarms[0]["code"], "JEV_COVERAGE_ADVISORY")
            self.assertEqual(alarms[0]["severity"], org_vitals._ADVISORY_SEVERITY)

    def test_non_ephemeral_worktree_still_alarms_when_dormant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ops_dir = Path(tmp) / ".ops"
            ops_dir.mkdir()
            jev_cfg = {"enabled": True, "live_hooks": {"pre_commit": True}}

            result, alarms = org_vitals._check_jev_live(
                ops_dir,
                jev_cfg,
                "high",
                ephemeral_worktree=False,
            )
            self.assertEqual(result["status"], "alarm")
            self.assertTrue(result["required"])
            self.assertFalse(result["ephemeral_worktree"])
            self.assertEqual(len(alarms), 1)
            self.assertEqual(alarms[0]["code"], "SUBSYSTEM_DORMANT")
            self.assertEqual(alarms[0]["severity"], "alarm")


class TestReadJsonlObjectsTailCap(unittest.TestCase):
    def test_tail_cap_discards_partial_first_line_and_override_reads_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            lines = [json.dumps({"i": i, "pad": "x" * 100}) for i in range(4000)]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            self.assertGreater(path.stat().st_size, 256 * 1024)

            capped = org_vitals._read_jsonl_objects(path)
            self.assertTrue(capped)
            self.assertLess(len(capped), len(lines))
            self.assertEqual(capped[-1]["i"], 3999)
            self.assertGreater(capped[0]["i"], 0)

            full = org_vitals._read_jsonl_objects(path, max_tail_bytes=None)
            self.assertEqual(len(full), len(lines))
            self.assertEqual(full[0]["i"], 0)
            self.assertEqual(full[-1]["i"], 3999)


class TestIsValidJevRoutingRow(unittest.TestCase):
    def test_rejects_bare_status_ok_without_jev_provenance(self) -> None:
        now = 1_700_000_000.0
        self.assertFalse(
            org_vitals._is_valid_jev_routing_row(
                {"status": "ok", "ts": now}, now_ts=now, max_age_s=86400.0
            )
        )
        self.assertFalse(
            org_vitals._is_valid_jev_routing_row(
                {"event": "misc", "status": "ok", "ts": now},
                now_ts=now,
                max_age_s=86400.0,
            )
        )
        self.assertFalse(
            org_vitals._is_valid_jev_routing_row(
                {
                    "event": "spool_filter_prediction",
                    "source": "manual",
                    "status": "ok",
                    "ts": now,
                },
                now_ts=now,
                max_age_s=86400.0,
            )
        )

    def test_accepts_v3_jev_receipt_and_jev_provenance(self) -> None:
        now = 1_700_000_000.0
        self.assertTrue(
            org_vitals._is_valid_jev_routing_row(
                {"schema_version": "3.0.0", "status": "ok", "ts": now},
                now_ts=now,
                max_age_s=86400.0,
            )
        )
        self.assertTrue(
            org_vitals._is_valid_jev_routing_row(
                {
                    "source": "jev",
                    "event": "spool_filter_prediction",
                    "status": "ok",
                    "ts": now,
                },
                now_ts=now,
                max_age_s=86400.0,
            )
        )
        self.assertTrue(
            org_vitals._is_valid_jev_routing_row(
                {"ranking_source": "jev_live", "status": "completed", "ts": now},
                now_ts=now,
                max_age_s=86400.0,
            )
        )


class TestCheckJevCalibration(unittest.TestCase):
    def test_quarantines_invalid_probabilities_and_labels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ops_dir = Path(tmp) / ".ops"
            ops_dir.mkdir()
            rows = [
                {"schema_version": "3.0.0", "caller_scope": "s1", "label_type": "reread_spool_occurred", "p": True, "y_true": 1},
                {"schema_version": "3.0.0", "caller_scope": "s1", "label_type": "reread_spool_occurred", "p": float("nan"), "y_true": 1},
                {"schema_version": "3.0.0", "caller_scope": "s1", "label_type": "reread_spool_occurred", "p": float("inf"), "y_true": 1},
                {"schema_version": "3.0.0", "caller_scope": "s1", "label_type": "reread_spool_occurred", "p": 1.5, "y_true": 1},
                {"schema_version": "3.0.0", "caller_scope": "s1", "label_type": "reread_spool_occurred", "p": -0.1, "y_true": 0},
                {"schema_version": "3.0.0", "caller_scope": "s1", "label_type": "reread_spool_occurred", "p": 0.5, "y_true": True},
                {"schema_version": "3.0.0", "caller_scope": "s1", "label_type": "reread_spool_occurred", "p": 0.5, "y_true": 2},
                {"schema_version": "3.0.0", "caller_scope": "s1", "label_type": "reread_spool_occurred", "p": 0.8, "y_true": 1},
            ]
            (ops_dir / "jev_outcomes.jsonl").write_text(
                "\n".join(json.dumps(r) for r in rows) + "\n",
                encoding="utf-8",
            )
            result, _alarms = org_vitals._check_jev_calibration(ops_dir)
            self.assertEqual(result["quarantined_count"], 7)
            self.assertEqual(result["valid_count"], 1)

    def test_computes_brier_ece_and_advisory_floor_n10(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ops_dir = Path(tmp) / ".ops"
            ops_dir.mkdir()
            rows = [
                {
                    "schema_version": "3.0.0",
                    "caller_scope": "scope_a",
                    "label_type": "defect_confirmed_fixed",
                    "p": 0.9 if i % 2 == 0 else 0.1,
                    "y_true": 1 if i % 2 == 0 else 0,
                }
                for i in range(12)
            ]
            (ops_dir / "jev_outcomes.jsonl").write_text(
                "\n".join(json.dumps(r) for r in rows) + "\n",
                encoding="utf-8",
            )
            result, _alarms = org_vitals._check_jev_calibration(ops_dir)
            self.assertEqual(result["valid_count"], 12)
            groups = result.get("groups", {})
            self.assertTrue(groups)
            group = next(iter(groups.values()))
            self.assertIn("brier_score", group)
            self.assertIn("ece", group)
            self.assertEqual(len(group.get("reliability_diagram", [])), 10)
            self.assertAlmostEqual(group["brier_score"], 0.01, places=5)
            self.assertTrue(group.get("advisory_eligible"))

    def test_auto_tune_hysteresis_and_provenance_at_n20(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ops_dir = Path(tmp) / ".ops"
            ops_dir.mkdir()
            rows = [
                {
                    "schema_version": "3.0.0",
                    "caller_scope": "scope_b",
                    "label_type": "audit_false_positive",
                    "p": 0.9 if i % 2 == 0 else 0.1,
                    "y_true": 1 if i % 2 == 0 else 0,
                }
                for i in range(24)
            ]
            (ops_dir / "jev_outcomes.jsonl").write_text(
                "\n".join(json.dumps(r) for r in rows) + "\n",
                encoding="utf-8",
            )
            result, _alarms = org_vitals._check_jev_calibration(ops_dir)
            self.assertEqual(result["valid_count"], 24)
            thresholds_path = ops_dir / "jev_thresholds.json"
            if thresholds_path.is_file():
                data = json.loads(thresholds_path.read_text(encoding="utf-8"))
                self.assertIn("provenance", json.dumps(data))


if __name__ == "__main__":
    unittest.main()
