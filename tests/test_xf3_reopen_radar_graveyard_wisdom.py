"""Behavioral invariant tests for XF-3 Reopen-Radar & Graveyard Wisdom Pipeline (#7385)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.reopen_radar.auto_ingest import (
    EPISTEMIC_CLOSEOUT_REL,
    GRAVEYARD_REL,
    auto_ingest_closeout_memory,
)
from fractalpus.reopen_radar.autonomic_feedback import (
    AutonomicFeedbackLoop,
    CommandReceipt,
    FrictionReceipt,
)
from fractalpus.reopen_radar.graveyard_wisdom_pipeline import (
    DecisionContractV1,
    DecisionEffectV1,
    GraveyardWisdomPipeline,
    format_wisdom_cards_for_cone,
    synthesize_wisdom_cards,
    verify_decision_contract,
    verify_decision_effect,
)


def _make_receipt(
    *,
    wave_id: str,
    wave_index: int,
    fingerprint: str,
    symptom: str,
    latency_ms: float | None = 12.5,
) -> FrictionReceipt:
    return FrictionReceipt(
        wave_id=wave_id,
        wave_index=wave_index,
        fingerprint=fingerprint,
        symptom=symptom,
        source_path="ops/rsi/wave.jsonl",
        command_receipt=CommandReceipt(
            command="pytest -q",
            exit_code=1,
            stderr_excerpt="boom",
            evidence_path="ops/rsi/wave.jsonl",
            recorded_at_utc="2026-12-30T10:00:00Z",
        ),
        latency_ms=latency_ms,
        recorded_at_utc="2026-12-30T10:00:00Z",
    )


def test_auto_ingest_idempotent_and_corrupt_jsonl_resilient(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ep_path = ops_dir / EPISTEMIC_CLOSEOUT_REL
    ep_path.parent.mkdir(parents=True, exist_ok=True)
    ep_path.write_text("{not valid json}\n\"just-a-string\"\n", encoding="utf-8")

    payload = {
        "pr_number": 7385,
        "candidate_sha": "abc123def456",
        "title": "Harden reopen radar pipeline",
        "merged": True,
        "held_findings": ["Re-check stale wisdom filtering after rotation"],
    }
    first = auto_ingest_closeout_memory(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        cid="cid-xf3-1",
        done_data=payload,
        task_family="reopen_radar",
    )
    assert first["epistemic_memory_appended"] is True
    assert first["dedup_skipped"] is False
    assert first["graveyard_appended"] >= 1
    assert first["reopen_radar_registered"] >= 1

    second = auto_ingest_closeout_memory(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        cid="cid-xf3-1",
        done_data=payload,
        task_family="reopen_radar",
    )
    assert second["dedup_skipped"] is True
    assert second["epistemic_memory_appended"] is False
    assert second["graveyard_appended"] == 0


@pytest.mark.parametrize(
    ("event_ts", "max_age", "expected_reason"),
    [
        ("not-a-timestamp", 3600.0, "malformed_timestamp"),
        ("2020-01-01T00:00:00Z", 60.0, "stale_timestamp"),
        ("2026-12-30T00:00:00Z", 0.0, "invalid_decay_window"),
        ("2026-12-30T00:00:00Z", -10.0, "invalid_decay_window"),
        ("2026-12-30T00:00:00Z", math.nan, "invalid_decay_window"),
        ("2026-12-30T00:00:00Z", math.inf, "invalid_decay_window"),
        ("2026-12-30T00:00:00Z", True, "invalid_decay_window"),
    ],
)
def test_auto_ingest_suppresses_stale_or_invalid_decay_window(
    tmp_path: Path,
    event_ts: str,
    max_age: object,
    expected_reason: str,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    result = auto_ingest_closeout_memory(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        cid="cid-xf3-stale",
        done_data={"title": "Should be suppressed", "merged": True},
        event_timestamp_utc=event_ts,
        max_age_seconds=max_age,  # type: ignore[arg-type]
    )
    assert result["stale_suppressed"] is True
    assert result["suppression_reason"] == expected_reason
    assert result["epistemic_memory_appended"] is False


@pytest.mark.parametrize("bad_latency", [math.nan, math.inf, -math.inf, -1.0])
def test_friction_receipt_rejects_non_finite_or_negative_latency(bad_latency: float) -> None:
    with pytest.raises(ValueError, match="finite float >= 0"):
        _make_receipt(
            wave_id="w1",
            wave_index=0,
            fingerprint="fp-bad-lat",
            symptom="corrupt latency",
            latency_ms=bad_latency,
        )


def test_autonomic_feedback_filters_superseded_graveyard_and_deduplicates(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    gy_path = ops_dir / GRAVEYARD_REL
    gy_records = [
        {
            "id": "old-superseded",
            "title": "Obsolete failure mode",
            "reason": "Already fixed long ago",
            "status": "superseded",
            "severity": "P0",
        },
        {
            "id": "active-scar",
            "title": "Active flaky lock",
            "reason": "Still needs monitoring",
            "status": "active",
            "severity": "P2",
            "expiry_utc": "2027-06-01T00:00:00Z",
        },
    ]
    gy_path.write_text(
        "\n".join(json.dumps(r) for r in gy_records) + "\n{corrupt}\n",
        encoding="utf-8",
    )

    receipts = [
        _make_receipt(
            wave_id="w1",
            wave_index=0,
            fingerprint="fp-repeat-1",
            symptom="Timeout talking to worker",
            latency_ms=100.0,
        ),
        _make_receipt(
            wave_id="w2",
            wave_index=1,
            fingerprint="fp-repeat-1",
            symptom="Timeout talking to worker",
            latency_ms=80.0,
        ),
    ]
    loop = AutonomicFeedbackLoop(tmp_path, graveyard_path=gy_path)
    report1 = loop.run(
        read_only=False,
        friction_receipts=receipts,
        now_utc="2026-12-30T12:00:00Z",
    )
    assert report1.recurring_clusters_found == 1
    assert report1.new_scars_count == 1
    assert report1.deduplicated_scars_count == 0
    card_titles = {c.title for c in report1.wisdom_cards}
    assert "Active flaky lock" in card_titles
    assert "Obsolete failure mode" not in card_titles

    report2 = loop.run(
        read_only=False,
        friction_receipts=receipts,
        now_utc="2026-12-30T12:05:00Z",
    )
    assert report2.new_scars_count == 0
    assert report2.deduplicated_scars_count == 1


def test_synthesize_wisdom_cards_skips_inactive_and_escalates_severity() -> None:
    records = [
        {
            "title": "Closed issue",
            "reason": "Done",
            "status": "resolved",
            "severity": "P0",
        },
        {
            "title": "Recurring lock contention",
            "reason": "Concurrent writes collide",
            "source_kind": "graveyard",
            "source_ref": "docs/notes.md",
            "severity": "P3",
            "expiry_utc": "2027-03-01T00:00:00Z",
        },
        {
            "title": "Recurring lock contention",
            "reason": "Concurrent writes collide",
            "source_kind": "graveyard",
            "source_ref": "docs/notes.md",
            "severity": "P3",
            "expiry_utc": "2027-04-01T00:00:00Z",
        },
    ]
    cards = synthesize_wisdom_cards(records, now_utc="2026-12-30T00:00:00Z")
    assert len(cards) == 1
    card = cards[0]
    assert card.title == "Recurring lock contention"
    assert card.reopen_count == 2
    assert card.severity == "P2"
    assert card.expiry_utc == "2027-04-01T00:00:00Z"


def test_pipeline_append_receipts_is_idempotent_and_signatures_detect_tamper(tmp_path: Path) -> None:
    contract = DecisionContractV1.create(
        hypothesis_id="hyp-1",
        title="Unlock optimization",
        source_kind="graveyard",
        source_ref="graveyard.jsonl:1",
        conditions=[{"metric_key": "clean_micro_releases", "operator": ">=", "threshold": 5}],
        emitted_utc="2026-12-30T00:00:00Z",
    )
    effect = DecisionEffectV1.create(
        contract_id=contract.contract_id,
        hypothesis_id="hyp-1",
        status_before="dormant",
        status_after="reopened_for_trial",
        unlocked=True,
        trigger_receipt={"receipt_id": "rr-1", "hypothesis_id": "hyp-1"},
        telemetry_snapshot_digest="0" * 64,
        emitted_utc="2026-12-30T00:00:00Z",
    )
    assert verify_decision_contract(contract) is True
    assert verify_decision_effect(effect) is True

    tampered_contract = DecisionContractV1.from_dict({**contract.to_dict(), "title": "Tampered"})
    tampered_effect = DecisionEffectV1.from_dict({**effect.to_dict(), "unlocked": False})
    assert verify_decision_contract(tampered_contract) is False
    assert verify_decision_effect(tampered_effect) is False

    pipeline = GraveyardWisdomPipeline(tmp_path)
    pipeline._append_receipts([contract], [effect])
    pipeline._append_receipts([contract], [effect])
    lines = [
        ln for ln in pipeline.receipts_path.read_text(encoding="utf-8").splitlines() if ln.strip()
    ]
    assert len(lines) == 2


def test_format_wisdom_cards_filters_expired_and_respects_budget() -> None:
    cards = synthesize_wisdom_cards(
        [
            {
                "title": "Expired wisdom",
                "reason": "Old TTL",
                "severity": "P0",
                "expiry_utc": "2026-01-01T00:00:00Z",
            },
            {
                "title": "Live wisdom",
                "reason": "Still relevant for active waves",
                "severity": "P1",
                "expiry_utc": "2027-01-01T00:00:00Z",
            },
        ],
        now_utc="2026-12-30T00:00:00Z",
    )
    block = format_wisdom_cards_for_cone(cards, char_budget=500, now_utc="2026-12-30T00:00:00Z")
    assert "Live wisdom" in block
    assert "Expired wisdom" not in block
    assert len(block) <= 500
