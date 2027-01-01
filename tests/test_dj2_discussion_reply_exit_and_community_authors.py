"""Regression tests for DJ-2 #8562:
- Discussion reply guard & CLI propagate inner response.ok=False to top-level ok=False + exit 1.
- Ghost Hands `capture --hwnd owned-demo --json` exits 0 when captured=True and task_success=True,
  and exits non-zero on real capture failure.
- `discussion_sync.post_discussion_comment` permits automated airlocked replies to external-author
  community Discussions while keeping the Bucket-A airlock fail-closed on secrets/home paths.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.commands import discussion_reply_cmd, hands_cmd
from fractalpus.feedback import discussion_reply_guard, discussion_sync


def test_guarded_reply_propagates_inner_post_failure_to_top_level_ok_false() -> None:
    res = discussion_reply_guard.guarded_reply_discussion(
        discussion_number=8277,
        kind="status",
        body="Community update: fix verified and shipping.",
        repo="josh-p-dev/Fractalpus",
        existing_comments=(),
        post_fn=lambda **_kw: {"ok": False, "skipped": True, "reason": "api_error"},
    )
    assert res["ok"] is False
    assert res["response"]["ok"] is False


def test_guarded_reply_propagates_inner_edit_failure_to_top_level_ok_false() -> None:
    body = "Community update: fix verified and shipping."
    older_marked_body, _ = discussion_reply_guard.attach_auto_comment_marker(
        "Community update: fix verified and older.",
        discussion_number=8277,
        kind="status",
    )
    existing = [{"id": "DC_1", "body": older_marked_body}]
    res = discussion_reply_guard.guarded_reply_discussion(
        discussion_number=8277,
        kind="status",
        body=body,
        repo="josh-p-dev/Fractalpus",
        existing_comments=existing,
        edit_fn=lambda **_kw: {"ok": False, "error": "edit_failed"},
    )
    assert res["action"] == "edit"
    assert res["ok"] is False
    assert res["response"]["ok"] is False


def test_cmd_reply_discussion_exits_nonzero_on_inner_response_failure(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_result = {
        "ok": True,
        "action": "post",
        "marked_body": "Safe reply body",
        "response": {"ok": False, "reason": "post_failed"},
    }
    args = argparse.Namespace(
        discussion=8277,
        kind="status",
        body="Safe reply body",
        body_file=None,
        repo="josh-p-dev/Fractalpus",
        dry_run=False,
        as_json=True,
    )
    with patch.object(
        discussion_reply_cmd, "execute_reply_discussion", return_value=fake_result
    ):
        rc = discussion_reply_cmd.cmd_reply_discussion(args)
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert out["ok"] is False
    assert out["response"]["ok"] is False


def test_hands_capture_exits_zero_on_success_and_nonzero_on_failure() -> None:
    assert hands_cmd._hands_exit_code("capture", {"captured": True, "task_success": True}) == 0
    assert hands_cmd._hands_exit_code("capture", {"captured": False, "task_success": False}) == 1
    assert hands_cmd._hands_exit_code("capture", {"captured": True, "error": "partial_fail"}) == 1


def test_external_author_community_discussion_allowed_with_airlock(tmp_path: Path) -> None:
    fake_discussion = {
        "id": "D_8277",
        "number": 8277,
        "title": "Community feedback",
        "body": "Thanks for building this.",
        "closed": False,
        "authorAssociation": "NONE",
        "author": {"login": "community-user"},
        "comments": {"nodes": []},
    }
    with patch.object(
        discussion_sync, "fetch_discussion_by_number", return_value=fake_discussion
    ):
        res = discussion_sync.post_discussion_comment(
            repo_root=tmp_path,
            discussion_number=8277,
            body="Thank you for reporting this — fixed in the latest release.",
            kind="release-fix",
            repo_slug="josh-p-dev/Fractalpus",
            dry_run=True,
        )
    assert res["ok"] is True
    assert res.get("reason") != "non_owner_rejected"


def test_external_author_community_discussion_blocks_secret_and_home_path(
    tmp_path: Path,
) -> None:
    fake_discussion = {
        "id": "D_8277",
        "number": 8277,
        "title": "Community feedback",
        "body": "Thanks for building this.",
        "closed": False,
        "authorAssociation": "NONE",
        "author": {"login": "community-user"},
        "comments": {"nodes": []},
    }
    fake_secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    fake_home = "/Us" + "ers/alice/secret_notes.txt"

    # Bucket-A airlock validator MUST reject both fail-closed.
    with pytest.raises(discussion_reply_guard.DiscussionReplyAirlockError):
        discussion_reply_guard.validate_discussion_reply_airlock(
            f"Debug leak: {fake_secret}",
            repo_visibility="public",
        )
    with pytest.raises(discussion_reply_guard.DiscussionReplyAirlockError):
        discussion_reply_guard.validate_discussion_reply_airlock(
            f"Local path: {fake_home}",
            repo_visibility="public",
        )

    # And discussion_sync.post_discussion_comment MUST redact raw secret/home path.
    with patch.object(
        discussion_sync, "fetch_discussion_by_number", return_value=fake_discussion
    ):
        res_secret = discussion_sync.post_discussion_comment(
            repo_root=tmp_path,
            discussion_number=8277,
            body=f"Debug leak: {fake_secret}",
            kind="release-fix",
            repo_slug="josh-p-dev/Fractalpus",
            dry_run=True,
        )
        res_home = discussion_sync.post_discussion_comment(
            repo_root=tmp_path,
            discussion_number=8277,
            body=f"Local path: {fake_home}",
            kind="release-fix",
            repo_slug="josh-p-dev/Fractalpus",
            dry_run=True,
        )
    assert fake_secret not in json.dumps(res_secret)
    assert fake_home not in json.dumps(res_home)
