"""Real behavioral edge-case tests for downstream_transfer_gate and effective_work."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus import downstream_transfer_gate as dtg
from fractalpus import effective_work as ew

# ---------------------------------------------------------------------------
# downstream_transfer_gate.py fail-closed edge cases
# ---------------------------------------------------------------------------


def test_parse_major_version_rejects_malformed_suffixes() -> None:
    assert dtg._parse_major_version("5.1.2") == 5
    assert dtg._parse_major_version("v5.0.0-alpha.1") == 5
    assert dtg._parse_major_version("v5.0.0+build.42") == 5
    assert dtg._parse_major_version("v5oops") is None
    assert dtg._parse_major_version("5abc.1") is None
    assert dtg._parse_major_version("") is None
    assert dtg._parse_major_version(None) is None


@pytest.mark.parametrize("bad_major", [True, False, 0, -1, "5", 5.0])
def test_verify_downstream_v5_upgrade_parity_rejects_invalid_expected_major(
    tmp_path: Path,
    bad_major: object,
) -> None:
    res = dtg.verify_downstream_v5_upgrade_parity(
        tmp_path,
        expected_major=bad_major,  # type: ignore[arg-type]
    )
    assert res["ok"] is False
    assert "Invalid expected_major" in res["detail"]


def test_verify_downstream_v5_upgrade_parity_rejects_non_object_json_metadata(
    tmp_path: Path,
) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    (ops / "fractalpus.json").write_text(json.dumps(["not", "an", "object"]), encoding="utf-8")

    res = dtg.verify_downstream_v5_upgrade_parity(tmp_path, expected_major=5)
    assert res["ok"] is False
    assert "expected JSON object" in res["detail"]


def test_verify_downstream_v5_upgrade_parity_rejects_malformed_downstream_version(
    tmp_path: Path,
) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    (ops / "fractalpus.json").write_text(
        json.dumps({"version": "v5broken"}),
        encoding="utf-8",
    )

    res = dtg.verify_downstream_v5_upgrade_parity(tmp_path, expected_major=5)
    assert res["ok"] is False
    assert "does not satisfy major >= 5" in res["detail"]


def test_run_downstream_repo_mission_dogfood_elapsed_ms_is_finite(
    tmp_path: Path,
) -> None:
    res = dtg.run_downstream_repo_mission_dogfood(tmp_path, run_tests=False)
    assert isinstance(res["elapsed_ms"], float)
    assert math.isfinite(res["elapsed_ms"])
    assert res["elapsed_ms"] >= 0.0
    assert res["ok"] is False


# ---------------------------------------------------------------------------
# effective_work.py fail-closed edge cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_max_bytes", [True, False, 0, -100, 1.5, "100"])
def test_rotate_ledger_if_needed_rejects_invalid_max_bytes(
    tmp_path: Path,
    bad_max_bytes: object,
) -> None:
    ledger = tmp_path / "capability_ledger.jsonl"
    ledger.write_text('{"ok": true}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="max_bytes"):
        ew.rotate_ledger_if_needed(ledger, max_bytes=bad_max_bytes)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_val", [True, False, -1, 1.5, float("nan"), float("inf")])
def test_classify_organ_utilization_rejects_bool_negative_and_non_int(
    bad_val: object,
) -> None:
    with pytest.raises(ValueError, match="invoked"):
        ew.classify_organ_utilization(invoked=bad_val, effective=0)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="effective"):
        ew.classify_organ_utilization(invoked=1, effective=bad_val)  # type: ignore[arg-type]


def test_classify_organ_utilization_valid_states() -> None:
    assert ew.classify_organ_utilization(invoked=0, effective=0)["status"] == ew.STATUS_UNREALIZED_POTENTIAL
    assert ew.classify_organ_utilization(invoked=2, effective=0)["status"] == ew.STATUS_ACTIVE_LOW_EFFECT
    assert ew.classify_organ_utilization(invoked=2, effective=1)["status"] == ew.STATUS_ACTIVE_EFFECTIVE


@pytest.mark.parametrize("bad_val", [True, False, -1, float("nan"), float("inf")])
def test_is_eligible_for_comparative_retirement_rejects_invalid_counts(
    bad_val: object,
) -> None:
    with pytest.raises(ValueError):
        ew.is_eligible_for_comparative_retirement(
            invoked=bad_val,  # type: ignore[arg-type]
            effective=0,
            observation_waves=2,
        )
    with pytest.raises(ValueError):
        ew.is_eligible_for_comparative_retirement(
            invoked=3,
            effective=0,
            observation_waves=bad_val,  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        ew.is_eligible_for_comparative_retirement(
            invoked=3,
            effective=0,
            observation_waves=2,
            min_fair_eval_invocations=bad_val,  # type: ignore[arg-type]
        )


def test_has_crash_evidence_treats_nan_and_inf_as_crash_fail_closed() -> None:
    assert ew._has_crash_evidence([{"crash_count": float("nan")}]) is True
    assert ew._has_crash_evidence([{"crashes": float("inf")}]) is True
    assert ew._has_crash_evidence([{"exit_code": float("nan")}]) is True
    assert ew._has_crash_evidence([{"exit_code": float("-inf")}]) is True
    assert ew._has_crash_evidence([{"crash_count": 0, "exit_code": 0}]) is False
    assert ew._has_crash_evidence([{"crash_count": True, "exit_code": False}]) is False


def test_has_positive_operational_credit_rejects_bool_and_non_finite() -> None:
    assert ew.has_positive_operational_credit(1.0) is True
    assert ew.has_positive_operational_credit(0.0) is False
    assert ew.has_positive_operational_credit(-1.0) is False
    assert ew.has_positive_operational_credit(True) is False
    assert ew.has_positive_operational_credit(float("nan")) is False
    assert ew.has_positive_operational_credit(float("inf")) is False


def test_compute_canonical_effectiveness_join_counts_malformed_rows() -> None:
    rows = [
        "not-a-mapping",
        123,
        None,
        {
            "capability_id": "cap_a",
            "state": "invoked",
            "execution_id": "exec-1",
            "provenance": "live_execution",
        },
        {
            "capability_id": "cap_a",
            "state": "effective",
            "execution_id": "exec-1",
            "provenance": "live_execution",
        },
    ]
    res = ew.compute_canonical_effectiveness_join(rows)  # type: ignore[arg-type]
    assert res["malformed_rows_rejected"] == 3
    assert res["invoked_count"] == 1
    assert res["effective_count"] == 1
    assert res["effective_ratio"] == 1.0
