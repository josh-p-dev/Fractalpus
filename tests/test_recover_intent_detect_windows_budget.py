"""Regression tests for recover-intent detect Windows budget, truncated JSONL headers, and caching."""

from __future__ import annotations

import json
import os
from pathlib import Path
import time

import pytest

from fractalpus import cli as fractalpus_cli
from fractalpus.intent_archaeology.airgap import AIRGAP_REL_DIR, CORPUS_FILENAME
from fractalpus.intent_archaeology.harvesters import (
    DETECT_CACHE_FILENAME,
    detect_unmined_repo_intent,
)


def _make_truncated_antigravity_session(
    brain_root: Path,
    session_id: str,
    workspace_path: str,
    secret_marker: str,
    *,
    filename: str = "transcript.jsonl",
) -> Path:
    logs_dir = brain_root / session_id / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    escaped_ws = workspace_path.replace("\\", "\\\\")
    # Build a single JSONL line longer than 16KB so head reads truncate mid-line.
    padding = "x" * 18000
    line = (
        f'{{"step_index":0,"type":"USER_INPUT","content":"<USER_REQUEST>'
        f'Active Workspaces:\\n- {escaped_ws}\\n{secret_marker} {padding}</USER_REQUEST>"}}'
    )
    tfile = logs_dir / filename
    tfile.write_text(line + "\n", encoding="utf-8")
    return tfile


def _make_truncated_codex_session(
    codex_root: Path,
    rel_name: str,
    cwd: str,
    secret_marker: str,
) -> Path:
    sess_file = codex_root / "sessions" / "2026" / "12" / "27" / rel_name
    sess_file.parent.mkdir(parents=True, exist_ok=True)
    escaped_cwd = cwd.replace("\\", "\\\\")
    padding = "y" * 18000
    line = (
        f'{{"type":"session_meta","payload":{{"id":"codex-trunc","cwd":"{escaped_cwd}",'
        f'"instructions":"{secret_marker} {padding}"}}}}'
    )
    sess_file.write_text(line + "\n", encoding="utf-8")
    return sess_file


def _empty_stores(tmp_path: Path) -> dict[str, Path]:
    ag = tmp_path / "ag_brain"
    cl = tmp_path / "claude_projects"
    cx = tmp_path / "codex_home"
    ag.mkdir()
    cl.mkdir()
    cx.mkdir()
    return {"antigravity": ag, "claude_code": cl, "codex_cli": cx}


def test_detect_handles_truncated_antigravity_and_codex_headers_without_leaking_content(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "my_repo"
    repo.mkdir()
    stores = _empty_stores(tmp_path)
    secret = "TOP_SECRET_PROMPT_MARKER_9911"

    _make_truncated_antigravity_session(
        stores["antigravity"],
        "conv-trunc-ag",
        str(repo),
        secret,
        filename="transcript.jsonl",
    )
    _make_truncated_codex_session(
        stores["codex_cli"],
        "rollout-trunc.jsonl",
        str(repo),
        secret,
    )

    trigger = detect_unmined_repo_intent(
        repo,
        extra_roots=stores,
        time_budget_ms=500.0,
        use_cache=False,
        write_cache=False,
    )
    assert trigger.should_trigger is True
    assert trigger.budget_exhausted is False
    assert set(trigger.harnesses_detected) == {"antigravity", "codex_cli"}
    assert trigger.unmined_sessions_detected == 2
    assert trigger.cache_hit is False

    serialized = json.dumps(trigger.to_dict())
    assert secret not in serialized
    assert not (repo / ".ops").exists()


def test_detect_truncated_json_rejects_sibling_repo_prefix_collision(tmp_path: Path) -> None:
    repo = tmp_path / "fractal_app"
    sibling = tmp_path / "fractal_app-wt-other"
    repo.mkdir()
    sibling.mkdir()
    stores = _empty_stores(tmp_path)

    _make_truncated_antigravity_session(
        stores["antigravity"],
        "conv-sibling-ag",
        str(sibling),
        "SIBLING_PROMPT",
    )
    _make_truncated_codex_session(
        stores["codex_cli"],
        "rollout-sibling.jsonl",
        str(sibling),
        "SIBLING_CODEX",
    )

    trigger = detect_unmined_repo_intent(
        repo,
        extra_roots=stores,
        time_budget_ms=500.0,
        use_cache=False,
        write_cache=False,
    )
    assert trigger.should_trigger is False
    assert trigger.harnesses_detected == ()
    assert trigger.unmined_sessions_detected == 0
    assert trigger.budget_exhausted is False


def test_detect_cache_roundtrip_hook_mode_and_invalidation(tmp_path: Path) -> None:
    repo = tmp_path / "cached_repo"
    repo.mkdir()
    stores = _empty_stores(tmp_path)
    secret = "NEVER_CACHE_THIS_PROMPT_7722"

    _make_truncated_antigravity_session(
        stores["antigravity"],
        "conv-cached",
        str(repo),
        secret,
    )

    # First scan writes cache
    cold = detect_unmined_repo_intent(
        repo,
        extra_roots=stores,
        time_budget_ms=500.0,
        write_cache=True,
    )
    assert cold.should_trigger is True
    assert cold.cache_hit is False
    assert cold.budget_exhausted is False

    cache_path = repo / AIRGAP_REL_DIR / DETECT_CACHE_FILENAME
    assert cache_path.is_file()
    raw_cache = cache_path.read_text(encoding="utf-8")
    assert secret not in raw_cache

    # Hook mode hits cache well under 20ms without scanning stores again
    warm = detect_unmined_repo_intent(
        repo,
        extra_roots=stores,
        time_budget_ms=20.0,
        hook_mode=True,
        use_cache=True,
    )
    assert warm.cache_hit is True
    assert warm.should_trigger is True
    assert warm.budget_exhausted is False
    assert warm.harnesses_detected == ("antigravity",)
    assert warm.elapsed_ms < 20.0

    # Updating mined corpus marker invalidates cache automatically
    corpus_file = repo / AIRGAP_REL_DIR / CORPUS_FILENAME
    corpus_file.parent.mkdir(parents=True, exist_ok=True)
    corpus_file.write_text("", encoding="utf-8")
    future_ts = time.time() + 10.0
    os.utime(corpus_file, (future_ts, future_ts))

    after_mine = detect_unmined_repo_intent(
        repo,
        extra_roots=stores,
        time_budget_ms=500.0,
        hook_mode=True,
        use_cache=True,
    )
    assert after_mine.cache_hit is False
    assert after_mine.already_mined is True
    assert after_mine.should_trigger is False
    assert after_mine.recommended_action == "already_up_to_date"


def test_detect_cli_split_budgets_and_no_cache_flag(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "cli_repo"
    repo.mkdir()
    stores = _empty_stores(tmp_path)
    _make_truncated_antigravity_session(
        stores["antigravity"],
        "conv-cli",
        str(repo),
        "CLI_SECRET_MARKER",
    )

    common = [
        "recover-intent",
        "detect",
        "--repo-root", str(repo),
        "--antigravity-root", str(stores["antigravity"]),
        "--claude-root", str(stores["claude_code"]),
        "--codex-root", str(stores["codex_cli"]),
        "--json",
    ]

    # CLI default budget is 500.0ms
    rc = fractalpus_cli.main(common)
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["time_budget_ms"] == 500.0
    assert cli_out["should_trigger"] is True
    assert cli_out["budget_exhausted"] is False
    assert "CLI_SECRET_MARKER" not in json.dumps(cli_out)

    # --hook-mode default budget is 20.0ms
    rc_hook = fractalpus_cli.main([*common, "--hook-mode"])
    assert rc_hook == 0
    hook_out = json.loads(capsys.readouterr().out)
    assert hook_out["time_budget_ms"] == 20.0

    # Explicit --budget-ms overrides both defaults
    rc_custom = fractalpus_cli.main([*common, "--hook-mode", "--budget-ms", "123", "--no-cache"])
    assert rc_custom == 0
    custom_out = json.loads(capsys.readouterr().out)
    assert custom_out["time_budget_ms"] == 123.0
    assert custom_out["cache_hit"] is False
    assert not (repo / AIRGAP_REL_DIR / DETECT_CACHE_FILENAME).exists()


def test_detect_truncated_codex_rejects_foreign_cwd_mentioning_target_in_instructions(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "app"
    foreign = tmp_path / "app-other"
    repo.mkdir()
    foreign.mkdir()
    stores = _empty_stores(tmp_path)

    # Foreign Codex session whose authoritative cwd is app-other, mentioning target app/README.md in instructions.
    sess_file = stores["codex_cli"] / "sessions" / "2026" / "12" / "27" / "rollout-foreign.jsonl"
    sess_file.parent.mkdir(parents=True, exist_ok=True)
    escaped_foreign = str(foreign).replace("\\", "\\\\")
    escaped_target = str(repo / "README.md").replace("\\", "\\\\")
    padding = "z" * 18000
    line = (
        f'{{"type":"session_meta","payload":{{"id":"foreign-1","cwd":"{escaped_foreign}",'
        f'"instructions":"Compare against {escaped_target} {padding}"}}}}'
    )
    sess_file.write_text(line + "\n", encoding="utf-8")

    trigger = detect_unmined_repo_intent(
        repo,
        extra_roots=stores,
        time_budget_ms=500.0,
        use_cache=False,
        write_cache=False,
    )
    assert trigger.should_trigger is False
    assert trigger.harnesses_detected == ()


def test_detect_never_caches_negatives_and_malformed_cache_degrades_to_miss(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "neg_cache_repo"
    repo.mkdir()
    stores = _empty_stores(tmp_path)

    # Empty scan with write_cache=True must NOT persist a negative cache file.
    empty = detect_unmined_repo_intent(
        repo,
        extra_roots=stores,
        time_budget_ms=500.0,
        write_cache=True,
    )
    assert empty.should_trigger is False
    cache_path = repo / AIRGAP_REL_DIR / DETECT_CACHE_FILENAME
    assert not cache_path.exists()

    # Adding a new session immediately triggers on next call.
    _make_truncated_antigravity_session(
        stores["antigravity"],
        "conv-after-empty",
        str(repo),
        "NEW_SESSION_SECRET",
    )
    pos = detect_unmined_repo_intent(
        repo,
        extra_roots=stores,
        time_budget_ms=500.0,
        write_cache=True,
    )
    assert pos.should_trigger is True
    assert cache_path.is_file()

    # Explicit bypass (use_cache=False, hook_mode=True) MUST ignore the populated cache!
    bypassed = detect_unmined_repo_intent(
        repo,
        extra_roots=stores,
        time_budget_ms=500.0,
        hook_mode=True,
        use_cache=False,
    )
    assert bypassed.cache_hit is False
    assert bypassed.should_trigger is True

    # Malformed cache payload must degrade cleanly to a cache miss instead of crashing.
    bad_payload = json.loads(cache_path.read_text(encoding="utf-8"))
    bad_payload["unmined_sessions_detected"] = "not-an-int"
    cache_path.write_text(json.dumps(bad_payload), encoding="utf-8")
    recovered = detect_unmined_repo_intent(
        repo,
        extra_roots=stores,
        time_budget_ms=500.0,
        hook_mode=True,
        use_cache=True,
    )
    assert recovered.cache_hit is False
    assert recovered.should_trigger is True


def test_detect_antigravity_prefers_full_transcript_matching_harvester(tmp_path: Path) -> None:
    repo = tmp_path / "full_pref_repo"
    repo.mkdir()
    stores = _empty_stores(tmp_path)

    corpus_file = repo / AIRGAP_REL_DIR / CORPUS_FILENAME
    corpus_file.parent.mkdir(parents=True, exist_ok=True)
    corpus_file.write_text("", encoding="utf-8")
    base_t = time.time()
    os.utime(corpus_file, (base_t, base_t))

    # Stale compact transcript (older than mining marker) + fresh full transcript (newer).
    compact = _make_truncated_antigravity_session(
        stores["antigravity"],
        "conv-full-pref",
        str(repo),
        "OLD_COMPACT",
        filename="transcript.jsonl",
    )
    full = _make_truncated_antigravity_session(
        stores["antigravity"],
        "conv-full-pref",
        str(repo),
        "NEW_FULL",
        filename="transcript_full.jsonl",
    )
    os.utime(compact, (base_t - 10.0, base_t - 10.0))
    os.utime(full, (base_t + 10.0, base_t + 10.0))

    trigger = detect_unmined_repo_intent(
        repo,
        extra_roots=stores,
        time_budget_ms=500.0,
        use_cache=False,
        write_cache=False,
    )
    assert trigger.already_mined is True
    assert trigger.should_trigger is True
    assert trigger.harnesses_detected == ("antigravity",)
