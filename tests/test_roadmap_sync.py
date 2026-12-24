"""Unit tests for fractalpus.roadmap_sync core helpers and offline board cache reader."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from fractalpus import roadmap_sync
from fractalpus.roadmap_sync import (
    assign_milestone,
    close_milestone,
    create_milestone,
    export_roadmap,
    filter_claimable_tickets,
    find_milestone,
    list_milestones,
    load_offline_board_cache,
    read_text_arg,
    render_roadmap_markdown,
)


def test_read_text_arg_literal_and_file_bom(tmp_path: Path) -> None:
    assert read_text_arg("hello $0.00", None, label="body") == "hello $0.00"

    bom_file = tmp_path / "note.txt"
    bom_file.write_bytes("\ufeffhello from file".encode("utf-8"))
    assert read_text_arg(None, str(bom_file), label="body") == "hello from file"

    with pytest.raises(ValueError, match="not both"):
        read_text_arg("a", str(bom_file), label="body")
    with pytest.raises(ValueError, match="Missing required"):
        read_text_arg(None, None, label="body")


def test_milestone_crud_with_stub_runner() -> None:
    calls: list[tuple[list[str], str | None]] = []

    def fake_runner(args: list[str], stdin_text: str | None = None) -> str:
        calls.append((args, stdin_text))
        if args[:2] == ["api", "repos/org/repo/milestones?state=open&per_page=100"]:
            return json.dumps([{"number": 1, "title": "M1", "state": "open"}])
        if args[:2] == ["api", "repos/org/repo/milestones?state=all&per_page=100"]:
            return json.dumps(
                [
                    {"number": 1, "title": "M1", "state": "open"},
                    {"number": 2, "title": "M2", "state": "closed"},
                ]
            )
        if args[:3] == ["api", "--method", "POST"]:
            payload = json.loads(stdin_text or "{}")
            return json.dumps({"number": 3, "title": payload["title"], "state": "open"})
        if args[:3] == ["api", "--method", "PATCH"]:
            return json.dumps({"ok": True})
        raise AssertionError(f"Unexpected call: {args}")

    ms_list = list_milestones("org/repo", state="open", runner=fake_runner)
    assert [m["number"] for m in ms_list] == [1]

    found = find_milestone("org/repo", title="M2", runner=fake_runner)
    assert found["number"] == 2

    created = create_milestone("org/repo", title="M3", description="desc", runner=fake_runner)
    assert created["number"] == 3
    assert created["title"] == "M3"

    closed = close_milestone("org/repo", title="M1", runner=fake_runner)
    assert closed["ok"] is True

    assigned = assign_milestone("org/repo", issue_number=42, number=1, runner=fake_runner)
    assert assigned["ok"] is True


def test_render_and_export_roadmap_markdown(tmp_path: Path) -> None:
    milestones = [
        {"number": 1, "title": "Alpha", "state": "open", "open_issues": 1, "closed_issues": 1},
    ]
    issues = [
        {
            "number": 10,
            "title": "Epic One",
            "state": "open",
            "labels": [{"name": "type:epic"}, {"name": "status:in-progress"}],
            "milestone": {"number": 1},
            "url": "https://github.com/org/repo/issues/10",
        },
        {
            "number": 11,
            "title": "Task <script> & \"quotes\"",
            "state": "open",
            "labels": [{"name": "good-first-swarm"}],
            "milestone": {"number": 1},
        },
    ]
    md = render_roadmap_markdown("org/repo", milestones=milestones, issues=issues)
    assert "# Roadmap — `org/repo`" in md
    assert "| Alpha | open | 1 | 1 | 50% |" in md
    assert "```mermaid" in md
    assert "M1 --> I10" in md
    mermaid_block = md.split("```mermaid", 1)[1].split("```", 1)[0]
    assert "<script>" not in mermaid_block

    out_path = tmp_path / "docs" / "ROADMAP.md"

    def fake_runner(args: list[str], stdin_text: str | None = None) -> str:
        if "milestones" in args[1]:
            return json.dumps(milestones)
        return json.dumps(issues)

    # Check when missing
    missing = export_roadmap("org/repo", out_path=out_path, check=True, runner=fake_runner)
    assert missing["in_sync"] is False
    assert missing["reason"] == "missing"

    # Write and re-check
    written = export_roadmap("org/repo", out_path=out_path, check=False, runner=fake_runner)
    assert written["written"] is True
    in_sync = export_roadmap("org/repo", out_path=out_path, check=True, runner=fake_runner)
    assert in_sync["in_sync"] is True
    assert in_sync["reason"] == "ok"


def test_filter_claimable_tickets() -> None:
    issues = [
        {"number": 5, "state": "OPEN", "labels": [{"name": "good-first-swarm"}]},
        {"number": 2, "state": "CLOSED", "labels": [{"name": "good-first-swarm"}]},
        {"number": 3, "state": "OPEN", "labels": [{"name": "good-first-swarm"}, {"name": "status:in-progress"}]},
        {"number": 4, "state": "OPEN", "labels": [{"name": "good-first-swarm"}, {"name": "status:blocked"}]},
        {"number": 1, "state": "OPEN", "labels": [{"name": "good-first-swarm"}, {"name": "type:epic"}]},
    ]
    res = filter_claimable_tickets(issues)
    assert [i["number"] for i in res] == [5]

    res_inc = filter_claimable_tickets(issues, include_in_progress=True)
    assert [i["number"] for i in res_inc] == [3, 5]


def test_load_offline_board_cache_valid_and_no_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_subprocess(*args: object, **kwargs: object) -> None:
        raise AssertionError("subprocess must not be called by load_offline_board_cache")

    monkeypatch.setattr(subprocess, "run", fail_subprocess)
    monkeypatch.setattr(roadmap_sync, "run_gh", fail_subprocess)

    cache_file = tmp_path / ".ops" / "board_audit_cache.json"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_text(
        json.dumps(
            {
                "generated_at": "2026-12-24T00:00:00Z",
                "issues": [{"number": 1, "title": "Valid"}],
                "milestones": [{"number": 2, "title": "M2"}],
            }
        ),
        encoding="utf-8",
    )

    result = load_offline_board_cache(tmp_path)
    assert result["ok"] is True
    assert result["available"] is True
    assert result["reason"] == "ok"
    assert result["generated_at"] == "2026-12-24T00:00:00Z"
    assert result["issues"] == [{"number": 1, "title": "Valid"}]
    assert result["milestones"] == [{"number": 2, "title": "M2"}]
    assert result["dropped_entries"] == 0


def test_load_offline_board_cache_missing(tmp_path: Path) -> None:
    result = load_offline_board_cache(tmp_path)
    assert result["ok"] is False
    assert result["available"] is False
    assert result["reason"] == "missing"
    assert result["issues"] == []
    assert result["milestones"] == []
    assert result["dropped_entries"] == 0


def test_load_offline_board_cache_corrupt_json(tmp_path: Path) -> None:
    cache_file = tmp_path / ".ops" / "board_audit_cache.json"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_text("{not valid json", encoding="utf-8")

    result = load_offline_board_cache(tmp_path)
    assert result["ok"] is False
    assert result["available"] is False
    assert result["reason"] == "invalid_json"


def test_load_offline_board_cache_oversized(tmp_path: Path) -> None:
    cache_file = tmp_path / ".ops" / "board_audit_cache.json"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_text(json.dumps({"issues": [{"pad": "x" * 200}]}), encoding="utf-8")

    result = load_offline_board_cache(tmp_path, max_bytes=64)
    assert result["ok"] is False
    assert result["available"] is False
    assert result["reason"] == "oversized"


def test_load_offline_board_cache_invalid_schema_and_malformed_entries(tmp_path: Path) -> None:
    bad_root = tmp_path / "bad_root.json"
    bad_root.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    res_root = load_offline_board_cache(cache_path=bad_root)
    assert res_root["ok"] is False
    assert res_root["reason"] == "invalid_schema"

    mixed = tmp_path / "mixed.json"
    mixed.write_text(
        json.dumps(
            {
                "generated_at": 12345,
                "issues": [{"number": 1}, "bad", 42, None],
                "milestones": "not-a-list",
            }
        ),
        encoding="utf-8",
    )
    res_mixed = load_offline_board_cache(cache_path=mixed)
    assert res_mixed["ok"] is True
    assert res_mixed["available"] is True
    assert res_mixed["generated_at"] is None
    assert res_mixed["issues"] == [{"number": 1}]
    assert res_mixed["milestones"] == []
    assert res_mixed["dropped_entries"] == 4
