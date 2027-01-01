"""Behavioral tests for ``fractalpus reply-discussion`` CLI and idempotency."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from typing import Any

from fractalpus.commands import discover_commands, register_all_commands
from fractalpus.commands import discussion_reply_cmd as cmd_mod


def _make_synthetic_secret() -> str:
    # Constructed via concatenation so static hygiene scanners never flag a literal token.
    return "gh" + "p_" + ("A1b2C3d4" * 4)


def _make_synthetic_local_path() -> str:
    return "C" + ":\\" + "U" + "sers" + "\\example_user\\secret.txt"


def test_discussion_reply_cli_dry_run_emits_marked_payload(capsys: Any, monkeypatch: Any) -> None:
    def _no_network(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("network call must not happen during --dry-run")

    monkeypatch.setattr(subprocess, "run", _no_network)

    body = "Tracked update for Epic BZ."
    expected_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
    expected_marker = (
        f"<!-- fractalpus-auto-comment:v1 key=8301:tracking_plan content_sha256={expected_sha} -->"
    )

    rc = cmd_mod.main(
        [
            "--discussion",
            "8301",
            "--kind",
            "tracking_plan",
            "--body",
            body,
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["action"] == "dry_run"
    assert payload["content_sha256"] == expected_sha
    assert payload["marker"] == expected_marker
    assert expected_marker in payload["marked_body"]
    assert body in payload["marked_body"]


def test_discussion_reply_cli_blocks_airlock_violation(capsys: Any, monkeypatch: Any) -> None:
    def _no_network(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("outbound network call must not happen on airlock violation")

    monkeypatch.setattr(subprocess, "run", _no_network)

    secret = _make_synthetic_secret()
    local_path = _make_synthetic_local_path()

    for offending in (f"token={secret}", f"path={local_path}"):
        rc = cmd_mod.main(
            [
                "--discussion",
                "8301",
                "--kind",
                "intake",
                "--body",
                offending,
                "--dry-run",
                "--json",
            ]
        )
        captured = capsys.readouterr()
        combined = captured.out + captured.err
        assert rc != 0
        assert secret not in combined
        assert local_path not in combined
        receipt = json.loads(captured.out)
        assert receipt["blocked"] is True
        assert receipt["ok"] is False
        assert receipt["receipt"]["hits"]


def test_discussion_reply_cli_auto_discovered_in_commands_registry() -> None:
    registry = discover_commands(reload=True)
    assert "reply-discussion" in registry
    spec = registry["reply-discussion"]
    assert spec.name == "reply-discussion"
    assert spec.register_parser is not None

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    registered = register_all_commands(subparsers)
    assert "reply-discussion" in registered

    parsed = parser.parse_args(
        [
            "reply-discussion",
            "--discussion",
            "42",
            "--kind",
            "closeout",
            "--issues",
            "10,11",
            "--release",
            "v5.21.52",
            "--dry-run",
            "--json",
        ]
    )
    assert parsed.discussion == 42
    assert parsed.kind == "closeout"
    assert parsed.issues == "10,11"
    assert parsed.release == "v5.21.52"
    assert parsed.dry_run is True
    assert parsed.as_json is True


def test_discussion_reply_cli_idempotent_skip_and_edit() -> None:
    posts: list[tuple[str, int, str]] = []
    edits: list[tuple[str, str, str]] = []

    def _post(repo: str, disc: int, body: str) -> dict[str, Any]:
        posts.append((repo, disc, body))
        return {"id": "C_1", "url": "https://example.invalid/comment/1"}

    def _edit(repo: str, comment_id: str, body: str) -> dict[str, Any]:
        edits.append((repo, comment_id, body))
        return {"id": comment_id, "url": "https://example.invalid/comment/1"}

    first = cmd_mod.execute_reply_discussion(
        discussion_number=8301,
        kind="tracking_plan",
        body="Initial plan text",
        existing_comments=[],
        post_fn=_post,
        edit_fn=_edit,
    )
    assert first["action"] == "posted"
    assert len(posts) == 1
    assert len(edits) == 0

    existing = [{"id": "C_1", "url": "https://example.invalid/comment/1", "body": first["marked_body"]}]

    # Identical SHA -> skip with zero posts or edits
    second = cmd_mod.execute_reply_discussion(
        discussion_number=8301,
        kind="tracking_plan",
        body="Initial plan text",
        existing_comments=existing,
        post_fn=_post,
        edit_fn=_edit,
    )
    assert second["action"] == "skipped_unchanged"
    assert len(posts) == 1
    assert len(edits) == 0

    # Changed content -> edit in-place with zero duplicate posts
    third = cmd_mod.execute_reply_discussion(
        discussion_number=8301,
        kind="tracking_plan",
        body="Updated plan text",
        existing_comments=existing,
        post_fn=_post,
        edit_fn=_edit,
    )
    assert third["action"] == "edited"
    assert len(posts) == 1
    assert len(edits) == 1
    assert edits[0][1] == "C_1"
    assert third["content_sha256"] != first["content_sha256"]
