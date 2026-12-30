"""Behavioral tests for Docker/GPU isolated hardware-input seat runtime and CLI."""

from __future__ import annotations

import json
import py_compile
from pathlib import Path

import pytest

from fractalpus.commands import ghost_hands_seats_cmd
from fractalpus.ghost_hands.docker_seat_runtime import (
    DockerSeatRuntime,
    compute_dynamic_seat_capacity,
)
from fractalpus.ghost_hands.hardware_seat_broker import (
    HardwareSeatBroker,
    SeatPlane,
    validate_input_purity,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_dynamic_seat_capacity_scales_without_invented_caps() -> None:
    """512 GB RAM + 128 vCPUs must yield >500 recommended seats with no arbitrary ceiling."""
    gib = 1024**3
    small = compute_dynamic_seat_capacity(mem_available_bytes=8 * gib, cpu_count=4)
    large = compute_dynamic_seat_capacity(mem_available_bytes=512 * gib, cpu_count=128)

    assert large["recommended_seats"] > 500
    assert large["recommended_seats"] > small["recommended_seats"]


def test_canon_law_1_input_purity() -> None:
    """Hardware input verbs pass; scripting/DOM/IPC shortcuts are rejected."""
    for allowed in ("mouse_move", "mouse_click", "mouse_drag", "key_press"):
        validate_input_purity(allowed)

    for banned in ("bpy", "wm_settext", "cdp", "urllib", "fluidsynth"):
        with pytest.raises((ValueError, PermissionError)):
            validate_input_purity(banned)


def test_desktop_1_isolation_refusal() -> None:
    """Desktop-1 / display-1 / primary desktop must be refused on DOCKER_GPU_SEAT."""
    broker = HardwareSeatBroker()

    with pytest.raises(PermissionError):
        broker.acquire_seat(plane=SeatPlane.DOCKER_GPU_SEAT, display_id=1)

    with pytest.raises(PermissionError):
        broker.acquire_seat(plane=SeatPlane.DOCKER_GPU_SEAT, desktop_id=1)

    with pytest.raises(PermissionError):
        broker.acquire_seat(plane=SeatPlane.DOCKER_GPU_SEAT, is_primary_desktop=True)

    runtime = DockerSeatRuntime()
    with pytest.raises((PermissionError, ValueError)):
        runtime.run_tier(1, broker=broker, base_display=1)


def test_broker_lease_release_and_runtime_wiring() -> None:
    """HardwareSeatBroker leases/releases DOCKER_GPU_SEAT, publishes world state, and wires runtime."""
    broker = HardwareSeatBroker()
    lease = broker.acquire_seat(plane=SeatPlane.DOCKER_GPU_SEAT)
    try:
        assert lease.plane == SeatPlane.DOCKER_GPU_SEAT
        assert lease.display_id >= 2
        if hasattr(broker, "publish_world_state"):
            entry = broker.publish_world_state(
                lease.seat_id,
                plane=SeatPlane.DOCKER_GPU_SEAT,
                dirty_tiles=("0,0",),
                frame_hash=f"display-{lease.display_id}-active",
            )
            assert entry.seat_id == lease.seat_id
            assert entry.plane == SeatPlane.DOCKER_GPU_SEAT
    finally:
        broker.release_seat(lease.seat_id)

    runtime = broker.create_docker_seat_runtime()
    assert isinstance(runtime, DockerSeatRuntime)


def test_cli_command_spec_and_entrypoints(capsys: pytest.CaptureFixture[str]) -> None:
    """Real CLI cell exposes COMMAND_SPEC and runs --help, probe --json, status --json."""
    assert ghost_hands_seats_cmd.COMMAND_SPEC.name == "ghost-hands-seats"

    rc_help = ghost_hands_seats_cmd.main(["--help"])
    assert rc_help == 0
    help_out = capsys.readouterr().out
    assert "probe" in help_out
    assert "bench" in help_out
    assert "status" in help_out
    assert "cleanup" in help_out

    rc_probe = ghost_hands_seats_cmd.main(["probe", "--json"])
    assert rc_probe == 0
    probe_payload = json.loads(capsys.readouterr().out)
    assert isinstance(probe_payload, dict)

    rc_status = ghost_hands_seats_cmd.main(["status", "--json"])
    assert rc_status == 0
    status_payload = json.loads(capsys.readouterr().out)
    assert status_payload["seat_plane"] == SeatPlane.DOCKER_GPU_SEAT.value
    assert "orphan_containers" in status_payload


def test_docker_seat_assets_exist_and_are_clean() -> None:
    """Dockerfile and seat_controller.py exist, compile cleanly, and avoid banned shortcuts."""
    dockerfile = REPO_ROOT / "docker" / "ghost_seat" / "Dockerfile"
    controller = REPO_ROOT / "docker" / "ghost_seat" / "seat_controller.py"

    assert dockerfile.is_file(), f"Missing {dockerfile}"
    assert controller.is_file(), f"Missing {controller}"

    py_compile.compile(str(controller), doraise=True)

    source_lower = controller.read_text(encoding="utf-8").lower()
    for banned in ("wm_settext", "import bpy", "import urllib", "fluidsynth", "devtools"):
        assert banned not in source_lower, f"Banned shortcut {banned!r} found in {controller}"
