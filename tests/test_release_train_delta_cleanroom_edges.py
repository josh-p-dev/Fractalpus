"""Behavioral edge-case tests for release-train behavioral-delta and clean-room gates."""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.release_train.behavioral_delta_gate import (
    BehavioralDeltaGateResult,
    evaluate_behavioral_regression,
    render_verified_live_delta_markdown,
    run_behavioral_delta_gate,
)
from fractalpus.release_train.clean_room_gate import run_clean_room_gate


def _make_clean_room_script(tmp_path: Path) -> Path:
    script = tmp_path / "scripts" / "clean_room_acceptance.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("# stub script path for runner injection\n", encoding="utf-8")
    return script


# ---------------------------------------------------------------------------
# behavioral_delta_gate: evaluate_behavioral_regression
# ---------------------------------------------------------------------------


def test_behavioral_regression_rejects_non_dict_baseline() -> None:
    res = evaluate_behavioral_regression({"passed": 10}, "not-a-dict")  # type: ignore[arg-type]
    assert res["ok"] is False
    assert res["regression_exceeded"] is True
    assert res["flagged_metrics"][0]["reason"] == "invalid_baseline_metrics"


def test_behavioral_regression_rejects_non_dict_current() -> None:
    res = evaluate_behavioral_regression(["bad"], {"passed": 10})  # type: ignore[arg-type]
    assert res["ok"] is False
    assert res["regression_exceeded"] is True
    assert res["flagged_metrics"][0]["reason"] == "invalid_current_metrics"


@pytest.mark.parametrize("bad_ratio", [True, False, math.nan, math.inf, -math.inf, -0.1, "0.25"])
def test_behavioral_regression_rejects_invalid_max_regression_ratio(bad_ratio: object) -> None:
    res = evaluate_behavioral_regression(
        {"passed": 10},
        {"passed": 10},
        max_regression_ratio=bad_ratio,  # type: ignore[arg-type]
    )
    assert res["ok"] is False
    assert res["regression_exceeded"] is True
    assert res["flagged_metrics"][0]["reason"] == "invalid_max_regression_ratio"


@pytest.mark.parametrize("bad_base", [True, False, math.nan, math.inf, -math.inf, "10"])
def test_behavioral_regression_flags_invalid_baseline_higher_metric(bad_base: object) -> None:
    res = evaluate_behavioral_regression({"passed": 10}, {"passed": bad_base})
    assert res["ok"] is False
    assert res["regression_exceeded"] is True
    assert res["flagged_metrics"][0]["reason"] == "invalid_baseline_metric"


@pytest.mark.parametrize("bad_base", [True, False, math.nan, math.inf, -math.inf, "1"])
def test_behavioral_regression_flags_invalid_baseline_lower_metric(bad_base: object) -> None:
    res = evaluate_behavioral_regression({"failed": 0}, {"failed": bad_base})
    assert res["ok"] is False
    assert res["regression_exceeded"] is True
    assert res["flagged_metrics"][0]["reason"] == "invalid_baseline_metric"


def test_behavioral_regression_flags_explicit_none_lower_metric() -> None:
    res = evaluate_behavioral_regression({"failed": None}, {"failed": 1})
    assert res["ok"] is False
    assert res["regression_exceeded"] is True
    assert res["flagged_metrics"][0]["metric"] == "failed"
    assert res["flagged_metrics"][0]["reason"] == "non_finite_current_metric"


def test_behavioral_regression_allows_omitted_lower_metric() -> None:
    res = evaluate_behavioral_regression({"passed": 10}, {"passed": 10, "failed": 0})
    assert res["ok"] is True
    assert res["regression_exceeded"] is False


def test_behavioral_regression_rejects_bool_as_int_current_metric() -> None:
    res = evaluate_behavioral_regression({"passed": True}, {"passed": 10})
    assert res["ok"] is False
    assert res["regression_exceeded"] is True
    assert res["flagged_metrics"][0]["reason"] == "missing_or_non_finite_current_metric"


def test_render_markdown_handles_bool_and_non_finite_cost() -> None:
    for bad_cost in (True, False, math.nan, math.inf, -math.inf):
        result = BehavioralDeltaGateResult(
            ok=True,
            timestamp="2026-12-31T00:00:00+00:00",
            repo_root=".",
            capabilities={"ok": True, "returncode": 0},
            arch_map={"ok": True, "returncode": 0},
            cost={"ok": True, "returncode": 0, "payload": {"total_cost_usd": bad_cost}},
        )
        md = render_verified_live_delta_markdown(result)
        assert "Cost Telemetry:** n/a" in md


@pytest.mark.parametrize("bad_timeout", [True, False, 0, -5, math.nan, math.inf, -math.inf])
def test_run_behavioral_delta_gate_rejects_invalid_timeout(tmp_path: Path, bad_timeout: object) -> None:
    called = False

    def runner(_cmd: object, _cwd: Path, _timeout: float) -> tuple[int, str, str]:
        nonlocal called
        called = True
        return 0, json.dumps({"ok": True}), ""

    res = run_behavioral_delta_gate(
        tmp_path,
        runner=runner,
        timeout_seconds=bad_timeout,  # type: ignore[arg-type]
        write_receipt_file=False,
    )
    assert res.ok is False
    assert called is False
    assert any("invalid timeout_seconds" in r for r in res.failure_reasons)


def test_run_behavioral_delta_gate_rejects_bool_false_returncode(tmp_path: Path) -> None:
    def runner(_cmd: object, _cwd: Path, _timeout: float) -> tuple[int, str, str]:
        return False, json.dumps({"ok": True}), ""  # type: ignore[return-value]

    res = run_behavioral_delta_gate(tmp_path, runner=runner, write_receipt_file=False)
    assert res.ok is False
    assert res.capabilities["ok"] is False
    assert res.arch_map["ok"] is False
    assert res.cost["ok"] is False


def test_run_behavioral_delta_gate_rejects_dict_regressions_payload(tmp_path: Path) -> None:
    def runner(_cmd: object, _cwd: Path, _timeout: float) -> tuple[int, str, str]:
        return 0, json.dumps({"regressions": {"latency_ms": 999}}), ""

    res = run_behavioral_delta_gate(tmp_path, runner=runner, write_receipt_file=False)
    assert res.ok is False
    assert res.capabilities["ok"] is False
    assert res.arch_map["ok"] is False


# ---------------------------------------------------------------------------
# clean_room_gate: run_clean_room_gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_timeout", [True, False, 0, -1, math.nan, math.inf, -math.inf])
def test_clean_room_gate_rejects_invalid_timeout(tmp_path: Path, bad_timeout: object) -> None:
    _make_clean_room_script(tmp_path)
    called = False

    def runner(_cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        nonlocal called
        called = True
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    res = run_clean_room_gate(tmp_path, runner=runner, timeout_seconds=bad_timeout)  # type: ignore[arg-type]
    assert res.ok is False
    assert res.reason == "clean_room_invalid_timeout"
    assert called is False


@pytest.mark.parametrize("bad_rc", [True, False, 0.0, 0.9, "0", None])
def test_clean_room_gate_rejects_non_int_returncode(tmp_path: Path, bad_rc: object) -> None:
    _make_clean_room_script(tmp_path)
    out_file = tmp_path / "receipt.json"

    def runner(_cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        out_file.write_text(json.dumps({"ok": True}), encoding="utf-8")
        return SimpleNamespace(returncode=bad_rc, stdout="", stderr="")

    res = run_clean_room_gate(tmp_path, runner=runner, extra_args=["--out", str(out_file)])
    assert res.ok is False
    assert res.reason == "clean_room_invalid_returncode"


@pytest.mark.parametrize("bad_json", ['{"ok": true, "metric": NaN}', '{"ok": true, "metric": Infinity}'])
def test_clean_room_gate_rejects_nan_infinity_in_receipt(tmp_path: Path, bad_json: str) -> None:
    _make_clean_room_script(tmp_path)
    out_file = tmp_path / "receipt.json"

    def runner(_cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        out_file.write_text(bad_json, encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    res = run_clean_room_gate(tmp_path, runner=runner, extra_args=["--out", str(out_file)])
    assert res.ok is False
    assert res.reason == "clean_room_invalid_receipt"


def test_clean_room_gate_passes_on_valid_receipt_and_zero_rc(tmp_path: Path) -> None:
    _make_clean_room_script(tmp_path)
    out_file = tmp_path / "receipt.json"

    def runner(_cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        out_file.write_text(json.dumps({"ok": True, "status": "passed"}), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    res = run_clean_room_gate(tmp_path, runner=runner, extra_args=["--out", str(out_file)])
    assert res.ok is True
    assert res.reason == "passed"
    assert res.returncode == 0
