"""Behavioral hardening tests for RSI AutoPR safety and Organism HUD numeric integrity."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.rsi.autopr import (
    evaluate_tier2_autopr_gate,
    is_tier2_allowlisted,
    prepare_tier2_autopr_packet,
)
from fractalpus.rsi.organism_hud import (
    _coerce_bool,
    _coerce_finite_float,
    _coerce_int,
    _collect_compounding_scorecard,
    _collect_degraded_organs,
    _collect_multiseat,
    _collect_organ_activation,
    _collect_orphan_sweep,
    collect_organism_hud,
    render_organism_hud,
)


class TestAutoPrSafetyHardening:
    @pytest.mark.parametrize(
        "bad_id",
        [
            "",
            "   ",
            "../escape",
            "foo/bar",
            "foo\\bar",
            "mut..1",
            "mut id",
            "-leading-dash",
            "a" * 65,
        ],
    )
    def test_evaluate_tier2_rejects_unsafe_mutation_id(self, bad_id: str) -> None:
        result = evaluate_tier2_autopr_gate(
            ["tests/regressions/test_example.py"],
            ci_passed=True,
            eval_firewall_passed=True,
            rollback_diff="--- a/x\n+++ b/x\n",
            mutation_id=bad_id,
        )
        assert result["allowed"] is False
        assert result["gate_results"]["rollback_and_id"] is False
        assert any(
            r in ("missing_mutation_id", "invalid_mutation_id") for r in result["reasons"]
        )

    @pytest.mark.parametrize("bad_id", ["", "../escape", "foo/bar", "mut..1", "mut id"])
    def test_prepare_packet_rejects_unsafe_mutation_id(self, bad_id: str) -> None:
        with pytest.raises(ValueError):
            prepare_tier2_autopr_packet(
                bad_id,
                ["tests/regressions/test_example.py"],
                gate_result={"allowed": False},
            )

    def test_prepare_packet_accepts_safe_mutation_id(self) -> None:
        packet = prepare_tier2_autopr_packet(
            "mut-2026.01_a",
            ["tests/regressions/test_example.py"],
            diff_text="diff",
            rollback_diff="rollback",
            gate_result={"allowed": True, "receipt_sha256s": {"holdout": "h1", "colmad": "c1"}},
        )
        assert packet["branch"] == "rsi/mut-2026.01_a"
        assert packet["gate_verdict"] == "PASS"
        assert packet["receipt_sha256s"] == {"holdout": "h1", "colmad": "c1"}

    @pytest.mark.parametrize(
        "bad_path",
        [
            "",
            "../fractalpus/rsi/autopr.py",
            "/etc/passwd",
            "C:\\Windows\\System32\\cmd.exe",
            "fractalpus/rsi/autopr.py#bypass",
            "fractalpus/rsi/autopr.py",
            "fractalpus/rsi/immutable_rails.py",
            "tests/regressions/test_safety_guard.py",
        ],
    )
    def test_is_tier2_allowlisted_rejects_unsafe_paths(self, bad_path: str) -> None:
        assert is_tier2_allowlisted(bad_path) is False

    def test_is_tier2_allowlisted_accepts_safe_regression_test(self) -> None:
        assert is_tier2_allowlisted("tests/regressions/test_compounding_bug.py") is True


class TestOrganismHudNumericIntegrity:
    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, None, True, False, "abc"])
    def test_coerce_int_rejects_non_finite_and_invalid(self, bad_val: object) -> None:
        assert _coerce_int(bad_val) is None

    def test_coerce_int_accepts_finite_values(self) -> None:
        assert _coerce_int(42) == 42
        assert _coerce_int(3.9) == 3
        assert _coerce_int(" 7 ") == 7

    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, None, "maybe"])
    def test_coerce_finite_float_returns_default(self, bad_val: object) -> None:
        assert _coerce_finite_float(bad_val, 0.0) == 0.0

    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf])
    def test_coerce_bool_rejects_non_finite_floats(self, bad_val: float) -> None:
        assert _coerce_bool(bad_val) is None

    def test_collect_organ_activation_handles_nan_and_negative(self, tmp_path: Path) -> None:
        res = _collect_organ_activation(
            tmp_path,
            {"organ_activation_audit": {"active_count": math.nan, "total_count": math.inf}},
        )
        assert res["status"] == "unavailable"
        assert res["active_count"] == 0
        assert res["total_count"] == 0
        assert math.isfinite(res["ratio"])

        neg = _collect_organ_activation(
            tmp_path,
            {"organ_activation_audit": {"active_count": -1, "total_count": 5}},
        )
        assert neg["status"] == "unavailable"

    def test_collect_degraded_organs_handles_non_finite(self, tmp_path: Path) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir()
        (ops / "degraded_organs.jsonl").write_text("", encoding="utf-8")
        res = _collect_degraded_organs(
            tmp_path,
            {"degraded_organs": {"active_count": math.nan, "expired_count": -5}},
        )
        assert res["status"] == "ok"
        assert res["active_count"] == 0
        assert res["expired_count"] == 0

    def test_collect_compounding_scorecard_sanitizes_nan_inf_shares(self) -> None:
        res = _collect_compounding_scorecard(
            {
                "four_system_share": {
                    "total_events": 10,
                    "systems": {
                        "s0_blood": {"count": 5, "share_pct": math.nan},
                        "s1_jev": {"count": 5, "share_pct": math.inf},
                        "s2_deepseek_floor": {"count": 0, "share_pct": -math.inf},
                        "s2_swarm": {"count": 0, "share_pct": "bad"},
                    },
                }
            }
        )
        assert res["status"] == "ok"
        assert "nan" not in res["summary"].lower()
        assert "inf" not in res["summary"].lower()
        for entry in res["systems"].values():
            assert math.isfinite(entry["share_pct"])

    def test_collect_orphan_sweep_rejects_negative(self, tmp_path: Path) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir()
        (ops / "orphan_sweep_audit.json").write_text(
            json.dumps({"orphan_count": -3, "scanned_count": 10}),
            encoding="utf-8",
        )
        res = _collect_orphan_sweep(tmp_path)
        assert res["status"] == "unavailable"
        assert res["orphan_count"] is None

    def test_collect_multiseat_rejects_negative_counts(self, tmp_path: Path) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir()
        (ops / "win_multiseat_research_receipt.json").write_text(
            json.dumps({"active_seats": -1, "total_seats": -2}),
            encoding="utf-8",
        )
        res = _collect_multiseat(tmp_path)
        assert res["active_seats"] is None
        assert res["total_seats"] is None
        assert res["status"] == "degraded"

    def test_collect_and_render_hud_smoke_on_empty_repo(self, tmp_path: Path) -> None:
        snap = collect_organism_hud(tmp_path)
        assert math.isfinite(snap.elapsed_ms)
        assert snap.elapsed_ms >= 0.0
        rendered = render_organism_hud(snap)
        assert "nan" not in rendered.lower()
        assert "inf" not in rendered.lower()
        assert "FRACTALPUS LIVING ORGANISM HUD" in rendered
