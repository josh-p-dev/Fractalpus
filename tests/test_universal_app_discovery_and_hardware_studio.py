"""Behavioral tests for universal heavy-app discovery and Canon Law 1 hardware studio workflow."""

from __future__ import annotations

import itertools
import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    HeavyAppBinaryInfo,
    InputPurityViolationError,
    _encode_rgb_png,
    detect_heavy_app_binaries,
    verify_purity_receipt_chain,
)
from fractalpus.ghost_hands.heavy_app_discovery import (
    DiscoveredAppBinary,
    discover_app_binary,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError
from fractalpus.ghost_hands.studio_hardware_workflow import (
    StudioWorkflowStep,
    build_studio_workflow_plan,
    generate_cubic_bezier_trajectory,
    run_studio_hardware_workflow,
)


def _make_png(width: int, height: int, color: tuple[int, int, int]) -> bytes:
    return _encode_rgb_png(width, height, bytearray(list(color) * (width * height)))


def _no_which(_name: str) -> str | None:
    return None


def test_localappdata_discovery_finds_blender_and_ignores_cache_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_app = tmp_path / "LocalAppData"
    blender_exe = local_app / "Blender Foundation" / "Blender 5.3" / "blender.exe"
    blender_exe.parent.mkdir(parents=True, exist_ok=True)
    blender_exe.write_bytes(b"fake-blender-bin")

    # Cache directory must never cause a false positive
    cache_dir = local_app / "Blender Foundation" / "Blender" / "Cache" / "blender.exe"
    cache_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    env = {
        "LOCALAPPDATA": str(local_app),
        "ProgramFiles": str(tmp_path / "NoPF"),
        "ProgramFiles(x86)": str(tmp_path / "NoPF86"),
        "USERPROFILE": str(tmp_path / "NoUser"),
    }

    found = discover_app_binary(
        "blender",
        repo_root=tmp_path,
        platform="win32",
        env=env,
        which_fn=_no_which,
    )
    assert found.installed is True
    assert found.status == "INSTALLED"
    assert found.discovery_source == "localappdata"
    assert found.binary_path is not None
    assert Path(found.binary_path).resolve() == blender_exe.resolve()


def test_program_files_version_sorting_prefers_highest_version(tmp_path: Path) -> None:
    pf = tmp_path / "ProgramFiles"
    b42 = pf / "Blender Foundation" / "Blender 4.2" / "blender.exe"
    b53 = pf / "Blender Foundation" / "Blender 5.3" / "blender.exe"
    b42.parent.mkdir(parents=True, exist_ok=True)
    b53.parent.mkdir(parents=True, exist_ok=True)
    b42.write_bytes(b"4.2")
    b53.write_bytes(b"5.3")

    env = {
        "LOCALAPPDATA": str(tmp_path / "NoLocal"),
        "ProgramFiles": str(pf),
        "ProgramFiles(x86)": str(tmp_path / "NoPF86"),
        "USERPROFILE": str(tmp_path / "NoUser"),
    }
    found = discover_app_binary(
        "blender",
        repo_root=tmp_path,
        platform="win32",
        env=env,
        which_fn=_no_which,
    )
    assert found.installed is True
    assert found.discovery_source == "program_files"
    assert Path(found.binary_path or "").resolve() == b53.resolve()


def test_env_override_takes_top_priority(tmp_path: Path) -> None:
    override_bin = tmp_path / "custom" / "blender.exe"
    override_bin.parent.mkdir(parents=True, exist_ok=True)
    override_bin.write_bytes(b"override")

    env = {
        "FRACTALPUS_BLENDER_BIN": str(override_bin),
        "LOCALAPPDATA": str(tmp_path / "NoLocal"),
        "ProgramFiles": str(tmp_path / "NoPF"),
    }
    found = discover_app_binary(
        "blender",
        repo_root=tmp_path,
        platform="win32",
        env=env,
        which_fn=lambda _n: str(tmp_path / "other" / "blender.exe"),
    )
    assert found.installed is True
    assert found.discovery_source == "env_override"
    assert Path(found.binary_path or "").resolve() == override_bin.resolve()


def test_detect_heavy_app_binaries_delegates_and_returns_compat_type() -> None:
    results = detect_heavy_app_binaries(("chrome", "blender"), which_fn=_no_which)
    assert set(results.keys()) == {"chrome", "blender"}
    for info in results.values():
        assert isinstance(info, HeavyAppBinaryInfo)
        assert info.status in ("INSTALLED", "MISSING_BINARY")


def test_generate_cubic_bezier_trajectory_smooth_no_teleport() -> None:
    pts = generate_cubic_bezier_trajectory((10, 20), (110, 220), steps=16)
    assert len(pts) == 17
    assert pts[0] == (10, 20)
    assert pts[-1] == (110, 220)
    # No single hop should teleport more than 25% of total distance
    total_dist = ((100 ** 2) + (200 ** 2)) ** 0.5
    for p0, p1 in itertools.pairwise(pts):
        step_dist = (((p1[0] - p0[0]) ** 2) + ((p1[1] - p0[1]) ** 2)) ** 0.5
        assert step_dist < total_dist * 0.25


def test_build_studio_workflow_plan_planes_and_desktop1_hijack_refusal() -> None:
    win_plan = build_studio_workflow_plan(plane="desktop2_windows", isolated=True)
    assert win_plan.plane == "desktop2_windows"
    assert win_plan.isolated is True
    assert all(s.input_backend == "win32_sendinput" for s in win_plan.steps)

    docker_plan = build_studio_workflow_plan(plane="docker_seat", isolated=True)
    assert docker_plan.plane == "docker_seat"
    assert all(s.input_backend == "x11_xtest" for s in docker_plan.steps)

    with pytest.raises(InputPurityViolationError):
        build_studio_workflow_plan(plane="desktop2_windows", isolated=False)


def test_run_studio_hardware_workflow_missing_binary_is_honest(tmp_path: Path) -> None:
    def _all_missing(apps):
        return {
            app: DiscoveredAppBinary(
                app_id=app,
                installed=False,
                binary_path=None,
                discovery_source="missing",
                version=None,
                searched_roots_count=1,
                status="MISSING_BINARY",
            )
            for app in apps
        }

    result = run_studio_hardware_workflow(
        apps=("blender",),
        plane="desktop2_windows",
        isolated=True,
        live=False,
        repo_root=tmp_path,
        binary_detector=_all_missing,
    )
    assert result["stages"][0]["status"] == "MISSING_BINARY"
    assert result["live_verified"] is False
    assert result["purity_chain_verified"] is True


def test_run_studio_hardware_workflow_rejects_banned_shortcuts_and_zero_delta(tmp_path: Path) -> None:
    fake_bin = tmp_path / "blender.exe"
    fake_bin.write_bytes(b"bin")

    def _installed(apps):
        return {
            app: DiscoveredAppBinary(
                app_id=app,
                installed=True,
                binary_path=str(fake_bin),
                discovery_source="env_override",
                version="5.3",
                searched_roots_count=1,
                status="INSTALLED",
            )
            for app in apps
        }

    before = _make_png(64, 64, (10, 20, 30))
    after = _make_png(64, 64, (200, 210, 220))

    def _banned_exec(_step: StudioWorkflowStep, _info: DiscoveredAppBinary):
        return {
            "before_png": before,
            "after_png": after,
            "command": ["blender", "--background", "--python", "script.py"],
        }

    with pytest.raises(InputPurityViolationError):
        run_studio_hardware_workflow(
            apps=("blender",),
            repo_root=tmp_path,
            binary_detector=_installed,
            step_executor=_banned_exec,
        )

    def _zero_delta_exec(_step: StudioWorkflowStep, _info: DiscoveredAppBinary):
        return {"before_png": before, "after_png": before}

    with pytest.raises(InputPurityViolationError):
        run_studio_hardware_workflow(
            apps=("blender",),
            repo_root=tmp_path,
            binary_detector=_installed,
            step_executor=_zero_delta_exec,
        )


def test_run_studio_hardware_workflow_privacy_rail_and_signed_receipt(tmp_path: Path) -> None:
    fake_bin = tmp_path / "blender.exe"
    fake_bin.write_bytes(b"bin")

    def _installed(apps):
        return {
            app: DiscoveredAppBinary(
                app_id=app,
                installed=True,
                binary_path=str(fake_bin),
                discovery_source="env_override",
                version="5.3",
                searched_roots_count=1,
                status="INSTALLED",
            )
            for app in apps
        }

    with pytest.raises(PrivatePathViolationError):
        run_studio_hardware_workflow(
            apps=("blender",),
            repo_root=tmp_path,
            output_dir=tmp_path / "outside_captures",
            binary_detector=_installed,
        )

    result = run_studio_hardware_workflow(
        apps=("blender",),
        repo_root=tmp_path,
        binary_detector=_installed,
    )
    assert result["purity_chain_verified"] is True
    verified, reason = verify_purity_receipt_chain(result["purity_receipt"])
    assert verified is True, reason
    assert result["hud_frame_paths"]
    for p in result["hud_frame_paths"]:
        hud_path = Path(p)
        assert hud_path.is_file()
        assert ".ops" in hud_path.parts and "captures" in hud_path.parts


def test_cli_module_entrypoints_end_to_end(tmp_path: Path) -> None:
    for args in (
        ["discover", "--json"],
        ["plan", "--plane", "desktop2_windows", "--json"],
        ["run", "--dry-verify", "--json"],
    ):
        proc = subprocess.run(
            [sys.executable, "-m", "fractalpus.commands.studio_hardware_cmd", *args],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"{args} failed: {proc.stderr}"
        parsed = json.loads(proc.stdout)
        assert isinstance(parsed, dict)

        if args[0] == "run":
            receipt_path = parsed.get("purity_receipt_path")
            assert receipt_path and Path(receipt_path).is_file()
            verify_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "fractalpus.commands.studio_hardware_cmd",
                    "verify-receipt",
                    "--receipt",
                    receipt_path,
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            assert verify_proc.returncode == 0, verify_proc.stderr
            verify_out = json.loads(verify_proc.stdout)
            assert verify_out["verified"] is True
