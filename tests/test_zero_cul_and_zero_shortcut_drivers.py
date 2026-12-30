"""Regression tests verifying removal of shortcut drivers, CUL scripts, and FPS caps."""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

from fractalpus.ghost_hands import watch_server as watch_server_mod
from fractalpus.ghost_hands.watch_server import WatchServer

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_shortcut_drivers_absent() -> None:
    forbidden = [
        REPO_ROOT / "fractalpus" / "ghost_hands" / "heavy_app_drivers" / "blender_bpy_driver.py",
        REPO_ROOT / "fractalpus" / "ghost_hands" / "heavy_app_drivers" / "daw_osc_midi_driver.py",
    ]
    existing = [str(p.relative_to(REPO_ROOT)) for p in forbidden if p.exists()]
    assert not existing, f"Shortcut driver files must be removed: {existing}"


def test_no_cul_scripts_present() -> None:
    scripts_dir = REPO_ROOT / "scripts"
    cul_files = sorted(
        str(p.relative_to(REPO_ROOT)) for p in scripts_dir.glob("cul_*") if p.is_file()
    )
    assert not cul_files, f"Legacy scripts/cul_* files must be removed: {cul_files}"


def test_watch_server_has_no_max_fps_cap() -> None:
    assert not hasattr(watch_server_mod, "MAX_FPS")

    source_path = REPO_ROOT / "fractalpus" / "ghost_hands" / "watch_server.py"
    source = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(source_path))

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "MAX_FPS":
            pytest.fail("watch_server.py must not define or reference MAX_FPS")
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "MAX_FPS":
                    pytest.fail("watch_server.py must not assign MAX_FPS")


@pytest.mark.parametrize("explicit_fps", [30.0, 60.0])
def test_watch_server_honors_explicit_fps_above_10(explicit_fps: float, tmp_path: Path) -> None:
    server = WatchServer(repo_root=tmp_path, target_fps=explicit_fps)
    assert server.aimd.max_fps is None
    assert server.target_fps == pytest.approx(explicit_fps)

    status = server.get_status_payload()
    assert status["max_fps"] is None
    assert status["target_fps"] == pytest.approx(explicit_fps)


@pytest.mark.parametrize(
    "module_name",
    [
        "fractalpus.ghost_hands",
        "fractalpus.ghost_hands.heavy_app_drivers",
        "fractalpus.ghost_hands.web_swarm",
        "fractalpus.ghost_hands.watch_server",
        "fractalpus.commands.hands_cmd",
    ],
)
def test_ghost_hands_modules_import_cleanly(module_name: str) -> None:
    mod = importlib.import_module(module_name)
    assert mod is not None
