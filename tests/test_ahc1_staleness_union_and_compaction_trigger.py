"""Adversarial and regression tests for AHC-1 (#9745): Active Union Triggers,
Compaction #1 Hard-Gate, Diagnostic UNKNOWN, and Banner Parity.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from hooks import shift_staleness_guard
from hooks.guards._responses import _build_pre_invocation_pulse


def _calibrated_thresholds() -> dict[str, float]:
    """Calibrated AHC-1 shift budgets where compaction #1 hard-gates RED."""
    return {
        "yellow_steps": 450.0,
        "red_steps": 900.0,
        "yellow_turns": 150.0,
        "red_turns": 300.0,
        "yellow_context_pct": 0.75,
        "red_context_pct": 0.85,
        "context_window_tokens": 1_000_000.0,
        "context_first_when_tokens_present": 1.0,
        "yellow_transcript_mb": 1.5,
        "red_transcript_mb": 3.0,
        "yellow_age_hours": 6.0,
        "red_age_hours": 10.0,
        "pcp_rotation_compactions": 1.0,
        "red_compactions": 1.0,
    }


def test_realistic_shift4_snapshot_triggers_red_with_rotation_trigger() -> None:
    """Replay Shift 4-like snapshot: has_token_total=True MUST NOT mask steps/turns/mb/compactions."""
    zone, reasons = shift_staleness_guard.evaluate_staleness(
        initial_num_steps=1133,
        transcript_stats={
            "has_transcript": 1.0,
            "has_token_total": 1.0,
            "real_turns": 337.0,
            "approx_tokens": 312_615.0,
            "size_mb": 2.04,
            "compactions": 1.0,
            "age_hours": 2.0,
        },
        thresholds=_calibrated_thresholds(),
    )
    assert zone == "red", f"expected red, got {zone} ({reasons})"
    joined = " | ".join(reasons)
    assert "[SHIFT_ROTATION_TRIGGER]" in joined
    assert "compactions=1" in joined
    assert "steps=1133" in joined
    assert "turns=337" in joined
    assert "transcript=2.0MB" in joined


def test_pre_compaction_triggers_yellow_even_with_low_token_total() -> None:
    """Pre-compaction high steps with low token count and has_token_total=True -> YELLOW."""
    zone, reasons = shift_staleness_guard.evaluate_staleness(
        initial_num_steps=500,
        transcript_stats={
            "has_transcript": 1.0,
            "has_token_total": 1.0,
            "real_turns": 40.0,
            "approx_tokens": 50_000.0,
            "size_mb": 0.4,
            "compactions": 0.0,
            "age_hours": 1.0,
        },
        thresholds=_calibrated_thresholds(),
    )
    assert zone == "yellow", f"expected yellow, got {zone} ({reasons})"
    assert any("steps=500 >= 450" in r for r in reasons), reasons


def test_active_union_evaluates_all_dimensions_with_token_telemetry_present() -> None:
    """Every dimension (turns, steps, transcript_mb, age_hours, context_pct, compactions) fires."""
    base_stats = {
        "has_transcript": 1.0,
        "has_token_total": 1.0,
        "real_turns": 10.0,
        "approx_tokens": 10_000.0,
        "size_mb": 0.1,
        "compactions": 0.0,
        "age_hours": 0.5,
    }
    thresholds = _calibrated_thresholds()

    # turns -> yellow
    z_turns, r_turns = shift_staleness_guard.evaluate_staleness(
        initial_num_steps=10,
        transcript_stats={**base_stats, "real_turns": 160.0},
        thresholds=thresholds,
    )
    assert z_turns == "yellow" and any("turns=160" in r for r in r_turns)

    # transcript_mb -> yellow
    z_mb, r_mb = shift_staleness_guard.evaluate_staleness(
        initial_num_steps=10,
        transcript_stats={**base_stats, "size_mb": 1.8},
        thresholds=thresholds,
    )
    assert z_mb == "yellow" and any("transcript=1.8MB" in r for r in r_mb)

    # age_hours -> yellow
    z_age, r_age = shift_staleness_guard.evaluate_staleness(
        initial_num_steps=10,
        transcript_stats={**base_stats, "age_hours": 7.0},
        thresholds=thresholds,
    )
    assert z_age == "yellow" and any("age=7.0h" in r for r in r_age)

    # age_hours -> red
    z_age_r, r_age_r = shift_staleness_guard.evaluate_staleness(
        initial_num_steps=10,
        transcript_stats={**base_stats, "age_hours": 11.0},
        thresholds=thresholds,
    )
    assert z_age_r == "red" and any("age=11.0h" in r for r in r_age_r)


def test_post_compaction_context_reset_cannot_mask_compaction_or_high_counts() -> None:
    """Dropping context_pct to 5% post-compaction MUST NOT return green when compactions>=1."""
    thresholds = _calibrated_thresholds()
    # Case A: compaction=1 with tiny context reset
    zone_a, reasons_a = shift_staleness_guard.evaluate_staleness(
        initial_num_steps=100,
        transcript_stats={
            "has_transcript": 1.0,
            "has_token_total": 1.0,
            "real_turns": 20.0,
            "approx_tokens": 50_000.0,
            "size_mb": 0.5,
            "compactions": 1.0,
            "age_hours": 1.0,
        },
        thresholds=thresholds,
    )
    assert zone_a == "red"
    assert any("[SHIFT_ROTATION_TRIGGER]" in r for r in reasons_a)

    # Case B: unset compaction keys default to 1 -> still RED at compaction #1
    minimal_thresholds = {
        "yellow_steps": 3500.0,
        "red_steps": 4500.0,
        "yellow_turns": 600.0,
        "red_turns": 800.0,
        "yellow_transcript_mb": 16.0,
        "red_transcript_mb": 24.0,
    }
    zone_b, reasons_b = shift_staleness_guard.evaluate_staleness(
        initial_num_steps=50,
        transcript_stats={
            "has_transcript": 1.0,
            "has_token_total": 1.0,
            "real_turns": 10.0,
            "approx_tokens": 20_000.0,
            "size_mb": 0.1,
            "compactions": 1.0,
        },
        thresholds=minimal_thresholds,
    )
    assert zone_b == "red"
    assert any("[SHIFT_ROTATION_TRIGGER]" in r for r in reasons_b)


def test_missing_or_unparseable_transcript_emits_unknown_diagnostic(tmp_path: Path) -> None:
    """Missing or corrupt transcript MUST emit unknown diagnostic, NEVER silent green."""
    missing = tmp_path / "does_not_exist.jsonl"
    stats_missing, _ = shift_staleness_guard._inspect_transcript(str(missing), time.time(), {})
    assert stats_missing["transcript_error"] == 1.0
    assert stats_missing["has_transcript"] == 0.0

    z_missing, r_missing = shift_staleness_guard.evaluate_staleness(
        initial_num_steps=20,
        transcript_stats=stats_missing,
        thresholds=_calibrated_thresholds(),
    )
    assert z_missing == "unknown", f"expected unknown, got {z_missing} ({r_missing})"
    assert r_missing

    corrupt = tmp_path / "corrupt.jsonl"
    corrupt.write_text("not-json-at-all\n{broken\n", encoding="utf-8")
    stats_corrupt, _ = shift_staleness_guard._inspect_transcript(str(corrupt), time.time(), {})
    assert stats_corrupt["transcript_error"] == 1.0
    assert stats_corrupt["has_transcript"] == 0.0

    z_corrupt, r_corrupt = shift_staleness_guard.evaluate_staleness(
        initial_num_steps=20,
        transcript_stats=stats_corrupt,
        thresholds=_calibrated_thresholds(),
    )
    assert z_corrupt == "unknown", f"expected unknown, got {z_corrupt} ({r_corrupt})"
    assert r_corrupt

    # End-to-end handle_pre_invocation MUST emit a diagnostic warning for missing transcript
    art = tmp_path / "art"
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "fractalpus.json").write_text(
        json.dumps({"shift_budgets": _calibrated_thresholds()}), encoding="utf-8"
    )
    resp = shift_staleness_guard.handle_pre_invocation(
        {
            "invocationNum": 0,
            "initialNumSteps": 20,
            "conversationId": "cid-ahc1-missing",
            "cwd": str(tmp_path),
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(missing),
        }
    )
    msg = resp["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "UNKNOWN" in msg
    assert "GREEN" not in msg.split("\n", 1)[0]


def test_responses_banner_parity_yellow_red_unknown() -> None:
    """_build_pre_invocation_pulse MUST reflect YELLOW, RED, and UNKNOWN accurately."""
    y = _build_pre_invocation_pulse("L0", zone="YELLOW", zone_reason="steps=500 >= 450")
    assert "YELLOW (steps=500 >= 450)" in y
    assert "GREEN" not in y
    assert "prepare /shift-handoff" in y

    r = _build_pre_invocation_pulse("L1", zone="RED", zone_reason="compactions=1 >= 1 [SHIFT_ROTATION_TRIGGER]")
    assert "RED (compactions=1 >= 1 [SHIFT_ROTATION_TRIGGER])" in r
    assert "GREEN" not in r
    assert "ROTATE IMMEDIATELY" in r

    for bad_zone in ("UNKNOWN", "unknown", "", None, "BOGUS"):
        u = _build_pre_invocation_pulse("L0", zone=bad_zone, zone_reason="transcript_unreadable_or_missing")
        assert "UNKNOWN" in u, f"zone={bad_zone!r} produced: {u}"
        assert "GREEN" not in u, f"zone={bad_zone!r} leaked GREEN: {u}"
        assert "transcript_unreadable_or_missing" in u
