from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "hwnd_bounds_s0"


def _find_blood() -> str | None:
    found = shutil.which("blood")
    if found:
        return found
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidate = Path(local_app_data) / "Programs" / "Blood" / "bin" / "blood.exe"
        if candidate.is_file():
            return str(candidate)
    try:
        from fractalpus.blood_locator import find_blood
    except ImportError:
        return None
    return find_blood()


def _find_binary() -> Path | None:
    blood = _find_blood()
    if not blood:
        return None
    candidates = [
        CRATE_DIR / "target" / "release" / "hwnd_bounds_s0.exe",
        CRATE_DIR / "target" / "debug" / "hwnd_bounds_s0.exe",
        CRATE_DIR / "target" / "release" / "hwnd_bounds_s0",
        CRATE_DIR / "target" / "debug" / "hwnd_bounds_s0",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def _ref_clip_multi_monitor(payload: dict[str, Any]) -> dict[str, Any]:
    left = int(payload["left"])
    top = int(payload["top"])
    right = int(payload["right"])
    bottom = int(payload["bottom"])
    monitors = payload["monitors"]

    is_minimized = left <= -32000 and top <= -32000
    is_inverted = right < left or bottom < top
    raw_w = right - left
    raw_h = bottom - top
    is_degenerate = raw_w <= 0 or raw_h <= 0
    window_area = 0 if is_degenerate else raw_w * raw_h

    total_visible_area = 0
    best_area = 0
    primary_monitor_index = -1
    visible_count = 0

    for idx, mon in enumerate(monitors):
        ml = int(mon["left"])
        mt = int(mon["top"])
        mr = int(mon["right"])
        mb = int(mon["bottom"])
        if is_minimized or is_degenerate or mr <= ml or mb <= mt:
            continue
        vl = max(left, ml)
        vt = max(top, mt)
        vr = min(right, mr)
        vb = min(bottom, mb)
        if vr <= vl or vb <= vt:
            continue
        area = (vr - vl) * (vb - vt)
        visible_count += 1
        total_visible_area += area
        if area > best_area:
            best_area = area
            primary_monitor_index = idx

    is_offscreen = is_minimized or is_degenerate or visible_count == 0
    is_spanning = visible_count > 1
    coverage_bps = 0
    if window_area > 0 and total_visible_area > 0:
        coverage_bps = min(10000, (total_visible_area * 10000) // window_area)

    return {
        "primary_monitor_index": primary_monitor_index,
        "window_area": window_area,
        "total_visible_area": total_visible_area,
        "visible_coverage_bps": coverage_bps,
        "is_minimized": is_minimized,
        "is_inverted": is_inverted,
        "is_degenerate": is_degenerate,
        "is_offscreen": is_offscreen,
        "is_spanning": is_spanning,
    }


def _run_bin(binary: Path, args: list[str], stdin_data: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(binary), *args],
        input=stdin_data,
        text=True,
        capture_output=True,
        check=False,
    )


@pytest.fixture(scope="module")
def binary() -> Path:
    found = _find_binary()
    if found is None:
        pytest.skip("hwnd_bounds_s0 binary or blood toolchain not available")
    return found


def test_health_exposes_viewport_clip(binary: Path) -> None:
    proc = _run_bin(binary, ["--health"])
    assert proc.returncode == 0
    data = json.loads(proc.stdout.strip())
    assert data["ok"] is True
    assert "hwnd_bounds_canonicalize" in data["capabilities"]
    assert "viewport_clip" in data["capabilities"]


@pytest.mark.parametrize(
    "payload",
    [
        {
            "left": 100,
            "top": 100,
            "right": 1100,
            "bottom": 600,
            "monitors": [{"left": 0, "top": 0, "right": 1920, "bottom": 1080}],
        },
        {
            "left": 1520,
            "top": 100,
            "right": 2320,
            "bottom": 600,
            "monitors": [{"left": 0, "top": 0, "right": 1920, "bottom": 1080}],
        },
        {
            "left": 1620,
            "top": 100,
            "right": 2620,
            "bottom": 600,
            "monitors": [
                {"left": 0, "top": 0, "right": 1920, "bottom": 1080},
                {"left": 1920, "top": 0, "right": 3840, "bottom": 1080},
            ],
        },
        {
            "left": -1200,
            "top": 100,
            "right": -200,
            "bottom": 600,
            "monitors": [
                {"left": -1920, "top": 0, "right": 0, "bottom": 1080},
                {"left": 0, "top": 0, "right": 1920, "bottom": 1080},
            ],
        },
        {
            "left": -32000,
            "top": -32000,
            "right": -31840,
            "bottom": -31972,
            "monitors": [{"left": 0, "top": 0, "right": 1920, "bottom": 1080}],
        },
        {
            "left": 500,
            "top": 400,
            "right": 200,
            "bottom": 300,
            "monitors": [{"left": 0, "top": 0, "right": 1920, "bottom": 1080}],
        },
        {
            "left": 100,
            "top": 100,
            "right": 500,
            "bottom": 400,
            "monitors": [],
        },
    ],
)
def test_clip_parity_with_reference(binary: Path, payload: dict[str, Any]) -> None:
    proc = _run_bin(binary, ["clip"], stdin_data=json.dumps(payload))
    assert proc.returncode == 0, proc.stderr or proc.stdout
    actual = json.loads(proc.stdout.strip())
    expected = _ref_clip_multi_monitor(payload)
    assert actual["ok"] is True
    for key, val in expected.items():
        assert actual[key] == val, f"{key}: actual={actual[key]} expected={val}"


def test_clip_empty_and_malformed_input_fail_closed(binary: Path) -> None:
    empty = _run_bin(binary, ["clip"], stdin_data="")
    assert empty.returncode != 0
    empty_json = json.loads(empty.stdout.strip())
    assert empty_json["ok"] is False
    assert empty_json["error"] == "EMPTY_INPUT"

    bad = _run_bin(binary, ["clip"], stdin_data="{not json")
    assert bad.returncode != 0
    bad_json = json.loads(bad.stdout.strip())
    assert bad_json["ok"] is False
    assert bad_json["error"] == "MALFORMED_INPUT"
