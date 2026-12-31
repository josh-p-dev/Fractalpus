"""Behavioral regression tests for CWD sys.path[0] shadowing guard and gen ID normalization."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.crucibles.rsi_60m_compounding_proof import (
    _build_live_activation_evidence,
    _normalize_generation_id,
    detect_import_shadowing,
    evaluate_existing_proof,
    run_live_proof_crucible,
)


def test_detect_import_shadowing_flags_local_checkout(tmp_path: Path) -> None:
    mod = tmp_path / "fractalpus" / "crucibles" / "rsi_60m_compounding_proof.py"
    mod.parent.mkdir(parents=True)
    mod.write_text("# stub\n", encoding="utf-8")

    info = detect_import_shadowing(
        repo_root=tmp_path,
        module_file=mod,
        sys_path=[str(tmp_path)],
    )
    assert info["cwd_shadowing"] is True
    assert info["in_site_packages"] is False
    assert info["imported_module_file"] == str(mod.resolve())
    assert isinstance(info["installed_version"], str)
    assert "shadowing detected" in info["warning"]


def test_detect_import_shadowing_clean_site_packages(tmp_path: Path) -> None:
    mod = tmp_path / "venv" / "lib" / "site-packages" / "fractalpus" / "crucibles" / "rsi_60m_compounding_proof.py"
    mod.parent.mkdir(parents=True)
    mod.write_text("# stub\n", encoding="utf-8")

    info = detect_import_shadowing(
        repo_root=tmp_path,
        module_file=mod,
        sys_path=[str(tmp_path)],
    )
    assert info["cwd_shadowing"] is False
    assert info["in_site_packages"] is True
    assert info["warning"] == ""
    assert info["imported_module_file"] == str(mod.resolve())


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (79, 79),
        ("79", 79),
        ("  79  ", 79),
        (0, 0),
        ("0", 0),
        ("gen-42", "gen-42"),
        (True, None),
        (False, None),
        (-1, None),
        ("-5", None),
        ("", None),
        ("   ", None),
        (None, None),
        (3.14, None),
    ],
)
def test_normalize_generation_id_handles_int_str_bool_negative_invalid(
    raw: object,
    expected: int | str | None,
) -> None:
    assert _normalize_generation_id(raw) == expected


def test_build_live_activation_evidence_normalizes_generation_ids() -> None:
    act = _build_live_activation_evidence(
        mcp_live={"loaded_generation": "79", "target_generation": "79"},
        upgrade_epoch={"upgrade_epoch": 79},
    )
    assert act["target_generation"] == 79
    assert act["loaded_generation"] == 79
    assert isinstance(act["target_generation"], int)
    assert isinstance(act["loaded_generation"], int)

    act_invalid = _build_live_activation_evidence(
        mcp_live={"loaded_generation": True, "target_generation": -3},
        upgrade_epoch={"upgrade_epoch": False},
    )
    assert act_invalid["target_generation"] is None
    assert act_invalid["loaded_generation"] is None


def test_evaluate_and_run_record_import_provenance_telemetry(tmp_path: Path) -> None:
    evidence_path = tmp_path / "evidence.json"
    evidence_path.write_text(json.dumps({"run_id": "r1"}), encoding="utf-8")

    receipt_eval = evaluate_existing_proof(
        tmp_path,
        evidence_path=evidence_path,
        write_receipts=False,
    )
    assert "imported_module_file" in receipt_eval
    assert "installed_version" in receipt_eval
    assert isinstance(receipt_eval["import_provenance"], dict)
    assert receipt_eval["import_provenance"]["imported_module_file"] == receipt_eval["imported_module_file"]

    clock = {"now": 0.0}
    receipt_live = run_live_proof_crucible(
        tmp_path,
        window_minutes=0.0,
        sleep_fn=lambda _s: None,
        monotonic_fn=lambda: clock["now"],
        run_tier1_fn=lambda _r: {"ok": True, "elapsed_ms": 10.0},
        run_tier2_fn=lambda _r: {"ok": True, "popup_count": 0},
        write_receipts=False,
    )
    assert "imported_module_file" in receipt_live
    assert "installed_version" in receipt_live
    assert isinstance(receipt_live["import_provenance"], dict)
