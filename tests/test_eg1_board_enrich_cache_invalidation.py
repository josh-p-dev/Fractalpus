"""Behavioral tests for living issue cache invalidation on board mutations (#8753)."""

from __future__ import annotations

import argparse
import json
import pathlib
from typing import Any

import pytest

from fractalpus.board_cells import audit_and_pr, lifecycle


def _seed_cache(cache_dir: pathlib.Path, filenames: list[str]) -> dict[str, pathlib.Path]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    paths: dict[str, pathlib.Path] = {}
    for name in filenames:
        p = cache_dir / name
        p.write_text(json.dumps({"cached": name}), encoding="utf-8")
        paths[name] = p
    return paths


def test_invalidate_exact_numeric_token_boundary(tmp_path: pathlib.Path) -> None:
    cache_dir = tmp_path / ".ops" / "github_living_cache"
    files = _seed_cache(
        cache_dir,
        [
            "issue_1234.json",
            "org__repo_issue_1234.json",
            "1234_summary.json",
            "issue_123.json",
            "issue_12345.json",
            "issue_91234.json",
            "issue_5678.json",
        ],
    )

    removed = lifecycle.invalidate_living_cache_for_issue(tmp_path, 1234)
    removed_names = {p.name for p in removed}

    assert removed_names == {
        "issue_1234.json",
        "org__repo_issue_1234.json",
        "1234_summary.json",
    }
    assert not files["issue_1234.json"].exists()
    assert not files["org__repo_issue_1234.json"].exists()
    assert not files["1234_summary.json"].exists()
    for kept in ("issue_123.json", "issue_12345.json", "issue_91234.json", "issue_5678.json"):
        assert files[kept].exists(), f"{kept} should not have been deleted"


@pytest.mark.parametrize("bad_issue", ["", "abc", 0, -1, True])
def test_invalidate_missing_dir_and_invalid_numbers(
    tmp_path: pathlib.Path,
    bad_issue: Any,
) -> None:
    assert lifecycle.invalidate_living_cache_for_issue(tmp_path, 1234) == []
    _seed_cache(tmp_path / ".ops" / "github_living_cache", ["issue_1234.json"])
    assert lifecycle.invalidate_living_cache_for_issue(tmp_path, bad_issue) == []
    assert (tmp_path / ".ops" / "github_living_cache" / "issue_1234.json").exists()


def test_cmd_enrich_apply_invalidates_only_target_issue(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cache_dir = tmp_path / ".ops" / "github_living_cache"
    files = _seed_cache(
        cache_dir,
        ["issue_1234.json", "org__repo_issue_1234.json", "issue_5678.json", "issue_12345.json"],
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)

    gh_calls: list[list[str]] = []

    def fake_run_gh(cmd: list[str], **_kwargs: Any) -> str:
        gh_calls.append(list(cmd))
        if cmd[:2] == ["issue", "view"]:
            return json.dumps({
                "number": 1234,
                "title": "Sample issue",
                "body": "Original body",
                "labels": [{"name": "type:bug"}],
                "state": "OPEN",
            })
        return ""

    monkeypatch.setattr(audit_and_pr, "resolve_repo", lambda _r="": "org/repo")
    monkeypatch.setattr(audit_and_pr, "run_gh", fake_run_gh)
    monkeypatch.setattr(
        audit_and_pr,
        "enrich_issue_spec_s2",
        lambda title, body, **_kw: {"enriched_body": f"## Enriched\n{title}\n{body}", "gear_used": "S2_test"},
    )
    monkeypatch.setattr(
        audit_and_pr,
        "check_github_egress_airlock",
        lambda *_a, **_kw: {"ok": True, "violations": []},
    )

    args = argparse.Namespace(repo="org/repo", issue=1234, apply=True, dry_run=False)
    rc = audit_and_pr.cmd_enrich(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["applied"] is True
    assert any(c[:2] == ["issue", "edit"] for c in gh_calls)

    assert not files["issue_1234.json"].exists()
    assert not files["org__repo_issue_1234.json"].exists()
    assert files["issue_5678.json"].exists()
    assert files["issue_12345.json"].exists()


def test_cmd_enrich_dry_run_preserves_cache(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / ".ops" / "github_living_cache"
    files = _seed_cache(cache_dir, ["issue_1234.json"])
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)

    monkeypatch.setattr(audit_and_pr, "resolve_repo", lambda _r="": "org/repo")
    monkeypatch.setattr(
        audit_and_pr,
        "run_gh",
        lambda cmd, **_kw: json.dumps({
            "number": 1234,
            "title": "Sample issue",
            "body": "Original body",
            "labels": [],
            "state": "OPEN",
        }) if cmd[:2] == ["issue", "view"] else "",
    )
    monkeypatch.setattr(
        audit_and_pr,
        "enrich_issue_spec_s2",
        lambda title, body, **_kw: {"enriched_body": f"## Enriched\n{title}\n{body}", "gear_used": "S2_test"},
    )
    monkeypatch.setattr(
        audit_and_pr,
        "check_github_egress_airlock",
        lambda *_a, **_kw: {"ok": True, "violations": []},
    )

    args = argparse.Namespace(repo="org/repo", issue=1234, apply=True, dry_run=True)
    rc = audit_and_pr.cmd_enrich(args)
    assert rc == 0
    assert files["issue_1234.json"].exists()


def test_cmd_enrich_airlock_block_preserves_cache(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cache_dir = tmp_path / ".ops" / "github_living_cache"
    files = _seed_cache(cache_dir, ["issue_1234.json"])
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)

    monkeypatch.setattr(audit_and_pr, "resolve_repo", lambda _r="": "org/repo")
    monkeypatch.setattr(
        audit_and_pr,
        "run_gh",
        lambda cmd, **_kw: json.dumps({
            "number": 1234,
            "title": "Sample issue",
            "body": "Original body",
            "labels": [],
            "state": "OPEN",
        }) if cmd[:2] == ["issue", "view"] else "",
    )
    monkeypatch.setattr(
        audit_and_pr,
        "enrich_issue_spec_s2",
        lambda title, body, **_kw: {"enriched_body": f"{title}\n{body}", "gear_used": "S2_test"},
    )

    def _block(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise audit_and_pr.AirlockBlockedError(
            "blocked by test",
            receipt={"hits": [{"category": "test", "rule_id": "test_block"}]},
        )

    monkeypatch.setattr(audit_and_pr, "check_github_egress_airlock", _block)

    args = argparse.Namespace(repo="org/repo", issue=1234, apply=True, dry_run=False)
    rc = audit_and_pr.cmd_enrich(args)
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["blocked_by"] == "github_airlock"
    assert files["issue_1234.json"].exists()


def test_transition_issue_invalidates_and_respects_dry_run(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / ".ops" / "github_living_cache"
    files = _seed_cache(cache_dir, ["issue_1234.json", "issue_5678.json", "issue_12345.json"])
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)

    def fake_runner(cmd: list[str]) -> str:
        if cmd[:2] == ["issue", "view"]:
            return json.dumps({"labels": [{"name": "status:ready"}]})
        return ""

    dry = lifecycle.transition_issue("org/repo", 1234, "in-progress", dry_run=True, runner=fake_runner)
    assert dry["dry_run"] is True
    assert files["issue_1234.json"].exists()

    live = lifecycle.transition_issue("org/repo", 1234, "in-progress", dry_run=False, runner=fake_runner)
    assert live["added"] == "status:in-progress"
    assert not files["issue_1234.json"].exists()
    assert files["issue_5678.json"].exists()
    assert files["issue_12345.json"].exists()


def test_cmd_close_invalidates_only_target_issue(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus.board_cells import subissues

    cache_dir = tmp_path / ".ops" / "github_living_cache"
    files = _seed_cache(cache_dir, ["issue_1234.json", "issue_5678.json", "issue_12345.json"])
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)

    def fake_run_gh(cmd: list[str], **_kw: Any) -> str:
        if cmd[:2] == ["issue", "view"]:
            return json.dumps({
                "id": "NODE_1234",
                "number": 1234,
                "title": "Sample issue",
                "labels": [{"name": "status:in-review"}],
                "url": "https://github.com/org/repo/issues/1234",
            })
        return ""

    monkeypatch.setattr(lifecycle, "resolve_repo", lambda _r="": "org/repo")
    monkeypatch.setattr(lifecycle, "run_gh", fake_run_gh)
    monkeypatch.setattr(subissues, "run_gh", fake_run_gh)

    args = argparse.Namespace(
        repo="org/repo",
        issue=1234,
        comment="Verified via PR #9999",
        allow_no_evidence=False,
        approve_mega_epic_close=False,
    )
    rc = lifecycle.cmd_close(args)
    assert rc == 0
    assert not files["issue_1234.json"].exists()
    assert files["issue_5678.json"].exists()
    assert files["issue_12345.json"].exists()
