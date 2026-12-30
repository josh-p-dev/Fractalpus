"""Behavioral tests for Docker creative seat provisioner & CLI."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from fractalpus.commands import gh_docker_seats_cmd
from fractalpus.ghost_hands.crucibles import docker_creative_seat_provisioner as prov
from fractalpus.ghost_hands.docker_seat_runtime import compute_dynamic_seat_capacity
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityViolation,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError
from fractalpus.ghost_hands.seat_template_registry import SystemResources


def _fake_docker_runner(
    *,
    info_payload: dict | None = None,
    present_images: set[str] | None = None,
    probe_rc: int = 0,
):
    images = present_images if present_images is not None else set(prov.EXPECTED_SEAT_IMAGES)
    payload = (
        info_payload
        if info_payload is not None
        else {"ServerVersion": "27.0.3", "NCPU": 8, "Runtimes": {"nvidia": {}}}
    )

    def _run(args: list[str]):
        if args[:2] == ["info", "--format"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
        if args[:2] == ["image", "inspect"]:
            tag = args[2]
            return SimpleNamespace(
                returncode=0 if tag in images else 1,
                stdout="{}" if tag in images else "",
                stderr="" if tag in images else "No such image",
            )
        if args[:2] == ["run", "--rm"] and "probe" in args and "--probe" not in args:
            return SimpleNamespace(returncode=probe_rc, stdout="probe ok", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="unexpected")

    return _run


def test_dynamic_capacity_scales_monotonically_without_hard_caps() -> None:
    small = compute_dynamic_seat_capacity(mem_available_bytes=2 * 1024**3, cpu_count=2)
    medium = compute_dynamic_seat_capacity(mem_available_bytes=16 * 1024**3, cpu_count=16)
    large = compute_dynamic_seat_capacity(mem_available_bytes=128 * 1024**3, cpu_count=64)

    assert small["recommended_seats"] < medium["recommended_seats"] < large["recommended_seats"]

    source = Path(prov.__file__).read_text(encoding="utf-8")
    assert not re.search(r"\b(?:MAX_SEATS|MAX_WORKERS|HARD_CAP_)\b", source)


def test_gpu_classification_all_four_states_and_gpus_flag(tmp_path: Path) -> None:
    avail = prov.classify_gpu_status(
        prefer_gpu=True,
        gpu_host_available=True,
        docker_gpu_runtime_ready=True,
        gpu_details="RTX 4090, 24564 MiB",
    )
    assert avail["cuda_status"] == "available"
    assert avail["gpu_passthrough_ready"] is True
    assert avail["gpu_requested"] is True

    host_only = prov.classify_gpu_status(
        prefer_gpu=True,
        gpu_host_available=True,
        docker_gpu_runtime_ready=False,
        gpu_details="RTX 4090, 24564 MiB",
    )
    assert host_only["cuda_status"] == "host_only_no_docker_runtime"
    assert host_only["gpu_passthrough_ready"] is False
    assert host_only["gpu_requested"] is True

    unavail = prov.classify_gpu_status(
        prefer_gpu=True,
        gpu_host_available=False,
        docker_gpu_runtime_ready=False,
    )
    assert unavail["cuda_status"] == "unavailable"
    assert unavail["gpu_passthrough_ready"] is False
    assert unavail["gpu_requested"] is True

    disabled = prov.classify_gpu_status(
        prefer_gpu=False,
        gpu_host_available=True,
        docker_gpu_runtime_ready=True,
    )
    assert disabled["cuda_status"] == "disabled_by_request"
    assert disabled["gpu_passthrough_ready"] is False
    assert disabled["gpu_requested"] is False

    spec_on = prov.build_creative_seat_spec(
        "blender_gui_seat",
        output_dir=tmp_path,
        prefer_gpu=True,
        gpu_status=avail,
    )
    assert "--gpus" in spec_on["docker_cmd"]
    assert "all" in spec_on["docker_cmd"]

    spec_host_only = prov.build_creative_seat_spec(
        "blender_gui_seat",
        output_dir=tmp_path,
        prefer_gpu=True,
        gpu_status=host_only,
    )
    assert "--gpus" not in spec_host_only["docker_cmd"]
    assert spec_host_only["gpu_requested"] is True
    assert spec_host_only["cuda_status"] == "host_only_no_docker_runtime"

    spec_off = prov.build_creative_seat_spec(
        "blender_gui_seat",
        output_dir=tmp_path,
        prefer_gpu=False,
        gpu_status=disabled,
    )
    assert "--gpus" not in spec_off["docker_cmd"]
    assert spec_off["cuda_status"] == "disabled_by_request"


@pytest.mark.parametrize("seat_type", prov.CREATIVE_SEAT_TYPES)
def test_build_creative_seat_spec_for_all_seat_types(tmp_path: Path, seat_type: str) -> None:
    spec = prov.build_creative_seat_spec(
        seat_type,
        output_dir=tmp_path,
        display_num=42,
        prefer_gpu=False,
    )
    assert spec["seat_type"] == seat_type
    assert spec["display_num"] == 42
    assert spec["display"] == ":42"
    assert spec["desktop1_interference"] is False
    assert spec["env"]["GHOST_SEAT_INPUT_BACKEND"] == "uinput,xdotool_xtest"
    assert spec["env"]["GHOST_SEAT_ISOLATION"] == "container_virtual_display"
    assert spec["mount"].endswith(":/workspace/output:rw")
    assert spec["image_tag"] == prov.SEAT_IMAGE_MAP[seat_type]


def test_display_below_two_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=">= 2"):
        prov.build_creative_seat_spec("browser_seat", output_dir=tmp_path, display_num=1)


@pytest.mark.parametrize(
    "bad_arg",
    [
        "--headless",
        "--remote-debugging-port=9222",
        "bpy",
        "--background",
        "fluidsynth",
        "-renderproject",
        "Runtime.evaluate",
        "WM_SETTEXT",
        "osc_bypass",
    ],
)
def test_canon_law_1_rejects_banned_shortcuts(tmp_path: Path, bad_arg: str) -> None:
    with pytest.raises(InputPurityViolation) as exc_info:
        prov.build_creative_seat_spec(
            "browser_seat",
            output_dir=tmp_path,
            prefer_gpu=False,
            extra_args=[bad_arg],
        )
    assert exc_info.value.exit_code == INPUT_PURITY_EXIT_CODE == 3


def test_privacy_rail_accepts_captures_and_tmp_rejects_repo_traversal_unc(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    captures_dir = repo_root / ".ops" / "captures" / "showcase_proof"

    assert prov.validate_creative_output_mount(captures_dir, repo_root=repo_root) == captures_dir.resolve()
    assert prov.validate_creative_output_mount(tmp_path, repo_root=repo_root) == tmp_path.resolve()

    with pytest.raises(PrivatePathViolationError):
        prov.validate_creative_output_mount(repo_root / "fractalpus", repo_root=repo_root)

    with pytest.raises(PrivatePathViolationError):
        prov.validate_creative_output_mount(str(tmp_path / ".." / "escape"), repo_root=repo_root)

    with pytest.raises(PrivatePathViolationError):
        prov.validate_creative_output_mount(r"\\server\share\out", repo_root=repo_root)


def test_preflight_verification_level_honesty() -> None:
    res = SystemResources(available_ram_mb=16384, cpu_cores=8)
    unit = prov.preflight_creative_seats(
        live_probe=False,
        docker_runner=_fake_docker_runner(),
        host_resources=res,
    )
    assert unit["ok"] is True
    assert unit["verification_level"] == "unit_verified"
    assert unit["live_probe_executed"] is False
    assert unit["desktop1_interference"] is False

    live = prov.preflight_creative_seats(
        live_probe=True,
        docker_runner=_fake_docker_runner(probe_rc=0),
        host_resources=res,
    )
    assert live["ok"] is True
    assert live["verification_level"] == "live_verified"
    assert live["live_probe_executed"] is True
    assert live["live_probe_ok"] is True


def test_cli_main_exit_codes_and_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Exit 0: valid spec
    rc = gh_docker_seats_cmd.main(
        ["--spec", "browser_seat", "--output-dir", str(tmp_path), "--no-gpu", "--json"]
    )
    assert rc == 0
    spec_data = json.loads(capsys.readouterr().out)
    assert spec_data["seat_type"] == "browser_seat"
    assert spec_data["cuda_status"] == "disabled_by_request"

    # Exit 3: Canon Law 1 violation
    rc = gh_docker_seats_cmd.main(
        [
            "--spec",
            "browser_seat",
            "--output-dir",
            str(tmp_path),
            "--no-gpu",
            "--extra-arg=--headless",
            "--json",
        ]
    )
    assert rc == INPUT_PURITY_EXIT_CODE == 3
    err_data = json.loads(capsys.readouterr().out)
    assert err_data["exit_code"] == 3

    # Exit 2: privacy rail violation & invalid display
    repo_root = Path(__file__).resolve().parents[1]
    rc = gh_docker_seats_cmd.main(
        ["--spec", "browser_seat", "--output-dir", str(repo_root / "fractalpus"), "--no-gpu"]
    )
    assert rc == 2

    rc = gh_docker_seats_cmd.main(
        ["--spec", "browser_seat", "--output-dir", str(tmp_path), "--display", "1"]
    )
    assert rc == 2

    # Exit 1: failed preflight
    with patch.object(
        gh_docker_seats_cmd,
        "preflight_creative_seats",
        return_value={
            "ok": False,
            "verification_level": "unit_verified",
            "docker_available": False,
            "templates_ok": True,
            "gpu": {"cuda_status": "unavailable"},
            "dynamic_capacity": {"recommended_seats": 0},
        },
    ):
        rc = gh_docker_seats_cmd.main(["--preflight", "--json"])
        assert rc == 1
        pf_data = json.loads(capsys.readouterr().out)
        assert pf_data["ok"] is False
