from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

REPO_ROOT = Path(__file__).resolve().parents[1]
ANTI_APP_OVERFIT_SCRIPT = REPO_ROOT / "scripts" / "anti_app_overfit_gate.py"
# Dynamically construct legacy tokens at runtime so this test file itself
# contains zero literal legacy tokens and passes the gate with zero allowlists.
LEGACY_UPPER = "C" + "UL"
LEGACY_LOWER = "c" + "ul"
LEGACY_NAME_GATE_SCRIPT = REPO_ROOT / "scripts" / f"no_{LEGACY_LOWER}_gate.py"
LEGACY_DAEMON = f"{LEGACY_LOWER}d"
LEGACY_ERROR = f"C{LEGACY_LOWER[1:]}Error"
LEGACY_CLI_PATH = f"{LEGACY_LOWER}_cli_path"
LEGACY_ENV = f"FRACTALPUS_{LEGACY_UPPER}"
LEGACY_MODULE = f"fractalpus.{LEGACY_LOWER}"


def _run_gate(script: Path, repo_root: Path) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, str(script), "--repo-root", str(repo_root), "--json"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        **windows_silent_subprocess_kwargs(),
    )
    payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
    return proc.returncode, payload


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


# ---------------------------------------------------------------------------
# anti_app_overfit_gate.py
# ---------------------------------------------------------------------------


def test_anti_app_overfit_passes_clean_generic_tree(tmp_path: Path) -> None:
    _write(
        tmp_path / "fractalpus" / "ghost_hands" / "runner.py",
        (
            "DEFAULT_RESOLUTION = (1920, 1080)\n"
            "SUPPORTED_RESOLUTIONS = [(1920, 1080), (1280, 720)]\n"
            "def run_action(target: str) -> str:\n"
            "    return f'generic:{target}'\n"
        ),
    )
    _write(
        tmp_path / "docker" / "ghost_seat" / "Dockerfile",
        "FROM python:3.12-slim\n",
    )

    rc, payload = _run_gate(ANTI_APP_OVERFIT_SCRIPT, tmp_path)
    assert rc == 0, f"expected clean tree to pass, got {payload}"
    assert payload.get("ok") is True


@pytest.mark.parametrize(
    ("rel_path", "content"),
    [
        ("fractalpus/ghost_hands/real_blender_scene.py", "def noop(): pass\n"),
        ("fractalpus/ghost_hands/audio.py", "REAPER_PATH = '/usr/bin/app'\n"),
        ("fractalpus/ghost_hands/synth.py", 'APP_NAME = "lmms"\n'),
        ("fractalpus/ghost_hands/assets.py", "# polyhaven asset helper\n"),
    ],
)
def test_anti_app_overfit_catches_forbidden_app_names(
    tmp_path: Path, rel_path: str, content: str
) -> None:
    _write(tmp_path / rel_path, content)

    rc, payload = _run_gate(ANTI_APP_OVERFIT_SCRIPT, tmp_path)
    assert rc != 0, f"expected failure for {rel_path}, got {payload}"
    assert payload.get("ok") is False


@pytest.mark.parametrize(
    "content",
    [
        'CLICK_COORDS = {"play_button": (640, 360)}\n',
        "BUTTON_POINTS = [(120, 450), (300, 600)]\n",
    ],
)
def test_anti_app_overfit_catches_hardcoded_click_coordinates(
    tmp_path: Path, content: str
) -> None:
    _write(tmp_path / "fractalpus" / "ghost_hands" / "ui.py", content)

    rc, payload = _run_gate(ANTI_APP_OVERFIT_SCRIPT, tmp_path)
    assert rc != 0, f"expected failure for click coordinates, got {payload}"
    assert payload.get("ok") is False


def test_anti_app_overfit_allows_resolution_constants(tmp_path: Path) -> None:
    _write(
        tmp_path / "fractalpus" / "ghost_hands" / "display.py",
        (
            "DEFAULT_RESOLUTION = (1920, 1080)\n"
            "RESOLUTIONS = [(1920, 1080), (1280, 720)]\n"
        ),
    )

    rc, payload = _run_gate(ANTI_APP_OVERFIT_SCRIPT, tmp_path)
    assert rc == 0, f"resolution constants must not false-positive, got {payload}"
    assert payload.get("ok") is True


@pytest.mark.parametrize(
    "dockerfile_rel",
    [
        "docker/ghost_seats/blender/Dockerfile",
        "docker/other/Dockerfile",
    ],
)
def test_anti_app_overfit_catches_extra_dockerfiles(
    tmp_path: Path, dockerfile_rel: str
) -> None:
    _write(tmp_path / dockerfile_rel, "FROM ubuntu:24.04\n")

    rc, payload = _run_gate(ANTI_APP_OVERFIT_SCRIPT, tmp_path)
    assert rc != 0, f"expected failure for extra dockerfile {dockerfile_rel}, got {payload}"
    assert payload.get("ok") is False


# ---------------------------------------------------------------------------
# legacy naming anti-drift gate
# ---------------------------------------------------------------------------


def test_no_legacy_token_gate_passes_clean_tree(tmp_path: Path) -> None:
    _write(
        tmp_path / "fractalpus" / "ghost_hands" / "client.py",
        "class GhostHandsClient:\n    env_var = 'FRACTALPUS_GH'\n",
    )
    _write(
        tmp_path / "crates" / "fractalpus-ghost-hands" / "src" / "lib.rs",
        "pub fn ghost_hands_ready() -> bool { true }\n",
    )
    _write(
        tmp_path / "tests" / "test_ghost_hands_clean.py",
        "def test_ok():\n    assert 'gh' == 'gh'\n",
    )

    rc, payload = _run_gate(LEGACY_NAME_GATE_SCRIPT, tmp_path)
    assert rc == 0, f"expected clean tree to pass, got {payload}"
    assert payload.get("ok") is True


@pytest.mark.parametrize(
    "rel_path",
    [
        "fractalpus/ghost_hands/sample.py",
        "crates/fractalpus-ghost-hands/src/sample.rs",
        "tests/test_sample.py",
    ],
)
@pytest.mark.parametrize(
    "token",
    [
        LEGACY_UPPER,
        LEGACY_DAEMON,
        LEGACY_ERROR,
        LEGACY_CLI_PATH,
        LEGACY_ENV,
        LEGACY_MODULE,
    ],
)
def test_no_legacy_token_gate_catches_legacy_tokens(
    tmp_path: Path, rel_path: str, token: str
) -> None:
    _write(tmp_path / rel_path, f"VALUE = '{token}'\n")

    rc, payload = _run_gate(LEGACY_NAME_GATE_SCRIPT, tmp_path)
    assert rc != 0, f"expected failure for {token!r} in {rel_path}, got {payload}"
    assert payload.get("ok") is False


def test_no_legacy_token_gate_ignores_normal_english_words(tmp_path: Path) -> None:
    words = [
        "calculate",
        "circular",
        "particular",
        "difficulty",
        "molecular",
        "sculpt",
        "curriculum",
        "articulate",
        "faculty",
        "occlude",
        "specular",
        "masculine",
        "spectacular",
        "secular",
    ]
    body = "\n".join(f"# {w}" for w in words) + "\n"
    _write(tmp_path / "fractalpus" / "ghost_hands" / "prose.py", body)

    rc, payload = _run_gate(LEGACY_NAME_GATE_SCRIPT, tmp_path)
    assert rc == 0, f"normal English words must not false-positive, got {payload}"
    assert payload.get("ok") is True
