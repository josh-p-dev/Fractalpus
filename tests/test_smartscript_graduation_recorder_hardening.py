"""Behavioral hardening tests for SmartScript v2 graduation and recorder invariants."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.graduation import (
    COMPILER_ABI_V2,
    check_skill_shadowing,
    prepare_graduation,
    select_winner_incumbent_tiebreak,
)
from fractalpus.smartscripts.recorder import (
    PROVENANCE_LIVE,
    RecordedStep,
    RecordedTrajectory,
    _redact_obj,
    _redact_text,
    emit_capability_ledger_event,
    emit_faculty_feedback_event,
)


def _write_active(store_dir: Path, skill_id: str, meta: dict[str, Any]) -> None:
    store_dir.mkdir(parents=True, exist_ok=True)
    active = {"skills": {skill_id: meta}}
    (store_dir / "active.json").write_text(json.dumps(active), encoding="utf-8")


def _valid_meta() -> dict[str, Any]:
    return {
        "skill_id": "safe-check",
        "description": "Verify repository formatting and unit test results.",
        "compiler_abi": COMPILER_ABI_V2,
        "fractalpus_version_compat": ">=3.0.0",
        "provenance": PROVENANCE_LIVE,
        "live_pass_count": 12,
        "distinct_sessions": 4,
        "pass_rate": 0.98,
        "consecutive_failures": 0,
        "tokens_saved_est": 250.0,
    }


def _valid_step_dict() -> dict[str, Any]:
    return {
        "step_index": 0,
        "step_kind": "shell",
        "modality": "cli",
        "action": "pytest",
        "params": {"argv": ["pytest", "-q"]},
        "exit_code": 0,
        "expected_exit_code": 0,
        "latency_ms": 12.5,
        "outputs": {"ok": True},
        "tokens_used": 0,
        "succeeded": True,
        "attempt": 1,
    }


def _valid_trajectory_dict() -> dict[str, Any]:
    return {
        "trajectory_id": "traj-001",
        "workflow_name": "verify-ci",
        "inputs": {"repo": "demo"},
        "steps": [_valid_step_dict()],
        "outputs": {"ok": True},
        "verification": {
            "verified": True,
            "exit_code": 0,
            "assertions_passed": 1,
            "assertions_total": 1,
            "abstained": False,
            "receipt_hash": "abc123",
        },
        "provenance": PROVENANCE_LIVE,
        "total_latency_ms": 12.5,
        "total_tokens": 0,
    }


class TestGraduationHardening:
    def test_valid_skill_is_eligible(self, tmp_path: Path) -> None:
        _write_active(tmp_path, "safe-check", _valid_meta())
        res = prepare_graduation("safe-check", store_dir=tmp_path)
        assert res["eligible"] is True
        assert res["blocking_reasons"] == []

    @pytest.mark.parametrize("bad_rate", [float("nan"), float("inf"), float("-inf"), 1.5, -0.1, True, "0.99"])
    def test_pass_rate_fails_closed_on_invalid_values(self, tmp_path: Path, bad_rate: Any) -> None:
        meta = _valid_meta()
        meta["pass_rate"] = bad_rate
        _write_active(tmp_path, "safe-check", meta)
        res = prepare_graduation("safe-check", store_dir=tmp_path)
        assert res["eligible"] is False
        assert any("pass_rate" in r for r in res["blocking_reasons"])

    @pytest.mark.parametrize("bad_tokens", [float("nan"), float("inf"), float("-inf"), -1.0, False, True, "100"])
    def test_tokens_saved_fails_closed_on_invalid_values(self, tmp_path: Path, bad_tokens: Any) -> None:
        meta = _valid_meta()
        meta["tokens_saved_est"] = bad_tokens
        _write_active(tmp_path, "safe-check", meta)
        res = prepare_graduation("safe-check", store_dir=tmp_path)
        assert res["eligible"] is False
        assert any("tokens_saved_est" in r for r in res["blocking_reasons"])

    @pytest.mark.parametrize(
        ("field", "bad_val"),
        [
            ("live_pass_count", True),
            ("live_pass_count", -5),
            ("live_pass_count", 10.5),
            ("live_pass_count", "twelve"),
            ("distinct_sessions", True),
            ("distinct_sessions", -1),
            ("distinct_sessions", 3.9),
            ("consecutive_failures", -1),
            ("consecutive_failures", False),
            ("consecutive_failures", "0"),
        ],
    )
    def test_integer_metrics_reject_bool_float_negative_and_strings(
        self, tmp_path: Path, field: str, bad_val: Any
    ) -> None:
        meta = _valid_meta()
        meta[field] = bad_val
        _write_active(tmp_path, "safe-check", meta)
        res = prepare_graduation("safe-check", store_dir=tmp_path)
        assert res["eligible"] is False
        assert any(f"invalid_{field}:" in r for r in res["blocking_reasons"])

    @pytest.mark.parametrize(
        ("inc", "cand", "expected"),
        [
            (0.5, 0.5, "incumbent"),
            (0.5, 0.8, "candidate"),
            (0.5, float("nan"), "incumbent"),
            (0.5, float("inf"), "incumbent"),
            (float("-inf"), 0.8, "incumbent"),
            (0.5, True, "incumbent"),
            (False, 0.8, "incumbent"),
        ],
    )
    def test_incumbent_tiebreak_fails_closed(self, inc: Any, cand: Any, expected: str) -> None:
        assert select_winner_incumbent_tiebreak(inc, cand) == expected

    @pytest.mark.parametrize("bad_threshold", [float("nan"), float("inf"), -0.1, 1.1, True, "0.5"])
    def test_shadowing_rejects_invalid_threshold(self, bad_threshold: Any) -> None:
        with pytest.raises(ValueError, match="threshold"):
            check_skill_shadowing("cand", "desc", [], threshold=bad_threshold)


class TestRecorderPrivacyAndSchemaHardening:
    def test_redact_text_strips_local_user_paths_and_tokens(self) -> None:
        win_path = "C:" + "\\Users\\" + "synthetic_person" + "\\proj\\a.py"
        win_fwd = "C:" + "/Users/" + "synthetic_person" + "/proj/a.py"
        mac_path = "/Users/" + "synthetic_person" + "/proj/a.py"
        lin_path = "/home/" + "synthetic_person" + "/proj/a.py"
        fake_tok = "ghp_" + "A" * 24

        sample = f"{win_path} | {win_fwd} | {mac_path} | {lin_path} | {fake_tok}"
        redacted = _redact_text(sample)
        assert "synthetic_person" not in redacted
        assert "<LOCAL_USER>" in redacted
        assert fake_tok not in redacted
        assert "REDACTED" in redacted

    def test_redact_obj_handles_nested_structures(self) -> None:
        mac_path = "/Users/" + "demo_user" + "/notes.txt"
        payload = {"nested": [{"path": mac_path, "api_key": "value-123"}]}
        redacted = _redact_obj(payload)
        assert "demo_user" not in json.dumps(redacted)
        assert redacted["nested"][0]["api_key"] == "REDACTED"

    def test_emit_capability_ledger_event_redacts_detail_and_validates_id(self, tmp_path: Path) -> None:
        ledger = tmp_path / "ledger.jsonl"
        with pytest.raises(ValueError, match="capability_id"):
            emit_capability_ledger_event(ledger, capability_id="  ", state="invoked")

        mac_path = "/Users/" + "demo_user" + "/secret.txt"
        rec = emit_capability_ledger_event(
            ledger,
            capability_id="cap-1",
            state="invoked",
            detail={"path": mac_path, "token": "tok-abc"},
        )
        assert "demo_user" not in json.dumps(rec)
        assert rec["detail"]["token"] == "REDACTED"
        written = ledger.read_text(encoding="utf-8")
        assert "demo_user" not in written
        assert "tok-abc" not in written

    @pytest.mark.parametrize("bad_score", [True, False, float("nan"), float("inf"), "1.0"])
    def test_emit_faculty_feedback_rejects_invalid_score(self, tmp_path: Path, bad_score: Any) -> None:
        ledger = tmp_path / "ledger.jsonl"
        with pytest.raises(ValueError, match="score"):
            emit_faculty_feedback_event(
                ledger,
                capability_id="cap-1",
                parent_event_id="evt-1",
                execution_id="exec-1",
                score=bad_score,
            )

    @pytest.mark.parametrize(
        ("mutator", "match"),
        [
            (lambda d: d.pop("step_index"), "step_index"),
            (lambda d: d.update({"step_index": True}), "step_index"),
            (lambda d: d.update({"step_index": -1}), "step_index"),
            (lambda d: d.update({"params": "not-a-dict"}), "params"),
            (lambda d: d.update({"outputs": ["not-a-dict"]}), "outputs"),
            (lambda d: d.update({"latency_ms": float("nan")}), "latency_ms"),
            (lambda d: d.update({"latency_ms": -0.5}), "latency_ms"),
            (lambda d: d.update({"latency_ms": True}), "latency_ms"),
            (lambda d: d.update({"tokens_used": -1}), "tokens_used"),
            (lambda d: d.update({"attempt": 0}), "attempt"),
        ],
    )
    def test_recorded_step_from_dict_fails_closed(self, mutator: Any, match: str) -> None:
        data = _valid_step_dict()
        mutator(data)
        with pytest.raises(ValueError, match=match):
            RecordedStep.from_dict(data)

    @pytest.mark.parametrize(
        ("mutator", "match"),
        [
            (lambda d: d.pop("trajectory_id"), "trajectory_id"),
            (lambda d: d.pop("verification"), "verification"),
            (lambda d: d.update({"inputs": "bad"}), "inputs"),
            (lambda d: d.update({"outputs": 42}), "outputs"),
            (lambda d: d.update({"steps": "bad"}), "steps"),
            (lambda d: d.update({"total_latency_ms": float("inf")}), "total_latency_ms"),
            (lambda d: d.update({"total_latency_ms": math.nan}), "total_latency_ms"),
            (lambda d: d.update({"total_tokens": -3}), "total_tokens"),
            (lambda d: d.update({"total_tokens": False}), "total_tokens"),
        ],
    )
    def test_recorded_trajectory_from_dict_fails_closed(self, mutator: Any, match: str) -> None:
        data = _valid_trajectory_dict()
        mutator(data)
        with pytest.raises(ValueError, match=match):
            RecordedTrajectory.from_dict(data)
