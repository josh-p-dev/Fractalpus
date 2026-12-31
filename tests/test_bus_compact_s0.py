"""Behavioral and Python-vs-Blood parity tests for bus_compact_s0."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus import discover_bus_commands
from fractalpus.bus.compact_bridge import (
    BUS_COMMAND_SPEC,
    DEFAULT_TERMINAL_KINDS,
    compact_bus_journal,
    compact_journal_file,
    register_compact_journal_subcommand,
    resolve_bus_compact_s0_binary,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_jsonl(events: list[dict[str, Any] | str], *, newline: str = "\n") -> str:
    lines = [
        item if isinstance(item, str) else json.dumps(item, separators=(",", ":"))
        for item in events
    ]
    return newline.join(lines) + newline if lines else ""


def _run_cli(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", "bus", *argv],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _assert_telemetry_invariants(res: dict[str, Any], *, expected_bytes_in: int) -> None:
    required_keys = {
        "ok",
        "backend",
        "used_native",
        "elapsed_ms",
        "input_events",
        "output_events",
        "coalesced_events",
        "bytes_in",
        "bytes_out",
        "bytes_saved",
        "preserved_terminals",
        "malformed_lines",
        "compacted_jsonl",
        "events",
    }
    assert required_keys.issubset(res.keys())
    assert isinstance(res["elapsed_ms"], (int, float))
    assert res["elapsed_ms"] >= 0.0
    assert res["bytes_in"] == expected_bytes_in
    assert res["output_events"] == len(res["events"])
    assert res["coalesced_events"] == res["input_events"] - res["output_events"]
    expected_bytes_out = len(res["compacted_jsonl"].encode("utf-8"))
    assert res["bytes_out"] == expected_bytes_out
    assert res["bytes_saved"] == max(0, res["bytes_in"] - res["bytes_out"])


def test_bus_command_spec_autodiscovered() -> None:
    discovered = discover_bus_commands()
    assert "compact-journal" in BUS_COMMAND_SPEC.names
    assert any("compact-journal" in spec.names for spec in discovered)
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="cmd")
    register_compact_journal_subcommand(subparsers)
    parsed = parser.parse_args(
        [
            "compact-journal",
            "--input",
            "events.jsonl",
            "--output",
            "out.jsonl",
            "--strict",
            "--json",
            "--backend",
            "python",
        ]
    )
    assert parsed.cmd == "compact-journal"
    assert parsed.input == "events.jsonl"
    assert parsed.output == "out.jsonl"
    assert parsed.strict is True
    assert parsed.json is True
    assert parsed.backend == "python"


def test_cli_compact_journal_output_and_in_place_and_strict(tmp_path: Path) -> None:
    journal_path = tmp_path / "journal.jsonl"
    out_path = tmp_path / "compacted.jsonl"
    raw = _make_jsonl(
        [
            {"sender": "worker-1", "topic": "heartbeat", "seq": 1},
            {"sender": "worker-1", "topic": "heartbeat", "seq": 2},
            {"sender": "worker-1", "topic": "done", "kind": "DONE", "seq": 3},
        ]
    )
    journal_path.write_text(raw, encoding="utf-8", newline="\n")

    proc_out = _run_cli(
        [
            "compact-journal",
            "--input",
            str(journal_path),
            "--output",
            str(out_path),
            "--json",
            "--backend",
            "python",
        ]
    )
    assert proc_out.returncode == 0, proc_out.stderr
    payload = json.loads(proc_out.stdout)
    assert payload["ok"] is True
    assert payload["backend"] == "python_fallback"
    assert payload["used_native"] is False
    assert payload["input_events"] == 3
    assert payload["output_events"] == 2
    assert payload["coalesced_events"] == 1
    assert payload["preserved_terminals"] == 1
    assert out_path.is_file()
    out_lines = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
    assert [e["seq"] for e in out_lines] == [2, 3]

    proc_ip = _run_cli(
        [
            "compact-journal",
            "--input",
            str(journal_path),
            "--in-place",
            "--json",
            "--backend",
            "python",
        ]
    )
    assert proc_ip.returncode == 0, proc_ip.stderr
    payload_ip = json.loads(proc_ip.stdout)
    assert payload_ip["ok"] is True
    disk_lines = [json.loads(line) for line in journal_path.read_text(encoding="utf-8").splitlines()]
    assert [e["seq"] for e in disk_lines] == [2, 3]

    bad_path = tmp_path / "bad.jsonl"
    bad_path.write_text('{"sender":"a","topic":"hb","seq":1}\nnot-json-at-all\n', encoding="utf-8")
    proc_strict = _run_cli(
        [
            "compact-journal",
            "--input",
            str(bad_path),
            "--strict",
            "--json",
            "--backend",
            "python",
        ]
    )
    assert proc_strict.returncode == 1
    strict_payload = json.loads(proc_strict.stdout)
    assert strict_payload["ok"] is False
    assert strict_payload["error_code"] == "MALFORMED_JSONL"


def test_heartbeat_burst_compaction_orders_by_final_occurrence() -> None:
    events = [
        {"sender": "a", "topic": "hb", "seq": 1},
        {"sender": "b", "topic": "status", "seq": 2},
        {"sender": "a", "topic": "hb", "seq": 3},
        {"from": "c", "channel": "ping", "seq": 4},
        {"sender": "b", "topic": "status", "seq": 5},
        {"agent": "a", "kind": "hb", "seq": 6},
    ]
    raw = _make_jsonl(events)
    res = compact_bus_journal(raw, force_python=True)
    assert res["ok"] is True
    assert res["backend"] == "python_fallback"
    assert res["used_native"] is False
    assert [e["seq"] for e in res["events"]] == [4, 5, 6]
    assert res["input_events"] == 6
    assert res["output_events"] == 3
    assert res["coalesced_events"] == 3
    assert res["preserved_terminals"] == 0
    _assert_telemetry_invariants(res, expected_bytes_in=len(raw.encode("utf-8")))


def test_preserves_all_five_terminal_kinds_duplicates_and_markers() -> None:
    assert set(DEFAULT_TERMINAL_KINDS) == {"DONE", "BLOCKED", "ERROR", "ACK", "HANDOFF"}
    events = [
        {"sender": "a", "topic": "hb", "seq": 1},
        {"sender": "a", "topic": "t", "kind": "DONE", "seq": 2},
        {"sender": "a", "topic": "t", "kind": "done", "seq": 3},
        {"sender": "a", "topic": "t", "event_type": "BLOCKED", "seq": 4},
        {"sender": "a", "topic": "t", "status": "ERROR", "seq": 5},
        {"sender": "a", "topic": "t", "type": "ACK", "seq": 6},
        {"sender": "a", "topic": "t", "kind": "HANDOFF", "seq": 7},
        {"sender": "a", "topic": "t", "message": "received [HANDOFF_ACK] from peer", "seq": 8},
        {"sender": "a", "topic": "t", "content": "wrote DONE.json receipt", "seq": 9},
        {"sender": "a", "topic": "hb", "seq": 10},
        {"sender": "a", "topic": "t", "kind": "HANDOFF", "seq": 11},
    ]
    raw = _make_jsonl(events)
    res = compact_bus_journal(raw, force_python=True)
    assert res["ok"] is True
    assert [e["seq"] for e in res["events"]] == [2, 3, 4, 5, 6, 7, 8, 9, 10, 11]
    assert res["preserved_terminals"] == 9
    assert res["input_events"] == 11
    assert res["output_events"] == 10
    assert res["coalesced_events"] == 1
    _assert_telemetry_invariants(res, expected_bytes_in=len(raw.encode("utf-8")))


def test_bom_crlf_blank_lines_and_malformed_handling() -> None:
    raw = (
        "\ufeff"
        + "\r\n"
        + '\ufeff{"sender":"a","topic":"hb","seq":1}\r\n'
        + "   \r\n"
        + "garbled non-json noise\r\n"
        + "corrupt {line with [HANDOFF_ACK] marker\r\n"
        + "corrupt {line mentioning DONE.json\r\n"
        + '\ufeff{"sender":"a","topic":"hb","seq":2}\r\n'
        + '{"sender":"b","topic":"done","kind":"DONE","seq":3}\r\n'
    )
    res = compact_bus_journal(raw, strict=False, force_python=True)
    assert res["ok"] is True
    assert res["malformed_lines"] == 3
    assert res["preserved_terminals"] == 3
    assert res["input_events"] == 5
    assert res["output_events"] == 4
    assert res["coalesced_events"] == 1
    _assert_telemetry_invariants(res, expected_bytes_in=len(raw.encode("utf-8")))

    strict_res = compact_bus_journal(raw, strict=True, force_python=True)
    assert strict_res["ok"] is False
    assert strict_res["error_code"] == "MALFORMED_JSONL"
    assert strict_res["malformed_lines"] == 1


def test_compact_journal_file_atomic_in_place_and_bom(tmp_path: Path) -> None:
    path = tmp_path / "bom_journal.jsonl"
    raw = (
        "\ufeff"
        + '{"sender":"x","topic":"hb","seq":1}\r\n'
        + '{"sender":"x","topic":"hb","seq":2}\r\n'
        + '{"sender":"x","topic":"ok","kind":"ACK","seq":3}\r\n'
    )
    path.write_bytes(raw.encode("utf-8"))

    res = compact_journal_file(path, in_place=True, force_python=True)
    assert res["ok"] is True
    assert res["output_path"] == str(path)
    assert res["input_events"] == 3
    assert res["output_events"] == 2
    assert res["preserved_terminals"] == 1
    leftover_tmps = list(tmp_path.glob(f".{path.name}.*.tmp"))
    assert leftover_tmps == []
    content = path.read_text(encoding="utf-8")
    assert not content.startswith("\ufeff")
    parsed = [json.loads(line) for line in content.splitlines()]
    assert [e["seq"] for e in parsed] == [2, 3]


def test_paired_python_vs_blood_s0_parity() -> None:
    binary = resolve_bus_compact_s0_binary(repo_root=REPO_ROOT)
    if binary is None or not binary.is_file():
        pytest.skip(
            "bus_compact_s0 native binary not compiled in this environment (Python-only CI)"
        )

    complex_events: list[dict[str, Any] | str] = [
        {"sender": "a", "topic": "hb", "seq": 1},
        {"sender": "b", "topic": "status", "seq": 2},
        {"sender": "a", "topic": "t", "kind": "DONE", "seq": 3},
        {"sender": "a", "topic": "t", "kind": "DONE", "seq": 4},
        {"sender": "a", "topic": "hb", "seq": 5},
        {"sender": "a", "topic": "t", "event_type": "BLOCKED", "seq": 6},
        {"sender": "a", "topic": "t", "status": "ERROR", "seq": 7},
        {"sender": "a", "topic": "t", "type": "ACK", "seq": 8},
        {"sender": "a", "topic": "t", "kind": "HANDOFF", "seq": 9},
        {"sender": "b", "topic": "status", "seq": 10},
        {"sender": "a", "topic": "t", "message": "saw [HANDOFF_ACK]", "seq": 11},
        {"sender": "a", "topic": "t", "body": "created DONE.json", "seq": 12},
    ]
    bom_crlf_jsonl = (
        "\ufeff"
        + "\r\n"
        + _make_jsonl(complex_events, newline="\r\n")
        + "non-json-noise-line\r\n"
        + "broken {line with [HANDOFF_ACK]\r\n"
    )

    py_res = compact_bus_journal(bom_crlf_jsonl, strict=False, force_python=True)
    blood_res = compact_bus_journal(bom_crlf_jsonl, strict=False, force_python=False)

    assert py_res["ok"] is True
    assert py_res["backend"] == "python_fallback"
    assert py_res["used_native"] is False

    assert blood_res["ok"] is True
    assert blood_res["backend"] == "blood_s0", (
        f"Native Blood S0 was not used; fallback_reason={blood_res.get('fallback_reason')}"
    )
    assert blood_res["used_native"] is True

    for field in (
        "input_events",
        "output_events",
        "coalesced_events",
        "bytes_in",
        "bytes_out",
        "bytes_saved",
        "preserved_terminals",
        "malformed_lines",
        "events",
    ):
        assert blood_res[field] == py_res[field], (
            f"Parity mismatch on {field}: blood={blood_res[field]!r} vs python={py_res[field]!r}"
        )

    py_ev_res = compact_bus_journal(complex_events, strict=False, force_python=True)
    blood_ev_res = compact_bus_journal(complex_events, strict=False, force_python=False)
    assert blood_ev_res["backend"] == "blood_s0"
    assert blood_ev_res["used_native"] is True
    assert blood_ev_res["events"] == py_ev_res["events"]
    assert blood_ev_res["preserved_terminals"] == py_ev_res["preserved_terminals"]

    py_strict = compact_bus_journal(bom_crlf_jsonl, strict=True, force_python=True)
    blood_strict = compact_bus_journal(bom_crlf_jsonl, strict=True, force_python=False)
    assert py_strict["ok"] is False and py_strict["error_code"] == "MALFORMED_JSONL"
    assert blood_strict["backend"] == "blood_s0"
    assert blood_strict["used_native"] is True
    assert blood_strict["ok"] is False and blood_strict["error_code"] == "MALFORMED_JSONL"
