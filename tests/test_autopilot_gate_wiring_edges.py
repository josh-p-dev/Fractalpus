"""Edge-case & fail-closed behavioral tests for autopilot gate & tick organ wiring."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from fractalpus.autopilot import phase4_semantic_gate
from fractalpus.autopilot.tick_organ_wiring import (
    AutopilotTickOrganWiring,
    _compute_cpu_idle_pct,
    _strict_nonneg_int,
    read_last_tick_receipt,
    verify_tick_wiring,
)


def test_strict_nonneg_int_rejects_bool_nan_inf_negative() -> None:
    assert _strict_nonneg_int(0) == 0
    assert _strict_nonneg_int(5) == 5
    assert _strict_nonneg_int("3") == 3
    assert _strict_nonneg_int(False) == -1
    assert _strict_nonneg_int(True) == -1
    assert _strict_nonneg_int(None) == -1
    assert _strict_nonneg_int(-1) == -1
    assert _strict_nonneg_int(float("nan")) == -1
    assert _strict_nonneg_int(float("inf")) == -1
    assert _strict_nonneg_int(float("-inf")) == -1
    assert _strict_nonneg_int(1.5) == -1
    assert _strict_nonneg_int("  ") == -1


def test_compute_cpu_idle_pct_rejects_non_finite_and_bool() -> None:
    assert math.isfinite(_compute_cpu_idle_pct({"logical_cores": 4, "load_avg_1m": float("nan")}))
    assert math.isfinite(_compute_cpu_idle_pct({"logical_cores": 4, "load_avg_1m": float("inf")}))
    assert math.isfinite(_compute_cpu_idle_pct({"logical_cores": 4, "load_avg_1m": float("-inf")}))
    assert _compute_cpu_idle_pct({"logical_cores": 4, "load_avg_1m": -2.0}) == 80.0
    assert _compute_cpu_idle_pct({"logical_cores": 4, "load_avg_1m": False}) == 80.0
    assert _compute_cpu_idle_pct({"logical_cores": "bad", "load_avg_1m": 1.0}) == 0.0
    assert _compute_cpu_idle_pct({"logical_cores": 4, "load_avg_1m": 2.0}) == 50.0


def test_run_tick_rejects_non_finite_and_bool_release_ms(tmp_path: Path) -> None:
    wiring = AutopilotTickOrganWiring(tmp_path)
    for bad in (float("nan"), float("inf"), float("-inf"), -1.0, True, False):
        with pytest.raises(ValueError, match="release_ms"):
            wiring.run_tick(release_ms=bad, dry_run=True)  # type: ignore[arg-type]


def test_read_last_tick_receipt_missing_and_corrupt(tmp_path: Path) -> None:
    assert read_last_tick_receipt(tmp_path) is None
    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{not valid json", encoding="utf-8")
    assert read_last_tick_receipt(tmp_path, receipt_path=bad_file) is None
    list_file = tmp_path / "list.json"
    list_file.write_text("[1, 2, 3]", encoding="utf-8")
    assert read_last_tick_receipt(tmp_path, receipt_path=list_file) is None


def test_verify_tick_wiring_fails_closed_on_bool_hud_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt_path = tmp_path / ".ops" / "receipt.json"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text("{}", encoding="utf-8")

    def _fake_run(_repo_root: Path | str, **_kwargs: object) -> dict[str, object]:
        return {
            "receipt_path": str(receipt_path),
            "phases": {"hud_refresh": {"unavailable_count": False}},
        }

    monkeypatch.setattr(
        "fractalpus.autopilot.tick_organ_wiring.run_autopilot_tick_wiring",
        _fake_run,
    )
    res = verify_tick_wiring(tmp_path)
    assert res["ok"] is False
    assert res["hud_ok"] is False
    assert res["hud_unavailable_count"] == -1


def test_phase4_semantic_gate_facade_exports_non_empty() -> None:
    assert isinstance(phase4_semantic_gate.__all__, list)
    assert len(phase4_semantic_gate.__all__) > 0
