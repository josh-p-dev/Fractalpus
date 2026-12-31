"""Behavioral tests for VV-1 (#7067): Friction/Scar-to-Gate Native Blood S0 Cutover."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from fractalpus.epistemic.scar_to_gate_synthesizer import (
    synthesize_scar_to_gate_proposals,
)
from fractalpus.rsi.friction_gate_synthesizer import synthesize_pre_merge_gates
from fractalpus.rsi.scar_compiler import _digest, summarize_scar_s0_receipts


def test_friction_gate_synthesizer_emits_s0_receipts_and_gates(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("FRACTALPUS_SCAR_DEDUP_S0_DISABLE", "1")
    monkeypatch.setenv("FRACTALPUS_SCAR_CLUSTER_S0_DISABLE", "1")

    events_file = tmp_path / "graveyard.jsonl"
    events = [
        {
            "message": "from scripts.helper import foo failed wheel import",
            "mast_tag": "ci_failure",
            "target_globs": ["fractalpus/rsi/friction_gate_synthesizer.py"],
            "timestamp_utc": "2026-12-30T10:00:00Z",
        },
        {
            "message": "from scripts.helper import foo failed wheel import",
            "mast_tag": "ci_failure",
            "target_globs": ["fractalpus/rsi/friction_gate_synthesizer.py"],
            "timestamp_utc": "2026-12-30T11:00:00Z",
        },
    ]
    events_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    payload = synthesize_pre_merge_gates([events_file], min_occurrences=2, current_wave=1)
    assert payload["cluster_count"] == 1
    assert payload["synthesized_count"] == 1
    assert len(payload["gates"]) == 1

    receipts = payload["s0_receipts"]
    assert receipts["dedup"]["backend"] == "python_fallback"
    assert receipts["dedup"]["used_native"] is False
    assert receipts["dedup"]["fallback_reason"] == "disabled_by_env"
    assert receipts["dedup"]["elapsed_ms"] >= 0.0
    assert receipts["dedup"]["duplicate_count"] == 1

    assert receipts["cluster"]["backend"] == "python_fallback"
    assert receipts["cluster"]["used_native"] is False
    assert receipts["cluster"]["fallback_reason"] == "disabled_by_env"
    assert receipts["cluster"]["elapsed_ms"] >= 0.0
    assert receipts["cluster"]["cluster_count"] >= 1

    assert receipts["digest"]["backend"] in {"native_blood_s0", "python_fallback"}
    assert receipts["digest"]["elapsed_ms"] >= 0.0
    if not receipts["digest"]["used_native"]:
        assert receipts["digest"]["fallback_reason"]


def test_scar_compiler_s0_receipts_and_digest_parity(monkeypatch) -> None:
    monkeypatch.setenv("FRACTALPUS_SCAR_DEDUP_S0_DISABLE", "1")
    monkeypatch.setenv("FRACTALPUS_SCAR_CLUSTER_S0_DISABLE", "1")

    expected = hashlib.sha256(json.dumps(["a", 1], sort_keys=True).encode()).hexdigest()
    assert _digest("a", 1) == expected

    scars = [
        {
            "id": "s1",
            "file": "fractalpus/rsi/scar_compiler.py",
            "symbol": "compile_scars",
            "error_signature": "error: missing creationflags on windows",
            "mast_category": "ci_failure",
        },
        {
            "id": "s2",
            "file": "fractalpus/rsi/scar_compiler.py",
            "symbol": "compile_scars",
            "error_signature": "error: missing creationflags on windows",
            "mast_category": "ci_failure",
        },
    ]
    receipts = summarize_scar_s0_receipts(scars)
    assert receipts["dedup"]["backend"] == "python_fallback"
    assert receipts["dedup"]["used_native"] is False
    assert receipts["dedup"]["fallback_reason"] == "disabled_by_env"
    assert receipts["dedup"]["total"] == 2
    assert receipts["dedup"]["duplicate_count"] == 1
    assert receipts["cluster"]["cluster_count"] == 1
    assert receipts["digest"]["elapsed_ms"] >= 0.0
    assert len(receipts["digest"]["sha256"]) == 64


def test_epistemic_scar_to_gate_emits_s0_receipts(monkeypatch) -> None:
    monkeypatch.setenv("FRACTALPUS_SCAR_DEDUP_S0_DISABLE", "1")
    monkeypatch.setenv("FRACTALPUS_SCAR_CLUSTER_S0_DISABLE", "1")

    scars = [
        {
            "scar_id": "scar-1",
            "text": "Windows console window flash missing CREATE_NO_WINDOW in fractalpus/cli.py",
            "severity": "P1",
            "hit_count": 3,
        },
        {
            "scar_id": "scar-2",
            "text": "Windows console window flash missing CREATE_NO_WINDOW in fractalpus/bus/cli.py",
            "severity": "P1",
            "hit_count": 2,
        },
    ]
    report = synthesize_scar_to_gate_proposals(scars, min_hits=2)
    assert len(report.proposals) == 1
    assert report.proposals[0].family_id == "console_window_leak"

    data = report.to_dict()
    assert "s0_receipts" in data
    receipts = data["s0_receipts"]
    assert receipts["dedup"]["backend"] == "python_fallback"
    assert receipts["dedup"]["used_native"] is False
    assert receipts["dedup"]["fallback_reason"] == "disabled_by_env"
    assert receipts["dedup"]["elapsed_ms"] >= 0.0
    assert receipts["cluster"]["backend"] == "python_fallback"
    assert receipts["cluster"]["elapsed_ms"] >= 0.0
    assert receipts["digest"]["elapsed_ms"] >= 0.0
