"""Behavioral tests for WS-3 (#7295): RSI Compounding Scorecard, Organism HUD & Zero-Bounce Proof Receipts."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.rsi.compounding_scorecard import (
    clear_jsonl_tail_cache,
    compute_compounding_scorecard,
    format_compounding_scorecard,
)
from fractalpus.rsi.organism_hud import collect_organism_hud, render_organism_hud
from fractalpus.rsi.proof_receipt import (
    build_zero_bounce_proof_receipt,
    compute_proof_receipt_sha256,
    validate_proof_receipt,
    verify_proof_receipt_digest,
)

_FIXED_NOW = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


class TestCompoundingScorecardZeroBounceROI:
    def setup_method(self) -> None:
        clear_jsonl_tail_cache()

    def test_empty_history_reports_truthful_zeros_without_fabrication(self, tmp_path: Path) -> None:
        sc = compute_compounding_scorecard(tmp_path, now_utc=_FIXED_NOW)
        zb = sc["zero_bounce_roi"]
        assert zb["present"] is False
        assert zb["sample_count"] == 0
        assert zb["total_runs"] == 0
        assert zb["local_catches"] == 0
        assert zb["ci_bounces_avoided"] == 0
        assert zb["current_bounce_rate"] is None
        assert zb["baseline_bounce_rate"] is None
        assert zb["compounding_delta"] is None
        tg = zb["three_gear_smartscripts"]
        assert "3-Gear" in tg["engine_model"]
        assert "S1 Jev" in tg["engine_model"]
        assert "S2 DeepSeek" in tg["engine_model"]
        assert "$0" not in tg["engine_model"]
        assert tg["s0_blood_runs"] == 0
        assert tg["s1_jev_runs"] == 0
        assert tg["s2_deepseek_runs"] == 0

    def test_single_and_compounding_histories_and_formatting(self, tmp_path: Path) -> None:
        _write_jsonl(
            tmp_path / ".ops" / "zero_bounce_receipts.jsonl",
            [
                {
                    "run_id": "r1",
                    "local_catches": 2,
                    "ci_bounce_avoided": True,
                    "ci_bounced": False,
                    "baseline_bounce_rate": 0.5,
                    "three_gear_execution": {"s0_blood": True, "s1_jev": True, "s2_deepseek": False},
                },
                {
                    "run_id": "r2",
                    "local_catches": 1,
                    "ci_bounces_avoided": 1,
                    "ci_bounced": False,
                    "baseline_bounce_rate": 0.5,
                    "three_gear_execution": {"s0_blood": True, "s1_jev": True, "s2_deepseek": True},
                },
                {
                    "run_id": "r3",
                    "local_catches": 0,
                    "ci_bounced": True,
                    "baseline_bounce_rate": 0.5,
                    "three_gear_execution": {"s0_blood": True, "s1_jev": False, "s2_deepseek": False},
                },
                {
                    "run_id": "r4",
                    "local_catches": 3,
                    "ci_bounce_avoided": True,
                    "ci_bounced": False,
                    "baseline_bounce_rate": 0.5,
                    "three_gear_execution": {"s0_blood": True, "s1_jev": True, "s2_deepseek": True},
                },
            ],
        )
        sc = compute_compounding_scorecard(tmp_path, now_utc=_FIXED_NOW)
        zb = sc["zero_bounce_roi"]
        assert zb["present"] is True
        assert zb["total_runs"] == 4
        assert zb["local_catches"] == 6
        assert zb["ci_bounces_avoided"] == 3
        assert zb["ci_bounces"] == 1
        assert zb["current_bounce_rate"] == 0.25
        assert zb["baseline_bounce_rate"] == 0.5
        assert zb["compounding_delta"] == 0.25
        tg = zb["three_gear_smartscripts"]
        assert tg["s0_blood_runs"] == 4
        assert tg["s1_jev_runs"] == 3
        assert tg["s2_deepseek_runs"] == 2

        rendered = format_compounding_scorecard(sc)
        assert "Zero-Bounce ROI: n=4" in rendered
        assert "local_catches=6" in rendered
        assert "avoided=3" in rendered
        assert "3-Gear(S0=4, S1_Jev=3, S2_DeepSeek=2)" in rendered
        assert "$0" not in rendered


class TestOrganismHudHonesty:
    def setup_method(self) -> None:
        clear_jsonl_tail_cache()

    def test_unavailable_when_no_receipts(self, tmp_path: Path) -> None:
        snap = collect_organism_hud(tmp_path, now_utc=_FIXED_NOW)
        sc_sec = snap.compounding_scorecard
        assert sc_sec["status"] == "unavailable"
        assert sc_sec["verification_rung"] == "unavailable"
        assert sc_sec["zero_bounce_roi"]["sample_count"] == 0
        rendered = render_organism_hud(snap)
        assert "[UNAVAIL]" in rendered
        assert len(rendered.splitlines()) <= 20

    def test_honesty_ladder_never_conflates_unit_with_live_verified(self, tmp_path: Path) -> None:
        _write_jsonl(
            tmp_path / ".ops" / "zero_bounce_receipts.jsonl",
            [
                {
                    "run_id": "zb-1",
                    "local_catches": 2,
                    "ci_bounce_avoided": True,
                    "three_gear_execution": {"s0_blood": True, "s1_jev": True, "s2_deepseek": True},
                }
            ],
        )
        snap = collect_organism_hud(tmp_path, now_utc=_FIXED_NOW)
        sc_sec = snap.compounding_scorecard
        assert sc_sec["status"] == "ok"
        assert sc_sec["verification_rung"] == "unit_verified"
        assert sc_sec["verification_rung"] != "live_verified"
        assert sc_sec["zero_bounce_roi"]["local_catches"] == 2
        assert sc_sec["zero_bounce_roi"]["ci_bounces_avoided"] == 1
        assert "3G(S0=1,S1=1,S2=1)" in sc_sec["summary"]
        rendered = render_organism_hud(snap)
        assert len(rendered.splitlines()) <= 20


class TestZeroBounceProofReceipt:
    def test_build_and_validate_valid_receipt(self) -> None:
        receipt = build_zero_bounce_proof_receipt(
            run_id="ws3-test-1",
            scope="fractalpus/rsi",
            exit_code=0,
            local_catches=3,
            ci_bounces_avoided=1,
            verification_rung="unit_verified",
            three_gear_execution={"s0_blood": True, "s1_jev": True, "s2_deepseek": True},
            evaluated_at_utc="2026-12-31T12:00:00+00:00",
        )
        assert receipt["schema_version"] == "zero_bounce_proof_receipt.v1"
        assert receipt["passed"] is True
        assert receipt["verification_rung"] == "unit_verified"
        assert verify_proof_receipt_digest(receipt) is True
        result = validate_proof_receipt(receipt)
        assert result == {"valid": True, "errors": []}

    def test_tampered_digest_rejected(self) -> None:
        receipt = build_zero_bounce_proof_receipt(
            run_id="ws3-test-2",
            scope="fractalpus/rsi",
            exit_code=0,
            local_catches=1,
            ci_bounces_avoided=1,
            evaluated_at_utc="2026-12-31T12:00:00+00:00",
        )
        tampered = dict(receipt)
        tampered["local_catches"] = 999
        assert verify_proof_receipt_digest(tampered) is False
        result = validate_proof_receipt(tampered)
        assert result["valid"] is False
        assert "digest_verification_failed" in result["errors"]

    def test_forged_fields_and_invalid_rung_rejected(self) -> None:
        with pytest.raises(ValueError, match="verification_rung"):
            build_zero_bounce_proof_receipt(
                run_id="ws3-bad",
                scope="fractalpus/rsi",
                exit_code=0,
                verification_rung="self_certified_live",
            )
        bad = {
            "schema_version": "zero_bounce_proof_receipt.v1",
            "run_id": "ws3-bad",
            "scope": "fractalpus/rsi",
            "exit_code": 1,
            "passed": True,
            "local_catches": -1,
            "ci_bounces_avoided": 0,
            "verification_rung": "bogus",
            "three_gear_execution": {"s0_blood": "yes", "s1_jev": True, "s2_deepseek": False},
            "evaluated_at_utc": "2026-12-31T12:00:00+00:00",
        }
        bad["receipt_sha256"] = compute_proof_receipt_sha256(bad)
        result = validate_proof_receipt(bad)
        assert result["valid"] is False
        assert "passed_exit_code_mismatch" in result["errors"]
        assert "invalid_local_catches" in result["errors"]
        assert "invalid_verification_rung" in result["errors"]
        assert "invalid_three_gear_s0_blood" in result["errors"]
