"""Unit and CLI tests for BH-7C (#9496) plain-English telemetry HUD."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from fractalpus.commands import discover_commands
from fractalpus.commands.telemetry_hud_cell import (
    COMMAND_SPEC,
    cmd_telemetry,
    register_parser,
)
from fractalpus.mission_control.data import build_telemetry_hud_summary

_FORBIDDEN_ETA_RE = re.compile(r"\b(eta|remaining|countdown)\b", re.IGNORECASE)


def test_command_spec_auto_discovery() -> None:
    specs = discover_commands()
    assert "telemetry" in specs
    assert COMMAND_SPEC.name == "telemetry"
    assert COMMAND_SPEC.group == "telemetry"


def test_build_telemetry_hud_empty_records() -> None:
    summary = build_telemetry_hud_summary(records=[])
    assert summary["observed"] is False
    assert summary["record_count"] == 0
    assert summary["tokens"] == {"input": 0, "output": 0, "cache_read": 0, "total": 0}
    assert summary["cache_savings"] == {"tokens": 0, "usd": 0.0}
    assert summary["cost_usd"] == 0.0
    assert summary["latency_ms"] == {"sample_count": 0, "p50": None, "p95": None}
    assert "no telemetry recorded yet" in summary["plain_english"].lower()


def test_build_telemetry_hud_exact_math() -> None:
    records = [
        {
            "input_tokens": 100,
            "output_tokens": 50,
            "cache_read_tokens": 25,
            "cost_usd": 0.01,
            "cache_savings_usd": 0.002,
            "latency_ms": 10.0,
        },
        {
            "prompt_tokens": 200,
            "completion_tokens": 100,
            "cached_tokens": 50,
            "cost_usd": 0.02,
            "cache_savings_usd": 0.003,
            "duration_ms": 20.0,
        },
        {
            "input_tokens": 300,
            "output_tokens": 150,
            "cache_read_tokens": 0,
            "spend_usd": 0.03,
            "elapsed_ms": 30.0,
        },
        {
            "input_tokens": 400,
            "output_tokens": 200,
            "cache_read_tokens": 25,
            "cost_usd_est": 0.04,
            "latency_ms": 100.0,
        },
    ]
    summary = build_telemetry_hud_summary(records=records)
    assert summary["observed"] is True
    assert summary["record_count"] == 4
    assert summary["tokens"] == {"input": 1000, "output": 500, "cache_read": 100, "total": 1600}
    assert summary["cache_savings"] == {"tokens": 100, "usd": 0.005}
    assert summary["cost_usd"] == 0.1
    assert summary["latency_ms"]["sample_count"] == 4
    assert summary["latency_ms"]["p50"] == 25.0
    assert summary["latency_ms"]["p95"] == 89.5


def test_cli_default_and_json_parity_and_no_eta(tmp_path: Path, capsys) -> None:
    ops_dir = tmp_path / ".ops"
    or_dir = ops_dir / "openrouter"
    or_dir.mkdir(parents=True)
    (or_dir / "receipts.jsonl").write_text(
        json.dumps(
            {
                "input_tokens": 500,
                "output_tokens": 200,
                "cache_read_tokens": 100,
                "cost_usd": 0.0125,
                "cache_savings_usd": 0.0025,
                "latency_ms": 42.0,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers()
    register_parser(sub)

    rc_text = cmd_telemetry(argparse.Namespace(json=False, repo_root=tmp_path))
    assert rc_text == 0
    text_out = capsys.readouterr().out
    assert "Telemetry HUD" in text_out
    assert "800 total" in text_out
    assert "$0.0125" in text_out
    assert "p50=42.0 ms" in text_out
    assert not _FORBIDDEN_ETA_RE.search(text_out)

    rc_json = cmd_telemetry(argparse.Namespace(json=True, repo_root=tmp_path))
    assert rc_json == 0
    json_out = capsys.readouterr().out
    assert not _FORBIDDEN_ETA_RE.search(json_out)
    payload = json.loads(json_out)
    expected = build_telemetry_hud_summary(repo_root=tmp_path)
    assert payload == expected
