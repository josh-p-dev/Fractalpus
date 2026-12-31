"""Behavioral regression tests for #4338: fast parallel Antigravity harvester,
batch-chunked doctrine capture with loud max_tokens_exceeded failure, and
active-shift deferral guard in local_self_upgrade + daemon_supervisor.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest

from fractalpus import local_self_upgrade as lsu
from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
from fractalpus.doctrine import capture as doctrine_capture
from fractalpus.intent_archaeology.harvesters import antigravity as ag


def _init_git_repo(repo: Path, *, branch: str = "main") -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    for args in (
        ("init", "-b", branch),
        ("config", "user.email", "test@example.com"),
        ("config", "user.name", "Test User"),
    ):
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
    (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
    return repo


def _write_ag_session(
    brain_root: Path,
    session_id: str,
    workspace: Path,
    user_text: str,
    *,
    write_full: bool = False,
    full_extra_line: str | None = None,
    compact_only: bool = True,
    timestamp: str = "2026-12-29T01:00:00Z",
) -> tuple[Path, Path | None]:
    logs_dir = brain_root / session_id / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    records = [
        {"role": "system", "content": f"Active Workspaces:\n- {workspace}\n"},
        {"role": "user", "timestamp": timestamp, "content": f"<USER_REQUEST>\n{user_text}\n</USER_REQUEST>"},
    ]
    compact_path = logs_dir / "transcript.jsonl"
    full_path: Path | None = None
    if compact_only:
        compact_path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    if write_full:
        full_records = list(records)
        if full_extra_line:
            full_records.append(
                {
                    "role": "user",
                    "timestamp": "2026-12-29T01:05:00Z",
                    "content": f"<USER_REQUEST>\n{full_extra_line}\n</USER_REQUEST>",
                }
            )
        full_path = logs_dir / "transcript_full.jsonl"
        full_path.write_text("\n".join(json.dumps(r) for r in full_records) + "\n", encoding="utf-8")
    return compact_path, full_path


# ---------------------------------------------------------------------------
# 1. Parallel Antigravity Harvester: pre-filter, cache, invalidation, stderr
# ---------------------------------------------------------------------------


def test_antigravity_prefilter_skips_full_transcript_for_non_matching_sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target_repo = _init_git_repo(tmp_path / "TargetAlpha")
    other_repo = tmp_path / "OtherBeta"
    other_repo.mkdir()
    brain_root = tmp_path / "brain"

    _write_ag_session(
        brain_root,
        "sess-match",
        target_repo,
        "Ship fast parallel harvest for TargetAlpha",
        write_full=True,
        full_extra_line="Second turn from full transcript",
    )
    _, non_match_full = _write_ag_session(
        brain_root,
        "sess-other",
        other_repo,
        "Unrelated work in another repository",
        write_full=True,
    )
    _, spoof_full = _write_ag_session(
        brain_root,
        "sess-spoof",
        other_repo,
        "Mentioning TargetAlpha in a user turn must not trigger full read",
        write_full=True,
    )
    # Full-only session (compact absent) MUST still be discovered losslessly.
    _write_ag_session(
        brain_root,
        "sess-full-only",
        target_repo,
        "Full-only session prompt must not be lost",
        compact_only=False,
        write_full=True,
    )

    counted_paths: list[Path] = []
    real_count = ag._count_non_empty_lines

    def spy_count(path: Path) -> int | None:
        counted_paths.append(path)
        return real_count(path)

    monkeypatch.setattr(ag, "_count_non_empty_lines", spy_count)

    res = ag.harvest_antigravity(target_repo, roots=[brain_root])
    captured = capsys.readouterr()

    # stdout MUST stay completely clean; progress goes ONLY to stderr.
    assert captured.out == ""
    assert "[recover-intent] scanned 4/4 sessions" in captured.err

    # Non-matching and foreign-mentioning sessions MUST never count lines on transcript_full.jsonl.
    assert non_match_full not in counted_paths
    assert spoof_full not in counted_paths

    texts = {p.text for p in res.prompts}
    assert "Ship fast parallel harvest for TargetAlpha" in texts
    assert "Full-only session prompt must not be lost" in texts
    assert "Unrelated work in another repository" not in texts
    assert "Mentioning TargetAlpha in a user turn must not trigger full read" not in texts
    assert res.matching_sessions == 2
    assert res.skipped_other_repo_sessions == 2


def test_antigravity_incremental_cache_warm_hit_and_invalidation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_repo = _init_git_repo(tmp_path / "CacheRepo")
    other_repo = tmp_path / "UnrelatedRepo"
    other_repo.mkdir()
    brain_root = tmp_path / "brain"

    match_compact, _ = _write_ag_session(
        brain_root,
        "sess-match",
        target_repo,
        "Original prompt text",
    )
    _write_ag_session(
        brain_root,
        "sess-other",
        other_repo,
        "Other prompt text",
    )

    # Cold run builds gitignored harvest_index.json
    cold = ag.harvest_antigravity(target_repo, roots=[brain_root])
    assert cold.matching_sessions == 1
    assert cold.files_scanned == 2
    assert [p.text for p in cold.prompts] == ["Original prompt text"]

    index_path = target_repo / ".ops" / "intent_archaeology" / ag.HARVEST_INDEX_FILENAME
    assert index_path.is_file()
    check_ignore = subprocess.run(
        ["git", "-C", str(target_repo), "check-ignore", "-q", ".ops/intent_archaeology/harvest_index.json"],
        check=False,
    )
    assert check_ignore.returncode == 0

    # Warm run must NOT re-scan transcript files when signatures match.
    scan_calls: list[Path] = []
    real_scan = ag._scan_transcript_file

    def spy_scan(path: Path, *args: Any, **kwargs: Any) -> Any:
        scan_calls.append(path)
        return real_scan(path, *args, **kwargs)

    monkeypatch.setattr(ag, "_scan_transcript_file", spy_scan)

    warm = ag.harvest_antigravity(target_repo, roots=[brain_root])
    assert scan_calls == []
    assert warm.matching_sessions == 1
    assert warm.files_scanned == 2
    assert [p.text for p in warm.prompts] == ["Original prompt text"]

    # Modifying file content/mtime invalidates ONLY that session and re-extracts losslessly.
    updated_records = [
        {"role": "system", "content": f"Active Workspaces:\n- {target_repo}\n"},
        {"role": "user", "timestamp": "2026-12-29T01:00:00Z", "content": "<USER_REQUEST>\nUpdated prompt text\n</USER_REQUEST>"},
    ]
    match_compact.write_text("\n".join(json.dumps(r) for r in updated_records) + "\n", encoding="utf-8")
    bumped_t = time.time() + 5.0
    os.utime(match_compact, (bumped_t, bumped_t))

    refreshed = ag.harvest_antigravity(target_repo, roots=[brain_root])
    assert match_compact in scan_calls
    assert [p.text for p in refreshed.prompts] == ["Updated prompt text"]


def test_antigravity_corrupt_cache_fails_open(tmp_path: Path) -> None:
    target_repo = _init_git_repo(tmp_path / "CorruptCacheRepo")
    brain_root = tmp_path / "brain"
    _write_ag_session(brain_root, "sess-1", target_repo, "Recovered despite corrupt cache")

    index_path = target_repo / ".ops" / "intent_archaeology" / ag.HARVEST_INDEX_FILENAME
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index_path.write_text("{corrupt json", encoding="utf-8")

    res = ag.harvest_antigravity(target_repo, roots=[brain_root])
    assert res.matching_sessions == 1
    assert [p.text for p in res.prompts] == ["Recovered despite corrupt cache"]


# ---------------------------------------------------------------------------
# 2. Doctrine Capture: batch chunking, dedup, loud max_tokens_exceeded failure
# ---------------------------------------------------------------------------


def test_doctrine_capture_chunks_batches_and_deduplicates_candidates(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    prompts = [
        {
            "prompt_id": f"p-{i}",
            "source_harness": "antigravity",
            "text": f"Principle {i}: " + ("keep deterministic invariants explicit. " * 25),
        }
        for i in range(6)
    ]
    seen_batches: list[list[str]] = []

    def fake_s1(batch: list[Any], _existing: list[dict[str, Any]]) -> dict[str, Any]:
        seen_batches.append([p.prompt_id for p in batch])
        return {
            "ok": True,
            "has_new_doctrine": True,
            "selected_prompt_ids": [batch[0].prompt_id],
        }

    dup_candidate = {
        "doctrine_id": "DOC-900",
        "slug": "explicit-invariants",
        "title": "Explicit Deterministic Invariants",
        "principle": "Keep formal checks deterministic and semantic decisions routed to models.",
        "anti_pattern": "Mixing brittle regexes with semantic judgment.",
        "generator_reasoning": "Separating formal checks from semantics avoids drift.",
        "known_flattening_modes": ["Replacing judgment with keyword matching."],
        "constituent_channel": "Hosted S1 triage with S2 escalation.",
        "three_gear_division": {
            "system_0": "Validate exact invariants.",
            "system_1": "Route semantics.",
            "system_2": "Synthesize principles.",
        },
        "audit_question": "Are formal and semantic layers separated?",
        "rubric": {
            "aligned": "Clear layer boundary.",
            "violation": "Semantic rule encoded as regex.",
            "escalate": "Unclear boundary.",
        },
        "repetition_rank": 1,
        "repetition_count": 3,
        "status": "candidate",
    }

    captured_selected: list[str] = []

    def fake_s2(snapshot: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        captured_selected.extend(p["prompt_id"] for p in snapshot["new_prompts"])
        # Return duplicate candidate entries to verify deduplication.
        return {"candidates": [dict(dup_candidate), dict(dup_candidate)]}

    receipt = doctrine_capture.run_doctrine_capture(
        tmp_path,
        harvester=lambda *_a, **_kw: prompts,
        s1_client=fake_s1,
        s2_client=fake_s2,
        s1_batch_char_budget=1800,
    )
    assert receipt["ok"] is True
    assert receipt["status"] == "captured"
    assert len(seen_batches) >= 3
    assert sum(len(b) for b in seen_batches) == 6
    assert len(captured_selected) == len(seen_batches)
    assert len(receipt["candidates"]) == 1
    assert receipt["candidates"][0]["doctrine_id"] == "DOC-900"


def test_doctrine_capture_fails_loudly_on_max_tokens_exceeded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _init_git_repo(tmp_path)
    monkeypatch.setattr(doctrine_capture, "_is_jev_available", lambda: True)
    monkeypatch.setattr(doctrine_capture, "_is_openrouter_available", lambda: True)

    fake_decision = types.SimpleNamespace(
        status="error",
        answer=None,
        http_error_summary="max_tokens_exceeded: input exceeded context limit",
        fallback_reason=None,
        error_code="max_tokens_exceeded",
    )
    monkeypatch.setattr(
        "fractalpus.jev_adapter.ask_pack",
        lambda *_a, **_kw: fake_decision,
    )

    receipt = doctrine_capture.run_doctrine_capture(
        tmp_path,
        harvester=lambda *_a, **_kw: [
            {
                "prompt_id": "p-big-1",
                "source_harness": "antigravity",
                "text": "Ensure semantic triage never silently swallows token limit failures.",
            }
        ],
    )
    assert receipt["ok"] is False
    assert receipt["status"] == "max_tokens_exceeded"
    assert receipt["candidates"] == []
    assert "max_tokens_exceeded" in receipt["reason"]


# ---------------------------------------------------------------------------
# 3. local_self_upgrade + daemon_supervisor active-shift deferral guard
# ---------------------------------------------------------------------------


def test_local_self_upgrade_defers_when_active_shift_present_and_proceeds_when_clear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_git_repo(tmp_path / "upgrade_repo", branch="main")
    (repo / "plugin.json").write_text('{"name":"fractalpus","version":"5.6.1"}\n', encoding="utf-8")
    shifts_dir = repo / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    card_path = shifts_dir / "active-l1.json"
    card_path.write_text(
        json.dumps(
            {
                "conversation_id": "cid-live-l1",
                "level": "L1",
                "role": "l1_coordinator",
                "status": "active",
                "pid": os.getpid(),
            }
        ),
        encoding="utf-8",
    )

    # Default behavior hot-swaps live even during active shifts (zero infinite deferral).
    res_default = lsu.run_local_self_upgrade(repo, dry_run=True, probe_where=False)
    assert res_default["ok"] is True
    assert res_default.get("deferred") is not True
    assert res_default["dry_run"] is True

    # Opt-in defer_if_active=True defers while an active shift is running.
    res_deferred = lsu.run_local_self_upgrade(
        repo,
        dry_run=False,
        probe_where=False,
        defer_if_active=True,
    )
    assert res_deferred["ok"] is True
    assert res_deferred["deferred"] is True
    assert res_deferred["reason"] == "active_shifts_running"
    assert res_deferred["active_shifts"] == 1
    assert res_deferred["active_shift_ids"] == ["cid-live-l1"]
    assert res_deferred["mcp_recycled_pids"] == []

    # Excluding self CID clears the deferral guard.
    res_self_excluded = lsu.run_local_self_upgrade(
        repo,
        dry_run=True,
        probe_where=False,
        exclude_cids=("cid-live-l1",),
        defer_if_active=True,
    )
    assert res_self_excluded["ok"] is True
    assert res_self_excluded.get("deferred") is not True
    assert res_self_excluded["dry_run"] is True

    # Marking shift retired clears the deferral guard.
    card_path.write_text(
        json.dumps({"conversation_id": "cid-live-l1", "status": "retired"}),
        encoding="utf-8",
    )
    res_retired = lsu.run_local_self_upgrade(
        repo,
        dry_run=True,
        probe_where=False,
        defer_if_active=True,
    )
    assert res_retired["ok"] is True
    assert res_retired.get("deferred") is not True
    assert res_retired["dry_run"] is True

    # Dead PID shift card is treated as stale (not wedging upgrades forever).
    card_path.write_text(
        json.dumps({"conversation_id": "cid-dead", "status": "active", "pid": 99999999}),
        encoding="utf-8",
    )
    monkeypatch.setattr(lsu, "_is_pid_alive_safe", lambda _pid: False)
    res_dead = lsu.run_local_self_upgrade(
        repo,
        dry_run=True,
        probe_where=False,
        defer_if_active=True,
    )
    assert res_dead["ok"] is True
    assert res_dead.get("deferred") is not True


def test_daemon_supervisor_local_self_upgrade_defers_on_active_shifts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_git_repo(tmp_path / "sup_repo", branch="main")
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    card_path = shifts_dir / "l0.json"
    card_path.write_text(
        json.dumps(
            {
                "conversation_id": "cid-active-l0",
                "level": "L0",
                "status": "active",
                "pid": os.getpid(),
            }
        ),
        encoding="utf-8",
    )

    sup = AutopilotDaemonSupervisor(
        repo_dir=repo,
        shifts_dir=shifts_dir,
        subsystems=("local_self_upgrade",),
    )

    called_upgrade = 0

    def fake_upgrade(**_kw: Any) -> dict[str, Any]:
        nonlocal called_upgrade
        called_upgrade += 1
        return {"ok": True, "status": "upgraded"}

    monkeypatch.setattr(lsu, "run_local_self_upgrade", fake_upgrade)

    # Default hot-swap runs live even with an active L0 shift.
    live_default = sup._run_local_self_upgrade(dry_run=False)
    assert called_upgrade == 1
    assert live_default["ok"] is True
    assert live_default["status"] == "upgraded"

    # Explicit opt-in defer_if_active=True defers when active shift is present.
    deferred = sup._run_local_self_upgrade(dry_run=False, defer_if_active=True)
    assert deferred["ok"] is True
    assert deferred["deferred"] is True
    assert deferred["reason"] == "active_shifts_running"
    assert deferred["active_shifts"] == 1
    assert called_upgrade == 1

    # Clear active shift -> normal execution path runs even with defer_if_active=True.
    card_path.write_text(
        json.dumps({"conversation_id": "cid-active-l0", "status": "completed"}),
        encoding="utf-8",
    )
    normal = sup._run_local_self_upgrade(dry_run=False, defer_if_active=True)
    assert called_upgrade == 2
    assert normal["ok"] is True
    assert normal["status"] == "upgraded"
    assert sys.executable  # sanity
