"""Behavioral tests for #8360: O(1) recover-intent detect cache & workspace= match."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from fractalpus.intent_archaeology.airgap import AIRGAP_REL_DIR
from fractalpus.intent_archaeology.harvesters import (
    DETECT_CACHE_FILENAME,
    DIR_INDEX_FILENAME,
    NEGATIVE_CACHE_TTL_S,
    detect_unmined_repo_intent,
)
from fractalpus.intent_archaeology.harvesters.antigravity import (
    _process_single_session,
    _session_workspace_status,
)


def _write_transcript(session_dir: Path, lines: list[dict[str, object]]) -> Path:
    logs_dir = session_dir / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    tfile = logs_dir / "transcript.jsonl"
    tfile.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    return tfile


def test_warm_dir_index_fast_and_reserves_codex_budget(tmp_path: Path) -> None:
    repo = tmp_path / "target_repo"
    repo.mkdir()
    brain_root = tmp_path / "brain"
    brain_root.mkdir()
    codex_root = tmp_path / "codex"
    codex_root.mkdir()
    claude_root = tmp_path / "claude"
    claude_root.mkdir()

    # Create a large synthetic brain directory tree (no transcripts inside noise dirs).
    for i in range(400):
        (brain_root / f"noise-{i:04d}").mkdir()

    # Add one matching codex history entry so we verify _run_codex_probe() runs in its reserved slice.
    hist = codex_root / "history.jsonl"
    hist.write_text(
        json.dumps({"cwd": str(repo), "text": "hello codex"}) + "\n",
        encoding="utf-8",
    )

    extra_roots = {
        "antigravity": brain_root,
        "codex_cli": codex_root,
        "claude_code": claude_root,
    }

    # Cold scan builds persistent dir-mtime index.
    cold = detect_unmined_repo_intent(
        repo,
        extra_roots=extra_roots,
        time_budget_ms=5000.0,
        use_cache=True,
        write_cache=True,
    )
    assert cold.should_trigger is True
    assert "codex_cli" in cold.harnesses_detected
    dir_index_path = repo / ".ops" / DIR_INDEX_FILENAME
    assert dir_index_path.is_file()

    # Warm probe with fresh detect cache bypassed (force dir-index path) must finish <150ms
    # and still execute _run_codex_probe().
    detect_cache_path = repo / AIRGAP_REL_DIR / DETECT_CACHE_FILENAME
    if detect_cache_path.is_file():
        detect_cache_path.unlink()

    t0 = time.perf_counter()
    warm = detect_unmined_repo_intent(
        repo,
        extra_roots=extra_roots,
        time_budget_ms=500.0,
        use_cache=True,
        write_cache=False,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 150.0
    assert warm.should_trigger is True
    assert "codex_cli" in warm.harnesses_detected


def test_negative_scan_writes_short_ttl_cache_and_expires(tmp_path: Path) -> None:
    repo = tmp_path / "empty_repo"
    repo.mkdir()
    brain_root = tmp_path / "brain"
    brain_root.mkdir()
    codex_root = tmp_path / "codex"
    codex_root.mkdir()
    claude_root = tmp_path / "claude"
    claude_root.mkdir()

    extra_roots = {
        "antigravity": brain_root,
        "codex_cli": codex_root,
        "claude_code": claude_root,
    }

    first = detect_unmined_repo_intent(
        repo,
        extra_roots=extra_roots,
        time_budget_ms=500.0,
        use_cache=True,
        write_cache=True,
        cache_ttl_s=300.0,
    )
    assert first.should_trigger is False
    assert first.cache_hit is False

    cache_path = repo / AIRGAP_REL_DIR / DETECT_CACHE_FILENAME
    assert cache_path.is_file()

    # Second call immediately returns cached negative result.
    second = detect_unmined_repo_intent(
        repo,
        extra_roots=extra_roots,
        time_budget_ms=500.0,
        use_cache=True,
        write_cache=False,
        cache_ttl_s=300.0,
    )
    assert second.should_trigger is False
    assert second.cache_hit is True

    # Age cache beyond NEGATIVE_CACHE_TTL_S (but still well below cache_ttl_s=300).
    payload = json.loads(cache_path.read_text(encoding="utf-8"))
    payload["cached_at_epoch"] = time.time() - (NEGATIVE_CACHE_TTL_S + 5.0)
    cache_path.write_text(json.dumps(payload), encoding="utf-8")

    third = detect_unmined_repo_intent(
        repo,
        extra_roots=extra_roots,
        time_budget_ms=500.0,
        use_cache=True,
        write_cache=False,
        cache_ttl_s=300.0,
    )
    assert third.cache_hit is False


def test_antigravity_matches_system_message_workspace_kv(tmp_path: Path) -> None:
    repo = tmp_path / "alpha_repo"
    repo.mkdir()
    other_repo = tmp_path / "beta_repo"
    other_repo.mkdir()

    session_dir = tmp_path / "brain" / "sess-kv"
    _write_transcript(
        session_dir,
        [
            {
                "type": "system_message",
                "content": f"workspace={repo.as_posix()} mode=autonomous\nAdditional context",
            },
            {
                "type": "user_input",
                "source": "user_explicit",
                "content": "<USER_REQUEST>Fix cache timeout</USER_REQUEST>",
            },
        ],
    )

    _key, scanned, matched, _hit, prompts, _entry = _process_single_session(
        "root",
        "sess-kv",
        str(session_dir),
        resolved_root=repo.resolve(),
        needle_lower=repo.name.lower().encode("utf-8"),
        cached_entries={},
        deadline=None,
    )
    assert scanned is True
    assert matched is True
    assert len(prompts) == 1
    assert prompts[0].text == "Fix cache timeout"

    # Adversarial check: mismatched repo returns matched=False.
    _key2, scanned2, matched2, _hit2, prompts2, _entry2 = _process_single_session(
        "root",
        "sess-kv",
        str(session_dir),
        resolved_root=other_repo.resolve(),
        needle_lower=other_repo.name.lower().encode("utf-8"),
        cached_entries={},
        deadline=None,
    )
    assert scanned2 is True
    assert matched2 is False
    assert prompts2 == []


def test_antigravity_matches_planner_response_tool_args(tmp_path: Path) -> None:
    repo = tmp_path / "gamma_repo"
    repo.mkdir()
    other_repo = tmp_path / "delta_repo"
    other_repo.mkdir()
    (other_repo / ".git").mkdir()

    target_file = repo / "src" / "main.py"
    target_file.parent.mkdir(parents=True)
    target_file.write_text("pass\n", encoding="utf-8")

    rec_match = {
        "type": "planner_response",
        "tool_calls": [{"name": "read_file", "args": {"Path": str(target_file)}}],
    }
    assert _session_workspace_status(rec_match, repo.resolve()) is True

    rec_mismatch = {
        "type": "planner_response",
        "tool_calls": [{"name": "read_file", "args": {"Path": str(other_repo / "foo.py")}}],
    }
    assert _session_workspace_status(rec_mismatch, repo.resolve()) is False
    assert os.path.isdir(repo)
