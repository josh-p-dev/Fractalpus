"""Behavioral & adversarial tests for BV-1 (#8256) Living Issue mirror cache & sync."""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CACHE_SCRIPT = REPO_ROOT / "scripts" / "living_issue_cache.py"
SYNC_SCRIPT = REPO_ROOT / "fractalpus" / "autopilot" / "subsystems" / "github_living_sync.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


cache = _load_module("test_living_issue_cache_mod", CACHE_SCRIPT)
sync_mod = _load_module("test_github_living_sync_mod", SYNC_SCRIPT)


def test_linked_worktree_parity(tmp_path: Path) -> None:
    primary = tmp_path / "primary_repo"
    (primary / ".git" / "worktrees" / "wt1").mkdir(parents=True)
    (primary / ".git" / "worktrees" / "wt2").mkdir(parents=True)

    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    wt1.mkdir()
    wt2.mkdir()
    (wt1 / ".git").write_text(f"gitdir: {primary / '.git' / 'worktrees' / 'wt1'}\n", encoding="utf-8")
    (wt2 / ".git").write_text(f"gitdir: {primary / '.git' / 'worktrees' / 'wt2'}\n", encoding="utf-8")
    (primary / ".git" / "worktrees" / "wt1" / "commondir").write_text("../..\n", encoding="utf-8")
    (primary / ".git" / "worktrees" / "wt2" / "commondir").write_text("../..\n", encoding="utf-8")

    expected = primary.resolve() / ".ops" / "github_living_cache"
    assert cache.resolve_living_cache_dir(wt1) == expected
    assert cache.resolve_living_cache_dir(wt2) == expected
    assert cache.resolve_living_cache_dir(primary) == expected


def test_etag_304_preserves_cache_and_updates_timestamp(tmp_path: Path) -> None:
    cache.write_cached_issue(
        tmp_path,
        8256,
        {
            "title": "Living Cache",
            "body": "## Acceptance Criteria\n- Atomic write works.",
            "fetched_at_utc": "2026-01-01T00:00:00Z",
        },
    )
    cache.write_manifest(
        tmp_path,
        {
            "etag": '"etag-v1"',
            "fetched_at_utc": "2026-01-01T00:00:00Z",
            "rate_limit_remaining": 4000,
        },
    )

    seen_headers: dict[str, str] = {}

    def fake_get(_url: str, headers: dict[str, str]):
        seen_headers.update(headers)
        return 304, {"ETag": '"etag-v1"', "X-RateLimit-Remaining": "3999"}, ""

    res = sync_mod.run_github_living_sync(
        tmp_path,
        {"repo": "josh-p-dev/Fractalpus", "issue_number": 8256, "http_get": fake_get},
    )
    assert seen_headers["If-None-Match"] == '"etag-v1"'
    assert res["status"] == "not_modified"
    assert res["http_status"] == 304
    manifest = cache.read_manifest(tmp_path)
    assert manifest["fetched_at_utc"] != "2026-01-01T00:00:00Z"
    issue = cache.read_cached_issue(tmp_path, 8256)
    assert issue["cache_status"] == "ok"
    assert issue["title"] == "Living Cache"
    assert "Atomic write works." in issue["body"]


def test_low_ratelimit_backoff_serves_stale_honestly(tmp_path: Path) -> None:
    payload = json.dumps(
        {
            "number": 8256,
            "title": "Low RL Issue",
            "body": "## Acceptance Criteria\n- Serve stale honestly.",
            "state": "open",
        }
    )

    def fake_get(_url: str, _headers: dict[str, str]):
        return 200, {"ETag": '"e2"', "X-RateLimit-Remaining": "120"}, payload

    res = sync_mod.run_github_living_sync(
        tmp_path,
        {"repo": "josh-p-dev/Fractalpus", "issue_number": 8256, "http_get": fake_get},
    )
    assert res["stale"] is True
    assert res["backoff_seconds"] > 0
    packed = cache.pack_living_issue_context(tmp_path, level="L3", ticket_issue=8256)
    assert packed["stale"] is True
    assert "[STALE age=" in packed["text"]


def test_corrupt_cache_json_no_crash(tmp_path: Path) -> None:
    issue_dir = tmp_path / ".ops" / "github_living_cache" / "issues"
    issue_dir.mkdir(parents=True)
    (issue_dir / "999.json").write_text("{corrupt truncated json", encoding="utf-8")

    result = cache.read_cached_issue(tmp_path, 999)
    assert result["cache_status"] == "corrupt"
    assert cache.get_cached_issue_title(tmp_path, 999) == ""


def test_l3_budget_ceiling_with_3000w_epic_and_50_comments(tmp_path: Path) -> None:
    filler = " ".join(["context"] * 3000)
    body = (
        "## Acceptance Criteria\n"
        "- Must return corrupt cleanly.\n"
        "- Must never drop acceptance.\n\n"
        "## Code\n"
        "```python\n"
        "x = 1\n"
        "y = 2\n"
        "```\n\n"
        f"## Details\n{filler}"
    )
    comments = [{"body": f"transitioned status:in-progress step {i}"} for i in range(50)]
    cache.write_cached_issue(tmp_path, 8254, {"title": "Huge Epic", "body": body, "comments": comments})

    packed = cache.pack_living_issue_context(tmp_path, level="L3", ticket_issue=8254)
    assert packed["char_count"] <= 1000
    assert packed["text"].count("```") % 2 == 0
    assert "Must return corrupt cleanly." in packed["text"]
    assert "Must never drop acceptance." in packed["text"]
    assert "transitions=" in packed["text"]


def test_no_mid_word_truncation_drops_acceptance_criteria_and_digest_dedup(tmp_path: Path) -> None:
    body = (
        "## Background\n"
        + ("background " * 120)
        + "\n\n## Acceptance Criteria\n- Criterion Alpha stays intact.\n"
    )
    cache.write_cached_issue(tmp_path, 8257, {"title": "Dedup Test", "body": body})

    first = cache.pack_living_issue_context(tmp_path, level="L2", ticket_issue=8257)
    assert "Criterion Alpha stays intact." in first["text"]
    assert first["deduplicated"] is False

    second = cache.pack_living_issue_context(
        tmp_path,
        level="L2",
        ticket_issue=8257,
        existing_digest=first["digest_sha256"],
    )
    assert second["deduplicated"] is True
    assert second["text"] == ""
    assert second["cache_status"] == "deduped"


def test_pure_stdlib_isolation() -> None:
    tree = ast.parse(CACHE_SCRIPT.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("fractalpus")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("fractalpus")


def test_autopilot_daemon_supervisor_discovers_and_runs_github_living_sync(tmp_path: Path) -> None:
    from fractalpus.autopilot.daemon_supervisor import discover_autopilot_subsystems

    discovered = discover_autopilot_subsystems(strict=False)
    assert "github_living_sync" in discovered
    spec = discovered["github_living_sync"]
    assert spec["name"] == "github_living_sync"
    assert spec["cadence_sec"] == 180.0
    assert spec["timeout_sec"] == 30.0
    assert callable(spec["run"])

    payload = json.dumps(
        {
            "number": 8256,
            "title": "Discovered Sync Issue",
            "body": "## Acceptance Criteria\n- Live entrypoint discovery works.",
            "state": "open",
        }
    )

    def fake_get(_url: str, _headers: dict[str, str]):
        return 200, {"ETag": '"etag-discovered"', "X-RateLimit-Remaining": "4500"}, payload

    res = spec["run"](
        tmp_path,
        {"repo": "josh-p-dev/Fractalpus", "issue_number": 8256, "http_get": fake_get},
    )
    assert res["status"] == "synced"
    assert res["written"] == 1
    cached = cache.read_cached_issue(tmp_path, 8256)
    assert cached["cache_status"] == "ok"
    assert cached["title"] == "Discovered Sync Issue"
