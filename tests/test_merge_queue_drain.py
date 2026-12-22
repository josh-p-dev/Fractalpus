"""Unit tests for scripts/merge_queue_drain.py."""

from __future__ import annotations

import importlib.util
import io
import json
import pathlib
import subprocess
import sys
import unittest
from unittest import mock

_SCRIPT_PATH = (
    pathlib.Path(__file__).resolve().parent.parent / "scripts" / "merge_queue_drain.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location("merge_queue_drain", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _proc(stdout: str = "", stderr: str = "", returncode: int = 0):
    return subprocess.CompletedProcess(
        args=["gh"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _pr_view_payload(
    number: int = 101,
    *,
    state: str = "OPEN",
    is_draft: bool = False,
    mergeable: str = "MERGEABLE",
    merge_state_status: str = "CLEAN",
    head_ref_oid: str | None = "abcdef0123456789",
    merge_commit: dict | None = None,
    checks: list[dict] | None = None,
) -> str:
    payload: dict = {
        "number": number,
        "state": state,
        "isDraft": is_draft,
        "mergeable": mergeable,
        "mergeStateStatus": merge_state_status,
        "mergeCommit": merge_commit,
        "statusCheckRollup": checks if checks is not None else [],
    }
    if head_ref_oid is not None:
        payload["headRefOid"] = head_ref_oid
    return json.dumps(payload)


class TestParsePrList(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_module()

    def test_comma_separated(self):
        self.assertEqual(self.mod.parse_pr_list(["101,102"]), [101, 102])

    def test_space_separated(self):
        self.assertEqual(self.mod.parse_pr_list(["101", "102"]), [101, 102])

    def test_duplicates_removed_preserving_order(self):
        self.assertEqual(
            self.mod.parse_pr_list(["101, 102", "101,103", "102"]), [101, 102, 103]
        )


class TestDrainPrs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_module()

    def test_merged_live_squash(self):
        calls: list[list[str]] = []

        def runner(cmd, **_kwargs):
            calls.append(list(cmd))
            if "view" in cmd:
                if len([c for c in calls if "view" in c]) == 1:
                    return _proc(
                        _pr_view_payload(
                            101,
                            checks=[
                                {
                                    "name": "ci/test",
                                    "status": "COMPLETED",
                                    "conclusion": "SUCCESS",
                                }
                            ],
                        )
                    )
                return _proc(
                    json.dumps(
                        {
                            "state": "MERGED",
                            "mergeCommit": {"oid": "deadbeef12345678"},
                        }
                    )
                )
            if "merge" in cmd:
                return _proc("Merged PR #101\n")
            raise AssertionError(f"Unexpected command: {cmd}")

        result = self.mod.drain_prs([101], runner=runner)
        self.assertEqual(result["counts"]["MERGED"], 1)
        item = result["prs"][0]
        self.assertEqual(item["category"], "MERGED")
        self.assertEqual(item["action"], "merged")
        self.assertEqual(item["merge_sha"], "deadbeef12345678")
        merge_calls = [c for c in calls if "merge" in c]
        self.assertEqual(len(merge_calls), 1)
        self.assertIn("101", merge_calls[0])
        self.assertIn("--squash", merge_calls[0])
        self.assertIn("--match-head-commit", merge_calls[0])
        self.assertIn("abcdef0123456789", merge_calls[0])

    def test_already_merged(self):
        calls: list[list[str]] = []

        def runner(cmd, **_kwargs):
            calls.append(list(cmd))
            return _proc(
                _pr_view_payload(
                    102,
                    state="MERGED",
                    merge_commit={"oid": "cafebabe87654321"},
                )
            )

        result = self.mod.drain_prs([102], runner=runner)
        self.assertEqual(result["counts"]["MERGED"], 1)
        item = result["prs"][0]
        self.assertEqual(item["category"], "MERGED")
        self.assertEqual(item["action"], "already_merged")
        self.assertEqual(item["merge_sha"], "cafebabe87654321")
        self.assertEqual([c for c in calls if "merge" in c], [])

    def test_in_progress_without_auto_merge(self):
        calls: list[list[str]] = []

        def runner(cmd, **_kwargs):
            calls.append(list(cmd))
            return _proc(
                _pr_view_payload(
                    103,
                    checks=[
                        {
                            "name": "ci/build",
                            "status": "IN_PROGRESS",
                            "conclusion": None,
                        }
                    ],
                )
            )

        result = self.mod.drain_prs([103], auto_merge=False, runner=runner)
        self.assertEqual(result["counts"]["IN_PROGRESS"], 1)
        item = result["prs"][0]
        self.assertEqual(item["category"], "IN_PROGRESS")
        self.assertEqual([c for c in calls if "merge" in c], [])

    def test_in_progress_with_auto_merge(self):
        calls: list[list[str]] = []

        def runner(cmd, **_kwargs):
            calls.append(list(cmd))
            if "view" in cmd:
                return _proc(
                    _pr_view_payload(
                        104,
                        checks=[
                            {
                                "name": "ci/build",
                                "status": "IN_PROGRESS",
                                "conclusion": None,
                            }
                        ],
                    )
                )
            if "merge" in cmd:
                return _proc("Auto-merge enabled\n")
            raise AssertionError(f"Unexpected command: {cmd}")

        result = self.mod.drain_prs([104], auto_merge=True, runner=runner)
        self.assertEqual(result["counts"]["IN_PROGRESS"], 1)
        item = result["prs"][0]
        self.assertEqual(item["category"], "IN_PROGRESS")
        self.assertTrue(item["auto_merge_enabled"])
        merge_calls = [c for c in calls if "merge" in c]
        self.assertEqual(len(merge_calls), 1)
        self.assertIn("104", merge_calls[0])
        self.assertIn("--auto", merge_calls[0])
        self.assertIn("--squash", merge_calls[0])
        self.assertIn("--match-head-commit", merge_calls[0])
        self.assertIn("abcdef0123456789", merge_calls[0])

    def test_failed_never_merges_even_with_auto_merge(self):
        calls: list[list[str]] = []

        def runner(cmd, **_kwargs):
            calls.append(list(cmd))
            return _proc(
                _pr_view_payload(
                    105,
                    checks=[
                        {
                            "name": "ci/lint",
                            "status": "COMPLETED",
                            "conclusion": "FAILURE",
                        },
                        {
                            "name": "ci/test",
                            "status": "COMPLETED",
                            "conclusion": "SUCCESS",
                        },
                    ],
                )
            )

        result = self.mod.drain_prs([105], auto_merge=True, runner=runner)
        self.assertEqual(result["counts"]["FAILED"], 1)
        item = result["prs"][0]
        self.assertEqual(item["category"], "FAILED")
        self.assertIn("ci/lint", item["failing_checks"])
        self.assertEqual([c for c in calls if "merge" in c], [])

    def test_blocked_variants(self):
        cases = [
            ("draft", _pr_view_payload(201, is_draft=True)),
            ("closed", _pr_view_payload(202, state="CLOSED")),
            ("conflicting", _pr_view_payload(203, mergeable="CONFLICTING")),
            ("dirty", _pr_view_payload(204, merge_state_status="DIRTY")),
            ("blocked_state", _pr_view_payload(205, merge_state_status="BLOCKED")),
        ]
        for label, payload in cases:
            with self.subTest(label=label):
                calls: list[list[str]] = []

                def runner(cmd, _payload=payload, **_kwargs):
                    calls.append(list(cmd))
                    return _proc(_payload)

                pr_num = json.loads(payload)["number"]
                result = self.mod.drain_prs([pr_num], runner=runner)
                self.assertEqual(result["counts"]["BLOCKED"], 1)
                self.assertEqual(result["prs"][0]["category"], "BLOCKED")
                self.assertEqual([c for c in calls if "merge" in c], [])

    def test_blocked_on_merge_error(self):
        def runner(cmd, **_kwargs):
            if "view" in cmd:
                return _proc(
                    _pr_view_payload(
                        206,
                        checks=[
                            {
                                "name": "ci/test",
                                "status": "COMPLETED",
                                "conclusion": "SUCCESS",
                            }
                        ],
                    )
                )
            if "merge" in cmd:
                return _proc(stderr="merge failed: branch protection", returncode=1)
            raise AssertionError(f"Unexpected command: {cmd}")

        result = self.mod.drain_prs([206], runner=runner)
        self.assertEqual(result["counts"]["BLOCKED"], 1)
        self.assertEqual(result["prs"][0]["category"], "BLOCKED")

    def test_dry_run_does_not_merge(self):
        calls: list[list[str]] = []

        def runner(cmd, **_kwargs):
            calls.append(list(cmd))
            return _proc(
                _pr_view_payload(
                    301,
                    checks=[
                        {
                            "name": "ci/test",
                            "status": "COMPLETED",
                            "conclusion": "SUCCESS",
                        }
                    ],
                )
            )

        result = self.mod.drain_prs([301], dry_run=True, runner=runner)
        self.assertEqual(result["counts"]["MERGED"], 1)
        item = result["prs"][0]
        self.assertEqual(item["action"], "dry_run_merge")
        self.assertTrue(item["dry_run"])
        self.assertEqual([c for c in calls if "merge" in c], [])

    def test_missing_head_ref_oid_is_blocked(self):
        calls: list[list[str]] = []

        def runner(cmd, **_kwargs):
            calls.append(list(cmd))
            return _proc(
                _pr_view_payload(
                    302,
                    head_ref_oid=None,
                    checks=[
                        {
                            "name": "ci/test",
                            "status": "COMPLETED",
                            "conclusion": "SUCCESS",
                        }
                    ],
                )
            )

        result = self.mod.drain_prs([302], runner=runner)
        self.assertEqual(result["counts"]["BLOCKED"], 1)
        self.assertEqual(result["prs"][0]["category"], "BLOCKED")
        self.assertEqual([c for c in calls if "merge" in c], [])

    def test_follow_up_view_open_is_in_progress(self):
        calls: list[list[str]] = []

        def runner(cmd, **_kwargs):
            calls.append(list(cmd))
            if "view" in cmd:
                if len([c for c in calls if "view" in c]) == 1:
                    return _proc(
                        _pr_view_payload(
                            303,
                            checks=[
                                {
                                    "name": "ci/test",
                                    "status": "COMPLETED",
                                    "conclusion": "SUCCESS",
                                }
                            ],
                        )
                    )
                return _proc(json.dumps({"state": "OPEN", "mergeCommit": None}))
            if "merge" in cmd:
                return _proc("Queued for merge\n")
            raise AssertionError(f"Unexpected command: {cmd}")

        result = self.mod.drain_prs([303], runner=runner)
        self.assertEqual(result["counts"]["IN_PROGRESS"], 1)
        self.assertEqual(result["counts"]["MERGED"], 0)
        self.assertEqual(result["prs"][0]["category"], "IN_PROGRESS")


class TestMainCli(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_module()

    def test_main_exit_0_when_clean(self):
        payload = _pr_view_payload(
            401,
            state="MERGED",
            merge_commit={"oid": "1111222233334444"},
        )
        stdout = io.StringIO()
        with (
            mock.patch.object(
                self.mod.subprocess, "run", return_value=_proc(payload)
            ),
            mock.patch.object(sys, "stdout", stdout),
        ):
            code = self.mod.main(["--prs", "401"])
        self.assertEqual(code, 0)
        data = json.loads(stdout.getvalue())
        self.assertEqual(data["counts"]["MERGED"], 1)
        self.assertEqual(data["prs"][0]["category"], "MERGED")

    def test_main_exit_1_when_failed_or_blocked(self):
        payload = _pr_view_payload(402, is_draft=True)
        stdout = io.StringIO()
        with (
            mock.patch.object(
                self.mod.subprocess, "run", return_value=_proc(payload)
            ),
            mock.patch.object(sys, "stdout", stdout),
        ):
            code = self.mod.main(["--prs", "402"])
        self.assertEqual(code, 1)
        data = json.loads(stdout.getvalue())
        self.assertEqual(data["counts"]["BLOCKED"], 1)
        self.assertEqual(data["prs"][0]["category"], "BLOCKED")


if __name__ == "__main__":
    unittest.main()
