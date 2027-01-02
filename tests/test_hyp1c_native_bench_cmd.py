"""Tests for fractalpus native-bench CLI command (HYP-1C #9627)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import get_command_spec
from fractalpus.commands.native_bench_cmd import (
    cmd_native_bench,
    compute_percentiles,
    compute_speedup_ratio,
    discover_native_commands,
    register_parser,
    run_native_bench,
)


def test_command_registers_distinct_from_blood_bench() -> None:
    spec = get_command_spec("native-bench")
    assert spec is not None
    assert spec.name == "native-bench"
    assert spec.group == "native"


def test_binary_missing_honest_contract(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "fractalpus.commands.native_bench_cmd.locate_fractalpus_native",
        lambda: None,
    )
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_parser(sub)
    args = parser.parse_args(["native-bench", "--json", "--samples", "3"])
    rc = cmd_native_bench(args)

    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["reason"] == "binary_missing"
    assert payload["binary"] is None
    assert payload["discovered_commands"] == []
    assert payload["results"] == []


def test_explicit_missing_binary_reports_binary_missing(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist-bin"
    report = run_native_bench(samples=2, binary=missing)
    assert report["ok"] is False
    assert report["reason"] == "binary_missing"


def test_dynamic_command_discovery_no_hardcoded_list(tmp_path: Path) -> None:
    fake_bin = tmp_path / "fake-native"
    fake_bin.write_text("", encoding="utf-8")

    caps_payload = {
        "ok": True,
        "binary": "fake-native",
        "version": "9.9.9",
        "native_commands": ["custom-alpha", "status", "custom-alpha", "upgrade"],
    }

    def fake_runner(cmd: list[str], **_kwargs: Any) -> tuple[float, int, str, str]:
        if cmd[1:] == ["capabilities", "--json"]:
            return 1.2, 0, json.dumps(caps_payload), ""
        raise AssertionError(f"unexpected call: {cmd}")

    discovered, err, meta = discover_native_commands(fake_bin, runner=fake_runner)
    assert err is None
    assert discovered == ["custom-alpha", "status", "upgrade"]
    assert meta["version"] == "9.9.9"


def test_invalid_capabilities_responses(tmp_path: Path) -> None:
    fake_bin = tmp_path / "fake-native"
    fake_bin.write_text("", encoding="utf-8")

    def failing_runner(_cmd: list[str], **_kwargs: Any) -> tuple[float, int, str, str]:
        return 1.0, 2, "", "boom"

    report = run_native_bench(samples=2, binary=fake_bin, runner=failing_runner)
    assert report["ok"] is False
    assert report["reason"] == "capabilities_failed"
    assert report["detail"]["returncode"] == 2

    def bad_json_runner(_cmd: list[str], **_kwargs: Any) -> tuple[float, int, str, str]:
        return 1.0, 0, "{not-json", ""

    report_json = run_native_bench(samples=2, binary=fake_bin, runner=bad_json_runner)
    assert report_json["ok"] is False
    assert report_json["reason"] == "capabilities_invalid_json"

    def bad_schema_runner(_cmd: list[str], **_kwargs: Any) -> tuple[float, int, str, str]:
        return 1.0, 0, json.dumps({"ok": True, "native_commands": "nope"}), ""

    report_schema = run_native_bench(samples=2, binary=fake_bin, runner=bad_schema_runner)
    assert report_schema["ok"] is False
    assert report_schema["reason"] == "capabilities_invalid_schema"


def test_percentiles_and_speedup_math() -> None:
    med, p95 = compute_percentiles([10.0, 2.0, 4.0, 8.0, 6.0])
    assert med == 6.0
    assert p95 == 10.0
    assert compute_percentiles([]) == (None, None)

    assert compute_speedup_ratio(50.0, 5.0) == 10.0
    assert compute_speedup_ratio(50.0, 0.0) is None
    assert compute_speedup_ratio(0.0, 5.0) is None
    assert compute_speedup_ratio(None, 5.0) is None


def test_head_to_head_benchmark_and_missing_baseline(tmp_path: Path) -> None:
    fake_bin = tmp_path / "fake-native"
    fake_bin.write_text("", encoding="utf-8")

    native_timings = iter([4.0, 6.0, 5.0, 2.0, 3.0, 10.0])
    py_timings = iter([40.0, 60.0, 50.0])

    caps_payload = {
        "ok": True,
        "binary": "fake-native",
        "version": "0.1.0",
        "native_commands": ["status", "health", "upgrade"],
    }

    def fake_runner(cmd: list[str], **_kwargs: Any) -> tuple[float, int, str, str]:
        if cmd[0] == str(fake_bin) and cmd[1:] == ["capabilities", "--json"]:
            return 1.0, 0, json.dumps(caps_payload), ""
        if cmd[0] == str(fake_bin):
            return next(native_timings), 0, "{}", ""
        return next(py_timings), 0, "{}", ""

    report = run_native_bench(samples=3, binary=fake_bin, runner=fake_runner)
    assert report["ok"] is True
    assert report["discovered_commands"] == ["status", "health", "upgrade"]

    by_cmd = {row["command"]: row for row in report["results"]}

    status_row = by_cmd["status"]
    assert status_row["status"] == "ok"
    assert status_row["samples"] == 3
    assert status_row["native_median_ms"] == 5.0
    assert status_row["native_p95_ms"] == 6.0
    assert status_row["baseline_available"] is True
    assert status_row["python_median_ms"] == 50.0
    assert status_row["python_p95_ms"] == 60.0
    assert status_row["speedup_ratio"] == 10.0
    assert status_row["live_verified"] is True

    health_row = by_cmd["health"]
    assert health_row["status"] == "ok"
    assert health_row["samples"] == 3
    assert health_row["native_median_ms"] == 3.0
    assert health_row["native_p95_ms"] == 10.0
    assert health_row["baseline_available"] is False
    assert health_row["speedup_ratio"] is None
    assert health_row["live_verified"] is False

    upgrade_row = by_cmd["upgrade"]
    assert upgrade_row["status"] == "skipped_non_readonly"
    assert upgrade_row["samples"] == 0
    assert upgrade_row["baseline_available"] is False
    assert upgrade_row["speedup_ratio"] is None
    assert upgrade_row["live_verified"] is False


def test_command_filter_comma_and_space_separated(tmp_path: Path) -> None:
    fake_bin = tmp_path / "fake-native"
    fake_bin.write_text("", encoding="utf-8")

    caps_payload = {
        "ok": True,
        "binary": "fake-native",
        "version": "0.1.0",
        "native_commands": ["health", "capabilities", "upgrade"],
    }

    def fake_runner(cmd: list[str], **_kwargs: Any) -> tuple[float, int, str, str]:
        if cmd[1:] == ["capabilities", "--json"]:
            return 1.0, 0, json.dumps(caps_payload), ""
        return 2.5, 0, "{}", ""

    report = run_native_bench(
        samples=2,
        binary=fake_bin,
        command_filter=["health,upgrade"],
        runner=fake_runner,
    )
    assert report["ok"] is True
    assert [row["command"] for row in report["results"]] == ["health", "upgrade"]


def test_invalid_samples_cli_output(capsys: pytest.CaptureFixture[str]) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_parser(sub)
    args = parser.parse_args(["native-bench", "--json", "--samples", "0"])
    rc = cmd_native_bench(args)
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["reason"] == "invalid_samples"
