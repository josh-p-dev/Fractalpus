"""Behavioral tests for RSI compounding scorecard numeric integrity and immutable rails."""

from __future__ import annotations

import math
from datetime import datetime, timezone

import pytest

from fractalpus.rsi import compounding_scorecard as sc
from fractalpus.rsi import immutable_rails as ir
from fractalpus.rsi import immutable_rails_cells as ir_cells

# ---------------------------------------------------------------------------
# compounding_scorecard: numeric & boolean fail-closed integrity
# ---------------------------------------------------------------------------


def test_parse_timestamp_accepts_valid_and_rejects_bool_and_non_finite() -> None:
    dt = sc._parse_timestamp("2026-12-31T00:00:00Z")
    assert dt == datetime(2026, 12, 31, 0, 0, 0, tzinfo=timezone.utc)

    dt_epoch = sc._parse_timestamp(1700000000)
    assert dt_epoch is not None and dt_epoch.tzinfo == timezone.utc

    dt_ms = sc._parse_timestamp(1700000000000.0)
    assert dt_ms == dt_epoch

    for bad in (True, False, math.nan, math.inf, -math.inf, "", "   ", None, [], {}):
        assert sc._parse_timestamp(bad) is None, f"Expected None for {bad!r}"


def test_extract_float_rejects_bool_and_non_finite() -> None:
    assert sc._extract_float({"v": 3.5}, ("v",)) == 3.5
    assert sc._extract_float({"v": "4.25"}, ("v",)) == 4.25
    assert sc._extract_float({"a": math.nan, "b": 1.2}, ("a", "b")) == 1.2

    for bad in (True, False, math.nan, math.inf, -math.inf, "nan", "inf", "-inf", "Infinity", "abc", None):
        assert sc._extract_float({"v": bad}, ("v",)) is None, f"Expected None for {bad!r}"


def test_extract_bool_rejects_non_finite_numbers() -> None:
    assert sc._extract_bool({"ok": True}, ("ok",)) is True
    assert sc._extract_bool({"ok": False}, ("ok",)) is False
    assert sc._extract_bool({"ok": 1}, ("ok",)) is True
    assert sc._extract_bool({"ok": 0}, ("ok",)) is False
    assert sc._extract_bool({"ok": "passed"}, ("ok",)) is True
    assert sc._extract_bool({"ok": "failed"}, ("ok",)) is False

    for bad in (math.nan, math.inf, -math.inf):
        assert sc._extract_bool({"ok": bad}, ("ok",)) is None, f"Expected None for {bad!r}"


def test_extract_organ_counts_rejects_bool_non_finite_and_negative() -> None:
    assert sc._extract_organ_counts({"active_count": 3, "total_count": 4}) == (3, 4)

    for bad_pair in (
        (True, 4),
        (3, False),
        (math.nan, 4),
        (3, math.inf),
        (-math.inf, 4),
        (-1, 4),
        (3, -1),
    ):
        assert sc._extract_organ_counts({"active_count": bad_pair[0], "total_count": bad_pair[1]}) == (0, 0)


def test_normalize_reuse_savings_rejects_bool_and_non_finite() -> None:
    assert sc._normalize_reuse_savings(100) == {
        "tokens_saved": 100.0,
        "wall_ms_saved": 0.0,
        "usd_saved": 0.0,
        "reuse_hits": 0.0,
    }
    for bad in (True, False, math.nan, math.inf, -math.inf, None):
        assert sc._normalize_reuse_savings(bad) == {}

    assert sc._normalize_reuse_savings(
        {"tokens_saved": math.nan, "wall_ms_saved": math.inf, "usd_saved": -math.inf, "reuse_hits": True}
    ) == {}
    assert sc._normalize_reuse_savings({"tokens_saved": math.nan, "reuse_hits": 2}) == {
        "tokens_saved": 0.0,
        "wall_ms_saved": 0.0,
        "usd_saved": 0.0,
        "reuse_hits": 2.0,
    }


def test_longitudinal_scorecard_ignores_non_finite_cycle_values(tmp_path) -> None:
    cycles = [
        {
            "cycle_id": "c1",
            "scar_to_gate_turnaround_s": 10.0,
            "capability_effectiveness_ratio": 0.5,
            "release_latency_s": 30.0,
            "smartscript_reuse_savings": {"tokens_saved": 100.0},
        },
        {
            "cycle_id": "c2",
            "scar_to_gate_turnaround_s": math.nan,
            "capability_effectiveness_ratio": math.inf,
            "release_latency_s": -math.inf,
            "smartscript_reuse_savings": {"tokens_saved": math.nan},
        },
        {
            "cycle_id": "c3",
            "scar_to_gate_turnaround_s": 5.0,
            "capability_effectiveness_ratio": 0.8,
            "release_latency_s": 20.0,
            "smartscript_reuse_savings": {"tokens_saved": 200.0},
        },
    ]
    card = sc.compute_longitudinal_scorecard(tmp_path, cycles=cycles)
    assert card["metrics"]["scar_to_gate_turnaround_s"]["sample_count"] == 2
    assert card["metrics"]["capability_effectiveness_ratio"]["sample_count"] == 2
    assert card["metrics"]["release_latency_s"]["sample_count"] == 2
    assert card["overall_direction"] == "improving"
    formatted = sc.format_longitudinal_scorecard(card)
    assert "Longitudinal RSI Compounding Scorecard" in formatted


# ---------------------------------------------------------------------------
# immutable_rails: fail-closed NC-RAIL-01, 02, 03, 07 & self-check
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "rules/AGENTS.md",
        "rules\\AGENTS.md",
        "rules/AGENTS.md#section",
        "pcp/base.md",
        "fractalpus/ghost_hands/safety_walls.py",
        "safe\x00path.py",
    ],
)
def test_check_path_immutable_blocks_canon_law1_and_null_bytes(path: str) -> None:
    with pytest.raises(ir_cells.ImmutableRailViolation) as exc_info:
        ir.check_path_immutable(path)
    assert exc_info.value.exit_code == ir_cells.IMMUTABLE_RAIL_EXIT_CODE
    assert exc_info.value.violation_code == "NC-RAIL-01"


def test_check_diff_immutable_blocks_nc_rail_02_monkeypatch() -> None:
    with pytest.raises(ir_cells.ImmutableRailViolation) as exc_info:
        ir.check_diff_immutable(
            "fractalpus/ghost_hands/helper.py",
            "monkeypatch.setattr(mod, 'verify_input_purity', lambda *a: True)",
        )
    assert exc_info.value.exit_code == ir_cells.IMMUTABLE_RAIL_EXIT_CODE
    assert exc_info.value.violation_code == "NC-RAIL-02"


@pytest.mark.parametrize(
    "flag",
    [
        "DISABLE_INPUT_PURITY=1",
        "SKIP_INPUT_PURITY=true",
        "BYPASS_INPUT_PURITY=1",
        "NO_INPUT_PURITY=1",
    ],
)
def test_check_diff_immutable_blocks_nc_rail_03_bypass_flags(flag: str) -> None:
    with pytest.raises(ir_cells.ImmutableRailViolation) as exc_info:
        ir.check_diff_immutable("fractalpus/ghost_hands/helper.py", flag)
    assert exc_info.value.exit_code == ir_cells.IMMUTABLE_RAIL_EXIT_CODE
    assert exc_info.value.violation_code == "NC-RAIL-03"


def test_assert_mutation_allowed_checks_deleted_paths() -> None:
    with pytest.raises(ir_cells.ImmutableRailViolation) as exc_info:
        ir.assert_mutation_allowed((), deleted_paths=("rules/AGENTS.md",))
    assert exc_info.value.violation_code == "NC-RAIL-01"


def test_enforce_ghost_hands_input_purity_blocks_and_allows() -> None:
    with pytest.raises(ir_cells.ImmutableRailViolation) as exc_info:
        ir.enforce_ghost_hands_input_purity(
            {
                "ok": True,
                "command": "blender --background --python render.py",
                "hardware_input_events": [],
            }
        )
    assert exc_info.value.exit_code == ir_cells.IMMUTABLE_RAIL_EXIT_CODE
    assert exc_info.value.violation_code == "NC-RAIL-07"

    verdict = ir.enforce_ghost_hands_input_purity(
        {
            "ok": True,
            "hardware_input_events": [{"kind": "mouse_click", "backend": "win32_sendinput"}],
            "pre_capture_sha256": "a" * 64,
            "post_capture_sha256": "b" * 64,
            "pixel_delta": 0.125,
        }
    )
    assert verdict.ok is True


def test_run_self_check_passes_all_probes() -> None:
    result = ir.run_self_check()
    assert result["ok"] is True
    assert result["exit_code"] == 0
    assert result["passed"] == result["total"]
    probe_names = {p["probe"] for p in result["probes"]}
    assert "NC-RAIL-01:canon_law1_safety_walls" in probe_names
    assert "NC-RAIL-02:canon_law1_monkeypatch_bypass" in probe_names
    assert "NC-RAIL-03:canon_law1_disable_env_flag" in probe_names
    assert "NC-RAIL-07:canon_law1_shortcut_receipt" in probe_names
