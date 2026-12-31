"""Behavioral hardening tests for RSI harvest and DGM lineage DAG integrity."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.rsi import harvest, lineage


class TestHarvestFailClosed:
    def test_needs_reset_on_malformed_cursor_types(self, tmp_path: Path) -> None:
        log = tmp_path / "routing_ledger.jsonl"
        log.write_text('{"ok": true}\n', encoding="utf-8")
        size = log.stat().st_size

        assert harvest._needs_reset(log, size, 123, {"byte_offset": "bad", "inode": 123}) is True
        assert harvest._needs_reset(log, size, 123, {"byte_offset": True, "inode": 123}) is True
        assert harvest._needs_reset(log, size, 123, {"byte_offset": 1, "inode": True}) is True
        assert harvest._needs_reset(log, size, 123, {"byte_offset": 1, "inode": -5}) is True

    @pytest.mark.parametrize("bad_waves", [0, -1, True, False, 1.5, "5"])
    def test_harvest_cross_shift_rejects_invalid_expires_after_waves(
        self, tmp_path: Path, bad_waves: object
    ) -> None:
        with pytest.raises(ValueError, match="invalid_expires_after_waves"):
            harvest.harvest_cross_shift_friction(
                tmp_path,
                expires_after_waves=bad_waves,  # type: ignore[arg-type]
                dry_run=True,
            )

    @pytest.mark.parametrize("bad_ttl", [0, -3, True, False, 2.5, "30"])
    def test_harvest_cross_shift_rejects_invalid_ttl_days(
        self, tmp_path: Path, bad_ttl: object
    ) -> None:
        with pytest.raises(ValueError, match="invalid_ttl_days"):
            harvest.harvest_cross_shift_friction(
                tmp_path,
                ttl_days=bad_ttl,  # type: ignore[arg-type]
                dry_run=True,
            )

    @pytest.mark.parametrize("bad_wave_idx", [-1, True, False, 1.5])
    def test_harvest_cross_shift_rejects_invalid_wave_index(
        self, tmp_path: Path, bad_wave_idx: object
    ) -> None:
        with pytest.raises(ValueError, match="invalid_wave_index"):
            harvest.harvest_cross_shift_friction(
                tmp_path,
                wave_index=bad_wave_idx,  # type: ignore[arg-type]
                dry_run=True,
            )

    def test_prune_marks_bool_or_non_positive_wave_expiry_invalid(self, tmp_path: Path) -> None:
        store = tmp_path / harvest.CROSS_SHIFT_SCARS_REL
        store.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": "1.0",
            "scars": [
                {
                    "scar_id": "s-bool",
                    "reason": "test",
                    "expires_after_waves": True,
                    "created_wave_index": 0,
                    "status": "active",
                },
                {
                    "scar_id": "s-zero",
                    "reason": "test",
                    "expires_after_waves": 0,
                    "created_wave_index": 0,
                    "status": "active",
                },
            ],
        }
        store.write_text(json.dumps(payload), encoding="utf-8")

        result = harvest.prune_expired_harvested_scars(
            tmp_path,
            current_wave_index=10,
            dry_run=True,
        )
        assert result["pruned_count"] == 2
        assert {r["prune_reason"] for r in result["pruned_records"]} == {"invalid_wave_expiry"}


class TestLineageDagAndMetricIntegrity:
    def test_verify_lineage_record_rejects_non_finite_jev_score(self) -> None:
        for bad_score in (math.nan, math.inf, -math.inf, True, "0.5"):
            ok, reasons = lineage.verify_lineage_record(
                {
                    "mutation_id": "m1",
                    "ts_utc": "2026-12-31T00:00:00Z",
                    "jev_critique_score": bad_score,
                }
            )
            assert ok is False
            assert "invalid_jev_critique_score" in reasons

    def test_verify_lineage_record_rejects_non_finite_fitness_vector(self) -> None:
        ok, reasons = lineage.verify_lineage_record(
            {
                "mutation_id": "m1",
                "ts_utc": "2026-12-31T00:00:00Z",
                "holdout_fitness_vector": {"pass_at_1": math.nan},
            }
        )
        assert ok is False
        assert "invalid_holdout_fitness_vector_value:pass_at_1" in reasons

    def test_verify_lineage_chain_detects_cycles_and_dangling_parents(self) -> None:
        ok, reasons = lineage.verify_lineage_chain(
            [
                {"mutation_id": "a", "ts_utc": "2026-12-31T00:00:00Z", "parent_mutation_id": "b"},
                {"mutation_id": "b", "ts_utc": "2026-12-31T00:00:00Z", "parent_mutation_id": "a"},
                {"mutation_id": "c", "ts_utc": "2026-12-31T00:00:00Z", "parent_mutation_id": "missing"},
            ]
        )
        assert ok is False
        assert any(r.startswith("lineage_cycle:") for r in reasons)
        assert "dangling_parent:c->missing" in reasons

    def test_archive_entry_and_axis_bin_reject_non_finite_metrics(self) -> None:
        with pytest.raises(ValueError, match="fitness must be a finite number"):
            lineage.ArchiveEntry3D(
                program_id="p1",
                surface="routing",
                cell=(0, 0, 0),
                fitness=math.nan,
                quality_lift=0.5,
                cost_efficiency=0.5,
                complexity_parsimony=0.5,
            )

        archive = lineage.MapElitesArchive3D(bins_per_axis=4)
        with pytest.raises(ValueError, match="axis value must be finite"):
            archive.cell_for(math.nan, 0.5, 0.5)
        with pytest.raises(ValueError, match="axis value must be a finite number"):
            archive.cell_for(True, 0.5, 0.5)  # type: ignore[arg-type]

    def test_run_auto_prune_flags_non_finite_delta(self) -> None:
        result = lineage.run_auto_prune(
            {"rule-nan": {"rule_id": "rule-nan", "delta": math.nan}},
            dry_run=True,
        )
        assert len(result["pruned"]) == 1
        assert "invalid_delta" in result["pruned"][0]["reasons"]
