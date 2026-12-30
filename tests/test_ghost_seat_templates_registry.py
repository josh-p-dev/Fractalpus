"""Behavioral tests for ghost seat container templates, registry, and CLI."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import discover_commands, get_command_spec
from fractalpus.commands.gh_templates_cmd import cmd_gh_templates, register_parser
from fractalpus.ghost_hands.input_purity_gate import INPUT_PURITY_EXIT_CODE
from fractalpus.ghost_hands.seat_template_registry import (
    SystemResources,
    default_templates_dir,
    discover_templates,
    estimate_concurrency,
    render_template_plan,
    validate_all_templates,
    validate_template,
)

EXPECTED_TEMPLATE_IDS = {"browser_seat", "blender_gui_seat", "audio_gui_seat"}


def _build_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="fractalpus")
    subparsers = root.add_subparsers(dest="command")
    register_parser(subparsers)
    return root


def _write_custom_template(
    tmp_path: Path,
    *,
    template_id: str = "custom_seat",
    dockerfile_name: str = "custom_seat.Dockerfile",
    dockerfile_body: str,
    input_backends: list[str] | None = None,
    gpu_passthrough: dict[str, Any] | None = None,
    isolation: dict[str, Any] | None = None,
) -> Path:
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir(parents=True, exist_ok=True)
    (templates_dir / dockerfile_name).write_text(dockerfile_body, encoding="utf-8")

    manifest = {
        "schema_version": "1.0",
        "canon_law": "hybrid_read_hardware_write_only",
        "templates": [
            {
                "id": template_id,
                "name": "Custom Test Seat",
                "category": "browser",
                "dockerfile": dockerfile_name,
                "display_stack": ["x11", "wayland"],
                "input_backends": (
                    input_backends
                    if input_backends is not None
                    else ["xdotool_xtest", "uinput"]
                ),
                "gpu_passthrough": (
                    gpu_passthrough
                    if gpu_passthrough is not None
                    else {
                        "dri_device": "/dev/dri",
                        "nvidia_visible_devices": "all",
                        "nvidia_driver_capabilities": "graphics,utility,compute",
                    }
                ),
                "isolation": (
                    isolation
                    if isolation is not None
                    else {
                        "desktop1_interference": False,
                        "virtual_display": ":99",
                        "wayland_display": "wayland-0",
                    }
                ),
                "resource_footprint": {
                    "min_ram_mb": 1024,
                    "recommended_ram_mb": 2048,
                    "min_cpu_cores": 1,
                },
                "default_image_tag": "fractalpus/ghost-seat-custom:test",
                "build_context": ".",
            }
        ],
    }
    (templates_dir / "seat_template_manifest.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )
    return templates_dir


VALID_DOCKERFILE = """FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends \\
    xvfb openbox weston xdotool libxtst6 libevdev2 libgl1-mesa-dri mesa-vulkan-drivers libegl1 chromium
ENV DISPLAY=:99
ENV WAYLAND_DISPLAY=wayland-0
ENV XDG_RUNTIME_DIR=/tmp/xdg-runtime
ENV NVIDIA_VISIBLE_DEVICES=all
ENV NVIDIA_DRIVER_CAPABILITIES=graphics,utility,compute
ENV GHOST_SEAT_INPUT_BACKEND=uinput,xdotool_xtest
ENV GHOST_SEAT_ISOLATION=container_virtual_display
ENV GHOST_SEAT_GPU_DEVICE=/dev/dri
LABEL seat.type="browser" seat.input="xtest,uinput" seat.gpu="/dev/dri" desktop1_interference="false"
CMD ["sh", "-c", "Xvfb :99 -screen 0 1920x1080x24 & openbox & exec chromium --no-sandbox"]
"""


def test_cli_command_spec_registered() -> None:
    specs = discover_commands()
    assert "gh-templates" in specs
    spec = get_command_spec("gh-templates")
    assert spec is not None
    assert spec.name == "gh-templates"
    assert spec.group == "ghost-hands"


def test_list_discovers_all_templates_and_scales_linearly(
    capsys: pytest.CaptureFixture[str],
) -> None:
    templates_dir = default_templates_dir()
    specs = discover_templates(templates_dir)
    assert {s.id for s in specs} == EXPECTED_TEMPLATE_IDS

    # Verify linear scaling with injected SystemResources (no invented cap).
    small_res = SystemResources(available_ram_mb=16 * 1024, cpu_cores=8)
    large_res = SystemResources(available_ram_mb=128 * 1024, cpu_cores=64)
    for spec in specs:
        est_small = estimate_concurrency(spec, small_res)
        est_large = estimate_concurrency(spec, large_res)
        assert est_small.recommended_concurrent_seats > 0
        assert est_large.recommended_concurrent_seats > est_small.recommended_concurrent_seats
        # 8x RAM and 8x CPU minus small constant OS reserve yields > 7x seats.
        ratio = est_large.recommended_concurrent_seats / est_small.recommended_concurrent_seats
        assert ratio >= 7.0, f"{spec.id}: expected ~8x scaling, got {ratio:.2f}x"

    # CLI `list --json`
    parser = _build_parser()
    args = parser.parse_args(["gh-templates", "list", "--json"])
    rc = cmd_gh_templates(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert {t["id"] for t in payload["templates"]} == EXPECTED_TEMPLATE_IDS
    for entry in payload["templates"]:
        assert "concurrency" in entry
        assert "recommended_concurrent_seats" in entry["concurrency"]


def test_validate_passes_on_real_templates(
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = validate_all_templates(default_templates_dir())
    assert result["ok"] is True
    assert result["exit_code"] == 0
    assert {r["template_id"] for r in result["results"]} == EXPECTED_TEMPLATE_IDS
    for item in result["results"]:
        assert item["ok"] is True
        assert item["exit_code"] == 0
        assert item["violations"] == []

    # CLI `validate --json`
    parser = _build_parser()
    args = parser.parse_args(["gh-templates", "validate", "--json"])
    rc = cmd_gh_templates(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["exit_code"] == 0


def test_render_produces_isolated_hardware_plans(
    capsys: pytest.CaptureFixture[str],
) -> None:
    templates_dir = default_templates_dir()
    specs = discover_templates(templates_dir)
    parser = _build_parser()

    for spec in specs:
        plan = render_template_plan(spec, templates_dir, gpu=True)
        assert plan.build_cmd[0:2] == ["docker", "build"]
        assert plan.run_cmd[0:2] == ["docker", "run"]
        joined_run = " ".join(plan.run_cmd)
        assert "--device /dev/uinput" in joined_run
        assert "--device /dev/dri" in joined_run
        assert "DISPLAY=:99" in joined_run
        assert "/tmp/.X11-unix" not in joined_run

        args = parser.parse_args(
            ["gh-templates", "render", "--template", spec.id, "--json"]
        )
        rc = cmd_gh_templates(args)
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["template_id"] == spec.id
        run_str = " ".join(payload["run_cmd"])
        assert "--device /dev/uinput" in run_str
        assert "--device /dev/dri" in run_str
        assert "DISPLAY=:99" in run_str
        assert "/tmp/.X11-unix" not in run_str


@pytest.mark.parametrize(
    "banned_line",
    [
        "CMD blender --background scene.blend",
        "RUN python3 -c \"import bpy\"",
        "RUN apt-get install -y fluidsynth",
        "CMD reaper -renderproject session.rpp",
        "# Runtime.evaluate shortcut",
        "CMD chromium --headless",
    ],
)
def test_validate_rejects_poisoned_dockerfiles(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    banned_line: str,
) -> None:
    poisoned = VALID_DOCKERFILE + f"\n{banned_line}\n"
    templates_dir = _write_custom_template(tmp_path, dockerfile_body=poisoned)
    spec = discover_templates(templates_dir)[0]

    res = validate_template(spec, templates_dir)
    assert res.ok is False
    assert res.exit_code == INPUT_PURITY_EXIT_CODE
    assert len(res.violations) > 0

    parser = _build_parser()
    args = parser.parse_args(
        [
            "gh-templates",
            "validate",
            "--templates-dir",
            str(templates_dir),
            "--json",
        ]
    )
    rc = cmd_gh_templates(args)
    assert rc == INPUT_PURITY_EXIT_CODE
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["exit_code"] == INPUT_PURITY_EXIT_CODE


def test_validate_rejects_missing_uinput_hook(tmp_path: Path) -> None:
    body = VALID_DOCKERFILE.replace("uinput", "none").replace("xdotool", "none")
    templates_dir = _write_custom_template(
        tmp_path,
        dockerfile_body=body,
        input_backends=["xdotool_xtest"],
    )
    spec = discover_templates(templates_dir)[0]
    res = validate_template(spec, templates_dir)
    assert res.ok is False
    assert res.exit_code == INPUT_PURITY_EXIT_CODE
    assert len(res.violations) > 0


def test_validate_rejects_missing_gpu_passthrough_hook(tmp_path: Path) -> None:
    body = VALID_DOCKERFILE.replace("/dev/dri", "/dev/null").replace(
        "NVIDIA_VISIBLE_DEVICES=all", "NO_GPU=1"
    )
    templates_dir = _write_custom_template(
        tmp_path,
        dockerfile_body=body,
        gpu_passthrough={},
    )
    spec = discover_templates(templates_dir)[0]
    res = validate_template(spec, templates_dir)
    assert res.ok is False
    assert res.exit_code == INPUT_PURITY_EXIT_CODE
    assert len(res.violations) > 0
