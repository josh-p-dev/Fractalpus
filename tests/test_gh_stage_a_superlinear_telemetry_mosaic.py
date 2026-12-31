"""Behavioral tests for Ghost Hands Stage A-2 superlinear telemetry & mosaic pack (#5512)."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

from fractalpus.ghost_hands.closed_loop_agent import (
    compute_pixel_delta_ratio,
    encode_png_rgb,
)
from fractalpus.ghost_hands.mosaic_recorder import PrivacyRailError
from scripts.ghost_hands_stage_a_telemetry import (
    _parse_docker_host_port,
    main,
    run_stage_a_telemetry,
    run_superlinear_benchmark,
)

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "ghost_hands_stage_a_telemetry.py"
_REQUIRED_TELEMETRY_KEYS = (
    "passed",
    "mode",
    "execution_mode",
    "hardware_driver",
    "superlinear_speedup_verified",
    "headroom_budget",
    "concurrency_runs",
    "speedup_summary",
    "live_jev_call_ids",
    "total_jev_input_tokens",
    "total_jev_output_tokens",
    "mosaic_receipt",
    "keyframe_paths",
    "proof_receipt_ingested",
    "telemetry_json_path",
)
_REQUIRED_RUN_KEYS = (
    "concurrency",
    "execution_mode",
    "hardware_driver",
    "total_steps",
    "gear0_steps",
    "gear1_steps",
    "gear2_steps",
    "gear0_hit_rate",
    "avg_action_latency_ms",
    "p95_action_latency_ms",
    "wall_elapsed_ms",
    "avg_cost_per_action_usd",
    "total_cost_usd",
    "estimated_cost_saved_usd",
    "grounding_accuracy",
    "freshness_age_s",
    "live_jev_call_ids",
    "total_jev_input_tokens",
    "total_jev_output_tokens",
    "world_state_telemetry",
)


def _solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """Create a real RGB PNG buffer with the given dimensions and color."""
    return encode_png_rgb(width, height, bytes(rgb) * (width * height))


def _imported_names_by_module(tree: ast.AST) -> dict[str, set[str]]:
    """Collect imported symbol names keyed by module path from an AST."""
    imports: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            names = imports.setdefault(node.module, set())
            for alias in node.names:
                names.add(alias.name)
    return imports


def test_real_multithreaded_superlinear_benchmark(tmp_path: Path) -> None:
    """Shared WorldStateFabric across N=4,8 outperforms N=1 on hit rate, latency, and cost."""
    result = run_superlinear_benchmark(
        mode="portable",
        concurrency_levels=(1, 4, 8),
        steps_per_agent=6,
        output_dir=tmp_path,
    )

    assert result["superlinear_speedup_verified"] is True
    assert result["execution_mode"] == "portable"
    assert result["hardware_driver"] == "injected_local_seat"
    assert result["total_jev_input_tokens"] > 0
    assert len(result["live_jev_call_ids"]) > 0

    summary = result["speedup_summary"]
    assert summary["speedup_factor"] > 1.0
    assert summary["hit_rate_peak"] > summary["hit_rate_n1"]
    assert summary["latency_ms_peak"] < summary["latency_ms_n1"]
    assert summary["cost_reduction_pct"] > 0.0
    assert summary["accuracy_peak"] >= summary["accuracy_n1"]

    budget = result["headroom_budget"]
    assert isinstance(budget, dict) and budget

    runs = result["concurrency_runs"]
    assert [r["concurrency"] for r in runs] == [1, 4, 8]
    for run in runs:
        for key in _REQUIRED_RUN_KEYS:
            assert key in run, f"Missing per-run key: {key}"
        assert run["execution_mode"] == "portable"
        assert run["hardware_driver"] == "injected_local_seat"
        assert run["total_steps"] == run["concurrency"] * 6
        assert run["gear0_steps"] + run["gear1_steps"] + run["gear2_steps"] == run["total_steps"]
        assert run["avg_action_latency_ms"] > 0.0
        assert run["p95_action_latency_ms"] >= run["avg_action_latency_ms"]


def test_mosaic_mp4_keyframes_and_telemetry_json(tmp_path: Path) -> None:
    """run_stage_a_telemetry produces valid MP4, 3 PNG keyframes, and complete JSON telemetry."""
    out_dir = tmp_path / "stage_a"
    payload = run_stage_a_telemetry(
        mode="portable",
        output_dir=out_dir,
        concurrency_levels=(1, 4),
        steps_per_agent=6,
        fps=6,
        frames_per_phase=3,
    )

    assert payload["passed"] is True
    assert payload["mode"] == "portable"
    assert payload["execution_mode"] == "portable"
    assert payload["hardware_driver"] == "injected_local_seat"
    assert payload["superlinear_speedup_verified"] is True

    telemetry_path = out_dir / "stage_a_superlinear_telemetry.json"
    assert telemetry_path.is_file()
    disk_data = json.loads(telemetry_path.read_text(encoding="utf-8"))
    for key in _REQUIRED_TELEMETRY_KEYS:
        assert key in disk_data, f"Missing telemetry key: {key}"

    keyframe_paths = payload["keyframe_paths"]
    assert len(keyframe_paths) == 3
    for raw_kf in keyframe_paths:
        kf_path = Path(raw_kf)
        assert kf_path.is_file()
        assert kf_path.read_bytes().startswith(_PNG_SIGNATURE)

    mosaic_receipt = payload["mosaic_receipt"]
    assert mosaic_receipt["ok"] is True
    assert mosaic_receipt["bytes_written"] > 0
    mp4_path = Path(mosaic_receipt["output_path"])
    assert mp4_path.is_file()
    assert mp4_path.stat().st_size > 0


def test_proof_receipt_ingestion(tmp_path: Path) -> None:
    """Real PNG frames referenced in a proof receipt are ingested without error."""
    seat_png = tmp_path / "seat_01.png"
    popup_png = tmp_path / "popup_recovery.png"
    seat_png.write_bytes(_solid_png(64, 36, (40, 120, 200)))
    popup_png.write_bytes(_solid_png(64, 36, (200, 100, 40)))

    receipt_path = tmp_path / "stage_a_proof_receipt.json"
    receipt_path.write_text(
        json.dumps(
            {
                "seat_frames_manifest": [
                    {"seat_id": "seat-1", "label": "Primary Seat", "path": str(seat_png)},
                ],
                "popup_recovery": {
                    "label": "Popup Dismissed",
                    "after_png": str(popup_png),
                },
            }
        ),
        encoding="utf-8",
    )

    payload = run_stage_a_telemetry(
        mode="portable",
        output_dir=tmp_path / "out",
        proof_receipt=receipt_path,
        concurrency_levels=(1, 4),
        steps_per_agent=6,
        fps=6,
        frames_per_phase=2,
    )

    assert payload["passed"] is True
    assert payload["proof_receipt_ingested"] is not None
    assert Path(payload["proof_receipt_ingested"]).resolve() == receipt_path.resolve()


def test_proof_receipt_auto_discovery_and_distinct_phase_keyframes(tmp_path: Path) -> None:
    """Auto-discovers stage_a_proof_receipt.json in output_dir and renders 3 distinct keyframes."""
    out_dir = tmp_path / "auto_stage_a"
    out_dir.mkdir(parents=True, exist_ok=True)

    app_before = out_dir / "unseen_app_before.png"
    app_after = out_dir / "unseen_app_after.png"
    chrome_before = out_dir / "chrome_before.png"
    chrome_after = out_dir / "chrome_after.png"
    popup_before = out_dir / "popup_before.png"
    popup_after = out_dir / "popup_after.png"

    app_before.write_bytes(_solid_png(80, 48, (30, 60, 140)))
    app_after.write_bytes(_solid_png(80, 48, (40, 180, 90)))
    chrome_before.write_bytes(_solid_png(80, 48, (120, 40, 160)))
    chrome_after.write_bytes(_solid_png(80, 48, (30, 150, 210)))
    popup_before.write_bytes(_solid_png(80, 48, (210, 160, 30)))
    popup_after.write_bytes(_solid_png(80, 48, (50, 210, 120)))

    receipt_path = out_dir / "stage_a_proof_receipt.json"
    receipt_path.write_text(
        json.dumps(
            {
                "seat_frames_manifest": [
                    {"seat_id": "app-1", "label": "Unseen App", "png_path": str(app_after)},
                    {"seat_id": "chrome-1", "label": "Chrome Seat 1", "png_path": str(chrome_after)},
                ],
                "unseen_apps_tested": [
                    {
                        "seat_id": "app-1",
                        "label": "Unseen App",
                        "before_png": str(app_before),
                        "after_png": str(app_after),
                        "latency_ms": 14.5,
                        "pixel_delta_ratio": 0.42,
                        "capture_source": "wgc",
                    }
                ],
                "chrome_profiles_tested": [
                    {
                        "seat_id": "chrome-1",
                        "label": "Chrome Seat 1",
                        "before_png": str(chrome_before),
                        "after_png": str(chrome_after),
                        "latency_ms": 9.2,
                        "pixel_delta_ratio": 0.35,
                        "capture_source": "cdp",
                    }
                ],
                "popup_recovery": {
                    "seat_id": "popup-1",
                    "label": "Popup Recovery",
                    "popup_before_png": str(popup_before),
                    "popup_after_png": str(popup_after),
                    "pixel_delta_ratio": 0.61,
                },
            }
        ),
        encoding="utf-8",
    )

    payload = run_stage_a_telemetry(
        mode="portable",
        output_dir=out_dir,
        proof_receipt=None,
        concurrency_levels=(1, 4),
        steps_per_agent=6,
        fps=6,
        frames_per_phase=2,
    )

    assert payload["passed"] is True
    assert payload["proof_receipt_ingested"] is not None
    assert Path(payload["proof_receipt_ingested"]).resolve() == receipt_path.resolve()

    mosaic_receipt = payload["mosaic_receipt"]
    assert mosaic_receipt["ok"] is True
    assert mosaic_receipt["bytes_written"] > 0
    assert Path(mosaic_receipt["output_path"]).is_file()

    kf_paths = [Path(p) for p in payload["keyframe_paths"]]
    assert len(kf_paths) == 3
    kf_bytes = [p.read_bytes() for p in kf_paths]
    for raw in kf_bytes:
        assert raw.startswith(_PNG_SIGNATURE)

    assert compute_pixel_delta_ratio(kf_bytes[0], kf_bytes[1]) > 0.0
    assert compute_pixel_delta_ratio(kf_bytes[1], kf_bytes[2]) > 0.0
    assert compute_pixel_delta_ratio(kf_bytes[0], kf_bytes[2]) > 0.0


@pytest.mark.parametrize("tracked_dir", ("scripts", "fractalpus", "tests"))
def test_privacy_rail_blocks_tracked_repo_dirs(tracked_dir: str) -> None:
    """Hard Privacy Rail fails closed before creating directories inside tracked paths."""
    leak_dir = _REPO_ROOT / tracked_dir / "leak_test"
    assert not leak_dir.exists()

    with pytest.raises(PrivacyRailError):
        run_stage_a_telemetry(
            mode="portable",
            output_dir=leak_dir,
            concurrency_levels=(1, 4),
            steps_per_agent=2,
            fps=6,
            frames_per_phase=1,
            repo_root=_REPO_ROOT,
        )

    assert not leak_dir.exists()


def test_cli_json_smoke(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """CLI exits 0 and emits valid JSON with passed=True when invoked with --json."""
    out_dir = tmp_path / "cli_out"
    exit_code = main(
        [
            "--mode",
            "portable",
            "--output-dir",
            str(out_dir),
            "--concurrency-levels",
            "1,4",
            "--steps-per-agent",
            "6",
            "--fps",
            "6",
            "--frames-per-phase",
            "2",
            "--json",
        ]
    )

    captured = capsys.readouterr()
    assert exit_code == 0, captured.out
    data = json.loads(captured.out)
    assert data["passed"] is True
    assert data["superlinear_speedup_verified"] is True


def test_script_zero_overfit_and_zero_invented_caps() -> None:
    """Telemetry script defines no MAX_WORKERS/HARD_CAP and uses required real imports."""
    source = _SCRIPT_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(_SCRIPT_PATH))
    imports = _imported_names_by_module(tree)

    assert re.search(r"^\s*MAX_WORKERS\s*(?::[^=]+)?=", source, re.MULTILINE) is None
    assert re.search(r"^\s*HARD_CAP\w*\s*(?::[^=]+)?=", source, re.MULTILINE) is None
    assert "MODEL_SLUG_JEV_1_16_0" in imports.get("scripts.config_loader", set())
    assert "windows_silent_subprocess_kwargs" in imports.get("fractalpus.subprocess_utils", set())
    assert "ground_with_hosted_jev" in imports.get("fractalpus.ghost_hands.perception", set())


def test_script_zero_simulation_artifacts() -> None:
    """Telemetry script contains zero synthetic seats, time.sleep calls, toy frames, or fake latencies."""
    source = _SCRIPT_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(_SCRIPT_PATH))

    assert "synthetic_hardware_seat" not in source
    assert re.search(r"\btime\.sleep\b", source) is None

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            is_time_sleep = (
                isinstance(func, ast.Attribute)
                and func.attr == "sleep"
                and isinstance(func.value, ast.Name)
                and func.value.id == "time"
            )
            assert not is_time_sleep, f"Found forbidden time.sleep call at line {node.lineno}"

    assert re.search(r"^\s*_FRAME_WIDTH\s*(?::[^=]+)?=\s*16\b", source, re.MULTILINE) is None
    assert re.search(r"^\s*_FRAME_HEIGHT\s*(?::[^=]+)?=\s*12\b", source, re.MULTILINE) is None
    assert "gear1_latency_ms" not in source
    assert "gear2_latency_ms" not in source


def test_parse_docker_host_port() -> None:
    """HTTP seat RPC port parser handles IPv4, wildcard, and IPv6 docker port output."""
    assert _parse_docker_host_port("127.0.0.1:54321\n") == 54321
    assert _parse_docker_host_port("0.0.0.0:49152\n[::]:49152\n") == 49152
    assert _parse_docker_host_port("[::]:61000\n") == 61000
    with pytest.raises(RuntimeError, match="Could not parse host port"):
        _parse_docker_host_port("no-port-here")
