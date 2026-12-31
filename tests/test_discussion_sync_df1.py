"""Behavioral tests for DF-1 discussion_sync and discussion_ingestor wiring."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fractalpus.feedback.discussion_ingestor import ingest_discussions
from fractalpus.feedback.discussion_sync import (
    DEFAULT_REPO_SLUG,
    SYNC_STATE_RELPATH,
    extract_origin_discussion_numbers,
    fetch_discussion_by_number,
    fetch_owner_open_discussions,
    format_closeout_comment,
    format_intake_comment,
    is_sole_founder_discussion,
    load_sync_state,
    post_discussion_comment,
    sanitize_discussion_comment_body,
    save_sync_state,
    sync_discussions,
)


def _ok_proc(payload: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")


def test_is_sole_founder_discussion_strict_fail_closed() -> None:
    assert is_sole_founder_discussion("josh-p-dev", "OWNER") is True
    assert is_sole_founder_discussion("josh-p-dev", "MEMBER") is False
    assert is_sole_founder_discussion("josh-p-dev", "COLLABORATOR") is False
    assert is_sole_founder_discussion("other-user", "OWNER") is False
    assert is_sole_founder_discussion(None, "OWNER") is False
    assert is_sole_founder_discussion("josh-p-dev", None) is False
    assert is_sole_founder_discussion("Josh-P-Dev", "OWNER") is False


def test_extract_origin_discussion_numbers() -> None:
    text = "Origin-Discussion: #42\nAlso see discussion: #7 and ORIGIN-DISCUSSION: #42."
    assert extract_origin_discussion_numbers(text) == [42, 7]
    assert extract_origin_discussion_numbers(None) == []
    assert extract_origin_discussion_numbers("No refs here") == []


def test_sanitize_discussion_comment_body_redacts_synthetic_secrets_and_paths() -> None:
    fake_win = "C:" + "\\" + "Users" + "\\" + "alice" + "\\" + "secret.txt"
    fake_mac = "/" + "Users" + "/" + "alice" + "/" + "notes.md"
    fake_linux = "/" + "home" + "/" + "bob" + "/" + "notes.md"
    fake_sk = "sk-" + "abcdefghijklmno12345"
    fake_ghp = "ghp_" + "1234567890abcdef123456"
    raw = f"win={fake_win} mac={fake_mac} linux={fake_linux} tok1={fake_sk} tok2={fake_ghp}"
    cleaned = sanitize_discussion_comment_body(raw)
    assert "alice" not in cleaned
    assert "bob" not in cleaned
    assert fake_sk not in cleaned
    assert fake_ghp not in cleaned
    assert "[REDACTED_PATH]" in cleaned
    assert "[REDACTED_API_KEY]" in cleaned


def test_save_and_load_sync_state_atomic(tmp_path: Path) -> None:
    path = save_sync_state(
        tmp_path,
        {
            "comments_posted": {"12:intake:k1": {"comment_id": "C_1"}},
            "synced_discussions": {"12": {"discussion_number": 12}},
        },
    )
    assert path == tmp_path / SYNC_STATE_RELPATH
    loaded = load_sync_state(tmp_path)
    assert loaded["comments_posted"]["12:intake:k1"]["comment_id"] == "C_1"
    assert loaded["synced_discussions"]["12"]["discussion_number"] == 12


def test_fetch_discussion_by_number_and_owner_open_discussions() -> None:
    single_payload = {
        "data": {
            "repository": {
                "discussion": {
                    "id": "D_1",
                    "number": 10,
                    "url": "https://github.com/josh-p-dev/Fractalpus/discussions/10",
                    "title": "Idea",
                    "body": "Body",
                    "closed": False,
                    "authorAssociation": "OWNER",
                    "author": {"login": "josh-p-dev"},
                }
            }
        }
    }
    node = fetch_discussion_by_number(
        DEFAULT_REPO_SLUG,
        10,
        runner=lambda *a, **kw: _ok_proc(single_payload),
    )
    assert node is not None
    assert node["number"] == 10

    list_payload = {
        "data": {
            "repository": {
                "discussions": {
                    "nodes": [
                        {
                            "id": "D_1",
                            "number": 10,
                            "closed": False,
                            "authorAssociation": "OWNER",
                            "author": {"login": "josh-p-dev"},
                        },
                        {
                            "id": "D_2",
                            "number": 11,
                            "closed": True,
                            "authorAssociation": "OWNER",
                            "author": {"login": "josh-p-dev"},
                        },
                        {
                            "id": "D_3",
                            "number": 12,
                            "closed": False,
                            "authorAssociation": "CONTRIBUTOR",
                            "author": {"login": "someone-else"},
                        },
                    ]
                }
            }
        }
    }
    open_owner = fetch_owner_open_discussions(
        DEFAULT_REPO_SLUG,
        runner=lambda *a, **kw: _ok_proc(list_payload),
    )
    assert [d["number"] for d in open_owner] == [10]


def test_post_discussion_comment_rejects_non_owner_with_zero_mutation(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def runner(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append(cmd)
        return _ok_proc({})

    res = post_discussion_comment(
        repo_root=tmp_path,
        discussion_number=99,
        body="Hello",
        discussion_id="D_99",
        author_login="attacker",
        author_association="NONE",
        runner=runner,
    )
    assert res["ok"] is False
    assert res["skipped"] is True
    assert res["reason"] == "non_owner_rejected"
    assert calls == []
    assert not (tmp_path / SYNC_STATE_RELPATH).exists()


def test_post_discussion_comment_dry_run_and_dedup(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def runner(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append(cmd)
        return _ok_proc(
            {
                "data": {
                    "addDiscussionComment": {
                        "comment": {"id": "DC_1", "url": "https://example.invalid/c1"}
                    }
                }
            }
        )

    dry = post_discussion_comment(
        repo_root=tmp_path,
        discussion_number=55,
        body=format_intake_comment(epic_number=6182, issue_numbers=[6183]),
        kind="intake",
        dedup_key="k55",
        discussion_id="D_55",
        author_login="josh-p-dev",
        author_association="OWNER",
        runner=runner,
        dry_run=True,
    )
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert calls == []
    assert not (tmp_path / SYNC_STATE_RELPATH).exists()

    first = post_discussion_comment(
        repo_root=tmp_path,
        discussion_number=55,
        body=format_closeout_comment(
            pr_numbers=[6200],
            merge_shas=["abc1234"],
            release_tag="v1.2.3",
            issue_number=6183,
            follow_ups=["Monitor CI"],
        ),
        kind="closeout",
        dedup_key="k55",
        discussion_id="D_55",
        author_login="josh-p-dev",
        author_association="OWNER",
        runner=runner,
    )
    assert first["ok"] is True
    assert first["skipped"] is False
    assert first["comment_id"] == "DC_1"
    assert len(calls) == 1

    second = post_discussion_comment(
        repo_root=tmp_path,
        discussion_number=55,
        body="Duplicate",
        kind="closeout",
        dedup_key="k55",
        discussion_id="D_55",
        author_login="josh-p-dev",
        author_association="OWNER",
        runner=runner,
    )
    assert second["ok"] is True
    assert second["skipped"] is True
    assert second["reason"] == "duplicate"
    assert len(calls) == 1


def test_sync_discussions_and_ingestor_wiring(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def runner(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append(cmd)
        return _ok_proc(
            {
                "data": {
                    "addDiscussionComment": {
                        "comment": {"id": "DC_2", "url": "https://example.invalid/c2"}
                    }
                }
            }
        )

    discussions = [
        {
            "id": "D_100",
            "number": 100,
            "url": "https://github.com/josh-p-dev/Fractalpus/discussions/100",
            "title": "Owner idea",
            "body": "Ship DF-1",
            "closed": False,
            "createdAt": "2026-12-31T00:00:00Z",
            "updatedAt": "2026-12-31T00:00:00Z",
            "authorAssociation": "OWNER",
            "author": {"login": "josh-p-dev"},
            "category": {"name": "Ideas"},
        },
        {
            "id": "D_101",
            "number": 101,
            "url": "https://github.com/josh-p-dev/Fractalpus/discussions/101",
            "title": "External idea",
            "body": "Hello",
            "closed": False,
            "createdAt": "2026-12-31T00:00:00Z",
            "updatedAt": "2026-12-31T00:00:00Z",
            "authorAssociation": "NONE",
            "author": {"login": "stranger"},
            "category": {"name": "Ideas"},
        },
    ]

    result = ingest_discussions(
        repo_root=tmp_path,
        fetcher=lambda slug, limit=25: discussions,
        sync_intake_receipts=True,
        comment_runner=runner,
    )
    assert result["ok"] is True
    assert result["ingested_count"] == 1
    assert result["quarantined_count"] == 1
    assert len(result["intake_receipts"]) == 1
    assert result["intake_receipts"][0]["ok"] is True
    assert len(calls) == 1

    sync_res = sync_discussions(
        repo_root=tmp_path,
        discussions=discussions,
        runner=runner,
        auto_comment_intake=True,
    )
    assert sync_res["accepted_count"] == 1
    assert sync_res["rejected_non_owner"] == 1
    assert sync_res["comments"][0]["reason"] == "duplicate"
    assert len(calls) == 1


def test_sync_discussions_resolves_repo_slug_from_ops_config(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"github": {"repo": "acme/widget"}}),
        encoding="utf-8",
    )

    seen_cmds: list[list[str]] = []

    def runner(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        seen_cmds.append(list(cmd))
        return _ok_proc(
            {"data": {"repository": {"discussions": {"nodes": []}}}}
        )

    res = sync_discussions(
        repo_root=tmp_path,
        repo_slug=None,
        runner=runner,
        dry_run=True,
    )
    assert res["ok"] is True
    assert res["repo_slug"] == "acme/widget"
    assert res["accepted_count"] == 0
    assert seen_cmds


def test_sync_discussions_fails_closed_when_repo_slug_missing(tmp_path: Path) -> None:
    assert fetch_owner_open_discussions(None) == []
    assert fetch_owner_open_discussions("   ") == []

    res = sync_discussions(
        repo_root=tmp_path,
        repo_slug=None,
        dry_run=True,
    )
    assert res["ok"] is False
    assert res["reason"] == "missing_repo_slug"
    assert res["repo_slug"] == ""
    assert res["accepted_count"] == 0


def test_cli_sync_discussions_dry_run_without_repo_flag(tmp_path: Path) -> None:
    import subprocess
    import sys

    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "board",
            "sync-discussions",
            "--repo-root",
            str(tmp_path),
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert "AttributeError" not in proc.stderr
    assert "AttributeError" not in proc.stdout
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["reason"] == "missing_repo_slug"
