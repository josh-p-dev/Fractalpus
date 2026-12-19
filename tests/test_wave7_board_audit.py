"""Offline unit & E2E tests for `gh_board.py audit` board drift detection (Issue #104)."""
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

import fractalpus_cli  # noqa: E402
import gh_board  # noqa: E402

REF_NOW = dt.datetime(2026, 12, 19, 12, 0, 0, tzinfo=dt.timezone.utc)
FRESH_TS = "2026-12-19T10:00:00Z"  # 2h ago
BOUNDARY_TS = "2026-12-18T12:00:00Z"  # exactly 24h ago
STALE_TS = "2026-12-17T00:00:00Z"  # 60h ago


def _make_gh_mock(
    *,
    issues: list[dict[str, Any]] | None = None,
    open_prs: list[dict[str, Any]] | None = None,
    merged_prs: list[dict[str, Any]] | None = None,
):
    """Build an offline fake for `gh_board.run_gh` covering audit queries."""
    calls: list[list[str]] = []

    def _fake_run_gh(args: list[str], stdin_text: str | None = None) -> str:
        calls.append(list(args))
        if args[:2] == ["issue", "list"]:
            return json.dumps(issues if issues is not None else [])
        if args[:2] == ["pr", "list"] and "--state" in args:
            state = args[args.index("--state") + 1]
            if state == "open":
                return json.dumps(open_prs if open_prs is not None else [])
            if state == "merged":
                return json.dumps(merged_prs if merged_prs is not None else [])
        raise AssertionError(f"Unexpected gh command in offline audit test: {args!r}")

    return _fake_run_gh, calls


# ---------------------------------------------------------------------------
# 1. Pure helper: extract_closing_issue_refs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", set()),
        ("Fixes #42", {42}),
        ("CLOSES: #10", {10}),
        ("FiXeS #3, #4 and #5", {3, 4, 5}),
        ("Resolves: #7; #8 / #9 & #10", {7, 8, 9, 10}),
        ("closed acme/demo#42 and resolved acme/demo#99", {42, 99}),
        ("See #5 for background", set()),
        ("Part of Epic #10", set()),
        ("unfixes #9", set()),
        ("Related to #7", set()),
        ("Not fixing #8 today", set()),
        ("Closes #12, see #99. Also fixed acme/demo#15.", {12, 15}),
    ],
)
def test_extract_closing_issue_refs(text: str, expected: set[int]) -> None:
    assert gh_board.extract_closing_issue_refs(text) == expected


# ---------------------------------------------------------------------------
# 2. Pure helper: load_ops_shift_cards
# ---------------------------------------------------------------------------


def test_load_ops_shift_cards_missing_dir(tmp_path: Path) -> None:
    assert gh_board.load_ops_shift_cards(tmp_path / "does_not_exist") == []


def test_load_ops_shift_cards_tolerates_malformed_and_non_dict(tmp_path: Path) -> None:
    bad_json = tmp_path / "bad" / "pcp_card.json"
    bad_json.parent.mkdir(parents=True)
    bad_json.write_text("{not valid json", encoding="utf-8")

    list_json = tmp_path / "list_root" / "pcp_card.json"
    list_json.parent.mkdir(parents=True)
    list_json.write_text(json.dumps([{"ticket_issue": 1}]), encoding="utf-8")

    good_card = tmp_path / "good" / "pcp_card.json"
    good_card.parent.mkdir(parents=True)
    good_card.write_text(
        json.dumps(
            {
                "conversation_id": "cid-1",
                "slot": "l2_builder",
                "ticket_issue": "#104",
                "epic_issue": "102",
            }
        ),
        encoding="utf-8",
    )

    cards = gh_board.load_ops_shift_cards(tmp_path)
    assert len(cards) == 1
    card = cards[0]
    assert card["conversation_id"] == "cid-1"
    assert card["slot"] == "l2_builder"
    assert card["ticket_issue"] == 104
    assert card["epic_issue"] == 102
    assert card["status"] == "active"
    assert card["retired_utc"] == ""
    assert card["done_present"] is False
    assert card["is_terminal"] is False
    assert card["path"] == str(good_card)


def test_load_ops_shift_cards_retired_and_done_sibling(tmp_path: Path) -> None:
    # Card 1: retired via explicit status
    c1 = tmp_path / "c1" / "pcp_card.json"
    c1.parent.mkdir(parents=True)
    c1.write_text(json.dumps({"ticket_issue": 11, "status": "RETIRED"}), encoding="utf-8")

    # Card 2: retired via retired_utc only
    c2 = tmp_path / "c2" / "pcp_card.json"
    c2.parent.mkdir(parents=True)
    c2.write_text(
        json.dumps({"ticket_issue": "12", "retired_utc": "2026-12-18T10:00:00Z"}),
        encoding="utf-8",
    )

    # Card 3: sibling DONE.json with status
    c3 = tmp_path / "c3" / "pcp_card.json"
    c3.parent.mkdir(parents=True)
    c3.write_text(json.dumps({"ticket_issue": 13}), encoding="utf-8")
    (c3.parent / "DONE.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")

    # Card 4: sibling DONE.json malformed (still marks terminal via done_present)
    c4 = tmp_path / "c4" / "pcp_card.json"
    c4.parent.mkdir(parents=True)
    c4.write_text(json.dumps({"ticket_issue": 14}), encoding="utf-8")
    (c4.parent / "DONE.json").write_text("{broken", encoding="utf-8")

    # Card 5: invalid/bool ticket_issue becomes None
    c5 = tmp_path / "c5" / "pcp_card.json"
    c5.parent.mkdir(parents=True)
    c5.write_text(json.dumps({"ticket_issue": True, "epic_issue": 0}), encoding="utf-8")

    cards = {Path(c["path"]).parent.name: c for c in gh_board.load_ops_shift_cards(tmp_path)}
    assert set(cards.keys()) == {"c1", "c2", "c3", "c4", "c5"}

    assert cards["c1"]["status"] == "retired"
    assert cards["c1"]["is_terminal"] is True

    assert cards["c2"]["status"] == "retired"
    assert cards["c2"]["ticket_issue"] == 12
    assert cards["c2"]["is_terminal"] is True

    assert cards["c3"]["done_present"] is True
    assert cards["c3"]["status"] == "completed"
    assert cards["c3"]["is_terminal"] is True

    assert cards["c4"]["done_present"] is True
    assert cards["c4"]["status"] == "completed"
    assert cards["c4"]["is_terminal"] is True

    assert cards["c5"]["ticket_issue"] is None
    assert cards["c5"]["epic_issue"] is None
    assert cards["c5"]["is_terminal"] is False


# ---------------------------------------------------------------------------
# 3. analyze_board_drift: constants & individual finding classes
# ---------------------------------------------------------------------------


def test_constants_match_contract() -> None:
    assert gh_board.SEVERITY_ORDER == {"P0": 0, "P1": 1, "P2": 2}
    assert set(gh_board.FINDING_KINDS) == {
        "merged_pr_unclosed_issue",
        "status_conflict",
        "stale_in_progress",
        "orphan_sub_issue",
        "missing_level_label",
    }


def test_merged_pr_unclosed_issue_keyword_and_graphql_refs() -> None:
    issues = [
        {"number": 21, "title": "Keyword ref", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": "Epic #100"},
        {"number": 22, "title": "GraphQL ref", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": "Epic #100"},
        {"number": 23, "title": "Unreferenced", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": "Epic #100"},
    ]
    merged_prs = [
        {"number": 201, "title": "fix: ship first half", "body": "Fixes #21"},
        {"number": 202, "title": "fix: ship second half", "body": "Closes #21", "closingIssuesReferences": [{"number": 22}]},
    ]
    report = gh_board.analyze_board_drift(
        issues,
        merged_prs=merged_prs,
        now=REF_NOW,
        repo="acme/demo",
        strict=True,
    )
    assert report["strict_failed"] is True
    assert report["summary"]["by_severity"] == {"P0": 2, "P1": 0, "P2": 0}
    assert report["summary"]["by_kind"]["merged_pr_unclosed_issue"] == 2
    by_issue = {f["issue_number"]: f for f in report["findings"]}
    assert set(by_issue.keys()) == {21, 22}
    assert by_issue[21]["severity"] == "P0"
    assert "#201" in by_issue[21]["reason"] and "#202" in by_issue[21]["reason"]
    assert "gh issue close 21 -R acme/demo" in by_issue[21]["remediation"]
    assert "gh issue close 22 -R acme/demo" in by_issue[22]["remediation"]


def test_status_conflict_p0() -> None:
    issues = [
        {
            "number": 31,
            "title": "Dual status",
            "state": "OPEN",
            "labels": [{"name": "status:ready"}, {"name": "status:in-progress"}, {"name": "level:L1"}],
        },
        {
            "number": 32,
            "title": "Single status",
            "state": "OPEN",
            "labels": [{"name": "status:ready"}, {"name": "level:L1"}],
        },
    ]
    report = gh_board.analyze_board_drift(issues, now=REF_NOW, repo="acme/demo", strict=True)
    assert report["strict_failed"] is True
    assert len(report["findings"]) == 1
    f = report["findings"][0]
    assert f["severity"] == "P0"
    assert f["kind"] == "status_conflict"
    assert f["issue_number"] == 31
    assert "status:in-progress" in f["reason"] and "status:ready" in f["reason"]
    assert "fractalpus board transition -R acme/demo --issue 31" in f["remediation"]


def test_stale_in_progress_matrix() -> None:
    issues = [
        {
            "number": 41,
            "title": "Terminal card",
            "state": "OPEN",
            "labels": [{"name": "status:in-progress"}, {"name": "level:L2"}],
            "body": "Epic #100",
            "updatedAt": FRESH_TS,
        },
        {
            "number": 42,
            "title": "Missing card",
            "state": "OPEN",
            "labels": [{"name": "status:in-progress"}, {"name": "level:L2"}],
            "body": "Epic #100",
            "updatedAt": FRESH_TS,
        },
        {
            "number": 43,
            "title": "Active card fresh",
            "state": "OPEN",
            "labels": [{"name": "status:in-progress"}, {"name": "level:L2"}],
            "body": "Epic #100",
            "updatedAt": FRESH_TS,
        },
        {
            "number": 44,
            "title": "Active card stale with open PR",
            "state": "OPEN",
            "labels": [{"name": "status:in-progress"}, {"name": "level:L2"}],
            "body": "Epic #100",
            "updatedAt": STALE_TS,
        },
        {
            "number": 45,
            "title": "Active card stale no PR",
            "state": "OPEN",
            "labels": [{"name": "status:in-progress"}, {"name": "level:L2"}],
            "body": "Epic #100",
            "updatedAt": STALE_TS,
        },
    ]
    shift_cards = [
        {"ticket_issue": 41, "status": "retired", "is_terminal": True},
        {"ticket_issue": 41, "status": "completed", "is_terminal": True},
        {"ticket_issue": 43, "status": "active", "is_terminal": False},
        {"ticket_issue": 44, "status": "active", "is_terminal": False},
        {"ticket_issue": 45, "status": "active", "is_terminal": False},
    ]
    open_prs = [{"number": 301, "title": "wip: fix #44", "body": ""}]

    with_ops = gh_board.analyze_board_drift(
        issues,
        open_prs=open_prs,
        shift_cards=shift_cards,
        ops_dir_provided=True,
        stale_hours=24,
        now=REF_NOW,
        repo="acme/demo",
        strict=True,
    )
    by_num = {f["issue_number"]: f for f in with_ops["findings"]}
    assert set(by_num.keys()) == {41, 42, 45}
    assert by_num[41]["severity"] == "P0"
    assert by_num[41]["kind"] == "stale_in_progress"
    assert "fractalpus board transition -R acme/demo --issue 41" in by_num[41]["remediation"]
    assert by_num[42]["severity"] == "P1"
    assert by_num[42]["kind"] == "stale_in_progress"
    assert by_num[45]["severity"] == "P1"
    assert by_num[45]["kind"] == "stale_in_progress"

    # Without ops_dir: only stale without open PR is flagged; boundary (== stale_hours) is NOT flagged.
    no_ops_issues = [
        {
            "number": 51,
            "title": "Stale no PR",
            "state": "OPEN",
            "labels": [{"name": "status:in-progress"}, {"name": "level:L2"}],
            "body": "Epic #100",
            "updatedAt": STALE_TS,
        },
        {
            "number": 52,
            "title": "Stale with open PR",
            "state": "OPEN",
            "labels": [{"name": "status:in-progress"}, {"name": "level:L2"}],
            "body": "Epic #100",
            "updatedAt": STALE_TS,
        },
        {
            "number": 53,
            "title": "Fresh",
            "state": "OPEN",
            "labels": [{"name": "status:in-progress"}, {"name": "level:L2"}],
            "body": "Epic #100",
            "updatedAt": FRESH_TS,
        },
        {
            "number": 54,
            "title": "Exact boundary",
            "state": "OPEN",
            "labels": [{"name": "status:in-progress"}, {"name": "level:L2"}],
            "body": "Epic #100",
            "updatedAt": BOUNDARY_TS,
        },
    ]
    no_ops = gh_board.analyze_board_drift(
        no_ops_issues,
        open_prs=[{"number": 302, "title": "Draft", "body": "Fixes #52"}],
        ops_dir_provided=False,
        stale_hours=24,
        now=REF_NOW,
        repo="acme/demo",
        strict=True,
    )
    assert len(no_ops["findings"]) == 1
    assert no_ops["findings"][0]["issue_number"] == 51
    assert no_ops["findings"][0]["severity"] == "P1"
    assert no_ops["strict_failed"] is False


def test_orphan_sub_issue_detection() -> None:
    issues = [
        {"number": 61, "title": "Orphan L2", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": "Just a task"},
        {"number": 62, "title": "Has parent_issue", "state": "OPEN", "labels": [{"name": "level:L2"}], "parent_issue": 102},
        {"number": 63, "title": "Has parent dict", "state": "OPEN", "labels": [{"name": "level:L2"}], "parent": {"number": 102}},
        {"number": 64, "title": "Has parentIssue dict", "state": "OPEN", "labels": [{"name": "level:L2"}], "parentIssue": {"number": 102}},
        {"number": 65, "title": "Epic ref in body", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": "Epic #102"},
        {"number": 66, "title": "Part of ref", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": "Part of #102"},
        {"number": 67, "title": "Parent colon ref", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": "Parent: #102"},
        {"number": 68, "title": "L2 Epic itself", "state": "OPEN", "labels": [{"name": "level:L2"}, {"name": "type:epic"}], "body": ""},
    ]
    report = gh_board.analyze_board_drift(issues, now=REF_NOW, repo="acme/demo")
    assert len(report["findings"]) == 1
    f = report["findings"][0]
    assert f["severity"] == "P1"
    assert f["kind"] == "orphan_sub_issue"
    assert f["issue_number"] == 61
    assert "fractalpus board link -R acme/demo" in f["remediation"]


def test_missing_level_label_detection() -> None:
    issues = [
        {"number": 71, "title": "Plain issue", "state": "OPEN", "labels": [{"name": "type:bug"}]},
        {"number": 72, "title": "Epic no level", "state": "OPEN", "labels": [{"name": "type:epic"}]},
        {"number": 73, "title": "Has L1", "state": "OPEN", "labels": [{"name": "level:L1"}]},
        {"number": 74, "title": "Has L2", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": "Epic #72"},
        {"number": 75, "title": "Has L3", "state": "OPEN", "labels": [{"name": "level:L3"}]},
    ]
    report = gh_board.analyze_board_drift(issues, now=REF_NOW, repo="acme/demo")
    assert len(report["findings"]) == 1
    f = report["findings"][0]
    assert f["severity"] == "P2"
    assert f["kind"] == "missing_level_label"
    assert f["issue_number"] == 71
    assert "gh issue edit 71 -R acme/demo --add-label level:L2" in f["remediation"]


# ---------------------------------------------------------------------------
# 4. Closed issues ignored & deterministic ordering
# ---------------------------------------------------------------------------


def test_closed_issues_ignored_and_deterministic_ordering() -> None:
    issues = [
        {"number": 99, "title": "Already closed", "state": "CLOSED", "labels": [{"name": "status:ready"}, {"name": "status:in-progress"}]},
        {"number": 10, "title": "Missing level b", "state": "OPEN", "labels": [{"name": "type:bug"}]},
        {"number": 2, "title": "Missing level a", "state": "OPEN", "labels": [{"name": "type:bug"}]},
        {"number": 8, "title": "Orphan L2", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": ""},
        {"number": 5, "title": "Conflict", "state": "OPEN", "labels": [{"name": "status:ready"}, {"name": "status:blocked"}, {"name": "level:L1"}]},
        {"number": 7, "title": "Merged unclosed", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": "Epic #1"},
    ]
    merged_prs = [{"number": 400, "title": "fix: #7", "body": "Closes #7"}]
    report = gh_board.analyze_board_drift(issues, merged_prs=merged_prs, now=REF_NOW, repo="acme/demo")
    assert report["summary"]["open_issues_checked"] == 5
    keys = [(f["severity"], f["kind"], f["issue_number"]) for f in report["findings"]]
    assert keys == [
        ("P0", "merged_pr_unclosed_issue", 7),
        ("P0", "status_conflict", 5),
        ("P1", "orphan_sub_issue", 8),
        ("P2", "missing_level_label", 2),
        ("P2", "missing_level_label", 10),
    ]


# ---------------------------------------------------------------------------
# 5. Markdown rendering
# ---------------------------------------------------------------------------


def test_render_board_audit_markdown_clean_and_grouped() -> None:
    clean = gh_board.analyze_board_drift(
        [{"number": 1, "title": "Epic", "state": "OPEN", "labels": [{"name": "type:epic"}, {"name": "level:L1"}]}],
        now=REF_NOW,
        repo="acme/demo",
    )
    clean_md = gh_board.render_board_audit_markdown(clean)
    assert "# Board Drift Audit" in clean_md
    assert "No board drift detected." in clean_md

    dirty = gh_board.analyze_board_drift(
        [
            {"number": 1, "title": "Merged unclosed", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": "Epic #9"},
            {"number": 2, "title": "Stale retired", "state": "OPEN", "labels": [{"name": "status:in-progress"}, {"name": "level:L2"}], "body": "Epic #9"},
            {"number": 3, "title": "Orphan L2", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": ""},
            {"number": 4, "title": "Plain issue", "state": "OPEN", "labels": [{"name": "type:bug"}]},
        ],
        merged_prs=[{"number": 88, "title": "fix", "body": "Fixes #1"}],
        shift_cards=[{"ticket_issue": 2, "status": "retired", "is_terminal": True}],
        ops_dir_provided=True,
        now=REF_NOW,
        repo="acme/demo",
        strict=True,
    )
    md = gh_board.render_board_audit_markdown(dirty)
    assert "## P0 (2)" in md
    assert "## P1 (1)" in md
    assert "## P2 (1)" in md
    assert "`gh issue close 1 -R acme/demo" in md
    assert "`fractalpus board transition -R acme/demo --issue 2" in md
    assert "STRICT GATE FAILED" in md


# ---------------------------------------------------------------------------
# 6. CLI E2E: gh_board.main(["audit", ...]) & fractalpus board audit
# ---------------------------------------------------------------------------


def test_cli_audit_json_and_markdown_outputs(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    card_path = tmp_path / "l2_done" / "pcp_card.json"
    card_path.parent.mkdir(parents=True)
    card_path.write_text(json.dumps({"ticket_issue": 10, "status": "retired"}), encoding="utf-8")

    fake_run_gh, calls = _make_gh_mock(
        issues=[
            {
                "number": 10,
                "title": "Drifted task",
                "state": "OPEN",
                "labels": [{"name": "status:in-progress"}, {"name": "level:L2"}],
                "body": "Epic #100",
                "updatedAt": FRESH_TS,
            }
        ],
        open_prs=[],
        merged_prs=[],
    )
    monkeypatch.setattr(gh_board, "run_gh", fake_run_gh)

    # JSON output, non-strict returns 0 even with P0
    rc_json = gh_board.main(["audit", "--repo", "acme/demo", "--ops-dir", str(tmp_path), "--json"])
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["repo"] == "acme/demo"
    assert payload["ops_dir_provided"] is True
    assert payload["summary"]["shift_cards_checked"] == 1
    assert payload["summary"]["by_severity"] == {"P0": 1, "P1": 0, "P2": 0}
    assert payload["strict_failed"] is False
    assert payload["findings"][0]["kind"] == "stale_in_progress"
    assert len(calls) == 3

    # Markdown output default
    rc_md = gh_board.main(["audit", "--repo", "acme/demo", "--ops-dir", str(tmp_path)])
    assert rc_md == 0
    out_md = capsys.readouterr().out
    assert "# Board Drift Audit — `acme/demo`" in out_md
    assert "## P0 (1)" in out_md
    assert "fractalpus board transition -R acme/demo --issue 10" in out_md


def test_cli_audit_strict_exit_codes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # P0 present -> exit 1 under --strict
    fake_p0, _ = _make_gh_mock(
        issues=[{"number": 1, "title": "Conflict", "state": "OPEN", "labels": [{"name": "status:ready"}, {"name": "status:in-progress"}, {"name": "level:L1"}]}],
    )
    monkeypatch.setattr(gh_board, "run_gh", fake_p0)
    assert gh_board.main(["audit", "--repo", "acme/demo", "--strict", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["strict_failed"] is True

    # Only P1/P2 -> exit 0 under --strict
    fake_p1_p2, _ = _make_gh_mock(
        issues=[
            {"number": 2, "title": "Orphan L2", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": ""},
            {"number": 3, "title": "Missing level", "state": "OPEN", "labels": [{"name": "type:bug"}]},
        ],
    )
    monkeypatch.setattr(gh_board, "run_gh", fake_p1_p2)
    assert gh_board.main(["audit", "--repo", "acme/demo", "--strict", "--json"]) == 0
    p12_payload = json.loads(capsys.readouterr().out)
    assert p12_payload["summary"]["by_severity"] == {"P0": 0, "P1": 1, "P2": 1}
    assert p12_payload["strict_failed"] is False

    # Clean board -> exit 0 under --strict
    fake_clean, _ = _make_gh_mock(
        issues=[{"number": 4, "title": "Epic", "state": "OPEN", "labels": [{"name": "type:epic"}, {"name": "level:L1"}]}],
    )
    monkeypatch.setattr(gh_board, "run_gh", fake_clean)
    assert gh_board.main(["audit", "--repo", "acme/demo", "--strict"]) == 0
    assert "No board drift detected." in capsys.readouterr().out


def test_cli_audit_rejects_negative_stale_hours(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_clean, calls = _make_gh_mock()
    monkeypatch.setattr(gh_board, "run_gh", fake_clean)
    with pytest.raises(ValueError, match="stale-hours"):
        gh_board.main(["audit", "--repo", "acme/demo", "--stale-hours", "-5"])
    assert calls == []


def test_fractalpus_cli_forwards_board_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[list[str]] = []
    real_loader = fractalpus_cli._load_script_module

    def _fake_board_main(argv: list[str]) -> int:
        captured.append(list(argv))
        return 0

    def _fake_load_script_module(name: str) -> Any:
        if name == "gh_board":
            return SimpleNamespace(main=_fake_board_main)
        return real_loader(name)

    monkeypatch.setattr(fractalpus_cli, "_load_script_module", _fake_load_script_module)
    rc = fractalpus_cli.main(["board", "audit", "--repo", "acme/demo", "--strict", "--json"])
    assert rc == 0
    assert captured == [["audit", "--repo", "acme/demo", "--strict", "--json"]]
