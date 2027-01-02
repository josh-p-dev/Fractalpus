"""Extended self-test checks (Sections 7-9) and entrypoint for Fractalpus gh_board."""

from __future__ import annotations

import contextlib
import datetime as _dt
import io
import json
import re
import warnings
from collections.abc import Callable
from typing import Any

from .audit_and_pr import _fetch_audit_data, cmd_pr_closes, format_pr_closes_lines
from .cli import _build_parser
from .drift_analysis import analyze_board_drift
from .drift_helpers import (
    CAPABILITY_MATURITY_STAGES,
    _collect_issue_relations,
    parse_maturity_stage,
    render_board_audit_markdown,
)
from .graphql_fetch import fetch_issue_subissues, fetch_paginated_issues
from .lifecycle import validate_mega_epic_close
from .relations_and_leases import format_relation_entry
from .self_test_core import _patch_run_gh, _run_self_test_core
from .subissues import _enrich_native_parent_links
from .utf8_bom_done_guard import _run_utf8_bom_done_guard_self_test


def _run_self_test_extended() -> None:
    """Run extended gh_board self-test Sections 7-9."""
    parser = _build_parser()
    ref_now = _dt.datetime(2026, 12, 19, 12, 0, 0, tzinfo=_dt.timezone.utc)

    # Self-test Section 7: maturity ladder, 3 new mega_epic_* checks, mega-epic close guard, 3-call compat.
    assert CAPABILITY_MATURITY_STAGES == (
        "PROPOSED",
        "IMPLEMENTED",
        "UNIT_VERIFIED",
        "INTEGRATION_VERIFIED",
        "LIVE_VERIFIED",
        "ADOPTED",
        "MEASURED_BENEFIT",
    )
    assert parse_maturity_stage("Maturity: implemented") == "IMPLEMENTED"
    assert parse_maturity_stage("<!-- fractalpus:maturity stage=live_verified -->") == "LIVE_VERIFIED"
    assert parse_maturity_stage("Maturity: bogus") is None
    assert parse_maturity_stage("") is None

    sec7_issues = [
        {
            "number": 300,
            "title": "Starved Dormant Missing-Sections Mega",
            "state": "OPEN",
            "labels": [{"name": "type:mega-epic"}, {"name": "level:L0"}],
            "body": "Maturity: UNIT_VERIFIED\nJust notes, no sections.",
            "updatedAt": "2026-12-10T00:00:00Z",
            "subIssues": [{"number": 301, "state": "OPEN"}],
        },
        {
            "number": 301,
            "title": "Idle Child Epic",
            "state": "OPEN",
            "labels": [{"name": "type:epic"}, {"name": "level:L1"}, {"name": "status:ready"}],
            "body": "<!-- fractalpus:maturity stage=IMPLEMENTED -->",
            "updatedAt": "2026-12-10T00:00:00Z",
            "parent": {"number": 300},
        },
        {
            "number": 302,
            "title": "Healthy Mega",
            "state": "OPEN",
            "labels": [{"name": "type:mega-epic"}, {"name": "level:L0"}],
            "body": "## Strategic Objective\nWin.\n## Success Criteria\nAdopted.\nMaturity: ADOPTED",
            "updatedAt": "2026-12-10T00:00:00Z",
            "subIssues": [{"number": 303, "state": "OPEN"}],
        },
        {
            "number": 303,
            "title": "Active Child Epic",
            "state": "OPEN",
            "labels": [{"name": "type:epic"}, {"name": "level:L1"}, {"name": "status:in-progress"}],
            "body": "",
            "updatedAt": "2026-12-19T11:00:00Z",
            "parent": {"number": 302},
        },
        {
            "number": 304,
            "title": "Missing UpdatedAt Mega",
            "state": "OPEN",
            "labels": [{"name": "type:mega-epic"}, {"name": "level:L0"}],
            "body": "## North Star\nGrow.\n## Adoption\nMetrics.\nMaturity: IMPLEMENTED",
            "subIssues": [{"number": 305, "state": "OPEN"}],
        },
        {
            "number": 305,
            "title": "No-Timestamp Child",
            "state": "OPEN",
            "labels": [{"name": "type:epic"}, {"name": "level:L1"}, {"name": "status:ready"}],
            "body": "",
            "parent": {"number": 304},
        },
    ]
    sec7_report = analyze_board_drift(sec7_issues, stale_hours=24, now=ref_now, repo="acme/demo")
    sec7_findings = {(f["kind"], f["issue_number"]) for f in sec7_report["findings"]}
    assert ("mega_epic_starvation", 300) in sec7_findings, sec7_findings
    assert ("mega_epic_dormant_capability", 300) in sec7_findings, sec7_findings
    assert ("mega_epic_dormant_capability", 301) in sec7_findings, sec7_findings
    assert ("mega_epic_missing_sections", 300) in sec7_findings, sec7_findings
    assert ("mega_epic_starvation", 302) not in sec7_findings, sec7_findings
    assert ("mega_epic_missing_sections", 302) not in sec7_findings, sec7_findings
    assert ("mega_epic_dormant_capability", 302) not in sec7_findings, sec7_findings
    assert ("mega_epic_starvation", 304) not in sec7_findings, sec7_findings
    assert ("mega_epic_dormant_capability", 304) not in sec7_findings, sec7_findings
    assert ("mega_epic_missing_sections", 304) not in sec7_findings, sec7_findings

    assert validate_mega_epic_close(["type:epic"], "Closed by PR #10") == (True, "not_mega_epic")
    assert validate_mega_epic_close([{"name": "type:mega-epic"}], "Closed by PR #10")[0] is False
    assert validate_mega_epic_close(["type:mega-epic"], "Closed by PR #10", approve_mega_epic_close=True) == (True, "human_approved")
    assert validate_mega_epic_close(["type:mega-epic"], "Verified ADOPTED in prod")[0] is True
    assert validate_mega_epic_close(["type:mega-epic"], "MEASURED_BENEFIT confirmed")[0] is True
    assert validate_mega_epic_close(["type:mega-epic"], "Strategic outcome met")[0] is True
    assert validate_mega_epic_close(["type:mega-epic"], "North Star achieved")[0] is True
    assert validate_mega_epic_close(["type:mega-epic"], "human-approved rollout")[0] is True
    assert validate_mega_epic_close(["type:mega-epic"], "PR #42 merged, but not adopted. No measured benefit.")[0] is False
    assert validate_mega_epic_close(["type:mega-epic"], "still unadopted")[0] is False
    assert validate_mega_epic_close(["type:mega-epic"], "PR #42 merged — ADOPTED and measured_benefit verified.")[0] is True

    # Self-test Section 8: Astra P1 fixes (comment relations, blocks/depends_on direction, epic parent enrichment, pagination truncation).
    assert _collect_issue_relations({"comments": [{"body": format_relation_entry("depends_on", 11)}]}) == [{"kind": "depends_on", "target": 11}]
    assert _collect_issue_relations({"comments": {"nodes": [{"body": format_relation_entry("blocks", 12)}]}}) == [{"kind": "blocks", "target": 12}]
    assert _collect_issue_relations({"comments": [format_relation_entry("relates_to", 13)]}) == [{"kind": "relates_to", "target": 13}]

    no_cyc_report = analyze_board_drift(
        [
            {"number": 10, "title": "Blocker", "state": "OPEN", "labels": [{"name": "type:epic"}, {"name": "level:L1"}], "comments": [{"body": format_relation_entry("blocks", 20)}]},
            {"number": 20, "title": "Waiter", "state": "OPEN", "labels": [{"name": "type:epic"}, {"name": "level:L1"}], "comments": {"nodes": [{"body": format_relation_entry("depends_on", 10)}]}},
        ],
        now=ref_now,
        repo="acme/demo",
    )
    assert not any(f["kind"] == "mega_epic_relation_cycle" for f in no_cyc_report["findings"]), no_cyc_report["findings"]

    real_cyc_report = analyze_board_drift(
        [
            {"number": 10, "title": "A", "state": "OPEN", "labels": [{"name": "type:epic"}, {"name": "level:L1"}], "comments": [format_relation_entry("blocks", 20), format_relation_entry("depends_on", 20)]},
            {"number": 20, "title": "B", "state": "OPEN", "labels": [{"name": "type:epic"}, {"name": "level:L1"}], "body": ""},
        ],
        now=ref_now,
        repo="acme/demo",
    )
    real_cyc_findings = [f for f in real_cyc_report["findings"] if f["kind"] == "mega_epic_relation_cycle"]
    assert len(real_cyc_findings) == 1 and real_cyc_findings[0]["severity"] == "P0", real_cyc_findings

    queried_nums: list[int] = []

    def _mock_parent_runner(args: list[str], stdin_text: str | None = None) -> str:
        payload = json.loads(stdin_text or "{}")
        q = str(payload.get("query") or "")
        if "parent" in q:
            for m in re.finditer(r"issue\(number:\s*(\d+)\)", q):
                queried_nums.append(int(m.group(1)))
        return json.dumps({"data": {"repository": {"i_401": {"parent": {"number": 400}}}}})

    enriched_epics = _enrich_native_parent_links(
        "acme/demo",
        [
            {"number": 400, "title": "Mega", "state": "OPEN", "labels": [{"name": "type:mega-epic"}, {"name": "level:L0"}]},
            {"number": 401, "title": "Child Epic", "state": "OPEN", "labels": [{"name": "type:epic"}, {"name": "level:L1"}]},
        ],
        runner=_mock_parent_runner,
    )
    assert queried_nums == [401], queried_nums
    assert enriched_epics[1].get("parent") == {"number": 400}, enriched_epics[1]

    def _mock_trunc_gql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        return {
            "data": {
                "repository": {
                    "issues": {
                        "pageInfo": {"hasNextPage": True, "endCursor": "cur-1"},
                        "nodes": [
                            {
                                "number": 500, "title": "Paged", "body": "", "state": "OPEN",
                                "labels": {"nodes": [{"name": "type:epic"}]},
                                "comments": {"nodes": [None, {"body": format_relation_entry("depends_on", 501)}]},
                            }
                        ],
                    }
                }
            }
        }

    captured_err = io.StringIO()
    with warnings.catch_warnings(record=True) as caught_w, contextlib.redirect_stderr(captured_err):
        warnings.simplefilter("always")
        meta = fetch_paginated_issues("acme/demo", max_pages=1, return_meta=True, gql=_mock_trunc_gql)
    assert isinstance(meta, dict) and meta["truncated"] is True and meta["pages_fetched"] == 1 and meta["end_cursor"] == "cur-1"
    assert meta["issues"][0]["comments"] == [{"body": format_relation_entry("depends_on", 501)}]
    assert any(issubclass(w.category, RuntimeWarning) and "max_pages" in str(w.message) for w in caught_w)
    captured_err_text = captured_err.getvalue()
    assert "WARNING:" in captured_err_text and "max_pages=1" in captured_err_text, captured_err_text

    fetch_calls: list[list[str]] = []

    def _mock_small_board(args: list[str], stdin_text: str | None = None) -> str:
        fetch_calls.append(args)
        if args[:2] == ["issue", "list"]:
            return json.dumps([{"number": 1, "title": "Small", "state": "OPEN", "labels": [{"name": "type:epic"}], "body": ""}])
        if args[:2] == ["api", "graphql"]:
            return json.dumps({
                "data": {
                    "repository": {
                        "issues": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [{"number": 1, "title": "Small", "state": "OPEN", "labels": {"nodes": [{"name": "type:epic"}]}, "body": "", "comments": {"nodes": []}}],
                        }
                    }
                }
            })
        return json.dumps([])

    with _patch_run_gh(_mock_small_board):
        got_issues, got_open_prs, got_merged_prs = _fetch_audit_data("acme/demo", use_cursor_pagination=False)
        assert len(fetch_calls) == 3, fetch_calls
        assert len(got_issues) == 1 and got_open_prs == [] and got_merged_prs == []

    clean_report = analyze_board_drift(
        [{"number": 90, "title": "Wave Epic", "state": "OPEN", "labels": [{"name": "type:epic"}, {"name": "level:L1"}], "body": "`scripts/gh_board.py`: Before: epic open -> After: children tracked."}],
        now=ref_now,
        repo="acme/demo",
        strict=True,
    )
    assert clean_report["strict_failed"] is False and clean_report["summary"]["total_findings"] == 0
    assert "No board drift detected." in render_board_audit_markdown(clean_report)
    p1_only = analyze_board_drift(
        [{"number": 4, "title": "Orphan", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": "`scripts/gh_board.py`: Before: unlinked -> After: linked."}],
        now=ref_now,
        repo="acme/demo",
        strict=True,
    )
    assert p1_only["strict_failed"] is False and p1_only["summary"]["by_severity"]["P1"] == 1

    # Self-test Section 9: pr-closes parser, fetch_issue_subissues, format_pr_closes_lines.
    pc_default = parser.parse_args(["pr-closes", "--issue", "100"])
    assert pc_default.func is cmd_pr_closes and pc_default.issue == 100
    assert pc_default.format == "text" and pc_default.json is False
    assert pc_default.keyword == "Closes" and pc_default.include_closed is False and pc_default.recursive is True
    pc_opts = parser.parse_args([
        "pr-closes", "-R", "acme/demo", "--issue", "100",
        "--json", "--keyword", "Fixes", "--include-closed", "--no-recursive",
    ])
    assert pc_opts.repo == "acme/demo" and pc_opts.json is True and pc_opts.keyword == "Fixes"
    assert pc_opts.include_closed is True and pc_opts.recursive is False

    def _mock_pr_closes_gql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        num = (variables or {}).get("number")
        after = (variables or {}).get("after")
        if num == 100:
            if after is None:
                return {"data": {"repository": {"issue": {
                    "number": 100, "state": "OPEN", "title": "Root Epic",
                    "subIssues": {
                        "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
                        "nodes": [
                            {"number": 101, "state": "OPEN", "title": "Child A"},
                            {"number": 102, "state": "CLOSED", "title": "Child B"},
                        ],
                    },
                }}}}
            return {"data": {"repository": {"issue": {
                "number": 100, "state": "OPEN", "title": "Root Epic",
                "subIssues": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [
                        {"number": 103, "state": "open", "title": "Child C"},
                    ],
                },
            }}}}
        if num == 101:
            return {"data": {"repository": {"issue": {
                "number": 101, "state": "OPEN", "title": "Child A",
                "subIssues": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [
                        {"number": 103, "state": "OPEN", "title": "Diamond Child C"},
                        {"number": 104, "state": "OPEN", "title": "Grandchild D"},
                        {"number": 100, "state": "OPEN", "title": "Cycle to Root"},
                    ],
                },
            }}}}
        if num == 102:
            raise AssertionError("Should not recurse into CLOSED sub-issue #102")
        if num == 103:
            return {"data": {"repository": {"issue": None}}}
        if num == 104:
            return {"data": {"repository": {"issue": {
                "number": 104, "state": "OPEN", "title": "Grandchild D",
                "subIssues": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
            }}}}
        raise AssertionError(f"Unexpected issue number: {num}")

    tree_rec = fetch_issue_subissues("acme/demo", 100, recursive=True, gql=_mock_pr_closes_gql)
    assert tree_rec["repo"] == "acme/demo" and tree_rec["number"] == 100
    assert tree_rec["state"] == "OPEN" and tree_rec["title"] == "Root Epic"
    assert [s["number"] for s in tree_rec["sub_issues"]] == [101, 102, 103, 104], tree_rec
    tree_flat = fetch_issue_subissues("acme/demo", 100, recursive=False, gql=_mock_pr_closes_gql)
    assert [s["number"] for s in tree_flat["sub_issues"]] == [101, 102, 103], tree_flat
    try:
        fetch_issue_subissues("acme/demo", 999, gql=lambda q, v=None: {"data": {"repository": {"issue": None}}})
        raise AssertionError("Expected RuntimeError for missing root issue")
    except RuntimeError as exc:
        assert "#999" in str(exc) and "acme/demo" in str(exc)
    for bad_num in (0, -3, True):
        try:
            fetch_issue_subissues("acme/demo", bad_num, gql=_mock_pr_closes_gql)  # type: ignore[arg-type]
            raise AssertionError(f"Expected ValueError for bad issue_number {bad_num!r}")
        except ValueError:
            pass

    fmt_text = format_pr_closes_lines(
        100,
        [{"number": 104, "state": "OPEN"}, {"number": 102, "state": "closed"}, {"number": 101}, {"number": 100, "state": "OPEN"}, {"number": 104, "state": "OPEN"}, "bad", {"number": 0}],  # type: ignore[list-item]
        repo="acme/demo",
    )
    assert fmt_text["issues"] == [100, 101, 104]
    assert fmt_text["open_sub_issues"] == [101, 104]
    assert fmt_text["closed_sub_issues_skipped"] == [102]
    assert fmt_text["rendered"] == "Closes #100, Closes #101, Closes #104"
    fmt_md = format_pr_closes_lines(100, tree_rec["sub_issues"], include_closed=True, keyword="resolves", fmt="markdown", repo="acme/demo")
    assert fmt_md["keyword"] == "Resolves" and fmt_md["closed_sub_issues_skipped"] == []
    assert fmt_md["rendered"] == "Resolves #100\nResolves #101\nResolves #102\nResolves #103\nResolves #104"
    fmt_json = format_pr_closes_lines(100, tree_rec["sub_issues"], keyword="FIXES", fmt="json", repo="acme/demo")
    parsed_json = json.loads(fmt_json["rendered"])
    assert parsed_json["issues"] == [100, 101, 103, 104]
    assert parsed_json["closed_sub_issues_skipped"] == [102]
    assert parsed_json["lines"] == ["Fixes #100", "Fixes #101", "Fixes #103", "Fixes #104"]


def _execute_self_test_section(name: str, fn: Callable[[], Any]) -> None:
    """Execute one self-test section and fail closed on non-callable or non-None return."""
    if not callable(fn):
        raise TypeError(f"Self-test section {name!r} must be callable")
    result = fn()
    if result is not None:
        raise RuntimeError(f"Self-test section {name!r} returned unexpected non-None result: {result!r}")


def _run_self_test() -> int:
    """Run all gh_board self-test suites and print the canonical PASS receipt."""
    _execute_self_test_section("core", _run_self_test_core)
    _execute_self_test_section("extended", _run_self_test_extended)
    _execute_self_test_section("utf8_bom_done_guard", _run_utf8_bom_done_guard_self_test)
    print(
        "PASS: portable gh_board self-test verified (Jira label taxonomy including level:L3, "
        "bootstrap-labels alias, comment, atomic status transitions including blocked, close cleanup, "
        "native addSubIssue mutation, peer-swarm anti-hogging gate, apply-plan label pre-flight, "
        "offline board drift audit, pr-closes, utf8_bom_done_guard)."
    )
    return 0
