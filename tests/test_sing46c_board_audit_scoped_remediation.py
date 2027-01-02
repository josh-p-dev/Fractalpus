"""Behavioral and adversarial tests for SING-46C (#10093): scoped board audit & remediation_cmd."""
from __future__ import annotations

import argparse
import json
import os
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.board_cells import audit_and_pr
from fractalpus.commands import board_cmd

_RICH_BODY = (
    "## Context\n"
    "Update `fractalpus/board_cells/audit_and_pr.py` (`cmd_audit`) to support scoped audit "
    "filtering and deterministic `remediation_cmd` hints.\n\n"
    "## Before -> After\n"
    "- Before: `fractalpus board audit --strict` fails on unrelated legacy open issues.\n"
    "- After: `fractalpus board audit --epic 10090 --strict` checks only scoped issues and exits `0` when clean.\n\n"
    "## Acceptance Criteria\n"
    "- Real behavioral verification passes (`pytest -q -n 0 tests/test_sing46c_board_audit_scoped_remediation.py`).\n"
    "- Zero regressions across related board audit commands.\n"
)


def _make_args(**overrides: Any) -> argparse.Namespace:
    defaults: dict[str, Any] = {
        "repo": "owner/repo",
        "ops_dir": "",
        "stale_hours": 24,
        "json": False,
        "summary": False,
        "strict": False,
        "semantic": False,
        "check_disjoint": False,
        "epic": None,
        "issue": None,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _make_issue(
    number: int,
    *,
    title: str | None = None,
    body: str = _RICH_BODY,
    labels: list[str] | None = None,
    state: str = "OPEN",
    updated_at: str = "2027-01-01T00:00:00Z",
    **extra: Any,
) -> dict[str, Any]:
    issue: dict[str, Any] = {
        "number": number,
        "title": title or f"Issue #{number}",
        "body": body,
        "labels": [{"name": lb} for lb in (labels or [])],
        "state": state,
        "createdAt": updated_at,
        "updatedAt": updated_at,
    }
    issue.update(extra)
    return issue


class TestScopedBoardAudit:
    def test_epic_scope_ignores_unrelated_legacy_p0_and_exits_zero(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        clean_epic = _make_issue(
            10090,
            title="Epic SING-46",
            labels=["type:epic", "level:L1"],
            subIssues={"nodes": [{"number": 10093, "state": "OPEN"}]},
        )
        clean_sub = _make_issue(
            10093,
            title="Scoped board audit",
            labels=["level:L2", "status:in-review"],
            body=f"{_RICH_BODY}\nPart of #10090\n",
        )
        # Unrelated legacy issue with P0 merged_pr_unclosed_issue + P0 status_conflict.
        legacy_p0 = _make_issue(
            42,
            title="Legacy broken ticket",
            body="thin",
            labels=["status:ready", "status:in-progress"],
        )
        merged_prs = [
            {
                "number": 999,
                "title": "Fix legacy #42",
                "body": "Closes #42",
                "closingIssuesReferences": [{"number": 42}],
            }
        ]

        with (
            patch.object(
                audit_and_pr,
                "_fetch_audit_data",
                return_value=([clean_epic, clean_sub, legacy_p0], [], merged_prs),
            ),
            patch.object(audit_and_pr, "emit_board_decision_receipt"),
        ):
            rc = audit_and_pr.cmd_audit(_make_args(epic=10090, json=True, strict=True))

        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["strict_failed"] is False
        assert payload["findings"] == []
        assert payload["summary"]["open_issues_checked"] == 2
        assert payload["scope"] == {
            "epic": [10090],
            "issue": [],
            "issue_numbers": [10090, 10093],
        }

    def test_epic_scope_still_fails_strict_on_p0_inside_scoped_sub_issue(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        epic = _make_issue(
            200,
            title="Epic 200",
            labels=["type:epic", "level:L1"],
        )
        broken_sub = _make_issue(
            201,
            title="Broken sub-issue",
            labels=["level:L2", "status:ready", "status:in-progress"],
            parent_issue={"number": 200},
        )
        unrelated = _make_issue(
            300,
            title="Unrelated issue",
            labels=[],
            body="thin",
        )

        with (
            patch.object(
                audit_and_pr,
                "_fetch_audit_data",
                return_value=([epic, broken_sub, unrelated], [], []),
            ),
            patch.object(audit_and_pr, "emit_board_decision_receipt"),
        ):
            rc = audit_and_pr.cmd_audit(_make_args(epic=200, json=True, strict=True))

        assert rc == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["strict_failed"] is True
        finding_issues = {f["issue_number"] for f in payload["findings"]}
        assert finding_issues == {201}
        assert 300 not in finding_issues

    def test_issue_scope_excludes_parent_and_siblings(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        epic = _make_issue(500, labels=["type:epic", "level:L1"])
        target = _make_issue(
            501,
            title="Target missing level",
            labels=[],
            parent_issue=500,
        )
        sibling = _make_issue(
            502,
            title="Sibling broken",
            labels=["status:ready", "status:in-progress"],
            parent_issue=500,
        )

        with (
            patch.object(
                audit_and_pr,
                "_fetch_audit_data",
                return_value=([epic, target, sibling], [], []),
            ),
            patch.object(audit_and_pr, "emit_board_decision_receipt"),
        ):
            rc = audit_and_pr.cmd_audit(_make_args(issue=501, json=True, strict=True))

        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["scope"]["issue_numbers"] == [501]
        assert {f["issue_number"] for f in payload["findings"]} == {501}
        kinds = {f["kind"] for f in payload["findings"]}
        assert "missing_level_label" in kinds

    def test_transitive_epic_expansion_terminates_on_cycles(self) -> None:
        issues = [
            _make_issue(10, labels=["type:mega-epic"], subIssues={"nodes": [{"number": 11}]}),
            _make_issue(11, labels=["type:epic"], parent_issue=10, subIssues={"nodes": [{"number": 12}]}),
            _make_issue(12, labels=["level:L2"], parent_issue=11, subIssues={"nodes": [{"number": 10}]}),
            _make_issue(99, labels=["level:L2"]),
        ]
        filtered, allowed = audit_and_pr.filter_issues_by_scope(issues, epic_nums=[10])
        assert allowed == {10, 11, 12}
        assert [it["number"] for it in filtered] == [10, 11, 12]

    def test_summary_mode_includes_scope_json_and_text(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        clean = _make_issue(700, labels=["level:L2"], parent_issue=699)
        dirty = _make_issue(701, body="thin", labels=[])
        with (
            patch.object(
                audit_and_pr,
                "_fetch_audit_data",
                return_value=([clean, dirty], [], []),
            ),
            patch.object(audit_and_pr, "emit_board_decision_receipt"),
        ):
            rc_json = audit_and_pr.cmd_audit(_make_args(issue=700, summary=True, json=True))
            out_json = json.loads(capsys.readouterr().out)
            rc_txt = audit_and_pr.cmd_audit(_make_args(issue=700, summary=True, json=False))
            out_txt = capsys.readouterr().out

        assert rc_json == 0
        assert out_json["total"] == 0
        assert out_json["scope"]["issue_numbers"] == [700]
        assert rc_txt == 0
        assert "scope=700" in out_txt
        assert "total=0" in out_txt

    @pytest.mark.parametrize("bad_value", [0, -1, True, "abc", "10,0"])
    def test_invalid_scope_values_rejected(self, bad_value: Any) -> None:
        with pytest.raises((TypeError, ValueError)):
            audit_and_pr._parse_issue_scope(bad_value, flag_name="--epic")


class TestRemediationCmdHints:
    def test_core_findings_emit_remediation_cmd_in_json_and_text(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        orphan = _make_issue(101, title="Orphan L2", labels=["level:L2"])
        no_level_hollow = _make_issue(102, title="Hollow no level", body="tiny", labels=[])
        merged_open = _make_issue(
            103,
            title="Unclosed after merge",
            labels=["level:L2", "status:ready", "status:in-progress"],
        )
        merged_prs = [
            {
                "number": 555,
                "title": "Merge #103",
                "body": "Closes #103",
                "closingIssuesReferences": [{"number": 103}],
            }
        ]

        with (
            patch.object(
                audit_and_pr,
                "_fetch_audit_data",
                return_value=([orphan, no_level_hollow, merged_open], [], merged_prs),
            ),
            patch.object(audit_and_pr, "emit_board_decision_receipt"),
        ):
            rc_json = audit_and_pr.cmd_audit(_make_args(json=True))
            report = json.loads(capsys.readouterr().out)
            rc_text = audit_and_pr.cmd_audit(_make_args(json=False))
            markdown = capsys.readouterr().out

        assert rc_json == 0
        assert rc_text == 0
        by_kind = {f["kind"]: f for f in report["findings"]}
        assert "orphan_sub_issue" in by_kind
        assert "missing_level_label" in by_kind
        assert "issue_hollow_spec" in by_kind
        assert "merged_pr_unclosed_issue" in by_kind
        assert "status_conflict" in by_kind

        for finding in report["findings"]:
            cmd = finding.get("remediation_cmd", "")
            assert isinstance(cmd, str) and cmd.strip()
            assert cmd.startswith(("fractalpus ", "gh "))
            assert cmd in markdown

        assert by_kind["orphan_sub_issue"]["remediation_cmd"].startswith("fractalpus board link")
        assert by_kind["missing_level_label"]["remediation_cmd"].startswith("gh issue edit 102")
        assert by_kind["issue_hollow_spec"]["remediation_cmd"].startswith("fractalpus board enrich")
        assert by_kind["merged_pr_unclosed_issue"]["remediation_cmd"].startswith("gh issue close 103")
        assert by_kind["status_conflict"]["remediation_cmd"].startswith("fractalpus board transition")
        assert "remediation_cmd:" in markdown

    def test_prose_remediation_converted_to_executable_cmd(self) -> None:
        dormant = {
            "kind": "mega_epic_dormant_capability",
            "issue_number": 88,
            "remediation": "Update adoption plan or advance Maturity stage on #88.",
        }
        cycle = {
            "kind": "mega_epic_relation_cycle",
            "issue_number": 91,
            "remediation": "Remove cyclic relation marker/link on #91 (#91 -> #92 -> #91).",
        }
        assert audit_and_pr.build_remediation_cmd(dormant, repo="owner/repo").startswith("gh issue edit 88")
        assert audit_and_pr.build_remediation_cmd(cycle, repo="owner/repo").startswith("gh issue view 91")


class TestBoardCmdScopeForwarding:
    def test_dispatch_board_extracts_scope_flags_and_restores_env(self) -> None:
        seen_env: dict[str, str | None] = {}
        seen_args: list[str] = []

        class _FakeCli:
            @staticmethod
            def _dispatch_script_main(
                script_name: str,
                forwarded: list[str],
                *,
                prog_label: str,
                pass_argv: bool,
            ) -> int:
                assert script_name == "gh_board"
                assert pass_argv is True
                seen_args.extend(forwarded)
                seen_env["epic"] = os.environ.get(board_cmd._AUDIT_EPIC_ENV)
                seen_env["issue"] = os.environ.get(board_cmd._AUDIT_ISSUE_ENV)
                return 0

        with (
            patch.object(board_cmd, "detect_github_board_readiness", return_value={"ok": True}),
            patch.object(board_cmd, "get_cli_module", return_value=_FakeCli()),
            patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop(board_cmd._AUDIT_EPIC_ENV, None)
            os.environ.pop(board_cmd._AUDIT_ISSUE_ENV, None)
            rc = board_cmd._dispatch_board(
                ["audit", "--epic", "10090", "--issue=10093", "--json", "--strict"]
            )
            assert rc == 0
            assert seen_args == ["audit", "--json", "--strict"]
            assert seen_env == {"epic": "10090", "issue": "10093"}
            assert board_cmd._AUDIT_EPIC_ENV not in os.environ
            assert board_cmd._AUDIT_ISSUE_ENV not in os.environ

    def test_dispatch_board_missing_scope_value_returns_2(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with patch.object(board_cmd, "detect_github_board_readiness", return_value={"ok": True}):
            rc = board_cmd._dispatch_board(["audit", "--epic"])
        assert rc == 2
        assert "--epic requires a positive integer argument" in capsys.readouterr().err
