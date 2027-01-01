"""DJ-3 (#8563): Board create HTTP 403 rate-limit handling, github_living_sync resolution, and upgrade state sync."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.autopilot.subsystems import github_living_sync
from fractalpus.board_cells import lifecycle
from fractalpus.upgrade_cells import downstream_auto_upgrade

UTF8_BOM = b"\xef\xbb\xbf"


def test_parse_created_issue_number_empty_stdout_raises_403_guidance() -> None:
    with pytest.raises(lifecycle.GitHubSecondaryRateLimitError) as exc_info:
        lifecycle._parse_created_issue_number("", repo="owner/repo")
    err = exc_info.value
    assert err.status_code == 403
    assert err.retry_after_seconds >= 60
    msg = str(err).lower()
    assert "403" in msg
    assert "back off" in msg or "backoff" in msg


def test_parse_created_issue_number_secondary_rate_limit_raises_403() -> None:
    raw = "HTTP 403: You have exceeded a secondary rate limit. Please wait a few minutes."
    with pytest.raises(lifecycle.GitHubSecondaryRateLimitError) as exc_info:
        lifecycle._parse_created_issue_number(raw, repo="owner/repo")
    assert exc_info.value.status_code == 403
    assert "403" in str(exc_info.value)


def test_parse_created_issue_number_valid_url() -> None:
    assert lifecycle._parse_created_issue_number("https://github.com/owner/repo/issues/8563\n") == 8563


def test_cmd_create_raises_structured_403_on_empty_gh_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lifecycle, "resolve_repo", lambda _r: "owner/repo")
    monkeypatch.setattr(
        lifecycle,
        "roadmap_sync",
        SimpleNamespace(read_text_arg=lambda text, _file, label="": text or ""),
    )
    monkeypatch.setattr(
        lifecycle,
        "guard_outgoing_payload",
        lambda *, title, body, action, block_on_violation: SimpleNamespace(title=title, body=body),
    )
    monkeypatch.setattr(lifecycle, "check_duplicate_before_create", lambda *a, **kw: None)
    monkeypatch.setattr(lifecycle, "run_gh", lambda *a, **kw: "")

    args = SimpleNamespace(
        repo="owner/repo",
        title="Test issue",
        title_file=None,
        body="Body text",
        body_file=None,
        label=[],
        milestone=None,
        epic=None,
        dry_run=False,
        allow_duplicate=True,
        hotfix=False,
        reason="",
        auto_enrich=False,
        enforce_spec_quality=False,
    )
    with pytest.raises(lifecycle.GitHubSecondaryRateLimitError) as exc_info:
        lifecycle.cmd_create(args)
    assert exc_info.value.status_code == 403
    assert "403" in str(exc_info.value)


def test_github_living_sync_resolves_without_downstream_scripts(tmp_path: Path) -> None:
    downstream_repo = tmp_path / "downstream_repo"
    downstream_repo.mkdir()
    assert not (downstream_repo / "scripts" / "living_issue_cache.py").exists()

    sys.modules.pop("_fractalpus_living_issue_cache", None)
    resolved = github_living_sync._resolve_living_issue_cache_path(downstream_repo)
    assert resolved.is_file()
    assert resolved.name == "living_issue_cache.py"

    def fake_http_get(url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], str]:
        return (
            200,
            {"ETag": '"dj3-etag"', "X-RateLimit-Remaining": "4999"},
            json.dumps([{"number": 42, "title": "Synced", "body": "ok", "state": "open"}]),
        )

    result = github_living_sync.run_github_living_sync(
        downstream_repo,
        context={"repo": "owner/downstream", "http_get": fake_http_get},
    )
    assert result["status"] == "synced"
    assert result["written"] == 1
    # Must not copy living_issue_cache.py into the downstream repo.
    assert not (downstream_repo / "scripts" / "living_issue_cache.py").exists()


def test_sync_upgrade_state_and_lockfile_updates_both_bomless_utf8(tmp_path: Path) -> None:
    downstream_repo = tmp_path / "consumer_repo"
    lock_path = downstream_repo / ".ops" / "fractalpus.lock.json"
    lock_path.parent.mkdir(parents=True)
    lock_path.write_text(
        json.dumps({"installed_version": "5.21.55", "version": "5.21.55"}),
        encoding="utf-8",
    )
    state_path = tmp_path / "home" / ".fractalpus" / "auto_upgrade_state.json"

    res = downstream_auto_upgrade.sync_upgrade_state_and_lockfile(
        downstream_repo,
        "5.21.58",
        previous_version="5.21.55",
        ref="v5.21.58",
        state_path=state_path,
    )
    assert res["ok"] is True
    assert lock_path.is_file()
    assert state_path.is_file()

    lock_bytes = lock_path.read_bytes()
    state_bytes = state_path.read_bytes()
    assert not lock_bytes.startswith(UTF8_BOM)
    assert not state_bytes.startswith(UTF8_BOM)

    lock_data = json.loads(lock_bytes.decode("utf-8"))
    state_data = json.loads(state_bytes.decode("utf-8"))
    assert lock_data["installed_version"] == "5.21.58"
    assert lock_data["version"] == "5.21.58"
    assert lock_data["previous_version"] == "5.21.55"
    assert lock_data["ref"] == "v5.21.58"
    assert state_data["installed_version"] == "5.21.58"
    assert state_data["previous_version"] == "5.21.55"
    assert state_data["ref"] == "v5.21.58"
