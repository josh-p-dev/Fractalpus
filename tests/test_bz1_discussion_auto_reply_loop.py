"""Tests for BZ-1 #8302: idempotent airlocked discussion reply guard & intake subsystem."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot import subsystems as autopilot_subsystems
from fractalpus.autopilot.subsystems import discussion_intake
from fractalpus.feedback import discussion_closeout_hook, discussion_reply_guard


def test_reply_guard_skips_identical_and_edits_changed() -> None:
    """Identical key + content_sha256 skips; updated content edits in-place."""
    posted: list[dict[str, Any]] = []
    edited: list[dict[str, Any]] = []

    def _post_fn(*, discussion_number: int, body: str, repo: str | None = None) -> dict[str, Any]:
        posted.append({"discussion_number": discussion_number, "body": body, "repo": repo})
        return {"ok": True, "id": "DC_100"}

    def _edit_fn(*, comment_id: str, body: str, repo: str | None = None) -> dict[str, Any]:
        edited.append({"comment_id": comment_id, "body": body, "repo": repo})
        return {"ok": True, "id": comment_id}

    # 1. Create when no matching marker exists
    res_create = discussion_reply_guard.guarded_reply_discussion(
        discussion_number=42,
        kind="intake",
        body="Discussion #42 accepted into intake.",
        repo="josh-p-dev/Fractalpus",
        existing_comments=[],
        post_fn=_post_fn,
        edit_fn=_edit_fn,
    )
    assert res_create["ok"] is True
    assert res_create["action"] == "create"
    assert len(posted) == 1
    assert len(edited) == 0

    created_body = posted[0]["body"]
    parsed = discussion_reply_guard.parse_auto_comment_marker(created_body)
    assert parsed is not None
    assert parsed["key"] == "42:intake"
    assert parsed["discussion_number"] == "42"
    assert parsed["kind"] == "intake"
    assert parsed["content_sha256"] == discussion_reply_guard.compute_content_sha256(
        "Discussion #42 accepted into intake."
    )

    # 2. Skip when identical key + content_sha256 already exists
    existing = [{"id": "DC_100", "body": created_body}]
    res_skip = discussion_reply_guard.guarded_reply_discussion(
        discussion_number=42,
        kind="intake",
        body="Discussion #42 accepted into intake.",
        repo="josh-p-dev/Fractalpus",
        existing_comments=existing,
        post_fn=_post_fn,
        edit_fn=_edit_fn,
    )
    assert res_skip["ok"] is True
    assert res_skip["action"] == "skip"
    assert res_skip["comment_id"] == "DC_100"
    assert len(posted) == 1
    assert len(edited) == 0

    # 3. Edit in-place when content changes for same key
    res_edit = discussion_reply_guard.guarded_reply_discussion(
        discussion_number=42,
        kind="intake",
        body="Discussion #42 updated with tracking plan.",
        repo="josh-p-dev/Fractalpus",
        existing_comments=existing,
        post_fn=_post_fn,
        edit_fn=_edit_fn,
    )
    assert res_edit["ok"] is True
    assert res_edit["action"] == "edit"
    assert res_edit["comment_id"] == "DC_100"
    assert len(posted) == 1
    assert len(edited) == 1
    assert edited[0]["comment_id"] == "DC_100"
    edited_parsed = discussion_reply_guard.parse_auto_comment_marker(edited[0]["body"])
    assert edited_parsed is not None
    assert edited_parsed["content_sha256"] != parsed["content_sha256"]


def test_reply_guard_blocks_secret_and_private_repo_name() -> None:
    """Synthetic secrets and denylisted private repo names fail closed with 0 outbound calls."""
    calls: list[str] = []

    def _post_fn(**_kwargs: Any) -> dict[str, Any]:
        calls.append("post")
        return {"ok": True}

    def _edit_fn(**_kwargs: Any) -> dict[str, Any]:
        calls.append("edit")
        return {"ok": True}

    # Construct synthetic secret via concatenation for strict public hygiene.
    synthetic_secret = "hf_" + "AbCdEfGhIjKlMnOp1234"
    with pytest.raises(discussion_reply_guard.DiscussionReplyAirlockError) as exc_secret:
        discussion_reply_guard.guarded_reply_discussion(
            discussion_number=7,
            kind="intake",
            body=f"Debug payload token={synthetic_secret}",
            repo="josh-p-dev/Fractalpus",
            existing_comments=[],
            post_fn=_post_fn,
            edit_fn=_edit_fn,
        )
    assert synthetic_secret not in str(exc_secret.value)
    assert synthetic_secret not in json.dumps(exc_secret.value.receipt)
    assert calls == []

    # Denylisted private downstream repo name
    secret_repo = "corp-internal-" + "billing-core"
    with pytest.raises(discussion_reply_guard.DiscussionReplyAirlockError) as exc_repo:
        discussion_reply_guard.guarded_reply_discussion(
            discussion_number=7,
            kind="intake",
            body=f"Synced from {secret_repo} downstream repo.",
            repo="josh-p-dev/Fractalpus",
            existing_comments=[],
            private_repo_denylist=(secret_repo,),
            post_fn=_post_fn,
            edit_fn=_edit_fn,
        )
    assert secret_repo not in str(exc_repo.value)
    assert secret_repo not in json.dumps(exc_repo.value.receipt)
    assert calls == []


def test_discussion_intake_subsystem_spec_registered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """discussion_intake exposes valid SUBSYSTEM_SPEC and drives feedback_intake_cell enabled."""
    spec = discussion_intake.SUBSYSTEM_SPEC
    assert spec["name"] == "discussion_intake"
    assert float(spec["cadence_sec"]) > 0
    assert callable(spec["run"])

    # Verify auto-discovery in autopilot subsystems registry if exposed
    discover = getattr(autopilot_subsystems, "discover_subsystems", None)
    if callable(discover):
        discovered = discover()
        names = {
            item.get("name") if isinstance(item, dict) else getattr(item, "name", None)
            for item in (discovered.values() if isinstance(discovered, dict) else discovered)
        }
        assert "discussion_intake" in names

    captured: dict[str, Any] = {}

    def _fake_tick(*, repo_root: Any = None, dry_run: bool = False, fetcher: Any = None, auto_comment_intake: bool = True) -> dict[str, Any]:
        captured["repo_root"] = repo_root
        captured["dry_run"] = dry_run
        captured["auto_comment_intake"] = auto_comment_intake
        return {"ok": True, "ingested_count": 0}

    monkeypatch.setattr(discussion_intake, "run_feedback_intake_tick", _fake_tick)
    res = spec["run"](tmp_path, {"dry_run": True})
    assert res["ok"] is True
    assert captured["repo_root"] == tmp_path
    assert captured["dry_run"] is True
    assert captured["auto_comment_intake"] is True


def test_release_closeout_discussion_routes_through_reply_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """handle_release_closeout_discussion posts through discussion_reply_guard idempotently."""
    guarded_calls: list[dict[str, Any]] = []

    def _fake_guarded(**kwargs: Any) -> dict[str, Any]:
        guarded_calls.append(kwargs)
        return {"ok": True, "action": "create", "key": f"{kwargs['discussion_number']}:{kwargs['kind']}"}

    def _fake_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "issue" in cmd and "list" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps([{"number": 99, "state": "CLOSED", "title": "Fix", "body": "Origin-Discussion: #55", "labels": []}]),
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

    monkeypatch.setattr(discussion_reply_guard, "guarded_reply_discussion", _fake_guarded)
    monkeypatch.setattr(
        discussion_closeout_hook.discussion_sync,
        "close_discussion",
        lambda **_kwargs: {"ok": True, "closed": True},
        raising=False,
    )
    monkeypatch.setattr(
        discussion_closeout_hook.intake_dispatcher,
        "prune_resolved_from_cache",
        lambda **_kwargs: {"ok": True, "pruned": 1},
    )

    res = discussion_closeout_hook.handle_release_closeout_discussion(
        repo_root=tmp_path,
        repo_slug="josh-p-dev/Fractalpus",
        discussion_number=55,
        release_tag="v5.21.99",
        summary="All shipped.",
        pr_numbers=[1234],
        runner=_fake_runner,
        dry_run=True,
    )
    assert res["ok"] is True
    assert res["auto_closed"] is True
    assert len(guarded_calls) == 1
    assert guarded_calls[0]["discussion_number"] == 55
    assert guarded_calls[0]["kind"] == "final_closeout"
    assert guarded_calls[0]["dry_run"] is True
