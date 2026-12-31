"""Behavioral tests for adaptive freshness decay and its Gen-3 organ wiring."""

from __future__ import annotations

from pathlib import Path

from fractalpus.mcp_server.discovery import discover_gen3_organs
from fractalpus.mcp_server.gen3_organs import world_fabric_freshness_organ
from fractalpus.mcp_server.tools import call_tool
from fractalpus.world_fabric.freshness_decay import (
    DECISION_EVICT_STALE,
    DECISION_HIT_FRESH,
    DECISION_VERIFY_GEAR1,
    CachedGroundingEntry,
    FreshnessPolicy,
    FreshnessSignals,
    compute_region_pixel_delta,
    decay_entries,
)
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_compute_region_pixel_delta_buffers() -> None:
    assert compute_region_pixel_delta(b"", b"") == 0.0
    assert compute_region_pixel_delta(b"", b"abc") == 1.0
    assert compute_region_pixel_delta(b"abc", b"") == 1.0
    assert compute_region_pixel_delta(b"abcd", b"abcd") == 0.0
    assert compute_region_pixel_delta(b"abcd", b"abXY") == 0.5
    assert compute_region_pixel_delta(b"abcd", b"WXYZ") == 1.0
    assert compute_region_pixel_delta(b"ab", b"abcd") == 0.5
    assert compute_region_pixel_delta(bytearray(b"aaaa"), memoryview(b"aaab")) == 0.25


def test_evaluate_monotonicity_across_signals() -> None:
    policy = FreshnessPolicy()
    entry = CachedGroundingEntry(entry_id="btn-1", label="confirm_button", base_confidence=0.95)

    pixel_scores = [
        policy.evaluate(entry, FreshnessSignals(pixel_delta_magnitude=d)).effective_confidence
        for d in (0.0, 0.05, 0.2, 0.5, 0.9)
    ]
    assert pixel_scores == sorted(pixel_scores, reverse=True)
    assert pixel_scores[0] > pixel_scores[-1]

    focus_scores = [
        policy.evaluate(entry, FreshnessSignals(focus_transitions=c)).effective_confidence
        for c in (0, 1, 2, 3, 5)
    ]
    assert focus_scores == sorted(focus_scores, reverse=True)
    assert focus_scores[0] > focus_scores[-1]

    input_scores = [
        policy.evaluate(entry, FreshnessSignals(input_mutations=c)).effective_confidence
        for c in (0, 1, 2, 4)
    ]
    assert input_scores == sorted(input_scores, reverse=True)
    assert input_scores[0] > input_scores[-1]

    age_scores = [
        policy.evaluate(entry, FreshnessSignals(elapsed_seconds=t)).effective_confidence
        for t in (0.0, 5.0, 15.0, 30.0, 90.0)
    ]
    assert age_scores == sorted(age_scores, reverse=True)
    assert age_scores[0] > age_scores[-1]


def test_source_weight_differentiation() -> None:
    policy = FreshnessPolicy()
    signals = FreshnessSignals(elapsed_seconds=0.0)
    jev = policy.evaluate(CachedGroundingEntry("e1", "nav_bar", 0.9, source="jev"), signals)
    uia = policy.evaluate(CachedGroundingEntry("e2", "nav_bar", 0.9, source="uia"), signals)
    som = policy.evaluate(CachedGroundingEntry("e3", "nav_bar", 0.9, source="som"), signals)
    other = policy.evaluate(CachedGroundingEntry("e4", "nav_bar", 0.9, source="unknown"), signals)

    assert jev.effective_confidence > uia.effective_confidence
    assert uia.effective_confidence > som.effective_confidence
    assert som.effective_confidence > other.effective_confidence
    assert jev.model_slug == MODEL_SLUG_JEV_1_16_0


def test_three_outcome_separation() -> None:
    policy = FreshnessPolicy()
    entry = CachedGroundingEntry("e1", "confirm_button", 0.96, source="jev", cached_at=100.0)

    fresh = policy.evaluate(
        entry,
        FreshnessSignals(pixel_delta_magnitude=0.0, focus_transitions=0, input_mutations=0),
        now_ts=102.0,
    )
    assert fresh.decision == DECISION_HIT_FRESH
    assert fresh.elapsed_seconds == 2.0

    verify = policy.evaluate(
        entry,
        FreshnessSignals(pixel_delta_magnitude=0.05, focus_transitions=1, input_mutations=0),
        now_ts=102.0,
    )
    assert verify.decision == DECISION_VERIFY_GEAR1

    evict_pixel = policy.evaluate(
        entry,
        FreshnessSignals(pixel_delta_magnitude=0.60),
        now_ts=101.0,
    )
    assert evict_pixel.decision == DECISION_EVICT_STALE

    evict_focus = policy.evaluate(
        entry,
        FreshnessSignals(focus_transitions=3),
        now_ts=101.0,
    )
    assert evict_focus.decision == DECISION_EVICT_STALE

    evict_input = policy.evaluate(
        entry,
        FreshnessSignals(input_mutations=2),
        now_ts=101.0,
    )
    assert evict_input.decision == DECISION_EVICT_STALE


def test_decay_entries_batch_partition_and_empty() -> None:
    empty = decay_entries([])
    assert empty.total == 0
    assert empty.eviction_rate == 0.0
    assert empty.mean_effective_confidence == 0.0
    assert empty.decision_histogram == {
        DECISION_HIT_FRESH: 0,
        DECISION_VERIFY_GEAR1: 0,
        DECISION_EVICT_STALE: 0,
    }

    entries = [
        CachedGroundingEntry("fresh-1", "submit_btn", 0.96, source="jev", cached_at=100.0),
        CachedGroundingEntry("verify-1", "nav_bar", 0.90, source="uia", cached_at=100.0),
        CachedGroundingEntry("evict-1", "dialog_ok", 0.85, source="som", cached_at=100.0),
    ]
    signals_by_id = {
        "fresh-1": FreshnessSignals(pixel_delta_magnitude=0.0),
        "verify-1": FreshnessSignals(pixel_delta_magnitude=0.04, focus_transitions=1),
        "evict-1": FreshnessSignals(input_mutations=2),
    }
    result = decay_entries(entries, signals_by_id=signals_by_id, now_ts=102.0)

    assert result.total == 3
    assert [d.entry_id for d in result.fresh] == ["fresh-1"]
    assert [d.entry_id for d in result.needs_verify] == ["verify-1"]
    assert [d.entry_id for d in result.evicted] == ["evict-1"]
    assert result.decision_histogram == {
        DECISION_HIT_FRESH: 1,
        DECISION_VERIFY_GEAR1: 1,
        DECISION_EVICT_STALE: 1,
    }
    assert abs(result.eviction_rate - (1.0 / 3.0)) < 1e-9
    assert 0.0 < result.mean_effective_confidence < 1.0


def test_organ_handle_and_discovery() -> None:
    errors: list[str] = []
    organs = discover_gen3_organs(record_errors=errors)
    assert errors == []
    assert any(o.get("name") == "world_fabric_freshness" for o in organs)

    status = world_fabric_freshness_organ.handle({"action": "status"}, REPO_ROOT)
    assert status["ok"] is True
    assert status["organ"] == "world_fabric_freshness"
    assert status["policy"]["model_slug"] == MODEL_SLUG_JEV_1_16_0

    eval_bytes = world_fabric_freshness_organ.handle(
        {
            "action": "evaluate",
            "entry": {"entry_id": "b1", "label": "confirm_button", "base_confidence": 0.95},
            "before": b"abcdefgh",
            "after": b"abcdWXYZ",
        },
        REPO_ROOT,
    )
    assert eval_bytes["ok"] is True
    assert eval_bytes["computed_pixel_delta"] == 0.5
    assert eval_bytes["decision"] == DECISION_EVICT_STALE

    eval_hex = world_fabric_freshness_organ.handle(
        {
            "action": "evaluate",
            "entry": {"entry_id": "h1", "label": "nav_bar", "base_confidence": 0.95},
            "before": "00010203",
            "after": "00010203",
        },
        REPO_ROOT,
    )
    assert eval_hex["ok"] is True
    assert eval_hex["computed_pixel_delta"] == 0.0
    assert eval_hex["decision"] == DECISION_HIT_FRESH

    batch = world_fabric_freshness_organ.handle(
        {
            "action": "decay_entries",
            "entries": [
                {"entry_id": "e1", "label": "a", "base_confidence": 0.95, "cached_at": 10.0},
                {"entry_id": "e2", "label": "b", "base_confidence": 0.95, "cached_at": 10.0},
            ],
            "signals_by_id": {
                "e1": {"pixel_delta_magnitude": 0.0},
                "e2": {"pixel_delta_magnitude": 0.8},
            },
            "now_ts": 11.0,
        },
        REPO_ROOT,
    )
    assert batch["ok"] is True
    assert batch["decision_histogram"][DECISION_HIT_FRESH] == 1
    assert batch["decision_histogram"][DECISION_EVICT_STALE] == 1

    unknown = world_fabric_freshness_organ.handle({"action": "bogus"}, REPO_ROOT)
    assert unknown["ok"] is False


def test_call_tool_fractalpus_do_dispatch() -> None:
    status_res = call_tool(
        "fractalpus_do",
        {
            "intent": "check world fabric freshness policy status",
            "organ": "world_fabric_freshness",
            "organ_params": {"action": "status"},
        },
        repo_root=REPO_ROOT,
    )
    assert status_res["ok"] is True
    assert status_res["organ"] == "world_fabric_freshness"

    eval_res = call_tool(
        "fractalpus_do",
        {
            "intent": "evaluate cached grounding entry freshness",
            "organ": "world_fabric_freshness",
            "organ_params": {
                "action": "evaluate",
                "entry": {"entry_id": "u1", "label": "submit_btn", "base_confidence": 0.96},
                "signals": {"pixel_delta_magnitude": 0.0, "elapsed_seconds": 1.0},
            },
        },
        repo_root=REPO_ROOT,
    )
    assert eval_res["ok"] is True
    assert eval_res["decision"] == DECISION_HIT_FRESH

    batch_res = call_tool(
        "fractalpus_do",
        {
            "intent": "decay batch of grounding entries",
            "organ": "world_fabric_freshness",
            "organ_params": {
                "action": "decay_entries",
                "entries": [
                    {"entry_id": "k1", "label": "ok_btn", "base_confidence": 0.96},
                    {"entry_id": "k2", "label": "stale_btn", "base_confidence": 0.90},
                ],
                "signals_by_id": {
                    "k1": {"pixel_delta_magnitude": 0.0},
                    "k2": {"input_mutations": 3},
                },
            },
        },
        repo_root=REPO_ROOT,
    )
    assert batch_res["ok"] is True
    assert batch_res["total"] == 2
    assert batch_res["decision_histogram"][DECISION_EVICT_STALE] == 1
