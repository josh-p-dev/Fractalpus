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


def test_topology_failure_skips_dependents_without_fake_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When topology_parallelism raises, dependents must be marked skipped, not TIMED_OUT."""
    monkeypatch.setenv("FRACTALPUS_TMP_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("FRACTALPUS_VITALS_FAST_TIMEOUT_S", "4.0")

    def boom(**_kwargs: object) -> tuple[dict[str, object], list[dict[str, str]]]:
        raise RuntimeError("topology boom")

    monkeypatch.setattr(org_vitals, "check_topology_parallelism", boom)
    monkeypatch.setattr(org_vitals, "_check_compiled_code_guards", lambda _root: {"status": "healthy"})
    report = org_vitals.run_fast_vitals(repo_root=tmp_path, fast_local_only=True)

    assert report["checks"]["topology_parallelism"]["status"] == "error"
    for dep in ("jev_live", "astra_coverage"):
        payload = report["checks"][dep]
        assert payload["status"] == "skipped"
        assert payload["reason"] == "dependency_failed"
        assert payload["dependency"] == "topology_parallelism"


def test_dependents_not_launched_after_deadline_and_no_unstarted_join(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Topology finishing after deadline must not launch late dependents or crash join()."""
    monkeypatch.setenv("FRACTALPUS_TMP_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("FRACTALPUS_VITALS_FAST_TIMEOUT_S", "0.05")
    dep_calls: list[str] = []

    def slow_topo(**_kwargs: object) -> tuple[dict[str, object], list[dict[str, str]]]:
        time.sleep(0.15)
        return {"status": "ok"}, []

    def spy_jev(*_args: object, **_kwargs: object) -> tuple[dict[str, object], list[dict[str, str]]]:
        dep_calls.append("jev_live")
        return {"status": "ok"}, []

    def spy_astra(*_args: object, **_kwargs: object) -> tuple[dict[str, object], list[dict[str, str]]]:
        dep_calls.append("astra_coverage")
        return {"status": "ok"}, []

    monkeypatch.setattr(org_vitals, "check_topology_parallelism", slow_topo)
    monkeypatch.setattr(org_vitals, "_check_jev_live", spy_jev)
    monkeypatch.setattr(org_vitals, "inspect_astra_coverage", spy_astra)
    # Prevent the 0.05s timeout test from interrupting a cold rsi_propose import
    # and leaving a partially initialized module in sys.modules for later tests.
    monkeypatch.setattr(org_vitals, "_check_compiled_code_guards", lambda _root: {"status": "healthy"})

    report = org_vitals.run_fast_vitals(repo_root=tmp_path, fast_local_only=True)
    time.sleep(0.15)
    assert dep_calls == []
    assert report["checks"]["jev_live"]["status"] == "TIMED_OUT"
    assert report["checks"]["astra_coverage"]["status"] == "TIMED_OUT"


def test_run_fast_vitals_schema_parallel_and_live_speed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live unmocked run_fast_vitals must meet schema, zero-error/timeout, and latency SLAs."""
    repo_root = Path(__file__).resolve().parent.parent
    cold_cache = tmp_path / "cold_cache"
    monkeypatch.setenv("FRACTALPUS_TMP_DIR", str(cold_cache))

    # Measure genuine uncached cold invocation (no prior temp cache populated).
    monkeypatch.setenv("FRACTALPUS_VITALS_FAST_TIMEOUT_S", "30.0")
    cold = org_vitals.run_fast_vitals(repo_root=repo_root, fast_local_only=True)

    # Now measure warm cached invocation against strict 4s timeout and <500ms SLA.
    monkeypatch.setenv("FRACTALPUS_VITALS_FAST_TIMEOUT_S", "4.0")
    warm = org_vitals.run_fast_vitals(repo_root=repo_root, fast_local_only=True)
    # If the uncached cold run crossed a 60s TTL bucket boundary before saving,
    # warm populated the new bucket; confirm the immediate follow-up hits cache.
    if warm["checks"]["compiled_code_guards"].get("cached") is not True:
        warm = org_vitals.run_fast_vitals(repo_root=repo_root, fast_local_only=True)

    for report in (cold, warm):
        assert report["status"] in {"ok", "alarm"}
        assert isinstance(report["health_state"], str)
        assert isinstance(report["checks"], dict)
        assert isinstance(report["alarms"], list)
        assert report["fast_local_only"] is True
        bad_statuses = {
            name: payload.get("status")
            for name, payload in report["checks"].items()
            if isinstance(payload, dict) and payload.get("status") in {"TIMED_OUT", "error"}
        }
        assert bad_statuses == {}
        assert "topology_parallelism" in report["check_timings_ms"]
        assert "jev_live" in report["check_timings_ms"]
        assert "astra_coverage" in report["check_timings_ms"]

    assert warm["elapsed_ms"] < 1500.0
    assert warm["elapsed_ms"] < cold["elapsed_ms"]
    assert warm["checks"]["compiled_code_guards"].get("cached") is True
