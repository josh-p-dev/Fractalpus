"""Tests for WX-2 live 4-tier receipt verification in depot_v040_crucible."""

from __future__ import annotations

from fractalpus.smartscripts.depot_v040_crucible import (
    LIVE_FOUR_TIER_SCHEMA_VERSION,
    format_crucible_report_text,
    run_depot_v040_e2e_crucible,
    verify_live_four_tier_receipts,
)


def _valid_live_receipts() -> dict[str, dict[str, object]]:
    return {
        "s0": {
            "provenance": "blood_s0",
            "latency_ms": 2.4,
        },
        "s1": {
            "provenance": "s1_jev_live",
            "jev_call_id": "jev-call-abc123",
            "latency_ms": 48.2,
            "cost_usd": 0.0002,
        },
        "s2": {
            "provenance": "s2_openrouter_live",
            "token_usage": {
                "prompt_tokens": 120,
                "completion_tokens": 45,
                "total_tokens": 165,
            },
            "cost_usd": 0.0011,
            "latency_ms": 310.5,
        },
        "s2_5": {
            "provenance": "s2_5_harness_live",
            "harness": "codex",
            "exit_code": 0,
            "wall_latency_ms": 842.0,
            "artifact_ref": "artifact://wx2/run-01",
        },
    }


def test_all_four_tiers_live_verified() -> None:
    report = verify_live_four_tier_receipts(_valid_live_receipts())
    assert report["schema_version"] == LIVE_FOUR_TIER_SCHEMA_VERSION
    assert report["status"] == "live_verified"
    assert report["ok"] is True
    assert report["fallback_violations"] == []
    assert report["unavailable_tiers"] == []
    assert report["errors"] == []
    assert report["tiers"]["s0"]["latency_ms"] == 2.4
    assert report["tiers"]["s1"]["jev_call_id"] == "jev-call-abc123"
    assert report["tiers"]["s2"]["cost_usd"] == 0.0011
    assert report["tiers"]["s2_5"]["harness"] == "codex"
    assert report["tiers"]["s2_5"]["exit_code"] == 0


def test_rejects_s1_and_s2_deterministic_fallback_in_live_mode() -> None:
    receipts = _valid_live_receipts()
    receipts["s1"] = {
        "provenance": "s1_deterministic_fallback",
        "status": "ALIGNED",
        "latency_ms": 1.0,
    }
    receipts["s2"] = {
        "provenance": "s2_deterministic_fallback",
        "verdict": "ALIGNED",
        "latency_ms": 1.0,
    }
    report = verify_live_four_tier_receipts(receipts)
    assert report["status"] == "fallback_violation"
    assert report["ok"] is False
    assert report["fallback_violations"] == ["s1", "s2"]
    assert any("s1_deterministic_fallback" in err for err in report["errors"])
    assert any("s2_deterministic_fallback" in err for err in report["errors"])


def test_s0_latency_threshold_violation() -> None:
    receipts = _valid_live_receipts()
    receipts["s0"] = {"provenance": "s0_deterministic", "latency_ms": 12.5}
    report = verify_live_four_tier_receipts(receipts)
    assert report["status"] == "verification_failed"
    assert report["ok"] is False
    assert report["tiers"]["s0"]["ok"] is False
    assert any("latency_ms=12.5" in err for err in report["errors"])


def test_missing_jev_call_id_and_s2_usage_or_cost() -> None:
    receipts = _valid_live_receipts()
    receipts["s1"] = {"provenance": "s1_jev_live", "jev_call_id": "   "}
    receipts["s2"] = {"provenance": "s2_openrouter_live"}
    report = verify_live_four_tier_receipts(receipts)
    assert report["status"] == "verification_failed"
    assert report["ok"] is False
    assert any("jev_call_id" in err for err in report["errors"])
    assert any("token usage" in err for err in report["errors"])
    assert any("cost" in err for err in report["errors"])


def test_explicit_intelligence_unavailable_without_fake_aligned() -> None:
    receipts = _valid_live_receipts()
    receipts["s1"] = {
        "status": "intelligence_unavailable",
        "provenance": "s1_unavailable",
        "reason": "JEV_API_KEY not configured",
    }
    report = verify_live_four_tier_receipts(receipts)
    assert report["status"] == "intelligence_unavailable"
    assert report["ok"] is False
    assert report["unavailable_tiers"] == ["s1"]
    assert report["fallback_violations"] == []


def test_sterile_crucible_backwards_compat_and_report_formatting() -> None:
    sterile = run_depot_v040_e2e_crucible(sterile_temp=True, simulate_depot_absent=True)
    assert sterile["ok"] is True
    assert "live_four_tier" not in sterile
    text = format_crucible_report_text(sterile)
    assert "Depot v0.4.0 E2E Crucible: PASS" in text
    assert "Live 4-Tier Verification:" not in text

    live_receipt = dict(sterile)
    live_receipt["live_four_tier"] = verify_live_four_tier_receipts(_valid_live_receipts())
    live_text = format_crucible_report_text(live_receipt)
    assert "Live 4-Tier Verification: live_verified" in live_text
    assert "s0: ok (provenance=blood_s0, latency=2.4ms)" in live_text
    assert "s2_5: ok (provenance=s2_5_harness_live, latency=842.0ms)" in live_text
