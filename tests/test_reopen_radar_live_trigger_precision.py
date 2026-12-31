"""Behavioral tests for Reopen-Radar live trigger precision & duplicate-alert dedup."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.reopen_radar.auto_ingest import (
    EPISTEMIC_CLOSEOUT_REL,
    GRAVEYARD_REL,
    auto_ingest_closeout_memory,
    normalize_root_cause_fingerprint,
)
from fractalpus.reopen_radar.models import TriggerCondition
from fractalpus.reopen_radar.registry import ReopenRadarRegistry
from fractalpus.reopen_radar.trigger_evaluator import (
    TriggerEvaluator,
    evaluate_wave_telemetry,
    is_telemetry_stale,
    normalize_trigger_fingerprint,
    parse_telemetry_timestamp_utc,
)


def _register_dormant_cost_hypothesis(repo_root: Path, hypothesis_id: str = "hyp-cost-1") -> Path:
    store = repo_root / ".ops" / "reopen_radar.jsonl"
    store.parent.mkdir(parents=True, exist_ok=True)
    reg = ReopenRadarRegistry(store_path=store, repo_root=repo_root)
    reg.register(
        hypothesis_id=hypothesis_id,
        title="Re-try cheap routing when inference cost drops",
        description="Reopen when inference_cost_per_1m <= 0.5",
        tags=("cost", "routing"),
        reason_deferred="cost too high",
        proposed_wave_action="re-evaluate routing",
        status="dormant",
        conditions=(
            TriggerCondition(
                metric_key="inference_cost_per_1m",
                operator="<=",
                threshold=0.5,
                unit="usd",
            ),
        ),
    )
    return store


def test_trigger_fingerprint_normalization_is_deterministic() -> None:
    fp1 = normalize_trigger_fingerprint("  CI Timeout   on  Unit Suite ", commit_sha="ABCDEF1234567890")
    fp2 = normalize_trigger_fingerprint("ci timeout on unit suite", commit_sha="abcdef1234569999")
    fp3 = normalize_trigger_fingerprint("different failure mode", commit_sha="abcdef1234567890")
    assert fp1 == fp2
    assert fp1 != fp3
    assert len(fp1) == 16


def test_staleness_decay_fresh_stale_missing_and_malformed() -> None:
    now = "2026-12-31T12:00:00Z"

    stale, reason = is_telemetry_stale(
        {"telemetry_timestamp_utc": "2026-12-31T11:30:00Z"},
        now_utc=now,
        max_age_seconds=3600.0,
        require_timestamp=True,
    )
    assert stale is False
    assert reason == ""

    stale, reason = is_telemetry_stale(
        {"telemetry_timestamp_utc": "2026-12-29T00:00:00Z"},
        now_utc=now,
        max_age_seconds=3600.0,
        require_timestamp=True,
    )
    assert stale is True
    assert "stale_timestamp" in reason

    stale, reason = is_telemetry_stale(
        {"telemetry_timestamp_utc": "not-a-timestamp"},
        now_utc=now,
        max_age_seconds=3600.0,
    )
    assert stale is True
    assert "malformed_timestamp" in reason

    stale, reason = is_telemetry_stale(
        {},
        now_utc=now,
        max_age_seconds=3600.0,
        require_timestamp=True,
    )
    assert stale is True
    assert reason == "missing_timestamp"

    stale, reason = is_telemetry_stale(
        {"telemetry_age_seconds": 7200},
        now_utc=now,
        max_age_seconds=3600.0,
    )
    assert stale is True
    assert "stale_age" in reason

    assert parse_telemetry_timestamp_utc("2026-12-31T12:00:00Z") is not None
    assert parse_telemetry_timestamp_utc("garbage") is None


def test_evaluator_fails_closed_on_stale_or_malformed_telemetry(tmp_path: Path) -> None:
    store = _register_dormant_cost_hypothesis(tmp_path)

    stale_eval = evaluate_wave_telemetry(
        tmp_path,
        store_path=store,
        wave_telemetry={
            "telemetry_timestamp_utc": "2026-12-01T00:00:00Z",
            "metrics": {"inference_cost_per_1m": 0.25},
        },
        now_utc="2026-12-31T12:00:00Z",
        staleness_decay_seconds=3600.0,
    )
    assert stale_eval.stale_suppressed is True
    assert stale_eval.reopened_count == 0
    assert stale_eval.unlock_receipts == ()

    malformed_eval = evaluate_wave_telemetry(
        tmp_path,
        store_path=store,
        wave_telemetry={
            "telemetry_timestamp_utc": "invalid-iso",
            "metrics": {"inference_cost_per_1m": 0.25},
        },
        now_utc="2026-12-31T12:00:00Z",
    )
    assert malformed_eval.stale_suppressed is True
    assert malformed_eval.reopened_count == 0

    fresh_eval = evaluate_wave_telemetry(
        tmp_path,
        store_path=store,
        wave_telemetry={
            "telemetry_timestamp_utc": "2026-12-31T11:55:00Z",
            "metrics": {"inference_cost_per_1m": 0.25},
        },
        now_utc="2026-12-31T12:00:00Z",
        staleness_decay_seconds=3600.0,
    )
    assert fresh_eval.stale_suppressed is False
    assert fresh_eval.reopened_count == 1
    assert len(fresh_eval.unlock_receipts) == 1


def test_evaluator_deduplicates_repeated_trigger_receipts_in_dry_run(tmp_path: Path) -> None:
    store = _register_dormant_cost_hypothesis(tmp_path)
    evaluator = TriggerEvaluator(tmp_path, store_path=store)

    first = evaluator.evaluate(
        wave_telemetry={"metrics": {"inference_cost_per_1m": 0.2}, "commit_sha": "abc123def456"},
        dry_run=True,
        now_utc="2026-12-31T12:00:00Z",
    )
    second = evaluator.evaluate(
        wave_telemetry={"metrics": {"inference_cost_per_1m": 0.2}, "commit_sha": "abc123def456"},
        dry_run=True,
        now_utc="2026-12-31T12:05:00Z",
    )
    assert len(first.unlock_receipts) == 1
    assert first.dedup_suppressed_count == 0
    assert len(second.unlock_receipts) == 0
    assert second.dedup_suppressed_count == 1


def test_auto_ingest_deduplicates_across_cids_and_prs(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    fp_a = normalize_root_cause_fingerprint(
        "  Flaky   Windows Pipe Close  ",
        candidate_sha="DEADBEEF12349999",
        task_family="runtime",
        outcome_state="CLOSEOUT",
    )
    fp_b = normalize_root_cause_fingerprint(
        "flaky windows pipe close",
        candidate_sha="deadbeef12340000",
        task_family="RUNTIME",
        outcome_state="closeout",
    )
    assert fp_a == fp_b

    r1 = auto_ingest_closeout_memory(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        cid="cid-1111",
        done_data={
            "pr_number": 101,
            "candidate_sha": "deadbeef12349999",
            "summary": "Flaky Windows Pipe Close",
            "held_findings": ["Re-check pipe handle cleanup"],
        },
        task_family="runtime",
    )
    assert r1["epistemic_memory_appended"] is True
    assert r1["dedup_skipped"] is False
    assert r1["graveyard_appended"] >= 1

    # Different CID & PR number, equivalent normalized root-cause + commit prefix -> deduped
    r2 = auto_ingest_closeout_memory(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        cid="cid-2222",
        done_data={
            "pr_number": 102,
            "candidate_sha": "deadbeef12340000",
            "summary": "  flaky   windows pipe close ",
            "held_findings": ["Re-check pipe handle cleanup"],
        },
        task_family="runtime",
    )
    assert r2["epistemic_memory_appended"] is False
    assert r2["dedup_skipped"] is True

    ep_lines = (ops_dir / EPISTEMIC_CLOSEOUT_REL).read_text(encoding="utf-8").strip().splitlines()
    assert len(ep_lines) == 1
    assert json.loads(ep_lines[0])["fingerprint"] == fp_a

    gy_lines = (ops_dir / GRAVEYARD_REL).read_text(encoding="utf-8").strip().splitlines()
    assert len(gy_lines) == 1


def test_auto_ingest_fails_closed_on_malformed_or_stale_timestamp(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    r_bad = auto_ingest_closeout_memory(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        cid="cid-bad",
        done_data={"summary": "Bad ts event", "timestamp_utc": "not-iso"},
    )
    assert r_bad["ok"] is True
    assert r_bad["stale_suppressed"] is True
    assert r_bad["epistemic_memory_appended"] is False
    assert not (ops_dir / EPISTEMIC_CLOSEOUT_REL).exists()

    r_stale = auto_ingest_closeout_memory(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        cid="cid-stale",
        done_data={"summary": "Stale event", "timestamp_utc": "2020-01-01T00:00:00Z"},
        max_age_seconds=3600.0,
    )
    assert r_stale["ok"] is True
    assert r_stale["stale_suppressed"] is True
    assert r_stale["epistemic_memory_appended"] is False
