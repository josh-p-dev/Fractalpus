"""Behavioral tests for IR-3 (#5988) reopen-radar trigger precision & graveyard wisdom."""

from __future__ import annotations

import json
import math
from pathlib import Path

from fractalpus.reopen_radar.graveyard_wisdom_pipeline import (
    format_wisdom_cards_for_cone,
    synthesize_wisdom_cards,
)
from fractalpus.reopen_radar.trigger_evaluator import (
    collect_wave_telemetry,
    is_telemetry_stale,
    normalize_trigger_fingerprint,
    normalize_wave_telemetry,
)


def test_is_telemetry_stale_fails_closed_on_bool_and_malformed_inputs() -> None:
    now = "2026-12-31T10:00:00Z"

    stale_bool, reason_bool = is_telemetry_stale(
        {"telemetry_age_seconds": True},
        now_utc=now,
        max_age_seconds=3600.0,
    )
    assert stale_bool is True
    assert reason_bool == "malformed_age:telemetry_age_seconds"

    stale_ts, reason_ts = is_telemetry_stale(
        {"timestamp_utc": "not-an-iso-timestamp"},
        now_utc=now,
        max_age_seconds=3600.0,
    )
    assert stale_ts is True
    assert reason_ts == "malformed_timestamp:timestamp_utc"

    stale_neg, reason_neg = is_telemetry_stale(
        {"age_seconds": -5.0},
        now_utc=now,
        max_age_seconds=3600.0,
    )
    assert stale_neg is True
    assert reason_neg == "invalid_age:age_seconds"

    stale_missing, reason_missing = is_telemetry_stale(
        {},
        now_utc=now,
        max_age_seconds=3600.0,
        require_timestamp=True,
    )
    assert stale_missing is True
    assert reason_missing == "missing_timestamp"

    stale_fresh, reason_fresh = is_telemetry_stale(
        {"timestamp_utc": "2026-12-31T09:50:00Z"},
        now_utc=now,
        max_age_seconds=3600.0,
        require_timestamp=True,
    )
    assert stale_fresh is False
    assert reason_fresh == ""


def test_normalize_wave_telemetry_drops_non_finite_floats() -> None:
    flat = normalize_wave_telemetry(
        {
            "openrouter_floor": {
                "cost_per_1m": math.nan,
                "inference_cost_per_1m": math.inf,
            },
            "blood_hook": {"latency_ms": 12.5},
            "metrics": {"good_metric": 42, "bad_metric": float("-inf")},
        }
    )
    assert "cost_per_1m" not in flat
    assert "inference_cost_per_1m" not in flat
    assert "bad_metric" not in flat
    assert flat["blood_hook_latency_ms"] == 12.5
    assert flat["good_metric"] == 42


def test_normalize_trigger_fingerprint_is_deterministic_and_deduplicates() -> None:
    fp1 = normalize_trigger_fingerprint(
        {"root_cause": "  Rate Limit 429  ", "commit_sha": "abcdef1234567890"},
        hypothesis_id="hyp-1",
    )
    fp2 = normalize_trigger_fingerprint(
        {"root_cause": "rate limit 429", "commit_sha": "ABCDEF123456ffff"},
        hypothesis_id="HYP-1",
    )
    fp3 = normalize_trigger_fingerprint(
        {"root_cause": "timeout", "commit_sha": "abcdef1234567890"},
        hypothesis_id="hyp-1",
    )
    assert fp1 == fp2
    assert fp1 != fp3


def test_collect_wave_telemetry_does_not_leak_external_host_path(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    telemetry_file = outside / "wave_metrics.json"
    telemetry_file.write_text(json.dumps({"blood_hook_latency_ms": 9.0}), encoding="utf-8")

    _snapshot, sources = collect_wave_telemetry(repo, telemetry_path=telemetry_file)
    assert "wave_metrics.json" in sources
    assert str(telemetry_file) not in sources


def test_synthesize_wisdom_cards_deduplicates_and_sanitizes_bucket_a_paths() -> None:
    win_path = "C:" + "\\" + "Users" + "\\" + "example" + "\\" + "repo" + "\\" + "file.py"
    mac_path = "/" + "Users" + "/" + "example" + "/" + "repo" + "/" + "file.py"
    records = [
        {
            "title": "Flaky lock retry",
            "reason": "Contention under burst",
            "source_kind": "graveyard",
            "source_ref": win_path,
            "severity": "P2",
            "expiry_utc": "not-a-date",
        },
        {
            "title": "Flaky lock retry",
            "reason": "Contention under burst",
            "source_kind": "graveyard",
            "source_ref": win_path,
            "provenance_links": [mac_path],
            "severity": "P2",
            "expiry_utc": "2027-02-01T00:00:00Z",
        },
    ]
    cards = synthesize_wisdom_cards(records, now_utc="2026-12-31T00:00:00Z")
    assert len(cards) == 1
    card = cards[0]
    assert card.reopen_count == 2
    assert card.severity == "P1"
    assert card.expiry_utc == "2027-02-01T00:00:00Z"
    assert win_path not in card.source_ref
    assert all(mac_path not in link for link in card.provenance_links)


def test_format_wisdom_cards_for_cone_fails_closed_on_expired_and_malformed_expiry() -> None:
    now = "2026-12-31T10:00:00Z"
    cards = synthesize_wisdom_cards(
        [
            {
                "title": "Expired card",
                "reason": "Old issue",
                "expiry_utc": "2026-12-01T00:00:00Z",
            },
            {
                "title": "Malformed expiry card",
                "reason": "Bad timestamp",
                "expiry_utc": "invalid-expiry",
            },
            {
                "title": "Active card",
                "reason": "Current guard",
                "expiry_utc": "2027-01-15T00:00:00Z",
            },
        ],
        now_utc=now,
    )
    rendered = format_wisdom_cards_for_cone(cards, now_utc=now)
    assert "Active card" in rendered
    assert "Expired card" not in rendered
    assert "Malformed expiry card" not in rendered
