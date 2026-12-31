"""Regression tests for UV-1 (#6896): zero cross-repo discussion spam and remote dedup."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.heartbeat_cells import feedback_intake_cell
from fractalpus.feedback import discussion_sync as ds
from fractalpus.security.prompt_injection_firewall import (
    SOLE_FOUNDER_ASSOCIATION,
    SOLE_FOUNDER_LOGIN,
)


def _proc(stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["gh"], returncode=returncode, stdout=stdout, stderr="")


def _discussion_payload(
    *,
    number: int = 42,
    discussion_id: str = "D_kwDO1234",
    login: str = SOLE_FOUNDER_LOGIN,
    assoc: str = SOLE_FOUNDER_ASSOCIATION,
    closed: bool = False,
    comments: list[dict[str, Any]] | None = None,
) -> str:
    return json.dumps(
        {
            "data": {
                "repository": {
                    "discussion": {
                        "id": discussion_id,
                        "number": number,
                        "url": f"https://github.com/acme/demo/discussions/{number}",
                        "title": "Demo discussion",
                        "body": "Body text",
                        "closed": closed,
                        "authorAssociation": assoc,
                        "author": {"login": login},
                        "comments": {"nodes": list(comments or ())},
                    }
                }
            }
        }
    )


def test_sync_discussions_missing_repo_slug_fails_closed(tmp_path: Path) -> None:
    res = ds.sync_discussions(repo_root=tmp_path, dry_run=False)
    assert res["ok"] is False
    assert res["skipped"] is True
    assert res["reason"] == "missing_repo_slug"
    assert res["repo_slug"] == ""


def test_sync_discussions_resolves_other_repo_slug_without_fallback(tmp_path: Path) -> None:
    cfg_dir = tmp_path / ".ops"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "fractalpus.json").write_text(
        json.dumps({"github": {"repo": "acme/other-repo"}}),
        encoding="utf-8",
    )
    seen_slugs: list[str] = []

    def fake_fetcher(slug: str, limit: int = 25) -> list[dict[str, Any]]:
        seen_slugs.append(slug)
        return []

    res = ds.sync_discussions(repo_root=tmp_path, fetcher=fake_fetcher, dry_run=True)
    assert res["ok"] is True
    assert res["repo_slug"] == "acme/other-repo"
    assert seen_slugs == ["acme/other-repo"]


def test_feedback_intake_cell_disables_auto_comment_intake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def fake_ingest(**kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "ingested": 0}

    def fake_sync(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"ok": True, "accepted_count": 0}

    monkeypatch.setattr(feedback_intake_cell, "ingest_discussions", fake_ingest)
    monkeypatch.setattr(feedback_intake_cell.discussion_sync, "sync_discussions", fake_sync)

    res = feedback_intake_cell.run_feedback_intake_tick(
        repo_root=tmp_path,
        dry_run=True,
        fetcher=lambda slug, limit=25: [],
    )
    assert res["ok"] is True
    assert captured["auto_comment_intake"] is False
    assert captured["repo_slug"] is None


def test_post_discussion_comment_remote_dedup_structured_marker(tmp_path: Path) -> None:
    marker = ds.format_receipt_marker("intake", "42:intake:intake:42")
    calls: list[list[str]] = []

    def runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return _proc(
            _discussion_payload(
                comments=[
                    {
                        "id": "DC_1",
                        "url": "https://github.com/acme/demo/discussions/42#comment-1",
                        "body": f"Receipt\n\n{marker}",
                        "createdAt": "2026-01-01T00:00:00Z",
                        "authorAssociation": SOLE_FOUNDER_ASSOCIATION,
                        "author": {"login": SOLE_FOUNDER_LOGIN},
                    }
                ]
            )
        )

    res = ds.post_discussion_comment(
        repo_root=tmp_path,
        repo_slug="acme/demo",
        discussion_number=42,
        body="Intake acknowledged.\n- Summary: test",
        kind="intake",
        dedup_key="intake:42",
        runner=runner,
    )
    assert res["ok"] is True
    assert res["skipped"] is True
    assert res["reason"] == "remote_duplicate"
    assert len(calls) == 1  # fetch only, never addDiscussionComment


def test_post_discussion_comment_remote_dedup_legacy_intake_text(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return _proc(
            _discussion_payload(
                comments=[
                    {
                        "id": "DC_legacy",
                        "url": "https://github.com/acme/demo/discussions/42#comment-legacy",
                        "body": "Intake acknowledged.\n- Summary: old bot",
                        "createdAt": "2026-01-01T00:00:00Z",
                        "authorAssociation": SOLE_FOUNDER_ASSOCIATION,
                        "author": {"login": SOLE_FOUNDER_LOGIN},
                    }
                ]
            )
        )

    res = ds.post_discussion_comment(
        repo_root=tmp_path,
        repo_slug="acme/demo",
        discussion_number=42,
        body="Intake acknowledged.\n- Summary: new bot",
        kind="intake",
        dedup_key="other-key",
        runner=runner,
    )
    assert res["ok"] is True
    assert res["skipped"] is True
    assert res["reason"] == "remote_duplicate"
    assert len(calls) == 1


def test_delete_discussion_comment_fail_closed_and_dry_run(tmp_path: Path) -> None:
    rejected = ds.delete_discussion_comment(
        repo_root=tmp_path,
        comment_id="DC_9",
        author_login="stranger",
        author_association="NONE",
    )
    assert rejected["ok"] is False
    assert rejected["skipped"] is True
    assert rejected["reason"] == "non_owner_rejected"

    dry = ds.delete_discussion_comment(
        repo_root=tmp_path,
        comment_id="DC_9",
        author_login=SOLE_FOUNDER_LOGIN,
        author_association=SOLE_FOUNDER_ASSOCIATION,
        dry_run=True,
    )
    assert dry["ok"] is True
    assert dry["dry_run"] is True


def test_deduplicate_discussion_comments_dry_run_keeps_first(tmp_path: Path) -> None:
    comments = [
        {
            "id": "DC_1",
            "body": "Intake acknowledged.\n- Summary: first",
            "authorAssociation": SOLE_FOUNDER_ASSOCIATION,
            "author": {"login": SOLE_FOUNDER_LOGIN},
        },
        {
            "id": "DC_2",
            "body": "Intake acknowledged.\n- Summary: dup",
            "authorAssociation": SOLE_FOUNDER_ASSOCIATION,
            "author": {"login": SOLE_FOUNDER_LOGIN},
        },
        {
            "id": "DC_3",
            "body": "Intake acknowledged.\n- Summary: outsider",
            "authorAssociation": "NONE",
            "author": {"login": "other-user"},
        },
    ]

    def runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _proc(_discussion_payload(comments=comments))

    res = ds.deduplicate_discussion_comments(
        repo_root=tmp_path,
        repo_slug="acme/demo",
        discussion_number=42,
        runner=runner,
        dry_run=True,
    )
    assert res["ok"] is True
    assert res["dry_run"] is True
    assert res["deleted_count"] == 1
    assert res["deleted"][0]["comment_id"] == "DC_2"
    assert "DC_1" in res["kept"]
    assert "DC_3" in res["kept"]


def test_close_discussion_already_closed_and_non_owner(tmp_path: Path) -> None:
    def closed_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _proc(_discussion_payload(closed=True))

    already = ds.close_discussion(
        repo_root=tmp_path,
        repo_slug="acme/demo",
        discussion_number=42,
        reason="RESOLVED",
        runner=closed_runner,
    )
    assert already["ok"] is True
    assert already["skipped"] is True
    assert already["reason"] == "already_closed"

    rejected = ds.close_discussion(
        repo_root=tmp_path,
        repo_slug="acme/demo",
        discussion_number=42,
        discussion_id="D_1",
        author_login="stranger",
        author_association="NONE",
    )
    assert rejected["ok"] is False
    assert rejected["skipped"] is True
    assert rejected["reason"] == "non_owner_rejected"


def test_close_discussion_mutation_uses_valid_enum_name() -> None:
    assert "DiscussionCloseReason!" in ds._CLOSE_DISCUSSION_MUTATION
    assert "DiscussionClosedReason" not in ds._CLOSE_DISCUSSION_MUTATION
