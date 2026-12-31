"""Behavioral and Python-vs-Blood parity tests for scar_dedup_s0."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.rsi.scar_dedup_bridge import (
    dedup_scars,
    detect_pendulum,
    evaluate_scar_batch,
    fingerprint_scar,
    resolve_scar_dedup_s0_binary,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_scar(
    file: str = "src/core/engine.py",
    symbol: str = "run_step",
    error_signature: str = "ValueError: bad state",
    mast_category: str = "FM-2.1",
) -> dict[str, Any]:
    return {
        "file": file,
        "symbol": symbol,
        "error_signature": error_signature,
        "mast_category": mast_category,
    }


def _assert_batch_invariants(res: dict[str, Any]) -> None:
    required = {
        "ok",
        "backend",
        "used_native",
        "fallback_reason",
        "elapsed_ms",
        "total",
        "novel_count",
        "duplicate_count",
        "resurrection_count",
        "pendulum_count",
        "pendulum_detected",
        "cycle_length",
        "results",
    }
    assert required.issubset(res.keys())
    assert res["ok"] is True
    assert isinstance(res["elapsed_ms"], (int, float))
    assert res["elapsed_ms"] >= 0.0
    assert res["total"] == len(res["results"])
    for item in res["results"]:
        assert {
            "is_duplicate",
            "is_resurrection",
            "pendulum_detected",
            "cycle_length",
            "fingerprint",
            "reason",
        }.issubset(item.keys())
        assert len(item["fingerprint"]) == 32
        assert item["fingerprint"] == item["fingerprint"].lower()


def test_canonical_normalization_and_ascii_lowering() -> None:
    scar_a = {
        "file": "\ufeff  src\\Core\\Engine.PY \t\r\n",
        "symbol": "\ufeff\r\n  Run_Step  ",
        "error_signature": "  ValueError:\t\r\n  Bad   State  ",
        "mast_category": "  FM-2.1  ",
    }
    scar_b = {
        "file": "src/core/engine.py",
        "symbol": "run_step",
        "error_signature": "valueerror: bad state",
        "mast_category": "fm-2.1",
    }
    res_a = fingerprint_scar(scar_a, force_python=True)
    res_b = fingerprint_scar(scar_b, force_python=True)

    assert res_a["ok"] is True
    assert res_a["backend"] == "python_fallback"
    assert res_a["used_native"] is False
    assert res_a["canonical"] == res_b["canonical"]
    assert res_a["fingerprint"] == res_b["fingerprint"]
    assert len(res_a["fingerprint"]) == 32
    assert res_a["canonical"] == (
        "18:src/core/engine.py|8:run_step|21:valueerror: bad state|6:fm-2.1"
    )

    # Non-ASCII characters are preserved verbatim (only ASCII A-Z lowered)
    non_ascii = _make_scar(error_signature="ÉRROR  CafÉ")
    res_na = fingerprint_scar(non_ascii, force_python=True)
    assert "Érror cafÉ" in res_na["canonical"]
    expected_err_bytes = len("Érror cafÉ".encode())
    assert f"{expected_err_bytes}:Érror cafÉ" in res_na["canonical"]


def test_length_prefixing_prevents_boundary_collisions() -> None:
    scar_1 = _make_scar(file="a|b", symbol="c", error_signature="d", mast_category="e")
    scar_2 = _make_scar(file="a", symbol="b|c", error_signature="d", mast_category="e")
    res_1 = fingerprint_scar(scar_1, force_python=True)
    res_2 = fingerprint_scar(scar_2, force_python=True)

    assert res_1["canonical"] != res_2["canonical"]
    assert res_1["fingerprint"] != res_2["fingerprint"]


def test_missing_and_none_fields_default_to_empty() -> None:
    res = fingerprint_scar({"file": "a.py", "symbol": None}, force_python=True)
    assert res["ok"] is True
    assert res["canonical"] == "4:a.py|0:|0:|0:"
    assert len(res["fingerprint"]) == 32


def test_dedup_within_batch_and_against_seen_fingerprints() -> None:
    s1 = _make_scar(file="a.py", symbol="f1", error_signature="err1", mast_category="m1")
    s2 = _make_scar(file="b.py", symbol="f2", error_signature="err2", mast_category="m2")
    s3 = _make_scar(file="c.py", symbol="f3", error_signature="err3", mast_category="m3")
    fp_s3 = fingerprint_scar(s3, force_python=True)["fingerprint"]

    res = dedup_scars(
        [s1, s1, s2, s3],
        seen_fingerprints=[f"\ufeff  {fp_s3.upper()}  "],
        force_python=True,
    )
    _assert_batch_invariants(res)
    assert res["backend"] == "python_fallback"
    assert res["used_native"] is False
    assert res["total"] == 4
    assert res["novel_count"] == 2
    assert res["duplicate_count"] == 2
    assert res["resurrection_count"] == 0
    assert res["pendulum_detected"] is False
    assert [r["is_duplicate"] for r in res["results"]] == [False, True, False, True]
    assert [r["reason"] for r in res["results"]] == [
        "novel",
        "duplicate_scar",
        "novel",
        "duplicate_scar",
    ]


def test_non_resurrection_with_dict_scars_and_raw_fingerprints() -> None:
    resolved_dict = _make_scar(file="old\\path.py", symbol="OldFn", error_signature="boom")
    resolved_raw_scar = _make_scar(file="fixed.py", symbol="done", error_signature="nope")
    resolved_raw_fp = fingerprint_scar(resolved_raw_scar, force_python=True)["fingerprint"]
    novel = _make_scar(file="new.py", symbol="fresh", error_signature="ok")

    res = dedup_scars(
        [
            _make_scar(file="old/path.py", symbol="oldfn", error_signature="BOOM"),
            resolved_raw_scar,
            novel,
        ],
        resolved_scars=[resolved_dict, f"  {resolved_raw_fp.upper()} "],
        force_python=True,
    )
    _assert_batch_invariants(res)
    assert res["resurrection_count"] == 2
    assert res["novel_count"] == 1
    assert [r["is_resurrection"] for r in res["results"]] == [True, True, False]
    assert [r["reason"] for r in res["results"]] == [
        "resurrection_of_resolved_scar",
        "resurrection_of_resolved_scar",
        "novel",
    ]


@pytest.mark.parametrize(
    ("history", "candidate", "expected_detected", "expected_len"),
    [
        (["A", "B", "A"], None, True, 2),
        (["A", "B", "C", "A"], None, True, 3),
        (["A", "B", "A", "B"], None, True, 2),
        (["A", "A", "A"], None, False, 0),
        (["A", "B", "C"], None, False, 0),
        (["A", "B"], "A", True, 2),
        (["A", "B"], None, False, 0),
        ([], None, False, 0),
    ],
)
def test_pendulum_detection_cases(
    history: list[str],
    candidate: str | None,
    expected_detected: bool,
    expected_len: int,
) -> None:
    res = detect_pendulum(history, candidate=candidate, force_python=True)
    assert res["ok"] is True
    assert res["backend"] == "python_fallback"
    assert res["used_native"] is False
    assert res["pendulum_detected"] is expected_detected
    assert res["cycle_length"] == expected_len


def test_evaluate_scar_batch_combined_priority_and_counts() -> None:
    s_a = _make_scar(file="a.py", symbol="fa", error_signature="ea", mast_category="ma")
    s_b = _make_scar(file="b.py", symbol="fb", error_signature="eb", mast_category="mb")
    s_c = _make_scar(file="c.py", symbol="fc", error_signature="ec", mast_category="mc")
    fp_a = fingerprint_scar(s_a, force_python=True)["fingerprint"]
    fp_b = fingerprint_scar(s_b, force_python=True)["fingerprint"]

    # History already has [A, B]; incoming batch is [A, C, B]:
    # - A closes A->B->A (cycle 2), also resurrection -> reason is pendulum_cycle_detected
    # - C is novel (history now [A, B, A, C])
    # - B closes B->A->C->B (cycle 3) -> reason is pendulum_cycle_detected
    res = evaluate_scar_batch(
        [s_a, s_c, s_b],
        resolved_scars=[s_a],
        seen_fingerprints=[fp_a, fp_b],
        history=[s_a, s_b],
        force_python=True,
    )
    _assert_batch_invariants(res)
    assert res["backend"] == "python_fallback"
    assert res["used_native"] is False
    assert res["total"] == 3
    assert res["novel_count"] == 1
    assert res["duplicate_count"] == 2
    assert res["resurrection_count"] == 1
    assert res["pendulum_count"] == 2
    assert res["pendulum_detected"] is True
    assert res["cycle_length"] == 3

    r0, r1, r2 = res["results"]
    assert r0["pendulum_detected"] is True
    assert r0["cycle_length"] == 2
    assert r0["is_resurrection"] is True
    assert r0["is_duplicate"] is True
    assert r0["reason"] == "pendulum_cycle_detected"

    assert r1["pendulum_detected"] is False
    assert r1["is_resurrection"] is False
    assert r1["is_duplicate"] is False
    assert r1["reason"] == "novel"

    assert r2["pendulum_detected"] is True
    assert r2["cycle_length"] == 3
    assert r2["is_duplicate"] is True
    assert r2["reason"] == "pendulum_cycle_detected"


@pytest.mark.skipif(
    resolve_scar_dedup_s0_binary(repo_root=REPO_ROOT) is None,
    reason="scar_dedup_s0 native binary not compiled",
)
def test_paired_python_vs_blood_s0_parity() -> None:
    s_a = _make_scar(file="src\\a.py", symbol="RunA", error_signature="Err   One", mast_category="FM-1")
    s_b = _make_scar(file="src/b.py", symbol="RunB", error_signature="Err\tTwo", mast_category="FM-2")
    s_c = _make_scar(file="src/c.py", symbol="RunC", error_signature="Érr Three", mast_category="FM-3")

    # 1. fingerprint_scar parity
    py_fp = fingerprint_scar(s_a, force_python=True)
    blood_fp = fingerprint_scar(s_a, force_python=False)
    assert blood_fp["backend"] == "native_blood_s0"
    assert blood_fp["used_native"] is True
    assert blood_fp["fingerprint"] == py_fp["fingerprint"]
    assert blood_fp["canonical"] == py_fp["canonical"]

    # 2. detect_pendulum parity
    py_pend = detect_pendulum(["x", "y", "z"], candidate="x", force_python=True)
    blood_pend = detect_pendulum(["x", "y", "z"], candidate="x", force_python=False)
    assert blood_pend["backend"] == "native_blood_s0"
    assert blood_pend["used_native"] is True
    assert blood_pend["pendulum_detected"] == py_pend["pendulum_detected"]
    assert blood_pend["cycle_length"] == py_pend["cycle_length"]

    # 3. dedup_scars parity
    py_dedup = dedup_scars([s_a, s_b, s_a], resolved_scars=[s_b], force_python=True)
    blood_dedup = dedup_scars([s_a, s_b, s_a], resolved_scars=[s_b], force_python=False)
    assert blood_dedup["backend"] == "native_blood_s0"
    assert blood_dedup["used_native"] is True
    for key in (
        "total",
        "novel_count",
        "duplicate_count",
        "resurrection_count",
        "pendulum_count",
        "pendulum_detected",
        "cycle_length",
        "results",
    ):
        assert blood_dedup[key] == py_dedup[key]

    # 4. evaluate_scar_batch parity
    py_batch = evaluate_scar_batch(
        [s_a, s_c, s_b],
        resolved_scars=[s_a],
        seen_fingerprints=[py_fp["fingerprint"]],
        history=[s_a, s_b],
        force_python=True,
    )
    blood_batch = evaluate_scar_batch(
        [s_a, s_c, s_b],
        resolved_scars=[s_a],
        seen_fingerprints=[py_fp["fingerprint"]],
        history=[s_a, s_b],
        force_python=False,
    )
    assert blood_batch["backend"] == "native_blood_s0"
    assert blood_batch["used_native"] is True
    for key in (
        "total",
        "novel_count",
        "duplicate_count",
        "resurrection_count",
        "pendulum_count",
        "pendulum_detected",
        "cycle_length",
        "results",
    ):
        assert blood_batch[key] == py_batch[key]


def test_scar_compiler_distill_wires_scar_dedup_bridge(tmp_path: Path) -> None:
    """Verify live RSI consumer (scar_compiler.distill_cross_shift_scars) calls scar_dedup_bridge."""
    from fractalpus.rsi.scar_compiler import distill_cross_shift_scars

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    receipt = distill_cross_shift_scars(
        tmp_path,
        shift_id="shift-dedup-wire",
        wave_id="wave-test",
        extra_signals=[
            {
                "title": "Duplicate friction signal",
                "severity": "P2",
                "affected_paths": ["src/example.py"],
                "symbol": "run_step",
                "reason": "repeated timeout",
            },
            {
                "title": "Duplicate friction signal",
                "severity": "P2",
                "affected_paths": ["src/example.py"],
                "symbol": "run_step",
                "reason": "repeated timeout",
            },
        ],
        dry_run=True,
    )
    dedup_receipt = receipt.get("dedup_receipt")
    assert isinstance(dedup_receipt, dict)
    assert dedup_receipt["ok"] is True
    assert dedup_receipt["total"] >= 1
    assert dedup_receipt["backend"] in {"native_blood_s0", "python_fallback"}
    assert len(dedup_receipt["results"]) == dedup_receipt["total"]
