"""Behavioral hardening tests for RSI scar compiler and telemetry miner."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.rsi.scar_compiler import (
    CompiledScarRule,
    _require_nonneg_int,
    _require_unit_float,
)
from fractalpus.rsi.telemetry_miner import (
    FrictionBottleneck,
    MASTTag,
    SanitizedTraceRecord,
    TelemetryMiner,
    TraceBundle,
)


def _valid_rule_dict(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "rule_id": "scar-001",
        "language": "python",
        "kind": "ast_predicate",
        "pattern_or_ast_predicate": "ast:bare_except",
        "severity": "P1",
        "counterexample": "try:\n    x()\nexcept:\n    pass",
        "source_pr": "#42",
        "reason": "Avoid bare except",
        "expires_after_waves": 5,
        "wave_id": "rev57",
        "affected_globs": ["fractalpus/rsi/*.py"],
        "title": "No bare except",
        "created_wave_index": 57,
        "created_at_utc": "2026-01-01T00:00:00Z",
    }
    base.update(overrides)
    return base


def _valid_trace_record(**overrides: object) -> SanitizedTraceRecord:
    base: dict[str, object] = {
        "trace_id": "trace-001",
        "wave": "wave-1",
        "level": "L3",
        "role": "builder",
        "model_tier": "gemini-helium-low",
        "steps": 12,
        "ops_steps": 2,
        "strategy_steps": 10,
        "compactions": 0,
        "ci_passed": 1,
        "ci_failed": 0,
        "duration_s": 42.5,
        "status": "completed",
        "pr_merged": True,
        "mast_tags": (MASTTag.NONE,),
        "stall_seconds": 0.0,
        "retry_count": 0,
        "gear": "default",
        "budget_utilization": 0.25,
    }
    base.update(overrides)
    return SanitizedTraceRecord(**base)  # type: ignore[arg-type]


class TestScarCompilerValidation:
    def test_require_nonneg_int_accepts_valid_values(self) -> None:
        assert _require_nonneg_int(0, "n") == 0
        assert _require_nonneg_int(7, "n") == 7
        assert _require_nonneg_int(3.0, "n") == 3

    @pytest.mark.parametrize(
        "bad",
        [True, False, -1, 1.5, float("nan"), float("inf"), float("-inf"), "3", None],
    )
    def test_require_nonneg_int_rejects_invalid_values(self, bad: object) -> None:
        with pytest.raises(ValueError):
            _require_nonneg_int(bad, "n")

    def test_require_unit_float_accepts_bounds(self) -> None:
        assert _require_unit_float(0, "u") == 0.0
        assert _require_unit_float(0.5, "u") == 0.5
        assert _require_unit_float(1.0, "u") == 1.0

    @pytest.mark.parametrize(
        "bad",
        [True, False, -0.01, 1.01, float("nan"), float("inf"), float("-inf"), "0.5", None],
    )
    def test_require_unit_float_rejects_invalid_values(self, bad: object) -> None:
        with pytest.raises(ValueError):
            _require_unit_float(bad, "u")

    def test_compiled_scar_rule_round_trip(self) -> None:
        rule = CompiledScarRule.from_dict(_valid_rule_dict())
        assert rule.rule_id == "scar-001"
        assert rule.expires_after_waves == 5
        assert CompiledScarRule.from_dict(rule.to_dict()) == rule

    def test_compiled_scar_rule_rejects_non_mapping(self) -> None:
        with pytest.raises(ValueError, match="Mapping"):
            CompiledScarRule.from_dict(["not", "a", "mapping"])  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "field_name",
        ["rule_id", "language", "kind", "pattern_or_ast_predicate", "severity"],
    )
    def test_compiled_scar_rule_rejects_empty_required_strings(self, field_name: str) -> None:
        with pytest.raises(ValueError, match=field_name):
            CompiledScarRule.from_dict(_valid_rule_dict(**{field_name: "   "}))

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), True, -1])
    def test_compiled_scar_rule_rejects_bad_wave_numbers(self, bad: object) -> None:
        with pytest.raises(ValueError):
            CompiledScarRule.from_dict(_valid_rule_dict(expires_after_waves=bad))
        with pytest.raises(ValueError):
            CompiledScarRule.from_dict(_valid_rule_dict(created_wave_index=bad))

    def test_compiled_scar_rule_rejects_bad_affected_globs_and_timestamp(self) -> None:
        with pytest.raises(ValueError, match="affected_globs"):
            CompiledScarRule.from_dict(_valid_rule_dict(affected_globs="fractalpus/*.py"))
        with pytest.raises(ValueError, match="created_at_utc"):
            CompiledScarRule.from_dict(_valid_rule_dict(created_at_utc="not-a-timestamp"))


class TestTelemetryMinerHardening:
    @pytest.mark.parametrize("field_name", ["duration_s", "stall_seconds", "budget_utilization"])
    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), True])
    def test_sanitized_trace_record_rejects_nonfinite_or_bool(
        self, field_name: str, bad: object
    ) -> None:
        with pytest.raises(ValueError, match="finite"):
            _valid_trace_record(**{field_name: bad})

    @pytest.mark.parametrize("field_name", ["total_cost_impact", "mean_severity"])
    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), False])
    def test_friction_bottleneck_rejects_nonfinite_or_bool(
        self, field_name: str, bad: object
    ) -> None:
        kwargs: dict[str, object] = {
            "mast_tag": MASTTag.CI_FAILURE,
            "occurrence_count": 1,
            "total_cost_impact": 10.0,
            "mean_severity": 0.5,
            "sample_trace_ids": ("t1",),
            "attribution_summary": "summary",
        }
        kwargs[field_name] = bad
        with pytest.raises(ValueError, match="finite"):
            FrictionBottleneck(**kwargs)  # type: ignore[arg-type]

    def test_sanitized_trace_record_from_dict_sanitizes_nonfinite_floats(self) -> None:
        raw = _valid_trace_record().to_dict()
        raw["duration_s"] = "nan"
        raw["stall_seconds"] = "inf"
        raw["budget_utilization"] = float("nan")
        rec = SanitizedTraceRecord.from_dict(raw)
        assert math.isfinite(rec.duration_s) and rec.duration_s == 0.0
        assert math.isfinite(rec.stall_seconds) and rec.stall_seconds == 0.0
        assert math.isfinite(rec.budget_utilization) and rec.budget_utilization == 0.0

    def test_sanitized_trace_record_from_dict_fail_closed(self) -> None:
        with pytest.raises(TypeError, match="mapping"):
            SanitizedTraceRecord.from_dict("bad")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="trace_id"):
            SanitizedTraceRecord.from_dict({"trace_id": "  "})
        with pytest.raises(TypeError, match="mast_tags"):
            SanitizedTraceRecord.from_dict({"trace_id": "t1", "mast_tags": "ci_failure"})
        with pytest.raises(ValueError):
            SanitizedTraceRecord.from_dict({"trace_id": "t1", "mast_tags": ["not_a_tag"]})

    def test_trace_bundle_requires_sanitized_true(self) -> None:
        with pytest.raises(ValueError, match="sanitized"):
            TraceBundle(
                bundle_id="b1",
                source_run_ids=(),
                records=(),
                bottlenecks=(),
                created_utc="2026-01-01T00:00:00Z",
                sanitized=False,
            )

    def test_mine_run_dirs_reports_corrupt_json_and_produces_deterministic_bundle(
        self, tmp_path: Path
    ) -> None:
        run_dir = tmp_path / "run_alpha"
        good_leaf = run_dir / "slot_good"
        bad_leaf = run_dir / "slot_bad"
        good_leaf.mkdir(parents=True)
        bad_leaf.mkdir(parents=True)

        (good_leaf / "DONE.json").write_text(
            json.dumps({
                "conversation_id": "cid-good",
                "level": "L3",
                "role": "builder",
                "model": "gemini-helium-low",
                "steps": 10,
                "ci_failed": 2,
                "duration_s": 30.0,
                "status": "completed",
            }),
            encoding="utf-8",
        )
        (bad_leaf / "DONE.json").write_text("{corrupt json", encoding="utf-8")

        miner = TelemetryMiner(repo_root=tmp_path)
        bundle = miner.mine_run_dirs([run_dir])
        assert bundle.sanitized is True
        assert len(bundle.records) == 1
        assert bundle.records[0].trace_id == "cid-good"
        assert bundle.parse_errors == 1
        assert len(bundle.parse_error_samples) == 1
        assert "DONE.json" in bundle.parse_error_samples[0]
        assert bundle.bottlenecks[0].mast_tag == MASTTag.CI_FAILURE

    def test_sanitize_text_redacts_tokens_and_home_paths(self) -> None:
        synthetic_tok = "ghp" + "_" + "1234567890abcdef"
        synthetic_home = "/home/" + "alice"
        raw = f"token={synthetic_tok} at {synthetic_home}/project"
        cleaned = TelemetryMiner.sanitize_text(raw)
        assert synthetic_tok not in cleaned
        assert synthetic_home not in cleaned
        assert "<REDACTED>" in cleaned
        assert "<HOME>" in cleaned


def test_no_invented_caps_in_owned_modules() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    banned = ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS")
    for rel in (
        "fractalpus/rsi/scar_compiler.py",
        "fractalpus/rsi/telemetry_miner.py",
    ):
        text = (repo_root / rel).read_text(encoding="utf-8")
        for token in banned:
            assert token not in text, f"Found {token} in {rel}"
