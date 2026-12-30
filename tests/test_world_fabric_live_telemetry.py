"""Behavioral tests for live Shared World-State Fabric telemetry and CLI (#4932)."""

from __future__ import annotations

import argparse
import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands
from fractalpus.ghost_hands.shared_world_state import SharedWorldStateFabric
from fractalpus.ghost_hands.visual_delta_bridge import VisualDeltaCache
from fractalpus.ghost_hands.world_fabric_telemetry import (
    WorldFabricTelemetryAggregator,
    compute_snapshot_sha256,
    run_live_telemetry_session,
)


def _solid_rgba_frame(width: int = 64, height: int = 64, color: tuple[int, int, int, int] = (32, 64, 128, 255)) -> bytes:
    """Build a deterministic RGBA frame buffer."""
    return bytes(color) * (width * height)


def test_aggregator_snapshot_under_50ms_with_real_fabric_and_delta_cache() -> None:
    """Aggregator snapshots real fabric/cache/vision/smartscript events under 50ms."""
    with SharedWorldStateFabric(prefer_native=False) as fabric:
        cache = VisualDeltaCache(fabric=fabric, prefer_native=False)
        frame = _solid_rgba_frame(64, 64, (16, 48, 96, 255))

        first = cache.process_frame("surface-live", frame, 64, 64, agent_id="seat-0", now_ms=1_000)
        second = cache.process_frame("surface-live", frame, 64, 64, agent_id="seat-1", now_ms=1_005)
        assert first.cache_misses > 0
        assert second.cache_hits > 0

        aggregator = WorldFabricTelemetryAggregator()
        aggregator.record_dirty_tile_result(first)
        aggregator.record_dirty_tile_result(second)
        aggregator.record_vision_lookup(cache_hit=False, state_age_ms=0.0, seat_id="seat-0")
        aggregator.record_vision_lookup(cache_hit=True, state_age_ms=1.0, seat_id="seat-1")
        aggregator.record_smartscript_graduation()

        snap = aggregator.snapshot()
        assert snap.snapshot_compute_latency_ms < 50.0
        assert compute_snapshot_sha256(snap.to_dict()) == snap.snapshot_sha256
        assert snap.dirty_tile_hit_rate > 0.0
        assert snap.jev_vision_cache_hit_rate > 0.0
        assert snap.smartscript_graduations >= 1
        assert snap.local_zero_dollar_hits > 0
        assert snap.hosted_jev_api_calls > 0


def test_superlinear_network_effect_verified_across_tiers(tmp_path: Path) -> None:
    """Higher seat concurrency strictly improves hit rate, unit cost, and freshness."""
    output_path = tmp_path / "telemetry.json"
    result = run_live_telemetry_session(
        tiers=(1, 10, 50),
        ticks=1,
        interval_ms=0,
        ops_per_seat=24,
        output_path=output_path,
    )

    assert result["superlinear_network_effect_verified"] is True
    assert result["snapshot_compute_latency_ms"] < 50.0
    tiers = result["tiers"]
    assert len(tiers) == 3

    tier_1 = tiers[0]
    tier_50 = tiers[2]
    assert tier_50["zero_dollar_hit_rate"] > tier_1["zero_dollar_hit_rate"]
    assert tier_50["effective_cost_per_agent_usd"] < tier_1["effective_cost_per_agent_usd"]
    assert tier_50["median_state_age_ms"] <= tier_1["median_state_age_ms"]

    assert output_path.is_file()
    saved = json.loads(output_path.read_text(encoding="utf-8"))
    assert compute_snapshot_sha256(saved) == saved["snapshot_sha256"]


def test_zero_invented_concurrency_caps() -> None:
    """Telemetry module exposes unbounded OS-headroom policy with no invented caps."""
    module_path = (
        Path(__file__).resolve().parents[1]
        / "fractalpus"
        / "ghost_hands"
        / "world_fabric_telemetry.py"
    )
    source = module_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(module_path))
    banned_exact = {"MAX_WORKERS", "MAX_SEATS", "MAX_TABS"}
    found_banned: list[str] = []
    for node in ast.walk(tree):
        name: str | None = None
        if isinstance(node, ast.Name):
            name = node.id
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = node.name
        elif isinstance(node, ast.Attribute):
            name = node.attr
        if name is not None and (name in banned_exact or name.startswith("HARD_CAP_")):
            found_banned.append(name)
    assert found_banned == [], f"Found invented concurrency cap identifiers: {found_banned}"

    snap = WorldFabricTelemetryAggregator().snapshot()
    assert snap.os_headroom["concurrency_policy"] == "os_headroom_unbounded"


def test_cli_world_fabric_live_help_json_and_human(tmp_path: Path) -> None:
    """CLI exposes --help, signed --json output, and human-readable dashboard output."""
    repo_root = Path(__file__).resolve().parents[1]
    help_proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "world-fabric-live", "--help"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_proc.returncode == 0, help_proc.stderr
    for flag in ("--tiers", "--ticks", "--interval-ms", "--json", "--output"):
        assert flag in help_proc.stdout

    out_path = tmp_path / "out.json"
    json_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "world-fabric-live",
            "--tiers",
            "1,5",
            "--ticks",
            "1",
            "--interval-ms",
            "0",
            "--output",
            str(out_path),
            "--json",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert json_proc.returncode == 0, json_proc.stderr
    payload = json.loads(json_proc.stdout)
    assert "snapshot_sha256" in payload
    assert payload["snapshot_sha256"]
    assert payload["snapshot_compute_latency_ms"] < 50.0

    human_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "world-fabric-live",
            "--tiers",
            "1,5",
            "--ticks",
            "1",
            "--interval-ms",
            "0",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert human_proc.returncode == 0, human_proc.stderr
    assert human_proc.stdout.strip()
    assert not human_proc.stdout.lstrip().startswith("{")


def test_commands_entrypoint_discovers_and_executes_world_fabric_live(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Live fractalpus.commands entrypoint discovers and runs world-fabric-live."""
    specs = discover_commands()
    assert "world-fabric-live" in specs
    spec = specs["world-fabric-live"]

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    spec.register_parser(subparsers)

    out_path = tmp_path / "entrypoint_receipt.json"
    args = parser.parse_args(
        [
            "world-fabric-live",
            "--tiers",
            "1,4",
            "--ticks",
            "1",
            "--interval-ms",
            "0",
            "--json",
            "--output",
            str(out_path),
        ]
    )
    rc = args.func(args)
    assert rc == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["snapshot_sha256"]
    assert compute_snapshot_sha256(payload) == payload["snapshot_sha256"]
    assert payload["snapshot_compute_latency_ms"] < 50.0
    assert len(payload["tiers"]) == 2

    assert out_path.is_file()
    persisted = json.loads(out_path.read_text(encoding="utf-8"))
    assert persisted["snapshot_sha256"] == payload["snapshot_sha256"]
    assert compute_snapshot_sha256(persisted) == persisted["snapshot_sha256"]
