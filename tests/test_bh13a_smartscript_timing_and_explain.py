"""Tests for BH-13A (#9544): plain-English --explain, S0/S1/S2 ms timing, catalog gear summary."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

from fractalpus.commands import smartscript_catalog_cmd as catalog_cmd
from fractalpus.commands import smartscripts_cmd

_ETA_PATTERN = re.compile(r"\b(eta|estimated\s+time|estimated\s+runtime|remaining)\b", re.IGNORECASE)


def _assert_no_eta(text: str) -> None:
    assert not _ETA_PATTERN.search(text), f"Unexpected #8277 ETA string found in output: {text!r}"


def _build_catalog_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command")
    catalog_cmd.register_parser(sub)
    return parser


def test_explain_offline_bundled_pack_text_and_json(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    pack_path = tmp_path / "demo.smartscript.json"
    pack_data = {
        "id": "demo-hybrid",
        "name": "Demo Hybrid Pack",
        "stages": [
            {"id": "scrub", "name": "Scrub inputs", "gear": "S0"},
            {"id": "classify", "name": "Classify intent", "gear": "S1"},
            {"id": "plan", "name": "Synthesize plan", "gear": "S2"},
        ],
    }
    pack_path.write_text(json.dumps(pack_data), encoding="utf-8")

    monkeypatch.setattr(
        smartscripts_cmd,
        "find_bundled_smartscript_pack",
        lambda skill_id, sandbox=None: (pack_path, pack_data) if skill_id == "demo-hybrid" else None,
    )

    def _forbid_exec(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("run --explain must remain offline and never execute the script")

    monkeypatch.setattr("fractalpus.smartscripts.pack_loader.execute_bundled_pack", _forbid_exec)

    # Human plain-English output
    rc = smartscripts_cmd._dispatch_smartscripts_cli(
        ["run", "demo-hybrid", "--store-dir", str(tmp_path / "store"), "--explain"]
    )
    assert rc == 0
    out_text = capsys.readouterr().out
    assert "Explain: smartscripts run demo-hybrid" in out_text
    assert "S0=1 (native Blood)" in out_text
    assert "S1=1 (Jev)" in out_text
    assert "S2=1 (LLM)" in out_text
    assert "Scrub inputs" in out_text
    assert "Classify intent" in out_text
    assert "Synthesize plan" in out_text
    _assert_no_eta(out_text)

    # JSON output parity
    rc = smartscripts_cmd._dispatch_smartscripts_cli(
        ["run", "demo-hybrid", "--store-dir", str(tmp_path / "store"), "--explain", "--json"]
    )
    assert rc == 0
    out_json = capsys.readouterr().out
    _assert_no_eta(out_json)
    payload = json.loads(out_json)
    assert payload["ok"] is True
    assert payload["explain"] is True
    assert payload["offline"] is True
    assert payload["gears"] == ["S0", "S1", "S2"]
    assert payload["gear_summary"] == {"S0": 1, "S1": 1, "S2": 1}
    assert len(payload["steps"]) == 3
    assert [s["gear"] for s in payload["steps"]] == ["S0", "S1", "S2"]


def test_gear_timing_ms_from_step_trace_and_wall_fallback() -> None:
    # Step trace timings accurately bucketed per gear
    payload_with_trace = {
        "steps": [
            {"id": "a", "gear": "S0", "elapsed_ms": 4.25},
            {"id": "b", "kind": "blood", "latency_ms": 5.75},
            {"id": "c", "gear": "S1", "duration_ms": 22.5},
            {"id": "d", "kind": "llm", "ms": 110.0},
        ]
    }
    timing = smartscripts_cmd._compute_gear_timing_ms(payload_with_trace, wall_elapsed_ms=999.0)
    assert timing == {"s0_ms": 10.0, "s1_ms": 22.5, "s2_ms": 110.0, "total_ms": 142.5}

    formatted = smartscripts_cmd._format_timing_ms(timing)
    assert "S0=10.0ms (native Blood)" in formatted
    assert "S1=22.5ms (Jev)" in formatted
    assert "S2=110.0ms (LLM)" in formatted
    assert "total=142.5ms" in formatted
    _assert_no_eta(formatted)

    # Wall-clock fallback when step timings are absent
    fallback = smartscripts_cmd._compute_gear_timing_ms({"skill_id": "pure-s0"}, wall_elapsed_ms=17.4)
    assert fallback == {"s0_ms": 17.4, "s1_ms": 0.0, "s2_ms": 0.0, "total_ms": 17.4}


def test_run_emits_timing_ms_in_text_and_json(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    pack_path = tmp_path / "timed.smartscript.json"
    pack_data = {"id": "timed-pack", "name": "Timed Pack", "stages": []}
    pack_path.write_text(json.dumps(pack_data), encoding="utf-8")

    monkeypatch.setattr(
        smartscripts_cmd,
        "find_bundled_smartscript_pack",
        lambda skill_id, sandbox=None: (pack_path, pack_data) if skill_id == "timed-pack" else None,
    )
    monkeypatch.setattr(
        "fractalpus.smartscripts.pack_loader.execute_bundled_pack",
        lambda *args, **kwargs: {
            "ok": True,
            "skill_id": "timed-pack",
            "latency_ms": 33.5,
            "stages": [
                {"id": "s0", "gear": "S0", "elapsed_ms": 3.5},
                {"id": "s1", "gear": "S1", "elapsed_ms": 10.0},
                {"id": "s2", "gear": "S2", "elapsed_ms": 20.0},
            ],
        },
    )

    rc = smartscripts_cmd._dispatch_smartscripts_cli(
        ["run", "timed-pack", "--store-dir", str(tmp_path / "store")]
    )
    assert rc == 0
    out_text = capsys.readouterr().out
    assert "S0=3.5ms (native Blood)" in out_text
    assert "S1=10.0ms (Jev)" in out_text
    assert "S2=20.0ms (LLM)" in out_text
    assert "total=33.5ms" in out_text
    _assert_no_eta(out_text)

    rc = smartscripts_cmd._dispatch_smartscripts_cli(
        ["run", "timed-pack", "--store-dir", str(tmp_path / "store"), "--json"]
    )
    assert rc == 0
    out_json = capsys.readouterr().out
    _assert_no_eta(out_json)
    payload = json.loads(out_json)
    assert payload["timing_ms"] == {"s0_ms": 3.5, "s1_ms": 10.0, "s2_ms": 20.0, "total_ms": 33.5}
    assert payload["data"]["timing_ms"] == payload["timing_ms"]


def test_catalog_gear_summary_text_and_json(monkeypatch: Any, capsys: Any) -> None:
    fake_packs = [
        {
            "id": "p-blood",
            "name": "Pure Blood",
            "category": "ops",
            "cost_tier": "S0",
            "description": "Deterministic pack",
            "entrypoint": "p:run",
            "callable_available": True,
            "example_cli": "fractalpus catalog run p-blood",
        },
        {
            "id": "p-hybrid",
            "name": "Hybrid Pack",
            "category": "qa",
            "cost_tier": "S0+S1+S2",
            "description": "3-gear pack",
            "entrypoint": "h:run",
            "callable_available": True,
            "example_cli": "fractalpus catalog run p-hybrid",
        },
    ]
    monkeypatch.setattr(
        "fractalpus.smartscripts.library.discover_library_packs",
        lambda **kwargs: fake_packs,
    )
    monkeypatch.setattr(
        "fractalpus.smartscripts.library.inspect_library_pack",
        lambda pack_id: fake_packs[1],
    )

    parser = _build_catalog_parser()

    # list text
    args = parser.parse_args(["catalog", "list"])
    assert args.func(args) == 0
    out_list_text = capsys.readouterr().out
    assert "Gears: S0=2 (native Blood) | S1=1 (Jev) | S2=1 (LLM)" in out_list_text
    _assert_no_eta(out_list_text)

    # list json
    args = parser.parse_args(["catalog", "list", "--json"])
    assert args.func(args) == 0
    out_list_json = capsys.readouterr().out
    _assert_no_eta(out_list_json)
    list_payload = json.loads(out_list_json)
    assert list_payload["gear_summary"] == {"S0": 2, "S1": 1, "S2": 1}

    # inspect text + json
    args = parser.parse_args(["catalog", "inspect", "p-hybrid"])
    assert args.func(args) == 0
    out_insp_text = capsys.readouterr().out
    assert "Gears: S0 (native Blood), S1 (Jev), S2 (LLM)" in out_insp_text
    _assert_no_eta(out_insp_text)

    args = parser.parse_args(["catalog", "inspect", "p-hybrid", "--json"])
    assert args.func(args) == 0
    out_insp_json = capsys.readouterr().out
    _assert_no_eta(out_insp_json)
    insp_payload = json.loads(out_insp_json)
    assert insp_payload["gears"] == ["S0", "S1", "S2"]
