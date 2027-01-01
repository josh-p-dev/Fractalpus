"""Behavioral parity, fail-closed verification, and telemetry tests for ZX-1 #7906.

Covers real runtime wiring of:
- YK-1 ``conflict_cone_s0`` ``cone_overlap_matrix`` in ``fractalpus.memory.native_cone_bridge``
- YK-2 ``scar_dedup_s0`` ``scar_signature`` in ``fractalpus.rsi.scar_dedup_bridge``
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.memory import native_cone_bridge as cone_bridge
from fractalpus.rsi import scar_dedup_bridge as scar_bridge

_TELEMETRY_KEYS = (
    "elapsed_ms",
    "backend",
    "used_native",
    "parity_checked",
    "parity_ok",
    "parity_mismatch_fields",
    "mismatch_reason",
    "binary_sha256",
    "fallback_reason",
)


def _assert_telemetry_receipt(result: dict[str, Any]) -> None:
    for key in _TELEMETRY_KEYS:
        assert key in result, f"missing telemetry receipt key: {key}"
    assert isinstance(result["elapsed_ms"], float)
    assert result["elapsed_ms"] >= 0.0
    assert isinstance(result["used_native"], bool)
    assert isinstance(result["parity_checked"], bool)
    assert isinstance(result["parity_mismatch_fields"], list)


def test_yk1_cone_overlap_matrix_python_reference_and_telemetry() -> None:
    lanes = [
        {"lane": "lane_b", "matched_files": ["src/shared.py", "src/b.py"]},
        {"lane": "lane_a", "matched_files": ["src/shared.py", "src/a.py"]},
    ]
    res = cone_bridge.build_cone_overlap_matrix(
        lanes=lanes,
        reverse_edges=[],
        max_depth=2,
        prefer_native=False,
    )
    assert res["ok"] is True
    assert res["backend"] == cone_bridge.FALLBACK_BACKEND
    assert res["used_native"] is False
    assert res["fallback_reason"] == "prefer_native_disabled"
    assert res["lane_names"] == ["lane_a", "lane_b"]
    assert res["direct_overlap_pairs"] == 1
    assert res["symbol_edge_pairs"] == 0
    assert res["disjoint_all"] is False
    assert res["symmetric"] is True
    _assert_telemetry_receipt(res)


def test_yk1_resolve_conflict_cone_s0_bin_env_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_bin = tmp_path / "conflict_cone_s0_stub"
    fake_bin.write_bytes(b"stub")
    monkeypatch.setenv("FRACTALPUS_CONFLICT_CONE_S0_BIN", str(fake_bin))
    assert cone_bridge.resolve_conflict_cone_s0_bin() == fake_bin


def test_yk1_parity_match_and_fail_closed_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_bin = tmp_path / "conflict_cone_s0_stub"
    fake_bin.write_bytes(b"stub")
    lanes = [
        {"lane": "alpha", "matched_files": ["src/a.py"]},
        {"lane": "beta", "matched_files": ["src/a.py", "src/b.py"]},
    ]
    ref = cone_bridge.build_cone_overlap_matrix_python(lanes=lanes, max_depth=1)
    good_native = {
        **ref,
        "backend": cone_bridge.CONFLICT_CONE_NATIVE_BACKEND,
    }

    monkeypatch.setattr(
        cone_bridge,
        "_invoke_native_stdin_json",
        lambda *_args, **_kwargs: (good_native, None, 0.25),
    )
    ok_res = cone_bridge.build_cone_overlap_matrix(
        lanes=lanes,
        max_depth=1,
        native_bin=fake_bin,
        verify_parity=True,
        fail_closed=True,
    )
    assert ok_res["ok"] is True
    assert ok_res["used_native"] is True
    assert ok_res["parity_checked"] is True
    assert ok_res["parity_ok"] is True
    assert ok_res["parity_mismatch_fields"] == []
    assert ok_res["mismatch_reason"] is None
    assert isinstance(ok_res["binary_sha256"], str)
    _assert_telemetry_receipt(ok_res)

    divergent_native = {**good_native, "direct_overlap_pairs": 99}
    monkeypatch.setattr(
        cone_bridge,
        "_invoke_native_stdin_json",
        lambda *_args, **_kwargs: (divergent_native, None, 0.25),
    )
    with pytest.raises(cone_bridge.ConflictConeParityError):
        cone_bridge.build_cone_overlap_matrix(
            lanes=lanes,
            max_depth=1,
            native_bin=fake_bin,
            verify_parity=True,
            fail_closed=True,
        )

    mismatch_res = cone_bridge.build_cone_overlap_matrix(
        lanes=lanes,
        max_depth=1,
        native_bin=fake_bin,
        verify_parity=True,
        fail_closed=False,
    )
    assert mismatch_res["ok"] is False
    assert mismatch_res["parity_checked"] is True
    assert mismatch_res["parity_ok"] is False
    assert "direct_overlap_pairs" in mismatch_res["parity_mismatch_fields"]
    _assert_telemetry_receipt(mismatch_res)


def test_yk1_fail_closed_native_error_raises(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_bin = tmp_path / "conflict_cone_s0_stub"
    fake_bin.write_bytes(b"stub")
    monkeypatch.setattr(
        cone_bridge,
        "_invoke_native_stdin_json",
        lambda *_args, **_kwargs: (None, "malformed_json", 0.1),
    )
    with pytest.raises(cone_bridge.ConflictConeParityError):
        cone_bridge.build_cone_overlap_matrix(
            lanes=[{"lane": "alpha", "matched_files": ["src/a.py"]}],
            native_bin=fake_bin,
            fail_closed=True,
        )


def test_yk2_scar_signature_python_reference_and_telemetry() -> None:
    scars = [
        {
            "file": "\ufeffSrc\\Core\\Engine.Blood",
            "symbol": " Run_Step ",
            "error_signature": "  Error:\tTimeout\r\n  after   5s  ",
            "mast_category": "Timeout",
        },
        {
            "file": "src/core/engine.blood",
            "symbol": "run_step",
            "error_signature": "error: timeout after 5s",
            "mast_category": "timeout",
        },
        {"file": "", "symbol": "", "error_signature": "", "mast_category": ""},
    ]
    res = scar_bridge.dedup_scar_signatures(scars, force_python=True)
    assert res["ok"] is True
    assert res["backend"] == "python_fallback"
    assert res["used_native"] is False
    assert res["fallback_reason"] == "force_python"
    assert res["total"] == 3
    assert res["unique_count"] == 1
    assert res["duplicate_count"] == 1
    assert res["empty_count"] == 1
    _assert_telemetry_receipt(res)


def test_yk2_parity_match_and_fail_closed_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_bin = tmp_path / "scar_dedup_s0_stub"
    fake_bin.write_bytes(b"stub")
    scars = [
        {
            "file": "src/a.py",
            "symbol": "run",
            "error_signature": "boom",
            "mast_category": "runtime",
        },
        {
            "file": "src/a.py",
            "symbol": "run",
            "error_signature": "boom",
            "mast_category": "runtime",
        },
    ]
    ref = scar_bridge.dedup_scar_signatures_python(scars)
    good_native = {**ref, "backend": "native_blood_s0"}

    monkeypatch.setattr(
        scar_bridge,
        "_invoke_native",
        lambda *_args, **_kwargs: (good_native, None),
    )
    ok_res = scar_bridge.dedup_scar_signatures(
        scars,
        binary_path=fake_bin,
        verify_parity=True,
        fail_closed=True,
    )
    assert ok_res["ok"] is True
    assert ok_res["used_native"] is True
    assert ok_res["parity_checked"] is True
    assert ok_res["parity_ok"] is True
    assert ok_res["parity_mismatch_fields"] == []
    assert isinstance(ok_res["binary_sha256"], str)
    _assert_telemetry_receipt(ok_res)

    divergent_native = {**good_native, "duplicate_count": 7}
    monkeypatch.setattr(
        scar_bridge,
        "_invoke_native",
        lambda *_args, **_kwargs: (divergent_native, None),
    )
    with pytest.raises(scar_bridge.ScarDedupParityError):
        scar_bridge.dedup_scar_signatures(
            scars,
            binary_path=fake_bin,
            verify_parity=True,
            fail_closed=True,
        )

    mismatch_res = scar_bridge.dedup_scar_signatures(
        scars,
        binary_path=fake_bin,
        verify_parity=True,
        fail_closed=False,
    )
    assert mismatch_res["ok"] is False
    assert mismatch_res["parity_checked"] is True
    assert mismatch_res["parity_ok"] is False
    assert "duplicate_count" in mismatch_res["parity_mismatch_fields"]
    _assert_telemetry_receipt(mismatch_res)


def test_backwards_compatibility_existing_apis() -> None:
    cone_res = cone_bridge.assemble_memory_cone_python(
        owned_globs=["src/*"],
        scars=[],
        pheromones=[],
        now_ts=100.0,
    )
    assert cone_res["ok"] is True
    assert len(cone_bridge.fnv1a_64_hex("hello")) == 16

    fp_res = scar_bridge.fingerprint_scar(
        {"file": "src/a.py", "symbol": "f", "error_signature": "err", "mast_category": "cat"},
        force_python=True,
    )
    assert fp_res["ok"] is True
    assert len(fp_res["fingerprint"]) == 32

    dedup_res = scar_bridge.dedup_scars([], force_python=True)
    assert dedup_res["ok"] is True
    pend_res = scar_bridge.detect_pendulum(["a", "b", "a"], force_python=True)
    assert pend_res["pendulum_detected"] is True
