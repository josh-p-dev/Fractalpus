"""Behavioral tests for VW-3 (#7075): default-ON native_cone_bridge cutover & fallback ratio audit."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest import mock

import pytest

from fractalpus.memory import native_cone_bridge as bridge
from fractalpus.memory.cone_compactor import compact_cone_records
from fractalpus.memory.native_cone_bridge import (
    FALLBACK_BACKEND,
    NATIVE_BACKEND,
    SCHEMA_VERSION,
    assemble_memory_cone,
    resolve_memory_cone_native_bin,
)
from fractalpus.native_cutover.dispatcher import emit_native_dispatch_ledger
from fractalpus.telemetry.blood_conversion_audit import (
    audit_blood_conversion,
    summarize_blood_s0_conversion,
)
from fractalpus.telemetry.compounding_scorecard import (
    format_compounding_blood_digest_markdown,
)


def _exe_name(stem: str) -> str:
    return f"{stem}.exe" if os.name == "nt" else stem


def _sample_inputs() -> dict[str, object]:
    return {
        "owned_globs": ["fractalpus/memory/**/*.py"],
        "scars": [
            {
                "record_id": "scar-1",
                "summary": "Keep native bridge hot path allocation-light.",
                "score": 0.9,
                "scope": "fractalpus/memory/native_cone_bridge.py",
                "trust_tier": "receipt_verified",
            }
        ],
        "pheromones": [
            {
                "key": "ph-1",
                "scope": "fractalpus/memory/native_cone_bridge.py",
                "kind": "repel",
                "summary": "Avoid regex reparsing on native output.",
                "strength": 1.0,
                "deposited_at": 990.0,
                "ttl_s": 60.0,
            }
        ],
        "now_ts": 1_000.0,
        "decay_rate": 0.05,
        "max_chars": 4096,
        "top_k": 5,
    }


def _fake_native_response(block: str = "[Cone Memory]\n[scar:scar-1] ok") -> str:
    return json.dumps(
        {
            "ok": True,
            "schema_version": SCHEMA_VERSION,
            "backend": NATIVE_BACKEND,
            "native_elapsed_ms": 0.42,
            "block": block,
            "memory_cone_digest": "0123456789abcdef",
            "ranked_scars": [{"record_id": "scar-1", "summary": "ok", "score": 0.9}],
            "ranked_pheromones": [],
        }
    )


def test_resolve_prefers_memory_cone_s0_default_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRACTALPUS_MEMORY_CONE_BIN", raising=False)
    s0_crate_bin = (
        tmp_path
        / "fractalpus-native"
        / "memory_cone_s0"
        / "target"
        / "release"
        / _exe_name("memory_cone_s0")
    )
    ws_bin = tmp_path / "fractalpus-native" / "target" / "release" / _exe_name("memory_cone_s0")
    legacy_bin = tmp_path / "native" / "memory_cone" / "target" / "release" / _exe_name("memory_cone")

    for path in (ws_bin, legacy_bin):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"bin")

    # Workspace binary beats legacy binary.
    assert resolve_memory_cone_native_bin(repo_root=tmp_path) == ws_bin

    # Crate-local memory_cone_s0 binary beats workspace binary.
    s0_crate_bin.parent.mkdir(parents=True, exist_ok=True)
    s0_crate_bin.write_bytes(b"s0")
    assert resolve_memory_cone_native_bin(repo_root=tmp_path) == s0_crate_bin


def test_assemble_routes_native_skips_python_reparse_and_caches_sha(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_MEMORY_CONE_BIN", raising=False)
    s0_bin = tmp_path / "fractalpus-native" / "target" / "release" / _exe_name("memory_cone_s0")
    s0_bin.parent.mkdir(parents=True, exist_ok=True)
    s0_bin.write_bytes(b"fake-native-binary-payload")
    bridge._BIN_SHA256_CACHE.clear()

    inputs = _sample_inputs()
    with (
        mock.patch.object(
            bridge,
            "_invoke_native_stdin_json",
            return_value=(json.loads(_fake_native_response()), None, 0.8),
        ) as invoke_mock,
        mock.patch.object(
            bridge,
            "compact_memory_cone",
            side_effect=AssertionError("compact_memory_cone must not run on native hot path when max_tokens is None"),
        ),
        mock.patch.object(Path, "open", wraps=Path.open) as open_mock,
    ):
        res1 = assemble_memory_cone(repo_root=tmp_path, **inputs)  # type: ignore[arg-type]
        res2 = assemble_memory_cone(repo_root=tmp_path, **inputs)  # type: ignore[arg-type]

    assert invoke_mock.call_count == 2
    assert res1["used_native"] is True
    assert res1["backend"] == NATIVE_BACKEND
    assert res1["binary_path"] == str(s0_bin)
    assert res1["binary_sha256"] == res2["binary_sha256"]
    assert res1["compaction_receipt"]["input_entries"] == 1
    assert res1["compaction_receipt"]["output_entries"] == 1
    # Binary file read once for SHA-256, then served from cache.
    bin_opens = [call for call in open_mock.call_args_list if call.args and str(s0_bin) in str(call.args[0])]
    assert len(bin_opens) <= 1


def test_assemble_fail_open_fallback_when_native_absent_or_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_MEMORY_CONE_BIN", raising=False)
    inputs = _sample_inputs()

    absent = assemble_memory_cone(repo_root=tmp_path, **inputs)  # type: ignore[arg-type]
    assert absent["used_native"] is False
    assert absent["backend"] == FALLBACK_BACKEND
    assert absent["fallback_reason"] == "binary_not_found"
    assert absent["ok"] is True

    s0_bin = tmp_path / "fractalpus-native" / "target" / "release" / _exe_name("memory_cone_s0")
    s0_bin.parent.mkdir(parents=True, exist_ok=True)
    s0_bin.write_bytes(b"fake")
    with mock.patch.object(bridge, "_invoke_native_stdin_json", return_value=(None, "malformed_json", 1.2)):
        bad = assemble_memory_cone(repo_root=tmp_path, **inputs)  # type: ignore[arg-type]
    assert bad["used_native"] is False
    assert bad["backend"] == FALLBACK_BACKEND
    assert bad["fallback_reason"] == "malformed_json"
    assert bad["ok"] is True


def test_empty_compact_cone_records_fast_path() -> None:
    res = compact_cone_records(scars=[], pheromones=[], now_ts=100.0)
    assert res.scars == []
    assert res.pheromones == []
    assert res.receipt.input_entries == 0
    assert res.receipt.output_entries == 0
    assert res.receipt.expired_pruned == 0
    assert res.receipt.deduped == 0


def test_fallback_ratio_audit_honest_measured_vs_unmeasured(tmp_path: Path) -> None:
    # 1. Absent ledger -> explicitly unmeasured (None), never fabricated 0.0.
    empty_report = audit_blood_conversion(tmp_path, ledger_path=tmp_path / "missing.jsonl")
    assert empty_report["summary"]["python_fallback_ratio"] is None
    assert empty_report["summary"]["fallback_ratio_status"] == "unmeasured"
    empty_summary = summarize_blood_s0_conversion(empty_report)
    assert empty_summary["python_fallback_ratio"] is None
    assert empty_summary["fallback_ratio_status"] == "unmeasured"
    md_empty = format_compounding_blood_digest_markdown({"blood_s0": empty_summary})
    assert "unmeasured (missing)" in md_empty

    # 2. Mixed real native + genuine fallback events -> exact ratio.
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"
    for _ in range(3):
        emit_native_dispatch_ledger(
            ledger,
            domain="memory_cone_s0",
            used_native=True,
            elapsed_ms=1.5,
            python_baseline_ms=12.0,
        )
    emit_native_dispatch_ledger(
        ledger,
        domain="memory_cone_s0",
        used_native=False,
        elapsed_ms=12.0,
        fallback_reason="binary_not_found",
    )

    report = audit_blood_conversion(tmp_path, ledger_path=ledger, max_fallback_rate=0.5)
    assert report["summary"]["total_calls"] == 4
    assert report["summary"]["total_native_calls"] == 3
    assert report["summary"]["total_fallback_calls"] == 1
    assert report["summary"]["python_fallback_ratio"] == 0.25
    assert report["summary"]["fallback_ratio_status"] == "measured"

    summary = summarize_blood_s0_conversion(report)
    assert summary["python_fallback_ratio"] == 0.25
    assert summary["active_native_hit_rate"] == 0.75
    assert summary["fallback_ratio_status"] == "measured"
    md = format_compounding_blood_digest_markdown({"blood_s0": summary})
    assert "0.25 (measured)" in md
