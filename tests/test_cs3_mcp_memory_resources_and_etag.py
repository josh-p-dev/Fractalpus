"""Behavioral and adversarial falsification tests for CS3 MCP memory resources.

Covers ``fractalpus://memory/issue/{number}`` and ``fractalpus://memory/tablet/{id}``
including ETag 304 caching, stale honesty, corrupt/missing handling, zero-subprocess
guarantees, privacy sanitization, JSON-RPC integration, and linked worktree resolution.
"""

from __future__ import annotations

import json
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.mcp_server.resources_and_prompts import (
    REDACTED_SECRET,
    MCPResourceError,
    get_memory_sync_metrics,
    list_resources,
    read_resource,
    reset_memory_sync_metrics,
)
from fractalpus.mcp_server.server import MCPServer


@pytest.fixture(autouse=True)
def _isolate_etag_metrics() -> Any:
    """Reset in-memory ETag 304 tracker before and after every test."""
    reset_memory_sync_metrics()
    yield
    reset_memory_sync_metrics()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _decode_resource(resp: dict[str, Any]) -> dict[str, Any]:
    contents = resp["contents"]
    assert isinstance(contents, list) and len(contents) == 1
    item = contents[0]
    assert item["mimeType"] == "application/json"
    parsed = json.loads(item["text"])
    assert isinstance(parsed, dict)
    return parsed


def _write_bv1_issue(
    repo_root: Path,
    issue_num: int,
    *,
    title: str = "CS3 Memory Resource Test",
    body: str = "Cached issue body.",
    stale: bool = False,
    fetched_at_utc: str | None = None,
    labels: list[str] | None = None,
    state: str = "OPEN",
) -> Path:
    cache_dir = repo_root / ".ops" / "github_living_cache" / "issues"
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / f"{issue_num}.json"
    payload = {
        "title": title,
        "body": body,
        "body_sha256": f"sha-{issue_num}-{len(body)}",
        "comments": [],
        "fetched_at_utc": fetched_at_utc if fetched_at_utc is not None else _utc_now_iso(),
        "stale": stale,
        "labels": labels if labels is not None else ["wave:cs3"],
        "state": state,
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _forbid_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("must never shell out to gh")

    monkeypatch.setattr(subprocess, "run", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)


# ---------------------------------------------------------------------------
# 1. Issue resource read (BV-1 & budget_circuit_cell layouts)
# ---------------------------------------------------------------------------


def test_issue_read_bv1_layout(tmp_path: Path) -> None:
    _write_bv1_issue(
        tmp_path,
        8350,
        title="Living Issue Cache BV-1",
        body="Body content intact.",
    )
    payload = _decode_resource(
        read_resource("fractalpus://memory/issue/8350", repo_root=tmp_path)
    )
    assert payload["found"] is True
    assert payload["status"] == "ok"
    assert payload["cache_status"] == "fresh"
    assert payload["issue_number"] == 8350
    assert payload["title"] == "Living Issue Cache BV-1"
    assert payload["body"] == "Body content intact."
    assert isinstance(payload["etag"], str) and payload["etag"] != ""


def test_issue_read_budget_circuit_cell_layout(tmp_path: Path) -> None:
    cache_dir = tmp_path / ".ops" / "github_living_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / "josh-p-dev__Fractalpus_issue_8350.json"
    cache_file.write_text(
        json.dumps(
            {
                "cached_at": time.time(),
                "repo": "josh-p-dev/Fractalpus",
                "issue": {
                    "number": 8350,
                    "title": "Budget Cell Cached Issue",
                    "body": "Served from budget circuit cell layout.",
                    "state": "OPEN",
                    "labels": [{"name": "priority:p1"}],
                    "comments": [],
                },
            }
        ),
        encoding="utf-8",
    )
    payload = _decode_resource(
        read_resource("fractalpus://memory/issue/8350", repo_root=tmp_path)
    )
    assert payload["found"] is True
    assert payload["status"] == "ok"
    assert payload["cache_status"] == "fresh"
    assert payload["title"] == "Budget Cell Cached Issue"
    assert payload["body"] == "Served from budget circuit cell layout."
    assert isinstance(payload["etag"], str) and payload["etag"] != ""


# ---------------------------------------------------------------------------
# 2. ETag 304 hit rate > 0.90 & mutation invalidation
# ---------------------------------------------------------------------------


def test_etag_304_hit_rate_and_mutation_invalidation(tmp_path: Path) -> None:
    _write_bv1_issue(tmp_path, 8350, title="Stable Issue", body="v1 body")
    uri = "fractalpus://memory/issue/8350"

    first = _decode_resource(read_resource(uri, repo_root=tmp_path))
    assert first["cache_status"] == "fresh"
    first_etag = first["etag"]
    assert first_etag

    for _ in range(14):
        repeat = _decode_resource(read_resource(uri, repo_root=tmp_path))
        assert repeat["cache_status"] == "hit_304"
        assert repeat["etag"] == first_etag

    assert repeat["total_reads"] == 15
    assert repeat["etag_304_hits"] == 14
    assert repeat["etag_304_hit_rate"] > 0.90

    metrics = get_memory_sync_metrics(repo_root=tmp_path)
    assert metrics["etag_304_hit_rate"] > 0.90
    assert metrics["etag_304_hits"] == 14
    assert metrics["total_reads"] == 15

    # Mutate body on disk -> invalidates ETag, returns fresh with new ETag.
    _write_bv1_issue(tmp_path, 8350, title="Stable Issue", body="v2 mutated body")
    mutated = _decode_resource(read_resource(uri, repo_root=tmp_path))
    assert mutated["cache_status"] == "fresh"
    assert mutated["body"] == "v2 mutated body"
    assert mutated["etag"] != first_etag

    # Subsequent unchanged read returns hit_304 with the new ETag.
    after_mut = _decode_resource(read_resource(uri, repo_root=tmp_path))
    assert after_mut["cache_status"] == "hit_304"
    assert after_mut["etag"] == mutated["etag"]


# ---------------------------------------------------------------------------
# 3. Stale cache honesty
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stale_flag", "fetched_at"),
    [
        (True, None),
        (False, "2020-01-01T00:00:00Z"),
    ],
)
def test_stale_cache_honesty(
    tmp_path: Path, stale_flag: bool, fetched_at: str | None
) -> None:
    _write_bv1_issue(
        tmp_path,
        8351,
        title="Old Issue",
        body="Stale payload.",
        stale=stale_flag,
        fetched_at_utc=fetched_at,
    )
    payload = _decode_resource(
        read_resource("fractalpus://memory/issue/8351", repo_root=tmp_path)
    )
    assert payload["found"] is True
    assert payload["status"] == "ok"
    assert payload["cache_status"] == "stale"
    assert payload["stale"] is True


# ---------------------------------------------------------------------------
# 4. Missing ID returns clean not_found without shelling out
# ---------------------------------------------------------------------------


def test_missing_issue_returns_not_found_without_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_subprocess(monkeypatch)
    payload = _decode_resource(
        read_resource("fractalpus://memory/issue/999999", repo_root=tmp_path)
    )
    assert payload["found"] is False
    assert payload["status"] == "not_found"
    assert payload["cache_status"] == "miss"
    assert payload["issue_number"] == 999999


# ---------------------------------------------------------------------------
# 5. Corrupt JSON returns clean corrupt envelope
# ---------------------------------------------------------------------------


def test_corrupt_issue_json_returns_corrupt_envelope(tmp_path: Path) -> None:
    cache_dir = tmp_path / ".ops" / "github_living_cache" / "issues"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "8352.json").write_text("{not valid json", encoding="utf-8")

    payload = _decode_resource(
        read_resource("fractalpus://memory/issue/8352", repo_root=tmp_path)
    )
    assert payload["found"] is False
    assert payload["status"] == "corrupt"
    assert payload["cache_status"] == "miss"


# ---------------------------------------------------------------------------
# 6. Invalid issue URI raises MCPResourceError
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_uri",
    [
        "fractalpus://memory/issue/not-a-number",
        "fractalpus://memory/issue/",
        "fractalpus://memory/issue/8350/extra",
        "fractalpus://memory/issue/-1",
    ],
)
def test_invalid_issue_uri_raises(tmp_path: Path, bad_uri: str) -> None:
    with pytest.raises(MCPResourceError):
        read_resource(bad_uri, repo_root=tmp_path)


# ---------------------------------------------------------------------------
# 7. Tablet drill-down resource
# ---------------------------------------------------------------------------


def test_tablet_from_compiled_arrival_tablets(tmp_path: Path) -> None:
    rsi_dir = tmp_path / ".ops" / "rsi"
    rsi_dir.mkdir(parents=True, exist_ok=True)
    (rsi_dir / "compiled_arrival_tablets.json").write_text(
        json.dumps(
            {
                "tablets": [
                    {
                        "tablet_id": "tab_cs3_001",
                        "summary": "Compiled arrival tablet fixture.",
                        "updated_at_utc": _utc_now_iso(),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    uri = "fractalpus://memory/tablet/tab_cs3_001"
    first = _decode_resource(read_resource(uri, repo_root=tmp_path))
    assert first["found"] is True
    assert first["status"] == "ok"
    assert first["cache_status"] == "fresh"
    assert first["tablet_id"] == "tab_cs3_001"
    assert first["etag"]

    second = _decode_resource(read_resource(uri, repo_root=tmp_path))
    assert second["cache_status"] == "hit_304"
    assert second["etag"] == first["etag"]


def test_tablet_from_arrival_tablets_dir(tmp_path: Path) -> None:
    tab_dir = tmp_path / ".ops" / "arrival_tablets"
    tab_dir.mkdir(parents=True, exist_ok=True)
    (tab_dir / "tab_dir_002.json").write_text(
        json.dumps(
            {
                "id": "tab_dir_002",
                "title": "Standalone arrival tablet",
                "fetched_at_utc": _utc_now_iso(),
            }
        ),
        encoding="utf-8",
    )
    payload = _decode_resource(
        read_resource("fractalpus://memory/tablet/tab_dir_002", repo_root=tmp_path)
    )
    assert payload["found"] is True
    assert payload["status"] == "ok"
    assert payload["cache_status"] == "fresh"
    assert payload["tablet_id"] == "tab_dir_002"


def test_missing_tablet_returns_not_found_without_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_subprocess(monkeypatch)
    payload = _decode_resource(
        read_resource("fractalpus://memory/tablet/does_not_exist", repo_root=tmp_path)
    )
    assert payload["found"] is False
    assert payload["status"] == "not_found"
    assert payload["cache_status"] == "miss"
    assert payload["tablet_id"] == "does_not_exist"


@pytest.mark.parametrize(
    "bad_uri",
    [
        "fractalpus://memory/tablet/../../secret",
        "fractalpus://memory/tablet/",
        "fractalpus://memory/tablet/a/b",
        "fractalpus://memory/tablet/a\\b",
    ],
)
def test_tablet_path_traversal_raises(tmp_path: Path, bad_uri: str) -> None:
    with pytest.raises(MCPResourceError):
        read_resource(bad_uri, repo_root=tmp_path)


# ---------------------------------------------------------------------------
# 8. Privacy sanitization
# ---------------------------------------------------------------------------


def test_issue_body_secret_is_redacted(tmp_path: Path) -> None:
    synthetic_token = "ghp_" + ("a" * 24)
    _write_bv1_issue(
        tmp_path,
        8353,
        title="Token leak test",
        body=f"Accidental leak: {synthetic_token} in body.",
    )
    payload = _decode_resource(
        read_resource("fractalpus://memory/issue/8353", repo_root=tmp_path)
    )
    assert synthetic_token not in payload["body"]
    assert REDACTED_SECRET in payload["body"]


# ---------------------------------------------------------------------------
# 9. MCPServer JSON-RPC integration
# ---------------------------------------------------------------------------


def test_mcp_server_lists_and_reads_memory_resources(tmp_path: Path) -> None:
    _write_bv1_issue(tmp_path, 8350, title="Server Integration Issue", body="Hello MCP")
    server = MCPServer(repo_root=tmp_path)

    list_resp = server.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "resources/list"}
    )
    assert list_resp is not None
    uris = {r["uri"] for r in list_resp["result"]["resources"]}
    assert "fractalpus://memory/issue/{number}" in uris
    assert "fractalpus://memory/tablet/{id}" in uris

    # Also verify direct list_resources helper matches.
    direct_uris = {r["uri"] for r in list_resources(repo_root=tmp_path)}
    assert "fractalpus://memory/issue/{number}" in direct_uris
    assert "fractalpus://memory/tablet/{id}" in direct_uris

    read_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "resources/read",
            "params": {"uri": "fractalpus://memory/issue/8350"},
        }
    )
    assert read_resp is not None
    payload = _decode_resource(read_resp["result"])
    assert payload["found"] is True
    assert payload["title"] == "Server Integration Issue"
    assert payload["body"] == "Hello MCP"


# ---------------------------------------------------------------------------
# 10. Linked worktree resolution
# ---------------------------------------------------------------------------


def test_linked_worktree_resolves_primary_living_cache(tmp_path: Path) -> None:
    primary_root = tmp_path / "primary_repo"
    wt_git_dir = primary_root / ".git" / "worktrees" / "wt1"
    wt_git_dir.mkdir(parents=True, exist_ok=True)
    (wt_git_dir / "commondir").write_text("../..\n", encoding="utf-8")

    linked_wt = tmp_path / "linked_wt"
    linked_wt.mkdir(parents=True, exist_ok=True)
    (linked_wt / ".git").write_text(
        f"gitdir: {wt_git_dir.as_posix()}\n", encoding="utf-8"
    )

    _write_bv1_issue(
        primary_root,
        8350,
        title="Primary Repo Cached Issue",
        body="Resolved from linked worktree.",
    )

    payload = _decode_resource(
        read_resource("fractalpus://memory/issue/8350", repo_root=linked_wt)
    )
    assert payload["found"] is True
    assert payload["status"] == "ok"
    assert payload["title"] == "Primary Repo Cached Issue"
    assert payload["body"] == "Resolved from linked worktree."
