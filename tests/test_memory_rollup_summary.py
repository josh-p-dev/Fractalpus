"""Unit tests for the memory_rollup CLI and its --summary output mode."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import memory_rollup


def _seed_episodes(base_dir: Path, scope_id: str) -> None:
    memory_rollup.append_episode(
        scope_id,
        {
            "timestamp": "2026-12-20T10:00:00Z",
            "summary": "Implemented deterministic compaction cursor for memory rollup",
            "tags": ["memory", "rollup"],
        },
        base_dir=base_dir,
    )
    memory_rollup.append_episode(
        scope_id,
        {
            "timestamp": "2026-12-21T12:30:00Z",
            "summary": "Added budgeted recall scoring with strict scope isolation",
            "tags": ["recall", "budget"],
        },
        base_dir=base_dir,
    )


def test_compact_json_vs_summary(tmp_path: Path, capsys) -> None:
    scope_id = "test-compact"
    _seed_episodes(tmp_path, scope_id)

    rc_json = memory_rollup.main(
        ["compact", "--scope-id", scope_id, "--base-dir", str(tmp_path)]
    )
    assert rc_json == 0
    json_out = capsys.readouterr().out.strip()
    parsed = json.loads(json_out)
    assert parsed["scope_id"] == scope_id
    assert parsed["new_records"] == 2
    assert parsed["daily_count"] == 2
    assert parsed["weekly_count"] >= 1
    assert parsed["rollup_bytes"] > 0

    rc_summary = memory_rollup.main(
        ["compact", "--scope-id", scope_id, "--base-dir", str(tmp_path), "--summary"]
    )
    assert rc_summary == 0
    summary_out = capsys.readouterr().out.strip()
    assert len(summary_out.splitlines()) == 1
    assert len(summary_out) < len(json_out)
    for token in (f"scope={scope_id}", "new=", "daily=", "weekly=", "bytes="):
        assert token in summary_out


def test_recall_json_vs_summary(tmp_path: Path, capsys) -> None:
    scope_id = "test-recall"
    _seed_episodes(tmp_path, scope_id)
    memory_rollup.compact_incremental(scope_id, base_dir=tmp_path)

    rc_json = memory_rollup.main(
        [
            "recall",
            "--scope-id",
            scope_id,
            "--query",
            "budgeted recall",
            "--base-dir",
            str(tmp_path),
        ]
    )
    assert rc_json == 0
    json_out = capsys.readouterr().out.strip()
    parsed = json.loads(json_out)
    assert isinstance(parsed, list)
    assert len(parsed) >= 1
    assert parsed[0]["score"] >= 1

    rc_summary = memory_rollup.main(
        [
            "recall",
            "--scope-id",
            scope_id,
            "--query",
            "budgeted recall",
            "--base-dir",
            str(tmp_path),
            "--summary",
        ]
    )
    assert rc_summary == 0
    summary_out = capsys.readouterr().out.strip()
    assert len(summary_out.splitlines()) == 1
    assert len(summary_out) < len(json_out)
    for token in (f"scope={scope_id}", "hits=", "chars=", "top_score="):
        assert token in summary_out


def test_status_missing_rollup_json_vs_summary(tmp_path: Path, capsys) -> None:
    scope_id = "missing-scope"

    rc_json = memory_rollup.main(
        ["status", "--scope-id", scope_id, "--base-dir", str(tmp_path)]
    )
    assert rc_json == 0
    json_out = capsys.readouterr().out.strip()
    parsed = json.loads(json_out)
    assert parsed["scope_id"] == scope_id
    assert parsed["exists"] is False
    assert parsed["entry_count"] == 0
    assert parsed["rollup_bytes"] == 0

    rc_summary = memory_rollup.main(
        ["status", "--scope-id", scope_id, "--base-dir", str(tmp_path), "--summary"]
    )
    assert rc_summary == 0
    summary_out = capsys.readouterr().out.strip()
    assert len(summary_out.splitlines()) == 1
    assert len(summary_out) < len(json_out)
    for token in (f"scope={scope_id}", "exists=", "entries=", "bytes="):
        assert token in summary_out


def test_status_existing_rollup_json_vs_summary(tmp_path: Path, capsys) -> None:
    scope_id = "existing-scope"
    _seed_episodes(tmp_path, scope_id)
    memory_rollup.compact_incremental(scope_id, base_dir=tmp_path)

    rc_json = memory_rollup.main(
        ["status", "--scope-id", scope_id, "--base-dir", str(tmp_path)]
    )
    assert rc_json == 0
    json_out = capsys.readouterr().out.strip()
    parsed = json.loads(json_out)
    assert parsed["scope_id"] == scope_id
    assert parsed["exists"] is True
    assert parsed["entry_count"] == 2
    assert parsed["rollup_bytes"] > 0

    rc_summary = memory_rollup.main(
        ["status", "--scope-id", scope_id, "--base-dir", str(tmp_path), "--summary"]
    )
    assert rc_summary == 0
    summary_out = capsys.readouterr().out.strip()
    assert len(summary_out.splitlines()) == 1
    assert len(summary_out) < len(json_out)
    for token in (f"scope={scope_id}", "exists=", "entries=", "bytes="):
        assert token in summary_out


def test_subprocess_cli_status_summary(tmp_path: Path) -> None:
    scope_id = "subproc-scope"
    script_path = REPO_ROOT / "scripts" / "memory_rollup.py"
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(script_path),
            "status",
            "--scope-id",
            scope_id,
            "--base-dir",
            str(tmp_path),
            "--summary",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout.strip()
    assert len(out.splitlines()) == 1
    for token in (f"scope={scope_id}", "exists=", "entries=", "bytes="):
        assert token in out


def test_library_functions_unaffected(tmp_path: Path) -> None:
    scope_id = "lib-scope"
    rec = memory_rollup.append_episode(
        scope_id,
        {"timestamp": "2026-12-21T08:00:00Z", "summary": "alpha beta gamma", "tags": ["t1"]},
        base_dir=tmp_path,
    )
    assert rec["scope_id"] == scope_id
    assert rec["summary"] == "alpha beta gamma"

    stats = memory_rollup.compact_incremental(scope_id, base_dir=tmp_path)
    assert stats["scope_id"] == scope_id
    assert stats["new_records"] == 1
    assert stats["daily_count"] == 1
    assert stats["weekly_count"] == 1

    hits = memory_rollup.recall_budgeted(scope_id, "beta", base_dir=tmp_path)
    assert len(hits) == 1
    assert hits[0]["summary"] == "alpha beta gamma"
    assert hits[0]["score"] == 1
