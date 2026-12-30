"""Tests for System-2 DeepSeek :floor autonomous routing and CLI command."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.budget.ledger import OPENROUTER_DEEPSEEK_V41_1214_MODEL
from fractalpus.cascade.s2_floor_router import (
    ROUTING_LEDGER_FILENAME,
    S2_FLOOR_CACHE_DIRNAME,
    S2_FLOOR_SYSTEM_ID,
    S2FloorRouteResult,
    compress_tool_log,
    get_s2_floor_status,
    resolve_s2_floor_config,
    route_s2_floor,
    route_smartscript_escalation,
)
from fractalpus.commands import (
    discover_commands,
    get_command_spec,
    register_all_commands,
)
from fractalpus.commands.s2_floor_status_cmd import (
    COMMAND_SPEC,
    cmd_s2_floor_status,
    register_parser,
)
from fractalpus.rsi.compounding_scorecard import compute_compounding_scorecard

_VALID_PROVENANCE = {"live_execution", "dry_run", "synthetic_test"}


def _make_fake_transport(calls: list[dict[str, Any]], content: str = "compressed summary"):
    def _transport(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append({"args": args, "kwargs": kwargs})
        return {
            "content": content,
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30},
            "cost_usd": 0.0002,
            "provider": "fake-floor-provider",
        }

    return _transport


def test_resolve_s2_floor_config_uses_floor_and_price_sort(tmp_path: Path) -> None:
    config = resolve_s2_floor_config(repo_root=tmp_path)
    model = str(config.get("model", ""))
    assert model.startswith(OPENROUTER_DEEPSEEK_V41_1214_MODEL)
    assert model.endswith(":floor")
    assert config.get("provider_sort") == "price"


def test_route_s2_floor_disk_cache_miss_then_hit(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []
    transport = _make_fake_transport(calls, content="cached answer")

    first = route_s2_floor(
        "Summarize this deterministic payload.",
        repo_root=tmp_path,
        task_kind="general",
        transport=transport,
        provenance="synthetic_test",
        use_cache=True,
    )
    assert isinstance(first, S2FloorRouteResult)
    assert len(calls) == 1
    assert first.cache_hit is False

    second = route_s2_floor(
        "Summarize this deterministic payload.",
        repo_root=tmp_path,
        task_kind="general",
        transport=transport,
        provenance="synthetic_test",
        use_cache=True,
    )
    assert isinstance(second, S2FloorRouteResult)
    assert len(calls) == 1
    assert second.cache_hit is True
    assert second.cost_usd == 0.0
    assert second.arbitrage_saved_usd > 0.0

    cache_dir = tmp_path / ".ops" / S2_FLOOR_CACHE_DIRNAME
    assert cache_dir.exists()


def test_compress_tool_log_and_escalation_emit_ledger_receipts(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []
    transport = _make_fake_transport(calls, content="root cause: missing key")

    compress_tool_log(
        "ERROR line 1\nERROR line 2\nTraceback (most recent call last):\nKeyError: 'x'",
        source="unit_test",
        repo_root=tmp_path,
        transport=transport,
        provenance="synthetic_test",
    )
    route_smartscript_escalation(
        "deploy_check",
        "step failed with exit code 1",
        step_name="verify",
        repo_root=tmp_path,
        transport=transport,
        provenance="synthetic_test",
    )

    ledger_path = tmp_path / ".ops" / ROUTING_LEDGER_FILENAME
    assert ledger_path.is_file()
    entries = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(entries) >= 2
    for entry in entries:
        assert entry.get("provenance") in _VALID_PROVENANCE
        assert entry.get("system_id") == S2_FLOOR_SYSTEM_ID or entry.get("system") == S2_FLOOR_SYSTEM_ID


def test_compounding_scorecard_reports_s2_floor_share(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []
    transport = _make_fake_transport(calls, content="ok")

    route_s2_floor(
        "Route for scorecard proof",
        repo_root=tmp_path,
        transport=transport,
        provenance="synthetic_test",
    )

    scorecard = compute_compounding_scorecard(tmp_path)
    raw = json.dumps(scorecard)
    assert S2_FLOOR_SYSTEM_ID in raw

    def _find_share(obj: Any) -> float:
        if isinstance(obj, dict):
            if S2_FLOOR_SYSTEM_ID in obj:
                val = obj[S2_FLOOR_SYSTEM_ID]
                if isinstance(val, (int, float)):
                    return float(val)
                if isinstance(val, dict):
                    for k in ("share", "pct", "ratio", "count"):
                        if isinstance(val.get(k), (int, float)):
                            return float(val[k])
            for v in obj.values():
                found = _find_share(v)
                if found > 0.0:
                    return found
        elif isinstance(obj, list):
            for item in obj:
                found = _find_share(item)
                if found > 0.0:
                    return found
        return 0.0

    assert _find_share(scorecard) > 0.0


def test_s2_floor_cli_spec_and_probe_compress_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert COMMAND_SPEC.name == "s2-floor"
    assert COMMAND_SPEC.group == "cascade"
    assert COMMAND_SPEC.handler is cmd_s2_floor_status

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    register_parser(subparsers)

    args = parser.parse_args(
        [
            "s2-floor",
            "--repo",
            str(tmp_path),
            "--json",
            "--probe-compress",
            "sample log line 1\nsample log line 2",
            "--dry-run",
        ]
    )
    rc = cmd_s2_floor_status(args)
    assert rc == 0

    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["repo_root"] == str(tmp_path.resolve())
    assert "config" in payload
    assert "status" in payload
    assert "probe_compress" in payload

    status = get_s2_floor_status(repo_root=tmp_path)
    assert isinstance(status, dict)


def test_s2_floor_live_entrypoint_via_commands_registry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    registry = discover_commands()
    assert "s2-floor" in registry
    spec = get_command_spec("s2-floor")
    assert spec is not None
    assert spec.name == "s2-floor"
    assert spec.group == "cascade"
    assert spec.handler is cmd_s2_floor_status

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    registered = register_all_commands(subparsers)
    assert "s2-floor" in registered

    args = parser.parse_args(
        [
            "s2-floor",
            "--repo",
            str(tmp_path),
            "--json",
            "--probe-compress",
            "live registry probe log",
            "--dry-run",
        ]
    )
    rc = args.func(args)
    assert rc == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["repo_root"] == str(tmp_path.resolve())
    assert payload["config"]["provider_sort"] == "price"
    assert str(payload["config"]["model"]).endswith(":floor")
    assert isinstance(payload["status"], dict)
    assert isinstance(payload["probe_compress"], dict)

