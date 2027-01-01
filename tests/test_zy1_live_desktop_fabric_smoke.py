"""Behavioral tests for live desktop + world-fabric smoke runner and CLI wiring."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from fractalpus.commands.crucible_gen4_live_cmd import register_parser
from fractalpus.crucibles.live_desktop_fabric_smoke import (
    make_synthetic_frame,
    run_desktop_fabric_smoke,
)

EXPECTED_STAGES = [
    "surface_identity",
    "viewport_bounds_normalizer",
    "dirty_region_hash_cache",
    "tile_coherence",
    "cross_seat_routing",
    "world_state_replay",
    "uia_pixel_fusion",
]


def _make_fake_live_frame() -> dict[str, Any]:
    digest = hashlib.sha256(b"fake-live-desktop-frame").hexdigest()
    return {
        "width": 1280,
        "height": 720,
        "dpi": 120,
        "window_title": "Test Viewport",
        "surface_id": "desktop:live-test-0",
        "frame_digest": digest,
        "captured_at_utc": "2026-06-01T12:00:00+00:00",
        "backend": "test_live_hook",
    }


def _parse_and_run_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    register_parser(subparsers)
    args = parser.parse_args(argv)
    return int(args.func(args))


def test_synthetic_smoke_run_executes_all_stages_with_unit_verified_tier() -> None:
    result = run_desktop_fabric_smoke(synthetic=True)

    assert result["ok"] is True
    assert result["verification_tier"] == "unit_verified"
    assert result["verification_tier"] != "live_verified"
    assert result["provenance"] == "synthetic_frame"
    assert result["errors"] == []
    assert isinstance(result["elapsed_ms"], (int, float))
    assert result["elapsed_ms"] >= 0
    assert "fallback_reason" not in result

    stage_names = [stage["name"] for stage in result["stages"]]
    assert stage_names == EXPECTED_STAGES
    assert all(stage["ok"] is True for stage in result["stages"])
    assert all(stage["elapsed_ms"] >= 0 for stage in result["stages"])


def test_make_synthetic_frame_is_deterministic() -> None:
    first = make_synthetic_frame()
    second = make_synthetic_frame()
    assert first == second
    assert first["width"] > 0
    assert first["height"] > 0
    assert first["backend"] == "synthetic"
    assert len(first["frame_digest"]) == 64


def test_injectable_live_capture_hook_emits_live_verified_provenance() -> None:
    result = run_desktop_fabric_smoke(
        prefer_live=True,
        synthetic=False,
        capture_fn=_make_fake_live_frame,
    )

    assert result["ok"] is True
    assert result["verification_tier"] == "live_verified"
    assert result["provenance"] == "live_desktop"
    assert result["errors"] == []
    assert "fallback_reason" not in result
    assert result["frame_summary"]["width"] == 1280
    assert result["frame_summary"]["height"] == 720
    assert result["frame_summary"]["backend"] == "test_live_hook"
    assert [s["name"] for s in result["stages"]] == EXPECTED_STAGES
    assert all(s["ok"] is True for s in result["stages"])


def test_unavailable_live_capture_hook_falls_back_honestly() -> None:
    result = run_desktop_fabric_smoke(
        prefer_live=True,
        synthetic=False,
        capture_fn=lambda: None,
    )

    assert result["ok"] is True
    assert result["verification_tier"] == "unit_verified"
    assert result["provenance"] == "synthetic_frame"
    assert isinstance(result.get("fallback_reason"), str)
    assert bool(result["fallback_reason"].strip())
    assert [s["name"] for s in result["stages"]] == EXPECTED_STAGES


def test_raising_live_capture_hook_falls_back_honestly() -> None:
    def _boom() -> dict[str, Any]:
        raise RuntimeError("display server unavailable")

    result = run_desktop_fabric_smoke(
        prefer_live=True,
        synthetic=False,
        capture_fn=_boom,
    )

    assert result["ok"] is True
    assert result["verification_tier"] == "unit_verified"
    assert result["provenance"] == "synthetic_frame"
    reason = result.get("fallback_reason", "")
    assert isinstance(reason, str)
    assert "RuntimeError" in reason
    assert "display server unavailable" in reason
    assert [s["name"] for s in result["stages"]] == EXPECTED_STAGES


def test_cli_desktop_fabric_smoke_synthetic_json_and_output(
    capsys: Any,
    tmp_path: Path,
) -> None:
    out_file = tmp_path / "smoke_receipt.json"
    exit_code = _parse_and_run_cli(
        [
            "crucible-gen4-live",
            "desktop-fabric-smoke",
            "--synthetic",
            "--json",
            "--output",
            str(out_file),
        ]
    )

    assert exit_code == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert payload["ok"] is True
    assert payload["verification_tier"] == "unit_verified"
    assert payload["provenance"] == "synthetic_frame"
    assert payload["errors"] == []
    assert payload["elapsed_ms"] >= 0
    assert [s["name"] for s in payload["stages"]] == EXPECTED_STAGES
    assert "frame_summary" in payload

    assert out_file.is_file()
    file_payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert file_payload["ok"] is True
    assert file_payload["verification_tier"] == "unit_verified"
    assert file_payload["provenance"] == "synthetic_frame"
    assert [s["name"] for s in file_payload["stages"]] == EXPECTED_STAGES
