"""Behavioral tests for the concurrent multi-process bus-directory scale crucible."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from fractalpus.commands import crucible_gen4_cmd
from fractalpus.crucibles.bus_scale_directory_crucible import (
    BusScaleDirectoryCrucibleResult,
    run_bus_scale_directory_crucible,
)

EXPECTED_RESULT_KEYS = frozenset(
    {
        "total_operations",
        "writer_processes",
        "reader_processes",
        "mutations_per_worker",
        "reads_per_worker",
        "corruption_count",
        "lost_updates_count",
        "p50_ms",
        "p95_ms",
        "max_ms",
        "ops_per_sec",
        "elapsed_ms",
        "passed",
        "errors",
    }
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    crucible_gen4_cmd.register_parser(subparsers)
    return parser


def test_run_bus_scale_directory_crucible_default_tempdir() -> None:
    result = run_bus_scale_directory_crucible(
        writer_processes=2,
        reader_processes=2,
        mutations_per_worker=4,
        reads_per_worker=6,
    )

    assert isinstance(result, BusScaleDirectoryCrucibleResult)
    assert result.passed is True
    assert result.corruption_count == 0
    assert result.lost_updates_count == 0
    assert result.errors == []

    assert result.writer_processes == 2
    assert result.reader_processes == 2
    assert result.mutations_per_worker == 4
    assert result.reads_per_worker == 6

    assert result.total_operations > 0
    assert result.p50_ms >= 0.0
    assert result.p95_ms >= result.p50_ms
    assert result.max_ms >= result.p95_ms
    assert result.ops_per_sec > 0.0
    assert result.elapsed_ms > 0.0

    payload = result.to_dict()
    assert EXPECTED_RESULT_KEYS.issubset(payload.keys())
    for key in EXPECTED_RESULT_KEYS:
        assert payload[key] == getattr(result, key)


def test_run_bus_scale_directory_crucible_explicit_work_dir(tmp_path: Path) -> None:
    bus_dir = tmp_path / "bus_dir"
    result = run_bus_scale_directory_crucible(
        writer_processes=2,
        reader_processes=2,
        mutations_per_worker=3,
        reads_per_worker=4,
        work_dir=bus_dir,
    )

    assert result.passed is True
    assert result.corruption_count == 0
    assert result.lost_updates_count == 0
    assert result.errors == []
    assert result.total_operations > 0
    assert bus_dir.is_dir()


def test_cli_bus_scale_json(capsys: pytest.CaptureFixture[str]) -> None:
    parser = _build_parser()
    args = parser.parse_args(
        [
            "crucible-gen4",
            "bus-scale",
            "--writers",
            "2",
            "--readers",
            "2",
            "--ops-per-worker",
            "3",
            "--reads-per-worker",
            "4",
            "--json",
        ]
    )

    rc = crucible_gen4_cmd.cmd_crucible_gen4(args)
    captured = capsys.readouterr()

    assert rc == 0
    payload = json.loads(captured.out)
    assert payload["passed"] is True
    assert payload["corruption_count"] == 0
    assert payload["lost_updates_count"] == 0
    assert payload["errors"] == []
    assert payload["total_operations"] > 0
    assert payload["ops_per_sec"] > 0.0
    assert payload["elapsed_ms"] > 0.0


def test_cli_status_exposes_bus_scale_directory_entry(capsys: pytest.CaptureFixture[str]) -> None:
    parser = _build_parser()
    args = parser.parse_args(["crucible-gen4", "status", "--json"])

    rc = crucible_gen4_cmd.cmd_crucible_gen4(args)
    captured = capsys.readouterr()

    assert rc == 0
    payload = json.loads(captured.out)
    assert payload["bus_scale_directory_entry"] == "run_bus_scale_directory_crucible"
