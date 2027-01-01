"""Parity and contract tests for YF-3 (#7567): wal_dedup_s0 trace_dedup."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "wal_dedup_s0"
TRACE_DEDUP_SRC = CRATE_DIR / "src" / "trace_dedup.blood"
MAIN_SRC = CRATE_DIR / "src" / "main.blood"
TESTS_SRC = CRATE_DIR / "tests" / "wal_dedup_s0_tests.blood"

FNV_OFFSET_64 = 14695981039346656037
FNV_PRIME_64 = 1099511628211
MASK_64 = (1 << 64) - 1


def _fnv1a_64_hex(event_id: str, payload: str) -> str:
    h = FNV_OFFSET_64
    for b in f"{event_id}\n{payload}".encode():
        h ^= b
        h = (h * FNV_PRIME_64) & MASK_64
    return f"{h:016x}"


def _find_blood_bin() -> str | None:
    found = shutil.which("blood")
    if found:
        return found
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    if local_app_data:
        candidate = Path(local_app_data) / "Programs" / "Blood" / "bin" / "blood.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def _run_blood_cli(blood_bin: str, request: dict) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [blood_bin, "run"],
        cwd=str(CRATE_DIR),
        input=json.dumps(request),
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )


def test_trace_dedup_blood_source_contracts() -> None:
    """Verify source files follow Blood laws and wire trace_dedup into main."""
    assert TRACE_DEDUP_SRC.is_file()
    trace_src = TRACE_DEDUP_SRC.read_text(encoding="utf-8")
    main_src = MAIN_SRC.read_text(encoding="utf-8")
    tests_src = TESTS_SRC.read_text(encoding="utf-8")

    assert "namespace wal_dedup_s0" in trace_src
    assert "@derive(std.Json)" in trace_src
    assert "pub struct TraceDedupResponse" in trace_src
    assert "pub fn dedup_traces(" in trace_src
    assert '"native_blood_s0"' in trace_src

    # Disallow Rust-style attributes/module declarations in Blood files.
    assert "pub mod " not in trace_src
    assert "#[test]" not in tests_src
    assert "@test" not in tests_src

    # Zero invented caps.
    for forbidden in ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS"):
        assert forbidden not in trace_src

    # Wired into crate entrypoint.
    assert 'req.op == "trace_dedup"' in main_src
    assert "dedup_traces(req.events)" in main_src


def test_trace_dedup_cli_parity_collapse_and_order() -> None:
    """Verify real Blood CLI collapses duplicate traces while preserving first-seen order."""
    blood_bin = _find_blood_bin()
    if not blood_bin:
        pytest.skip("blood binary not installed")

    d1 = _fnv1a_64_hex("t1", "alpha")
    d2 = _fnv1a_64_hex("t2", "beta")
    d3 = _fnv1a_64_hex("t3", "gamma")
    req = {
        "op": "trace_dedup",
        "events": [
            {"event_id": "t1", "payload": "alpha", "digest": d1},
            {"event_id": "t2", "payload": "beta", "digest": d2},
            {"event_id": "t1", "payload": "alpha", "digest": d1},
            {"event_id": "t3", "payload": "gamma", "digest": ""},
            {"event_id": "t2", "payload": "beta", "digest": ""},
        ],
    }
    proc = _run_blood_cli(blood_bin, req)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    resp = json.loads(proc.stdout.strip().splitlines()[-1])
    assert resp["ok"] is True
    assert resp["valid"] is True
    assert resp["backend"] == "native_blood_s0"
    assert resp["total_input"] == 5
    assert resp["unique_count"] == 3
    assert resp["duplicates_collapsed"] == 2
    assert resp["conflict_count"] == 0
    assert resp["mismatch_count"] == 0
    assert resp["malformed_count"] == 0
    assert resp["kept_indices"] == [0, 1, 3]
    assert resp["kept_digests"] == [d1, d2, d3]
    assert resp["collapsed_counts"] == [2, 2, 1]


def test_trace_dedup_cli_fail_closed_errors() -> None:
    """Verify real Blood CLI fails closed on malformed IDs, digest mismatches, and conflicts."""
    blood_bin = _find_blood_bin()
    if not blood_bin:
        pytest.skip("blood binary not installed")

    req = {
        "op": "trace_dedup",
        "events": [
            {"event_id": "", "payload": "x", "digest": ""},
            {"event_id": "bad", "payload": "x", "digest": "0000000000000000"},
            {"event_id": "dup", "payload": "v1", "digest": ""},
            {"event_id": "dup", "payload": "v2", "digest": ""},
        ],
    }
    proc = _run_blood_cli(blood_bin, req)
    assert proc.returncode == 1, proc.stderr or proc.stdout
    resp = json.loads(proc.stdout.strip().splitlines()[-1])
    assert resp["ok"] is True
    assert resp["valid"] is False
    assert resp["malformed_count"] == 1
    assert resp["mismatch_count"] == 1
    assert resp["conflict_count"] == 1
    assert resp["unique_count"] == 1
