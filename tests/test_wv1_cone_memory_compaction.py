"""Behavioral tests for WV-1 (#7308): cone-memory compaction, native parity, and 3-gear salience."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest

from fractalpus.memory import native_cone_bridge as bridge
from fractalpus.memory.cone_compactor import (
    DEFAULT_S2_MODEL_LABEL,
    S0_GEAR_NAME,
    S1_GEAR_NAME,
    S2_GEAR_NAME,
    build_three_gear_salience_plan,
    compact_memory_cone,
    is_entry_expired,
    parse_utc_timestamp,
    score_entry_salience_s0,
)
from fractalpus.memory.native_cone_bridge import (
    FALLBACK_BACKEND,
    NATIVE_BACKEND,
    SCHEMA_VERSION,
    assemble_memory_cone,
    assemble_memory_cone_python,
    fnv1a_64_hex,
)
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0


def _exe_name(stem: str) -> str:
    return f"{stem}.exe" if os.name == "nt" else stem


def test_ttl_pruning_covers_all_expiry_and_ttl_keys() -> None:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    base_ts = parse_utc_timestamp("2026-06-01T11:00:00Z")
    assert base_ts is not None

    cases = [
        {"kind": "repel", "scope": "a.py", "reason": "exp1", "expires_at_utc": "2026-06-01T11:30:00Z"},
        {"kind": "repel", "scope": "b.py", "reason": "exp2", "expiry_utc": "2026-06-01T11:30:00Z"},
        {"kind": "repel", "scope": "c.py", "reason": "exp3", "expires_at": "2026-06-01T11:30:00Z"},
        {"kind": "repel", "scope": "d.py", "reason": "exp4", "expiry": "2026-06-01T11:30:00Z"},
        {"kind": "repel", "scope": "e.py", "reason": "exp5", "deposited_at": base_ts, "ttl_seconds": 1800},
        {"kind": "repel", "scope": "f.py", "reason": "exp6", "deposited_at": base_ts, "ttl_s": 1800},
        {"kind": "repel", "scope": "g.py", "reason": "exp7", "deposited_at": base_ts, "ttl": 1800},
    ]
    for entry in cases:
        assert is_entry_expired(entry, now_utc=now) is True

    active = {
        "kind": "scar",
        "record_id": "p0-active",
        "summary": "P0 guardrail: never leak credentials",
        "severity": "p0",
        "deposited_at": base_ts,
        "ttl": 7200,
    }
    assert is_entry_expired(active, now_utc=now) is False

    res = compact_memory_cone([*cases, active], now_utc=now)
    assert res.receipt.input_entries == 8
    assert res.receipt.expired_pruned == 7
    assert res.receipt.output_entries == 1
    assert res.receipt.critical_retained == 1
    assert res.entries[0]["record_id"] == "p0-active"


def test_dedup_preserves_highest_severity_score_and_recency_under_budget() -> None:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    entries = [
        {
            "kind": "repel",
            "scope": "fractalpus/memory/cone_compactor.py",
            "reason": "Avoid unbounded growth",
            "severity": "low",
            "score": 0.2,
            "updated_at_utc": "2026-06-01T09:00:00Z",
        },
        {
            "kind": "repel",
            "scope": "FRACTALPUS/MEMORY/CONE_COMPACTOR.PY",
            "reason": "avoid unbounded growth!",
            "severity": "high",
            "score": 0.85,
            "updated_at_utc": "2026-06-01T11:50:00Z",
        },
        {
            "kind": "scar",
            "record_id": "p0-keep",
            "summary": "P0 guardrail: retain safety invariants",
            "severity": "p0",
            "score": 1.0,
            "updated_at_utc": "2026-06-01T11:00:00Z",
        },
        {
            "kind": "repel",
            "scope": "fractalpus/misc/verbose.py",
            "reason": "Verbose low-priority note " + ("x" * 200),
            "severity": "low",
            "score": 0.1,
            "updated_at_utc": "2026-05-01T00:00:00Z",
        },
    ]

    res = compact_memory_cone(entries, now_utc=now, max_chars=180)
    assert res.receipt.deduped == 1
    assert res.receipt.critical_retained == 1
    assert res.receipt.budget_trimmed == 1
    assert any("p0-keep" in line for line in res.lines)
    assert any("Avoid unbounded growth" in line or "avoid unbounded growth" in line for line in res.lines)
    assert all("Verbose low-priority note" not in line for line in res.lines)


def test_native_validation_rejects_non_hex_digest_and_invalid_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_MEMORY_CONE_BIN", raising=False)
    s0_bin = tmp_path / "fractalpus-native" / "target" / "release" / _exe_name("memory_cone_s0")
    s0_bin.parent.mkdir(parents=True, exist_ok=True)
    s0_bin.write_bytes(b"fake-bin")

    inputs = {
        "owned_globs": ["fractalpus/memory/*.py"],
        "scars": [],
        "pheromones": [],
        "now_ts": 1000.0,
    }

    bad_digest_payload = {
        "ok": True,
        "schema_version": SCHEMA_VERSION,
        "backend": NATIVE_BACKEND,
        "native_elapsed_ms": 0.5,
        "block": "[Cone Memory]",
        "memory_cone_digest": "NOT-VALID-HEX",
        "ranked_scars": [],
        "ranked_pheromones": [],
    }
    with mock.patch.object(bridge, "_invoke_native_stdin_json", return_value=(bad_digest_payload, None, 0.5)):
        res = assemble_memory_cone(repo_root=tmp_path, **inputs)  # type: ignore[arg-type]
    assert res["used_native"] is False
    assert res["backend"] == FALLBACK_BACKEND
    assert res["fallback_reason"] == "schema_mismatch:memory_cone_digest_invalid_hex"

    bad_receipt_payload = dict(bad_digest_payload)
    bad_receipt_payload["memory_cone_digest"] = fnv1a_64_hex("[Cone Memory]")
    bad_receipt_payload["compaction_receipt"] = {"input_entries": -1}
    with mock.patch.object(bridge, "_invoke_native_stdin_json", return_value=(bad_receipt_payload, None, 0.5)):
        res2 = assemble_memory_cone(repo_root=tmp_path, **inputs)  # type: ignore[arg-type]
    assert res2["used_native"] is False
    assert res2["backend"] == FALLBACK_BACKEND
    assert res2["fallback_reason"] == "schema_mismatch:compaction_receipt_invalid_input_entries"


def test_python_fallback_digest_and_prefer_native_disabled_receipt() -> None:
    res = assemble_memory_cone(
        owned_globs=["fractalpus/memory/*.py"],
        scars=[],
        pheromones=[],
        now_ts=1000.0,
        prefer_native=False,
    )
    py_ref = assemble_memory_cone_python(
        owned_globs=["fractalpus/memory/*.py"],
        scars=[],
        pheromones=[],
        now_ts=1000.0,
    )
    assert res["used_native"] is False
    assert res["backend"] == FALLBACK_BACKEND
    assert res["fallback_reason"] == "prefer_native_disabled"
    assert res["memory_cone_digest"] == py_ref["memory_cone_digest"]
    assert res["memory_cone_digest"] == fnv1a_64_hex(res["block"])
    assert isinstance(res["compaction_receipt"], dict)
    assert set(res["compaction_receipt"].keys()) >= {
        "input_entries",
        "output_entries",
        "expired_pruned",
        "deduped",
        "estimated_tokens_saved",
        "critical_retained",
    }
    # Ensure receipt is JSON-serializable.
    json.dumps(res["compaction_receipt"])


def test_three_gear_salience_plan_routes_s0_s1_jev_and_s2_deepseek() -> None:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    entries = [
        {
            "kind": "scar",
            "record_id": "p0-wall",
            "summary": "P0 guardrail: preserve safety walls",
            "severity": "p0",
            "score": 1.0,
            "updated_at_utc": "2026-06-01T11:55:00Z",
        },
        {
            "kind": "repel",
            "scope": "fractalpus/memory/mid.py",
            "reason": "Ambiguous mid-band entry for calibrated gating",
            "severity": "medium",
            "score": 0.5,
            "updated_at_utc": "2026-06-01T10:00:00Z",
        },
        {
            "kind": "repel",
            "scope": "fractalpus/memory/overflow.py",
            "reason": "Over-budget non-critical entry " + ("z" * 160),
            "severity": "medium",
            "score": 0.4,
            "updated_at_utc": "2026-06-01T08:00:00Z",
        },
    ]

    assert score_entry_salience_s0(entries[0], now_utc=now) == 1.0
    plan = build_three_gear_salience_plan(entries, now_utc=now, max_chars=120)
    assert plan.gears == (S0_GEAR_NAME, S1_GEAR_NAME, S2_GEAR_NAME)
    assert plan.s1_model == MODEL_SLUG_JEV_1_16_0
    assert plan.s2_model == DEFAULT_S2_MODEL_LABEL
    assert len(plan.s0_scores) == 3
    assert 0 not in plan.s1_candidate_indices
    assert 1 in plan.s1_candidate_indices
    assert 2 in plan.s2_candidate_indices
    as_dict = plan.to_dict()
    assert as_dict["gears"] == [S0_GEAR_NAME, S1_GEAR_NAME, S2_GEAR_NAME]
