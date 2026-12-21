"""Stdlib-only unit tests for --json receipt and baseline-ref auto-detection in ci_local."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from fractalpus import ci_local, elegance_gate, incremental_ci


class TestResolveBaseRef(unittest.TestCase):
    def test_prefers_requested_ref_when_present(self) -> None:
        with mock.patch.object(ci_local, "_git_ref_exists", side_effect=lambda _r, ref: ref == "custom/base"):
            resolved = ci_local.resolve_base_ref(Path("."), "custom/base")
        self.assertEqual(resolved, "custom/base")

    def test_auto_detects_origin_main_when_unset(self) -> None:
        with mock.patch.object(ci_local, "_git_ref_exists", side_effect=lambda _r, ref: ref == "origin/main"):
            resolved = ci_local.resolve_base_ref(Path("."), None)
        self.assertEqual(resolved, "origin/main")

    def test_falls_back_to_main_when_origin_main_missing(self) -> None:
        with mock.patch.object(ci_local, "_git_ref_exists", side_effect=lambda _r, ref: ref == "main"):
            resolved = ci_local.resolve_base_ref(Path("."), "origin/main")
        self.assertEqual(resolved, "main")

    def test_falls_back_to_head_when_branches_missing(self) -> None:
        with mock.patch.object(ci_local, "_git_ref_exists", side_effect=lambda _r, ref: ref == "HEAD"):
            resolved = ci_local.resolve_base_ref(Path("."), "")
        self.assertEqual(resolved, "HEAD")

    def test_returns_default_candidate_when_no_refs_exist(self) -> None:
        with mock.patch.object(ci_local, "_git_ref_exists", return_value=False):
            self.assertEqual(ci_local.resolve_base_ref(Path("."), None), "origin/main")
            self.assertEqual(ci_local.resolve_base_ref(Path("."), "feature/base"), "feature/base")


class TestJsonReceipt(unittest.TestCase):
    def test_dry_run_json_receipt_schema(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        buf = io.StringIO()
        with (
            mock.patch.object(ci_local, "resolve_base_ref", return_value="main"),
            mock.patch.object(ci_local, "collect_changed_files", return_value=["fractalpus/ci_local.py"]),
            mock.patch.object(
                ci_local,
                "select_tests_with_pcp_rule",
                return_value={"pytest_targets": ["tests/test_ci_local_json_receipt.py"], "reason": "unit"},
            ),
            redirect_stdout(buf),
        ):
            rc = ci_local.main(["--repo", str(repo_root), "--dry-run", "--json"])

        self.assertEqual(rc, 0)
        receipt = json.loads(buf.getvalue())
        self.assertEqual(receipt["base_ref"], "main")
        self.assertEqual(receipt["changed_files"], ["fractalpus/ci_local.py"])
        self.assertEqual(receipt["pytest_targets"], ["tests/test_ci_local_json_receipt.py"])
        self.assertEqual(receipt["status"], "dry_run")
        self.assertTrue(receipt["passed"])
        self.assertTrue(receipt["dry_run"])
        self.assertIsInstance(receipt["steps"], list)
        self.assertGreaterEqual(len(receipt["steps"]), 1)

    def test_changed_json_receipt_includes_status_elegance_and_tests(self) -> None:
        buf = io.StringIO()
        fake_audit = {"ok": True, "elegance_score": 95, "p1_count": 0, "p2_count": 1, "files": ["a.py"]}
        fake_baseline = {"source": "main", "kind": "git_ref", "elegance_score": 90}
        fake_rt = {"total": 1, "passed": 1, "failed": 0, "timed_out": 0, "ok": True, "results": []}
        with (
            mock.patch.object(ci_local, "resolve_base_ref", return_value="main"),
            mock.patch.object(incremental_ci, "discover_changed_files", return_value=["a.py"]),
            mock.patch.object(
                incremental_ci,
                "select_affected_tests",
                return_value={
                    "changed_files": ["a.py"],
                    "selected_tests": ["tests/test_a.py"],
                    "fallback_full_suite": False,
                    "rationale": "unit",
                },
            ),
            mock.patch.object(elegance_gate, "audit_changed_elegance", return_value=fake_audit),
            mock.patch.object(ci_local, "load_elegance_baseline", return_value=fake_baseline),
            mock.patch.object(ci_local, "run_changed_unit_tests", return_value=fake_rt),
            redirect_stdout(buf),
        ):
            rc = ci_local.main(
                ["--repo", ".", "--changed", "--elegance", "--baseline", "main", "--run-tests", "--json"]
            )

        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["base_ref"], "main")
        self.assertEqual(payload["status"], "pass")
        self.assertEqual(payload["changed_files"], ["a.py"])
        self.assertEqual(payload["elegance"]["delta"], 5)
        self.assertEqual(payload["elegance"]["delta_str"], "+5")
        self.assertEqual(payload["run_tests"]["passed"], 1)


if __name__ == "__main__":
    unittest.main()
