"""Behavioral edge-case tests for RSI harvest and adapter fail-closed hardening."""

from __future__ import annotations

import json
import math
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.rsi import adapter, harvest


class TestHarvestEdgeHardening:
    def test_load_cursor_rejects_non_finite_json_and_filters_bad_entries(
        self, tmp_path: Path
    ) -> None:
        cursor_path = tmp_path / harvest.CURSOR_REL
        cursor_path.parent.mkdir(parents=True, exist_ok=True)

        cursor_path.write_text('{"schema_version":"1.0","files":{"a":{"byte_offset":NaN}}}', encoding="utf-8")
        assert harvest.load_cursor(tmp_path) == {"schema_version": "1.0", "files": {}}

        cursor_path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "files": {
                        "valid.jsonl": {"inode": 1, "byte_offset": 10},
                        "bad_entry.jsonl": "not-a-dict",
                    },
                }
            ),
            encoding="utf-8",
        )
        loaded = harvest.load_cursor(tmp_path)
        assert loaded["files"] == {"valid.jsonl": {"inode": 1, "byte_offset": 10}}

    def test_scan_jsonl_delta_rejects_non_finite_cognitive_error_lines(
        self, tmp_path: Path
    ) -> None:
        cog = tmp_path / "cognitive_traces.jsonl"
        cog.write_text(
            '{"level": "error", "score": NaN}\n'
            '{"level": "error", "score": 0.5}\n',
            encoding="utf-8",
        )
        new_lines, cog_errors, _fp, _reset = harvest._scan_jsonl_delta(
            cog, None, count_cognitive_errors=True
        )
        assert new_lines == 2
        assert cog_errors == 1

    def test_harvest_cross_shift_rejects_malformed_and_non_finite_extra_signals(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(ValueError, match="invalid_extra_signals"):
            harvest.harvest_cross_shift_friction(
                tmp_path,
                extra_signals={"title": "not-a-sequence"},  # type: ignore[arg-type]
                dry_run=True,
            )

        with pytest.raises(ValueError, match="invalid_extra_signal"):
            harvest.harvest_cross_shift_friction(
                tmp_path,
                extra_signals=["not-a-mapping"],  # type: ignore[list-item]
                dry_run=True,
            )

        for bad_num in (math.nan, math.inf, -math.inf):
            with pytest.raises(ValueError, match="non-finite"):
                harvest.harvest_cross_shift_friction(
                    tmp_path,
                    extra_signals=[{"title": "poison", "metric": bad_num}],
                    dry_run=True,
                )

    def test_harvest_cross_shift_deduplicates_extra_signals(self, tmp_path: Path) -> None:
        sig = {"title": "dup-check", "symptom": "same error", "affected_paths": ["a.py"]}
        res = harvest.harvest_cross_shift_friction(
            tmp_path,
            extra_signals=[sig, dict(sig)],
            dry_run=True,
        )
        assert res["new_signals_count"] == 1
        assert res["deduped_count"] == 1
        assert res["malformed_count"] == 0
        assert res["active_scars_count"] == 1

    def test_harvest_cross_shift_quarantines_non_finite_existing_scar(
        self, tmp_path: Path
    ) -> None:
        fake_scars = [
            {"scar_id": "bad-nan", "reason": "test", "score": math.nan},
            {"reason": "missing id"},
        ]
        with patch.object(
            harvest, "_load_cross_shift_store_state", return_value=(fake_scars, set())
        ):
            res = harvest.harvest_cross_shift_friction(tmp_path, dry_run=True)
        assert res["malformed_count"] == 2
        assert "existing_scar_non_finite:bad-nan" in res["malformed_reasons"]
        assert "existing_scar_missing_id" in res["malformed_reasons"]
        assert res["active_scars_count"] == 0

    def test_prune_validates_wave_index_on_empty_store(self, tmp_path: Path) -> None:
        for bad_idx in (-1, True, False, 1.5, "2"):
            with pytest.raises(ValueError, match="invalid_current_wave_index"):
                harvest.prune_expired_harvested_scars(
                    tmp_path,
                    current_wave_index=bad_idx,  # type: ignore[arg-type]
                    dry_run=True,
                )

    def test_prune_drops_missing_id_and_non_finite_scars(self, tmp_path: Path) -> None:
        fake_scars = [
            {
                "scar_id": "s-inf",
                "reason": "test",
                "expires_after_waves": 5,
                "score": math.inf,
            },
            {
                "reason": "no id",
                "expires_after_waves": 5,
            },
            {
                "scar_id": "s-ok",
                "reason": "valid",
                "expires_after_waves": 5,
                "created_wave_index": 0,
                "status": "active",
            },
        ]
        with patch.object(
            harvest, "_load_cross_shift_store_state", return_value=(fake_scars, set())
        ):
            res = harvest.prune_expired_harvested_scars(
                tmp_path,
                current_wave_index=1,
                dry_run=True,
            )
        assert res["before_count"] == 3
        assert res["after_count"] == 1
        assert res["pruned_count"] == 2
        assert {r["prune_reason"] for r in res["pruned_records"]} == {
            "non_finite_numeric_field",
            "missing_scar_id",
        }


class TestAdapterEdgeHardening:
    @pytest.mark.parametrize(
        "raw_payload",
        [
            '{"wave_count": true}',
            '{"wave_count": false}',
            '{"wave_count": -3}',
            '{"wave_count": 1.5}',
            '{"wave_count": "4"}',
            '{"wave_count": NaN}',
            '{"wave_count": Infinity}',
        ],
    )
    def test_load_wave_count_rejects_malformed_values(
        self, tmp_path: Path, raw_payload: str
    ) -> None:
        state_path = tmp_path / "adapter_state.json"
        state_path.write_text(raw_payload, encoding="utf-8")
        assert adapter._load_wave_count(state_path) == 0

    def test_load_wave_count_accepts_strict_non_negative_int(self, tmp_path: Path) -> None:
        state_path = tmp_path / "adapter_state.json"
        state_path.write_text('{"wave_count": 7}', encoding="utf-8")
        assert adapter._load_wave_count(state_path) == 7

    @pytest.mark.parametrize("bad_cadence", [0, -2, True, False, "3"])
    def test_on_retire_closeout_flags_invalid_retire_every_n(
        self, tmp_path: Path, bad_cadence: object
    ) -> None:
        with patch.object(adapter, "harvest_wave", return_value={"ok": True}):
            res = adapter.on_retire_closeout(
                repo_root=tmp_path,
                ops_dir=tmp_path,
                wave_id="w1",
                retire_every_n=bad_cadence,  # type: ignore[arg-type]
            )
        assert res["ok"] is False
        assert any("retire_every_n" in err for err in res["errors"])

    def test_on_retire_closeout_sanitizes_non_finite_harvest_and_retire_results(
        self, tmp_path: Path
    ) -> None:
        with (
            patch.object(adapter, "harvest_wave", return_value={"delta": math.nan}),
            patch.object(adapter, "audit_retirements", return_value={"score": math.inf}),
        ):
            res = adapter.on_retire_closeout(
                repo_root=tmp_path,
                ops_dir=tmp_path,
                wave_id="w1",
                retire_every_n=1,
            )
        assert res["ok"] is False
        assert res["harvest"] is None
        assert res["retire"] is None
        assert any("harvest: invalid_or_non_finite_result" in err for err in res["errors"])
        assert any("retire: invalid_or_non_finite_result" in err for err in res["errors"])
