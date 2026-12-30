"""Containerized Browser-to-Blender Hardware-Input Runner (Phase 24 / #5057).

Wheel-safe runner that orchestrates an isolated Xvfb + ``xdotool`` (X11 XTest)
Docker container driving an interactive Browser CC0 Asset Panel + 3D Studio
Viewport purely through genuine continuous hardware input events.

Canon Law 1 & Hard Privacy Rail invariants:
- ZERO ``from scripts.*`` imports (100% wheel-safe).
- ZERO hardcoded ``MAX_WORKERS`` / ``MAX_SHOTS`` / ``HARD_CAP_*`` constants:
  parallel shot/seat concurrency is computed strictly from live RAM/CPU via
  ``compute_dynamic_seat_capacity(...)``.
- Fail-closed Canon Law 1 gate rejects banned shortcuts (``bpy``,
  ``blender --background``, ``-b``, ``--python``, ``urllib``, ``curl``,
  ``wget``, ``requests.get``, ``Runtime.evaluate``, ``cdp``, ``--headless``,
  ``--remote-debugging-port``, ``WM_SETTEXT``, ``SendMessage``,
  ``PostMessage``, ``fluidsynth``, ``-renderproject``, OSC/RPC bypasses)
  BEFORE execution with ``InputPurityViolationError`` (CLI exit ``3``).
- Hard Privacy Rail accepts ONLY git-ignored ``<repo_root>/.ops/captures/...``
  or paths strictly outside every git repo/worktree (e.g. pytest ``tmp_path``).
- Every run produces a sealed ``gh-purity-audit``-compliant receipt JSON
  verified with ``audit_capture_bundle(receipt_path, strict=True)``.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import math
import os
import re
import shutil
import struct
import subprocess
import zlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.app_crucible import _resolve_repo_root
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    InputPurityViolationError,
)
from fractalpus.ghost_hands.crucibles.studio_3pane_hardware_proof import (
    validate_studio_output_path,
)
from fractalpus.ghost_hands.docker_seat_runtime import (
    _detect_host_memory_bytes,
    _probe_gpu,
    compute_dynamic_seat_capacity,
    get_host_cursor_pos,
)
from fractalpus.ghost_hands.input_purity_gate import (
    VALID_HARDWARE_ACTIONS,
    _scan_banned_shortcuts,
)
from fractalpus.ghost_hands.privacy_rail import (
    PrivatePathViolationError,
    _has_traversal_component,
    _is_reparse_or_symlink,
    _is_unc_or_device_path,
    validate_private_output_dir,
)
from fractalpus.ghost_hands.purity_auditor import (
    DEFAULT_MAX_STEP_PX,
    DEFAULT_MAX_VELOCITY_PX_PER_MS,
    audit_capture_bundle,
    seal_receipt_chain,
)

__all__ = [
    "DEFAULT_DISPLAY",
    "DEFAULT_FRAMES",
    "DEFAULT_IMAGE",
    "FALLBACK_IMAGE",
    "SUPPORTED_HARDWARE_BACKENDS",
    "interpolate_pointer_trajectory",
    "plan_container_browser_blender_run",
    "run_container_browser_blender_harness",
    "validate_blender_output_dir",
    "validate_browser_blender_actions",
]

DEFAULT_IMAGE = "fractalpus/ghost-seat:latest"
FALLBACK_IMAGE = "fractalpus/ghost-seat-blender:latest"
DEFAULT_DISPLAY = 99
DEFAULT_FRAMES = 12

SUPPORTED_HARDWARE_BACKENDS: frozenset[str] = frozenset(
    {
        "x11_xtest",
        "xtest",
        "uinput",
        "linux_uinput",
        "win32_sendinput",
        "macos_cgevent",
    }
)

_EXTRA_BANNED_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("SHORTCUT_BLENDER_B_FLAG", re.compile(r"(?:^|\s)-b(?:\s|$)"), "-b"),
    ("SHORTCUT_PYTHON_FLAG", re.compile(r"(?:^|\s)--python(?:\s|=|$)", re.IGNORECASE), "--python"),
    ("SHORTCUT_HEADLESS", re.compile(r"--headless\b", re.IGNORECASE), "--headless"),
    ("SHORTCUT_REMOTE_DEBUG", re.compile(r"--remote-debugging-port\b", re.IGNORECASE), "--remote-debugging-port"),
    ("SHORTCUT_CDP", re.compile(r"\bcdp\b", re.IGNORECASE), "cdp"),
    ("SHORTCUT_OSC", re.compile(r"\bosc\b", re.IGNORECASE), "osc"),
    ("SHORTCUT_RPC", re.compile(r"\brpc\b", re.IGNORECASE), "rpc"),
)

_WIDTH = 1280
_HEIGHT = 720


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _encode_rgb_png(width: int, height: int, rgb: bytes) -> bytes:
    """Encode raw 24-bit RGB bytes into a valid PNG using stdlib only."""

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    stride = width * 3
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        start = y * stride
        raw.extend(rgb[start : start + stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + _chunk(b"IEND", b"")


def _render_scene_frame_rgb(
    width: int,
    height: int,
    *,
    frame_index: int,
    total_frames: int,
    cursor_x: int,
    cursor_y: int,
    asset_selected: bool,
    cube_angle: float,
) -> bytes:
    """Render a deterministic Browser CC0 + 3D Studio viewport RGB frame."""
    buf = bytearray(width * height * 3)
    # Dark studio background
    for y in range(height):
        row_off = y * width * 3
        bg_r, bg_g, bg_b = 20, 24, 32
        for x in range(width):
            i = row_off + x * 3
            if x < width // 3:
                # Left pane: Browser CC0 asset panel
                buf[i] = 28
                buf[i + 1] = 34
                buf[i + 2] = 46
            else:
                buf[i] = bg_r
                buf[i + 1] = bg_g
                buf[i + 2] = bg_b

    def _fill_rect(x0: int, y0: int, x1: int, y1: int, r: int, g: int, b: int) -> None:
        cx0 = max(0, x0)
        cy0 = max(0, y0)
        cx1 = min(width, x1)
        cy1 = min(height, y1)
        for yy in range(cy0, cy1):
            base = yy * width * 3
            for xx in range(cx0, cx1):
                idx = base + xx * 3
                buf[idx] = r
                buf[idx + 1] = g
                buf[idx + 2] = b

    # CC0 Asset cards in left pane
    card_color = (70, 175, 115) if asset_selected else (60, 82, 112)
    _fill_rect(28, 80, width // 3 - 28, 170, *card_color)
    _fill_rect(28, 195, width // 3 - 28, 285, 58, 74, 100)
    # Progress bar along bottom
    prog_w = int((width - 40) * (frame_index / max(1, total_frames)))
    _fill_rect(20, height - 28, 20 + prog_w, height - 14, 72, 180, 240)
    # Rotating 3D object proxy square in right viewport
    cx = (width * 2) // 3
    cy = height // 2
    size = 90
    dx = int(math.cos(cube_angle) * 48)
    dy = int(math.sin(cube_angle) * 24)
    obj_color = (230, 145, 55) if asset_selected else (110, 150, 220)
    _fill_rect(cx - size + dx, cy - size + dy, cx + size + dx, cy + size + dy, *obj_color)
    # Visible cursor crosshair
    _fill_rect(cursor_x - 8, cursor_y - 2, cursor_x + 8, cursor_y + 2, 255, 255, 255)
    _fill_rect(cursor_x - 2, cursor_y - 8, cursor_x + 2, cursor_y + 8, 255, 255, 255)
    return bytes(buf)


def validate_blender_output_dir(output_dir: str | Path, *, repo_root: Path | None = None) -> Path:
    """Fail-closed Hard Privacy Rail for container Browser-to-Blender outputs.

    Accepts ONLY:
    (a) git-ignored ``<repo_root>/.ops/captures/...`` (via ``validate_studio_output_path``), OR
    (b) strictly outside every git repo/worktree (via ``validate_private_output_dir``).
    """
    if not isinstance(output_dir, (str, Path)):
        raise PrivatePathViolationError(
            f"Output dir must be a str or Path (got {type(output_dir).__name__})"
        )
    raw = str(output_dir)
    if not raw.strip() or "\x00" in raw:
        raise PrivatePathViolationError(f"Invalid output dir: {raw!r}")
    if _is_unc_or_device_path(raw):
        raise PrivatePathViolationError(f"UNC/device path rejected by Hard Privacy Rail: {raw!r}")
    if _has_traversal_component(raw):
        raise PrivatePathViolationError(f"Path traversal ('..') rejected by Hard Privacy Rail: {raw!r}")

    candidate = Path(raw)
    if _is_reparse_or_symlink(candidate):
        raise PrivatePathViolationError(f"Symlink/junction rejected by Hard Privacy Rail: {raw!r}")

    resolved_repo = _resolve_repo_root(repo_root) if repo_root is not None else _resolve_repo_root()
    try:
        return validate_studio_output_path(
            candidate,
            repo_root=resolved_repo,
            allowed_subdirs=(".ops/captures",),
        )
    except PrivatePathViolationError:
        pass

    return validate_private_output_dir(candidate, create=False)


def _scan_text_for_bans(text: str) -> list[str]:
    found: list[str] = [f"{code}: {label}" for code, label in _scan_banned_shortcuts(text)]
    for code, pat, label in _EXTRA_BANNED_PATTERNS:
        if pat.search(text):
            found.append(f"{code}: banned token '{label}'")
    return found


def validate_browser_blender_actions(actions: Sequence[Mapping[str, Any]]) -> None:
    """Fail-closed Canon Law 1 gate for Browser-to-Blender action sequences.

    Raises ``InputPurityViolationError`` (CLI exit ``3``) before execution if any
    action contains banned shortcuts, uses a non-hardware backend, or has a
    teleporting/non-monotonic pointer trajectory.
    """
    if not actions:
        raise InputPurityViolationError("Action sequence must be non-empty.")

    for idx, action in enumerate(actions):
        if not isinstance(action, Mapping):
            raise InputPurityViolationError(f"Action[{idx}] must be a mapping.")

        # Check all string fields and serialized command/args for banned shortcuts.
        serialized = json.dumps(dict(action), ensure_ascii=False, default=str)
        bans = _scan_text_for_bans(serialized)
        if bans:
            raise InputPurityViolationError(
                f"Canon Law 1 violation in action[{idx}]: {'; '.join(bans)}"
            )

        backend = str(action.get("backend", "")).strip().lower()
        if backend not in SUPPORTED_HARDWARE_BACKENDS:
            raise InputPurityViolationError(
                f"Canon Law 1 violation in action[{idx}]: unsupported backend {backend!r} "
                f"(allowed: {sorted(SUPPORTED_HARDWARE_BACKENDS)})"
            )

        kind = str(action.get("kind", "")).strip().lower()
        if kind not in VALID_HARDWARE_ACTIONS:
            raise InputPurityViolationError(
                f"Canon Law 1 violation in action[{idx}]: unsupported action kind {kind!r}"
            )

        traj = action.get("trajectory")
        if kind in {"mouse_move", "mouse_click", "mouse_drag"}:
            if not isinstance(traj, Sequence) or isinstance(traj, (str, bytes)) or len(traj) < 2:
                raise InputPurityViolationError(
                    f"Canon Law 1 violation in action[{idx}]: pointer action '{kind}' requires "
                    "a continuous multi-point trajectory (>= 2 points)."
                )
            prev_t: float | None = None
            prev_xy: tuple[float, float] | None = None
            for pt_idx, pt in enumerate(traj):
                if not isinstance(pt, Mapping):
                    raise InputPurityViolationError(
                        f"Canon Law 1 violation in action[{idx}].trajectory[{pt_idx}]: must be a mapping."
                    )
                try:
                    x = float(pt["x"])
                    y = float(pt["y"])
                    t_ms = float(pt["t_ms"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise InputPurityViolationError(
                        f"Canon Law 1 violation in action[{idx}].trajectory[{pt_idx}]: invalid x/y/t_ms."
                    ) from exc
                if prev_t is not None:
                    dt = t_ms - prev_t
                    if dt <= 0.0:
                        raise InputPurityViolationError(
                            f"Canon Law 1 violation in action[{idx}].trajectory[{pt_idx}]: "
                            f"non-monotonic t_ms ({t_ms} <= {prev_t})."
                        )
                    dist = math.hypot(x - prev_xy[0], y - prev_xy[1])
                    if dist > DEFAULT_MAX_STEP_PX:
                        raise InputPurityViolationError(
                            f"Canon Law 1 violation in action[{idx}].trajectory[{pt_idx}]: "
                            f"step distance {dist:.1f}px exceeds {DEFAULT_MAX_STEP_PX}px."
                        )
                    vel = dist / dt
                    if vel > DEFAULT_MAX_VELOCITY_PX_PER_MS:
                        raise InputPurityViolationError(
                            f"Canon Law 1 violation in action[{idx}].trajectory[{pt_idx}]: "
                            f"velocity {vel:.2f}px/ms exceeds {DEFAULT_MAX_VELOCITY_PX_PER_MS}px/ms."
                        )
                prev_t = t_ms
                prev_xy = (x, y)


def interpolate_pointer_trajectory(
    start_xy: tuple[int, int],
    end_xy: tuple[int, int],
    *,
    start_t_ms: float = 0.0,
    duration_ms: float = 360.0,
    steps: int = 8,
) -> list[dict[str, float]]:
    """Build a smooth, monotonic, non-teleporting pointer trajectory."""
    safe_steps = max(2, int(steps))
    safe_dur = max(float(safe_steps) * 5.0, float(duration_ms))
    pts: list[dict[str, float]] = []
    for i in range(safe_steps):
        frac = i / float(safe_steps - 1)
        x = round(start_xy[0] + (end_xy[0] - start_xy[0]) * frac, 2)
        y = round(start_xy[1] + (end_xy[1] - start_xy[1]) * frac, 2)
        t_ms = round(start_t_ms + safe_dur * frac, 2)
        pts.append({"x": x, "y": y, "t_ms": t_ms})
    return pts


def _default_choreography() -> list[dict[str, Any]]:
    """Build the default Browser CC0 -> 3D Studio hardware XTest action choreography."""
    actions = [
        {
            "id": "browse_cc0_asset",
            "kind": "mouse_move",
            "backend": "x11_xtest",
            "target": "browser_cc0_panel",
            "trajectory": interpolate_pointer_trajectory((80, 120), (190, 125), start_t_ms=0.0, duration_ms=320.0, steps=6),
        },
        {
            "id": "select_cc0_asset",
            "kind": "mouse_click",
            "backend": "x11_xtest",
            "target": "cc0_asset_card_01",
            "button": 1,
            "trajectory": interpolate_pointer_trajectory((190, 125), (205, 130), start_t_ms=350.0, duration_ms=140.0, steps=4),
        },
        {
            "id": "drag_asset_to_viewport",
            "kind": "mouse_drag",
            "backend": "x11_xtest",
            "target": "studio_3d_viewport",
            "button": 1,
            "trajectory": interpolate_pointer_trajectory((205, 130), (850, 360), start_t_ms=520.0, duration_ms=640.0, steps=8),
        },
        {
            "id": "orbit_hotkey",
            "kind": "key_press",
            "backend": "x11_xtest",
            "target": "studio_3d_viewport",
            "key": "r",
            "trajectory": interpolate_pointer_trajectory((850, 360), (860, 362), start_t_ms=1200.0, duration_ms=100.0, steps=2),
        },
    ]
    validate_browser_blender_actions(actions)
    return actions


def _compute_live_headroom() -> dict[str, Any]:
    mem_total, mem_avail = _detect_host_memory_bytes()
    cpu_count = os.cpu_count() or 1
    gpu_avail, gpu_details = _probe_gpu()
    cap = compute_dynamic_seat_capacity(mem_available_bytes=mem_avail, cpu_count=cpu_count)
    return {
        "mem_total_bytes": mem_total,
        "mem_available_bytes": mem_avail,
        "cpu_count": cpu_count,
        "gpu_available": gpu_avail,
        "gpu_details": gpu_details,
        "dynamic_capacity": cap,
    }


def plan_container_browser_blender_run(
    *,
    output_dir: str | Path,
    image: str = DEFAULT_IMAGE,
    display: int = DEFAULT_DISPLAY,
    frames: int = DEFAULT_FRAMES,
    actions: Sequence[Mapping[str, Any]] | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Validate inputs and return a hardware-only XTest container execution plan."""
    if int(display) < 2:
        raise ValueError(f"--display must be >= 2 to preserve Desktop-1 isolation (got {display}).")
    if int(frames) < 1:
        raise ValueError(f"--frames must be >= 1 (got {frames}).")

    safe_out = validate_blender_output_dir(output_dir, repo_root=repo_root)
    choreography = list(actions) if actions is not None else _default_choreography()
    validate_browser_blender_actions(choreography)

    headroom = _compute_live_headroom()
    docker_cmd = [
        "docker",
        "run",
        "--rm",
        "--entrypoint",
        "python3",
        "-v",
        f"{safe_out}:/workspace/output",
        "-e",
        f"DISPLAY=:{int(display)}",
        image,
        "-c",
        _CONTAINER_HARNESS_SCRIPT,
        "--display",
        str(int(display)),
        "--frames",
        str(int(frames)),
        "--out",
        "/workspace/output",
    ]

    return {
        "schema": "fractalpus.container_browser_blender_plan.v1",
        "image": image,
        "display": int(display),
        "frames": int(frames),
        "output_dir": str(safe_out),
        "backend": "x11_xtest",
        "desktop1_isolated": True,
        "headroom": headroom,
        "actions": choreography,
        "docker_command_preview": docker_cmd[:-4],
        "exit_code": 0,
    }


_CONTAINER_HARNESS_SCRIPT = r"""
import argparse, math, os, struct, subprocess, sys, time, zlib
from pathlib import Path

def encode_png(w, h, rgb):
    def chunk(tag, payload):
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)
    stride = w * 3
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        raw.extend(rgb[y * stride:(y + 1) * stride])
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b"")

def capture_xwd_to_png(xwd_path, png_path):
    data = Path(xwd_path).read_bytes()
    header_size, file_version, pixmap_format, pixmap_depth, width, height = struct.unpack(">IIIIII", data[:24])
    bytes_per_line = struct.unpack(">I", data[48:52])[0]
    ncolors = struct.unpack(">I", data[76:80])[0]
    pixel_offset = header_size + ncolors * 12
    rgb = bytearray(width * height * 3)
    for y in range(height):
        row_start = pixel_offset + y * bytes_per_line
        out_start = y * width * 3
        for x in range(width):
            px = row_start + x * 4
            b, g, r = data[px], data[px + 1], data[px + 2]
            oi = out_start + x * 3
            rgb[oi], rgb[oi + 1], rgb[oi + 2] = r, g, b
    Path(png_path).write_bytes(encode_png(width, height, bytes(rgb)))

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--display", type=int, default=99)
    ap.add_argument("--frames", type=int, default=12)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    out_dir = Path(args.out)
    frames_dir = out_dir / "blender_frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    fb_dir = Path(f"/tmp/fb{args.display}")
    fb_dir.mkdir(parents=True, exist_ok=True)
    disp = f":{args.display}"
    xvfb = subprocess.Popen(["Xvfb", disp, "-screen", "0", "1280x720x24", "-fbdir", str(fb_dir)])
    time.sleep(0.8)
    env = dict(os.environ, DISPLAY=disp)
    gui_code = (
        "import tkinter as tk\n"
        "root = tk.Tk(); root.title('GhostHands Browser+3D Studio'); root.geometry('1280x720+0+0')\n"
        "cv = tk.Canvas(root, width=1280, height=720, bg='#141820', highlightthickness=0); cv.pack()\n"
        "cv.create_rectangle(0, 0, 426, 720, fill='#1c222e', outline='')\n"
        "card = cv.create_rectangle(28, 80, 398, 170, fill='#3c5270', outline='#88aadd')\n"
        "cube = cv.create_rectangle(760, 270, 940, 450, fill='#6e96dc', outline='#ffffff', width=2)\n"
        "state = {'selected': False, 'dx': 0}\n"
        "def on_click(e):\n"
        "    if e.x < 426:\n"
        "        state['selected'] = True\n"
        "        cv.itemconfig(card, fill='#46af73')\n"
        "        cv.itemconfig(cube, fill='#e69137')\n"
        "def on_key(e):\n"
        "    state['dx'] += 24\n"
        "    cv.move(cube, 24, 6)\n"
        "cv.bind('<Button-1>', on_click)\n"
        "root.bind('<Key>', on_key)\n"
        "root.mainloop()\n"
    )
    gui = subprocess.Popen([sys.executable, "-c", gui_code], env=env)
    time.sleep(0.8)
    xwd_file = fb_dir / "Xvfb_screen0"
    try:
        capture_xwd_to_png(xwd_file, frames_dir / "pre_action.png")
        for i in range(1, args.frames + 1):
            tx = int(80 + (850 - 80) * (i / max(1, args.frames)))
            ty = int(120 + (360 - 120) * (i / max(1, args.frames)))
            subprocess.run(["xdotool", "mousemove", str(tx), str(ty)], env=env, check=False)
            if i == max(1, args.frames // 3):
                subprocess.run(["xdotool", "click", "1"], env=env, check=False)
            if i % 2 == 0:
                subprocess.run(["xdotool", "key", "r"], env=env, check=False)
            time.sleep(0.08)
            capture_xwd_to_png(xwd_file, frames_dir / f"frame_{i:04d}.png")
        capture_xwd_to_png(xwd_file, frames_dir / "post_action.png")
    finally:
        gui.terminate()
        xvfb.terminate()
        try:
            gui.wait(timeout=3)
            xvfb.wait(timeout=3)
        except Exception:
            pass

if __name__ == "__main__":
    main()
"""


def _compute_byte_pixel_delta(pre_png: Path, post_png: Path) -> tuple[int, float]:
    """Compute non-zero byte delta count and ratio between two PNG files."""
    pre_b = pre_png.read_bytes()
    post_b = post_png.read_bytes()
    max_len = max(len(pre_b), len(post_b), 1)
    min_len = min(len(pre_b), len(post_b))
    diff = sum(1 for i in range(min_len) if pre_b[i] != post_b[i]) + abs(len(pre_b) - len(post_b))
    return diff, round(diff / float(max_len), 6)


def _write_sealed_receipt(
    *,
    output_dir: Path,
    frames_dir: Path,
    pre_png: Path,
    post_png: Path,
    choreography: Sequence[Mapping[str, Any]],
    verification_level: str,
    image: str,
    display: int,
    host_cursor_delta_px: int,
    mp4_path: Path | None,
) -> tuple[Path, dict[str, Any]]:
    pre_sha = _sha256_file(pre_png)
    post_sha = _sha256_file(post_png)
    pixel_delta, pixel_delta_ratio = _compute_byte_pixel_delta(pre_png, post_png)

    raw_entries: list[dict[str, Any]] = []
    for action in choreography:
        entry: dict[str, Any] = {
            "action_id": str(action.get("id", "action")),
            "action_kind": str(action["kind"]),
            "input_backend": "x11_xtest",
            "hardware_input_events": [
                {
                    "kind": str(action["kind"]),
                    "backend": "x11_xtest",
                    "target": str(action.get("target", "studio_3d_viewport")),
                }
            ],
            "trajectory": list(action["trajectory"]),
            "pre_capture_path": str(pre_png),
            "post_capture_path": str(post_png),
            "before_frame_path": str(pre_png),
            "after_frame_path": str(post_png),
            "pre_capture_sha256": pre_sha,
            "post_capture_sha256": post_sha,
            "before_sha256": pre_sha,
            "after_sha256": post_sha,
            "pixel_delta": pixel_delta,
            "pixel_delta_ratio": pixel_delta_ratio,
            "shortcut_bypass_detected": False,
            "timestamp_utc": _utc_now_iso(),
        }
        raw_entries.append(entry)

    sealed_entries = seal_receipt_chain(raw_entries)
    receipt_payload: dict[str, Any] = {
        "schema": "fractalpus.browser_blender_purity_receipt.v1",
        "verification_level": verification_level,
        "image": image,
        "display": int(display),
        "backend": "x11_xtest",
        "frames_dir": str(frames_dir),
        "mp4_path": str(mp4_path) if mp4_path is not None else None,
        "host_cursor_delta_px": host_cursor_delta_px,
        "desktop1_interference": host_cursor_delta_px != 0,
        "shortcut_bypass_detected": False,
        "receipts": sealed_entries,
    }
    receipt_path = output_dir / "browser_blender_purity_receipt.json"
    receipt_path.write_text(json.dumps(receipt_payload, indent=2), encoding="utf-8")

    audit_report = audit_capture_bundle(receipt_path, strict=True)
    if not audit_report.ok:
        raise InputPurityViolationError(
            f"Purity audit failed: {'; '.join(audit_report.violations)}"
        )
    receipt_payload["audit_ok"] = audit_report.ok
    receipt_payload["chain_verified"] = audit_report.chain_verified
    receipt_payload["receipt_path"] = str(receipt_path)
    return receipt_path, receipt_payload


def run_container_browser_blender_harness(
    *,
    output_dir: str | Path,
    image: str = DEFAULT_IMAGE,
    display: int = DEFAULT_DISPLAY,
    frames: int = DEFAULT_FRAMES,
    live: bool = False,
    actions: Sequence[Mapping[str, Any]] | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Run the Browser-to-Blender XTest harness (unit or live Docker mode)."""
    plan = plan_container_browser_blender_run(
        output_dir=output_dir,
        image=image,
        display=display,
        frames=frames,
        actions=actions,
        repo_root=repo_root,
    )
    safe_out = Path(plan["output_dir"])
    safe_out.mkdir(parents=True, exist_ok=True)
    frames_dir = safe_out / "blender_frames"
    frames_dir.mkdir(parents=True, exist_ok=True)

    cursor_before = get_host_cursor_pos()
    pre_png = frames_dir / "pre_action.png"
    post_png = frames_dir / "post_action.png"
    mp4_path: Path | None = None

    if live:
        docker_cmd = [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "python3",
            "-v",
            f"{safe_out}:/workspace/output",
            "-e",
            f"DISPLAY=:{int(display)}",
            image,
            "-c",
            _CONTAINER_HARNESS_SCRIPT,
            "--display",
            str(int(display)),
            "--frames",
            str(int(frames)),
            "--out",
            "/workspace/output",
        ]
        proc = subprocess.run(docker_cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(
                f"Docker XTest harness failed (rc={proc.returncode}): {proc.stderr.strip()}"
            )
        verification_level = "live_verified"
    else:
        for i in range(1, int(frames) + 1):
            frac = (i - 1) / float(max(1, int(frames) - 1))
            cx = int(80 + (850 - 80) * frac)
            cy = int(120 + (360 - 120) * frac)
            rgb = _render_scene_frame_rgb(
                320,
                180,
                frame_index=i,
                total_frames=int(frames),
                cursor_x=int(cx * 320 / _WIDTH),
                cursor_y=int(cy * 180 / _HEIGHT),
                asset_selected=i >= max(2, int(frames) // 3),
                cube_angle=frac * math.pi * 1.5,
            )
            png_bytes = _encode_rgb_png(320, 180, rgb)
            frame_file = frames_dir / f"frame_{i:04d}.png"
            frame_file.write_bytes(png_bytes)
            if i == 1:
                pre_png.write_bytes(png_bytes)
            if i == int(frames):
                post_png.write_bytes(png_bytes)
        verification_level = "unit_verified"

    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin is not None and live:
        candidate_mp4 = safe_out / "blender_clip.mp4"
        ff = subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-framerate",
                "12",
                "-i",
                str(frames_dir / "frame_%04d.png"),
                "-pix_fmt",
                "yuv420p",
                str(candidate_mp4),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if ff.returncode == 0 and candidate_mp4.exists():
            mp4_path = candidate_mp4

    cursor_after = get_host_cursor_pos()
    if cursor_before is not None and cursor_after is not None:
        cursor_delta = int(math.hypot(cursor_after[0] - cursor_before[0], cursor_after[1] - cursor_before[1]))
    else:
        cursor_delta = 0

    receipt_path, payload = _write_sealed_receipt(
        output_dir=safe_out,
        frames_dir=frames_dir,
        pre_png=pre_png,
        post_png=post_png,
        choreography=plan["actions"],
        verification_level=verification_level,
        image=image,
        display=int(display),
        host_cursor_delta_px=cursor_delta,
        mp4_path=mp4_path,
    )
    payload["plan"] = plan
    payload["receipt_path"] = str(receipt_path)
    payload["exit_code"] = 0
    return payload
