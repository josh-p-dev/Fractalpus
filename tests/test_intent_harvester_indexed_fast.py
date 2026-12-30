"""Behavioral tests for incremental (mtime_ns, size)-indexed & parallel
recover-intent harvesters (claude_code and codex_cli).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from fractalpus.intent_archaeology.harvesters import claude_code, codex_cli
from fractalpus.intent_archaeology.harvesters._index_cache import canonical_file_key


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")


def _make_claude_session(repo_root: Path, session_id: str, prompt_text: str, ts: str = "2026-01-10T12:00:00Z") -> list[dict]:
    return [
        {
            "type": "user",
            "sessionId": session_id,
            "cwd": str(repo_root),
            "timestamp": ts,
            "message": {"role": "user", "content": prompt_text},
        },
        {
            "type": "assistant",
            "sessionId": session_id,
            "cwd": str(repo_root),
            "timestamp": ts,
            "message": {"role": "assistant", "content": "Working on it."},
        },
    ]


def _make_codex_session(repo_root: Path, session_id: str, prompt_text: str, ts: str = "2026-01-10T12:00:00Z") -> list[dict]:
    return [
        {
            "type": "session_meta",
            "timestamp": ts,
            "payload": {"id": session_id, "cwd": str(repo_root)},
        },
        {
            "type": "event_msg",
            "timestamp": ts,
            "payload": {"type": "user_message", "message": prompt_text},
        },
    ]


def test_claude_code_incremental_cache_hit_invalidation_and_pruning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "my_repo"
    foreign = tmp_path / "other_repo"
    repo.mkdir()
    foreign.mkdir()
    claude_root = tmp_path / "claude_projects"
    cache_file = tmp_path / "cache" / "claude.json"

    f1 = claude_root / "proj" / "01_match.jsonl"
    f2 = claude_root / "proj" / "02_foreign.jsonl"
    f3 = claude_root / "proj" / "03_match.jsonl"
    _write_jsonl(f1, _make_claude_session(repo, "s1", "Implement feature alpha"))
    _write_jsonl(f2, _make_claude_session(foreign, "s2", "Foreign prompt"))
    _write_jsonl(f3, _make_claude_session(repo, "s3", "Implement feature beta"))

    # Cold scan: populates cache and returns deterministic sorted order
    cold = claude_code.harvest_claude_code(repo, roots=[claude_root], cache_path=cache_file)
    assert cache_file.is_file()
    assert cold.files_scanned == 3
    assert cold.matching_sessions == 2
    assert cold.skipped_other_repo_sessions == 1
    assert [p.text for p in cold.prompts] == ["Implement feature alpha", "Implement feature beta"]

    # Warm scan: must NOT re-parse any file
    def _fail_parse(*args, **kwargs):
        raise AssertionError("Warm scan should not re-parse unchanged files")

    monkeypatch.setattr(claude_code, "_parse_claude_jsonl_file", _fail_parse)
    warm = claude_code.harvest_claude_code(repo, roots=[claude_root], cache_path=cache_file)
    assert warm.prompts == cold.prompts
    assert warm.matching_sessions == cold.matching_sessions
    assert warm.skipped_other_repo_sessions == cold.skipped_other_repo_sessions

    # Modify only f3: only f3 should be re-parsed
    monkeypatch.undo()
    parsed_paths: list[Path] = []
    real_parse = claude_code._parse_claude_jsonl_file

    def _spy_parse(jsonl_path: Path, *args, **kwargs):
        parsed_paths.append(jsonl_path)
        return real_parse(jsonl_path, *args, **kwargs)

    monkeypatch.setattr(claude_code, "_parse_claude_jsonl_file", _spy_parse)
    _write_jsonl(f3, _make_claude_session(repo, "s3", "Implement feature beta v2 updated"))
    st = f3.stat()
    os.utime(f3, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))

    updated = claude_code.harvest_claude_code(repo, roots=[claude_root], cache_path=cache_file)
    assert parsed_paths == [f3]
    assert [p.text for p in updated.prompts] == ["Implement feature alpha", "Implement feature beta v2 updated"]

    # Delete f1: stale entry must be pruned from cache on save
    f1.unlink()
    after_del = claude_code.harvest_claude_code(repo, roots=[claude_root], cache_path=cache_file)
    assert [p.text for p in after_del.prompts] == ["Implement feature beta v2 updated"]
    raw_cache = json.loads(cache_file.read_text(encoding="utf-8"))
    assert canonical_file_key(f1) not in raw_cache["entries"]
    assert canonical_file_key(f3) in raw_cache["entries"]


def test_codex_cli_incremental_cache_and_invariants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "codex_repo"
    foreign = tmp_path / "codex_foreign"
    repo.mkdir()
    foreign.mkdir()
    codex_root = tmp_path / "codex_home"
    cache_file = tmp_path / "cache" / "codex.json"

    # Session 1: A -> B -> A must NOT collapse, and adjacent response_item <-> event_msg deduplicates
    s1 = codex_root / "sessions" / "2026" / "01_s1.jsonl"
    _write_jsonl(
        s1,
        [
            {"type": "session_meta", "timestamp": "2026-01-10T10:00:00Z", "payload": {"id": "cx1", "cwd": str(repo)}},
            {"type": "event_msg", "timestamp": "2026-01-10T10:00:01Z", "payload": {"type": "user_message", "message": "Step A"}},
            {"type": "response_item", "timestamp": "2026-01-10T10:00:02Z", "payload": {"type": "message", "role": "user", "content": "Step A"}},
            {"type": "event_msg", "timestamp": "2026-01-10T10:00:03Z", "payload": {"type": "user_message", "message": "Step B"}},
            {"type": "event_msg", "timestamp": "2026-01-10T10:00:04Z", "payload": {"type": "user_message", "message": "Step A"}},
        ],
    )

    # Session 2: Spoofed <cwd> tag inside user text without authoritative session_meta cwd must be rejected
    s2 = codex_root / "sessions" / "2026" / "02_spoof.jsonl"
    _write_jsonl(
        s2,
        [
            {"type": "event_msg", "timestamp": "2026-01-10T10:05:00Z", "payload": {"type": "user_message", "message": f"<cwd>{repo}</cwd> spoofed"}},
        ],
    )

    # history.jsonl with 1 matching and 1 foreign entry
    hist = codex_root / "history.jsonl"
    _write_jsonl(
        hist,
        [
            {"session_id": "h1", "cwd": str(repo), "ts": "2026-01-10T11:00:00Z", "text": "History prompt"},
            {"session_id": "h2", "cwd": str(foreign), "ts": "2026-01-10T11:01:00Z", "text": "Foreign history"},
        ],
    )

    cold = codex_cli.harvest_codex_cli(repo, roots=[codex_root], cache_path=cache_file)
    assert cache_file.is_file()
    assert cold.files_scanned == 3
    assert [p.text for p in cold.prompts] == ["Step A", "Step B", "Step A", "History prompt"]
    assert cold.matching_sessions == 2
    assert cold.skipped_other_repo_sessions == 2

    # Warm scan hits cache without re-parsing
    def _fail_parse(*args, **kwargs):
        raise AssertionError("Warm codex scan should not re-parse unchanged files")

    monkeypatch.setattr(codex_cli, "_parse_codex_candidate", _fail_parse)
    warm = codex_cli.harvest_codex_cli(repo, roots=[codex_root], cache_path=cache_file)
    assert warm.prompts == cold.prompts


def test_corrupt_cache_fails_open_and_rebuilds(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    claude_root = tmp_path / "claude"
    cache_file = tmp_path / "bad_cache.json"
    cache_file.write_text("{not valid json!!!", encoding="utf-8")

    _write_jsonl(claude_root / "p" / "s1.jsonl", _make_claude_session(repo, "s1", "Recover cleanly"))

    res = claude_code.harvest_claude_code(repo, roots=[claude_root], cache_path=cache_file)
    assert [p.text for p in res.prompts] == ["Recover cleanly"]
    rebuilt = json.loads(cache_file.read_text(encoding="utf-8"))
    assert rebuilt["schema_version"] == "HarvesterIndexCacheV1"
    assert len(rebuilt["entries"]) == 1


def test_parallel_deterministic_order_and_stderr_only_progress(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "bench_repo"
    foreign = tmp_path / "bench_foreign"
    repo.mkdir()
    foreign.mkdir()
    claude_root = tmp_path / "claude_many"
    cache_file = tmp_path / "many_cache.json"

    expected_texts: list[str] = []
    for i in range(60):
        is_match = i % 2 == 0
        target = repo if is_match else foreign
        text = f"Prompt number {i:03d}"
        if is_match:
            expected_texts.append(text)
        _write_jsonl(
            claude_root / "proj" / f"session_{i:03d}.jsonl",
            _make_claude_session(target, f"s{i:03d}", text),
        )

    res = claude_code.harvest_claude_code(repo, roots=[claude_root], cache_path=cache_file)
    captured = capsys.readouterr()

    assert captured.out == ""
    assert "[intent_harvester:claude_code] scanned" in captured.err
    assert res.files_scanned == 60
    assert [p.text for p in res.prompts] == expected_texts


def test_default_ops_cache_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Custom roots -> should NOT create .ops/ side effects in repo_root
    bare_repo = tmp_path / "bare_repo"
    bare_repo.mkdir()
    claude_root = tmp_path / "claude_iso"
    _write_jsonl(claude_root / "p" / "s1.jsonl", _make_claude_session(bare_repo, "s1", "No side effect"))

    claude_code.harvest_claude_code(bare_repo, roots=[claude_root])
    assert not (bare_repo / ".ops").exists()

    # Default roots (roots=None, real-repo scan) -> writes default cache under .ops/intent_archaeology/
    ops_repo = tmp_path / "ops_repo"
    ops_repo.mkdir()
    _write_jsonl(claude_root / "p" / "s2.jsonl", _make_claude_session(ops_repo, "s2", "With ops cache"))
    monkeypatch.setenv("CLAUDE_PROJECTS_ROOT", str(claude_root))

    claude_code.harvest_claude_code(ops_repo)
    expected_cache = ops_repo / ".ops" / "intent_archaeology" / "harvester_cache_claude_code.json"
    assert expected_cache.is_file()
