"""Real behavioral edge tests for fail-closed validation in cognitive_profiler & cost_arbitrage."""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.cognitive_profiler import (
    BindingClassification,
    CognitiveProfiler,
    CognitiveTraceLedger,
    CognitiveTraceRecord,
    summarize_traces,
)
from fractalpus.cost_arbitrage import (
    JevResponseCache,
    S2BSwarmReservationLedger,
    cached_s1_jev_call,
    collect_cost_arbitrage,
    format_cost_summary,
)


def _make_record(**overrides: object) -> CognitiveTraceRecord:
    base: dict[str, object] = {
        "trace_signature_hash": "sig-001",
        "tier": "T1",
        "perception_input_hash": "pin-001",
        "perception_diff_bytes": 12,
        "read_set_keys": ("k1",),
        "binding_classification": BindingClassification(residual_llm_slots=0),
        "guard_result": "pass",
        "tokens_in": 100,
        "tokens_out": 50,
        "wall_clock_ms": 25.5,
        "outcome_verified": True,
    }
    base.update(overrides)
    return CognitiveTraceRecord(**base)  # type: ignore[arg-type]


class TestCognitiveProfilerFailClosed:
    """Fail-closed validation tests for fractalpus.cognitive_profiler."""

    def test_summarize_traces_happy_path(self) -> None:
        rec = _make_record()
        summary = summarize_traces([rec])
        assert summary["sig-001"].total_count == 1
        assert summary["sig-001"].pass_rate == 1.0

    def test_summarize_traces_rejects_non_record_entry(self) -> None:
        with pytest.raises(TypeError):
            summarize_traces(["not-a-record"])  # type: ignore[list-item]

    @pytest.mark.parametrize("bad_tokens", [-1])
    def test_summarize_traces_rejects_invalid_tokens(self, bad_tokens: object) -> None:
        bad = {
            "trace_signature_hash": "sig-bad",
            "guard_result": "pass",
            "tokens_in": bad_tokens,
        }
        with pytest.raises((TypeError, ValueError)):
            summarize_traces([bad])

    @pytest.mark.parametrize("bad_ms", [math.nan, math.inf, -math.inf, -0.5])
    def test_summarize_traces_rejects_non_finite_or_negative_duration(
        self, bad_ms: object
    ) -> None:
        bad = {
            "trace_signature_hash": "sig-bad",
            "guard_result": "pass",
            "wall_clock_ms": bad_ms,
        }
        with pytest.raises((TypeError, ValueError)):
            summarize_traces([bad])

    @pytest.mark.parametrize("bad_cost", [math.nan, math.inf, -math.inf, -0.01, True])
    def test_profiler_normalize_record_entry_rejects_bad_cost(
        self, bad_cost: object
    ) -> None:
        profiler = CognitiveProfiler()
        with pytest.raises((TypeError, ValueError)):
            profiler._normalize_record_entry({"cost_usd": bad_cost})

    @pytest.mark.parametrize("bad_rate", [math.nan, math.inf, -math.inf, True])
    def test_profiler_normalize_role_outcome_rejects_non_finite_rates(
        self, bad_rate: object
    ) -> None:
        profiler = CognitiveProfiler()
        with pytest.raises((TypeError, ValueError)):
            profiler._normalize_role_outcome({"pass_rate": bad_rate})

    def test_ledger_roundtrip_and_diagnostics(self, tmp_path: Path) -> None:
        ledger_path = tmp_path / "traces.jsonl"
        ledger = CognitiveTraceLedger(ledger_path)
        rec = _make_record()
        ledger.append(rec)
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write("{not valid json\n")
        result = ledger.read_records_with_diagnostics()
        assert len(result.records) == 1
        assert result.skipped_lines == 1
        assert len(result.errors) == 1


class TestCostArbitrageFailClosed:
    """Fail-closed validation tests for fractalpus.cost_arbitrage."""

    @pytest.mark.parametrize("bad_usd", [True, False, -0.01, math.nan, math.inf, -math.inf, "1.0"])
    def test_reserve_rejects_invalid_estimated_usd(
        self, tmp_path: Path, bad_usd: object
    ) -> None:
        ledger = S2BSwarmReservationLedger(tmp_path / "res.jsonl")
        with pytest.raises((TypeError, ValueError)):
            ledger.reserve("r1", estimated_usd=bad_usd)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_ttl", [True, False, -1.0, math.nan, math.inf, -math.inf, "60"])
    def test_reserve_rejects_invalid_ttl_seconds(
        self, tmp_path: Path, bad_ttl: object
    ) -> None:
        ledger = S2BSwarmReservationLedger(tmp_path / "res.jsonl")
        with pytest.raises((TypeError, ValueError)):
            ledger.reserve("r1", estimated_usd=0.05, ttl_seconds=bad_ttl)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_usd", [True, False, -0.01, math.nan, math.inf, -math.inf, "0.5"])
    def test_commit_rejects_invalid_actual_usd(
        self, tmp_path: Path, bad_usd: object
    ) -> None:
        ledger = S2BSwarmReservationLedger(tmp_path / "res.jsonl")
        with pytest.raises((TypeError, ValueError)):
            ledger.commit("r1", actual_usd=bad_usd)  # type: ignore[arg-type]

    def test_reserve_and_commit_happy_path(self, tmp_path: Path) -> None:
        now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)
        ledger = S2BSwarmReservationLedger(tmp_path / "res.jsonl")
        ledger.reserve("r1", estimated_usd=0.10, ttl_seconds=300.0, now=now)
        ledger.commit("r1", actual_usd=0.04, now=now)
        summary = ledger.reconcile(now=now)
        assert summary["total"] == 1
        assert summary["committed"] == 1
        assert summary["committed_usd"] == pytest.approx(0.04)

    @pytest.mark.parametrize("bad_cost", [True, False, -0.001, math.nan, math.inf, -math.inf, "0.1"])
    def test_cached_s1_jev_call_rejects_invalid_estimated_cost(
        self, tmp_path: Path, bad_cost: object
    ) -> None:
        cache = JevResponseCache()
        with pytest.raises((TypeError, ValueError)):
            cached_s1_jev_call(
                {"q": "hello"},
                lambda: {"ok": True},
                cache=cache,
                estimated_cost_usd=bad_cost,  # type: ignore[arg-type]
            )

    def test_format_cost_summary_sanitizes_non_finite_values(self) -> None:
        report = {
            "schema_version": "cost_arbitrage.v1",
            "since": "24h",
            "generated_at": "2026-12-31T12:00:00Z",
            "observed": True,
            "usd_saved": math.nan,
            "cache_hit_rate": math.inf,
            "jev_calls": 1,
            "s0_blood_zero_cost_calls": 0,
            "totals": {
                "total_events": 1,
                "realized_spend_usd": -5.0,
                "cache_savings_usd": math.nan,
                "usd_saved": math.inf,
                "cache_hit_rate": -1.0,
                "s0_events": 0,
                "s1_events": 1,
                "s2_events": 0,
                "s0_offload_ratio": math.nan,
                "s1_offload_ratio": math.inf,
                "s2_offload_ratio": -0.5,
            },
            "sources": {
                "smartscripts": {"observed": False, "events": 0, "spend_usd": 0.0, "cache_savings_usd": 0.0, "files_scanned": []},
                "jev_s1": {"observed": True, "events": 1, "spend_usd": math.nan, "cache_savings_usd": math.inf, "files_scanned": ["a"]},
                "openrouter_s2": {"observed": False, "events": 0, "spend_usd": 0.0, "cache_savings_usd": 0.0, "files_scanned": []},
                "blood_s0": {"observed": False, "events": 0, "spend_usd": 0.0, "cache_savings_usd": 0.0, "files_scanned": []},
            },
        }
        rendered = format_cost_summary(report)
        assert "nan" not in rendered.lower()
        assert "inf" not in rendered.lower()
        assert "spend=$0.000000" in rendered

    def test_collect_cost_arbitrage_empty_repo_not_observed(self, tmp_path: Path) -> None:
        report = collect_cost_arbitrage(tmp_path, since="24h")
        assert report["observed"] is False
        assert report["totals"]["total_events"] == 0
        assert report["totals"]["realized_spend_usd"] == 0.0

    def test_collect_cost_arbitrage_skips_corrupt_jsonl_lines(self, tmp_path: Path) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir()
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        (ops / "jev_receipts.jsonl").write_text(
            "corrupt line\n"
            + json.dumps({"ts_utc": now_iso, "cost_usd_est": math.nan if False else 0.002})
            + "\n",
            encoding="utf-8",
        )
        report = collect_cost_arbitrage(tmp_path, since="all")
        assert report["observed"] is True
        assert report["sources"]["jev_s1"]["events"] == 1
        assert report["sources"]["jev_s1"]["spend_usd"] == pytest.approx(0.002)
