"""Behavioral edge-case tests for immune pipeline_core and doctor_repair ops_state."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.doctor_repair.ops_state import scan_and_repair_ops_state
from fractalpus.immune.pipeline_core import (
    ChallengerArmScore,
    FrictionRunConfig,
    ReproConfirmation,
    load_friction_receipt,
)


def _make_repro(*, wall_clock_ms: object = 12.5) -> ReproConfirmation:
    return ReproConfirmation(
        repro_confirmed=True,
        status="REPRO_CONFIRMED",
        sandbox_path="/sandbox",
        commands_run=("pytest",),
        exit_code=1,
        wall_clock_ms=wall_clock_ms,  # type: ignore[arg-type]
        stdout_excerpt="out",
        stderr_excerpt="err",
        repro_sha256="abc123",
    )


def _make_score(*, composite_score: object = 10.0) -> ChallengerArmScore:
    return ChallengerArmScore(
        arm_id="box_a",
        worktree_path="/wt",
        repro_fixed=True,
        repro_exit_code=0,
        tests_passed=True,
        tests_exit_code=0,
        sloc_added=5,
        sloc_removed=2,
        net_sloc_delta=3,
        elegance_ok=True,
        anti_theater_findings=0,
        borax_alarms=0,
        immutable_rails_ok=True,
        immutable_nc_passed=1,
        immutable_nc_total=1,
        all_gates_passed=True,
        composite_score=composite_score,  # type: ignore[arg-type]
        receipt_sha256="def456",
    )


class TestPipelineCoreValidation:
    @pytest.mark.parametrize("bad_timeout", [math.nan, math.inf, -math.inf, 0.0, -5.0, True, False])
    def test_friction_run_config_rejects_invalid_timeout(self, bad_timeout: object) -> None:
        with pytest.raises(ValueError):
            FrictionRunConfig(timeout_s=bad_timeout)  # type: ignore[arg-type]

    def test_friction_run_config_accepts_positive_finite_timeout(self) -> None:
        cfg = FrictionRunConfig(timeout_s=30)
        assert cfg.timeout_s == 30

    @pytest.mark.parametrize("bad_ms", [math.nan, math.inf, -math.inf, -0.1, True, False])
    def test_repro_confirmation_rejects_invalid_wall_clock(self, bad_ms: object) -> None:
        with pytest.raises(ValueError):
            _make_repro(wall_clock_ms=bad_ms)

    def test_repro_confirmation_accepts_zero_and_positive(self) -> None:
        assert _make_repro(wall_clock_ms=0.0).wall_clock_ms == 0.0
        assert _make_repro(wall_clock_ms=42.5).wall_clock_ms == 42.5

    @pytest.mark.parametrize("bad_score", [math.nan, math.inf, -math.inf, True, False])
    def test_challenger_arm_score_rejects_non_finite_or_bool(self, bad_score: object) -> None:
        with pytest.raises(ValueError):
            _make_score(composite_score=bad_score)

    def test_load_scar_jsonl_fails_closed_on_malformed_line(self, tmp_path: Path) -> None:
        scar_file = tmp_path / "graveyard.jsonl"
        valid = json.dumps({"scar_id": "s1", "title": "Valid scar"})
        scar_file.write_text(f"{valid}\n{{not-valid-json\n", encoding="utf-8")
        with pytest.raises(ValueError, match=r":2\b"):
            load_friction_receipt(scar_jsonl_path=scar_file)

    def test_load_scar_jsonl_fails_closed_on_non_dict_record(self, tmp_path: Path) -> None:
        scar_file = tmp_path / "graveyard.jsonl"
        scar_file.write_text('["not", "a", "dict"]\n', encoding="utf-8")
        with pytest.raises(ValueError, match=r":1\b"):
            load_friction_receipt(scar_jsonl_path=scar_file)

    def test_load_scar_jsonl_succeeds_when_all_lines_valid(self, tmp_path: Path) -> None:
        scar_file = tmp_path / "graveyard.jsonl"
        scar_file.write_text(
            json.dumps({"scar_id": "s-ok", "title": "Clean scar", "severity": "P1"}) + "\n",
            encoding="utf-8",
        )
        receipt = load_friction_receipt(scar_jsonl_path=scar_file, scar_id="s-ok")
        assert receipt.bug_id == "s-ok"
        assert receipt.severity == "P1"


class TestOpsStateFailClosed:
    def _seed_valid_current_md(self, repo_root: Path) -> None:
        current = repo_root / ".ops" / "CURRENT.md"
        current.parent.mkdir(parents=True, exist_ok=True)
        current.write_text("# Current State\n\n- **Status:** healthy\n", encoding="utf-8")

    @pytest.mark.parametrize(
        "raw_lock",
        [
            '{"schema_version":"1.0","plugin_version":"1.0.0","updated_at":"2026-01-01T00:00:00Z","score":NaN}',
            '{"schema_version":"1.0","plugin_version":"1.0.0","updated_at":"2026-01-01T00:00:00Z","score":Infinity}',
            '{"schema_version":"1.0","plugin_version":"1.0.0","updated_at":"2026-01-01T00:00:00Z","nested":[1,-Infinity]}',
        ],
    )
    def test_lock_with_non_finite_numbers_is_repaired(self, tmp_path: Path, raw_lock: str) -> None:
        self._seed_valid_current_md(tmp_path)
        lock = tmp_path / ".ops" / "fractalpus.lock.json"
        lock.write_text(raw_lock, encoding="utf-8")

        findings, repairs, _skips, quarantined = scan_and_repair_ops_state(
            tmp_path,
            quarantine_ts="20261231T000000Z",
        )
        assert any(f.code == "ops_lock_drift" and f.severity == "error" for f in findings)
        assert any(r.code == "ops_lock_drift" and r.applied for r in repairs)
        assert len(quarantined) == 1

        repaired = json.loads(lock.read_text(encoding="utf-8"))
        assert repaired["schema_version"] == "1.0"
        assert "score" not in repaired
        assert "nested" not in repaired

    def test_lock_with_null_bytes_is_quarantined_and_repaired(self, tmp_path: Path) -> None:
        self._seed_valid_current_md(tmp_path)
        lock = tmp_path / ".ops" / "fractalpus.lock.json"
        lock.write_bytes(b'{"schema_version":"1.0"\x00}')

        findings, repairs, _skips, quarantined = scan_and_repair_ops_state(
            tmp_path,
            quarantine_ts="20261231T000001Z",
        )
        assert any(f.code == "ops_lock_drift" and f.severity == "error" for f in findings)
        assert any(r.code == "ops_lock_drift" and r.applied for r in repairs)
        assert len(quarantined) == 1
        repaired = json.loads(lock.read_text(encoding="utf-8"))
        assert repaired["schema_version"] == "1.0"

    @pytest.mark.parametrize(
        "bad_payload",
        [
            {"schema_version": "   ", "plugin_version": "1.0.0", "updated_at": "2026-01-01T00:00:00Z"},
            {"schema_version": 123, "plugin_version": "1.0.0", "updated_at": "2026-01-01T00:00:00Z"},
            {"schema_version": "1.0", "plugin_version": True, "updated_at": "2026-01-01T00:00:00Z"},
        ],
    )
    def test_lock_with_whitespace_or_non_string_required_keys_repaired(
        self,
        tmp_path: Path,
        bad_payload: dict[str, object],
    ) -> None:
        self._seed_valid_current_md(tmp_path)
        lock = tmp_path / ".ops" / "fractalpus.lock.json"
        lock.write_text(json.dumps(bad_payload), encoding="utf-8")

        findings, repairs, _skips, _quarantined = scan_and_repair_ops_state(
            tmp_path,
            quarantine_ts="20261231T000002Z",
        )
        assert any(f.code == "ops_lock_drift" for f in findings)
        assert any(r.code == "ops_lock_drift" and r.applied for r in repairs)
        repaired = json.loads(lock.read_text(encoding="utf-8"))
        assert repaired["schema_version"] == "1.0"
        assert isinstance(repaired["plugin_version"], str) and repaired["plugin_version"].strip()

    def test_healthy_ops_state_produces_no_findings(self, tmp_path: Path) -> None:
        self._seed_valid_current_md(tmp_path)
        lock = tmp_path / ".ops" / "fractalpus.lock.json"
        lock.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "plugin_version": "1.0.0",
                    "updated_at": "2026-01-01T00:00:00Z",
                    "healthy": True,
                }
            ),
            encoding="utf-8",
        )
        findings, repairs, skips, quarantined = scan_and_repair_ops_state(
            tmp_path,
            quarantine_ts="20261231T000003Z",
        )
        assert findings == []
        assert repairs == []
        assert skips == []
        assert quarantined == []
