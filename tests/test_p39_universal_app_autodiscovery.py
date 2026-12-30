"""Tests for P39-1 (#5223) Universal App Auto-Discovery & Zero-Overfitting Control Surface Adaptation."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.ghost_hands.heavy_app_discovery import (
    AppDiscoverySpec,
    auto_discover_installed_apps,
    build_control_surface_profile,
    discover_app_binary,
    is_tkinter_or_stub_binary,
)
from fractalpus.ghost_hands.universal_apps import (
    WindowSurfaceMetadata,
    adapt_control_surface,
    is_tkinter_standin_window,
    validate_canon_law_1_action,
)


def _create_fake_executable(directory: Path, stem: str) -> Path:
    """Create a realistic fake executable file for the current OS platform."""
    directory.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        exe_path = directory / f"{stem}.exe"
        exe_path.write_bytes(b"MZ\x90\x00fake-pe-executable")
    else:
        exe_path = directory / stem
        exe_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        exe_path.chmod(exe_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return exe_path


def test_auto_discover_arbitrary_newly_installed_apps(tmp_path: Path) -> None:
    """Auto-discovers arbitrary newly installed apps without pre-registered specs."""
    custom_root = tmp_path / "custom_apps"
    expected_apps = ("krita", "zed", "vivaldi")
    created_paths = {name: _create_fake_executable(custom_root, name) for name in expected_apps}

    discovered = auto_discover_installed_apps(
        extra_roots=[custom_root],
        platform=sys.platform,
        include_defaults=False,
    )

    for app_id, expected_path in created_paths.items():
        assert app_id in discovered
        entry = discovered[app_id]
        assert entry.installed is True
        assert entry.status == "INSTALLED"
        assert entry.discovery_source == "auto_discovered"
        assert entry.binary_path is not None
        assert Path(entry.binary_path).resolve() == expected_path.resolve()


def test_zero_overfitting_control_surface_adaptation_with_jev_vision() -> None:
    """Adapts control surfaces dynamically from live UIA/X11 + Jev Vision without static tables."""
    krita_meta = {
        "window_title": "Krita - untitled.kra",
        "class_name": "Qt5QWindowIcon",
        "wm_class": "krita",
        "process_name": "krita.exe",
        "executable_path": r"C:\Apps\Krita\krita.exe",
        "bounds": (0, 0, 1920, 1080),
        "uia_controls": [
            {
                "control_id": "krita_brush_btn",
                "name": "Freehand Brush Tool",
                "role": "button",
                "bounds": (12, 84, 48, 120),
                "hardware_action_kind": "mouse_click",
            },
        ],
    }
    zed_meta = {
        "window_title": "Zed - main.rs",
        "class_name": "ZedWindow",
        "wm_class": "dev.zed.Zed",
        "process_name": "zed.exe",
        "executable_path": r"C:\Apps\Zed\zed.exe",
        "bounds": (100, 50, 1700, 950),
        "uia_controls": [
            {
                "control_id": "zed_command_palette",
                "name": "Command Palette",
                "role": "edit",
                "bounds": (520, 110, 1180, 150),
                "hardware_action_kind": "keyboard_shortcut",
            },
        ],
    }

    def deterministic_vision_grounder(meta: WindowSurfaceMetadata) -> list[dict[str, Any]]:
        if "krita" in meta.process_name.lower():
            return [
                {
                    "control_id": "krita_canvas_center",
                    "name": "Canvas Viewport",
                    "role": "canvas",
                    "bounds": (400, 200, 1500, 900),
                    "confidence": 0.96,
                    "hardware_action_kind": "mouse_drag",
                }
            ]
        return [
            {
                "control_id": "zed_editor_pane",
                "name": "Primary Editor Pane",
                "role": "document",
                "bounds": (300, 180, 1600, 880),
                "confidence": 0.94,
                "hardware_action_kind": "mouse_click",
            }
        ]

    krita_adaptation = adapt_control_surface(krita_meta, vision_grounder=deterministic_vision_grounder)
    zed_adaptation = adapt_control_surface(zed_meta, vision_grounder=deterministic_vision_grounder)

    for adaptation in (krita_adaptation, zed_adaptation):
        assert adaptation.rejected is False
        assert adaptation.vision_model == MODEL_SLUG_JEV_1_16_0
        assert adaptation.vision_grounded is True
        assert adaptation.hardcoded_coordinate_tables is False
        assert adaptation.canon_law_1_verified is True
        assert adaptation.hardware_input_only is True

    krita_bounds_by_id = {node.control_id: node.bounds for node in krita_adaptation.controls}
    zed_bounds_by_id = {node.control_id: node.bounds for node in zed_adaptation.controls}

    assert krita_bounds_by_id["krita_brush_btn"] == (12, 84, 48, 120)
    assert krita_bounds_by_id["krita_canvas_center"] == (400, 200, 1500, 900)
    assert zed_bounds_by_id["zed_command_palette"] == (520, 110, 1180, 150)
    assert zed_bounds_by_id["zed_editor_pane"] == (300, 180, 1600, 880)
    assert krita_bounds_by_id != zed_bounds_by_id


def test_canon_law_1_hardware_input_purity_rejects_hollowing() -> None:
    """Allows pure hardware input actions and rejects hollowing bypass channels."""
    assert validate_canon_law_1_action("mouse_click") == (True, None)
    assert validate_canon_law_1_action("keyboard_shortcut") == (True, None)

    for hollow_channel in ("bpy", "wm_settext", "cdp_runtime_evaluate", "reaper_renderproject"):
        allowed, reason = validate_canon_law_1_action("mouse_click", channel=hollow_channel)
        assert allowed is False
        assert reason is not None

    window_meta = {
        "window_title": "Blender 4.3",
        "class_name": "GHOST_WindowClass",
        "process_name": "blender.exe",
        "executable_path": r"C:\Apps\Blender\blender.exe",
        "uia_controls": [
            {
                "control_id": "valid_render_btn",
                "name": "Render Image",
                "role": "button",
                "bounds": (20, 20, 120, 50),
                "hardware_action_kind": "mouse_click",
            },
            {
                "control_id": "hollow_bpy_node",
                "name": "BPY Bypass",
                "role": "script",
                "bounds": (0, 0, 10, 10),
                "hardware_action_kind": "mouse_click",
                "channel": "bpy",
            },
            {
                "control_id": "hollow_wm_settext",
                "name": "WM_SETTEXT Bypass",
                "role": "edit",
                "bounds": (0, 0, 10, 10),
                "hardware_action_kind": "keyboard_type",
                "channel": "wm_settext",
            },
            {
                "control_id": "hollow_cdp",
                "name": "CDP Eval Bypass",
                "role": "script",
                "bounds": (0, 0, 10, 10),
                "hardware_action_kind": "mouse_click",
                "channel": "cdp_runtime_evaluate",
            },
            {
                "control_id": "hollow_reaper",
                "name": "REAPER RenderProject Bypass",
                "role": "script",
                "bounds": (0, 0, 10, 10),
                "hardware_action_kind": "mouse_click",
                "channel": "reaper_renderproject",
            },
        ],
    }

    adaptation = adapt_control_surface(window_meta)
    kept_ids = [node.control_id for node in adaptation.controls]
    assert kept_ids == ["valid_render_btn"]
    assert adaptation.canon_law_1_verified is True
    assert adaptation.hardware_input_only is True


def test_anti_tkinter_standin_rejection(tmp_path: Path) -> None:
    """Rejects Tkinter / wish / synthetic stand-in windows and binaries."""
    is_standin, reason = is_tkinter_standin_window(class_name="TkTopLevel")
    assert is_standin is True
    assert reason is not None

    adaptation = adapt_control_surface(
        {
            "window_title": "Fake Blender",
            "class_name": "TkTopLevel",
            "wm_class": "tk",
            "uia_controls": [
                {
                    "control_id": "fake_btn",
                    "name": "Fake Button",
                    "role": "button",
                    "bounds": (10, 10, 50, 30),
                    "hardware_action_kind": "mouse_click",
                }
            ],
        }
    )
    assert adaptation.rejected is True
    assert adaptation.controls == []
    assert adaptation.canon_law_1_verified is False

    stub_dir = tmp_path / "stub_apps"
    wish_bin = _create_fake_executable(stub_dir, "wish")
    tk_stub_bin = _create_fake_executable(stub_dir, "tkinter_stub")

    assert is_tkinter_or_stub_binary(wish_bin) is True
    assert is_tkinter_or_stub_binary(tk_stub_bin) is True

    spec = AppDiscoverySpec(
        app_id="fake_app",
        env_var="FRACTALPUS_FAKE_APP_BIN",
        which_aliases=("wish", "tkinter_stub"),
        exe_names_win=("wish.exe", "tkinter_stub.exe"),
    )
    discovered_single = discover_app_binary(
        "fake_app",
        spec=spec,
        platform=sys.platform,
        env={"FRACTALPUS_FAKE_APP_BIN": str(wish_bin)},
        which_fn=lambda _: str(tk_stub_bin),
    )
    assert discovered_single.installed is False

    discovered_auto = auto_discover_installed_apps(
        extra_roots=[stub_dir],
        platform=sys.platform,
        include_defaults=False,
    )
    assert "wish" not in discovered_auto
    assert "tkinter_stub" not in discovered_auto


def test_build_control_surface_profile_integration(tmp_path: Path) -> None:
    """Integrates auto-discovery with live control surface profile construction."""
    app_dir = tmp_path / "new_daw"
    _create_fake_executable(app_dir, "ardour")

    discovered = auto_discover_installed_apps(
        extra_roots=[app_dir],
        platform=sys.platform,
        include_defaults=False,
    )
    assert "ardour" in discovered

    def vision_grounder(_meta: WindowSurfaceMetadata) -> list[dict[str, Any]]:
        return [
            {
                "control_id": "ardour_transport_play",
                "name": "Transport Play",
                "role": "button",
                "bounds": (140, 42, 180, 74),
                "confidence": 0.95,
                "hardware_action_kind": "mouse_click",
            }
        ]

    profile = build_control_surface_profile(
        discovered["ardour"],
        window_meta={
            "window_title": "Ardour 8 - Session",
            "class_name": "ArdourWindow",
            "bounds": (0, 0, 1920, 1080),
        },
        vision_grounder=vision_grounder,
    )

    assert profile["app_id"] == "ardour"
    assert profile["installed"] is True
    assert profile["vision_model"] == MODEL_SLUG_JEV_1_16_0
    assert profile["canon_law_1_verified"] is True
    assert profile["hardware_input_only"] is True
    assert profile["hardcoded_coordinate_tables"] is False
    assert profile["rejected"] is False
    assert profile["adaptation"]["vision_grounded"] is True


def test_live_cli_entrypoint_adapt_surface() -> None:
    """Runs the real module CLI with --adapt-surface-json and verifies JSON output."""
    payload = {
        "window_title": "Krita - canvas.kra",
        "class_name": "Qt5QWindowIcon",
        "wm_class": "krita",
        "process_name": "krita.exe",
        "executable_path": r"C:\Apps\Krita\krita.exe",
        "bounds": [0, 0, 1920, 1080],
        "uia_controls": [
            {
                "control_id": "layer_add_btn",
                "name": "Add Paint Layer",
                "role": "button",
                "bounds": [1620, 880, 1660, 910],
                "hardware_action_kind": "mouse_click",
            }
        ],
    }

    worktree_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{worktree_root}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else str(worktree_root)
    )

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.ghost_hands.universal_apps",
            "--no-gpu",
            "--no-audio",
            "--adapt-surface-json",
            json.dumps(payload),
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(worktree_root),
        env=env,
    )

    assert result.returncode == 0, f"CLI failed: {result.stderr}"
    data = json.loads(result.stdout)
    assert data["vision_model"] == MODEL_SLUG_JEV_1_16_0
    assert data["canon_law_1_verified"] is True
    assert data["hardcoded_coordinate_tables"] is False
    assert data["rejected"] is False
