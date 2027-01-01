"""Behavioral tests for RAM/CPU-governed parallel DAG fanout executor (#8171)."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from fractalpus.smartscripts import dag_executor
from fractalpus.smartscripts.parallel_fanout_executor import (
    FanoutExecutionReceipt,
    HeadroomSample,
    assess_fanout_backpressure,
    compute_dynamic_fanout_width,
    execute_parallel_fanout_wave,
)


def test_dynamic_width_scales_freely_when_headroom_is_plentiful() -> None:
    sample = HeadroomSample(
        available_ram_mb=65536.0,
        total_ram_mb=65536.0,
        ram_free_ratio=1.0,
        cpu_count=32,
        cpu_utilization=0.0,
        ram_mb_per_worker=128.0,
    )
    width = compute_dynamic_fanout_width(sample, requested_width=128)
    assert width == 128


def test_dynamic_width_throttles_on_ram_headroom() -> None:
    sample = HeadroomSample(
        available_ram_mb=768.0,
        cpu_count=16,
        cpu_utilization=0.1,
        ram_mb_per_worker=256.0,
    )
    width, signals = assess_fanout_backpressure(sample, requested_width=16)
    assert width == 3
    assert "ram_headroom" in signals["reasons"]


def test_dynamic_width_throttles_on_cpu_utilization() -> None:
    sample = HeadroomSample(
        available_ram_mb=32768.0,
        cpu_count=8,
        cpu_utilization=0.75,
        ram_mb_per_worker=256.0,
    )
    width, signals = assess_fanout_backpressure(sample, requested_width=12)
    assert width == 3
    assert "cpu_utilization" in signals["reasons"]


@pytest.mark.parametrize(
    ("rate_limited_429", "retry_after_seconds", "expected_reason"),
    [
        (True, None, "rate_limited_429"),
        (False, 2.5, "retry_after_active"),
    ],
)
def test_dynamic_width_backs_off_to_single_flight_on_429_or_retry_after(
    rate_limited_429: bool,
    retry_after_seconds: float | None,
    expected_reason: str,
) -> None:
    sample = HeadroomSample(
        available_ram_mb=32768.0,
        cpu_count=16,
        cpu_utilization=0.1,
        rate_limited_429=rate_limited_429,
        retry_after_seconds=retry_after_seconds,
    )
    width, signals = assess_fanout_backpressure(sample, requested_width=10)
    assert width == 1
    assert expected_reason in signals["reasons"]


def test_execute_wave_preserves_order_and_isolates_sibling_errors(tmp_path: Path) -> None:
    def _make_ok(val: int, delay: float):
        def _fn() -> int:
            time.sleep(delay)
            return val * 10

        return _fn

    def _boom() -> int:
        raise RuntimeError("node exploded")

    tasks = [_make_ok(1, 0.03), _boom, _make_ok(3, 0.01), _make_ok(4, 0.0)]
    receipt_file = tmp_path / "wave_receipt.json"
    sample = HeadroomSample(
        available_ram_mb=16384.0,
        cpu_count=8,
        cpu_utilization=0.1,
    )
    receipt = execute_parallel_fanout_wave(
        tasks,
        wave_id="wave-bh2",
        node_ids=["n0", "n1", "n2", "n3"],
        sample=sample,
        requested_width=4,
        receipt_path=receipt_file,
    )

    assert isinstance(receipt, FanoutExecutionReceipt)
    assert receipt.wave_id == "wave-bh2"
    assert receipt.node_ids == ["n0", "n1", "n2", "n3"]
    assert receipt.statuses == ["ok", "error", "ok", "ok"]
    assert receipt.results == [10, None, 30, 40]
    assert receipt.errors[0] is None
    assert receipt.errors[1] == "RuntimeError: node exploded"
    assert receipt.errors[2] is None
    assert receipt.errors[3] is None
    assert receipt.dynamic_width == 4
    assert receipt.duration_ms >= 0.0

    persisted = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert persisted["wave_id"] == "wave-bh2"
    assert persisted["results"] == [10, None, 30, 40]
    assert persisted["statuses"] == ["ok", "error", "ok", "ok"]


def test_execute_wave_handles_empty_tasks() -> None:
    receipt = execute_parallel_fanout_wave([], wave_id="wave-empty")
    assert receipt.wave_id == "wave-empty"
    assert receipt.node_ids == []
    assert receipt.results == []
    assert receipt.errors == []
    assert receipt.statuses == []


def test_execute_wave_rejects_mismatched_node_ids() -> None:
    with pytest.raises(ValueError, match="node_ids length"):
        execute_parallel_fanout_wave([lambda: 1, lambda: 2], node_ids=["only-one"])


def test_dag_executor_exports_parallel_fanout_surface() -> None:
    assert dag_executor.compute_dynamic_fanout_width is compute_dynamic_fanout_width
    assert dag_executor.execute_parallel_fanout_wave is execute_parallel_fanout_wave
    assert dag_executor.FanoutExecutionReceipt is FanoutExecutionReceipt
    assert dag_executor.HeadroomSample is HeadroomSample


def test_dag_executor_execute_dag_wave_with_backpressure_live_entrypoint(tmp_path: Path) -> None:
    plan = dag_executor.DagPlan(
        plan_id="bh2-live-plan",
        nodes=(
            dag_executor.DagNode(id="a", kind="det", spec={"ref": "step_a", "value": 2}, depends_on=()),
            dag_executor.DagNode(id="b", kind="det", spec={"ref": "step_b", "value": 5}, depends_on=()),
        ),
        topo_order=("a", "b"),
    )
    waves = dag_executor.compute_execution_waves(plan)
    assert len(waves) == 1

    sample = HeadroomSample(
        available_ram_mb=16384.0,
        cpu_count=8,
        cpu_utilization=0.0,
    )
    receipt_file = tmp_path / "dag_wave_receipt.json"
    receipt = dag_executor.execute_dag_wave_with_backpressure(
        waves[0],
        lambda node: int(node.spec["value"]) * 3,
        wave_id="wave-live-0",
        sample=sample,
        requested_width=2,
        receipt_path=receipt_file,
    )

    assert receipt.wave_id == "wave-live-0"
    assert receipt.node_ids == ["a", "b"]
    assert receipt.statuses == ["ok", "ok"]
    assert receipt.results == [6, 15]
    assert receipt.dynamic_width == 2
    assert receipt_file.is_file()
