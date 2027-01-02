"""Regression tests for SING-19B (#9810): fast vitals cache & parallelism."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from scripts import org_vitals


def test_cached_static_vital_hits_with_graveyard_and_invalidates_on_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cache must hit when .ops/graveyard.jsonl exists and invalidate on write."""
    monkeypatch.setenv("FRACTALPUS_TMP_DIR", str(tmp_path / "cache"))
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    graveyard = ops_dir / "graveyard.jsonl"
    graveyard.write_text('{"id":"scar-1"}\n', encoding="utf-8")
    source_file = tmp_path / "guard.py"
    source_file.write_text("VALUE = 1\n", encoding="utf-8")

    calls = 0

    def compute() -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {"status": "healthy", "run": calls}

    first = org_vitals._cached_static_vital(
        "guards",
        compute,
        lambda: [source_file],
        tmp_path,
        stat_inputs=lambda: [graveyard],
        ttl_seconds=60.0,
    )
    second = org_vitals._cached_static_vital(
        "guards",
        compute,
        lambda: [source_file],
        tmp_path,
        stat_inputs=lambda: [graveyard],
        ttl_seconds=60.0,
    )
    assert first["status"] == "healthy"
    assert first.get("cached") is not True
    assert second["cached"] is True
    assert calls == 1

    # Write a new scar line and bump mtime defensively to avoid coarse FS ticks.
    graveyard.write_text('{"id":"scar-1"}\n{"id":"scar-2"}\n', encoding="utf-8")
    st = graveyard.stat()
    os.utime(graveyard, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    third = org_vitals._cached_static_vital(
        "guards",
        compute,
        lambda: [source_file],
        tmp_path,
        stat_inputs=lambda: [graveyard],
        ttl_seconds=60.0,
    )
    assert third.get("cached") is not True
    assert third["run"] == 2
    assert calls == 2


def test_cached_static_vital_invalidates_on_ttl_rollover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bounded TTL bucket must expire cached results without file writes."""
    monkeypatch.setenv("FRACTALPUS_TMP_DIR", str(tmp_path / "cache"))
    source_file = tmp_path / "guard.py"
    source_file.write_text("VALUE = 1\n", encoding="utf-8")
    now = [1_700_000_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])

    calls = 0

    def compute() -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {"status": "healthy", "run": calls}

    first = org_vitals._cached_static_vital(
        "guards_ttl", compute, lambda: [source_file], tmp_path, ttl_seconds=60.0
    )
    now[0] += 10.0
    second = org_vitals._cached_static_vital(
        "guards_ttl", compute, lambda: [source_file], tmp_path, ttl_seconds=60.0
    )
    now[0] += 60.0
    third = org_vitals._cached_static_vital(
        "guards_ttl", compute, lambda: [source_file], tmp_path, ttl_seconds=60.0
    )

    assert first.get("cached") is not True
    assert second["cached"] is True
    assert third.get("cached") is not True
    assert calls == 2


def test_run_fast_vitals_schema_parallel_and_live_speed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live unmocked run_fast_vitals must meet schema, zero-timeout, and latency SLAs."""
    repo_root = Path(__file__).resolve().parent.parent
    monkeypatch.setenv("FRACTALPUS_TMP_DIR", str(tmp_path / "cache"))

    # First run with an uncached checkout may cold-import rsi_propose (>4s on Windows);
    # allow generous timeout for the initial populate so we can honestly measure the
    # subsequent cached cold/warm runs against the <1500ms / <500ms SLAs.
    monkeypatch.setenv("FRACTALPUS_VITALS_FAST_TIMEOUT_S", "30.0")
    bootstrap = org_vitals.run_fast_vitals(repo_root=repo_root, fast_local_only=True)
    assert bootstrap["checks"]["compiled_code_guards"].get("status") != "TIMED_OUT"

    monkeypatch.setenv("FRACTALPUS_VITALS_FAST_TIMEOUT_S", "4.0")
    first = org_vitals.run_fast_vitals(repo_root=repo_root, fast_local_only=True)
    warm = org_vitals.run_fast_vitals(repo_root=repo_root, fast_local_only=True)

    for report in (first, warm):
        assert report["status"] in {"ok", "alarm"}
        assert isinstance(report["health_state"], str)
        assert isinstance(report["checks"], dict)
        assert isinstance(report["alarms"], list)
        assert report["fast_local_only"] is True
        timed_out = [
            name
            for name, payload in report["checks"].items()
            if isinstance(payload, dict) and payload.get("status") == "TIMED_OUT"
        ]
        assert timed_out == []
        assert "topology_parallelism" in report["check_timings_ms"]
        assert "jev_live" in report["check_timings_ms"]
        assert "astra_coverage" in report["check_timings_ms"]

    assert first["elapsed_ms"] < 1500.0
    assert warm["elapsed_ms"] < 500.0
    assert warm["checks"]["compiled_code_guards"].get("cached") is True
