"""Behavioral tests for Blood bus-dispatch bridge and cellular CLI command."""

from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

import pytest

from fractalpus.bus import blood_dispatch_bridge as bridge
from fractalpus.commands import (
    bus_dispatch_bench_cmd,
    discover_commands,
    get_command_spec,
)


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    bus_dispatch_bench_cmd.register_parser(subparsers)
    ns = parser.parse_args(["bus-dispatch-bench", *argv])
    assert bus_dispatch_bench_cmd.COMMAND_SPEC.handler is not None
    rc = bus_dispatch_bench_cmd.COMMAND_SPEC.handler(ns)
    captured = capsys.readouterr()
    return rc, captured.out


def test_command_cell_discovered_in_registry() -> None:
    specs = discover_commands(reload=True)
    assert "bus-dispatch-bench" in specs
    spec = get_command_spec("bus-dispatch-bench")
    assert spec is not None
    assert spec.name == "bus-dispatch-bench"
    assert spec.register_parser is bus_dispatch_bench_cmd.register_parser
    assert spec.handler is bus_dispatch_bench_cmd.cmd_bus_dispatch_bench


def test_atomic_card_lookup_via_bridge_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FRACTALPUS_BUS_DISPATCH_BIN", str(tmp_path / "missing_bin"))
    cards = [
        {"cid": "card-alpha", "owner": "w1"},
        {"cid": "card-beta", "owner": "w2"},
        {"cid": "card-gamma", "owner": "w3"},
    ]
    found = bridge.index_cards(cards, lookup_cid="card-beta")
    assert found["ok"] is True
    assert found["indexed_count"] == 3
    assert found["lookup_found"] is True
    assert found["lookup_cid"] == "card-beta"
    assert found["backend"] == "python_fallback"
    assert found["fallback_reason"] == "native_binary_not_found"

    missing = bridge.index_cards(cards, lookup_cid="card-missing")
    assert missing["ok"] is True
    assert missing["lookup_found"] is False

    cards_file = tmp_path / "cards.json"
    cards_file.write_text(json.dumps(cards), encoding="utf-8")
    rc, out = _run_cli(
        ["--mode", "index", "--input", str(cards_file), "--lookup", "card-gamma", "--json"],
        capsys,
    )
    assert rc == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["indexed_count"] == 3
    assert payload["lookup_found"] is True
    assert payload["lookup_cid"] == "card-gamma"


def test_priority_inbox_ordering_desc_priority_asc_seq_asc_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FRACTALPUS_BUS_DISPATCH_BIN", str(tmp_path / "missing_bin"))
    messages = [
        {"id": "m-b", "priority": 5, "seq": 2},
        {"id": "m-a", "priority": 5, "seq": 2},
        {"id": "m-c", "priority": 5, "seq": 1},
        {"id": "m-high", "priority": 9, "seq": 10},
        {"id": "m-low", "priority": 1, "seq": 0},
    ]
    res = bridge.route_inbox(messages, batch_size=4)
    assert res["ok"] is True
    assert res["total_messages"] == 5
    assert res["routed_count"] == 4
    routed_ids = [m["id"] for m in res["routed"]]
    assert routed_ids == ["m-high", "m-c", "m-a", "m-b"]

    inbox_file = tmp_path / "inbox.json"
    inbox_file.write_text(json.dumps(messages), encoding="utf-8")
    rc, out = _run_cli(
        ["--mode", "route", "--input", str(inbox_file), "--batch-size", "3", "--json"],
        capsys,
    )
    assert rc == 0
    payload = json.loads(out)
    assert [m["id"] for m in payload["routed"]] == ["m-high", "m-c", "m-a"]


def test_sub_ms_benchmark_via_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FRACTALPUS_BUS_DISPATCH_BIN", str(tmp_path / "missing_bin"))
    rc, out = _run_cli(
        ["--mode", "bench", "--count", "64", "--iterations", "20", "--json"],
        capsys,
    )
    assert rc == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["count"] == 64
    assert payload["iterations"] == 20
    assert payload["avg_lookup_us"] < 1000.0
    assert payload["avg_route_us"] < 1000.0
    assert payload["sub_ms"] is True
    assert payload["backend"] == "python_fallback"


def test_dynamic_batch_size_governed_by_os_headroom_without_invented_caps() -> None:
    default_batch = bridge.compute_dynamic_batch_size()
    assert default_batch >= 1
    # Honors large positive requested batch size without arbitrary hard caps (e.g. 64/128/256).
    requested = 10_000
    honored = bridge.compute_dynamic_batch_size(requested=requested)
    assert honored == requested


def test_honest_backend_reporting_native_vs_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Missing binary -> honest python_fallback with reason
    monkeypatch.setenv("FRACTALPUS_BUS_DISPATCH_BIN", str(tmp_path / "does_not_exist"))
    rc, out = _run_cli(["--mode", "health", "--json"], capsys)
    assert rc == 0
    fallback_payload = json.loads(out)
    assert fallback_payload["ok"] is True
    assert fallback_payload["package"] == "bus_dispatch"
    assert fallback_payload["backend"] == "python_fallback"
    assert fallback_payload["fallback_reason"] == "native_binary_not_found"

    # 2. Real executable binary returning Blood CLI JSON contract -> blood_native
    script = tmp_path / "fake_bus_dispatch.py"
    script.write_text(
        "import json, sys\n"
        "cmd = sys.argv[1] if len(sys.argv) > 1 else ''\n"
        "if cmd == 'health':\n"
        "    print(json.dumps({'ok': True, 'package': 'bus_dispatch'}))\n",
        encoding="utf-8",
    )
    if sys.platform == "win32":
        wrapper = tmp_path / "bus_dispatch.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        wrapper = tmp_path / "bus_dispatch"
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)

    monkeypatch.setenv("FRACTALPUS_BUS_DISPATCH_BIN", str(wrapper))
    native_health = bridge.check_health()
    assert native_health["ok"] is True
    assert native_health["package"] == "bus_dispatch"
    assert native_health["backend"] == "blood_native"
    assert "fallback_reason" not in native_health


def test_clean_wheel_safe_imports_zero_scripts_imports() -> None:
    targets = [
        Path(bridge.__file__).resolve(),
        Path(bus_dispatch_bench_cmd.__file__).resolve(),
    ]
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("scripts"), f"Forbidden scripts import in {path}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("scripts"), f"Forbidden scripts import in {path}"
