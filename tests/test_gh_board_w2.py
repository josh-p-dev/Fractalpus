from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import gh_board  # noqa: E402


@pytest.mark.parametrize(
    "raw_path",
    [
        "/etc/passwd",
        "/tmp/foo.py",
        r"C:\workspace\project\foo.py",
        "D:/workspace/bar",
    ],
)
def test_normalize_owned_glob_rejects_absolute_paths(raw_path: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        gh_board.normalize_owned_glob(raw_path)

    msg = str(exc_info.value)
    assert "repo-relative glob" in msg
    assert "output_dir" in msg


@pytest.mark.parametrize(
    ("raw_glob", "expected"),
    [
        ("scripts/org_bus.py", "scripts/org_bus.py"),
        ("./fractalpus/*.py", "fractalpus/*.py"),
        (r"waves\foo\**", "waves/foo/**"),
    ],
)
def test_normalize_owned_glob_accepts_relative_globs(
    raw_glob: str, expected: str
) -> None:
    assert gh_board.normalize_owned_glob(raw_glob) == expected


def test_find_epic_glob_overlaps_detects_write_epic_overlap() -> None:
    epics = [
        {"title": "Epic A", "owned_globs": ["scripts/*.py"]},
        {"title": "Epic B", "owned_globs": ["scripts/org_bus.py"]},
    ]
    overlaps = gh_board.find_epic_glob_overlaps({"epics": epics})
    assert overlaps


@pytest.mark.parametrize(
    "ro_fields",
    [
        {"read_only": True},
        {"mode": "read_only"},
        {"mode": " read_only "},
        {"mode": "READ_ONLY"},
    ],
)
def test_find_epic_glob_overlaps_exempts_read_only_epics(
    ro_fields: dict[str, object],
) -> None:
    epics_vs_write = [
        {"title": "Write Epic", "owned_globs": ["scripts/*.py"]},
        {"title": "Read-Only Epic", "owned_globs": ["scripts/*.py"], **ro_fields},
    ]
    assert gh_board.find_epic_glob_overlaps({"epics": epics_vs_write}) == []

    epics_vs_ro = [
        {"title": "RO A", "owned_globs": ["scripts/*.py"], **ro_fields},
        {"title": "RO B", "owned_globs": ["scripts/*.py"], **ro_fields},
    ]
    assert gh_board.find_epic_glob_overlaps({"epics": epics_vs_ro}) == []


def test_find_epic_glob_overlaps_exempts_read_only_sub_issues_and_catches_write_overlaps() -> (
    None
):
    epics_with_ro_sub = [
        {
            "title": "Write Epic",
            "owned_globs": ["scripts/a.py"],
            "sub_issues": [
                {"title": "Write Sub", "owned_globs": ["scripts/shared.py"]},
                {
                    "title": "RO Sub Bool",
                    "owned_globs": ["scripts/shared.py"],
                    "read_only": True,
                },
                {
                    "title": "RO Sub Mode",
                    "owned_globs": ["scripts/shared.py"],
                    "mode": " read_only ",
                },
            ],
        }
    ]
    assert gh_board.find_epic_glob_overlaps({"epics": epics_with_ro_sub}) == []

    epics_with_write_sub_overlap = [
        {
            "title": "Write Epic 1",
            "owned_globs": ["scripts/a.py"],
            "sub_issues": [
                {"title": "Write Sub 1", "owned_globs": ["scripts/shared.py"]},
            ],
        },
        {
            "title": "Write Epic 2",
            "owned_globs": ["scripts/b.py"],
            "sub_issues": [
                {"title": "Write Sub 2", "owned_globs": ["scripts/*.py"]},
            ],
        },
    ]
    assert gh_board.find_epic_glob_overlaps({"epics": epics_with_write_sub_overlap})


# ---------------------------------------------------------------------------
# Ticket #1575: fractalpus board pr-closes
# ---------------------------------------------------------------------------


def _make_fake_gql(
    issue_pages: dict[int, list[dict[str, Any] | None]],
    calls: list[tuple[int, str | None]] | None = None,
):
    """Build a hermetic fake GraphQL callable keyed by issue number and cursor."""

    def _fake_gql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        vars_dict = variables or {}
        num = int(vars_dict["number"])
        after = vars_dict.get("after")
        if calls is not None:
            calls.append((num, after))
        pages = issue_pages.get(num)
        if not pages:
            return {"data": {"repository": {"issue": None}}}

        selected: dict[str, Any] | None = None
        if after is None:
            selected = pages[0]
        else:
            for idx, page in enumerate(pages):
                if page is not None and page.get("endCursor") == after and idx + 1 < len(pages):
                    selected = pages[idx + 1]
                    break
        if selected is None:
            return {"data": {"repository": {"issue": None}}}
        return {
            "data": {
                "repository": {
                    "issue": {
                        "number": selected.get("number", num),
                        "state": selected.get("state", "OPEN"),
                        "title": selected.get("title", f"Issue {num}"),
                        "subIssues": {
                            "pageInfo": {
                                "hasNextPage": bool(selected.get("hasNextPage", False)),
                                "endCursor": selected.get("endCursor"),
                            },
                            "nodes": list(selected.get("nodes", [])),
                        },
                    }
                }
            }
        }

    return _fake_gql


def test_valid_closing_keywords_constant() -> None:
    assert gh_board.VALID_CLOSING_KEYWORDS == ("Closes", "Fixes", "Resolves")


def test_pr_closes_single_issue_no_subissues() -> None:
    gql = _make_fake_gql(
        {
            1567: [
                {
                    "number": 1567,
                    "state": "OPEN",
                    "title": "Standalone task",
                    "nodes": [],
                    "hasNextPage": False,
                    "endCursor": None,
                }
            ]
        }
    )
    fetched = gh_board.fetch_issue_subissues("org/repo", 1567, gql=gql)
    assert fetched == {
        "repo": "org/repo",
        "number": 1567,
        "state": "OPEN",
        "title": "Standalone task",
        "sub_issues": [],
    }

    res = gh_board.format_pr_closes_lines(1567, fetched["sub_issues"], repo="org/repo")
    assert res == {
        "repo": "org/repo",
        "issue": 1567,
        "issues": [1567],
        "open_sub_issues": [],
        "closed_sub_issues_skipped": [],
        "footer": "Closes #1567",
        "lines": ["Closes #1567"],
        "keyword": "Closes",
        "format": "text",
        "rendered": "Closes #1567",
    }


def test_pr_closes_open_and_closed_subissues() -> None:
    sub_issues = [
        {"number": 1574, "state": "OPEN", "title": "Child B"},
        {"number": 1570, "state": "CLOSED", "title": "Already closed"},
        {"number": 1573, "state": "OPEN", "title": "Child A"},
        {"number": 1568, "state": "closed", "title": "Lowercase closed"},
    ]

    default_res = gh_board.format_pr_closes_lines(1567, sub_issues, repo="org/repo")
    assert default_res["issues"] == [1567, 1573, 1574]
    assert default_res["open_sub_issues"] == [1573, 1574]
    assert default_res["closed_sub_issues_skipped"] == [1568, 1570]
    assert default_res["lines"] == ["Closes #1567", "Closes #1573", "Closes #1574"]
    assert default_res["footer"] == "Closes #1567, Closes #1573, Closes #1574"
    assert default_res["rendered"] == "Closes #1567, Closes #1573, Closes #1574"

    incl_res = gh_board.format_pr_closes_lines(
        1567, sub_issues, include_closed=True, repo="org/repo"
    )
    assert incl_res["issues"] == [1567, 1568, 1570, 1573, 1574]
    assert incl_res["open_sub_issues"] == [1573, 1574]
    assert incl_res["closed_sub_issues_skipped"] == []
    assert incl_res["rendered"] == (
        "Closes #1567, Closes #1568, Closes #1570, Closes #1573, Closes #1574"
    )


def test_fetch_issue_subissues_paginates_across_multiple_pages() -> None:
    calls: list[tuple[int, str | None]] = []
    gql = _make_fake_gql(
        {
            1567: [
                {
                    "number": 1567,
                    "state": "OPEN",
                    "title": "Epic",
                    "nodes": [
                        {"number": 1573, "state": "OPEN", "title": "P1-A"},
                        {"number": 1574, "state": "OPEN", "title": "P1-B"},
                    ],
                    "hasNextPage": True,
                    "endCursor": "cur-1",
                },
                {
                    "number": 1567,
                    "state": "OPEN",
                    "title": "Epic",
                    "nodes": [
                        {"number": 1575, "state": "CLOSED", "title": "P2-A"},
                        {"number": 1576, "state": "OPEN", "title": "P2-B"},
                    ],
                    "hasNextPage": True,
                    "endCursor": "cur-2",
                },
                {
                    "number": 1567,
                    "state": "OPEN",
                    "title": "Epic",
                    "nodes": [
                        {"number": 1577, "state": "OPEN", "title": "P3-A"},
                    ],
                    "hasNextPage": False,
                    "endCursor": None,
                },
            ]
        },
        calls=calls,
    )

    fetched = gh_board.fetch_issue_subissues("org/repo", 1567, recursive=False, gql=gql)
    assert calls == [(1567, None), (1567, "cur-1"), (1567, "cur-2")]
    assert fetched["sub_issues"] == [
        {"number": 1573, "state": "OPEN", "title": "P1-A"},
        {"number": 1574, "state": "OPEN", "title": "P1-B"},
        {"number": 1575, "state": "CLOSED", "title": "P2-A"},
        {"number": 1576, "state": "OPEN", "title": "P2-B"},
        {"number": 1577, "state": "OPEN", "title": "P3-A"},
    ]


def test_fetch_issue_subissues_respects_max_pages() -> None:
    calls: list[tuple[int, str | None]] = []

    def _infinite_gql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        vars_dict = variables or {}
        num = int(vars_dict["number"])
        after = vars_dict.get("after")
        calls.append((num, after))
        page_idx = len(calls)
        return {
            "data": {
                "repository": {
                    "issue": {
                        "number": num,
                        "state": "OPEN",
                        "title": "Infinite",
                        "subIssues": {
                            "pageInfo": {"hasNextPage": True, "endCursor": f"c-{page_idx}"},
                            "nodes": [{"number": 2000 + page_idx, "state": "OPEN", "title": f"Item {page_idx}"}],
                        },
                    }
                }
            }
        }

    fetched = gh_board.fetch_issue_subissues(
        "org/repo", 1567, recursive=False, gql=_infinite_gql, max_pages=2
    )
    assert len(calls) == 2
    assert [s["number"] for s in fetched["sub_issues"]] == [2001, 2002]


def test_fetch_issue_subissues_recursive_cycles_diamond_and_closed_guard() -> None:
    tree: dict[int, list[dict[str, Any] | None]] = {
        100: [
            {
                "number": 100,
                "state": "OPEN",
                "title": "L1 Root",
                "nodes": [
                    {"number": 101, "state": "OPEN", "title": "L2 Open"},
                    {"number": 102, "state": "CLOSED", "title": "L2 Closed"},
                ],
                "hasNextPage": False,
                "endCursor": None,
            }
        ],
        101: [
            {
                "number": 101,
                "state": "OPEN",
                "title": "L2 Open",
                "nodes": [
                    {"number": 103, "state": "OPEN", "title": "L3 Cycle"},
                    {"number": 104, "state": "OPEN", "title": "L3 Diamond"},
                ],
                "hasNextPage": False,
                "endCursor": None,
            }
        ],
        102: [
            {
                "number": 102,
                "state": "CLOSED",
                "title": "L2 Closed",
                "nodes": [
                    {"number": 199, "state": "OPEN", "title": "Hidden under closed"},
                ],
                "hasNextPage": False,
                "endCursor": None,
            }
        ],
        103: [
            {
                "number": 103,
                "state": "OPEN",
                "title": "L3 Cycle",
                "nodes": [
                    {"number": 100, "state": "OPEN", "title": "Cycle to L1"},
                    {"number": 101, "state": "OPEN", "title": "Cycle to L2"},
                    {"number": 104, "state": "OPEN", "title": "Diamond duplicate"},
                ],
                "hasNextPage": False,
                "endCursor": None,
            }
        ],
        104: [
            {
                "number": 104,
                "state": "OPEN",
                "title": "L3 Diamond",
                "nodes": [
                    {"number": 105, "state": "OPEN", "title": "L4 Leaf"},
                ],
                "hasNextPage": False,
                "endCursor": None,
            }
        ],
        105: [
            {
                "number": 105,
                "state": "OPEN",
                "title": "L4 Leaf",
                "nodes": [],
                "hasNextPage": False,
                "endCursor": None,
            }
        ],
    }

    rec_calls: list[tuple[int, str | None]] = []
    rec = gh_board.fetch_issue_subissues(
        "org/repo", 100, recursive=True, gql=_make_fake_gql(tree, calls=rec_calls)
    )
    nums = [s["number"] for s in rec["sub_issues"]]
    assert len(nums) == len(set(nums))
    assert sorted(nums) == [101, 102, 103, 104, 105]
    assert 199 not in nums
    assert 100 not in nums
    queried_nums = [num for num, _ in rec_calls]
    assert 102 not in queried_nums
    assert queried_nums.count(104) == 1

    direct_calls: list[tuple[int, str | None]] = []
    direct = gh_board.fetch_issue_subissues(
        "org/repo", 100, recursive=False, gql=_make_fake_gql(tree, calls=direct_calls)
    )
    assert [num for num, _ in direct_calls] == [100]
    assert [s["number"] for s in direct["sub_issues"]] == [101, 102]


def test_fetch_issue_subissues_missing_root_raises_runtime_error() -> None:
    gql = _make_fake_gql({1567: [None]})
    with pytest.raises(RuntimeError):
        gh_board.fetch_issue_subissues("org/repo", 1567, gql=gql)


@pytest.mark.parametrize("bad_issue", [0, -5, True, False])
def test_fetch_issue_subissues_rejects_invalid_issue_number(bad_issue: int) -> None:
    with pytest.raises(ValueError):
        gh_board.fetch_issue_subissues("org/repo", bad_issue, gql=_make_fake_gql({}))


@pytest.mark.parametrize("bad_repo", ["", "noslash", "a/b/c", "/repo", "owner/"])
def test_fetch_issue_subissues_rejects_invalid_repo(bad_repo: str) -> None:
    with pytest.raises(ValueError):
        gh_board.fetch_issue_subissues(bad_repo, 1567, gql=_make_fake_gql({}))


def test_format_pr_closes_lines_formats_and_keywords() -> None:
    subs = [
        {"number": 1573, "state": "OPEN", "title": "A"},
        {"number": 1570, "state": "CLOSED", "title": "Done"},
    ]

    text_res = gh_board.format_pr_closes_lines(
        1567, subs, keyword="fixes", fmt="text", repo="org/repo"
    )
    assert set(text_res.keys()) == {
        "repo",
        "issue",
        "issues",
        "open_sub_issues",
        "closed_sub_issues_skipped",
        "footer",
        "lines",
        "keyword",
        "format",
        "rendered",
    }
    assert text_res["keyword"] == "Fixes"
    assert text_res["format"] == "text"
    assert text_res["rendered"] == "Fixes #1567, Fixes #1573"

    md_res = gh_board.format_pr_closes_lines(
        1567, subs, keyword="RESOLVES", fmt="markdown", repo="org/repo"
    )
    assert md_res["keyword"] == "Resolves"
    assert md_res["format"] == "markdown"
    assert md_res["rendered"] == "Resolves #1567\nResolves #1573"

    lines_res = gh_board.format_pr_closes_lines(
        1567, subs, keyword="Fixes", fmt="lines", repo="org/repo"
    )
    assert lines_res["format"] == "lines"
    assert lines_res["rendered"] == "Fixes #1567\nFixes #1573"

    json_res = gh_board.format_pr_closes_lines(
        1567, subs, keyword="Closes", fmt="json", repo="org/repo"
    )
    payload = json.loads(json_res["rendered"])
    assert set(payload.keys()) == {
        "repo",
        "issue",
        "issues",
        "open_sub_issues",
        "closed_sub_issues_skipped",
        "footer",
        "lines",
    }
    assert payload == {
        "repo": "org/repo",
        "issue": 1567,
        "issues": [1567, 1573],
        "open_sub_issues": [1573],
        "closed_sub_issues_skipped": [1570],
        "footer": "Closes #1567, Closes #1573",
        "lines": ["Closes #1567", "Closes #1573"],
    }


def test_format_pr_closes_lines_dedup_missing_state_and_invalid_entries() -> None:
    subs: list[Any] = [
        {"number": 1567, "state": "OPEN"},
        {"number": 1575},
        {"number": 1573, "state": ""},
        {"number": 1573, "state": "OPEN"},
        {"number": 1570, "state": "CLOSED"},
        {"number": 1570, "state": "closed"},
        {"number": 1572, "state": "OPEN"},
        {"number": 0, "state": "OPEN"},
        {"number": -3, "state": "OPEN"},
        {"number": True, "state": "OPEN"},
        {"state": "OPEN"},
        "not-a-dict",
    ]
    res = gh_board.format_pr_closes_lines(1567, subs, repo="org/repo")
    assert res["issues"] == [1567, 1572, 1573, 1575]
    assert res["open_sub_issues"] == [1572, 1573, 1575]
    assert res["closed_sub_issues_skipped"] == [1570]
    assert res["rendered"] == "Closes #1567, Closes #1572, Closes #1573, Closes #1575"


@pytest.mark.parametrize("bad_root", [0, -1, True, False])
def test_format_pr_closes_lines_rejects_invalid_root_issue(bad_root: int) -> None:
    with pytest.raises(ValueError):
        gh_board.format_pr_closes_lines(bad_root, [])


@pytest.mark.parametrize("bad_keyword", ["", "Close", "Part of", "References"])
def test_format_pr_closes_lines_rejects_invalid_keyword(bad_keyword: str) -> None:
    with pytest.raises(ValueError):
        gh_board.format_pr_closes_lines(1567, [], keyword=bad_keyword)


@pytest.mark.parametrize("bad_fmt", ["", "html", "yaml", "csv"])
def test_format_pr_closes_lines_rejects_invalid_format(bad_fmt: str) -> None:
    with pytest.raises(ValueError):
        gh_board.format_pr_closes_lines(1567, [], fmt=bad_fmt)


def test_pr_closes_parser_defaults_and_flags() -> None:
    parser = gh_board._build_parser()

    defaults = parser.parse_args(["pr-closes", "--issue", "1567"])
    assert defaults.issue == 1567
    assert defaults.format == "text"
    assert defaults.json is False
    assert defaults.keyword == "Closes"
    assert defaults.include_closed is False
    assert defaults.recursive is True

    explicit = parser.parse_args(
        [
            "pr-closes",
            "-R",
            "org/repo",
            "--issue",
            "1567",
            "--format",
            "markdown",
            "--json",
            "--keyword",
            "Resolves",
            "--include-closed",
            "--no-recursive",
        ]
    )
    assert explicit.repo == "org/repo"
    assert explicit.issue == 1567
    assert explicit.format == "markdown"
    assert explicit.json is True
    assert explicit.keyword == "Resolves"
    assert explicit.include_closed is True
    assert explicit.recursive is False


@pytest.mark.parametrize(
    ("cli_args", "expected_out", "expect_grandchild_queried"),
    [
        (
            ["pr-closes", "--issue", "1567"],
            "Closes #1567, Closes #1573, Closes #1574, Closes #1579\n",
            True,
        ),
        (
            ["pr-closes", "--issue", "1567", "--format", "markdown", "--keyword", "Fixes"],
            "Fixes #1567\nFixes #1573\nFixes #1574\nFixes #1579\n",
            True,
        ),
        (
            ["pr-closes", "--issue", "1567", "--include-closed", "--no-recursive"],
            "Closes #1567, Closes #1570, Closes #1573, Closes #1574\n",
            False,
        ),
    ],
)
def test_cmd_pr_closes_cli_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cli_args: list[str],
    expected_out: str,
    expect_grandchild_queried: bool,
) -> None:
    calls: list[tuple[int, str | None]] = []
    tree: dict[int, list[dict[str, Any] | None]] = {
        1567: [
            {
                "number": 1567,
                "state": "OPEN",
                "title": "Epic",
                "nodes": [
                    {"number": 1573, "state": "OPEN", "title": "Open child 1"},
                    {"number": 1570, "state": "CLOSED", "title": "Closed child"},
                    {"number": 1574, "state": "OPEN", "title": "Open child 2"},
                ],
                "hasNextPage": False,
                "endCursor": None,
            }
        ],
        1573: [
            {
                "number": 1573,
                "state": "OPEN",
                "title": "Open child 1",
                "nodes": [{"number": 1579, "state": "OPEN", "title": "Grandchild"}],
                "hasNextPage": False,
                "endCursor": None,
            }
        ],
        1574: [
            {
                "number": 1574,
                "state": "OPEN",
                "title": "Open child 2",
                "nodes": [],
                "hasNextPage": False,
                "endCursor": None,
            }
        ],
        1579: [
            {
                "number": 1579,
                "state": "OPEN",
                "title": "Grandchild",
                "nodes": [],
                "hasNextPage": False,
                "endCursor": None,
            }
        ],
    }

    monkeypatch.setattr(gh_board, "resolve_repo", lambda explicit="": explicit or "org/repo")
    monkeypatch.setattr(gh_board, "graphql", _make_fake_gql(tree, calls=calls))

    args = gh_board._build_parser().parse_args(cli_args)
    rc = gh_board.cmd_pr_closes(args)
    assert rc == 0
    assert capsys.readouterr().out == expected_out
    queried = {num for num, _ in calls}
    assert (1573 in queried) is expect_grandchild_queried


def test_cmd_pr_closes_cli_json_flag(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tree: dict[int, list[dict[str, Any] | None]] = {
        1567: [
            {
                "number": 1567,
                "state": "OPEN",
                "title": "Epic",
                "nodes": [
                    {"number": 1573, "state": "OPEN", "title": "Open child"},
                    {"number": 1570, "state": "CLOSED", "title": "Closed child"},
                ],
                "hasNextPage": False,
                "endCursor": None,
            }
        ],
        1573: [
            {
                "number": 1573,
                "state": "OPEN",
                "title": "Open child",
                "nodes": [],
                "hasNextPage": False,
                "endCursor": None,
            }
        ],
    }

    monkeypatch.setattr(gh_board, "resolve_repo", lambda explicit="": explicit or "org/repo")
    monkeypatch.setattr(gh_board, "graphql", _make_fake_gql(tree))

    args = gh_board._build_parser().parse_args(
        ["pr-closes", "-R", "org/repo", "--issue", "1567", "--json", "--keyword", "Resolves"]
    )
    rc = gh_board.cmd_pr_closes(args)
    assert rc == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload == {
        "repo": "org/repo",
        "issue": 1567,
        "issues": [1567, 1573],
        "open_sub_issues": [1573],
        "closed_sub_issues_skipped": [1570],
        "footer": "Resolves #1567, Resolves #1573",
        "lines": ["Resolves #1567", "Resolves #1573"],
    }
