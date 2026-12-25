"""Standalone unit tests for `jev_tile_search --summary` output mode."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts import jev_tile_search


def test_summary_text_single_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("alpha needle beta\nsecond line\n", encoding="utf-8")
    ledger = tmp_path / "ledger.jsonl"

    rc = jev_tile_search.main(
        [str(sample), "--query", "needle", "--offline", "--ledger", str(ledger), "--summary"]
    )
    captured = capsys.readouterr()

    assert rc == 0
    lines = captured.out.splitlines()
    assert len(lines) == 1
    pattern = (
        r"^status=fallback_offline abstained=False tiles=1 zoomed=0 citations=1 "
        r"requests=0 tokens=0 latency_ms=\d+ cost=\$0\.00000000$"
    )
    assert re.match(pattern, lines[0]), lines[0]


def test_summary_json_compact_sorted(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("alpha needle beta\nsecond line\n", encoding="utf-8")
    ledger = tmp_path / "ledger.jsonl"

    rc = jev_tile_search.main(
        [str(sample), "--query", "needle", "--offline", "--ledger", str(ledger), "--summary", "--json"]
    )
    captured = capsys.readouterr()

    assert rc == 0
    lines = captured.out.splitlines()
    assert len(lines) == 1
    raw = lines[0]
    assert " " not in raw

    data = json.loads(raw)
    expected_keys = [
        "abstained",
        "citations",
        "estimated_usd_cost",
        "latency_ms",
        "requests_used",
        "status",
        "tiles_scanned",
        "tiles_zoomed",
        "tokens_used",
    ]
    assert list(data.keys()) == expected_keys
    assert raw == json.dumps(data, separators=(",", ":"), sort_keys=True)
    assert data["status"] != "ok"
    assert data["status"] == "fallback_offline"
    assert data["abstained"] is False
    assert data["citations"] == 1
    assert data["tiles_scanned"] == 1
    assert data["tiles_zoomed"] == 0
    assert data["requests_used"] == 0
    assert data["tokens_used"] == 0
    assert data["estimated_usd_cost"] == 0.0
    assert isinstance(data["latency_ms"], int)


def test_summary_no_match_empty_input(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    ledger = tmp_path / "ledger.jsonl"

    rc = jev_tile_search.main(
        [str(empty), "--query", "missing", "--offline", "--ledger", str(ledger), "--summary"]
    )
    captured = capsys.readouterr()

    assert rc == 0
    lines = captured.out.splitlines()
    assert len(lines) == 1
    assert "status=no_match" in lines[0]
    assert "abstained=True" in lines[0]
    assert "citations=0" in lines[0]
    assert "tiles=0" in lines[0]


def test_default_and_json_backward_compatible(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("alpha needle beta\nsecond line\n", encoding="utf-8")
    ledger = tmp_path / "ledger.jsonl"

    rc_default = jev_tile_search.main(
        [str(sample), "--query", "needle", "--offline", "--ledger", str(ledger)]
    )
    out_default = capsys.readouterr().out
    assert rc_default == 0
    default_lines = out_default.splitlines()
    assert default_lines[0].startswith("status=fallback_offline abstained=False tiles=1 cost=$0.00000000")
    assert len(default_lines) >= 2
    assert "alpha needle beta" in default_lines[1]

    rc_json = jev_tile_search.main(
        [str(sample), "--query", "needle", "--offline", "--ledger", str(ledger), "--json"]
    )
    out_json = capsys.readouterr().out
    assert rc_json == 0
    payload = json.loads(out_json)
    assert payload["status"] != "ok"
    assert payload["status"] == "fallback_offline"
    assert isinstance(payload["citations"], list)
    assert len(payload["citations"]) == 1
    assert payload["input_tokens"] == 0
    assert "latency_ms" in payload
    assert "estimated_usd_cost" in payload


def test_exit_code_2_without_target(capsys: pytest.CaptureFixture[str]) -> None:
    rc = jev_tile_search.main(["--query", "needle"])
    captured = capsys.readouterr()
    assert rc == 2
    assert "error: provide a positional path" in captured.err
