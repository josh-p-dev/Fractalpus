"""Stdlib-only unit tests for actionable `config_lock_sync` hints in `fractalpus doctor`."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import fractalpus_cli as cli


def _get_sync_check(result: dict) -> dict:
    matches = [c for c in result["checks"] if c["name"] == "config_lock_sync"]
    assert len(matches) == 1, f"Expected exactly one 'config_lock_sync' check, got {matches!r}"
    return matches[0]


def _make_fake_plugin_and_repo(tmp_dir: str, plugin_version: str = "2.0.0") -> tuple[Path, Path]:
    root = Path(tmp_dir)
    plugin_dir = root / "plugins" / "fractalpus"
    (plugin_dir / ".claude-plugin").mkdir(parents=True)
    (plugin_dir / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": plugin_version}),
        encoding="utf-8",
    )
    repo_dir = root / "repo"
    (repo_dir / ".ops").mkdir(parents=True)
    return repo_dir, plugin_dir.parent


class TestDoctorConfigLockHint(unittest.TestCase):
    def test_version_drift_warn_includes_lock_path_and_upgrade_repo_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir, plugins_dir = _make_fake_plugin_and_repo(tmp, plugin_version="2.0.0")
            cfg_path = repo_dir / ".ops" / "fractalpus.json"
            lock_path = repo_dir / ".ops" / "fractalpus.lock.json"
            cfg_path.write_text(json.dumps({"schema_version": "1.0"}), encoding="utf-8")
            lock_path.write_text(
                json.dumps({"schema_version": "1.0", "installed_version": "1.5.0"}),
                encoding="utf-8",
            )

            with mock.patch.object(cli, "get_plugin_version", return_value="2.0.0"):
                result = cli._run_doctor_checks(repo_dir=repo_dir, plugins_dir=plugins_dir)
            check = _get_sync_check(result)

            self.assertEqual(check["status"], "WARN")
            self.assertIn(str(lock_path), check["detail"])
            self.assertIn(f'fractalpus upgrade --repo "{repo_dir}"', check["detail"])
            self.assertIn("1.5.0", check["detail"])
            self.assertIn("2.0.0", check["detail"])

    def test_missing_lockfile_warn_includes_paths_and_upgrade_repo_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir, plugins_dir = _make_fake_plugin_and_repo(tmp)
            cfg_path = repo_dir / ".ops" / "fractalpus.json"
            lock_path = repo_dir / ".ops" / "fractalpus.lock.json"
            cfg_path.write_text(json.dumps({"schema_version": "1.0"}), encoding="utf-8")

            with mock.patch.object(cli, "get_plugin_version", return_value="2.0.0"):
                result = cli._run_doctor_checks(repo_dir=repo_dir, plugins_dir=plugins_dir)
            check = _get_sync_check(result)

            self.assertEqual(check["status"], "WARN")
            self.assertIn(str(cfg_path), check["detail"])
            self.assertIn(str(lock_path), check["detail"])
            self.assertIn(f'fractalpus upgrade --repo "{repo_dir}"', check["detail"])

    def test_missing_config_warn_includes_paths_and_upgrade_repo_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir, plugins_dir = _make_fake_plugin_and_repo(tmp)
            cfg_path = repo_dir / ".ops" / "fractalpus.json"
            lock_path = repo_dir / ".ops" / "fractalpus.lock.json"
            lock_path.write_text(
                json.dumps({"schema_version": "1.0", "installed_version": "2.0.0"}),
                encoding="utf-8",
            )

            with mock.patch.object(cli, "get_plugin_version", return_value="2.0.0"):
                result = cli._run_doctor_checks(repo_dir=repo_dir, plugins_dir=plugins_dir)
            check = _get_sync_check(result)

            self.assertEqual(check["status"], "WARN")
            self.assertIn(str(lock_path), check["detail"])
            self.assertIn(str(cfg_path), check["detail"])
            self.assertIn(f'fractalpus upgrade --repo "{repo_dir}"', check["detail"])


if __name__ == "__main__":
    unittest.main()
