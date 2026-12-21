"""Stdlib-only unit tests for the advisory registry/worktree hygiene check in `fractalpus doctor`."""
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


def _get_hygiene_check(result: dict) -> dict:
    matches = [c for c in result["checks"] if c["name"] == "registry_worktree_hygiene"]
    assert len(matches) == 1, f"Expected exactly one 'registry_worktree_hygiene' check, got {matches!r}"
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


class TestDoctorAdvisoryHygiene(unittest.TestCase):
    def test_clean_hygiene_is_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir, plugins_dir = _make_fake_plugin_and_repo(tmp)
            fake_mod = SimpleNamespace(
                run_vitals=lambda **_kwargs: {
                    "status": "ok",
                    "health_state": "healthy",
                    "alarms": [],
                },
                check_registry_worktree_hygiene=lambda **_kwargs: {
                    "status": "ok",
                    "severity": "advisory",
                    "stale_registry_count": 0,
                    "corrupt_registry_count": 0,
                    "orphaned_worktree_count": 0,
                    "alarms": [],
                },
            )
            with mock.patch.object(
                cli,
                "_load_script_module",
                side_effect=lambda name, **_kwargs: fake_mod if name == "org_vitals" else None,
            ):
                result = cli._run_doctor_checks(repo_dir=repo_dir, plugins_dir=plugins_dir)

            check = _get_hygiene_check(result)
            self.assertEqual(check["status"], "PASS")
            self.assertIn("stale=0, corrupt=0, orphaned=0", check["detail"])
            self.assertIn("advisory", check["detail"])
            non_hygiene_fail = any(
                c["status"] == "FAIL" for c in result["checks"] if c["name"] != "registry_worktree_hygiene"
            )
            self.assertEqual(result["ok"], not non_hygiene_fail)

    def test_advisory_findings_is_warn_non_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir, plugins_dir = _make_fake_plugin_and_repo(tmp)
            fake_mod = SimpleNamespace(
                run_vitals=lambda **_kwargs: {
                    "status": "ok",
                    "health_state": "healthy",
                    "alarms": [],
                },
                check_registry_worktree_hygiene=lambda **_kwargs: {
                    "status": "advisory",
                    "severity": "advisory",
                    "stale_registry_count": 2,
                    "corrupt_registry_count": 1,
                    "orphaned_worktree_count": 0,
                    "alarms": [
                        {"code": "REGISTRY_WORKTREE_HYGIENE", "severity": "advisory", "detail": "stale/corrupt"},
                    ],
                },
            )
            with mock.patch.object(
                cli,
                "_load_script_module",
                side_effect=lambda name, **_kwargs: fake_mod if name == "org_vitals" else None,
            ):
                result = cli._run_doctor_checks(repo_dir=repo_dir, plugins_dir=plugins_dir)

            check = _get_hygiene_check(result)
            self.assertEqual(check["status"], "WARN")
            self.assertIn("stale=2", check["detail"])
            self.assertIn("corrupt=1", check["detail"])
            self.assertIn("orphaned=0", check["detail"])
            non_hygiene_fail = any(
                c["status"] == "FAIL" for c in result["checks"] if c["name"] != "registry_worktree_hygiene"
            )
            self.assertEqual(result["ok"], not non_hygiene_fail)

    def test_unavailable_function_is_warn_offline_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir, plugins_dir = _make_fake_plugin_and_repo(tmp)
            fake_mod = SimpleNamespace(
                run_vitals=lambda **_kwargs: {"status": "ok", "health_state": "healthy", "alarms": []}
            )
            with mock.patch.object(
                cli,
                "_load_script_module",
                side_effect=lambda name, **_kwargs: fake_mod if name == "org_vitals" else None,
            ):
                result = cli._run_doctor_checks(repo_dir=repo_dir, plugins_dir=plugins_dir)

            check = _get_hygiene_check(result)
            self.assertEqual(check["status"], "WARN")
            self.assertIn("unavailable", check["detail"])

    def test_exception_is_warn_offline_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir, plugins_dir = _make_fake_plugin_and_repo(tmp)

            def boom(**_kwargs: object) -> dict:
                raise RuntimeError("hygiene boom")

            fake_mod = SimpleNamespace(
                run_vitals=lambda **_kwargs: {"status": "ok", "health_state": "healthy", "alarms": []},
                check_registry_worktree_hygiene=boom,
            )
            with mock.patch.object(
                cli,
                "_load_script_module",
                side_effect=lambda name, **_kwargs: fake_mod if name == "org_vitals" else None,
            ):
                result = cli._run_doctor_checks(repo_dir=repo_dir, plugins_dir=plugins_dir)

            check = _get_hygiene_check(result)
            self.assertEqual(check["status"], "WARN")
            self.assertIn("RuntimeError", check["detail"])
            self.assertIn("hygiene boom", check["detail"])

    def test_cmd_doctor_text_and_json_include_hygiene_and_exit_zero(self) -> None:
        fake_result = {
            "ok": True,
            "checks": [
                {
                    "name": "registry_worktree_hygiene",
                    "status": "WARN",
                    "detail": "advisory: stale=1, corrupt=0, orphaned=0",
                },
            ],
            "repo_toolchains": {},
            "accelerators": {},
        }
        with mock.patch.object(cli, "_run_doctor_checks", return_value=fake_result):
            buf_text = io.StringIO()
            with redirect_stdout(buf_text):
                rc_text = cli.cmd_doctor(argparse.Namespace(repo=None, plugins_dir=None, fix=False, json=False))
            self.assertEqual(rc_text, 0)
            self.assertIn("registry_worktree_hygiene", buf_text.getvalue())
            self.assertIn("Result: OK", buf_text.getvalue())

            buf_json = io.StringIO()
            with redirect_stdout(buf_json):
                rc_json = cli.cmd_doctor(argparse.Namespace(repo=None, plugins_dir=None, fix=False, json=True))
            self.assertEqual(rc_json, 0)
            payload = json.loads(buf_json.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["checks"][0]["name"], "registry_worktree_hygiene")
            self.assertEqual(payload["checks"][0]["status"], "WARN")


if __name__ == "__main__":
    unittest.main()
