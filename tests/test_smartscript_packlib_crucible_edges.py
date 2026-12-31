"""Behavioral edge-case tests for real_computer_pack_library and depot_v040_crucible."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.depot_v040_crucible import (
    _require_finite_ms,
    _sha256_json,
    format_crucible_report_text,
    run_depot_v040_e2e_crucible,
)
from fractalpus.smartscripts.real_computer_pack_library import (
    REAL_COMPUTER_PACK_IDS,
    build_real_computer_pack_manifest,
    compute_pack_seal_sha256,
    materialize_real_computer_packs,
    validate_canon_law_1_step_purity,
    verify_sealed_pack_manifest,
)


def test_validate_purity_rejects_non_sequence_steps() -> None:
    for bad in ("steps", b"steps", {"step_index": 0}, 123, None):
        ok, violations = validate_canon_law_1_step_purity(bad)  # type: ignore[arg-type]
        assert ok is False
        assert violations


def test_validate_purity_rejects_bad_step_index_and_params_type() -> None:
    bad_steps: list[dict[str, Any]] = [
        {
            "step_index": "not-an-int",
            "step_kind": "desktop",
            "modality": "desktop",
            "action": "click",
            "params": "not-a-dict",
        }
    ]
    ok, violations = validate_canon_law_1_step_purity(bad_steps)
    assert ok is False
    assert any("step_index" in v for v in violations)
    assert any("params must be a dict" in v for v in violations)


@pytest.mark.parametrize("bad_num", [math.nan, math.inf, -math.inf])
def test_validate_purity_rejects_non_finite_params(bad_num: float) -> None:
    steps = [
        {
            "step_index": 0,
            "step_kind": "desktop",
            "modality": "desktop",
            "action": "click",
            "params": {"input_mode": "hardware_input", "delay_s": bad_num},
        }
    ]
    ok, violations = validate_canon_law_1_step_purity(steps)
    assert ok is False
    assert any("non-finite" in v for v in violations)


@pytest.mark.parametrize("bad_num", [math.nan, math.inf, -math.inf])
def test_compute_pack_seal_rejects_non_finite_and_wrong_type(bad_num: float) -> None:
    with pytest.raises(TypeError):
        compute_pack_seal_sha256("not-a-dict")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        compute_pack_seal_sha256({"score": bad_num})


def test_verify_sealed_pack_manifest_fails_closed_on_malformed() -> None:
    ok, reason = verify_sealed_pack_manifest("not-a-dict")  # type: ignore[arg-type]
    assert ok is False
    assert "dict" in reason

    ok, reason = verify_sealed_pack_manifest({"pack_seal_sha256": "   ", "manifest_sha256": "abc"})
    assert ok is False
    assert "pack_seal_sha256" in reason

    ok, reason = verify_sealed_pack_manifest(
        {"pack_seal_sha256": "abc", "manifest_sha256": "def", "bad": math.nan}
    )
    assert ok is False
    assert "sealing" in reason


def test_build_real_computer_pack_manifest_valid_and_invalid() -> None:
    for bad_id in ("", "   ", "nonexistent-pack"):
        with pytest.raises(ValueError):
            build_real_computer_pack_manifest(bad_id)

    for bad_ver in (0, -1, True, 1.5):
        with pytest.raises(ValueError):
            build_real_computer_pack_manifest(REAL_COMPUTER_PACK_IDS[0], version=bad_ver)  # type: ignore[arg-type]

    manifest, source = build_real_computer_pack_manifest(REAL_COMPUTER_PACK_IDS[0], version=1)
    assert manifest.skill_id == REAL_COMPUTER_PACK_IDS[0]
    assert manifest.version == 1
    assert source


def test_materialize_real_computer_packs_validation_and_roundtrip(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        materialize_real_computer_packs("   ")
    with pytest.raises(TypeError):
        materialize_real_computer_packs(tmp_path, overwrite="yes")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        materialize_real_computer_packs(tmp_path, skill_ids="real-computer-creative-studio")
    with pytest.raises(ValueError):
        materialize_real_computer_packs(tmp_path, skill_ids=["   "])

    res = materialize_real_computer_packs(tmp_path, skill_ids=[REAL_COMPUTER_PACK_IDS[0]])
    assert res["materialized"] == [REAL_COMPUTER_PACK_IDS[0]]
    assert REAL_COMPUTER_PACK_IDS[0] in res["sealed_digests"]


@pytest.mark.parametrize("bad_ms", [math.nan, math.inf, -math.inf, -0.1, True, "1.0"])
def test_crucible_require_finite_ms_rejects_bad(bad_ms: Any) -> None:
    with pytest.raises((TypeError, ValueError)):
        _require_finite_ms(bad_ms)


def test_crucible_sha256_json_rejects_nan() -> None:
    with pytest.raises(ValueError):
        _sha256_json({"score": math.nan})


def test_run_crucible_validates_args_and_runs_absent_mode() -> None:
    with pytest.raises(TypeError):
        run_depot_v040_e2e_crucible(sterile_temp="yes")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        run_depot_v040_e2e_crucible(simulate_depot_absent=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        run_depot_v040_e2e_crucible(repo_root="   ")  # type: ignore[arg-type]

    receipt = run_depot_v040_e2e_crucible(simulate_depot_absent=True)
    assert receipt["ok"] is True
    assert math.isfinite(receipt["total_latency_ms"])
    text = format_crucible_report_text(receipt)
    assert "PASS" in text


def test_format_crucible_report_rejects_bad_receipt() -> None:
    with pytest.raises(TypeError):
        format_crucible_report_text("not-a-mapping")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        format_crucible_report_text({"ok": True, "total_latency_ms": math.nan})
    with pytest.raises(ValueError):
        format_crucible_report_text(
            {
                "ok": True,
                "total_latency_ms": 1.0,
                "stages": {"bootstrap": {"status": "ok", "latency_ms": math.inf}},
            }
        )
