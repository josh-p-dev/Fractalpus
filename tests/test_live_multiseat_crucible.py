"""Behavioral tests for the live Docker/GPU multiseat crucible & CLI."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.live_multiseat_crucible import (
    CANON_INPUT_METHODS,
    InputPurityError,
    plan_headroom_tiers,
    probe_crucible_host,
    run_live_multiseat_crucible,
    sign_receipt,
    validate_crucible_input_methods,
    verify_receipt_signature,
)


def test_dynamic_headroom_scaling_linear_without_hardcoded_caps() -> None:
    """Seat capacity scales linearly with RAM/CPU telemetry with zero hardcoded clamps."""
    base_mem = 4 * 1024**3  # 4 GiB
    base_cpu = 4

    small = plan_headroom_tiers([10, 50, 100], mem_available_bytes=base_mem, cpu_count=base_cpu)
    large = plan_headroom_tiers(
        [10, 50, 100, 300],
        mem_available_bytes=base_mem * 10,
        cpu_count=base_cpu * 10,
    )

    assert small["headroom_governed_max_seats"] > 0
    assert large["headroom_governed_max_seats"] == small["headroom_governed_max_seats"] * 10
    assert 300 in large["planned_tiers"]
    assert large["skipped_tiers"] == []


@pytest.mark.parametrize(
    "forbidden_method",
    ["cdp_eval", "urllib", "wm_settext", "cli_shortcut"],
)
def test_canon_law_1_rejects_hollowing_input_methods(forbidden_method: str) -> None:
    """Canon Law 1 input purity rejects non-hardware hollowing shortcuts."""
    with pytest.raises(InputPurityError):
        validate_crucible_input_methods([forbidden_method])


def test_canon_law_1_accepts_genuine_hardware_input_methods() -> None:
    """Canon Law 1 accepts genuine OS hardware input primitives."""
    accepted = validate_crucible_input_methods(
        ["mouse_move", "mouse_click", "mouse_drag", "key_press"]
    )
    assert accepted == list(CANON_INPUT_METHODS)


def test_signed_receipt_verification_and_tamper_detection() -> None:
    """Valid signed receipts verify True; mutating any field invalidates the SHA-256."""
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "live_docker_executed": True,
        "headroom_governed_max_seats": 64,
        "tiers_requested": [10],
        "tiers_completed": [10],
        "pixel_delta_verified": True,
        "hardware_input_purity_verified": True,
        "desktop1_interference_count": 0,
        "orphan_containers": [],
    }
    signed = sign_receipt(payload)
    assert isinstance(signed["receipt_sha256"], str)
    assert len(signed["receipt_sha256"]) == 64
    assert verify_receipt_signature(signed) is True

    tampered_interference = dict(signed, desktop1_interference_count=1)
    assert verify_receipt_signature(tampered_interference) is False

    tampered_pixel = dict(signed, pixel_delta_verified=False)
    assert verify_receipt_signature(tampered_pixel) is False

    missing_sig = {k: v for k, v in signed.items() if k != "receipt_sha256"}
    assert verify_receipt_signature(missing_sig) is False


@pytest.mark.parametrize("bad_display", [0, 1, -5])
def test_desktop1_isolation_rejects_base_display_below_two(
    bad_display: int, tmp_path: Path
) -> None:
    """Desktop-1 isolation refuses any base_display < 2."""
    with pytest.raises(PermissionError):
        run_live_multiseat_crucible(
            tiers=(2,),
            base_display=bad_display,
            output_path=tmp_path / "blocked.json",
        )


def test_desktop1_non_interference_when_cursor_and_foreground_unchanged(
    tmp_path: Path,
) -> None:
    """Unchanged host cursor and foreground window yields desktop1_interference_count == 0."""

    class _IsolatedRuntime:
        image_tag = "fractalpus-ghost-seat:test"

        def probe(self) -> dict[str, Any]:
            return {
                "docker_available": True,
                "image_tag": self.image_tag,
                "image_exists": True,
                "telemetry": {
                    "mem_available_bytes": 16 * 1024**3,
                    "cpu_count": 8,
                    "docker_version": "27.0.0",
                },
                "host_cursor_pos": (100, 100),
            }

        def ensure_image(self, *, force_rebuild: bool = False) -> None:
            _ = force_rebuild

        def run_tier(
            self,
            seat_count: int,
            *,
            broker: Any,
            base_display: int,
        ) -> dict[str, Any]:
            assert base_display >= 2
            seats = [
                {
                    "seat_id": i,
                    "boot_latency_ms": 12.5 + i,
                    "pixel_delta_verified": True,
                    "pre_hash": f"pre-{i:04d}",
                    "post_hash": f"post-{i:04d}",
                }
                for i in range(seat_count)
            ]
            return {
                "ok": True,
                "desktop_1_cursor_steal": False,
                "elapsed_s": 0.42,
                "per_seat_rss_mb_avg": 18.0,
                "container_output": {
                    "seats": seats,
                    "input_methods_used": list(CANON_INPUT_METHODS),
                },
            }

        def cleanup_orphans(self) -> list[str]:
            return []

        def list_orphan_containers(self) -> list[str]:
            return []

    out_file = tmp_path / "receipt.json"
    receipt = run_live_multiseat_crucible(
        tiers=(2,),
        base_display=100,
        output_path=out_file,
        runtime=_IsolatedRuntime(),  # type: ignore[arg-type]
    )

    assert receipt["desktop1_interference_count"] == 0
    assert receipt["pixel_delta_verified"] is True
    assert receipt["hardware_input_purity_verified"] is True
    assert receipt["orphan_containers"] == []
    assert verify_receipt_signature(receipt) is True
    assert out_file.exists()
    persisted = json.loads(out_file.read_text(encoding="utf-8"))
    assert verify_receipt_signature(persisted) is True


def test_live_command_discovery_and_dispatch(capsys: pytest.CaptureFixture[str]) -> None:
    """Live fractalpus.commands discovery exposes gh-multiseat-crucible and dispatches cleanly."""
    from fractalpus.commands import discover_commands

    commands = discover_commands()
    spec = commands.get("gh-multiseat-crucible")
    assert spec is not None
    assert spec.dispatch is not None

    rc = spec.dispatch(["--probe-only", "--json"])
    assert rc == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert "headroom_governed_max_seats" in payload
    assert isinstance(payload["headroom_governed_max_seats"], int)
    assert "docker_available" in payload
    assert isinstance(payload["docker_available"], bool)


def test_cli_help_and_probe_only_json() -> None:
    """CLI exposes gh-multiseat-crucible --help and --probe-only --json."""
    help_proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "gh-multiseat-crucible", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_proc.returncode == 0, help_proc.stderr
    assert "gh-multiseat-crucible" in help_proc.stdout

    probe_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "gh-multiseat-crucible",
            "--probe-only",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe_proc.returncode == 0, probe_proc.stderr
    payload = json.loads(probe_proc.stdout)
    assert "headroom_governed_max_seats" in payload
    assert isinstance(payload["headroom_governed_max_seats"], int)


def test_live_docker_seat_execution(tmp_path: Path) -> None:
    """Run a real 2-seat Docker crucible tier when the Docker daemon is reachable."""
    probe = probe_crucible_host()
    if not probe.get("docker_available", False):
        pytest.skip("Docker daemon not reachable on this host")

    out_file = tmp_path / "multiseat_live_tier2.json"
    receipt = run_live_multiseat_crucible(
        tiers=(2,),
        base_display=100,
        output_path=out_file,
    )

    assert receipt["live_docker_executed"] is True
    assert receipt["pixel_delta_verified"] is True
    assert receipt["hardware_input_purity_verified"] is True
    assert receipt["desktop1_interference_count"] == 0
    assert receipt["orphan_containers"] == []
    assert verify_receipt_signature(receipt) is True
    assert out_file.exists()
