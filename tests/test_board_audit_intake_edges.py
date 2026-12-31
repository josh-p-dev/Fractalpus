"""Behavioral edge-case tests for board_cells audit_and_pr and intake_guard."""

from __future__ import annotations

import argparse
import json
from typing import Any

import pytest

from fractalpus.board_cells import audit_and_pr, intake_guard


class TestAuditAndPrValidation:
    def test_format_pr_closes_lines_happy_path_and_formats(self) -> None:
        subs = [
            {"number": 12, "state": "OPEN"},
            {"number": 11, "state": "CLOSED"},
            {"number": 12, "state": "OPEN"},
            {"number": 10, "state": "OPEN"},
        ]
        res = audit_and_pr.format_pr_closes_lines(
            10, subs, include_closed=False, keyword="Fixes", fmt="text", repo="org/repo"
        )
        assert res["issues"] == [10, 12]
        assert res["closed_sub_issues_skipped"] == [11]
        assert res["rendered"] == "Fixes #10, Fixes #12"

        res_inc = audit_and_pr.format_pr_closes_lines(
            10, subs, include_closed=True, keyword="Resolves", fmt="json", repo="org/repo"
        )
        parsed = json.loads(res_inc["rendered"])
        assert parsed["issues"] == [10, 11, 12]
        assert parsed["closed_sub_issues_skipped"] == []

    @pytest.mark.parametrize("bad_repo", [None, 123, ["org/repo"]])
    def test_format_pr_closes_lines_rejects_non_str_repo(self, bad_repo: Any) -> None:
        with pytest.raises((TypeError, ValueError), match="repo"):
            audit_and_pr.format_pr_closes_lines(1, [], repo=bad_repo)

    @pytest.mark.parametrize("bad_subs", ["12", b"12", {"number": 2}, 42])
    def test_format_pr_closes_lines_rejects_bad_sub_issues_container(
        self, bad_subs: Any
    ) -> None:
        with pytest.raises(ValueError, match="sub_issues"):
            audit_and_pr.format_pr_closes_lines(1, bad_subs)

    def test_format_pr_closes_lines_skips_malformed_sub_issue_entries(self) -> None:
        subs: list[Any] = [
            "not-a-dict",
            123,
            {},
            {"number": None},
            {"number": True},
            {"number": 0},
            {"number": -5},
            {"number": "abc"},
            {"number": 22, "state": "OPEN"},
        ]
        res = audit_and_pr.format_pr_closes_lines(1, subs, repo="org/repo")
        assert res["issues"] == [1, 22]

    @pytest.mark.parametrize("bad_limit", [0, -1, True, False, "10", 1.5])
    def test_fetch_audit_data_rejects_invalid_merged_limit(self, bad_limit: Any) -> None:
        with pytest.raises(ValueError, match="merged_limit"):
            audit_and_pr._fetch_audit_data("org/repo", merged_limit=bad_limit)

    @pytest.mark.parametrize(
        "bad_payload",
        [
            "{not-json",
            '{"number": 1}',
            '["not-a-dict"]',
            "[1, 2]",
        ],
    )
    def test_fetch_audit_data_rejects_malformed_gh_json(
        self, monkeypatch: pytest.MonkeyPatch, bad_payload: str
    ) -> None:
        monkeypatch.setattr(audit_and_pr, "_facade_attr", lambda name, default: default)
        monkeypatch.setattr(audit_and_pr, "run_gh", lambda _args: bad_payload)
        with pytest.raises((TypeError, ValueError)):
            audit_and_pr._fetch_audit_data("org/repo")

    def test_fetch_audit_data_happy_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        responses = [
            json.dumps([{"number": 1, "title": "Issue 1"}]),
            json.dumps([{"number": 2, "title": "PR 2"}]),
            json.dumps([{"number": 3, "title": "PR 3"}]),
        ]
        call_idx = {"i": 0}

        def _fake_gh(_args: list[str]) -> str:
            idx = call_idx["i"]
            call_idx["i"] += 1
            return responses[idx]

        monkeypatch.setattr(audit_and_pr, "_facade_attr", lambda name, default: default)
        monkeypatch.setattr(audit_and_pr, "run_gh", _fake_gh)
        monkeypatch.setattr(
            "fractalpus.board_cells.subissues._enrich_native_parent_links",
            lambda _repo, items: items,
        )
        issues, open_prs, merged_prs = audit_and_pr._fetch_audit_data("org/repo")
        assert [i["number"] for i in issues] == [1]
        assert [p["number"] for p in open_prs] == [2]
        assert [p["number"] for p in merged_prs] == [3]

    @pytest.mark.parametrize("bad_hours", [-1, float("nan"), float("inf"), True, "5"])
    def test_cmd_audit_rejects_invalid_stale_hours(self, bad_hours: Any) -> None:
        args = argparse.Namespace(
            repo="org/repo",
            stale_hours=bad_hours,
            ops_dir="",
            strict=False,
            summary=False,
            json=False,
        )
        with pytest.raises(ValueError, match="stale-hours"):
            audit_and_pr.cmd_audit(args)


class TestIntakeGuardValidation:
    @pytest.mark.parametrize("bad_action", ["", "   ", None, 123])
    def test_guard_outgoing_payload_rejects_invalid_action(self, bad_action: Any) -> None:
        with pytest.raises(ValueError, match="action"):
            intake_guard.guard_outgoing_payload(title="ok", body="ok", action=bad_action)

    def test_guard_outgoing_payload_blocks_secret_without_leaking(self) -> None:
        fake_tok = "ghp_" + "A1B2C3D4E5F6G7H8"
        with pytest.raises(intake_guard.IntakeGuardError) as exc_info:
            intake_guard.guard_outgoing_payload(
                title="Test", body=f"token={fake_tok}", action="comment"
            )
        assert fake_tok not in str(exc_info.value)
        assert "github_ghp" in exc_info.value.violations

    def test_fallback_dedup_candidates_skips_malformed_and_matches(self) -> None:
        existing: list[Any] = [
            "not-a-mapping",
            {"number": True, "title": "Bool id"},
            {"number": 0, "title": "Zero id"},
            {"number": -3, "title": "Neg id"},
            {"number": 1.5, "title": "Float id"},
            {"number": "abc", "title": "Alpha id"},
            {"number": 42, "title": "Fix board audit validation"},
        ]
        cands = intake_guard._fallback_dedup_candidates(
            "Fix board audit validation", "body", existing
        )
        assert len(cands) == 1
        assert cands[0]["number"] == 42
        assert cands[0]["exact_title_match"] is True

    @pytest.mark.parametrize("bad_limit", [0, -5, True, "10", 2.5])
    def test_fetch_open_issues_for_dedup_rejects_invalid_limit(self, bad_limit: Any) -> None:
        with pytest.raises(ValueError, match="limit"):
            intake_guard.fetch_open_issues_for_dedup(
                "org/repo", run_gh_fn=lambda _args: "[]", limit=bad_limit
            )

    def test_fetch_open_issues_for_dedup_filters_malformed_entries(self) -> None:
        payload = json.dumps(
            [
                "str-item",
                {"number": True, "title": "bad bool"},
                {"number": 0, "title": "bad zero"},
                {"number": 7, "title": "good issue"},
            ]
        )
        out = intake_guard.fetch_open_issues_for_dedup(
            "org/repo", run_gh_fn=lambda _args: payload, limit=10
        )
        assert out == [{"number": 7, "title": "good issue"}]

    @pytest.mark.parametrize("bad_threshold", [-0.1, 1.1, float("nan"), float("inf"), True])
    def test_check_duplicate_before_create_rejects_bad_threshold(
        self, bad_threshold: Any
    ) -> None:
        with pytest.raises(ValueError, match="threshold"):
            intake_guard.check_duplicate_before_create(
                "title", "body", existing_issues=[], threshold=bad_threshold
            )

    @pytest.mark.parametrize("bad_top_n", [0, -1, True, "5"])
    def test_check_duplicate_before_create_rejects_bad_top_n(self, bad_top_n: Any) -> None:
        with pytest.raises(ValueError, match="top_n"):
            intake_guard.check_duplicate_before_create(
                "title", "body", existing_issues=[], top_n=bad_top_n
            )

    def test_check_duplicate_before_create_handles_malformed_and_detects_dup(
        self,
    ) -> None:
        existing: list[Any] = [
            "bad-entry",
            {"number": 99, "title": "Harden board intake guard", "url": "https://example.com/99"},
        ]
        with pytest.raises(intake_guard.DuplicateIssueError) as exc_info:
            intake_guard.check_duplicate_before_create(
                "Harden board intake guard",
                "details",
                existing_issues=existing,
            )
        assert exc_info.value.best_match is not None
        assert exc_info.value.best_match["number"] == 99

        allowed = intake_guard.check_duplicate_before_create(
            "Harden board intake guard",
            "details",
            existing_issues=existing,
            allow_duplicate=True,
        )
        assert allowed["bypassed"] is True
