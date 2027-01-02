"""Core self-test checks (Sections 1-6) for Fractalpus gh_board."""

from __future__ import annotations

import contextlib
import datetime as _dt
import json
from collections.abc import Callable, Iterator
from typing import Any

from . import _common, audit_and_pr
from ._common import STANDARD_LABELS, get_facade_module, graphql
from .audit_and_pr import cmd_audit
from .cli import _build_parser, cmd_close
from .drift_analysis import analyze_board_drift
from .drift_helpers import (
    ALL_FINDING_KINDS,
    FINDING_KINDS,
    MEGA_EPIC_FINDING_KINDS,
    QUALITY_FINDING_KINDS,
    extract_closing_issue_refs,
    render_board_audit_markdown,
)
from .graphql_fetch import fetch_paginated_issues
from .lifecycle import (
    cmd_bootstrap,
    cmd_comment,
    compute_close_label_removals,
    compute_status_label_delta,
    is_container_issue,
    validate_close_evidence,
)
from .relations_and_leases import (
    cmd_relate,
    evaluate_peer_swarm_lanes,
    format_relation_entry,
    parse_issue_relations,
    relate_issues,
)
from .subissues import build_add_subissue_mutation, link_subissue
from .wave_plan import cmd_apply_plan, collect_plan_labels, ensure_plan_labels


@contextlib.contextmanager
def _patch_run_gh(fn: Callable[..., str]) -> Iterator[None]:
    """Patch run_gh on both _common and the facade module (if bound)."""
    if not callable(fn):
        raise TypeError("run_gh patch target must be callable")
    facade = get_facade_module()
    orig_common = _common.run_gh
    has_audit_attr = hasattr(audit_and_pr, "run_gh")
    orig_audit = audit_and_pr.run_gh if has_audit_attr else None
    has_facade_attr = facade is not None and hasattr(facade, "run_gh")
    orig_facade = facade.run_gh if has_facade_attr else None
    _common.run_gh = fn  # type: ignore[assignment]
    if has_audit_attr:
        audit_and_pr.run_gh = fn
    if has_facade_attr and facade is not None:
        facade.run_gh = fn
    try:
        yield
    finally:
        _common.run_gh = orig_common  # type: ignore[assignment]
        if has_audit_attr:
            audit_and_pr.run_gh = orig_audit
        if has_facade_attr and facade is not None:
            facade.run_gh = orig_facade


def _run_self_test_core() -> None:
    """Run core gh_board self-test Sections 1-6."""
    assert len(STANDARD_LABELS) >= 20
    std_by_name = {name: (color, desc) for name, color, desc in STANDARD_LABELS}
    assert "type:mega-epic" in std_by_name, "Missing type:mega-epic in STANDARD_LABELS"
    assert std_by_name["type:mega-epic"][0] == "3B0086" and std_by_name["type:mega-epic"][1].strip()
    assert "level:L3" in std_by_name, "Missing level:L3 in STANDARD_LABELS"
    assert std_by_name["level:L3"][0] == "0E8A16" and std_by_name["level:L3"][1].strip()
    add_lb, rem_lbs = compute_status_label_delta(["type:bug", "status:ready", "status:blocked-decision"], "in-progress")
    assert add_lb == "status:in-progress" and sorted(rem_lbs) == ["status:blocked-decision", "status:ready"]
    blk_lb, blk_rem = compute_status_label_delta(["status:in-progress"], "blocked")
    assert blk_lb == "status:blocked" and blk_rem == ["status:in-progress"]
    try:
        compute_status_label_delta([], "bogus-state")
        raise AssertionError("Expected ValueError on invalid status")
    except ValueError:
        pass
    mut = build_add_subissue_mutation("I_parent123", "I_child456")
    assert "addSubIssue" in mut["query"] and mut["variables"]["parentId"] == "I_parent123"
    assert "replaceParent: false" in mut["query"]
    mut_rep = build_add_subissue_mutation("I_parent123", "I_child456", replace_parent=True)
    assert "replaceParent: true" in mut_rep["query"]

    # Self-test parent-conflict handling: same parent is idempotent; mismatched parent raises.
    def _mock_gql_parent(existing_parent: int | None, *, raise_err: bool = False):
        def _fn(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
            if "addSubIssue" in query:
                if raise_err:
                    raise RuntimeError("GraphQL error: Sub issue already has a parent")
                return {"errors": [{"message": "Sub issue already has a parent"}]}
            if "node(id: $childId)" in query:
                assert variables == {"parentId": "I_parent10", "childId": "I_child456"}
                parent_val = {"number": existing_parent} if existing_parent is not None else None
                return {"data": {"childNode": {"parent": parent_val}}}
            raise AssertionError(f"Unexpected GraphQL query: {query}")
        return _fn

    same_res = link_subissue(
        "I_parent10", "I_child456", epic_number=10, child_number=20,
        gql=_mock_gql_parent(10, raise_err=True),
    )
    assert same_res == {"linked": True, "already_linked": True}, same_res
    same_dict_res = link_subissue(
        "I_parent10", "I_child456", epic_number=10, child_number=20,
        gql=_mock_gql_parent(10, raise_err=False),
    )
    assert same_dict_res == {"linked": True, "already_linked": True}, same_dict_res
    try:
        link_subissue(
            "I_parent10", "I_child456", epic_number=10, child_number=20,
            gql=_mock_gql_parent(99, raise_err=True),
        )
        raise AssertionError("Expected RuntimeError on mismatched existing parent")
    except RuntimeError as exc:
        msg = str(exc)
        assert "#20" in msg and "#99" in msg and "#10" in msg and "--replace-parent" in msg, msg
    unverified_res = link_subissue(
        "I_parent10", "I_child456", epic_number=10, child_number=20,
        gql=_mock_gql_parent(None, raise_err=False),
    )
    assert unverified_res == {"linked": True, "already_linked": True}, unverified_res

    # graphql() itself must NOT blindly swallow "already has a parent" errors.
    with _patch_run_gh(
        lambda args, stdin_text=None: json.dumps({"errors": [{"message": "Sub issue already has a parent"}]})
    ):
        try:
            graphql("mutation { other { id } }")
            raise AssertionError("Expected graphql() to raise on 'already has a parent' error")
        except RuntimeError as exc:
            assert "already has a parent" in str(exc).lower()

    assert is_container_issue(["type:epic"]) is True
    assert is_container_issue(["  TYPE:MEGA-EPIC "]) is True
    assert is_container_issue([{"name": "type:mega-epic"}, {"name": None}, None, 42]) is True
    assert is_container_issue(["type:feature", {"name": "status:ready"}]) is False
    assert is_container_issue([]) is False
    assert compute_close_label_removals(["feature", "status:in-review", "level:L2"]) == ["status:in-review"]
    assert compute_close_label_removals(["feature", "status:in-review", "level:L3"]) == ["status:in-review"]
    sample_issues = [
        {"number": 11, "title": "API Pagination", "labels": [{"name": "owner:partner-swarm"}, {"name": "feature"}]},
        {"number": 99, "title": "Typo cleanup", "labels": [{"name": "owner:partner-swarm"}, {"name": "type:hygiene"}, {"name": "feature"}]},
    ]
    rep = evaluate_peer_swarm_lanes(sample_issues, [{"name": "Partner Swarm", "owner_label": "owner:partner-swarm", "min_ready_feature_tickets": 2}])
    assert rep[0]["feature_count"] == 1 and rep[0]["healthy"] is False, rep
    sample_issues.append({"number": 42, "title": "Webhook Retries", "labels": [{"name": "owner:partner-swarm"}, {"name": "type:feature"}]})
    rep2 = evaluate_peer_swarm_lanes(sample_issues, [{"name": "Partner Swarm", "owner_label": "owner:partner-swarm", "min_ready_feature_tickets": 2}])
    assert rep2[0]["feature_count"] == 2 and rep2[0]["healthy"] is True, rep2
    parser = _build_parser()
    assert parser.parse_args(["bootstrap-labels"]).func is cmd_bootstrap
    cm_args = parser.parse_args(["comment", "--issue", "12", "--body", "receipt"])
    assert cm_args.func is cmd_comment and cm_args.issue == 12 and cm_args.body == "receipt"
    ap_args = parser.parse_args(["apply-plan", "--file", "plan.json", "--no-auto-create-labels"])
    assert ap_args.func is cmd_apply_plan and ap_args.no_auto_create_labels is True
    sample_plan = {
        "epics": [
            {
                "key": "ep1",
                "title": "Epic",
                "labels": ["type:epic", "priority:P1"],
                "status": "in-progress",
                "sub_issues": [{"key": "s1", "title": "Sub", "labels": ["type:research"], "status": "ready"}],
            }
        ],
        "standalone_issues": [{"key": "i1", "title": "One", "labels": ["type:bug,level:L2,level:L3"]}],
    }
    req_lbs = collect_plan_labels(sample_plan)
    assert req_lbs == ["level:L2", "level:L3", "priority:P1", "status:in-progress", "status:ready", "type:bug", "type:epic", "type:research"], req_lbs
    created_calls: list[list[str]] = []

    def _mock_preflight(args: list[str], stdin_text: str | None = None) -> str:
        if args[:2] == ["label", "list"] or (args[:2] == ["api", "--paginate"] and args[-1].endswith("/labels")):
            return json.dumps([{"name": "type:epic"}, {"name": "status:ready"}])
        if args[:2] == ["label", "create"]:
            created_calls.append(args)
            return ""
        raise AssertionError(f"Unexpected call: {args}")

    pf = ensure_plan_labels("acme/demo", req_lbs, auto_create=True, runner=_mock_preflight)
    assert pf["existing_count"] == 2 and "type:research" in pf["created"] and "type:epic" not in pf["created"]
    assert any("--color" in c and "5319E7" in c for c in created_calls if c[2] == "type:research")
    try:
        ensure_plan_labels("acme/demo", req_lbs, auto_create=False, runner=_mock_preflight)
        raise AssertionError("Expected ValueError on missing labels with auto_create=False")
    except ValueError as exc:
        assert "type:research" in str(exc)

    # Self-test offline board drift audit (all 5 classes + Markdown/JSON + strict gate).
    au_args = parser.parse_args(["audit", "--repo", "acme/demo", "--stale-hours", "12", "--json", "--strict"])
    assert au_args.func is cmd_audit and au_args.stale_hours == 12 and au_args.json is True and au_args.strict is True
    assert extract_closing_issue_refs("Closes #10, fixes #11, and RESOLVES: acme/demo#12. See #99.") == {10, 11, 12}
    assert extract_closing_issue_refs("Part of Epic #102; unfixes #7; not fixing #8") == set()
    ref_now = _dt.datetime(2026, 12, 19, 12, 0, 0, tzinfo=_dt.timezone.utc)
    drift_issues = [
        {"number": 1, "title": "Merged unclosed", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": "Epic #90\n\n`scripts/gh_board.py`: Before: open -> After: closed."},
        {"number": 2, "title": "Conflict", "state": "OPEN", "labels": [{"name": "status:ready"}, {"name": "status:in-progress"}, {"name": "level:L2"}], "body": "Epic #90\n\n`scripts/gh_board.py`: Before: dual status -> After: single status.", "updatedAt": "2026-12-19T11:00:00Z"},
        {"number": 3, "title": "Stale retired", "state": "OPEN", "labels": [{"name": "status:in-progress"}, {"name": "level:L2"}], "body": "Epic #90\n\n`scripts/gh_board.py`: Before: in-progress -> After: ready.", "updatedAt": "2026-12-19T11:00:00Z"},
        {"number": 4, "title": "Orphan L2", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": "No parent link\n\n`scripts/gh_board.py`: Before: unlinked -> After: linked."},
        {"number": 5, "title": "Missing level", "state": "OPEN", "labels": [{"name": "type:bug"}], "body": "`scripts/gh_board.py`: Before: missing level -> After: level:L2."},
        {"number": 90, "title": "Wave Epic", "state": "OPEN", "labels": [{"name": "type:epic"}, {"name": "level:L1"}], "body": "`scripts/gh_board.py`: Before: epic open -> After: children tracked."},
    ]
    drift_report = analyze_board_drift(
        drift_issues,
        open_prs=[],
        merged_prs=[{"number": 50, "title": "fix: ship #1", "body": "Closes #1"}],
        shift_cards=[{"ticket_issue": 2, "status": "active", "is_terminal": False}, {"ticket_issue": 3, "status": "retired", "is_terminal": True}],
        ops_dir_provided=True,
        stale_hours=24,
        now=ref_now,
        repo="acme/demo",
        strict=True,
    )
    found_kinds = {f["kind"] for f in drift_report["findings"]}
    expected_base_kinds = {
        "merged_pr_unclosed_issue",
        "status_conflict",
        "stale_in_progress",
        "orphan_sub_issue",
        "missing_level_label",
    }
    assert found_kinds == expected_base_kinds, found_kinds
    assert FINDING_KINDS == (
        "merged_pr_unclosed_issue",
        "status_conflict",
        "stale_in_progress",
        "orphan_sub_issue",
        "missing_level_label",
    ), FINDING_KINDS
    assert MEGA_EPIC_FINDING_KINDS and all(k.startswith("mega_epic_") for k in MEGA_EPIC_FINDING_KINDS), MEGA_EPIC_FINDING_KINDS
    assert ALL_FINDING_KINDS == FINDING_KINDS + MEGA_EPIC_FINDING_KINDS
    assert (set(ALL_FINDING_KINDS) | set(QUALITY_FINDING_KINDS)).issubset(drift_report["summary"]["by_kind"])
    assert drift_report["summary"]["by_severity"] == {"P0": 3, "P1": 1, "P2": 1}, drift_report["summary"]
    assert drift_report["strict_failed"] is True
    md = render_board_audit_markdown(drift_report)
    assert "## P0 (3)" in md and "gh issue close 1" in md and "fractalpus board transition" in md

    # Dedicated check: issue_hollow_spec still fires on ungrounded stub issues.
    hollow_report = analyze_board_drift(
        [{"number": 7, "title": "Hollow stub", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": "TBD"}],
        now=ref_now,
        repo="acme/demo",
    )
    hollow_findings = [f for f in hollow_report["findings"] if f["kind"] == "issue_hollow_spec"]
    assert len(hollow_findings) == 1, hollow_report["findings"]
    assert hollow_findings[0]["severity"] == "P1" and hollow_findings[0]["issue_number"] == 7
    assert "fractalpus board enrich" in hollow_findings[0]["remediation"]

    # Self-test Section 3: GraphQL cursor pagination for issues & subIssues.
    def _mock_gql_pages(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        after = (variables or {}).get("after")
        if "subIssues(first:" in query and "issue(number: $number)" in query:
            if after is None:
                return {"data": {"repository": {"issue": {"subIssues": {
                    "pageInfo": {"hasNextPage": True, "endCursor": "sc1"},
                    "nodes": [{"number": 101, "state": "CLOSED"}],
                }}}}}
            return {"data": {"repository": {"issue": {"subIssues": {
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [{"number": 102, "state": "CLOSED"}],
            }}}}}
        if after is None:
            return {"data": {"repository": {"issues": {
                "pageInfo": {"hasNextPage": True, "endCursor": "ic1"},
                "nodes": [{
                    "number": 100, "title": "Mega", "body": "", "state": "OPEN",
                    "url": "https://github.com/acme/demo/issues/100",
                    "createdAt": "2026-12-01T00:00:00Z", "updatedAt": "2026-12-02T00:00:00Z",
                    "labels": {"nodes": [{"name": "type:mega-epic"}, {"name": "level:L0"}]},
                    "parent": None,
                    "subIssues": {"pageInfo": {"hasNextPage": True, "endCursor": "sc0"}, "nodes": [{"number": 101, "state": "CLOSED"}]},
                }],
            }}}}
        return {"data": {"repository": {"issues": {
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [{
                "number": 103, "title": "Child", "body": "", "state": "OPEN",
                "url": "https://github.com/acme/demo/issues/103",
                "createdAt": "2026-12-01T00:00:00Z", "updatedAt": "2026-12-02T00:00:00Z",
                "labels": {"nodes": [{"name": "type:epic"}, {"name": "level:L1"}]},
                "parent": {"number": 100},
                "subIssues": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
            }],
        }}}}

    paged_issues = fetch_paginated_issues("acme/demo", page_size=1, gql=_mock_gql_pages)
    assert [it["number"] for it in paged_issues] == [100, 103], paged_issues
    assert paged_issues[0]["subIssues"] == [{"number": 101, "state": "CLOSED"}, {"number": 102, "state": "CLOSED"}]
    assert paged_issues[1]["parent"] == {"number": 100}

    # Self-test Section 4: relate_issues & parser/formatter.
    rel_args = parser.parse_args(["relate", "--repo", "acme/demo", "--from", "10", "--to", "20", "--kind", "portfolio_child", "--link"])
    assert rel_args.func is cmd_relate and rel_args.from_issue == 10 and rel_args.to_issue == 20 and rel_args.link is True
    formatted_rel = format_relation_entry("depends_on", 42, note="blocker")
    assert "<!-- fractalpus:relation kind=depends_on target=#42 -->" in formatted_rel
    parsed_rels = parse_issue_relations(formatted_rel + "\n" + formatted_rel)
    assert parsed_rels == [{"kind": "depends_on", "target": 42}], parsed_rels
    rel_calls: list[list[str]] = []

    def _mock_rel_runner(args: list[str], stdin_text: str | None = None) -> str:
        rel_calls.append(args)
        if args[:2] == ["issue", "view"]:
            num = int(args[2])
            return json.dumps({"id": f"I_{num}", "number": num, "title": f"T{num}", "labels": [], "url": ""})
        return ""

    rel_res = relate_issues(
        "acme/demo", 10, 20, "portfolio_child", link_native=True,
        runner=_mock_rel_runner,
        gql=lambda q, v=None: {"data": {"addSubIssue": {"issue": {"number": 10}, "subIssue": {"number": 20}}}},
    )
    assert rel_res == {"repo": "acme/demo", "from": 10, "to": 20, "kind": "portfolio_child", "related": True, "native_linked": True}

    # Self-test Section 5: all 5 mega_epic_* audit checks.
    mega_issues = [
        {"number": 200, "title": "Orphan Mega", "state": "OPEN", "labels": [{"name": "type:mega-epic"}, {"name": "type:epic"}, {"name": "level:L2"}]},
        {"number": 201, "title": "Unlinked Epic", "state": "OPEN", "labels": [{"name": "type:epic"}, {"name": "level:L1"}]},
        {
            "number": 202, "title": "Closed-Children Mega", "state": "OPEN",
            "labels": [{"name": "type:mega-epic"}, {"name": "level:L0"}],
            "subIssues": [{"number": 203, "state": "CLOSED"}],
        },
        {
            "number": 204, "title": "Cycle A", "state": "OPEN",
            "labels": [{"name": "type:epic"}, {"name": "level:L1"}],
            "body": format_relation_entry("depends_on", 205),
            "parent": {"number": 206},
        },
        {
            "number": 205, "title": "Cycle B", "state": "OPEN",
            "labels": [{"name": "type:epic"}, {"name": "level:L1"}],
            "body": format_relation_entry("depends_on", 204),
            "parent": {"number": 206},
        },
        {
            "number": 206, "title": "In-Review Mega with Open Children", "state": "OPEN",
            "labels": [{"name": "type:mega-epic"}, {"name": "level:L0"}, {"name": "status:in-review"}],
        },
    ]
    mega_report = analyze_board_drift(mega_issues, now=ref_now, repo="acme/demo", strict=True)
    mega_kinds = {f["kind"] for f in mega_report["findings"]}
    expected_mega_kinds = {
        "mega_epic_orphan",
        "mega_epic_unlinked_epic",
        "mega_epic_label_mismatch",
        "mega_epic_relation_cycle",
        "mega_epic_close_readiness",
    }
    assert expected_mega_kinds.issubset(mega_kinds), mega_kinds
    cyc_findings = [f for f in mega_report["findings"] if f["kind"] == "mega_epic_relation_cycle"]
    assert len(cyc_findings) == 1 and cyc_findings[0]["severity"] == "P0" and cyc_findings[0]["issue_number"] == 204
    assert "#204 -> #205 -> #204" in cyc_findings[0]["reason"]
    assert mega_report["strict_failed"] is True

    # Self-test Section 6: validate_close_evidence & --allow-no-evidence.
    cl_args = parser.parse_args(["close", "--issue", "12", "--comment", "dup", "--allow-no-evidence", "--approve-mega-epic-close"])
    assert cl_args.func is cmd_close and cl_args.allow_no_evidence is True and cl_args.approve_mega_epic_close is True
    assert validate_close_evidence("Closed by https://github.com/acme/demo/pull/42")[0] is True
    assert validate_close_evidence("Closed by PR #42")[0] is True
    assert validate_close_evidence("Shipped in commit abc1234")[0] is True
    assert validate_close_evidence("Verified with pytest")[0] is True
    assert validate_close_evidence("Done!")[0] is False
    assert validate_close_evidence("Duplicate close", allow_no_evidence=True) == (True, "bypassed")
