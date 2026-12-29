"""Behavioral unit tests for scripts/bench_fast_spawn_live_rpc_50.py (#3948)."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts import bench_fast_spawn_live_rpc_50 as bench  # noqa: E402


def test_compute_percentile_and_stats_edge_cases() -> None:
    assert bench.compute_percentile([], 50.0) == 0.0
    assert bench.compute_percentile([1.5], 95.0) == 1.5
    assert bench.compute_percentile([1.0, 2.0, 3.0, 4.0, 5.0], 50.0) == 3.0
    assert bench.compute_percentile([1.0, 2.0, 3.0, 4.0, 5.0], 95.0) == 4.8
    assert bench.compute_percentile([1.0, 2.0, 3.0, 4.0, 5.0], 99.0) == 4.96

    empty_stats = bench.compute_stats([])
    assert empty_stats == {
        "min": 0.0,
        "mean": 0.0,
        "p50": 0.0,
        "p95": 0.0,
        "p99": 0.0,
        "max": 0.0,
    }

    multi = bench.compute_stats([0.5, 1.0, 1.5, 2.0])
    assert multi["min"] == 0.5
    assert multi["max"] == 2.0
    assert multi["mean"] == 1.25
    assert multi["p50"] == 1.25


def test_try_finally_retires_all_spawned_cids_on_mid_run_exception() -> None:
    retired_calls: list[tuple[str, bool, bool]] = []

    def _spawn(idx: int) -> str:
        if idx == 2:
            exc = RuntimeError("post-create verification failed")
            setattr(exc, "conversation_id", "cid-exc-0002")
            raise exc
        if idx == 3:
            raise RuntimeError("pre-create failure")
        return f"cid-{idx:04d}"

    def _retire(cid: str, *, archive: bool = True, recursive: bool = False) -> dict[str, object]:
        retired_calls.append((cid, archive, recursive))
        return {"conversation_id": cid, "archived": archive}

    receipt = bench.run_benchmark_with_hooks(
        count=5,
        concurrency=1,
        mode="live-rpc",
        p95_gate_sec=3.0,
        spawn_fn=_spawn,
        retire_fn=_retire,
    )

    assert receipt["count"] == 5
    assert receipt["succeeded"] == 3
    assert receipt["failed"] == 2
    assert receipt["error_count"] == 2
    assert receipt["leak_count"] == 0
    assert receipt["leak_cids"] == []
    assert receipt["gate_verdict"] == "FAIL"
    assert len(retired_calls) == 4
    assert retired_calls == [
        ("cid-0000", True, False),
        ("cid-0001", True, False),
        ("cid-exc-0002", True, False),
        ("cid-0004", True, False),
    ]


def test_post_run_leak_sweep_reports_nonzero_leak_count_when_retire_fails() -> None:
    retire_attempts: list[str] = []

    def _spawn(idx: int) -> str:
        return f"cid-{idx:04d}"

    def _retire(cid: str, *, archive: bool = True, recursive: bool = False) -> dict[str, object]:
        _ = archive, recursive
        retire_attempts.append(cid)
        if cid == "cid-0001":
            raise RuntimeError("persistent archive failure")
        return {"conversation_id": cid, "archived": True}

    receipt = bench.run_benchmark_with_hooks(
        count=3,
        concurrency=1,
        mode="live-rpc",
        p95_gate_sec=3.0,
        spawn_fn=_spawn,
        retire_fn=_retire,
    )

    assert receipt["leak_count"] == 1
    assert receipt["leak_cids"] == ["cid-0001"]
    assert receipt["error_count"] == 1
    assert receipt["gate_verdict"] == "FAIL"
    # Inline attempt + post-run sweep retry for cid-0001.
    assert retire_attempts.count("cid-0001") == 2


def test_receipt_schema_and_gate_verdict_pass_and_fail() -> None:
    fast_samples = [
        bench.SpawnSample(
            index=i,
            spawn_ms=100.0,
            retire_ms=50.0,
            total_ms=150.0,
            cid=f"cid-{i}",
            status="ok",
        )
        for i in range(5)
    ]
    pass_receipt = bench._build_receipt(
        samples=fast_samples,
        count=5,
        concurrency=1,
        mode="live-rpc",
        gate_threshold_s=3.0,
        leak_cids=[],
    )
    assert pass_receipt["gate_verdict"] == "PASS"
    assert pass_receipt["p95_s"] == 0.15
    assert pass_receipt["leak_count"] == 0
    assert pass_receipt["error_count"] == 0
    bp = pass_receipt["bottleneck_profile"]
    assert bp["dominant_phase"] == "spawn_create_conversation"
    assert bp["spawn_mean_ms"] == 100.0
    assert bp["retire_mean_ms"] == 50.0
    assert "timestamp_utc" in pass_receipt
    assert "git_sha" in pass_receipt

    slow_samples = [
        bench.SpawnSample(
            index=i,
            spawn_ms=1500.0,
            retire_ms=2000.0,
            total_ms=3500.0,
            cid=f"cid-{i}",
            status="ok",
        )
        for i in range(5)
    ]
    fail_receipt = bench._build_receipt(
        samples=slow_samples,
        count=5,
        concurrency=1,
        mode="live-rpc",
        gate_threshold_s=3.0,
        leak_cids=[],
    )
    assert fail_receipt["gate_verdict"] == "FAIL"
    assert fail_receipt["p95_s"] == 3.5
    assert fail_receipt["bottleneck_profile"]["dominant_phase"] == "retire_archive"
    assert fail_receipt["bottleneck_profile"]["headroom_s"] == -0.5


def test_cli_dry_run_writes_valid_schema_without_live_rpc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _forbid_live(*args: object, **kwargs: object) -> None:
        raise AssertionError("live RPC must never be invoked during --dry-run")

    monkeypatch.setattr(bench, "_run_live_rpc_benchmark", _forbid_live)
    monkeypatch.setattr(bench, "_run_fast_spawn_benchmark", _forbid_live)

    out_file = tmp_path / "benchmarks" / "receipt.json"
    rc = bench.main(
        [
            "--count",
            "4",
            "--concurrency",
            "2",
            "--mode",
            "live-rpc",
            "--p95-gate-sec",
            "3.0",
            "--output",
            str(out_file),
            "--dry-run",
        ]
    )

    assert rc == 0
    assert out_file.is_file()
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["dry_run"] is True
    assert data["mode"] == "live-rpc"
    assert data["count"] == 4
    assert data["concurrency"] == 2
    assert data["succeeded"] == 4
    assert data["failed"] == 0
    assert data["error_count"] == 0
    assert data["leak_count"] == 0
    assert data["gate_verdict"] == "PASS"
    assert len(data["samples"]) == 4
    for sample in data["samples"]:
        required_fields = {
            "index",
            "spawn_ms",
            "retire_ms",
            "total_ms",
            "cid",
            "status",
            "error",
        }
        assert required_fields <= set(sample)
        assert sample["status"] == "dry_run"
        assert sample["error"] is None
