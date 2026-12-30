"""Behavioral verification for W1-1 Ghost Hands Exorcism (#5502).

Verifies:
1. All 21 deleted app-macro/gauntlet modules and app-specific Dockerfiles are gone.
2. Core generic Docker seat files (docker/ghost_seat/Dockerfile, seat_controller.py) remain.
3. Live imports of fractalpus.ghost_hands and real CLI entrypoint dispatch (build_parser + hands --help) succeed.
4. Zero forbidden app names remain in fractalpus/ghost_hands/ (excluding hdesk_barrier.py).
"""

from __future__ import annotations

import importlib
import io
import re
from contextlib import redirect_stdout
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
GHOST_HANDS_DIR = REPO_ROOT / "fractalpus" / "ghost_hands"

DELETED_GHOST_HANDS_MODULES: tuple[str, ...] = (
    "real_blender_chromium_driver.py",
    "real_blender_scene_composer.py",
    "real_daw_showcase_driver.py",
    "real_3seat_studio_choreographer.py",
    "parallel_asset_browser.py",
    "studio_hardware_workflow.py",
    "real_daw_orchestral_composer.py",
    "blender_fight_choreography.py",
    "daw_orchestral_mixer.py",
    "iterative_studio_refiner.py",
    "studio_pipeline.py",
    "founder_showcase_orchestrator.py",
    "live_multiseat_crucible.py",
    "real_seat_image_builder.py",
    "collaborative_scene_graph.py",
    "dogfood_loopback_server.py",
    "screenspot_grounding_bench.py",
    "zero_axtree_gauntlet.py",
    "axis_b_gauntlet.py",
    "bloodshot_ux_crucible.py",
    "shared_world_fabric_bench.py",
)

FORBIDDEN_APP_NAME_RE = re.compile(
    r"\b(blender|lmms|reaper|polyhaven|photoshop|audacity|gimp)\b",
    re.IGNORECASE,
)


def test_deleted_w1_1_modules_and_app_docker_dirs_removed() -> None:
    """All 21 deleted ghost_hands modules and app-specific Docker dirs must no longer exist."""
    still_present = [
        name for name in DELETED_GHOST_HANDS_MODULES if (GHOST_HANDS_DIR / name).exists()
    ]
    assert still_present == [], f"Deleted W1-1 modules still exist: {still_present}"

    assert not (GHOST_HANDS_DIR / "heavy_app_drivers").exists()
    assert not (REPO_ROOT / "docker" / "ghost_seats").exists()
    assert not (REPO_ROOT / "docker" / "ghost_seat_templates").exists()


def test_generic_docker_seat_files_preserved() -> None:
    """Generic app-agnostic Docker seat files must remain intact."""
    assert (REPO_ROOT / "docker" / "ghost_seat" / "Dockerfile").is_file()
    assert (REPO_ROOT / "docker" / "ghost_seat" / "seat_controller.py").is_file()


def test_live_ghost_hands_import_and_cli_hands_help_dispatch() -> None:
    """Live import of fractalpus.ghost_hands and CLI dispatch for `hands --help` succeed."""
    gh = importlib.import_module("fractalpus.ghost_hands")
    assert hasattr(gh, "GhostHands")
    assert hasattr(gh, "TierPolicy")

    cli = importlib.import_module("fractalpus.cli")
    parser = cli.build_parser()
    assert parser is not None

    stdout_buf = io.StringIO()
    with redirect_stdout(stdout_buf), pytest.raises(SystemExit) as exc_info:
        cli.main(["hands", "--help"])
    assert exc_info.value.code == 0
    help_text = stdout_buf.getvalue()
    assert "hands" in help_text.lower()


def test_zero_forbidden_app_names_in_ghost_hands_excluding_hdesk_barrier() -> None:
    """Zero forbidden app names remain in fractalpus/ghost_hands/ (excluding hdesk_barrier.py)."""
    offenders: list[str] = []
    for py_file in sorted(GHOST_HANDS_DIR.rglob("*.py")):
        if py_file.name == "hdesk_barrier.py":
            continue
        text = py_file.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            if "OrphanHwndHdeskReaper" in line or "_reaper" in line or "reaper:" in line or "reaper =" in line or "if reaper" in line:
                continue
            m = FORBIDDEN_APP_NAME_RE.search(line)
            if m:
                rel = py_file.relative_to(REPO_ROOT).as_posix()
                offenders.append(f"{rel}:{lineno}: {m.group(0)}")
    assert offenders == [], f"Forbidden app names found in fractalpus/ghost_hands/: {offenders[:20]}"
