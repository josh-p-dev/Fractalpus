"""Stdlib-only unit tests for the advisory vitals check in `fractalpus doctor`."""
from __future__ import annotations

import argparse
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import fractalpus_cli as cli


def _get_vitals_check(result: dict) -> dict:
    matches = [c for c in result["checks"] if c["name"] == "vitals"]
    assert len(matches) == 1, f"Expected exactly one 'vitals' check, got {matches!r}"
    return matches[0]


def _make_fake_plugin_and_repo(tmp_dir: str) -> tuple[Path, Path]:
    root = Path(tmp_dir)
    plugin_dir = root / "plugins" / "fractalpus"
    (plugin_dir / ".claude-plugin").mkdir(parents=True)
    (plugin_dir / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "0.0.1"}), encoding="utf-8"
    )
    repo_dir = root / "repo"
    (repo_dir / ".ops").mkdir(parents=True)
    return repo_dir, plugin_dir.parent


class TestDoctorAdvisoryVitals(unittest.TestCase):
    def test_healthy_vitals_is_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir, plugins_dir = _make_fake_plugin_and_repo(tmp)
            fake_mod = SimpleNamespace(
                run_vitals=lambda **_kwargs: {
                    "status": "ok",
                    "health_state": "healthy",
                    "alarms": [],
                }
            )
            with mock.patch.object(
                cli,
                "_load_script_module",
                side_effect=lambda name, **_kwargs: fake_mod if name == "org_vitals" else None,
            ):
                result = cli._run_doctor_checks(repo_dir=repo_dir, plugins_dir=plugins_dir)

            check = _get_vitals_check(result)
            self.assertEqual(check["status"], "PASS")
            self.assertIn("healthy", check["detail"])
            self.assertIn("advisory", check["detail"])
            # Any non-vitals FAILs should not be caused by vitals.
            non_vitals_fail = any(c["status"] == "FAIL" for c in result["checks"] if c["name"] != "vitals")
            self.assertEqual(result["ok"], not non_vitals_fail)

    def test_alarm_vitals_is_warn_non_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir, plugins_dir = _make_fake_plugin_and_repo(tmp)
            fake_mod = SimpleNamespace(
                run_vitals=lambda **_kwargs: {
                    "status": "alarm",
                    "health_state": "degraded",
                    "alarms": [
                        {"code": "SUBSYSTEM_DORMANT", "severity": "alarm", "detail": "dormant"},
                    ],
                }
            )
            with mock.patch.object(
                cli,
                "_load_script_module",
                side_effect=lambda name, **_kwargs: fake_mod if name == "org_vitals" else None,
            ):
                result = cli._run_doctor_checks(repo_dir=repo_dir, plugins_dir=plugins_dir)

            check = _get_vitals_check(result)
            self.assertEqual(check["status"], "WARN")
            self.assertIn("SUBSYSTEM_DORMANT", check["detail"])
            self.assertIn("degraded", check["detail"])
            non_vitals_fail = any(c["status"] == "FAIL" for c in result["checks"] if c["name"] != "vitals")
            self.assertEqual(result["ok"], not non_vitals_fail)

    def test_unavailable_module_is_warn_offline_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir, plugins_dir = _make_fake_plugin_and_repo(tmp)
            with mock.patch.object(cli, "_load_script_module", return_value=None):
                result = cli._run_doctor_checks(repo_dir=repo_dir, plugins_dir=plugins_dir)

            check = _get_vitals_check(result)
            self.assertEqual(check["status"], "WARN")
            self.assertIn("unavailable", check["detail"])
            non_vitals_fail = any(c["status"] == "FAIL" for c in result["checks"] if c["name"] != "vitals")
            self.assertEqual(result["ok"], not non_vitals_fail)

    def test_exception_in_run_vitals_is_warn_offline_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir, plugins_dir = _make_fake_plugin_and_repo(tmp)

            def boom(**_kwargs: object) -> dict:
                raise RuntimeError("offline boom")

            fake_mod = SimpleNamespace(run_vitals=boom)
            with mock.patch.object(
                cli,
                "_load_script_module",
                side_effect=lambda name, **_kwargs: fake_mod if name == "org_vitals" else None,
            ):
                result = cli._run_doctor_checks(repo_dir=repo_dir, plugins_dir=plugins_dir)

            check = _get_vitals_check(result)
            self.assertEqual(check["status"], "WARN")
            self.assertIn("RuntimeError", check["detail"])
            self.assertIn("offline boom", check["detail"])

    def test_cmd_doctor_text_and_json_include_vitals_and_exit_zero(self) -> None:
        fake_result = {
            "ok": True,
            "checks": [
                {"name": "vitals", "status": "WARN", "detail": "advisory: health=degraded, alarms=1 (SUBSYSTEM_DORMANT)"},
            ],
            "repo_toolchains": {},
            "accelerators": {},
        }
        with mock.patch.object(cli, "_run_doctor_checks", return_value=fake_result):
            # Text output
            buf_text = io.StringIO()
            with redirect_stdout(buf_text):
                rc_text = cli.cmd_doctor(argparse.Namespace(repo=None, plugins_dir=None, fix=False, json=False))
            self.assertEqual(rc_text, 0)
            self.assertIn("[WARN]", buf_text.getvalue())
            self.assertIn("vitals", buf_text.getvalue())
            self.assertIn("Result: OK", buf_text.getvalue())

            # JSON output
            buf_json = io.StringIO()
            with redirect_stdout(buf_json):
                rc_json = cli.cmd_doctor(argparse.Namespace(repo=None, plugins_dir=None, fix=False, json=True))
            self.assertEqual(rc_json, 0)
            payload = json.loads(buf_json.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["checks"][0]["name"], "vitals")
            self.assertEqual(payload["checks"][0]["status"], "WARN")


if __name__ == "__main__":
    unittest.main()
