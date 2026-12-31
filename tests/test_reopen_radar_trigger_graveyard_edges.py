"""Fail-closed edge tests for reopen radar trigger evaluator & graveyard wisdom pipeline."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.reopen_radar.graveyard_wisdom_pipeline import (
    GraveyardWisdomCard,
    _extract_graveyard_candidates,
    load_wisdom_cards,
    sync_graveyard_wisdom,
    synthesize_wisdom_cards,
)
from fractalpus.reopen_radar.trigger_evaluator import (
    ReopenUnlockReceipt,
    TriggerEvaluator,
    collect_wave_telemetry,
    is_telemetry_stale,
    normalize_wave_telemetry,
    parse_telemetry_timestamp_utc,
)


class TestTriggerEvaluatorEdges:
    """Fail-closed edge coverage for trigger_evaluator."""

    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf])
    def test_collect_wave_telemetry_drops_non_finite_overrides(
        self, tmp_path: Path, bad_val: float
    ) -> None:
        snapshot, _sources = collect_wave_telemetry(
            tmp_path,
            overrides={
                "inference_cost_per_1m": bad_val,
                "valid_metric": 42.5,
            },
        )
        assert "inference_cost_per_1m" not in snapshot
        assert snapshot["valid_metric"] == 42.5

    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf])
    def test_normalize_wave_telemetry_drops_non_finite_values(
        self, bad_val: float
    ) -> None:
        flat = normalize_wave_telemetry(
            {
                "cost_per_1m": bad_val,
                "blood_hook": {"latency_ms": bad_val, "ok": True},
                "throughput": {"delta": bad_val, "delta_pct": 12.0},
            }
        )
        assert "cost_per_1m" not in flat
        assert "blood_hook_latency_ms" not in flat
        assert flat["blood_hook_ok"] is True
        assert "throughput_delta" not in flat
        assert flat["throughput_delta_pct"] == 12.0

    @pytest.mark.parametrize(
        ("age_val", "expected_reason"),
        [
            (math.nan, "invalid_age:age_seconds"),
            (math.inf, "invalid_age:age_seconds"),
            (-math.inf, "invalid_age:age_seconds"),
            (-5.0, "invalid_age:age_seconds"),
            (True, "malformed_age:age_seconds"),
            ("not-a-number", "malformed_age:age_seconds"),
        ],
    )
    def test_is_telemetry_stale_fails_closed_on_invalid_age(
        self, age_val: object, expected_reason: str
    ) -> None:
        stale, reason = is_telemetry_stale(
            {"age_seconds": age_val},
            now_utc="2026-12-31T12:00:00Z",
            max_age_seconds=3600.0,
        )
        assert stale is True
        assert reason == expected_reason

    @pytest.mark.parametrize("bad_decay", [0.0, -10.0, math.nan, math.inf])
    def test_is_telemetry_stale_fails_closed_on_invalid_decay_window(
        self, bad_decay: float
    ) -> None:
        stale, reason = is_telemetry_stale(
            {"timestamp_utc": "2026-12-31T12:00:00Z"},
            now_utc="2026-12-31T12:00:00Z",
            max_age_seconds=bad_decay,
        )
        assert stale is True
        assert reason == "invalid_decay_window"

    def test_is_telemetry_stale_requires_timestamp_when_requested(self) -> None:
        stale, reason = is_telemetry_stale(
            {},
            now_utc="2026-12-31T12:00:00Z",
            max_age_seconds=60.0,
            require_timestamp=True,
        )
        assert stale is True
        assert reason == "missing_timestamp"

    @pytest.mark.parametrize("bad_ts", [None, "", "   ", 12345, "not-an-iso-date"])
    def test_parse_telemetry_timestamp_utc_rejects_malformed(
        self, bad_ts: object
    ) -> None:
        assert parse_telemetry_timestamp_utc(bad_ts) is None

    @pytest.mark.parametrize(
        "payload",
        [
            "not-a-mapping",
            {},
            {"receipt_id": "", "hypothesis_id": "h1", "evaluated_at_utc": "2026-12-31T00:00:00Z"},
            {"receipt_id": "r1", "hypothesis_id": "   ", "evaluated_at_utc": "2026-12-31T00:00:00Z"},
            {"receipt_id": "r1", "hypothesis_id": "h1", "evaluated_at_utc": ""},
        ],
    )
    def test_reopen_unlock_receipt_from_dict_rejects_invalid_metadata(
        self, payload: object
    ) -> None:
        with pytest.raises((ValueError, TypeError)):
            ReopenUnlockReceipt.from_dict(payload)  # type: ignore[arg-type]

    def test_reopen_unlock_receipt_from_dict_filters_malformed_nested_fields(self) -> None:
        receipt = ReopenUnlockReceipt.from_dict(
            {
                "receipt_id": "rr-1",
                "hypothesis_id": "hyp-1",
                "evaluated_at_utc": "2026-12-31T00:00:00Z",
                "matched_conditions": ["bad", {"metric_key": "k", "operator": ">=", "threshold": 1}],
                "measurements": "not-a-dict",
            }
        )
        assert receipt.matched_conditions == (
            {"metric_key": "k", "operator": ">=", "threshold": 1},
        )
        assert receipt.measurements == {}

    def test_trigger_evaluator_empty_store_returns_empty_result(
        self, tmp_path: Path
    ) -> None:
        evaluator = TriggerEvaluator(tmp_path)
        result = evaluator.evaluate(
            wave_telemetry={"timestamp_utc": "2026-12-31T12:00:00Z"},
            now_utc="2026-12-31T12:00:00Z",
            staleness_decay_seconds=3600.0,
        )
        assert result.reopened_count == 0
        assert result.unlock_receipts == ()
        assert result.stale_suppressed is False


class TestGraveyardWisdomPipelineEdges:
    """Fail-closed edge coverage for graveyard_wisdom_pipeline."""

    def test_extract_graveyard_candidates_rejects_malformed_records(
        self, tmp_path: Path
    ) -> None:
        graveyard = tmp_path / "graveyard.jsonl"
        lines = [
            "{not valid json",
            json.dumps(["a", "list", "not", "a", "dict"]),
            json.dumps(
                {
                    "hypothesis_id": "bad-op",
                    "conditions": [{"metric_key": "clean_micro_releases", "operator": "~=", "threshold": 5}],
                }
            ),
            json.dumps(
                {
                    "hypothesis_id": "nan-threshold",
                    "conditions": [{"metric_key": "clean_micro_releases", "operator": ">=", "threshold": float("nan")}],
                }
            ),
            json.dumps(
                {
                    "hypothesis_id": "inf-threshold",
                    "metric_key": "clean_micro_releases",
                    "operator": ">=",
                    "threshold": float("inf"),
                }
            ),
            json.dumps(
                {
                    "hypothesis_id": "blank-metric",
                    "metric_key": "   ",
                    "operator": ">=",
                    "threshold": 3,
                }
            ),
            json.dumps(
                {
                    "hypothesis_id": "valid-one",
                    "title": "Valid deferred idea",
                    "metric_key": "clean_micro_releases",
                    "operator": ">=",
                    "threshold": 5,
                    "tags": "single_tag",
                }
            ),
        ]
        graveyard.write_text("\n".join(lines), encoding="utf-8")

        candidates, read_count = _extract_graveyard_candidates(graveyard)
        assert read_count == 5
        assert len(candidates) == 1
        assert candidates[0]["hypothesis_id"] == "valid-one"
        assert candidates[0]["tags"] == ("single_tag",)

    @pytest.mark.parametrize("bad_reopen", [math.nan, math.inf, -math.inf, True, "bad", -3])
    def test_synthesize_wisdom_cards_handles_invalid_reopen_count(
        self, bad_reopen: object
    ) -> None:
        cards = synthesize_wisdom_cards(
            [
                {
                    "title": "Flaky gate",
                    "reason": "timeout",
                    "reopen_count": bad_reopen,
                    "severity": "P2",
                }
            ],
            now_utc="2026-12-31T12:00:00Z",
        )
        assert len(cards) == 1
        assert cards[0].reopen_count == 1
        assert cards[0].severity == "P2"

    def test_synthesize_wisdom_cards_empty_records(self) -> None:
        assert synthesize_wisdom_cards([]) == []

    @pytest.mark.parametrize(
        "bad_payload",
        [
            "not-a-dict",
            {},
            {"card_id": "", "signature": "sig-1"},
            {"card_id": "c-1", "signature": "   "},
        ],
    )
    def test_wisdom_card_from_dict_rejects_invalid_identifiers(
        self, bad_payload: object
    ) -> None:
        with pytest.raises((ValueError, TypeError)):
            GraveyardWisdomCard.from_dict(bad_payload)  # type: ignore[arg-type]

    def test_load_wisdom_cards_skips_malformed_lines(self, tmp_path: Path) -> None:
        cards_path = tmp_path / "cards.jsonl"
        valid = GraveyardWisdomCard(
            card_id="gwc-1",
            signature="sig-1",
            title="Valid card",
            summary="Valid summary",
            source_kind="graveyard",
            source_ref="graveyard.jsonl:1",
            reason="deferred",
            expiry_utc="2027-01-30T00:00:00Z",
            severity="P2",
            reopen_count=1,
        ).to_dict()
        cards_path.write_text(
            "\n".join(
                [
                    "{bad json",
                    json.dumps(["not", "a", "dict"]),
                    json.dumps({"card_id": "", "signature": "sig-empty"}),
                    json.dumps(valid),
                ]
            ),
            encoding="utf-8",
        )
        loaded = load_wisdom_cards(cards_path)
        assert len(loaded) == 1
        assert loaded[0].card_id == "gwc-1"

    def test_sync_graveyard_wisdom_empty_repo_returns_empty_report(
        self, tmp_path: Path
    ) -> None:
        report = sync_graveyard_wisdom(
            tmp_path,
            dry_run=True,
            now_utc="2026-12-31T12:00:00Z",
        )
        assert report.ingested_count == 0
        assert report.unlocked_count == 0
        assert report.contracts == ()
        assert report.effects == ()
        assert report.rejected_entries == ()
