"""Offline unit & regression tests for W13-1 (#301): type:mega-epic portfolio memory & audit checks."""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import gh_board  # noqa: E402

REF_NOW = dt.datetime(2026, 12, 20, 12, 0, 0, tzinfo=dt.timezone.utc)


def _get_parser():
    """Return the gh_board CLI ArgumentParser (supports build_parser or _build_parser)."""
    factory = getattr(gh_board, "build_parser", None) or gh_board._build_parser
    return factory()


def _make_issue(
    number: int,
    *,
    title: str | None = None,
    labels: list[str] | None = None,
    state: str = "OPEN",
    body: str = "",
    parent: dict[str, Any] | None = None,
    sub_issues: list[dict[str, Any]] | None = None,
    relations: list[dict[str, Any]] | None = None,
    updated_at: str = "2026-12-20T11:00:00Z",
) -> dict[str, Any]:
    issue: dict[str, Any] = {
        "number": number,
        "title": title if title is not None else f"Issue #{number}",
        "state": state,
        "body": body,
        "labels": [{"name": lb} for lb in (labels or [])],
        "updatedAt": updated_at,
        "createdAt": updated_at,
        "url": f"https://github.com/acme/demo/issues/{number}",
    }
    if parent is not None:
        issue["parent"] = parent
    if sub_issues is not None:
        issue["subIssues"] = sub_issues
    if relations is not None:
        issue["relations"] = relations
    return issue


# ---------------------------------------------------------------------------
# 1. Container & Label Constants
# ---------------------------------------------------------------------------


def test_standard_labels_includes_mega_epic():
    by_name = {name: (color, desc) for name, color, desc in gh_board.STANDARD_LABELS}
    assert "type:mega-epic" in by_name
    color, desc = by_name["type:mega-epic"]
    assert color == "3B0086"
    assert isinstance(desc, str) and desc.strip()


def test_container_issue_labels_constant():
    assert gh_board.CONTAINER_ISSUE_LABELS == frozenset({"type:epic", "type:mega-epic"})


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        (["type:epic"], True),
        (["type:mega-epic"], True),
        ([{"name": "type:epic"}], True),
        ([{"name": "type:mega-epic"}], True),
        (["  TYPE:MEGA-EPIC "], True),
        (["Type:Epic"], True),
        ([{"name": "  Type:Mega-Epic  "}], True),
        (["type:feature"], False),
        (["type:bug"], False),
        ([{"name": "type:feature"}, {"name": "status:ready"}], False),
        ([{"name": None}, None, 42], False),
        ([{"name": None}, None, 42, {"name": "type:mega-epic"}], True),
        ([], False),
        (None, False),
    ],
)
def test_is_container_issue(labels: Any, expected: bool):
    assert gh_board.is_container_issue(labels) is expected


# ---------------------------------------------------------------------------
# 2. Non-Clobbering Sub-Issue Linking (replace_parent=False)
# ---------------------------------------------------------------------------


def test_build_add_subissue_mutation_defaults_and_opt_in():
    default_mut = gh_board.build_add_subissue_mutation("I_parent", "I_child")
    assert "addSubIssue" in default_mut["query"]
    assert "replaceParent: false" in default_mut["query"]
    assert default_mut["variables"] == {"parentId": "I_parent", "childId": "I_child"}

    replace_mut = gh_board.build_add_subissue_mutation("I_parent", "I_child", replace_parent=True)
    assert "replaceParent: true" in replace_mut["query"]
    assert replace_mut["variables"] == {"parentId": "I_parent", "childId": "I_child"}


def _mock_parent_conflict_gql(existing_parent: int | None, *, raise_err: bool):
    seen_queries: list[tuple[str, dict[str, Any] | None]] = []

    def _gql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        seen_queries.append((query, variables))
        if "addSubIssue" in query:
            if raise_err:
                raise RuntimeError("GraphQL error: Sub issue already has a parent")
            return {"errors": [{"message": "Sub issue already has a parent"}]}
        if "node(id: $childId)" in query:
            parent_val = {"number": existing_parent} if existing_parent is not None else None
            return {"data": {"childNode": {"parent": parent_val}}}
        raise AssertionError(f"Unexpected GraphQL query: {query}")

    return _gql, seen_queries


@pytest.mark.parametrize("raise_err", [True, False])
def test_link_subissue_same_parent_conflict_is_idempotent(raise_err: bool):
    gql, seen = _mock_parent_conflict_gql(10, raise_err=raise_err)
    res = gh_board.link_subissue(
        "I_parent10",
        "I_child20",
        epic_number=10,
        child_number=20,
        gql=gql,
    )
    assert res == {"linked": True, "already_linked": True}
    assert "replaceParent: false" in seen[0][0]
    assert any("node(id: $childId)" in q for q, _ in seen)


@pytest.mark.parametrize("raise_err", [True, False])
def test_link_subissue_different_parent_conflict_raises(raise_err: bool):
    gql, seen = _mock_parent_conflict_gql(99, raise_err=raise_err)
    with pytest.raises(RuntimeError) as exc_info:
        gh_board.link_subissue(
            "I_parent10",
            "I_child20",
            epic_number=10,
            child_number=20,
            gql=gql,
        )
    msg = str(exc_info.value)
    assert "#99" in msg
    assert "--replace-parent" in msg
    assert "replaceParent: false" in seen[0][0]


def test_link_subissue_explicit_replace_parent_true():
    seen: list[tuple[str, dict[str, Any] | None]] = []

    def _gql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        seen.append((query, variables))
        return {"data": {"addSubIssue": {"issue": {"number": 10}, "subIssue": {"number": 20}}}}

    res = gh_board.link_subissue(
        "I_parent10",
        "I_child20",
        epic_number=10,
        child_number=20,
        replace_parent=True,
        gql=_gql,
    )
    assert res == {"linked": True, "already_linked": False}
    assert len(seen) == 1
    assert "replaceParent: true" in seen[0][0]


# ---------------------------------------------------------------------------
# 3. GraphQL Cursor Pagination
# ---------------------------------------------------------------------------


def _gql_issue_node(
    number: int,
    *,
    title: str | None = None,
    body: str = "",
    state: str = "OPEN",
    labels: list[str] | None = None,
    parent_number: int | None = None,
    sub_nodes: list[dict[str, Any]] | None = None,
    sub_has_next: bool = False,
    sub_end_cursor: str | None = None,
) -> dict[str, Any]:
    return {
        "number": number,
        "title": title if title is not None else f"Issue {number}",
        "body": body,
        "state": state,
        "url": f"https://github.com/acme/demo/issues/{number}",
        "createdAt": "2026-12-19T10:00:00Z",
        "updatedAt": "2026-12-20T10:00:00Z",
        "labels": {"nodes": [{"name": lb} for lb in (labels or [])]},
        "parent": {"number": parent_number} if parent_number is not None else None,
        "subIssues": {
            "nodes": list(sub_nodes or []),
            "pageInfo": {"hasNextPage": sub_has_next, "endCursor": sub_end_cursor},
        },
    }


def test_fetch_paginated_issues_multiple_pages_and_normalization():
    calls: list[dict[str, Any]] = []

    def _gql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        calls.append(dict(variables or {}))
        after = (variables or {}).get("after")
        if after is None:
            return {
                "data": {
                    "repository": {
                        "issues": {
                            "nodes": [
                                _gql_issue_node(
                                    1,
                                    labels=["type:mega-epic", "level:L0"],
                                    sub_nodes=[{"number": 2, "state": "OPEN"}],
                                ),
                                _gql_issue_node(
                                    2,
                                    labels=["type:epic", "level:L1"],
                                    parent_number=1,
                                    body="Epic child",
                                ),
                            ],
                            "pageInfo": {"hasNextPage": True, "endCursor": "cursor1"},
                        }
                    }
                }
            }
        if after == "cursor1":
            return {
                "data": {
                    "repository": {
                        "issues": {
                            "nodes": [_gql_issue_node(3, labels=["type:feature", "level:L2"], parent_number=2)],
                            "pageInfo": {"hasNextPage": False, "endCursor": "cursor2"},
                        }
                    }
                }
            }
        raise AssertionError(f"Unexpected cursor: {after!r}")

    issues = gh_board.fetch_paginated_issues(
        "acme/demo",
        states=("OPEN",),
        page_size=2,
        max_pages=10,
        gql=_gql,
    )
    assert [it["number"] for it in issues] == [1, 2, 3]
    assert len(calls) >= 2
    assert calls[0].get("after") is None
    assert calls[1].get("after") == "cursor1"

    first = issues[0]
    for key in ("number", "title", "body", "state", "url", "createdAt", "updatedAt", "labels", "parent", "subIssues"):
        assert key in first
    assert first["labels"] == [{"name": "type:mega-epic"}, {"name": "level:L0"}]
    assert first["parent"] is None
    assert first["subIssues"] == [{"number": 2, "state": "OPEN"}]

    second = issues[1]
    assert second["parent"] == {"number": 1}
    assert second["body"] == "Epic child"


def test_fetch_paginated_subissues_multiple_pages():
    calls: list[dict[str, Any]] = []

    def _gql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        calls.append(dict(variables or {}))
        after = (variables or {}).get("after")
        if after is None:
            return {
                "data": {
                    "repository": {
                        "issue": {
                            "subIssues": {
                                "nodes": [{"number": 11, "state": "OPEN"}, {"number": 12, "state": "CLOSED"}],
                                "pageInfo": {"hasNextPage": True, "endCursor": "sub_c1"},
                            }
                        }
                    }
                }
            }
        if after == "sub_c1":
            return {
                "data": {
                    "repository": {
                        "issue": {
                            "subIssues": {
                                "nodes": [{"number": 13, "state": "OPEN"}],
                                "pageInfo": {"hasNextPage": False, "endCursor": "sub_c2"},
                            }
                        }
                    }
                }
            }
        raise AssertionError(f"Unexpected sub-issue cursor: {after!r}")

    subs = gh_board.fetch_paginated_subissues("acme/demo", 10, page_size=2, max_pages=10, gql=_gql)
    assert subs == [
        {"number": 11, "state": "OPEN"},
        {"number": 12, "state": "CLOSED"},
        {"number": 13, "state": "OPEN"},
    ]
    assert calls[0].get("after") is None
    assert calls[1].get("after") == "sub_c1"


def test_fetch_paginated_issues_respects_max_pages():
    page_counter = {"n": 0}

    def _gql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        page_counter["n"] += 1
        n = page_counter["n"]
        return {
            "data": {
                "repository": {
                    "issues": {
                        "nodes": [_gql_issue_node(n)],
                        "pageInfo": {"hasNextPage": True, "endCursor": f"c{n}"},
                    }
                }
            }
        }

    issues = gh_board.fetch_paginated_issues("acme/demo", page_size=1, max_pages=2, gql=_gql)
    assert page_counter["n"] == 2
    assert [it["number"] for it in issues] == [1, 2]


def test_fetch_paginated_subissues_respects_max_pages():
    page_counter = {"n": 0}

    def _gql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        page_counter["n"] += 1
        n = page_counter["n"]
        return {
            "data": {
                "repository": {
                    "issue": {
                        "subIssues": {
                            "nodes": [{"number": 100 + n, "state": "OPEN"}],
                            "pageInfo": {"hasNextPage": True, "endCursor": f"sc{n}"},
                        }
                    }
                }
            }
        }

    subs = gh_board.fetch_paginated_subissues("acme/demo", 10, page_size=1, max_pages=2, gql=_gql)
    assert page_counter["n"] == 2
    assert [s["number"] for s in subs] == [101, 102]


def test_fetch_paginated_issues_triggers_subissues_pagination_when_truncated():
    sub_queries: list[dict[str, Any]] = []

    def _gql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        if "issues(" in query:
            return {
                "data": {
                    "repository": {
                        "issues": {
                            "nodes": [
                                _gql_issue_node(
                                    100,
                                    labels=["type:mega-epic"],
                                    sub_nodes=[{"number": 101, "state": "OPEN"}],
                                    sub_has_next=True,
                                    sub_end_cursor="sub1",
                                )
                            ],
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        }
                    }
                }
            }
        if "subIssues(" in query:
            sub_queries.append(dict(variables or {}))
            after = (variables or {}).get("after")
            if after is None:
                return {
                    "data": {
                        "repository": {
                            "issue": {
                                "subIssues": {
                                    "nodes": [{"number": 101, "state": "OPEN"}, {"number": 102, "state": "OPEN"}],
                                    "pageInfo": {"hasNextPage": True, "endCursor": "sub2"},
                                }
                            }
                        }
                    }
                }
            return {
                "data": {
                    "repository": {
                        "issue": {
                            "subIssues": {
                                "nodes": [{"number": 103, "state": "CLOSED"}],
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                            }
                        }
                    }
                }
            }
        raise AssertionError(f"Unexpected query: {query}")

    issues = gh_board.fetch_paginated_issues("acme/demo", gql=_gql)
    assert len(issues) == 1
    assert len(sub_queries) >= 1
    assert issues[0]["subIssues"] == [
        {"number": 101, "state": "OPEN"},
        {"number": 102, "state": "OPEN"},
        {"number": 103, "state": "CLOSED"},
    ]


# ---------------------------------------------------------------------------
# 4. `board relate` Command & Relation Helpers
# ---------------------------------------------------------------------------


def test_valid_relation_kinds_constant():
    assert gh_board.VALID_RELATION_KINDS == frozenset({
        "depends_on",
        "blocks",
        "relates_to",
        "portfolio_child",
    })


def test_format_relation_entry_and_validation():
    entry = gh_board.format_relation_entry("depends_on", 42)
    assert "<!-- fractalpus:relation kind=depends_on target=#42 -->" in entry
    assert "- **depends_on**: #42" in entry

    entry_with_note = gh_board.format_relation_entry("portfolio_child", 7, note="Wave 13 group")
    assert "<!-- fractalpus:relation kind=portfolio_child target=#7 -->" in entry_with_note
    assert "- **portfolio_child**: #7" in entry_with_note
    assert "Wave 13 group" in entry_with_note

    with pytest.raises(ValueError):
        gh_board.format_relation_entry("invalid_kind", 1)
    with pytest.raises(ValueError):
        gh_board.format_relation_entry("depends_on", 0)
    with pytest.raises(ValueError):
        gh_board.format_relation_entry("blocks", -5)


def test_parse_issue_relations_deduplicates_and_ignores_unrelated():
    text = """
    Some context <!-- unrelated comment -->
    <!-- fractalpus:relation kind=depends_on target=#10 -->
    - **depends_on**: #10
    <!--   fractalpus:relation   kind=blocks   target=#20   -->
    <!-- fractalpus:relation kind=depends_on target=#10 -->
    <!-- fractalpus:relation kind=portfolio_child target=#30 -->
    """
    parsed = gh_board.parse_issue_relations(text)
    assert parsed == [
        {"kind": "depends_on", "target": 10},
        {"kind": "blocks", "target": 20},
        {"kind": "portfolio_child", "target": 30},
    ]
    assert gh_board.parse_issue_relations("") == []
    assert gh_board.parse_issue_relations("<!-- just a note -->") == []


@pytest.mark.parametrize("kind", ["depends_on", "blocks", "relates_to", "portfolio_child"])
def test_relate_issues_all_kinds(kind: str):
    calls: list[tuple[list[str], str | None]] = []

    def _runner(args: list[str], stdin_text: str | None = None) -> str:
        calls.append((list(args), stdin_text))
        return ""

    res = gh_board.relate_issues("acme/demo", 10, 20, kind, note="test link", runner=_runner)
    assert res == {
        "repo": "acme/demo",
        "from": 10,
        "to": 20,
        "kind": kind,
        "related": True,
        "native_linked": False,
    }
    assert len(calls) == 1
    args, stdin_text = calls[0]
    assert args[:3] == ["issue", "comment", "10"]
    assert stdin_text is not None
    assert f"<!-- fractalpus:relation kind={kind} target=#20 -->" in stdin_text


def test_relate_issues_validation_errors():
    def _never_run(args: list[str], stdin_text: str | None = None) -> str:
        raise AssertionError("runner should not be called on invalid input")

    with pytest.raises(ValueError):
        gh_board.relate_issues("acme/demo", 10, 10, "depends_on", runner=_never_run)
    with pytest.raises(ValueError):
        gh_board.relate_issues("acme/demo", 10, 20, "bogus", runner=_never_run)
    with pytest.raises(ValueError):
        gh_board.relate_issues("acme/demo", 0, 20, "depends_on", runner=_never_run)
    with pytest.raises(ValueError):
        gh_board.relate_issues("acme/demo", 10, -2, "depends_on", runner=_never_run)


def test_relate_issues_link_native_calls_link_subissue_without_replace(monkeypatch):
    gql_calls: list[tuple[str, dict[str, Any] | None]] = []
    runner_calls: list[list[str]] = []

    def _fake_runner(args: list[str], stdin_text: str | None = None) -> str:
        runner_calls.append(list(args))
        if args[:2] == ["issue", "comment"]:
            return ""
        if args[:2] == ["issue", "view"]:
            num = int(args[2])
            return json.dumps({
                "id": f"I_node_{num}",
                "number": num,
                "title": f"Issue {num}",
                "labels": [],
                "url": f"https://github.com/acme/demo/issues/{num}",
            })
        raise AssertionError(f"Unexpected gh command: {args!r}")

    def _fake_gql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        gql_calls.append((query, variables))
        return {"data": {"addSubIssue": {"issue": {"number": 10}, "subIssue": {"number": 20}}}}

    monkeypatch.setattr(gh_board, "run_gh", _fake_runner)

    res = gh_board.relate_issues(
        "acme/demo",
        10,
        20,
        "portfolio_child",
        link_native=True,
        runner=_fake_runner,
        gql=_fake_gql,
    )
    assert res["related"] is True
    assert res["native_linked"] is True
    assert len(gql_calls) == 1
    assert "replaceParent: false" in gql_calls[0][0]
    assert gql_calls[0][1] == {"parentId": "I_node_10", "childId": "I_node_20"}


def test_cli_parser_relate():
    parser = _get_parser()
    args = parser.parse_args([
        "relate",
        "--from", "10",
        "--to", "20",
        "--kind", "portfolio_child",
        "--note", "grp",
        "--link",
    ])
    assert args.from_issue == 10
    assert args.to_issue == 20
    assert args.kind == "portfolio_child"
    assert args.note == "grp"
    assert args.link is True


# ---------------------------------------------------------------------------
# 5. Eight `mega_epic_*` Audit Checks (MEGA_EPIC_FINDING_KINDS & analyze_board_drift)
# ---------------------------------------------------------------------------

HEALTHY_MEGA_EPIC_BODY = (
    "## Strategic Objective\n"
    "Deliver durable portfolio memory and North Star governance.\n\n"
    "## Adoption & Success Criteria\n"
    "Adopted across active waves with measured benefit.\n"
)

MEGA_EPIC_FINDING_KINDS = (
    "mega_epic_orphan",
    "mega_epic_unlinked_epic",
    "mega_epic_starvation",
    "mega_epic_dormant_capability",
    "mega_epic_missing_sections",
    "mega_epic_label_mismatch",
    "mega_epic_relation_cycle",
    "mega_epic_close_readiness",
)


def test_finding_kinds_and_by_kind_include_all_mega_epic_checks():
    assert len(gh_board.FINDING_KINDS) >= 1
    assert len(set(gh_board.FINDING_KINDS)) == len(gh_board.FINDING_KINDS)
    assert not any(k.startswith("mega_epic_") for k in gh_board.FINDING_KINDS)
    assert set(gh_board.MEGA_EPIC_FINDING_KINDS) == set(MEGA_EPIC_FINDING_KINDS)
    assert gh_board.ALL_FINDING_KINDS == gh_board.FINDING_KINDS + gh_board.MEGA_EPIC_FINDING_KINDS

    report = gh_board.analyze_board_drift([], now=REF_NOW, repo="acme/demo")
    for kind in gh_board.ALL_FINDING_KINDS:
        assert kind in report["summary"]["by_kind"]


def test_capability_maturity_stages_and_parse_maturity_stage():
    assert gh_board.CAPABILITY_MATURITY_STAGES == (
        "PROPOSED",
        "IMPLEMENTED",
        "UNIT_VERIFIED",
        "INTEGRATION_VERIFIED",
        "LIVE_VERIFIED",
        "ADOPTED",
        "MEASURED_BENEFIT",
    )

    for stage in gh_board.CAPABILITY_MATURITY_STAGES:
        assert gh_board.parse_maturity_stage(f"Maturity: {stage}") == stage
        assert gh_board.parse_maturity_stage(f"maturity: {stage.lower()}") == stage
        assert gh_board.parse_maturity_stage(f"<!-- fractalpus:maturity stage={stage} -->") == stage
        assert gh_board.parse_maturity_stage(f"<!--  FRACTALPUS:MATURITY   STAGE={stage.lower()}  -->") == stage

    assert gh_board.parse_maturity_stage("") is None
    assert gh_board.parse_maturity_stage("No maturity marker here") is None
    assert gh_board.parse_maturity_stage("Maturity: UNKNOWN_STAGE") is None
    assert gh_board.parse_maturity_stage("<!-- fractalpus:maturity stage=NOT_REAL -->") is None


def test_mega_epic_orphan_p1():
    issues = [_make_issue(100, title="Lonely Mega Epic", labels=["type:mega-epic", "level:L0"])]
    report = gh_board.analyze_board_drift(issues, now=REF_NOW, repo="acme/demo")
    matches = [f for f in report["findings"] if f["kind"] == "mega_epic_orphan"]
    assert len(matches) == 1
    assert matches[0]["severity"] == "P1"
    assert matches[0]["issue_number"] == 100


def test_mega_epic_unlinked_epic_fires_only_when_open_mega_epic_exists():
    # Without any open type:mega-epic -> must NOT fire.
    epic_only = [_make_issue(20, title="Standalone Epic", labels=["type:epic", "level:L1"])]
    rep_no_mega = gh_board.analyze_board_drift(epic_only, now=REF_NOW, repo="acme/demo")
    assert all(f["kind"] != "mega_epic_unlinked_epic" for f in rep_no_mega["findings"])

    # With an open type:mega-epic present -> MUST fire P1 on unlinked epic.
    issues = [
        _make_issue(
            1,
            title="Portfolio Mega Epic",
            labels=["type:mega-epic", "level:L0"],
            sub_issues=[{"number": 2, "state": "OPEN"}],
        ),
        _make_issue(2, title="Linked Epic", labels=["type:epic", "level:L1"], parent={"number": 1}),
        _make_issue(3, title="Unlinked Epic", labels=["type:epic", "level:L1"]),
    ]
    rep = gh_board.analyze_board_drift(issues, now=REF_NOW, repo="acme/demo")
    matches = [f for f in rep["findings"] if f["kind"] == "mega_epic_unlinked_epic"]
    assert len(matches) == 1
    assert matches[0]["severity"] == "P1"
    assert matches[0]["issue_number"] == 3


@pytest.mark.parametrize(
    "bad_label",
    ["type:epic", "type:feature", "type:bug", "type:hygiene", "type:spike", "level:L2", "level:L3"],
)
def test_mega_epic_label_mismatch_p1(bad_label: str):
    issues = [
        _make_issue(
            100,
            title="Bad Label Mega Epic",
            labels=["type:mega-epic", bad_label],
            sub_issues=[{"number": 101, "state": "OPEN"}],
        ),
        _make_issue(101, title="Child Epic", labels=["type:epic", "level:L1"], parent={"number": 100}),
    ]
    rep = gh_board.analyze_board_drift(issues, now=REF_NOW, repo="acme/demo")
    matches = [f for f in rep["findings"] if f["kind"] == "mega_epic_label_mismatch"]
    assert len(matches) >= 1
    assert matches[0]["severity"] == "P1"
    assert matches[0]["issue_number"] == 100


@pytest.mark.parametrize("kind", ["depends_on", "blocks", "portfolio_child"])
def test_mega_epic_relation_cycle_p0_and_strict_failed(kind: str):
    issues = [
        _make_issue(
            10,
            title="Issue 10",
            labels=["type:mega-epic", "level:L0"],
            body=f"<!-- fractalpus:relation kind={kind} target=#20 -->",
        ),
        _make_issue(
            20,
            title="Issue 20",
            labels=["type:epic", "level:L1"],
            parent={"number": 10},
            body=f"<!-- fractalpus:relation kind={kind} target=#10 -->",
        ),
    ]
    rep = gh_board.analyze_board_drift(issues, now=REF_NOW, repo="acme/demo", strict=True)
    matches = [f for f in rep["findings"] if f["kind"] == "mega_epic_relation_cycle"]
    assert len(matches) == 1
    assert matches[0]["severity"] == "P0"
    assert matches[0]["issue_number"] == 10
    assert "#10 -> #20 -> #10" in matches[0]["reason"]
    assert rep["strict_failed"] is True


def test_mega_epic_close_readiness_all_children_closed():
    issues = [
        _make_issue(
            100,
            title="Done Portfolio",
            labels=["type:mega-epic", "level:L0"],
            sub_issues=[{"number": 101, "state": "CLOSED"}, {"number": 102, "state": "CLOSED"}],
        ),
    ]
    rep = gh_board.analyze_board_drift(issues, now=REF_NOW, repo="acme/demo")
    matches = [f for f in rep["findings"] if f["kind"] == "mega_epic_close_readiness"]
    assert len(matches) == 1
    assert matches[0]["severity"] == "P1"
    assert matches[0]["issue_number"] == 100


def test_mega_epic_close_readiness_in_review_with_open_child():
    issues = [
        _make_issue(
            100,
            title="Premature Review Portfolio",
            labels=["type:mega-epic", "level:L0", "status:in-review"],
            sub_issues=[{"number": 101, "state": "OPEN"}],
        ),
        _make_issue(101, title="Still Open Epic", labels=["type:epic", "level:L1"], parent={"number": 100}),
    ]
    rep = gh_board.analyze_board_drift(issues, now=REF_NOW, repo="acme/demo")
    matches = [f for f in rep["findings"] if f["kind"] == "mega_epic_close_readiness"]
    assert len(matches) == 1
    assert matches[0]["severity"] == "P1"
    assert matches[0]["issue_number"] == 100


def test_mega_epic_starvation_p1_and_negatives():
    stale_ts = "2026-12-10T00:00:00Z"
    fresh_ts = "2026-12-20T11:00:00Z"

    # Positive: linked child exists, zero children active, mega-epic stale.
    starved = [
        _make_issue(
            100,
            title="Starved Portfolio",
            labels=["type:mega-epic", "level:L0"],
            body=HEALTHY_MEGA_EPIC_BODY,
            sub_issues=[{"number": 101, "state": "OPEN"}],
            updated_at=stale_ts,
        ),
        _make_issue(101, title="Idle Child Epic", labels=["type:epic", "level:L1"], parent={"number": 100}),
    ]
    rep = gh_board.analyze_board_drift(starved, now=REF_NOW, repo="acme/demo")
    matches = [f for f in rep["findings"] if f["kind"] == "mega_epic_starvation"]
    assert len(matches) == 1
    assert matches[0]["severity"] == "P1"
    assert matches[0]["issue_number"] == 100

    # Negative: active child (status:in-progress or status:in-review) -> no finding.
    for active_label in ("status:in-progress", "status:in-review"):
        active = [
            _make_issue(
                100,
                title="Active Portfolio",
                labels=["type:mega-epic", "level:L0"],
                body=HEALTHY_MEGA_EPIC_BODY,
                sub_issues=[{"number": 101, "state": "OPEN"}],
                updated_at=stale_ts,
            ),
            _make_issue(
                101,
                title="Active Child Epic",
                labels=["type:epic", "level:L1", active_label],
                parent={"number": 100},
            ),
        ]
        rep_active = gh_board.analyze_board_drift(active, now=REF_NOW, repo="acme/demo")
        assert all(f["kind"] != "mega_epic_starvation" for f in rep_active["findings"])

    # Negative: fresh mega-epic update -> no finding.
    fresh = [
        _make_issue(
            100,
            title="Fresh Portfolio",
            labels=["type:mega-epic", "level:L0"],
            body=HEALTHY_MEGA_EPIC_BODY,
            sub_issues=[{"number": 101, "state": "OPEN"}],
            updated_at=fresh_ts,
        ),
        _make_issue(101, title="Idle Child Epic", labels=["type:epic", "level:L1"], parent={"number": 100}),
    ]
    rep_fresh = gh_board.analyze_board_drift(fresh, now=REF_NOW, repo="acme/demo")
    assert all(f["kind"] != "mega_epic_starvation" for f in rep_fresh["findings"])


@pytest.mark.parametrize(
    "stage",
    ["IMPLEMENTED", "UNIT_VERIFIED", "INTEGRATION_VERIFIED", "LIVE_VERIFIED"],
)
def test_mega_epic_dormant_capability_p1(stage: str):
    stale_ts = "2026-12-10T00:00:00Z"
    issues = [
        _make_issue(
            100,
            title="Dormant Portfolio",
            labels=["type:mega-epic", "level:L0"],
            body=f"{HEALTHY_MEGA_EPIC_BODY}\nMaturity: {stage}\n",
            sub_issues=[{"number": 101, "state": "OPEN"}],
            updated_at=stale_ts,
        ),
        _make_issue(
            101,
            title="Active Child Epic",
            labels=["type:epic", "level:L1", "status:in-progress"],
            parent={"number": 100},
        ),
    ]
    rep = gh_board.analyze_board_drift(issues, now=REF_NOW, repo="acme/demo")
    matches = [f for f in rep["findings"] if f["kind"] == "mega_epic_dormant_capability"]
    assert len(matches) == 1
    assert matches[0]["severity"] == "P1"
    assert matches[0]["issue_number"] == 100


def test_mega_epic_dormant_capability_child_and_negatives():
    stale_ts = "2026-12-10T00:00:00Z"
    fresh_ts = "2026-12-20T11:00:00Z"

    # Positive: stale child epic declaring a pre-adopted maturity stage.
    child_dormant = [
        _make_issue(
            100,
            title="Portfolio",
            labels=["type:mega-epic", "level:L0"],
            body=HEALTHY_MEGA_EPIC_BODY,
            sub_issues=[{"number": 101, "state": "OPEN"}],
            updated_at=fresh_ts,
        ),
        _make_issue(
            101,
            title="Dormant Child Epic",
            labels=["type:epic", "level:L1"],
            body="<!-- fractalpus:maturity stage=LIVE_VERIFIED -->",
            parent={"number": 100},
            updated_at=stale_ts,
        ),
    ]
    rep_child = gh_board.analyze_board_drift(child_dormant, now=REF_NOW, repo="acme/demo")
    matches = [f for f in rep_child["findings"] if f["kind"] == "mega_epic_dormant_capability"]
    assert len(matches) == 1
    assert matches[0]["severity"] == "P1"
    assert matches[0]["issue_number"] == 101

    # Negative: ADOPTED / MEASURED_BENEFIT when stale -> no finding.
    for done_stage in ("ADOPTED", "MEASURED_BENEFIT"):
        adopted = [
            _make_issue(
                100,
                title="Adopted Portfolio",
                labels=["type:mega-epic", "level:L0"],
                body=f"{HEALTHY_MEGA_EPIC_BODY}\nMaturity: {done_stage}\n",
                sub_issues=[{"number": 101, "state": "OPEN"}],
                updated_at=stale_ts,
            ),
            _make_issue(
                101,
                title="Active Child Epic",
                labels=["type:epic", "level:L1", "status:in-progress"],
                parent={"number": 100},
            ),
        ]
        rep_adopted = gh_board.analyze_board_drift(adopted, now=REF_NOW, repo="acme/demo")
        assert all(f["kind"] != "mega_epic_dormant_capability" for f in rep_adopted["findings"])

    # Negative: fresh update with LIVE_VERIFIED -> no finding.
    fresh_live = [
        _make_issue(
            100,
            title="Fresh Portfolio",
            labels=["type:mega-epic", "level:L0"],
            body=f"{HEALTHY_MEGA_EPIC_BODY}\nMaturity: LIVE_VERIFIED\n",
            sub_issues=[{"number": 101, "state": "OPEN"}],
            updated_at=fresh_ts,
        ),
        _make_issue(101, title="Child Epic", labels=["type:epic", "level:L1"], parent={"number": 100}),
    ]
    rep_fresh = gh_board.analyze_board_drift(fresh_live, now=REF_NOW, repo="acme/demo")
    assert all(f["kind"] != "mega_epic_dormant_capability" for f in rep_fresh["findings"])


@pytest.mark.parametrize(
    "body",
    [
        "",
        "## Adoption\nTracked weekly across teams.",
        "## Strategic Objective\nRestore the North Star.",
    ],
)
def test_mega_epic_missing_sections_p1(body: str):
    issues = [
        _make_issue(
            100,
            title="Incomplete Mega Epic",
            labels=["type:mega-epic", "level:L0"],
            body=body,
            sub_issues=[{"number": 101, "state": "OPEN"}],
        ),
        _make_issue(101, title="Child Epic", labels=["type:epic", "level:L1"], parent={"number": 100}),
    ]
    rep = gh_board.analyze_board_drift(issues, now=REF_NOW, repo="acme/demo")
    matches = [f for f in rep["findings"] if f["kind"] == "mega_epic_missing_sections"]
    assert len(matches) == 1
    assert matches[0]["severity"] == "P1"
    assert matches[0]["issue_number"] == 100


@pytest.mark.parametrize(
    "body",
    [
        HEALTHY_MEGA_EPIC_BODY,
        "## North Star\nKeep portfolio anchored.\n\n## Outcome\nMeasurable adoption.",
        "## Strategic Objective\nShip durable workflows.\n\n## Success Criteria\nUsed weekly.",
    ],
)
def test_mega_epic_missing_sections_negative_when_complete(body: str):
    issues = [
        _make_issue(
            100,
            title="Complete Mega Epic",
            labels=["type:mega-epic", "level:L0"],
            body=body,
            sub_issues=[{"number": 101, "state": "OPEN"}],
        ),
        _make_issue(101, title="Child Epic", labels=["type:epic", "level:L1"], parent={"number": 100}),
    ]
    rep = gh_board.analyze_board_drift(issues, now=REF_NOW, repo="acme/demo")
    assert all(f["kind"] != "mega_epic_missing_sections" for f in rep["findings"])


def test_mega_epic_clean_portfolio_zero_findings():
    issues = [
        _make_issue(
            100,
            title="Healthy Portfolio",
            labels=["type:mega-epic", "level:L0"],
            body=HEALTHY_MEGA_EPIC_BODY,
            sub_issues=[{"number": 101, "state": "OPEN"}],
        ),
        _make_issue(101, title="Healthy Child Epic", labels=["type:epic", "level:L1"], parent={"number": 100}),
    ]
    rep = gh_board.analyze_board_drift(issues, now=REF_NOW, repo="acme/demo", strict=True)
    assert rep["summary"]["total_findings"] == 0
    assert rep["findings"] == []
    assert rep["strict_failed"] is False


# ---------------------------------------------------------------------------
# 6. `cmd_close` Evidence Receipt Validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "comment",
    [
        "Shipped in https://github.com/acme/repo/pull/42",
        "Closed by PR #42",
        "pr#7 merged cleanly",
        "Landed on main abc1234",
        "sha 1234567",
        "commit 1234567",
        "All pytest checks green",
        "Verified via self-test",
        "Status verified on main",
        "Receipt attached",
        "Branch merged",
    ],
)
def test_validate_close_evidence_accepts_valid_receipts(comment: str):
    ok, kind = gh_board.validate_close_evidence(comment)
    assert ok is True
    assert isinstance(kind, str) and kind.strip()


@pytest.mark.parametrize("comment", ["", "   ", "done"])
def test_validate_close_evidence_rejects_vague_or_empty(comment: str):
    ok, msg = gh_board.validate_close_evidence(comment)
    assert ok is False
    assert isinstance(msg, str) and msg.strip()


def test_validate_close_evidence_allow_no_evidence_bypass():
    assert gh_board.validate_close_evidence("done", allow_no_evidence=True) == (True, "bypassed")
    assert gh_board.validate_close_evidence("", allow_no_evidence=True) == (True, "bypassed")


def test_cmd_close_raises_before_any_gh_mutation_when_missing_evidence(monkeypatch):
    calls: list[list[str]] = []

    def _fake_run_gh(args: list[str], stdin_text: str | None = None) -> str:
        calls.append(list(args))
        raise AssertionError("run_gh must not be called when close evidence is invalid")

    monkeypatch.setattr(gh_board, "run_gh", _fake_run_gh)

    args = SimpleNamespace(
        repo="acme/demo",
        issue=42,
        comment="done",
        allow_no_evidence=False,
    )
    with pytest.raises(ValueError):
        gh_board.cmd_close(args)
    assert calls == []


def test_cli_parser_close_allow_no_evidence():
    parser = _get_parser()
    default_args = parser.parse_args(["close", "--issue", "42", "--comment", "PR #1"])
    assert default_args.allow_no_evidence is False

    bypass_args = parser.parse_args(["close", "--issue", "42", "--comment", "dup", "--allow-no-evidence"])
    assert bypass_args.allow_no_evidence is True


# ---------------------------------------------------------------------------
# 7. Premature `type:mega-epic` Close Guard
# ---------------------------------------------------------------------------


def test_validate_mega_epic_close_non_mega_epic_and_approval():
    assert gh_board.validate_mega_epic_close([], "PR #1 merged") == (True, "not_mega_epic")
    assert gh_board.validate_mega_epic_close(["type:epic", "level:L1"], "PR #1 merged") == (True, "not_mega_epic")
    assert gh_board.validate_mega_epic_close([{"name": "type:feature"}], "PR #1 merged") == (True, "not_mega_epic")

    assert gh_board.validate_mega_epic_close(
        ["type:mega-epic", "level:L0"],
        "PR #1 merged",
        approve_mega_epic_close=True,
    ) == (True, "human_approved")


def test_validate_mega_epic_close_rejects_plain_pr_merge():
    ok, msg = gh_board.validate_mega_epic_close(
        ["type:mega-epic", "level:L0"],
        "Closed by PR #42 merged cleanly",
    )
    assert ok is False
    assert isinstance(msg, str) and msg.strip()


@pytest.mark.parametrize(
    "comment",
    [
        "PR #42 merged — status ADOPTED across portfolio",
        "Measured benefit confirmed: MEASURED_BENEFIT",
        "Strategic outcome achieved in Wave 13",
        "North Star criteria verified and met",
        "Human-approved portfolio closeout via PR #42",
    ],
)
def test_validate_mega_epic_close_accepts_strategic_outcome_evidence(comment: str):
    ok, reason = gh_board.validate_mega_epic_close(["type:mega-epic", "level:L0"], comment)
    assert ok is True
    assert isinstance(reason, str) and reason.strip()


def test_cli_parser_close_approve_mega_epic_close():
    parser = _get_parser()
    default_args = parser.parse_args(["close", "--issue", "100", "--comment", "PR #1"])
    assert default_args.approve_mega_epic_close is False

    approved_args = parser.parse_args([
        "close",
        "--issue", "100",
        "--comment", "PR #1",
        "--approve-mega-epic-close",
    ])
    assert approved_args.approve_mega_epic_close is True


def test_cmd_close_refuses_mega_epic_without_strategic_outcome_before_mutation(monkeypatch):
    calls: list[list[str]] = []

    def _fake_run_gh(args: list[str], stdin_text: str | None = None) -> str:
        calls.append(list(args))
        if args[:2] == ["issue", "view"]:
            return json.dumps({
                "id": "I_mega_100",
                "number": 100,
                "title": "Portfolio Mega Epic",
                "labels": [{"name": "type:mega-epic"}, {"name": "level:L0"}],
                "url": "https://github.com/acme/demo/issues/100",
            })
        raise AssertionError(f"Unexpected mutation gh call: {args!r}")

    monkeypatch.setattr(gh_board, "run_gh", _fake_run_gh)

    args = SimpleNamespace(
        repo="acme/demo",
        issue=100,
        comment="Closed by PR #42 merged",
        allow_no_evidence=False,
        approve_mega_epic_close=False,
    )
    with pytest.raises(ValueError):
        gh_board.cmd_close(args)

    assert len(calls) == 1
    assert calls[0][:2] == ["issue", "view"]


# ---------------------------------------------------------------------------
# 8. Astra Regression Tests (End-to-End Comments, Mixed Direction, Negation,
#    Native Parent Enrichment & Truncation Warning)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shape", ["list", "nodes"])
def test_relate_to_audit_end_to_end_via_comments(shape: str):
    marker = "<!-- fractalpus:relation kind=portfolio_child target=#20 -->"
    comments = [{"body": marker}] if shape == "list" else {"nodes": [{"body": marker}]}
    mega = _make_issue(
        10,
        title="Portfolio Mega Epic",
        labels=["type:mega-epic", "level:L0"],
        body=HEALTHY_MEGA_EPIC_BODY,
    )
    mega["comments"] = comments
    epic = _make_issue(20, title="Child Epic", labels=["type:epic", "level:L1"])

    rep = gh_board.analyze_board_drift([mega, epic], now=REF_NOW, repo="acme/demo")
    assert all(
        not (f["kind"] == "mega_epic_orphan" and f["issue_number"] == 10)
        for f in rep["findings"]
    )
    assert all(
        not (f["kind"] == "mega_epic_unlinked_epic" and f["issue_number"] == 20)
        for f in rep["findings"]
    )


@pytest.mark.parametrize("shape", ["list", "nodes"])
def test_relate_to_audit_cycle_via_comments(shape: str):
    m_10_to_20 = "<!-- fractalpus:relation kind=depends_on target=#20 -->"
    m_20_to_10 = "<!-- fractalpus:relation kind=depends_on target=#10 -->"
    c10 = [{"body": m_10_to_20}] if shape == "list" else {"nodes": [{"body": m_10_to_20}]}
    c20 = [{"body": m_20_to_10}] if shape == "list" else {"nodes": [{"body": m_20_to_10}]}

    i10 = _make_issue(10, title="Issue 10", labels=["type:mega-epic", "level:L0"])
    i10["comments"] = c10
    i20 = _make_issue(20, title="Issue 20", labels=["type:epic", "level:L1"], parent={"number": 10})
    i20["comments"] = c20

    rep = gh_board.analyze_board_drift([i10, i20], now=REF_NOW, repo="acme/demo", strict=True)
    matches = [f for f in rep["findings"] if f["kind"] == "mega_epic_relation_cycle"]
    assert len(matches) == 1
    assert matches[0]["severity"] == "P0"
    assert rep["strict_failed"] is True


def test_mixed_blocks_depends_on_direction_normalization():
    # Reciprocal consistent pair: #10 blocks #20 and #20 depends_on #10 -> NO cycle.
    consistent = [
        _make_issue(
            10,
            title="Issue 10",
            labels=["type:mega-epic", "level:L0"],
            body="<!-- fractalpus:relation kind=blocks target=#20 -->",
        ),
        _make_issue(
            20,
            title="Issue 20",
            labels=["type:epic", "level:L1"],
            parent={"number": 10},
            body="<!-- fractalpus:relation kind=depends_on target=#10 -->",
        ),
    ]
    rep_ok = gh_board.analyze_board_drift(consistent, now=REF_NOW, repo="acme/demo", strict=True)
    assert all(f["kind"] != "mega_epic_relation_cycle" for f in rep_ok["findings"])

    # True mutual dependency: #10 blocks #20 AND #10 depends_on #20 -> P0 cycle.
    mutual = [
        _make_issue(
            10,
            title="Issue 10",
            labels=["type:mega-epic", "level:L0"],
            body=(
                "<!-- fractalpus:relation kind=blocks target=#20 -->\n"
                "<!-- fractalpus:relation kind=depends_on target=#20 -->"
            ),
        ),
        _make_issue(20, title="Issue 20", labels=["type:epic", "level:L1"], parent={"number": 10}),
    ]
    rep_cycle = gh_board.analyze_board_drift(mutual, now=REF_NOW, repo="acme/demo", strict=True)
    matches = [f for f in rep_cycle["findings"] if f["kind"] == "mega_epic_relation_cycle"]
    assert len(matches) == 1
    assert matches[0]["severity"] == "P0"
    assert rep_cycle["strict_failed"] is True


def test_validate_mega_epic_close_rejects_negated_strategic_outcome(monkeypatch):
    negated = "PR #42 merged, but not adopted. No measured benefit."
    ok, msg = gh_board.validate_mega_epic_close(["type:mega-epic", "level:L0"], negated)
    assert ok is False
    assert isinstance(msg, str) and msg.strip()

    # cmd_close rejects without approve_mega_epic_close after only issue view.
    calls_reject: list[list[str]] = []

    def _fake_run_gh_reject(args: list[str], stdin_text: str | None = None) -> str:
        calls_reject.append(list(args))
        if args[:2] == ["issue", "view"]:
            return json.dumps({
                "id": "I_mega_100",
                "number": 100,
                "title": "Portfolio Mega Epic",
                "labels": [{"name": "type:mega-epic"}, {"name": "level:L0"}],
                "url": "https://github.com/acme/demo/issues/100",
            })
        raise AssertionError(f"Unexpected mutation gh call: {args!r}")

    monkeypatch.setattr(gh_board, "run_gh", _fake_run_gh_reject)
    with pytest.raises(ValueError):
        gh_board.cmd_close(
            SimpleNamespace(
                repo="acme/demo",
                issue=100,
                comment=negated,
                allow_no_evidence=False,
                approve_mega_epic_close=False,
            )
        )
    assert len(calls_reject) == 1
    assert calls_reject[0][:2] == ["issue", "view"]

    # cmd_close succeeds with approve_mega_epic_close=True.
    calls_approve: list[list[str]] = []

    def _fake_run_gh_approve(args: list[str], stdin_text: str | None = None) -> str:
        calls_approve.append(list(args))
        if args[:2] == ["issue", "view"]:
            return json.dumps({
                "id": "I_mega_100",
                "number": 100,
                "title": "Portfolio Mega Epic",
                "labels": [{"name": "type:mega-epic"}, {"name": "level:L0"}],
                "url": "https://github.com/acme/demo/issues/100",
            })
        return ""

    monkeypatch.setattr(gh_board, "run_gh", _fake_run_gh_approve)
    gh_board.cmd_close(
        SimpleNamespace(
            repo="acme/demo",
            issue=100,
            comment=negated,
            allow_no_evidence=False,
            approve_mega_epic_close=True,
        )
    )
    cmds = [tuple(c[:2]) for c in calls_approve]
    assert ("issue", "view") in cmds
    assert ("issue", "comment") in cmds
    assert ("issue", "close") in cmds


def test_enrich_native_parent_links_resolves_epic_under_mega_epic(monkeypatch):
    issues = [
        _make_issue(1, title="Portfolio Mega Epic", labels=["type:mega-epic", "level:L0"]),
        _make_issue(2, title="Child Epic", labels=["type:epic", "level:L1"]),
    ]

    def _fake_runner(args: list[str], stdin_text: str | None = None) -> str:
        return json.dumps({"data": {"repository": {}}})

    monkeypatch.setattr(gh_board, "fetch_native_parent_links", lambda repo, nums, runner=None: {2: 1})
    enriched = gh_board._enrich_native_parent_links("acme/demo", issues, runner=_fake_runner)
    by_num = {it["number"]: it for it in enriched}
    assert by_num[2]["parent"] == {"number": 1}


def test_fetch_paginated_issues_warns_on_max_pages_truncation(capsys):
    page_counter = {"n": 0}

    def _gql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        page_counter["n"] += 1
        n = page_counter["n"]
        return {
            "data": {
                "repository": {
                    "issues": {
                        "nodes": [_gql_issue_node(n)],
                        "pageInfo": {"hasNextPage": True, "endCursor": f"c{n}"},
                    }
                }
            }
        }

    issues = gh_board.fetch_paginated_issues("acme/demo", page_size=1, max_pages=2, gql=_gql)
    assert len(issues) <= 2
    err = capsys.readouterr().err
    assert "truncat" in err.lower() or "max_pages" in err.lower() or "warning" in err.lower()
