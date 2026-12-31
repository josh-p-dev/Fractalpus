"""Complementary fail-closed edge tests for release_train canary_scorer and monotonic_ratchet_gate."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.release_train.canary_scorer import (
    VERDICT_HEALTHY,
    VERDICT_ROLLBACK_ADVISED,
    collect_post_cut_canary_signals,
    score_release_canary,
)
from fractalpus.release_train.monotonic_ratchet_gate import run_monotonic_ratchet_gate


def _healthy_signals() -> dict[str, object]:
    return {
        "cli_discovery_errors": 0,
        "native_self_test": {"ok": True, "failed_checks": []},
        "wire_mesh_breaker": {"state": "closed"},
        "hook_protojson_latency_ms": 25.0,
        "wheel_sha_parity": True,
    }


class TestCanaryScorerNonListAndCoercionEdges:
    @pytest.mark.parametrize("bad_errors", ["boom", 123, {"msg": "err"}, True])
    def test_cli_discovery_errors_dict_fails_closed_on_non_list_errors(
        self, bad_errors: object
    ) -> None:
        signals = _healthy_signals()
        signals["cli_discovery_errors"] = {"errors": bad_errors}
        result = score_release_canary(signals, release_tag="v2.0.0")
        norm = result.signals["cli_discovery_errors"]
        assert norm["present"] is True
        assert norm.get("invalid") is True
        assert norm["count"] >= 1
        assert norm["errors"]
        assert result.score < 100.0
        assert result.verdict != VERDICT_HEALTHY

    def test_cli_discovery_errors_dict_allows_none_errors(self) -> None:
        signals = _healthy_signals()
        signals["cli_discovery_errors"] = {"errors": None, "count": 0}
        result = score_release_canary(signals, release_tag="v2.0.1")
        assert result.signals["cli_discovery_errors"]["count"] == 0
        assert result.verdict == VERDICT_HEALTHY

    @pytest.mark.parametrize("key", ["failed_checks", "failures"])
    @pytest.mark.parametrize("bad_value", ["err", 1, {"a": 1}, False])
    def test_native_self_test_fails_closed_on_non_list_failed_checks(
        self, key: str, bad_value: object
    ) -> None:
        signals = _healthy_signals()
        signals["native_self_test"] = {"ok": True, key: bad_value}
        result = score_release_canary(signals, release_tag="v2.0.2")
        norm = result.signals["native_self_test"]
        assert norm["present"] is True
        assert norm["ok"] is False
        assert any(f"invalid_{key}" in entry for entry in norm["failed_checks"])
        assert result.verdict == VERDICT_ROLLBACK_ADVISED

    @pytest.mark.parametrize("bad_bool", ["false", "0", 0, 1, "yes", None])
    def test_collect_post_cut_canary_signals_does_not_coerce_checksum_or_sums_ok(
        self, bad_bool: object
    ) -> None:
        collected_rec = collect_post_cut_canary_signals(
            receipt={"checksum_verified": bad_bool},
        )
        assert collected_rec["wheel_sha_parity"] is bad_bool
        if bad_bool is not None:
            scored = score_release_canary(collected_rec, release_tag="v2.0.3")
            assert scored.signals["wheel_sha_parity"]["match"] is False
            assert scored.verdict == VERDICT_ROLLBACK_ADVISED

        collected_sums = collect_post_cut_canary_signals(
            sums_sync={"ok": bad_bool},
        )
        assert collected_sums["wheel_sha_parity"] is bad_bool
        if bad_bool is not None:
            scored_sums = score_release_canary(collected_sums, release_tag="v2.0.3")
            assert scored_sums.signals["wheel_sha_parity"]["match"] is False
            assert scored_sums.verdict == VERDICT_ROLLBACK_ADVISED

    @pytest.mark.parametrize("bad_bool", ["false", "0", 0, 1, "yes", None])
    def test_collect_post_cut_canary_signals_does_not_coerce_canary_ok(
        self, bad_bool: object
    ) -> None:
        collected_canary = collect_post_cut_canary_signals(
            live_contract_canary={"ok": bad_bool},
        )
        assert collected_canary["native_self_test"]["ok"] is bad_bool
        scored_canary = score_release_canary(collected_canary, release_tag="v2.0.4")
        assert scored_canary.signals["native_self_test"]["ok"] is False
        assert scored_canary.verdict == VERDICT_ROLLBACK_ADVISED

        collected_rec = collect_post_cut_canary_signals(
            receipt={"canary_ok": bad_bool},
        )
        assert collected_rec["native_self_test"]["ok"] is bad_bool
        scored_rec = score_release_canary(collected_rec, release_tag="v2.0.4")
        assert scored_rec.signals["native_self_test"]["ok"] is False
        assert scored_rec.verdict == VERDICT_ROLLBACK_ADVISED


class TestMonotonicRatchetCrucibleAndActivationEdges:
    @pytest.mark.parametrize("field", ["passed", "ok"])
    @pytest.mark.parametrize("bad_val", ["false", "true", 0, 1, "maybe", None])
    def test_crucible_receipt_non_bool_passed_or_ok_fails_closed(
        self, tmp_path: Path, field: str, bad_val: object
    ) -> None:
        result = run_monotonic_ratchet_gate(
            tmp_path,
            crucible_receipt={field: bad_val},
        )
        assert result.ok is False
        assert result.passed is False
        assert "crucible_receipt_invalid" in result.failures
        assert result.checks["crucible"]["ok"] is False

    @pytest.mark.parametrize("bad_threshold", [True, False, 0, -1, 1.5, math.nan, math.inf, "3"])
    def test_invalid_degraded_threshold_fails_closed(
        self, tmp_path: Path, bad_threshold: object
    ) -> None:
        result = run_monotonic_ratchet_gate(
            tmp_path,
            degraded_threshold=bad_threshold,  # type: ignore[arg-type]
        )
        assert result.ok is False
        assert "invalid_degraded_threshold" in result.failures

    @pytest.mark.parametrize("bad_live", [True, False, -1, 1.5, math.nan, math.inf, "5", None])
    def test_organ_activation_invalid_active_live_fails_closed(
        self, tmp_path: Path, bad_live: object
    ) -> None:
        result = run_monotonic_ratchet_gate(
            tmp_path,
            organ_activation_current={"active_live": bad_live},
            organ_activation_baseline={"active_live": 5},
        )
        assert result.ok is False
        assert "organ_activation_current_invalid" in result.failures
        assert result.checks["organ_activation"]["ok"] is False

    def test_organ_activation_drop_and_missing_file_fail_closed(self, tmp_path: Path) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir(parents=True)
        curr_path = ops / "curr.json"
        base_path = ops / "base.json"
        curr_path.write_text(json.dumps({"active_live": 4}), encoding="utf-8")
        base_path.write_text(json.dumps({"active_live": 5}), encoding="utf-8")

        drop_result = run_monotonic_ratchet_gate(
            tmp_path,
            organ_activation_current=curr_path,
            organ_activation_baseline=base_path,
        )
        assert drop_result.ok is False
        assert "organ_activation_active_live_drop" in drop_result.failures

        missing_result = run_monotonic_ratchet_gate(
            tmp_path,
            organ_activation_current=ops / "missing.json",
            organ_activation_baseline=base_path,
        )
        assert missing_result.ok is False
        assert "organ_activation_current_invalid" in missing_result.failures
