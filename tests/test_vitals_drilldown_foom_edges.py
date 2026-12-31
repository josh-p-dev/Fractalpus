"""Fail-closed edge tests for degraded_organs_drilldown and foom_receipt_compiler."""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus.vitals.degraded_organs_drilldown import (
    _is_stale_manifest,
    _read_jsonl_all,
    collect_degraded_organs_drilldown,
    format_degraded_organs_json,
)
from fractalpus.vitals.foom_receipt_compiler import (
    _eval_threshold,
    _load_sealed_receipts,
    evaluate_foom_thresholds,
)


def _now_utc() -> datetime:
    return datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)


def test_is_stale_manifest_rejects_non_finite_ttl_and_falls_back() -> None:
    now = _now_utc()
    old_ts = (now - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for bad_ttl in (float("nan"), float("inf"), float("-inf"), -10, 0, True, "bad"):
        is_stale, reason = _is_stale_manifest(
            {"updated_utc": old_ts, "ttl_seconds": bad_ttl},
            now_utc=now,
            default_stale_seconds=3600.0,
        )
        assert is_stale is True, f"expected stale for ttl_seconds={bad_ttl!r}"
        assert "stale" in reason


def test_is_stale_manifest_rejects_non_finite_default_stale_seconds() -> None:
    now = _now_utc()
    old_ts = (now - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for bad_default in (float("nan"), float("inf"), float("-inf"), -1.0, 0.0, True):
        is_stale, reason = _is_stale_manifest(
            {"updated_utc": old_ts},
            now_utc=now,
            default_stale_seconds=bad_default,  # type: ignore[arg-type]
        )
        assert is_stale is True, f"expected fallback to default 24h for {bad_default!r}"
        assert "24.0h" in reason


def test_read_jsonl_all_surfaces_corrupt_and_non_object_lines(tmp_path: Path) -> None:
    ledger = tmp_path / "degraded_organs.jsonl"
    ledger.write_text(
        "\n".join(
            [
                json.dumps({"organ": "alpha", "status": "degraded", "reason": "boom"}),
                "{not valid json",
                json.dumps(["a", "list"]),
                json.dumps({"organ": "beta", "status": "ok"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    errors: list[str] = []
    rows = _read_jsonl_all(ledger, errors=errors)
    assert len(rows) == 2
    assert any("1 corrupt JSON line" in e for e in errors)
    assert any("1 non-object JSON line" in e for e in errors)


def test_collect_drilldown_skips_corrupt_jsonl_and_keeps_strict_json(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "degraded_organs.jsonl").write_text(
        '{bad json\n{"organ":"bus","status":"degraded","reason":"stuck"}\n',
        encoding="utf-8",
    )
    (ops / "circuit_breakers.jsonl").write_text(
        "[1, 2, 3]\n",
        encoding="utf-8",
    )
    diags = collect_degraded_organs_drilldown(ops_dir=ops, repo_root=tmp_path, now_utc=_now_utc())
    by_name = {d.organ_name: d for d in diags}
    assert set(by_name) == {"bus"}
    rendered = json.loads(format_degraded_organs_json(diags))
    assert rendered["count"] == 1


@pytest.mark.parametrize(
    "bad_measured",
    [float("nan"), float("inf"), float("-inf"), True, False, "10.0"],
)
def test_eval_threshold_fails_closed_on_non_finite_or_bool_measured(bad_measured: object) -> None:
    res = _eval_threshold("metric", bad_measured, 1.0, comparator=">=")  # type: ignore[arg-type]
    assert res["status"] == "FAIL"
    assert res["measured"] is None
    assert "non-finite" in res.get("error", "")


@pytest.mark.parametrize(
    "bad_threshold",
    [float("nan"), float("inf"), float("-inf"), True, False, "1.0"],
)
def test_eval_threshold_rejects_non_finite_or_bool_threshold(bad_threshold: object) -> None:
    with pytest.raises(ValueError, match="invalid non-finite threshold"):
        _eval_threshold("metric", 1.0, bad_threshold, comparator=">=")  # type: ignore[arg-type]


def test_evaluate_foom_thresholds_rejects_invalid_override_values() -> None:
    for bad in (float("nan"), float("inf"), float("-inf"), True, "5"):
        with pytest.raises(ValueError, match="invalid threshold override"):
            evaluate_foom_thresholds({}, thresholds={"min_jev_calls": bad})


def test_evaluate_foom_thresholds_falsifies_on_inf_measured_rate() -> None:
    metrics = {
        "capability_ledger": {"status": "MEASURED", "eligible_live_events": 5},
        "jev_receipts": {"status": "MEASURED", "eligible_call_count": 3},
        "wave_scorecard": {
            "perturbation_pass_rate": math.inf,
            "hook_latency_ms_p50": 10.0,
            "generational_e_value": 25.0,
        },
    }
    res = evaluate_foom_thresholds(metrics)
    assert res["verdict"] == "FALSIFIED"
    check = next(c for c in res["checks"] if c["name"] == "min_perturbation_pass_rate")
    assert check["status"] == "FAIL"


def test_load_sealed_receipts_fails_closed_edges(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    with pytest.raises(ValueError, match="not found"):
        _load_sealed_receipts([missing], strict_sealed=True)

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{bad", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid JSON"):
        _load_sealed_receipts([corrupt], strict_sealed=True)

    non_obj = tmp_path / "list.json"
    non_obj.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        _load_sealed_receipts([non_obj], strict_sealed=True)

    unsealed = tmp_path / "unsealed.json"
    unsealed.write_text(json.dumps({"head_sha": "abc123"}), encoding="utf-8")
    with pytest.raises(ValueError, match="unsealed"):
        _load_sealed_receipts([unsealed], strict_sealed=True)

    sealed_a = tmp_path / "a.json"
    sealed_a.write_text(json.dumps({"sealed": True, "head_sha": "aaa"}), encoding="utf-8")
    with pytest.raises(ValueError, match="HEAD mismatch"):
        _load_sealed_receipts([sealed_a], expected_head_sha="bbb", strict_sealed=True)
