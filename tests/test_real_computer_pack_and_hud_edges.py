"""Behavioral edge-case tests for fail-closed validation in
``real_computer_pack_library`` and HUD ``control_room_stream``.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.hud.control_room_stream import (
    _read_json_file,
    _read_jsonl_file,
    collect_control_room_snapshot,
    format_control_room_jsonl,
)
from fractalpus.smartscripts.compiler import SmartScriptStep
from fractalpus.smartscripts.real_computer_pack_library import (
    _atomic_write_json,
    compute_pack_seal_sha256,
    validate_canon_law_1_step_purity,
    verify_sealed_pack_manifest,
)


def _valid_ui_step(**overrides: Any) -> dict[str, Any]:
    step: dict[str, Any] = {
        "step_index": 0,
        "step_kind": "desktop",
        "modality": "desktop",
        "action": "click",
        "params": {"app": "blender", "input_mode": "hardware_input"},
    }
    step.update(overrides)
    return step


class TestRealComputerPackLibraryFailClosed:
    def test_rejects_non_sequence_steps(self) -> None:
        ok, violations = validate_canon_law_1_step_purity("not-a-sequence")  # type: ignore[arg-type]
        assert not ok
        assert any("sequence" in v for v in violations)

    def test_rejects_invalid_step_type(self) -> None:
        ok, violations = validate_canon_law_1_step_purity([42])  # type: ignore[list-item]
        assert not ok
        assert any("unsupported step type" in v for v in violations)

    @pytest.mark.parametrize("bad_action", ["", "   ", None, 123])
    def test_rejects_missing_or_blank_action_dict(self, bad_action: Any) -> None:
        ok, violations = validate_canon_law_1_step_purity([_valid_ui_step(action=bad_action)])
        assert not ok
        assert any("action must be a non-empty string" in v for v in violations)

    def test_rejects_missing_or_blank_action_dataclass(self) -> None:
        step = SmartScriptStep(
            step_index=0,
            step_kind="desktop",
            modality="desktop",
            action="   ",
            params={"input_mode": "hardware_input"},
            expected_exit_code=0,
        )
        ok, violations = validate_canon_law_1_step_purity([step])
        assert not ok
        assert any("action must be a non-empty string" in v for v in violations)

    def test_rejects_invalid_step_kind_and_modality_types(self) -> None:
        ok, violations = validate_canon_law_1_step_purity(
            [_valid_ui_step(step_kind=["bad"], modality=99)]
        )
        assert not ok
        assert any("step_kind must be a str" in v for v in violations)
        assert any("modality must be a str" in v for v in violations)

    def test_rejects_non_dict_params(self) -> None:
        ok, violations = validate_canon_law_1_step_purity([_valid_ui_step(params=["nope"])])
        assert not ok
        assert any("params must be a dict" in v for v in violations)

    @pytest.mark.parametrize("bad_num", [math.nan, math.inf, -math.inf])
    def test_rejects_non_finite_metrics_in_step_params_and_top_level(self, bad_num: float) -> None:
        ok_params, v_params = validate_canon_law_1_step_purity(
            [_valid_ui_step(params={"input_mode": "hardware_input", "delay_s": bad_num})]
        )
        assert not ok_params
        assert any("non-finite numeric value" in v for v in v_params)

        ok_top, v_top = validate_canon_law_1_step_purity(
            [_valid_ui_step(expected_exit_code=bad_num)]
        )
        assert not ok_top
        assert any("non-finite numeric value" in v for v in v_top)

    @pytest.mark.parametrize("bad_num", [math.nan, math.inf, -math.inf])
    def test_seal_and_atomic_json_reject_non_finite(self, tmp_path: Path, bad_num: float) -> None:
        payload = {"skill_id": "test", "metric": bad_num}
        with pytest.raises(ValueError):
            compute_pack_seal_sha256(payload)
        with pytest.raises(ValueError):
            _atomic_write_json(tmp_path / "bad.json", payload)

    def test_verify_sealed_pack_manifest_rejects_malformed_payload(self) -> None:
        ok, reason = verify_sealed_pack_manifest("not-a-dict")  # type: ignore[arg-type]
        assert not ok
        assert "dict" in reason

        ok2, reason2 = verify_sealed_pack_manifest({"pack_seal_sha256": "abc"})
        assert not ok2
        assert "manifest_sha256" in reason2


class TestControlRoomStreamFailClosed:
    @pytest.mark.parametrize("bad_token", ["NaN", "Infinity", "-Infinity"])
    def test_read_json_file_rejects_non_finite_constants(self, tmp_path: Path, bad_token: str) -> None:
        p = tmp_path / "bad.json"
        p.write_text(f'{{"score": {bad_token}}}', encoding="utf-8")
        data, err = _read_json_file(p)
        assert data is None
        assert err is not None
        assert "Non-finite JSON constant" in err

    def test_read_jsonl_file_reports_corrupt_and_non_dict_lines(self, tmp_path: Path) -> None:
        p = tmp_path / "alerts.jsonl"
        p.write_text(
            '{"message": "valid alert", "severity": "info"}\n'
            "{broken json\n"
            "[1, 2, 3]\n"
            '{"message": "bad metric", "value": NaN}\n',
            encoding="utf-8",
        )
        rows, err = _read_jsonl_file(p)
        assert len(rows) == 1
        assert rows[0]["message"] == "valid alert"
        assert err is not None
        assert "line 2" in err
        assert "line 3" in err
        assert "line 4" in err

    def test_collect_snapshot_surfaces_corrupt_alert_jsonl_errors(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        ops_dir.mkdir()
        (ops_dir / "alerts.jsonl").write_text(
            '{"message": "ok"}\nnot-json\n',
            encoding="utf-8",
        )
        snapshot = collect_control_room_snapshot(tmp_path)
        assert snapshot["sources"]["alerts"]["status"] == "available"
        assert snapshot["sources"]["alerts"]["count"] == 1
        assert snapshot["sources"]["alerts"]["errors"]

    @pytest.mark.parametrize("bad_num", [math.nan, math.inf, -math.inf])
    def test_format_control_room_jsonl_rejects_non_finite_summary(self, bad_num: float) -> None:
        snapshot = {
            "schema_version": "1.0",
            "timestamp_utc": "2026-12-31T00:00:00Z",
            "summary": {"total_agents": bad_num},
            "epics": [],
            "alerts": [],
        }
        with pytest.raises(ValueError):
            format_control_room_jsonl(snapshot)

    def test_format_control_room_jsonl_rejects_non_dict_snapshot(self) -> None:
        with pytest.raises(TypeError):
            format_control_room_jsonl("not-a-dict")  # type: ignore[arg-type]
