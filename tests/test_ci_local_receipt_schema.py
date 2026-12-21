"""Stdlib-only unit tests for ci_local JSON receipt schema and --output-json."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fractalpus import ci_local

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestWriteJsonReceipt(unittest.TestCase):
    def test_creates_parent_dirs_and_writes_utf8_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "nested" / "dir" / "receipt.json"
            payload = {"schema_version": ci_local.RECEIPT_SCHEMA_VERSION, "status": "pass", "note": "ok"}

            ok = ci_local.write_json_receipt(out_path, payload)

            self.assertTrue(ok)
            self.assertTrue(out_path.is_file())
            raw = out_path.read_text(encoding="utf-8")
            self.assertTrue(raw.endswith("\n"))
            self.assertEqual(json.loads(raw), payload)

    def test_oserror_fails_soft_with_stderr_warning(self) -> None:
        stderr = io.StringIO()
        with mock.patch.object(Path, "write_text", side_effect=OSError("disk full")), mock.patch.object(
            sys, "stderr", stderr
        ):
            ok = ci_local.write_json_receipt(Path("unused") / "receipt.json", {"status": "pass"})

        self.assertFalse(ok)
        self.assertIn("Warning:", stderr.getvalue())
        self.assertIn("disk full", stderr.getvalue())


class TestCiLocalReceiptSchema(unittest.TestCase):
    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "fractalpus.ci_local", "--repo", str(REPO_ROOT), *args],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )

    def test_changed_mode_output_json_and_schema_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "sub" / "changed_receipt.json"
            proc = self._run_cli("--changed", "--base", "HEAD", "--output-json", str(out_path))

            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertTrue(out_path.is_file())
            data = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(data["schema_version"], ci_local.RECEIPT_SCHEMA_VERSION)
            self.assertEqual(data["requested_base_ref"], "HEAD")
            self.assertEqual(data["base_ref"], "HEAD")
            self.assertFalse(data["base_ref_fallback"])
            self.assertEqual(data["status"], "pass")

    def test_dry_run_mode_output_json_and_fallback_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "nested" / "dry_run_receipt.json"
            missing_ref = "nonexistent-ref-xyz"
            proc = self._run_cli("--dry-run", "--base", missing_ref, "--output-json", str(out_path))

            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertTrue(out_path.is_file())
            data = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(data["schema_version"], ci_local.RECEIPT_SCHEMA_VERSION)
            self.assertEqual(data["requested_base_ref"], missing_ref)
            self.assertNotEqual(data["base_ref"], missing_ref)
            self.assertTrue(data["base_ref_fallback"])
            self.assertEqual(data["status"], "dry_run")

    def test_changed_mode_fallback_detection_and_json_stdout_compat(self) -> None:
        missing_ref = "nonexistent-ref-xyz"
        proc = self._run_cli("--changed", "--base", missing_ref, "--json")

        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["schema_version"], ci_local.RECEIPT_SCHEMA_VERSION)
        self.assertEqual(data["requested_base_ref"], missing_ref)
        self.assertNotEqual(data["base_ref"], missing_ref)
        self.assertTrue(data["base_ref_fallback"])
        self.assertEqual(data["status"], "pass")

    def test_dry_run_json_stdout_compat(self) -> None:
        proc = self._run_cli("--dry-run", "--base", "HEAD", "--json")

        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["schema_version"], ci_local.RECEIPT_SCHEMA_VERSION)
        self.assertEqual(data["requested_base_ref"], "HEAD")
        self.assertEqual(data["base_ref"], "HEAD")
        self.assertFalse(data["base_ref_fallback"])
        self.assertEqual(data["status"], "dry_run")
        self.assertIn("steps", data)


if __name__ == "__main__":
    unittest.main()
