"""Tests for Issue #2543 (WN4-02): event-driven PR CI/release watcher and staleness scanner."""
from __future__ import annotations

import argparse
import json
import random
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import discover_commands, get_command_registry, get_command_spec
from fractalpus.supervisor import event_ci_release_watcher as watcher


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")
    return path


def _write_shift_card(shifts_dir: Path, filename: str, card: dict[str, Any]) -> Path:
    shifts_dir.mkdir(parents=True, exist_ok=True)
    card_path = shifts_dir / filename
    card_path.write_text(json.dumps(card, indent=2), encoding="utf-8")
    return card_path


def _parse_and_dispatch_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    spec = get_command_spec("ci-watcher")
    assert spec is not None
    assert spec.register_parser is not None
    spec.register_parser(subparsers)
    args = parser.parse_args(argv)
    return int(args.func(args))


def _assert_decision_envelope(payload: dict[str, Any]) -> None:
    contract = payload["decision_contract"]
    effect = payload["decision_effect"]
    assert contract["schema_version"] == "DecisionContractV1"
    assert contract["producer_id"]
    assert contract["identified_consumer"]
    assert contract["activation_mechanism"]
    assert effect["schema_version"] == "DecisionEffectV1"
    assert effect["producer_id"] == contract["producer_id"]
    assert effect["claimed_state"] in {"EFFECTIVE", "INVOKED"}
    assert "behavioral_delta" in effect


# 1. PR CI edge transitions
def test_pr_ci_edge_transitions() -> None:
    state = watcher.empty_watcher_state()

    # UNKNOWN -> GREEN
    ev1 = watcher.diff_pr_ci_transitions(
        [{"pr_number": 101, "head_sha": "aaa111", "ci_state": "SUCCESS"}],
        state,
        now_utc="2026-12-27T10:00:00Z",
    )
    assert len(ev1) == 1
    assert ev1[0]["from_state"] == "UNKNOWN"
    assert ev1[0]["to_state"] == "GREEN"
    assert ev1[0]["transition"] == "UNKNOWN->GREEN"
    assert ev1[0]["zero_llm_tokens"] is True
    assert "scar-84a25f9c95ad" in str(ev1[0]["scar_guard"])

    # GREEN -> FAILED
    ev2 = watcher.diff_pr_ci_transitions(
        [{"pr_number": 101, "head_sha": "aaa111", "ci_state": "FAILURE"}],
        state,
        now_utc="2026-12-27T10:01:00Z",
    )
    assert len(ev2) == 1
    assert ev2[0]["from_state"] == "GREEN"
    assert ev2[0]["to_state"] == "FAILED"

    # FAILED -> GREEN
    ev3 = watcher.diff_pr_ci_transitions(
        [{"pr_number": 101, "head_sha": "aaa111", "ci_state": "PASSED"}],
        state,
        now_utc="2026-12-27T10:02:00Z",
    )
    assert len(ev3) == 1
    assert ev3[0]["from_state"] == "FAILED"
    assert ev3[0]["to_state"] == "GREEN"

    # Separate PR: PENDING -> GREEN and PENDING -> FAILED
    ev4 = watcher.diff_pr_ci_transitions(
        [
            {"pr_number": 102, "head_sha": "bbb222", "ci_state": "PENDING"},
            {"pr_number": 103, "head_sha": "ccc333", "ci_state": "QUEUED"},
        ],
        state,
    )
    assert len(ev4) == 2

    ev5 = watcher.diff_pr_ci_transitions(
        [
            {"pr_number": 102, "head_sha": "bbb222", "ci_state": "GREEN"},
            {"pr_number": 103, "head_sha": "ccc333", "ci_state": "TIMED_OUT"},
        ],
        state,
    )
    by_pr = {e["pr_number"]: e for e in ev5}
    assert by_pr[102]["from_state"] == "PENDING"
    assert by_pr[102]["to_state"] == "GREEN"
    assert by_pr[103]["from_state"] == "PENDING"
    assert by_pr[103]["to_state"] == "FAILED"


# 2. Zero-spam dedup on repeated unchanged (pr_number, head_sha, ci_state)
def test_pr_ci_zero_spam_dedup() -> None:
    state = watcher.empty_watcher_state()
    obs = [{"pr_number": 201, "head_sha": "deadbeef", "ci_state": "PENDING"}]

    first = watcher.diff_pr_ci_transitions(obs, state)
    assert len(first) == 1

    # Repeated identical observations produce zero wake envelopes.
    assert watcher.diff_pr_ci_transitions(obs, state) == []
    assert watcher.diff_pr_ci_transitions(obs, state) == []

    # Same logical state via alias also produces zero wake envelopes.
    assert (
        watcher.diff_pr_ci_transitions(
            [{"pr_number": 201, "head_sha": "deadbeef", "ci_state": "IN_PROGRESS"}],
            state,
        )
        == []
    )


# 3. [scar-84a25f9c95ad] head_sha isolation
def test_pr_ci_head_sha_isolation_scar_guard() -> None:
    state = watcher.empty_watcher_state()

    # Old SHA fails.
    ev1 = watcher.diff_pr_ci_transitions(
        [{"pr_number": 301, "head_sha": "sha_old", "ci_state": "FAILURE"}],
        state,
    )
    assert len(ev1) == 1
    assert ev1[0]["to_state"] == "FAILED"

    # New SHA arrives PENDING -> must reset from UNKNOWN, never conflate old SHA's FAILED.
    ev2 = watcher.diff_pr_ci_transitions(
        [{"pr_number": 301, "head_sha": "sha_new", "ci_state": "PENDING"}],
        state,
    )
    assert len(ev2) == 1
    assert ev2[0]["sha_reset"] is True
    assert ev2[0]["from_state"] == "UNKNOWN"
    assert ev2[0]["to_state"] == "PENDING"
    assert ev2[0]["head_sha"] == "sha_new"

    # New SHA goes GREEN cleanly.
    ev3 = watcher.diff_pr_ci_transitions(
        [{"pr_number": 301, "head_sha": "sha_new", "ci_state": "SUCCESS"}],
        state,
    )
    assert len(ev3) == 1
    assert ev3[0]["from_state"] == "PENDING"
    assert ev3[0]["to_state"] == "GREEN"

    # Revisiting old SHA with its already-recorded FAILED emits 0 wakes.
    ev4 = watcher.diff_pr_ci_transitions(
        [{"pr_number": 301, "head_sha": "sha_old", "ci_state": "FAILED"}],
        state,
    )
    assert ev4 == []


# 4. Release & workflow transitions + RELEASE_PUBLISHED event_type
def test_release_workflow_transitions_and_published_event() -> None:
    state = watcher.empty_watcher_state()

    init = watcher.diff_release_workflow_transitions(
        [
            {"release_tag": "v1.0.0", "workflow_run_id": "run-1", "status": "PENDING"},
            {"release_tag": "v1.0.1", "workflow_run_id": "run-2", "status": "QUEUED"},
        ],
        state,
        now_utc="2026-12-27T11:00:00Z",
    )
    assert len(init) == 2

    progressed = watcher.diff_release_workflow_transitions(
        [
            {"release_tag": "v1.0.0", "workflow_run_id": "run-1", "status": "COMPLETED"},
            {"release_tag": "v1.0.1", "workflow_run_id": "run-2", "status": "FAILURE"},
        ],
        state,
        now_utc="2026-12-27T11:05:00Z",
    )
    by_tag = {e["release_tag"]: e for e in progressed}
    assert by_tag["v1.0.0"]["from_status"] == "PENDING"
    assert by_tag["v1.0.0"]["to_status"] == "COMPLETED"
    assert by_tag["v1.0.1"]["from_status"] == "PENDING"
    assert by_tag["v1.0.1"]["to_status"] == "FAILED"

    published = watcher.diff_release_workflow_transitions(
        [{"release_tag": "v1.0.0", "workflow_run_id": "run-1", "status": "PUBLISHED"}],
        state,
        now_utc="2026-12-27T11:10:00Z",
    )
    assert len(published) == 1
    assert published[0]["to_status"] == "RELEASE_PUBLISHED"
    assert published[0]["event_type"] == "release_published"


# 5. Release & workflow zero-spam dedup
def test_release_workflow_zero_spam_dedup() -> None:
    state = watcher.empty_watcher_state()
    obs = [{"release_tag": "v2.0.0", "workflow_run_id": "run-99", "status": "PUBLISHED"}]

    assert len(watcher.diff_release_workflow_transitions(obs, state)) == 1
    assert watcher.diff_release_workflow_transitions(obs, state) == []
    assert (
        watcher.diff_release_workflow_transitions(
            [{"release_tag": "v2.0.0", "workflow_run_id": "run-99", "status": "RELEASE_PUBLISHED"}],
            state,
        )
        == []
    )


# 6. Normalization aliases for CI states and release statuses
def test_normalize_ci_state_and_release_status_aliases() -> None:
    assert watcher.normalize_ci_state("success") == "GREEN"
    assert watcher.normalize_ci_state("PASSED") == "GREEN"
    assert watcher.normalize_ci_state("ok") == "GREEN"
    assert watcher.normalize_ci_state("failure") == "FAILED"
    assert watcher.normalize_ci_state("TIMED_OUT") == "FAILED"
    assert watcher.normalize_ci_state("canceled") == "FAILED"
    assert watcher.normalize_ci_state("ACTION_REQUIRED") == "FAILED"
    assert watcher.normalize_ci_state("queued") == "PENDING"
    assert watcher.normalize_ci_state("in_progress") == "PENDING"
    assert watcher.normalize_ci_state("expected") == "PENDING"
    assert watcher.normalize_ci_state("") == "UNKNOWN"
    assert watcher.normalize_ci_state(None) == "UNKNOWN"
    assert watcher.normalize_ci_state("mystery") == "UNKNOWN"

    assert watcher.normalize_release_status("published") == "RELEASE_PUBLISHED"
    assert watcher.normalize_release_status("RELEASE_PUBLISHED") == "RELEASE_PUBLISHED"
    assert watcher.normalize_release_status("completed_success") == "COMPLETED"
    assert watcher.normalize_release_status("success") == "COMPLETED"
    assert watcher.normalize_release_status("error") == "FAILED"
    assert watcher.normalize_release_status("running") == "PENDING"
    assert watcher.normalize_release_status(None) == "UNKNOWN"
    assert watcher.normalize_release_status("  draft  ") == "DRAFT"


# 7. Conditional ETag headers + 304 exponential backoff with bounded jitter
def test_etag_headers_and_304_exponential_backoff_jitter() -> None:
    state = watcher.empty_watcher_state()
    key = "repos/org/repo/pulls/1/checks"

    # Initial headers have no If-None-Match.
    h0 = watcher.build_conditional_headers(state, key, {"Accept": "application/json"})
    assert "If-None-Match" not in h0
    assert h0["Accept"] == "application/json"

    rng1 = random.Random(42)
    rng2 = random.Random(42)

    d_base = watcher.compute_backoff_delay(
        base_seconds=10.0,
        ceiling_seconds=100.0,
        unchanged_streak=0,
        jitter_ratio=0.2,
        rng=rng1,
    )
    d_base_repeat = watcher.compute_backoff_delay(
        base_seconds=10.0,
        ceiling_seconds=100.0,
        unchanged_streak=0,
        jitter_ratio=0.2,
        rng=rng2,
    )
    assert d_base == d_base_repeat
    assert 8.0 <= d_base <= 12.0

    # High streak must never exceed ceiling_seconds * (1 + jitter_ratio) or ceiling_seconds bound.
    d_high = watcher.compute_backoff_delay(
        base_seconds=10.0,
        ceiling_seconds=60.0,
        unchanged_streak=20,
        jitter_ratio=0.2,
        rng=random.Random(7),
    )
    assert d_high <= 60.0
    assert d_high >= 48.0

    # Record initial 200 with ETag, then repeated 304s.
    watcher.record_etag_poll_result(
        state,
        key,
        status_code=200,
        etag='"etag-v1"',
        transitioned=True,
        base_seconds=10.0,
        ceiling_seconds=100.0,
        jitter_ratio=0.2,
        rng=random.Random(1),
    )
    h1 = watcher.build_conditional_headers(state, key)
    assert h1["If-None-Match"] == '"etag-v1"'

    r1 = watcher.record_etag_poll_result(
        state,
        key,
        status_code=304,
        base_seconds=10.0,
        ceiling_seconds=100.0,
        jitter_ratio=0.0,
    )
    r2 = watcher.record_etag_poll_result(
        state,
        key,
        status_code=304,
        base_seconds=10.0,
        ceiling_seconds=100.0,
        jitter_ratio=0.0,
    )
    assert r2["next_delay_s"] > r1["next_delay_s"]
    assert r2["unchanged_streak"] > r1["unchanged_streak"]


# 8. Backoff resets cleanly to base_seconds on real transition via poll_conditional_endpoint
def test_poll_conditional_endpoint_resets_backoff_on_transition() -> None:
    state = watcher.empty_watcher_state()
    key = "pr:42"
    seen_headers: list[dict[str, str]] = []
    responses = [
        (200, {"etag": '"v1"'}, {"state": "PENDING"}),
        (304, {"etag": '"v1"'}, None),
        (304, {"etag": '"v1"'}, None),
        (200, {"etag": '"v2"'}, {"state": "GREEN"}),
    ]
    idx = 0

    def fake_fetcher(url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], Any]:
        nonlocal idx
        seen_headers.append(dict(headers))
        resp = responses[idx]
        idx += 1
        return resp

    last_state = {"val": None}

    def transition_fn(payload: Any) -> list[dict[str, Any]]:
        if payload is None:
            return []
        cur = payload["state"]
        if cur != last_state["val"]:
            prev = last_state["val"]
            last_state["val"] = cur
            return [{"from": prev, "to": cur}]
        return []

    watcher.poll_conditional_endpoint(
        "https://api.example.invalid/pr/42",
        resource_key=key,
        state=state,
        fetcher=fake_fetcher,
        transition_fn=transition_fn,
        base_seconds=10.0,
        ceiling_seconds=120.0,
        jitter_ratio=0.0,
    )
    p2 = watcher.poll_conditional_endpoint(
        "https://api.example.invalid/pr/42",
        resource_key=key,
        state=state,
        fetcher=fake_fetcher,
        transition_fn=transition_fn,
        base_seconds=10.0,
        ceiling_seconds=120.0,
        jitter_ratio=0.0,
    )
    p3 = watcher.poll_conditional_endpoint(
        "https://api.example.invalid/pr/42",
        resource_key=key,
        state=state,
        fetcher=fake_fetcher,
        transition_fn=transition_fn,
        base_seconds=10.0,
        ceiling_seconds=120.0,
        jitter_ratio=0.0,
    )
    assert seen_headers[1]["If-None-Match"] == '"v1"'
    assert p3["next_delay_s"] > p2["next_delay_s"]

    p4 = watcher.poll_conditional_endpoint(
        "https://api.example.invalid/pr/42",
        resource_key=key,
        state=state,
        fetcher=fake_fetcher,
        transition_fn=transition_fn,
        base_seconds=10.0,
        ceiling_seconds=120.0,
        jitter_ratio=0.0,
    )
    assert p4["next_delay_s"] == pytest.approx(10.0)
    assert p4["unchanged_streak"] == 0


# 9. Atomic state persistence across restart + missing/corrupt fallback
def test_atomic_state_persistence_and_corrupt_missing_recovery(tmp_path: Path) -> None:
    state_path = tmp_path / "watcher_state.json"

    # Missing file -> empty normalized state.
    missing = watcher.load_watcher_state(state_path)
    assert missing == watcher.empty_watcher_state()

    # Corrupt JSON -> empty normalized state.
    state_path.write_text("{not valid json!!!", encoding="utf-8")
    corrupt = watcher.load_watcher_state(state_path)
    assert corrupt == watcher.empty_watcher_state()

    # Save real transitions -> reload -> re-diff emits 0 wakes.
    pr_obs = [{"pr_number": 9, "head_sha": "abc999", "ci_state": "GREEN"}]
    rel_obs = [{"release_tag": "v3.0.0", "workflow_run_id": "wf-3", "status": "PUBLISHED"}]
    state = watcher.empty_watcher_state()
    assert len(watcher.diff_pr_ci_transitions(pr_obs, state)) == 1
    assert len(watcher.diff_release_workflow_transitions(rel_obs, state)) == 1

    saved = watcher.save_watcher_state(state_path, state)
    assert saved == state_path
    assert state_path.is_file()

    reloaded = watcher.load_watcher_state(state_path)
    assert reloaded["updated_utc"]
    assert watcher.diff_pr_ci_transitions(pr_obs, reloaded) == []
    assert watcher.diff_release_workflow_transitions(rel_obs, reloaded) == []


# 10. Multi-window EOF transcript scan > 512KB
def test_multi_window_eof_transcript_scan_over_512kb(tmp_path: Path) -> None:
    transcript = tmp_path / "transcript.jsonl"
    padding = "x" * 1024
    lines: list[str] = []
    # ~700KB of early filler records so tail sits well past 512KB.
    for i in range(650):
        lines.append(
            json.dumps(
                {
                    "step_index": i,
                    "type": "TOOL_OUTPUT",
                    "timestamp": "2026-12-27T08:00:00Z",
                    "text": padding,
                }
            )
        )
    # Tail records past 512KB.
    lines.append(
        json.dumps(
            {
                "step_index": 700,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "timestamp": "2026-12-27T09:00:00Z",
                "text": "continue",
            }
        )
    )
    lines.append(
        json.dumps(
            {
                "step_index": 701,
                "source": "SYSTEM",
                "type": "CHECKPOINT",
                "status": "DONE",
                "timestamp": "2026-12-27T09:30:00Z",
            }
        )
    )
    lines.append(
        json.dumps(
            {
                "step_index": 702,
                "type": "PLANNER_RESPONSE",
                "timestamp": "2026-12-27T10:00:00Z",
                "input_tokens": 500_000,
                "cache_read_tokens": 200_000,
                "output_tokens": 1_500,
            }
        )
    )
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")

    assert transcript.stat().st_size > 512 * 1024
    metrics = watcher.scan_transcript_metrics(
        transcript,
        context_window_tokens=1_000_000,
        window_bytes=watcher.DEFAULT_SCAN_WINDOW_BYTES,
    )
    assert metrics["exists"] is True
    assert metrics["windows_read"] >= 5
    assert metrics["transcript_mb"] > 0.5
    assert metrics["steps"] >= 703
    assert metrics["turns"] == 1
    assert metrics["compactions"] == 1
    assert metrics["context_pct"] == pytest.approx(0.7, abs=0.01)


# 11. Multi-window line boundary safety
def test_multi_window_line_boundary_safety(tmp_path: Path) -> None:
    transcript = tmp_path / "boundary.jsonl"
    window_bytes = 256
    first_rec = json.dumps({"step_index": 0, "type": "TOOL_OUTPUT", "text": "a" * 180}) + "\n"
    # Second record intentionally straddles the exact 256-byte chunk boundary.
    straddle_rec = (
        json.dumps(
            {
                "step_index": 1,
                "type": "USER_INPUT",
                "input_tokens": 300_000,
                "cache_read_tokens": 100_000,
                "text": "boundary-" + "b" * 120,
            }
        )
        + "\n"
    )
    raw = (first_rec + straddle_rec).encode("utf-8")
    assert len(first_rec.encode("utf-8")) < window_bytes < len(raw)
    transcript.write_bytes(raw)

    metrics = watcher.scan_transcript_metrics(
        transcript,
        context_window_tokens=1_000_000,
        window_bytes=window_bytes,
    )
    assert metrics["windows_read"] >= 2
    assert metrics["truncated_or_unparseable_lines"] == 0
    assert metrics["turns"] == 1
    assert metrics["steps"] == 2
    assert metrics["context_pct"] == pytest.approx(0.4, abs=0.01)


# 12. CHECKPOINT non-DONE and prose mentioning CHECKPOINT do not increment compactions
def test_checkpoint_non_done_and_prose_do_not_increment_compactions(tmp_path: Path) -> None:
    transcript = _write_jsonl(
        tmp_path / "checkpoints.jsonl",
        [
            {"step_index": 0, "source": "SYSTEM", "type": "CHECKPOINT", "status": "RUNNING"},
            {"step_index": 1, "source": "MODEL", "type": "TEXT", "text": "CHECKPOINT status DONE in prose"},
            {"step_index": 2, "source": "USER_EXPLICIT", "type": "CHECKPOINT", "status": "DONE"},
            {"step_index": 3, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE"},
        ],
    )
    metrics = watcher.scan_transcript_metrics(transcript)
    assert metrics["compactions"] == 1


# 13. shift_budgets resolution with by_level overrides from base config and .ops override
def test_resolve_level_shift_budgets_merges_config_and_ops_overrides(tmp_path: Path) -> None:
    base_cfg = {
        "shift_budgets": {
            "yellow_steps": 140,
            "by_level": {
                "L0": {"yellow_steps": 90, "red_steps": 180},
                "L2": {"yellow_steps": 120, "red_steps": 220},
            },
        }
    }
    ops_cfg = {
        "shift_budgets": {
            "by_level": {
                "L2": {"red_steps": 200},
                "L3": {"yellow_steps": 60, "red_steps": 100},
            }
        }
    }
    (tmp_path / "fractalpus.config.json").write_text(json.dumps(base_cfg), encoding="utf-8")
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(json.dumps(ops_cfg), encoding="utf-8")

    b_l0 = watcher.resolve_level_shift_budgets(repo_root=tmp_path, level="L0")
    assert b_l0["yellow_steps"] == 90.0
    assert b_l0["red_steps"] == 180.0

    b_l2 = watcher.resolve_level_shift_budgets(repo_root=tmp_path, level="L2")
    # Base L2 yellow_steps preserved, .ops L2 red_steps overrides.
    assert b_l2["yellow_steps"] == 120.0
    assert b_l2["red_steps"] == 200.0

    b_l3 = watcher.resolve_level_shift_budgets(repo_root=tmp_path, level="L3")
    assert b_l3["yellow_steps"] == 60.0
    assert b_l3["red_steps"] == 100.0


# 14. classify_shift_zone GREEN/YELLOW/RED across all metric dimensions
def test_classify_shift_zone_across_all_metrics() -> None:
    budgets = dict(watcher.DEFAULT_SHIFT_BUDGETS)
    healthy = {
        "steps": 10,
        "turns": 5,
        "context_pct": 0.1,
        "transcript_mb": 0.2,
        "age_hours": 0.5,
        "compactions": 0,
    }
    assert watcher.classify_shift_zone(healthy, budgets)["zone"] == watcher.ZONE_GREEN

    yellow_cases = [
        {"steps": budgets["yellow_steps"]},
        {"turns": budgets["yellow_turns"]},
        {"context_pct": budgets["yellow_context_pct"]},
        {"transcript_mb": budgets["yellow_transcript_mb"]},
        {"age_hours": budgets["yellow_age_hours"]},
    ]
    for patch in yellow_cases:
        res = watcher.classify_shift_zone({**healthy, **patch}, budgets)
        assert res["zone"] == watcher.ZONE_YELLOW, f"expected YELLOW for {patch}, got {res}"

    red_cases = [
        {"steps": budgets["red_steps"]},
        {"turns": budgets["red_turns"]},
        {"context_pct": budgets["red_context_pct"]},
        {"transcript_mb": budgets["red_transcript_mb"]},
        {"age_hours": budgets["red_age_hours"]},
        {"compactions": budgets["red_compactions"]},
    ]
    for patch in red_cases:
        res = watcher.classify_shift_zone({**healthy, **patch}, budgets)
        assert res["zone"] == watcher.ZONE_RED, f"expected RED for {patch}, got {res}"


# 15. Per-recipient staleness alert dedup & escalation: GREEN -> YELLOW -> YELLOW -> RED -> RED
def test_staleness_alert_dedup_and_yellow_to_red_escalation(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    transcript = tmp_path / "cid-alpha.jsonl"
    state = watcher.empty_watcher_state()
    _write_shift_card(
        shifts_dir,
        "alpha.json",
        {
            "conversation_id": "cid-alpha",
            "level": "L2",
            "status": "active",
            "transcript_path": str(transcript),
        },
    )

    # YELLOW (context_pct = 0.70)
    _write_jsonl(
        transcript,
        [{"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 700_000}],
    )
    r1 = watcher.scan_recipient_staleness(repo_root=tmp_path, shifts_dir=shifts_dir, state=state)
    assert len(r1["alerts"]) == 1
    assert watcher.ALERT_YELLOW_ROTATION_PREP in str(r1["alerts"][0])

    # YELLOW -> YELLOW suppressed
    r2 = watcher.scan_recipient_staleness(repo_root=tmp_path, shifts_dir=shifts_dir, state=state)
    assert r2["alerts"] == []
    assert r2["suppressed_count"] >= 1

    # YELLOW -> RED (context_pct = 0.90)
    _write_jsonl(
        transcript,
        [{"step_index": 2, "type": "PLANNER_RESPONSE", "input_tokens": 900_000}],
    )
    r3 = watcher.scan_recipient_staleness(repo_root=tmp_path, shifts_dir=shifts_dir, state=state)
    assert len(r3["alerts"]) == 1
    assert watcher.ALERT_RED_ROTATION_REQUIRED in str(r3["alerts"][0])

    # RED -> RED suppressed
    r4 = watcher.scan_recipient_staleness(repo_root=tmp_path, shifts_dir=shifts_dir, state=state)
    assert r4["alerts"] == []
    assert r4["suppressed_count"] >= 1


# 16. Direct GREEN -> RED and recovery RED -> GREEN resets state silently
def test_staleness_direct_green_to_red_and_recovery_reset(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    transcript = tmp_path / "cid-beta.jsonl"
    state = watcher.empty_watcher_state()
    _write_shift_card(
        shifts_dir,
        "beta.json",
        {
            "conversation_id": "cid-beta",
            "level": "L2",
            "status": "active",
            "transcript_path": str(transcript),
        },
    )

    # Direct RED
    _write_jsonl(
        transcript,
        [{"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 950_000}],
    )
    r1 = watcher.scan_recipient_staleness(repo_root=tmp_path, shifts_dir=shifts_dir, state=state)
    assert len(r1["alerts"]) == 1
    assert watcher.ALERT_RED_ROTATION_REQUIRED in str(r1["alerts"][0])

    # Recovery to GREEN -> silent reset
    _write_jsonl(
        transcript,
        [{"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 100_000}],
    )
    r2 = watcher.scan_recipient_staleness(repo_root=tmp_path, shifts_dir=shifts_dir, state=state)
    assert r2["alerts"] == []

    # Future degradation alerts again
    _write_jsonl(
        transcript,
        [{"step_index": 2, "type": "PLANNER_RESPONSE", "input_tokens": 700_000}],
    )
    r3 = watcher.scan_recipient_staleness(repo_root=tmp_path, shifts_dir=shifts_dir, state=state)
    assert len(r3["alerts"]) == 1
    assert watcher.ALERT_YELLOW_ROTATION_PREP in str(r3["alerts"][0])


# 17. Per-recipient isolation across multiple conversation_ids
def test_staleness_per_recipient_isolation(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    t1 = _write_jsonl(
        tmp_path / "c1.jsonl",
        [{"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 920_000}],
    )
    t2 = _write_jsonl(
        tmp_path / "c2.jsonl",
        [{"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 720_000}],
    )
    _write_shift_card(
        shifts_dir,
        "c1.json",
        {"conversation_id": "cid-one", "status": "active", "transcript_path": str(t1)},
    )
    _write_shift_card(
        shifts_dir,
        "c2.json",
        {"conversation_id": "cid-two", "status": "active", "transcript_path": str(t2)},
    )

    state = watcher.empty_watcher_state()
    res = watcher.scan_recipient_staleness(repo_root=tmp_path, shifts_dir=shifts_dir, state=state)
    assert len(res["alerts"]) == 2
    by_cid = {a["conversation_id"]: a for a in res["alerts"]}
    assert by_cid["cid-one"]["zone"] == watcher.ZONE_RED
    assert by_cid["cid-two"]["zone"] == watcher.ZONE_YELLOW


# 18. Skipping terminal and retired shift cards
def test_staleness_skips_terminal_and_retired_shift_cards(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    hot_transcript = _write_jsonl(
        tmp_path / "hot.jsonl",
        [{"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 990_000}],
    )
    skipped_cards = [
        ("r1.json", {"conversation_id": "s1", "status": "retired", "transcript_path": str(hot_transcript)}),
        ("r2.json", {"conversation_id": "s2", "status": "completed", "transcript_path": str(hot_transcript)}),
        ("r3.json", {"conversation_id": "s3", "status": "active", "retired": True, "transcript_path": str(hot_transcript)}),
        ("r4.json", {"conversation_id": "s4", "status": "active", "archived": True, "transcript_path": str(hot_transcript)}),
    ]
    for name, card in skipped_cards:
        _write_shift_card(shifts_dir, name, card)

    res = watcher.scan_recipient_staleness(shifts_dir=shifts_dir, state=watcher.empty_watcher_state())
    assert res["skipped_terminal"] == 4
    assert res["alerts"] == []


# 19. DecisionContractV1 and DecisionEffectV1 in return dicts AND emitted to capability_ledger.jsonl
def test_decision_contract_and_effect_emitted_to_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    state_path = tmp_path / "state.json"
    res = watcher.run_diff_transitions(
        pr_observations=[{"pr_number": 77, "head_sha": "sha77", "ci_state": "GREEN"}],
        state_path=state_path,
    )
    _assert_decision_envelope(res)

    ledger = ops_dir / "capability_ledger.jsonl"
    assert ledger.is_file()
    entries = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(entries) >= 1
    assert any(
        entry.get("organ_id") == watcher.WATCHER_ORGAN_ID
        or entry.get("decision_contract", {}).get("schema_version") == "DecisionContractV1"
        for entry in entries
    )


# 20. CLI cellular registration
def test_cli_cellular_registration() -> None:
    discover_commands(reload=True)
    registry = get_command_registry()
    assert "ci-watcher" in registry
    spec = get_command_spec("ci-watcher")
    assert spec is not None
    assert spec.name == "ci-watcher"
    assert spec.group == "supervisor"


# 21. CLI diff-transitions end-to-end
def test_cli_diff_transitions_end_to_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_file = tmp_path / "events.json"
    state_file = tmp_path / "watcher_state.json"
    input_file.write_text(
        json.dumps(
            {
                "pr_observations": [{"pr_number": 500, "head_sha": "sha500", "ci_state": "FAILED"}],
                "release_observations": [
                    {"release_tag": "v5.0.0", "workflow_run_id": "run500", "status": "PUBLISHED"}
                ],
            }
        ),
        encoding="utf-8",
    )

    rc1 = _parse_and_dispatch_cli(
        [
            "ci-watcher",
            "diff-transitions",
            "--input-file",
            str(input_file),
            "--state-file",
            str(state_file),
            "--json",
        ]
    )
    out1 = json.loads(capsys.readouterr().out)
    assert rc1 == 0
    assert len(out1["transitions"]) == 2
    _assert_decision_envelope(out1)

    rc2 = _parse_and_dispatch_cli(
        [
            "ci-watcher",
            "diff-transitions",
            "--input-file",
            str(input_file),
            "--state-file",
            str(state_file),
            "--json",
        ]
    )
    out2 = json.loads(capsys.readouterr().out)
    assert rc2 == 0
    assert out2["transitions"] == []


# 22. CLI scan-staleness end-to-end + --dry-run does not persist state file
def test_cli_scan_staleness_end_to_end_and_dry_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    shifts_dir = tmp_path / "shifts"
    state_file = tmp_path / "staleness_state.json"
    transcript = _write_jsonl(
        tmp_path / "hot_cli.jsonl",
        [{"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 910_000}],
    )
    _write_shift_card(
        shifts_dir,
        "cli_card.json",
        {"conversation_id": "cid-cli", "status": "active", "transcript_path": str(transcript)},
    )

    rc_dry = _parse_and_dispatch_cli(
        [
            "ci-watcher",
            "scan-staleness",
            "--repo",
            str(tmp_path),
            "--shifts-dir",
            str(shifts_dir),
            "--state-file",
            str(state_file),
            "--dry-run",
            "--json",
        ]
    )
    out_dry = json.loads(capsys.readouterr().out)
    assert rc_dry == 0
    assert len(out_dry["alerts"]) == 1
    assert not state_file.exists()

    rc_live = _parse_and_dispatch_cli(
        [
            "ci-watcher",
            "scan-staleness",
            "--repo",
            str(tmp_path),
            "--shifts-dir",
            str(shifts_dir),
            "--state-file",
            str(state_file),
            "--json",
        ]
    )
    out_live = json.loads(capsys.readouterr().out)
    assert rc_live == 0
    assert len(out_live["alerts"]) == 1
    assert state_file.is_file()
    _assert_decision_envelope(out_live)


# 23. CLI self-test --json
def test_cli_self_test_json(capsys: pytest.CaptureFixture[str]) -> None:
    rc = _parse_and_dispatch_cli(["ci-watcher", "self-test", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["ok"] is True
    _assert_decision_envelope(out)


# 24. CLI diff-transitions handles missing/invalid --input-file with exit code 1
def test_cli_diff_transitions_missing_and_invalid_input_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "does_not_exist.json"
    rc_missing = _parse_and_dispatch_cli(
        ["ci-watcher", "diff-transitions", "--input-file", str(missing), "--json"]
    )
    assert rc_missing == 1
    capsys.readouterr()

    invalid = tmp_path / "bad.json"
    invalid.write_text("{broken json", encoding="utf-8")
    rc_invalid = _parse_and_dispatch_cli(
        ["ci-watcher", "diff-transitions", "--input-file", str(invalid), "--json"]
    )
    assert rc_invalid == 1
    capsys.readouterr()


# 25. Regression (P1 #1): Concurrent state updates preserve all dedup entries under file lock
def test_concurrent_state_updates_preserve_dedup_state(tmp_path: Path) -> None:
    import concurrent.futures

    state_path = tmp_path / "shared_state.json"

    def _write_pr(pr_num: int) -> list[dict[str, Any]]:
        res = watcher.run_diff_transitions(
            pr_observations=[
                {"pr_number": pr_num, "head_sha": f"sha-{pr_num}", "ci_state": "GREEN"}
            ],
            state_path=state_path,
            repo_root=tmp_path,
        )
        return res["transitions"]

    pr_numbers = list(range(1, 13))
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_write_pr, pr_numbers))

    assert all(len(txs) == 1 for txs in results)
    loaded = watcher.load_watcher_state(state_path)
    for pr_num in pr_numbers:
        assert f"{pr_num}:sha-{pr_num}" in loaded["pr_states"]
        assert loaded["pr_latest_sha"][str(pr_num)] == f"sha-{pr_num}"

    # Re-diffing all PRs emits zero duplicate wakes.
    rerun = watcher.run_diff_transitions(
        pr_observations=[
            {"pr_number": pr_num, "head_sha": f"sha-{pr_num}", "ci_state": "GREEN"}
            for pr_num in pr_numbers
        ],
        state_path=state_path,
        repo_root=tmp_path,
    )
    assert rerun["transitions"] == []


# 26. Regression (P1 #2): dry_run never mutates caller state or claims live EFFECTIVE credit
def test_dry_run_does_not_mutate_caller_state_and_emits_dry_run_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    shifts_dir = tmp_path / "shifts"
    transcript = _write_jsonl(
        tmp_path / "hot_dry.jsonl",
        [{"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 950_000}],
    )
    _write_shift_card(
        shifts_dir,
        "dry.json",
        {"conversation_id": "cid-dry", "status": "active", "transcript_path": str(transcript)},
    )

    caller_state = watcher.empty_watcher_state()
    state_snapshot = json.dumps(caller_state, sort_keys=True)
    state_path = tmp_path / "dry_state.json"

    res_scan = watcher.scan_recipient_staleness(
        repo_root=tmp_path,
        shifts_dir=shifts_dir,
        state=caller_state,
        state_path=state_path,
        dry_run=True,
    )
    assert len(res_scan["alerts"]) == 1
    assert json.dumps(caller_state, sort_keys=True) == state_snapshot
    assert not state_path.exists()
    assert res_scan["decision_effect"]["provenance"] == "dry_run"
    assert res_scan["decision_effect"]["claimed_state"] == "INVOKED"
    assert res_scan["decision_effect"]["behavioral_delta"]["changed"] is False

    res_diff = watcher.run_diff_transitions(
        pr_observations=[{"pr_number": 99, "head_sha": "sha99", "ci_state": "FAILED"}],
        state_path=state_path,
        repo_root=tmp_path,
        dry_run=True,
    )
    assert len(res_diff["transitions"]) == 1
    assert not state_path.exists()
    assert res_diff["decision_effect"]["provenance"] == "dry_run"
    assert res_diff["decision_effect"]["claimed_state"] == "INVOKED"
    assert res_diff["decision_effect"]["behavioral_delta"]["changed"] is False


# 27. Regression (P1 #3): status="completed" with failing conclusion maps to FAILED
def test_release_workflow_completed_with_failure_conclusion_maps_to_failed() -> None:
    for bad_conclusion in (
        "failure",
        "cancelled",
        "timed_out",
        "action_required",
        "startup_failure",
        "stale",
    ):
        assert watcher.normalize_release_status("completed", conclusion=bad_conclusion) == "FAILED"

    assert watcher.normalize_release_status("completed", conclusion="success") == "COMPLETED"
    assert watcher.normalize_release_status("completed", conclusion="neutral") == "NEUTRAL"
    assert watcher.normalize_release_status("completed", conclusion="skipped") == "SKIPPED"

    state = watcher.empty_watcher_state()
    ev = watcher.diff_release_workflow_transitions(
        [
            {
                "release_tag": "v9.9.9",
                "workflow_run_id": "run-fail-9",
                "status": "completed",
                "conclusion": "failure",
            }
        ],
        state,
    )
    assert len(ev) == 1
    assert ev[0]["to_status"] == "FAILED"
    assert ev[0]["transition"] == "UNKNOWN->FAILED"

    # Re-polling the exact failed completed run produces zero spam.
    ev_repeat = watcher.diff_release_workflow_transitions(
        [
            {
                "release_tag": "v9.9.9",
                "workflow_run_id": "run-fail-9",
                "status": "completed",
                "conclusion": "failure",
            }
        ],
        state,
    )
    assert ev_repeat == []


# 28. Regression (P1 #4): CLI default execution persists dedup state without --repo/--state-file
def test_cli_default_state_path_persists_dedup_without_explicit_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    input_file = tmp_path / "default_events.json"
    input_file.write_text(
        json.dumps([{"pr_number": 808, "head_sha": "sha808", "ci_state": "GREEN"}]),
        encoding="utf-8",
    )

    rc1 = _parse_and_dispatch_cli(
        ["ci-watcher", "diff-transitions", "--input-file", str(input_file), "--json"]
    )
    out1 = json.loads(capsys.readouterr().out)
    assert rc1 == 0
    assert len(out1["transitions"]) == 1

    default_state = tmp_path / ".ops" / watcher.DEFAULT_STATE_FILENAME
    assert default_state.is_file()

    rc2 = _parse_and_dispatch_cli(
        ["ci-watcher", "diff-transitions", "--input-file", str(input_file), "--json"]
    )
    out2 = json.loads(capsys.readouterr().out)
    assert rc2 == 0
    assert out2["transitions"] == []


# 29. Regression (P1 #5): Missing transcript preserves prior RED zone (no fake GREEN recovery)
def test_missing_transcript_preserves_prior_red_zone_without_false_recovery(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    transcript = tmp_path / "cid-flaky.jsonl"
    _write_jsonl(
        transcript,
        [{"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 950_000}],
    )
    _write_shift_card(
        shifts_dir,
        "flaky.json",
        {"conversation_id": "cid-flaky", "status": "active", "transcript_path": str(transcript)},
    )

    state = watcher.empty_watcher_state()
    r1 = watcher.scan_recipient_staleness(repo_root=tmp_path, shifts_dir=shifts_dir, state=state)
    assert len(r1["alerts"]) == 1
    assert r1["alerts"][0]["alert_tag"] == watcher.ALERT_RED_ROTATION_REQUIRED
    assert state["staleness_alerts"]["cid-flaky"]["zone"] == watcher.ZONE_RED

    # Simulate transient missing transcript.
    transcript.unlink()
    r2 = watcher.scan_recipient_staleness(repo_root=tmp_path, shifts_dir=shifts_dir, state=state)
    assert r2["alerts"] == []
    assert state["staleness_alerts"]["cid-flaky"]["zone"] == watcher.ZONE_RED
    assert r2["evaluated"][0]["transcript_missing"] is True
    assert r2["evaluated"][0]["zone"] == watcher.ZONE_RED

    # Transcript returns still RED -> must suppress duplicate RED alert!
    _write_jsonl(
        transcript,
        [{"step_index": 2, "type": "PLANNER_RESPONSE", "input_tokens": 960_000}],
    )
    r3 = watcher.scan_recipient_staleness(repo_root=tmp_path, shifts_dir=shifts_dir, state=state)
    assert r3["alerts"] == []
    assert r3["suppressed_count"] == 1


# 30. Regression (P2 #6): compute_backoff_delay handles huge streaks without OverflowError
def test_compute_backoff_delay_handles_huge_streak_without_overflow() -> None:
    for huge_streak in (1024, 1025, 5000, 100_000):
        delay = watcher.compute_backoff_delay(
            base_seconds=10.0,
            ceiling_seconds=300.0,
            unchanged_streak=huge_streak,
            jitter_ratio=0.0,
        )
        assert delay == pytest.approx(300.0)


# 31. Regression (P2 #7): HTTP 200 without ETag clears stale cached ETag; 304 retains it
def test_record_etag_poll_result_clears_stale_etag_on_200_without_header() -> None:
    state = watcher.empty_watcher_state()
    key = "repos/org/repo/releases"

    watcher.record_etag_poll_result(
        state,
        key,
        status_code=200,
        etag='"etag-1"',
        transitioned=True,
    )
    assert watcher.build_conditional_headers(state, key)["If-None-Match"] == '"etag-1"'

    # 304 without ETag header must retain cached ETag.
    watcher.record_etag_poll_result(
        state,
        key,
        status_code=304,
        etag=None,
        transitioned=False,
    )
    assert watcher.build_conditional_headers(state, key)["If-None-Match"] == '"etag-1"'

    # 200 without ETag header must clear stale ETag.
    watcher.record_etag_poll_result(
        state,
        key,
        status_code=200,
        etag=None,
        transitioned=True,
    )
    assert "If-None-Match" not in watcher.build_conditional_headers(state, key)
