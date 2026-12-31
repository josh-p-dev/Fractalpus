"""P0 tests for UV-3 (#6899): board discussion close-loop hooks and CLI subcommands."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fractalpus.board_cells import cli as board_cli
from fractalpus.feedback import discussion_closeout_hook as hook
from fractalpus.feedback import discussion_sync


def _make_gh_issues_runner(issues: list[dict[str, object]]):
    def _runner(cmd, **kwargs):
        if "issue" in cmd and "list" in cmd:
            return SimpleNamespace(returncode=0, stdout=json.dumps(issues), stderr="")
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    return _runner


def test_are_all_linked_issues_closed_empty_fails_closed() -> None:
    all_closed, open_nums = hook.are_all_linked_issues_closed([])
    assert all_closed is False
    assert open_nums == []


def test_are_all_linked_issues_closed_mixed_and_closed() -> None:
    all_closed, open_nums = hook.are_all_linked_issues_closed([
        {"number": 10, "state": "CLOSED"},
        {"number": 11, "state": "OPEN"},
    ])
    assert all_closed is False
    assert open_nums == [11]

    all_closed2, open_nums2 = hook.are_all_linked_issues_closed([
        {"number": 10, "state": "CLOSED"},
        {"number": 11, "state": "CLOSED"},
    ])
    assert all_closed2 is True
    assert open_nums2 == []


def test_handle_board_create_posts_tracking_plan_with_epic_dedup_key(
    tmp_path: Path, monkeypatch
) -> None:
    calls: list[dict[str, object]] = []

    def _fake_post(**kwargs):
        calls.append(kwargs)
        return {"ok": True, "discussion_number": kwargs["discussion_number"]}

    monkeypatch.setattr(discussion_sync, "post_discussion_comment", _fake_post)

    res = hook.handle_board_create_discussion_hook(
        repo_root=tmp_path,
        repo_slug="owner/repo",
        discussion_numbers=[42, 42],
        issue_number=101,
        epic_number=90,
        title="Fix widget sync",
    )
    assert len(res) == 1
    assert len(calls) == 1
    assert calls[0]["kind"] == "tracking_plan"
    assert calls[0]["dedup_key"] == "epic-90"
    assert "Tracking Plan" in str(calls[0]["body"])
    assert "#90" in str(calls[0]["body"])
    assert "#101" in str(calls[0]["body"])


def test_handle_board_close_does_not_auto_close_when_open_issue_remains(
    tmp_path: Path, monkeypatch
) -> None:
    posted: list[dict[str, object]] = []
    closed_calls: list[dict[str, object]] = []

    def _fake_post(**kwargs):
        posted.append(kwargs)
        return {"ok": True, "discussion_number": kwargs["discussion_number"]}

    def _fake_close(**kwargs):
        closed_calls.append(kwargs)
        return {"ok": True, "closed": True}

    monkeypatch.setattr(discussion_sync, "post_discussion_comment", _fake_post)
    monkeypatch.setattr(discussion_sync, "close_discussion", _fake_close, raising=False)

    runner = _make_gh_issues_runner([
        {"number": 101, "state": "CLOSED", "body": "Origin-Discussion: #42"},
        {"number": 102, "state": "OPEN", "body": "Origin-Discussion: #42"},
    ])
    res = hook.handle_board_close_discussion_hook(
        repo_root=tmp_path,
        repo_slug="owner/repo",
        discussion_numbers=[42],
        issue_number=101,
        pr_numbers=(555,),
        merge_shas=("abc1234",),
        release_tag="v1.2.3",
        summary="Fixed race condition.",
        runner=runner,
    )
    assert len(res) == 1
    assert res[0]["auto_closed"] is False
    assert res[0]["open_linked_issues"] == [102]
    assert len(posted) == 1
    assert posted[0]["kind"] == "closeout"
    assert posted[0]["dedup_key"] == "close-101"
    assert "Bug Fixed / Feature Shipped" in str(posted[0]["body"])
    assert closed_calls == []


def test_handle_board_close_auto_closes_when_all_closed_and_released(
    tmp_path: Path, monkeypatch
) -> None:
    posted: list[dict[str, object]] = []
    closed_calls: list[dict[str, object]] = []

    def _fake_post(**kwargs):
        posted.append(kwargs)
        return {"ok": True, "discussion_number": kwargs["discussion_number"]}

    def _fake_close(**kwargs):
        closed_calls.append(kwargs)
        return {"ok": True, "closed": True}

    monkeypatch.setattr(discussion_sync, "post_discussion_comment", _fake_post)
    monkeypatch.setattr(discussion_sync, "close_discussion", _fake_close, raising=False)

    runner = _make_gh_issues_runner([
        {"number": 101, "state": "CLOSED", "body": "Origin-Discussion: #42"},
        {"number": 102, "state": "CLOSED", "body": "Origin-Discussion: #42"},
        {"number": 999, "state": "OPEN", "body": "Mentions Discussion #42 loosely"},
    ])
    res = hook.handle_board_close_discussion_hook(
        repo_root=tmp_path,
        repo_slug="owner/repo",
        discussion_numbers=[42],
        issue_number=102,
        pr_numbers=(556,),
        merge_shas=("def5678",),
        release_tag="v1.2.4",
        summary="Shipped final fix.",
        runner=runner,
    )
    assert res[0]["auto_closed"] is True
    assert res[0]["linked_issues_count"] == 2
    assert len(posted) == 2
    assert posted[1]["kind"] == "final_closeout"
    assert posted[1]["dedup_key"] == "all-shipped-42-v1.2.4"
    assert "All Items Shipped" in str(posted[1]["body"])
    assert len(closed_calls) == 1
    assert closed_calls[0]["reason"] == "RESOLVED"


def test_handle_release_closeout_discussion(tmp_path: Path, monkeypatch) -> None:
    posted: list[dict[str, object]] = []
    closed_calls: list[dict[str, object]] = []

    monkeypatch.setattr(
        discussion_sync,
        "post_discussion_comment",
        lambda **kwargs: (posted.append(kwargs) or {"ok": True}),
    )
    monkeypatch.setattr(
        discussion_sync,
        "close_discussion",
        lambda **kwargs: (closed_calls.append(kwargs) or {"ok": True}),
        raising=False,
    )
    runner = _make_gh_issues_runner([
        {"number": 101, "state": "CLOSED", "body": "Origin-Discussion: #77"},
    ])
    res = hook.handle_release_closeout_discussion(
        repo_root=tmp_path,
        repo_slug="owner/repo",
        discussion_number=77,
        release_tag="v2.0.0",
        runner=runner,
    )
    assert res["ok"] is True
    assert res["auto_closed"] is True
    assert posted[0]["kind"] == "final_closeout"
    assert closed_calls[0]["reason"] == "RESOLVED"


def test_cli_close_and_dedup_discussion_parser_and_handlers(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    ap = board_cli._build_parser()
    args_close = ap.parse_args([
        "close-discussion",
        "--discussion", "42",
        "--release", "v1.5.0",
        "--repo", "owner/repo",
        "--repo-root", str(tmp_path),
        "--dry-run",
    ])
    assert args_close.func is board_cli.cmd_close_discussion

    monkeypatch.setattr(
        hook,
        "handle_release_closeout_discussion",
        lambda **kwargs: {"ok": True, "auto_closed": True, "dry_run": kwargs["dry_run"]},
    )
    assert board_cli.main([
        "close-discussion",
        "--discussion", "42",
        "--release", "v1.5.0",
        "--repo", "owner/repo",
        "--repo-root", str(tmp_path),
        "--dry-run",
    ]) == 0
    out_close = json.loads(capsys.readouterr().out.strip())
    assert out_close["ok"] is True
    assert out_close["dry_run"] is True

    args_dedup = ap.parse_args([
        "dedup-discussion",
        "--discussion", "42",
        "--repo", "owner/repo",
        "--repo-root", str(tmp_path),
        "--dry-run",
    ])
    assert args_dedup.func is board_cli.cmd_dedup_discussion

    monkeypatch.setattr(
        discussion_sync,
        "deduplicate_discussion_comments",
        lambda **kwargs: {"ok": True, "removed": 2, "dry_run": kwargs["dry_run"]},
        raising=False,
    )
    assert board_cli.main([
        "dedup-discussion",
        "--discussion", "42",
        "--repo", "owner/repo",
        "--repo-root", str(tmp_path),
        "--dry-run",
    ]) == 0
    out_dedup = json.loads(capsys.readouterr().out.strip())
    assert out_dedup["ok"] is True
    assert out_dedup["removed"] == 2
