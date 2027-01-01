"""Behavioral edge tests for RSI compounding_scorecard and wave_scorecard (TN-1 #6645)."""

from __future__ import annotations

import json
import math
from pathlib import Path

from fractalpus.rsi import compounding_scorecard as cs
from fractalpus.rsi import wave_scorecard as ws

# ---------------------------------------------------------------------------
# compounding_scorecard.py
# ---------------------------------------------------------------------------


class TestCompoundingScorecardEdges:
    def test_parse_timestamp_rejects_invalid_and_negative(self) -> None:
        assert cs._parse_timestamp(None) is None
        assert cs._parse_timestamp(True) is None
        assert cs._parse_timestamp(False) is None
        assert cs._parse_timestamp(float("nan")) is None
        assert cs._parse_timestamp(float("inf")) is None
        assert cs._parse_timestamp(float("-inf")) is None
        assert cs._parse_timestamp(-1.0) is None
        assert cs._parse_timestamp(-1000) is None
        assert cs._parse_timestamp(1e30) is None
        assert cs._parse_timestamp("") is None
        assert cs._parse_timestamp("not-a-timestamp") is None
        assert cs._parse_timestamp([1, 2, 3]) is None
        assert cs._parse_timestamp(1_700_000_000) is not None
        assert cs._parse_timestamp("2026-01-01T00:00:00Z") is not None

    def test_extract_float_rejects_bool_strings_non_finite_and_wrong_types(self) -> None:
        entry = {
            "bool_t": True,
            "bool_f": False,
            "nan": float("nan"),
            "inf": float("inf"),
            "ninf": float("-inf"),
            "str_nan": "nan",
            "str_inf": "inf",
            "str_num": "12.5",
            "str_bad": "abc",
            "none": None,
            "list": [1.0],
            "dict": {"a": 1},
            "valid": 3.5,
        }
        for bad_key in ("bool_t", "bool_f", "nan", "inf", "ninf", "str_nan", "str_inf", "str_bad", "none", "list", "dict"):
            assert cs._extract_float(entry, (bad_key,)) is None
        assert cs._extract_float(entry, ("str_num",)) == 12.5
        assert cs._extract_float(entry, ("valid",)) == 3.5

    def test_read_jsonl_tail_rejects_invalid_tail_bytes_and_dir_path(self, tmp_path: Path) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir()
        assert cs._read_jsonl_tail(ops, tail_bytes=1024) == []

        ledger = ops / "sample.jsonl"
        ledger.write_text('{"a": 1}\nnot-json\n[1, 2, 3]\n"str"\n{"a": 2}\n', encoding="utf-8")
        assert cs._read_jsonl_tail(ledger, tail_bytes=-1) == []
        assert cs._read_jsonl_tail(ledger, tail_bytes=True) == []  # type: ignore[arg-type]
        assert cs._read_jsonl_tail(ledger, tail_bytes=False) == []  # type: ignore[arg-type]
        rows = cs._read_jsonl_tail(ledger, tail_bytes=1024)
        assert rows == [{"a": 1}, {"a": 2}]

    def test_normalize_reuse_savings_filters_bad_values(self) -> None:
        assert cs._normalize_reuse_savings(None) == {}
        assert cs._normalize_reuse_savings(True) == {}
        assert cs._normalize_reuse_savings(float("nan")) == {}
        assert cs._normalize_reuse_savings(float("inf")) == {}
        assert cs._normalize_reuse_savings(-5.0) == {}
        assert cs._normalize_reuse_savings("100") == {}
        norm = cs._normalize_reuse_savings(
            {
                "tokens_saved": "50",
                "wall_ms_saved": float("nan"),
                "usd_saved": True,
                "reuse_hits": -2.0,
            }
        )
        assert norm == {}
        valid = cs._normalize_reuse_savings({"tokens_saved": 120.0, "usd_saved": 0.5})
        assert valid["tokens_saved"] == 120.0
        assert valid["usd_saved"] == 0.5
        assert valid["wall_ms_saved"] == 0.0
        assert valid["reuse_hits"] == 0.0

    def test_cycle_metrics_snapshot_rejects_negative_and_out_of_range(self) -> None:
        snap = cs.CycleMetricsSnapshot.from_mapping(
            {
                "cycle_id": "c1",
                "scar_to_gate_turnaround_s": -10.0,
                "capability_effectiveness_ratio": 1.5,
                "release_latency_s": float("inf"),
                "smartscript_reuse_savings": {"tokens_saved": -1.0, "reuse_hits": float("nan")},
            }
        )
        assert snap.scar_to_gate_turnaround_s is None
        assert snap.capability_effectiveness_ratio is None
        assert snap.release_latency_s is None
        assert snap.smartscript_reuse_savings == {}

    def test_watchdog_and_longitudinal_handle_non_sequence_and_non_dict_entries(self, tmp_path: Path) -> None:
        for bad_cycles in ("not-a-seq", b"bytes", 123, {"a": 1}):
            w = cs.evaluate_regression_watchdog(bad_cycles)  # type: ignore[arg-type]
            assert w["status"] == "insufficient_data"
            assert w["alert_count"] == 0

            card = cs.compute_longitudinal_scorecard(tmp_path, cycles=bad_cycles)  # type: ignore[arg-type]
            assert card["cycle_count"] == 0
            assert card["overall_direction"] == "insufficient_data"

        mixed = [
            "bad-item",
            42,
            None,
            {"cycle_id": "c1", "release_latency_s": 10.0},
            {"cycle_id": "c2", "release_latency_s": 20.0},
            {"cycle_id": "c3", "release_latency_s": 30.0},
        ]
        w_mixed = cs.evaluate_regression_watchdog(
            mixed,  # type: ignore[arg-type]
            min_consecutive_cycles=True,  # type: ignore[arg-type]
            relative_epsilon=float("nan"),
            absolute_epsilon=-1.0,
        )
        assert w_mixed["status"] == "regression_detected"
        assert w_mixed["min_consecutive_cycles"] == 1
        assert w_mixed["alert_count"] == 1

    def test_compute_compounding_scorecard_with_corrupt_ops_files(self, tmp_path: Path) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir()
        (ops / "routing_ledger.jsonl").write_text("{corrupt\n[1,2]\n", encoding="utf-8")
        (ops / "capability_ledger.jsonl").write_text('{"system":"s0","latency_ms":"bad"}\n', encoding="utf-8")
        (ops / "organ_activation_audit.json").write_text("[1, 2, 3]", encoding="utf-8")
        (ops / "degraded_organs.jsonl").write_text("not-json\n", encoding="utf-8")
        card = cs.compute_compounding_scorecard(tmp_path)
        serialized = json.dumps(card, allow_nan=False)
        assert '"schema_version"' in serialized
        assert card["degraded_organs"]["zero_rot"] is True


# ---------------------------------------------------------------------------
# wave_scorecard.py
# ---------------------------------------------------------------------------


class TestWaveScorecardEdges:
    def test_as_int_and_as_float_reject_bool_non_numeric_and_non_finite(self) -> None:
        for bad in (True, False, None, "abc", "nan", "inf", "-inf", "", [1], {"a": 1}, float("nan"), float("inf"), float("-inf")):
            assert ws._as_int(bad) is None
            assert ws._as_float(bad) is None
        assert ws._as_int("5") == 5
        assert ws._as_float("3.14") == 3.14
        assert ws._as_int(4.5) is None
        assert ws._as_int(4.0) == 4
        assert ws._as_int(7) == 7
        assert ws._as_float(2.5) == 2.5
        assert ws._as_float(3) == 3.0

    def test_pr_merge_kpi_rejects_non_sequence_non_mapping_and_negative_durations(self) -> None:
        empty = ws._compute_pr_merge_kpi("not-a-list")  # type: ignore[arg-type]
        assert empty["merged_pr_count"] == 0
        assert empty["median_pr_open_to_merge_min"] is None

        res = ws._compute_pr_merge_kpi(
            [
                "bad",
                None,
                {"createdAt": "2026-01-02T00:00:00Z", "mergedAt": "2026-01-01T00:00:00Z"},
                {"createdAt": "2026-01-01T00:00:00Z", "mergedAt": "2026-01-01T00:30:00Z"},
            ]  # type: ignore[arg-type]
        )
        assert res["merged_pr_count"] == 1
        assert res["median_pr_open_to_merge_min"] == 30.0

    def test_pass1_astra_kpi_excludes_non_mapping_and_pass2_and_dry_run(self) -> None:
        res = ws._compute_pass1_astra_kpi(
            [
                "bad",
                {"pr_number": 1, "pass_index": 2, "verdict": "PASS", "sha": "a", "initial_pr_sha": "a"},
                {"pr_number": 2, "pass_index": 1, "verdict": "PASS", "sha": "a", "initial_pr_sha": "a", "dry_run": True},
                {"pr_number": 3, "pass_index": 1, "verdict": "PASS", "sha": "a", "initial_pr_sha": "a"},
            ]  # type: ignore[arg-type]
        )
        assert res["pass1_astra_total"] == 1
        assert res["pass1_astra_passed"] == 1
        assert res["pass1_astra_pass_rate"] == 1.0

    def test_host_upgrade_lag_kpi_rejects_nan_inf_negative_and_unverified(self) -> None:
        res = ws._compute_host_upgrade_lag_kpi(
            [
                "bad",
                {"canary_5of5_ok": True, "lag_min": float("nan")},
                {"canary_5of5_ok": True, "lag_min": float("inf")},
                {"canary_5of5_ok": True, "lag_min": -5.0},
                {"canary_5of5_ok": False, "lag_min": 2.0},
                {"canary_5of5_ok": True, "lag_min": "4.0"},
                {"canary_5of5_ok": True, "lag_min": True},
                {"canary_5of5_ok": True, "lag_min": 8.0},
            ]  # type: ignore[arg-type]
        )
        assert res["verified_host_upgrades_count"] == 2
        assert res["host_self_upgrade_lag_min"] == 6.0

    def test_zero_dollar_smartscript_kpi_handles_non_sequence_inputs(self) -> None:
        res = ws._compute_zero_dollar_smartscript_kpi("bad", {"not": "seq"})  # type: ignore[arg-type]
        assert res["total_mechanical_ops_count"] == 0
        assert res["three_gear_smartscript_share"] is None

    def test_compute_wave_scorecard_is_json_safe_and_handles_zero_e_value(self, tmp_path: Path) -> None:
        ops = tmp_path / ".ops"
        eval_dir = ops / "eval"
        eval_dir.mkdir(parents=True)
        (eval_dir / "e_value_receipts.jsonl").write_text(
            '{"wave_id":"w1","e_value":0.0}\n',
            encoding="utf-8",
        )
        sc = ws.compute_wave_scorecard(
            tmp_path,
            wave_id="w1",
            ops_dir=ops,
            astra_receipts=[],
            merged_prs=[],
            ledger_events=[],
            host_upgrade_receipts=[],
            reap_events=[],
            smartscript_receipts=[],
            mechanical_ops_receipts=[],
        )
        assert sc["generational_e_value"] == 0.0
        payload = json.dumps(sc, allow_nan=False)
        assert '"wave_id": "w1"' in payload
        assert not any(
            isinstance(v, float) and not math.isfinite(v) for v in sc.values()
        )

    def test_format_scorecard_banner_rejects_bad_max_chars(self) -> None:
        sc = {"wave_id": "w1"}
        assert ws.format_scorecard_banner(sc, max_chars=0) == ""
        assert ws.format_scorecard_banner(sc, max_chars=-5) == ""
        assert ws.format_scorecard_banner(sc, max_chars=True) == ""  # type: ignore[arg-type]
        assert ws.format_scorecard_banner(sc, max_chars=3.5) == ""  # type: ignore[arg-type]
        banner = ws.format_scorecard_banner(sc, max_chars=120)
        assert banner.startswith("[RSI-SCORECARD w1]")
        assert len(banner) <= 120
