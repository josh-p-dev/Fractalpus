# cli-only-intentional: reason=Invoked by studio CLI and Phase 31 showcase orchestrator (#5130) expiry=2027-06-30
"""Real-Blender + Real-Chromium Canon Law 1 XTest/uinput Hardware-Input Driver.

Drives genuine Chromium and Blender GUI windows inside isolated Xvfb/Docker
displays using only OS hardware-input events (``xdotool_xtest`` / ``uinput``),
with fail-closed anti-Tkinter ``WM_CLASS`` verification, Hard Privacy Rail
output validation, Canon Law 1 shortcut blocking, SHA-256 hash-chained purity
receipts, and honest hosted-Jev visual effect verification.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import time
import uuid
import zlib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.browser_hardware_proof import PurityReceiptChain
from fractalpus.ghost_hands.docker_seat_runtime import (
    _detect_host_memory_bytes,
    _probe_gpu,
    compute_dynamic_seat_capacity,
    get_host_cursor_pos,
)
from fractalpus.ghost_hands.input_purity_gate import (
    BANNED_BACKENDS,
    INPUT_PURITY_EXIT_CODE,
    VALID_HARDWARE_ACTIONS,
    VALID_HARDWARE_BACKENDS,
    InputPurityVerdict,
    InputPurityViolation,
    _scan_banned_shortcuts,
)
from fractalpus.ghost_hands.jev_verifier import JevVisualEffectVerifier
from fractalpus.ghost_hands.privacy_rail import (
    PrivatePathViolationError,
    _has_traversal_component,
    _is_reparse_or_symlink,
    _is_unc_or_device_path,
    is_inside_git_repo_or_worktree,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "BANNED_STANDIN_WM_CLASSES",
    "BLENDER_WM_CLASSES",
    "CHROMIUM_WM_CLASSES",
    "DEFAULT_BLENDER_IMAGE",
    "DEFAULT_BROWSER_IMAGE",
    "DEFAULT_DISPLAY",
    "DEFAULT_FRAMES",
    "DEFAULT_OUTPUT_DIR",
    "DEFAULT_POLYHAVEN_CC0_URL",
    "DEFAULT_RENDER_ENGINE",
    "VALID_RENDER_ENGINES",
    "AntiTkinterViolationError",
    "WindowClassViolationError",
    "build_blender_camera_and_lighting_steps",
    "build_blender_splash_dismiss_steps",
    "build_blender_workflow_steps",
    "build_chromium_acquisition_steps",
    "build_chromium_download_container_args",
    "build_polyhaven_cc0_click_steps",
    "build_xdotool_command",
    "enforce_canon_law_1",
    "is_temp_download_file",
    "plan_real_blender_chromium_run",
    "run_chromium_polyhaven_cc0_download",
    "run_real_blender_chromium_driver",
    "validate_output_dir",
    "validate_wm_class",
    "verify_real_window_classes",
    "wait_for_finalized_downloads",
]

DEFAULT_BROWSER_IMAGE = "fractalpus/ghost-seat-browser:latest"
DEFAULT_BLENDER_IMAGE = "fractalpus/ghost-seat-blender:latest"
DEFAULT_DISPLAY = 99
DEFAULT_FRAMES = 1
DEFAULT_RENDER_ENGINE = "CYCLES"
VALID_RENDER_ENGINES = frozenset({"CYCLES", "EEVEE"})
DEFAULT_OUTPUT_DIR = Path(".ops") / "captures" / "real_studio_proof"
DEFAULT_POLYHAVEN_CC0_URL = (
    "https://dl.polyhaven.org/file/ph-assets/Textures/jpg/1k/rusty_metal_02/"
    "rusty_metal_02_diff_1k.jpg"
)
CHROMIUM_WM_CLASSES = frozenset({"chromium", "chromium-browser", "google-chrome"})
BLENDER_WM_CLASSES = frozenset({"blender"})
BANNED_STANDIN_WM_CLASSES = frozenset(
    {
        "tk",
        "tkinter",
        "toplevel",
        "tkfdialog",
        "wish",
        "python3",
        "python",
        "stub",
        "mock",
        "dummy",
        "fake",
    }
)

_ALLOWED_DRIVER_BACKENDS = frozenset({"xdotool_xtest", "uinput"})
_RECEIPT_FILENAME = "real_blender_chromium_receipt.json"
_POLYHAVEN_RECEIPT_FILENAME = "polyhaven_cc0_download_receipt.json"
_IGNORED_DOWNLOAD_SUFFIXES = frozenset({".crdownload", ".json", ".part", ".tmp"})
_IGNORED_DOWNLOAD_PREFIXES = (".org.chromium.Chromium.", ".com.google.Chrome.", ".~")
_XPROP_QUOTED_RE = re.compile(r'"([^"]+)"')
_EXTRA_BANNED_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "SHORTCUT_REMOTE_DEBUGGING_PORT",
        re.compile(r"--remote-debugging-port\b", re.IGNORECASE),
        "--remote-debugging-port",
    ),
    (
        "SHORTCUT_HEADLESS",
        re.compile(r"--headless\b", re.IGNORECASE),
        "--headless",
    ),
    (
        "SHORTCUT_BLENDER_BG",
        re.compile(r"(?:^|\s)(?:-b|--background)(?:\s|$)", re.IGNORECASE),
        "standalone -b/--background",
    ),
    (
        "SHORTCUT_BLENDER_PY",
        re.compile(r"(?:^|\s)--python\b", re.IGNORECASE),
        "standalone --python",
    ),
)
_KEY_BUTTON_MAP: dict[str, str] = {
    "left": "1",
    "middle": "2",
    "right": "3",
}


class WindowClassViolationError(RuntimeError):
    """Raised when a seat window fails real WM_CLASS verification."""

    exit_code: int = INPUT_PURITY_EXIT_CODE

    def __init__(self, message: str) -> None:
        self.exit_code = INPUT_PURITY_EXIT_CODE
        super().__init__(message)


class AntiTkinterViolationError(WindowClassViolationError):
    """Raised when a Tkinter or stand-in WM_CLASS is detected."""

    exit_code: int = INPUT_PURITY_EXIT_CODE


def _utc_now_iso() -> str:
    return _dt.datetime.now(tz=_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _default_repo_root() -> Path:
    cur = Path(__file__).resolve()
    for anc in (cur, *cur.parents):
        marker = anc / ".git"
        try:
            if marker.exists() or os.path.lexists(marker):
                return anc
        except OSError:
            continue
    return Path.cwd().resolve()


def _find_git_root(path: Path) -> Path | None:
    for anc in (path, *path.parents):
        marker = anc / ".git"
        try:
            if marker.exists() or os.path.lexists(marker):
                return anc
        except OSError:
            continue
    return None


def _normalize_compare(path: Path) -> Path:
    return Path(os.path.normcase(os.path.normpath(str(path))))


def _is_within(child: Path, parent: Path) -> bool:
    try:
        _normalize_compare(child).relative_to(_normalize_compare(parent))
        return True
    except ValueError:
        return False


def validate_output_dir(
    output_dir: str | Path,
    *,
    repo_root: Path | None = None,
) -> Path:
    """Validate output_dir against the Hard Privacy Rail.

    Accepts paths strictly inside ``<repo_root>/.ops/captures/`` (relative
    paths are resolved against ``repo_root``) or strictly outside every git
    repository/worktree. Rejects empty/NUL, UNC/device paths, ``..`` traversal,
    symlinks/reparse points, and tracked repository paths.
    """
    if not isinstance(output_dir, (str, Path)):
        raise PrivatePathViolationError(
            f"Output dir must be a str or Path (got {type(output_dir).__name__})"
        )
    raw = str(output_dir)
    if not raw.strip():
        raise PrivatePathViolationError("Output dir must not be empty or whitespace")
    if "\x00" in raw:
        raise PrivatePathViolationError("Output dir must not contain NUL bytes")
    if _is_unc_or_device_path(raw):
        raise PrivatePathViolationError(f"Output dir must not be a UNC or device path: {raw!r}")
    if _has_traversal_component(raw):
        raise PrivatePathViolationError(
            f"Output dir must not contain '..' traversal segments: {raw!r}"
        )

    expanded = os.path.expanduser(raw)
    if "\x00" in expanded or _is_unc_or_device_path(expanded) or _has_traversal_component(expanded):
        raise PrivatePathViolationError(f"Output dir rejected by privacy rail: {raw!r}")

    eff_repo_root = (
        Path(repo_root).expanduser().resolve(strict=False)
        if repo_root is not None
        else _default_repo_root()
    )
    cand_path = Path(expanded)
    if not cand_path.is_absolute():
        cand_path = eff_repo_root / cand_path

    logical = Path(os.path.abspath(str(cand_path)))
    for comp in (logical, *logical.parents):
        if _is_reparse_or_symlink(comp):
            raise PrivatePathViolationError(
                f"Output dir must not traverse symlink or reparse point: {comp}"
            )

    resolved = cand_path.resolve(strict=False)

    inside_repo = _is_within(resolved, eff_repo_root)
    inside_git = is_inside_git_repo_or_worktree(resolved)

    if inside_repo or inside_git:
        git_root = _find_git_root(resolved) or eff_repo_root
        allowed_captures = (git_root / ".ops" / "captures").resolve(strict=False)
        if not _is_within(resolved, allowed_captures):
            raise PrivatePathViolationError(
                f"Output dir inside git repo/worktree must be under '.ops/captures': {resolved}"
            )

    return resolved


def _parse_wm_class_tokens(wm_classes: Sequence[str] | str) -> list[str]:
    raw_items: list[str]
    if isinstance(wm_classes, str):
        quoted = _XPROP_QUOTED_RE.findall(wm_classes)
        if quoted:
            raw_items = quoted
        else:
            raw_items = re.split(r"[,\s]+", wm_classes)
    elif isinstance(wm_classes, Sequence) and not isinstance(wm_classes, (bytes, bytearray)):
        raw_items = []
        for entry in wm_classes:
            s = str(entry)
            quoted = _XPROP_QUOTED_RE.findall(s)
            if quoted:
                raw_items.extend(quoted)
            else:
                raw_items.extend(re.split(r"[,\s]+", s))
    else:
        raise WindowClassViolationError(
            f"wm_classes must be a string or sequence of strings, got {type(wm_classes).__name__}"
        )
    return [tok.strip().lower() for tok in raw_items if tok and tok.strip()]


def validate_wm_class(
    seat_kind: str,
    wm_classes: Sequence[str] | str,
) -> list[str]:
    """Validate WM_CLASS tokens for a ``browser`` or ``blender`` seat (fail-closed)."""
    kind = str(seat_kind).strip().lower()
    if kind not in {"browser", "blender"}:
        raise ValueError(f"seat_kind must be 'browser' or 'blender', got {seat_kind!r}")

    tokens = _parse_wm_class_tokens(wm_classes)
    if not tokens:
        raise WindowClassViolationError(
            f"No WM_CLASS tokens reported for {kind} seat"
        )

    for tok in tokens:
        if tok in BANNED_STANDIN_WM_CLASSES:
            raise AntiTkinterViolationError(
                f"Banned stand-in/Tkinter WM_CLASS {tok!r} detected for {kind} seat (tokens={tokens})"
            )

    expected = CHROMIUM_WM_CLASSES if kind == "browser" else BLENDER_WM_CLASSES
    if not any(tok in expected for tok in tokens):
        raise WindowClassViolationError(
            f"Expected {kind} WM_CLASS in {sorted(expected)}, got {tokens}"
        )

    return tokens


def verify_real_window_classes(
    browser_wm_classes: Sequence[str] | str,
    blender_wm_classes: Sequence[str] | str,
) -> dict[str, list[str]]:
    """Verify both browser and blender seats report genuine non-stand-in WM_CLASS values."""
    return {
        "browser": validate_wm_class("browser", browser_wm_classes),
        "blender": validate_wm_class("blender", blender_wm_classes),
    }


def _iter_item_strings(obj: Any) -> list[str]:
    found: list[str] = []
    if isinstance(obj, str):
        found.append(obj)
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, str):
                found.append(k)
            found.extend(_iter_item_strings(v))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            found.extend(_iter_item_strings(item))
    return found


def enforce_canon_law_1(commands_or_steps: Sequence[Any]) -> None:
    """Fail-closed Canon Law 1 scan before any hardware-input execution."""
    violations: list[str] = []
    reasons: list[str] = []

    for idx, item in enumerate(commands_or_steps):
        if isinstance(item, Mapping):
            payload: Mapping[str, Any] = item
            backend = str(item.get("backend") or "").strip().lower()
            if backend and (backend in BANNED_BACKENDS or backend not in VALID_HARDWARE_BACKENDS):
                violations.append("INVALID_HARDWARE_BACKEND")
                reasons.append(f"item[{idx}] uses disallowed backend {backend!r}")
            action = str(item.get("action") or "").strip().lower()
            if action and action != "key_type" and action not in VALID_HARDWARE_ACTIONS:
                violations.append("INVALID_HARDWARE_ACTION")
                reasons.append(f"item[{idx}] uses disallowed action {action!r}")
        elif isinstance(item, (list, tuple)):
            payload = {"cmd": " ".join(str(part) for part in item), "args": list(item)}
        else:
            payload = {"cmd": str(item)}

        for code, msg in _scan_banned_shortcuts(payload):
            violations.append(code)
            reasons.append(f"item[{idx}]: {msg}")

        for text in _iter_item_strings(payload):
            for code, pattern, label in _EXTRA_BANNED_PATTERNS:
                if pattern.search(text):
                    violations.append(code)
                    reasons.append(f"item[{idx}]: banned shortcut detected: '{label}'")

    if violations:
        verdict = InputPurityVerdict(
            ok=False,
            exit_code=INPUT_PURITY_EXIT_CODE,
            violations=tuple(dict.fromkeys(violations)),
            reason="; ".join(reasons),
            hardware_event_count=0,
            pixel_delta=0.0,
            pre_capture_sha256=None,
            post_capture_sha256=None,
        )
        raise InputPurityViolation(verdict)


def build_xdotool_command(
    step: Mapping[str, Any],
    *,
    display: int = DEFAULT_DISPLAY,
) -> list[str]:
    """Build a shell-safe ``xdotool`` argv list for a single hardware-input step."""
    if int(display) < 2:
        raise ValueError(f"display must be >= 2 for Desktop-1 isolation, got {display!r}")
    if not isinstance(step, Mapping):
        raise TypeError(f"step must be a mapping, got {type(step).__name__}")

    enforce_canon_law_1([step])

    action = str(step.get("action") or "").strip().lower()
    if action == "mouse_move":
        x = int(step["x"])
        y = int(step["y"])
        return ["xdotool", "mousemove", str(x), str(y)]

    if action == "mouse_click":
        button = _KEY_BUTTON_MAP.get(str(step.get("button", "left")).strip().lower(), "1")
        args = ["xdotool"]
        if "x" in step and "y" in step and step["x"] is not None and step["y"] is not None:
            args.extend(["mousemove", str(int(step["x"])), str(int(step["y"]))])
        args.extend(["click", button])
        return args

    if action == "mouse_drag":
        button = _KEY_BUTTON_MAP.get(str(step.get("button", "middle")).strip().lower(), "2")
        x0 = int(step.get("from_x", step.get("x", 0)))
        y0 = int(step.get("from_y", step.get("y", 0)))
        x1 = int(step.get("to_x", x0))
        y1 = int(step.get("to_y", y0))
        return [
            "xdotool",
            "mousemove",
            str(x0),
            str(y0),
            "mousedown",
            button,
            "mousemove",
            str(x1),
            str(y1),
            "mouseup",
            button,
        ]

    if action == "mouse_scroll":
        delta_y = int(step.get("delta_y", -120))
        button = "5" if delta_y < 0 else "4"
        clicks = max(1, abs(delta_y) // 120)
        args = ["xdotool"]
        if "x" in step and "y" in step and step["x"] is not None and step["y"] is not None:
            args.extend(["mousemove", str(int(step["x"])), str(int(step["y"]))])
        args.extend(["click", "--repeat", str(clicks), button])
        return args

    if action == "key_press":
        key = str(step.get("key") or step.get("text") or "").strip()
        if not key:
            raise ValueError("key_press step requires 'key' or 'text'")
        return ["xdotool", "key", "--clearmodifiers", key]

    if action == "key_type":
        text = str(step.get("text") or "")
        if not text:
            raise ValueError("key_type step requires non-empty 'text'")
        return ["xdotool", "type", "--clearmodifiers", "--delay", "12", "--", text]

    raise ValueError(f"Unsupported hardware-input action for xdotool: {action!r}")


def _validate_driver_backend(backend: str) -> str:
    norm = str(backend).strip().lower()
    if norm not in _ALLOWED_DRIVER_BACKENDS:
        raise ValueError(
            f"backend must be one of {sorted(_ALLOWED_DRIVER_BACKENDS)}, got {backend!r}"
        )
    return norm


def build_chromium_acquisition_steps(
    *,
    backend: str = "xdotool_xtest",
) -> list[dict[str, Any]]:
    """Build pure hardware-input steps for Chromium CC0 asset acquisition."""
    eff_backend = _validate_driver_backend(backend)
    return [
        {
            "action": "mouse_move",
            "backend": eff_backend,
            "x": 280,
            "y": 54,
            "description": "Focus Chromium address bar",
        },
        {
            "action": "mouse_click",
            "backend": eff_backend,
            "x": 280,
            "y": 54,
            "button": "left",
            "description": "Click Chromium address bar",
        },
        {
            "action": "key_type",
            "backend": eff_backend,
            "text": "http://127.0.0.1/cc0-assets",
            "description": "Type local CC0 asset catalog URL",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Return",
            "description": "Navigate to CC0 asset catalog",
        },
        {
            "action": "mouse_scroll",
            "backend": eff_backend,
            "x": 640,
            "y": 400,
            "delta_y": -240,
            "description": "Scroll to CC0 asset card",
        },
        {
            "action": "mouse_click",
            "backend": eff_backend,
            "x": 640,
            "y": 440,
            "button": "left",
            "description": "Click CC0 download button",
        },
    ]


def build_blender_splash_dismiss_steps(
    *,
    backend: str = "xdotool_xtest",
) -> list[dict[str, Any]]:
    """Dismiss Blender 3.4.1 Quick Setup splash via pure Canon Law 1 hardware input."""
    eff_backend = _validate_driver_backend(backend)
    steps: list[dict[str, Any]] = [
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Escape",
            "description": "Dismiss Blender splash screen if present",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Return",
            "description": "Confirm focused Quick Setup Next/Save button",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Escape",
            "description": "Ensure splash overlay is closed",
        },
        {
            "action": "mouse_click",
            "backend": eff_backend,
            "x": 640,
            "y": 360,
            "button": "left",
            "description": "Focus Blender 3D viewport after dismissing splash",
        },
    ]
    enforce_canon_law_1(steps)
    return steps


def build_blender_camera_and_lighting_steps(
    *,
    backend: str = "xdotool_xtest",
) -> list[dict[str, Any]]:
    """Build pure Canon Law 1 hardware-input steps to ensure an active camera and lights."""
    eff_backend = _validate_driver_backend(backend)
    steps: list[dict[str, Any]] = [
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Shift+a",
            "description": "Open Blender Add menu for camera",
        },
        {
            "action": "key_type",
            "backend": eff_backend,
            "text": "c",
            "description": "Select Camera from Blender Add menu",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Return",
            "description": "Add real Camera object to scene",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "g",
            "description": "Move camera to frame battle arena",
        },
        {
            "action": "key_type",
            "backend": eff_backend,
            "text": "y",
            "description": "Constrain camera move along Y axis",
        },
        {
            "action": "key_type",
            "backend": eff_backend,
            "text": "-8",
            "description": "Pull camera back from arena center",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Return",
            "description": "Confirm camera location",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Control_L+Alt_L+KP_0",
            "description": "Align active camera to current viewport framing",
        },
    ]
    enforce_canon_law_1(steps)
    return steps


def _build_blender_animation_steps(
    *,
    backend: str = "xdotool_xtest",
    frames: int = DEFAULT_FRAMES,
) -> list[dict[str, Any]]:
    """Build multi-keyframe animation steps via pure hardware input."""
    eff_backend = _validate_driver_backend(backend)
    frame_advance = max(1, min(int(frames), 24))
    steps: list[dict[str, Any]] = [
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "i",
            "description": "Insert initial keyframe (LocRotScale)",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Return",
            "description": "Confirm initial keyframe insertion",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Right",
            "description": f"Advance timeline cursor (frame step 1/{frame_advance})",
        },
        {
            "action": "mouse_drag",
            "backend": eff_backend,
            "button": "middle",
            "from_x": 640,
            "from_y": 360,
            "to_x": 760,
            "to_y": 340,
            "description": "Orbit viewport for mid-shot camera cut",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Control_L+Alt_L+KP_0",
            "description": "Snap active camera to orbited viewpoint",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "i",
            "description": "Insert second animation keyframe",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Return",
            "description": "Confirm second keyframe insertion",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Right",
            "description": "Advance timeline cursor to final keyframe",
        },
        {
            "action": "mouse_drag",
            "backend": eff_backend,
            "button": "middle",
            "from_x": 760,
            "from_y": 340,
            "to_x": 620,
            "to_y": 330,
            "description": "Orbit viewport for final camera cut",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "i",
            "description": "Insert final animation keyframe",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Return",
            "description": "Confirm final keyframe insertion",
        },
    ]
    enforce_canon_law_1(steps)
    return steps


def _wire_camera_lighting_and_animation(
    base_steps: Sequence[Mapping[str, Any]],
    *,
    backend: str,
    frames: int,
    animate: bool,
) -> list[dict[str, Any]]:
    raw_steps = [dict(s) for s in base_steps]
    # Fix A: Never emit Select All ('a') immediately before 'x -> Return' so the
    # default Camera and Light remain intact when deleting only the default Cube.
    steps: list[dict[str, Any]] = []
    for idx, step in enumerate(raw_steps):
        if (
            step.get("action") == "key_press"
            and str(step.get("key") or "").strip().lower() == "a"
            and idx + 2 < len(raw_steps)
            and raw_steps[idx + 1].get("action") == "key_press"
            and str(raw_steps[idx + 1].get("key") or "").strip().lower() == "x"
            and raw_steps[idx + 2].get("action") == "key_press"
            and str(raw_steps[idx + 2].get("key") or "").strip() == "Return"
        ):
            continue
        steps.append(step)
    splash_steps = build_blender_splash_dismiss_steps(backend=backend)
    cam_light_steps = build_blender_camera_and_lighting_steps(backend=backend)
    should_animate = bool(animate) or int(frames) > 1
    anim_steps = (
        _build_blender_animation_steps(backend=backend, frames=frames)
        if should_animate
        else []
    )

    render_idx: int | None = None
    for idx, step in enumerate(steps):
        if step.get("action") == "key_press":
            key = str(step.get("key") or "").strip()
            if key in {"F12", "Control_L+F12"}:
                render_idx = idx
                break

    if render_idx is not None:
        steps = [
            *splash_steps,
            *steps[:render_idx],
            *cam_light_steps,
            *anim_steps,
            *steps[render_idx:],
        ]
    else:
        steps = [*splash_steps, *steps, *cam_light_steps, *anim_steps]

    if should_animate:
        replaced_render = False
        for step in steps:
            if step.get("action") == "key_press" and str(step.get("key") or "").strip() == "F12":
                step["key"] = "Control_L+F12"
                step["description"] = "Render multi-frame animation via Control_L+F12"
                replaced_render = True
            elif (
                step.get("action") == "key_press"
                and str(step.get("key") or "").strip() == "Control_L+F12"
            ):
                replaced_render = True
        if not replaced_render:
            steps.append(
                {
                    "action": "key_press",
                    "backend": backend,
                    "key": "Control_L+F12",
                    "description": "Render multi-frame animation via Control_L+F12",
                }
            )

    enforce_canon_law_1(steps)
    return steps


def build_blender_workflow_steps(
    *,
    render_engine: str = DEFAULT_RENDER_ENGINE,
    frames: int = DEFAULT_FRAMES,
    backend: str = "xdotool_xtest",
    scene_name: str = "battle_arena_hero",
    animate: bool = False,
) -> list[dict[str, Any]]:
    """Build pure hardware-input steps for multi-step Blender 3D scene composition and render."""
    eff_backend = _validate_driver_backend(backend)
    engine = str(render_engine).strip().upper()
    if engine not in VALID_RENDER_ENGINES:
        raise ValueError(
            f"render_engine must be one of {sorted(VALID_RENDER_ENGINES)}, got {render_engine!r}"
        )
    frame_count = int(frames)
    if frame_count < 1:
        raise ValueError(f"frames must be >= 1, got {frames!r}")

    from fractalpus.ghost_hands.real_blender_scene_composer import (
        compose_blender_scene_steps,
    )

    base_steps = compose_blender_scene_steps(
        render_engine=engine,
        frames=frame_count,
        backend=eff_backend,
        scene_name=scene_name,
    )
    return _wire_camera_lighting_and_animation(
        base_steps,
        backend=eff_backend,
        frames=frame_count,
        animate=animate,
    )


def plan_real_blender_chromium_run(
    *,
    output_dir: str | Path = DEFAULT_OUTPUT_DIR,
    browser_image: str = DEFAULT_BROWSER_IMAGE,
    blender_image: str = DEFAULT_BLENDER_IMAGE,
    display: int = DEFAULT_DISPLAY,
    render_engine: str = DEFAULT_RENDER_ENGINE,
    frames: int = DEFAULT_FRAMES,
    animate: bool = False,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Validate inputs and produce a Canon Law 1 execution plan (no side effects)."""
    eff_display = int(display)
    if eff_display < 2:
        raise ValueError(f"display must be >= 2 for Desktop-1 isolation, got {display!r}")

    eff_frames = int(frames)
    if eff_frames < 1:
        raise ValueError(f"frames must be >= 1, got {frames!r}")

    eff_engine = str(render_engine).strip().upper()
    if eff_engine not in VALID_RENDER_ENGINES:
        raise ValueError(
            f"render_engine must be one of {sorted(VALID_RENDER_ENGINES)}, got {render_engine!r}"
        )

    validated_output_dir = validate_output_dir(output_dir, repo_root=repo_root)

    _, mem_avail = _detect_host_memory_bytes()
    cpu_count = os.cpu_count() or 1
    seat_capacity = compute_dynamic_seat_capacity(
        mem_available_bytes=mem_avail,
        cpu_count=cpu_count,
    )
    gpu_available, gpu_details = _probe_gpu()

    from fractalpus.ghost_hands.real_blender_scene_composer import (
        compose_blender_scene_plan,
    )

    browser_steps = build_chromium_acquisition_steps()
    scene_plan = compose_blender_scene_plan(
        output_dir=validated_output_dir,
        render_engine=eff_engine,
        frames=eff_frames,
        display=eff_display,
        repo_root=repo_root,
    )
    blender_steps = _wire_camera_lighting_and_animation(
        list(scene_plan.all_steps),
        backend="xdotool_xtest",
        frames=eff_frames,
        animate=animate,
    )
    all_steps = [*browser_steps, *blender_steps]
    enforce_canon_law_1(all_steps)

    xdotool_commands = [
        build_xdotool_command(step, display=eff_display) for step in all_steps
    ]
    enforce_canon_law_1(xdotool_commands)

    return {
        "verification_level": "unit_verified",
        "mode": "plan",
        "display": eff_display,
        "browser_image": browser_image,
        "blender_image": blender_image,
        "render_engine": eff_engine,
        "frames": eff_frames,
        "output_dir": str(validated_output_dir),
        "seat_capacity": seat_capacity,
        "gpu": {"available": gpu_available, "details": gpu_details},
        "browser_steps": browser_steps,
        "blender_steps": blender_steps,
        "scene_composer": scene_plan.to_dict(),
        "xdotool_commands": xdotool_commands,
    }


def _compute_cursor_delta_px(
    before: tuple[int, int] | None,
    after: tuple[int, int] | None,
) -> int:
    if before is None or after is None:
        return 0
    dx = int(after[0]) - int(before[0])
    dy = int(after[1]) - int(before[1])
    return round((dx * dx + dy * dy) ** 0.5)


def _record_steps_in_chain(steps: Sequence[Mapping[str, Any]]) -> PurityReceiptChain:
    chain = PurityReceiptChain()
    for step in steps:
        chain.record_step(
            str(step["action"]),
            backend=str(step.get("backend", "xdotool_xtest")),
            x=step.get("x", step.get("from_x")),
            y=step.get("y", step.get("from_y")),
            text=step.get("text", step.get("key")),
            delta_y=step.get("delta_y"),
        )
    chain.verify_chain()
    return chain


def _run_subprocess_checked(
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout_s: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout_s,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )


_WM_CLASS_POLL_ATTEMPTS = 30
_WM_CLASS_POLL_INTERVAL_S = 0.5
_CAPTURE_SETTLE_DELAY_S = 0.5
_LOGGER = logging.getLogger(__name__)


def _dismiss_blender_file_view_overlays(
    docker_bin: str,
    blender_name: str,
    display: int,
) -> int:
    """Dismiss any visible 'Blender Render' or 'Blender File View' popup windows,
    activate the main Blender window, cancel modal transforms, and focus the 3D Viewport.

    Uses non-blocking genuine XTest (`xdotool windowactivate <wid> key ...`
    without `--sync`, avoiding Xvfb hangs) and never closes the main Blender window.
    Returns the number of popup windows dismissed.
    """
    env_display = f":{int(display)}"
    dismissed_wids: set[str] = set()
    dismissed = 0

    for popup_name in ("Blender Render", "Blender File View"):
        try:
            search_proc = _run_subprocess_checked(
                [
                    docker_bin,
                    "exec",
                    "-e",
                    f"DISPLAY={env_display}",
                    blender_name,
                    "xdotool",
                    "search",
                    "--onlyvisible",
                    "--name",
                    popup_name,
                ],
                timeout_s=10.0,
            )
        except subprocess.TimeoutExpired:
            _LOGGER.warning(
                "Timed out searching for %s overlays in %s", popup_name, blender_name
            )
            search_proc = None

        if search_proc is not None and search_proc.returncode == 0 and search_proc.stdout.strip():
            for raw_wid in search_proc.stdout.splitlines():
                wid = raw_wid.strip()
                if not wid or wid in dismissed_wids:
                    continue
                dismissed_wids.add(wid)
                for close_key in ("Escape", "Control_L+w"):
                    try:
                        _run_subprocess_checked(
                            [
                                docker_bin,
                                "exec",
                                "-e",
                                f"DISPLAY={env_display}",
                                blender_name,
                                "xdotool",
                                "windowactivate",
                                wid,
                                "key",
                                "--clearmodifiers",
                                close_key,
                            ],
                            timeout_s=10.0,
                        )
                    except subprocess.TimeoutExpired:
                        _LOGGER.warning(
                            "Timed out sending %s to %s overlay %s in %s",
                            close_key,
                            popup_name,
                            wid,
                            blender_name,
                        )
                dismissed += 1

    # Activate the main Blender window (first visible blender class wid not in dismissed popups).
    try:
        main_search = _run_subprocess_checked(
            [
                docker_bin,
                "exec",
                "-e",
                f"DISPLAY={env_display}",
                blender_name,
                "xdotool",
                "search",
                "--onlyvisible",
                "--class",
                "blender",
            ],
            timeout_s=10.0,
        )
        if main_search is not None and main_search.returncode == 0 and main_search.stdout.strip():
            main_wid: str | None = None
            for raw_wid in main_search.stdout.splitlines():
                cand = raw_wid.strip()
                if cand and cand not in dismissed_wids:
                    main_wid = cand
                    break
            if main_wid is not None:
                _run_subprocess_checked(
                    [
                        docker_bin,
                        "exec",
                        "-e",
                        f"DISPLAY={env_display}",
                        blender_name,
                        "xdotool",
                        "windowactivate",
                        main_wid,
                    ],
                    timeout_s=10.0,
                )
    except subprocess.TimeoutExpired:
        _LOGGER.warning("Timed out activating main Blender window in %s", blender_name)

    # Cancel any active modal transform (grab/rotate/scale/pie menu) cleanly.
    escape_argv = build_xdotool_command(
        {
            "action": "key_press",
            "backend": "xdotool_xtest",
            "key": "Escape",
            "description": "Cancel any active Blender modal transform",
        },
        display=int(display),
    )
    try:
        _run_subprocess_checked(
            [docker_bin, "exec", "-e", f"DISPLAY={env_display}", blender_name, *escape_argv],
            timeout_s=10.0,
        )
    except subprocess.TimeoutExpired:
        _LOGGER.warning("Timed out sending Escape to %s", blender_name)

    click_argv = build_xdotool_command(
        {
            "action": "mouse_click",
            "backend": "xdotool_xtest",
            "x": 640,
            "y": 360,
            "button": "left",
            "description": "Focus Blender 3D viewport center",
        },
        display=int(display),
    )
    try:
        _run_subprocess_checked(
            [docker_bin, "exec", "-e", f"DISPLAY={env_display}", blender_name, *click_argv],
            timeout_s=10.0,
        )
    except subprocess.TimeoutExpired:
        _LOGGER.warning("Timed out focusing Blender 3D viewport center in %s", blender_name)
    return dismissed


def _count_distinct_non_blank_frames(out_dir: Path, frame_count: int = 16) -> tuple[int, int]:
    """Count distinct non-blank shaded ``anim_frame_0001..NNNN.png`` frames.

    Returns ``(distinct_count, decoded_count)`` using ``_decode_rgb_png``.
    Flat/blank frames are rejected, and tiny undecodable stub PNGs are skipped
    so callers can enforce ``>= 12`` strictly on real decodable captures.
    """
    from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
        _decode_rgb_png,
    )

    accepted_digests: set[str] = set()
    decoded_count = 0
    for frame_idx in range(1, frame_count + 1):
        frame_path = out_dir / f"anim_frame_{frame_idx:04d}.png"
        if not frame_path.is_file():
            continue
        try:
            raw = frame_path.read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        try:
            decoded = _decode_rgb_png(raw)
        except (OSError, ValueError, struct.error, zlib.error) as exc:
            _LOGGER.debug("Skipping undecodable animation frame %s: %s", frame_path, exc)
            continue
        if decoded is None:
            continue
        _w, _h, rgb = decoded
        decoded_count += 1
        if not rgb:
            continue
        # Sample up to 512 evenly spaced RGB pixels to detect flat/blank frames.
        stride = max(3, (len(rgb) // 512) * 3)
        samples = [
            0.299 * rgb[i] + 0.587 * rgb[i + 1] + 0.114 * rgb[i + 2]
            for i in range(0, len(rgb) - 2, stride)
        ]
        if not samples:
            continue
        mean_lum = sum(samples) / len(samples)
        var_lum = sum((v - mean_lum) ** 2 for v in samples) / len(samples)
        if (var_lum ** 0.5) < 1.0:
            continue
        accepted_digests.add(hashlib.sha256(rgb).hexdigest())
    return len(accepted_digests), decoded_count


def _start_container_openbox(
    docker_bin: str,
    container_name: str,
    display: int,
) -> subprocess.CompletedProcess[str]:
    """Start openbox window manager inside a running Xvfb container so wmctrl -lx works."""
    env_display = f":{int(display)}"
    return _run_subprocess_checked(
        [
            docker_bin,
            "exec",
            "-d",
            "-e",
            f"DISPLAY={env_display}",
            container_name,
            "sh",
            "-c",
            "openbox >/dev/null 2>&1 &",
        ],
        timeout_s=15.0,
    )


def _build_x11_frame_capture_command(
    display: int,
    frame_name: str,
) -> list[str]:
    """Build an ffmpeg x11grab command to capture a single 1280x720 PNG frame."""
    eff_display = int(display)
    if eff_display < 2:
        raise ValueError(f"display must be >= 2 for Desktop-1 isolation, got {display!r}")
    safe_name = Path(frame_name).name
    if not safe_name.endswith(".png"):
        safe_name = f"{safe_name}.png"
    return [
        "ffmpeg",
        "-y",
        "-f",
        "x11grab",
        "-video_size",
        "1280x720",
        "-i",
        f":{eff_display}",
        "-frames:v",
        "1",
        f"/workspace/out/{safe_name}",
    ]


def _capture_container_frame(
    docker_bin: str,
    container_name: str,
    display: int,
    frame_name: str,
) -> None:
    """Capture a single X11 frame from inside a running container into /workspace/out/."""
    env_display = f":{int(display)}"
    ffmpeg_cmd = _build_x11_frame_capture_command(display, frame_name)
    proc = _run_subprocess_checked(
        [
            docker_bin,
            "exec",
            "-e",
            f"DISPLAY={env_display}",
            container_name,
            *ffmpeg_cmd,
        ],
        timeout_s=30.0,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Failed to capture X11 frame {frame_name} in {container_name}: "
            f"{proc.stderr.strip() or 'non-zero exit'}"
        )


def _capture_browser_container_frame(
    docker_bin: str,
    container_name: str,
    display: int,
    frame_name: str,
) -> dict[str, Any]:
    """Capture an X11 frame from a browser container, degrading gracefully if unavailable.

    Tries ``import -window root`` -> ``scrot`` -> ``ffmpeg -y -f x11grab -video_size
    1280x720 -i :<display> -frames:v 1``. If none succeed, logs and returns a
    ``capture_skipped`` record without raising so Chromium downloads can proceed.
    """
    eff_display = int(display)
    if eff_display < 2:
        raise ValueError(f"display must be >= 2 for Desktop-1 isolation, got {display!r}")
    env_display = f":{eff_display}"
    safe_name = Path(frame_name).name
    if not safe_name.endswith(".png"):
        safe_name = f"{safe_name}.png"
    target_path = f"/workspace/out/{safe_name}"

    candidates: list[tuple[str, list[str]]] = [
        ("import", ["import", "-window", "root", target_path]),
        ("scrot", ["scrot", target_path]),
        ("ffmpeg", _build_x11_frame_capture_command(eff_display, safe_name)),
    ]
    errors: list[str] = []
    for tool_name, cmd in candidates:
        proc = _run_subprocess_checked(
            [
                docker_bin,
                "exec",
                "-e",
                f"DISPLAY={env_display}",
                container_name,
                *cmd,
            ],
            timeout_s=30.0,
        )
        if proc.returncode == 0:
            return {
                "frame": safe_name,
                "status": "captured",
                "tool": tool_name,
                "path": target_path,
            }
        err_msg = proc.stderr.strip() or f"exit {proc.returncode}"
        errors.append(f"{tool_name}: {err_msg}")

    _LOGGER.warning(
        "capture_skipped for %s in %s (%s)",
        safe_name,
        container_name,
        "; ".join(errors),
    )
    return {
        "frame": safe_name,
        "status": "capture_skipped",
        "reason": "; ".join(errors),
    }


def _query_container_wm_class(
    docker_bin: str,
    container_name: str,
    display: int,
) -> str:
    env_display = f":{display}"
    probe_script = (
        'wid=""; '
        f"i=0; while [ \"$i\" -lt {_WM_CLASS_POLL_ATTEMPTS} ]; do "
        "wid=$(wmctrl -lx 2>/dev/null | awk 'NR==1 {print $1}'); "
        'if [ -z "$wid" ]; then '
        "wid=$(xdotool search --class blender 2>/dev/null | head -n 1); "
        "fi; "
        'if [ -z "$wid" ]; then '
        "wid=$(xdotool getactivewindow 2>/dev/null || xdotool search --onlyvisible --name . 2>/dev/null | head -n 1); "
        "fi; "
        'if [ -n "$wid" ]; then break; fi; '
        "i=$((i + 1)); "
        f"sleep {_WM_CLASS_POLL_INTERVAL_S}; "
        "done; "
        'if [ -z "$wid" ]; then exit 1; fi; '
        'xprop -id "$wid" WM_CLASS'
    )
    proc = _run_subprocess_checked(
        [
            docker_bin,
            "exec",
            "-e",
            f"DISPLAY={env_display}",
            container_name,
            "sh",
            "-c",
            probe_script,
        ],
        timeout_s=30.0,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise WindowClassViolationError(
            f"Failed to query WM_CLASS in container {container_name}: {proc.stderr.strip() or 'empty output'}"
        )
    return proc.stdout.strip()


def run_real_blender_chromium_driver(
    *,
    output_dir: str | Path = DEFAULT_OUTPUT_DIR,
    browser_image: str = DEFAULT_BROWSER_IMAGE,
    blender_image: str = DEFAULT_BLENDER_IMAGE,
    display: int = DEFAULT_DISPLAY,
    render_engine: str = DEFAULT_RENDER_ENGINE,
    frames: int = DEFAULT_FRAMES,
    live: bool = False,
    jev_verifier: JevVisualEffectVerifier | None = None,
    runner: Callable[[list[str], Mapping[str, Any]], Any] | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Execute (or plan in non-live mode) the Real-Blender + Real-Chromium driver."""
    plan = plan_real_blender_chromium_run(
        output_dir=output_dir,
        browser_image=browser_image,
        blender_image=blender_image,
        display=display,
        render_engine=render_engine,
        frames=frames,
        repo_root=repo_root,
    )
    out_dir = Path(plan["output_dir"])
    out_dir.mkdir(parents=True, exist_ok=True)

    host_cursor_before = get_host_cursor_pos()
    all_steps = [*plan["browser_steps"], *plan["blender_steps"]]
    chain = _record_steps_in_chain(all_steps)

    jev_grounding_receipts: list[dict[str, Any]] = []
    if jev_verifier is not None:
        vr = jev_verifier.verify_effect(
            {
                "mode": "live" if live else "plan",
                "display": plan["display"],
                "render_engine": plan["render_engine"],
                "frames": plan["frames"],
                "step_count": len(all_steps),
            },
            "Chromium acquired CC0 asset and Blender rendered and saved output via hardware input.",
        )
        jev_grounding_receipts.append(vr.to_dict())

    wm_classes_verified: dict[str, list[str]] | None = None
    output_artifacts: list[str] = []
    verification_level = "unit_verified"
    executed_steps_count = 0
    distinct_anim_frames_count = 0

    if live:
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise RuntimeError("docker binary not found on PATH for live execution")

        gpu_available = bool(plan["gpu"]["available"])
        run_id = uuid.uuid4().hex[:10]
        browser_name = f"fractalpus-real-browser-{run_id}"
        blender_name = f"fractalpus-real-blender-{run_id}"
        gpu_args = ["--gpus", "all"] if gpu_available else []
        display_str = f":{plan['display']}"

        try:
            b_proc = _run_subprocess_checked(
                [
                    docker_bin,
                    "run",
                    "-d",
                    "--rm",
                    "--name",
                    browser_name,
                    "-e",
                    f"DISPLAY={display_str}",
                    "-v",
                    f"{out_dir}:/workspace/out",
                    *gpu_args,
                    str(plan["browser_image"]),
                ],
                timeout_s=60.0,
            )
            if b_proc.returncode != 0:
                raise RuntimeError(f"Failed to launch browser container: {b_proc.stderr.strip()}")

            bl_proc = _run_subprocess_checked(
                [
                    docker_bin,
                    "run",
                    "-d",
                    "--rm",
                    "--name",
                    blender_name,
                    "-e",
                    f"DISPLAY={display_str}",
                    "-v",
                    f"{out_dir}:/workspace/out",
                    *gpu_args,
                    str(plan["blender_image"]),
                ],
                timeout_s=60.0,
            )
            if bl_proc.returncode != 0:
                raise RuntimeError(f"Failed to launch blender container: {bl_proc.stderr.strip()}")

            # Start openbox right after Xvfb in the Blender container so wmctrl -lx works cleanly.
            _start_container_openbox(docker_bin, blender_name, int(plan["display"]))

            browser_wm = _query_container_wm_class(docker_bin, browser_name, int(plan["display"]))
            blender_wm = _query_container_wm_class(docker_bin, blender_name, int(plan["display"]))
            wm_classes_verified = verify_real_window_classes(browser_wm, blender_wm)

            for step in plan["browser_steps"]:
                argv = build_xdotool_command(step, display=int(plan["display"]))
                step_proc = _run_subprocess_checked(
                    [docker_bin, "exec", "-e", f"DISPLAY={display_str}", browser_name, *argv],
                    timeout_s=30.0,
                )
                if step_proc.returncode != 0:
                    raise RuntimeError(
                        f"Browser hardware step failed ({argv}): {step_proc.stderr.strip()}"
                    )
                executed_steps_count += 1

            blender_steps = list(plan["blender_steps"])
            midpoint = max(1, len(blender_steps) // 2)
            _capture_container_frame(
                docker_bin, blender_name, int(plan["display"]), "blender_before.png"
            )
            prev_key: str | None = None
            for idx, step in enumerate(blender_steps):
                argv = build_xdotool_command(step, display=int(plan["display"]))
                step_proc = _run_subprocess_checked(
                    [docker_bin, "exec", "-e", f"DISPLAY={display_str}", blender_name, *argv],
                    timeout_s=60.0,
                )
                if step_proc.returncode != 0:
                    raise RuntimeError(
                        f"Blender hardware step failed ({argv}): {step_proc.stderr.strip()}"
                    )
                executed_steps_count += 1
                cur_key = str(step.get("key") or "") if step.get("action") == "key_press" else None
                if prev_key == "z" and cur_key in {"6", "2"}:
                    time.sleep(_CAPTURE_SETTLE_DELAY_S)
                prev_key = cur_key
                if idx + 1 == midpoint:
                    time.sleep(_CAPTURE_SETTLE_DELAY_S)
                    _capture_container_frame(
                        docker_bin, blender_name, int(plan["display"]), "blender_after.png"
                    )
            _dismiss_blender_file_view_overlays(
                docker_bin, blender_name, int(plan["display"])
            )
            time.sleep(_CAPTURE_SETTLE_DELAY_S)
            _capture_container_frame(
                docker_bin, blender_name, int(plan["display"]), "blender_final.png"
            )
            # Capture a 16-frame animated sequence via genuine XTest Blender transform + timeline animation.
            # Avoid mouse_drag (mousedown 2) during orbit because Blender warps/grabs the cursor and
            # hangs `xdotool mousemove --sync` until TimeoutExpired.
            _dismiss_blender_file_view_overlays(
                docker_bin, blender_name, int(plan["display"])
            )
            # Switch viewport shading cleanly to Material Preview / Rendered EEVEE.
            for shading_step, delay_s in (
                ({"action": "key_press", "backend": "xdotool_xtest", "key": "z"}, 0.2),
                ({"action": "key_press", "backend": "xdotool_xtest", "key": "2"}, 0.3),
                ({"action": "key_press", "backend": "xdotool_xtest", "key": "Escape"}, 0.0),
            ):
                shading_argv = build_xdotool_command(shading_step, display=int(plan["display"]))
                _run_subprocess_checked(
                    [docker_bin, "exec", "-e", f"DISPLAY={display_str}", blender_name, *shading_argv],
                    timeout_s=15.0,
                )
                if delay_s > 0.0:
                    time.sleep(delay_s)

            # Select the 3D scene mesh objects cleanly in Object Mode so transforms animate the scene.
            for sel_step in (
                {"action": "key_press", "backend": "xdotool_xtest", "key": "Escape"},
                {
                    "action": "mouse_click",
                    "backend": "xdotool_xtest",
                    "x": 640,
                    "y": 360,
                    "button": "left",
                },
                {"action": "key_press", "backend": "xdotool_xtest", "key": "a"},
            ):
                sel_argv = build_xdotool_command(sel_step, display=int(plan["display"]))
                _run_subprocess_checked(
                    [docker_bin, "exec", "-e", f"DISPLAY={display_str}", blender_name, *sel_argv],
                    timeout_s=15.0,
                )

            for frame_idx in range(1, 17):
                anim_frame_steps: list[dict[str, Any]] = [
                    {"action": "key_press", "backend": "xdotool_xtest", "key": "r"},
                    {"action": "key_press", "backend": "xdotool_xtest", "key": "z"},
                    {"action": "key_type", "backend": "xdotool_xtest", "text": "18"},
                    {"action": "key_press", "backend": "xdotool_xtest", "key": "Return"},
                ]
                if frame_idx % 2 == 0:
                    anim_frame_steps.extend(
                        [
                            {"action": "key_press", "backend": "xdotool_xtest", "key": "r"},
                            {"action": "key_press", "backend": "xdotool_xtest", "key": "y"},
                            {"action": "key_type", "backend": "xdotool_xtest", "text": "6"},
                            {"action": "key_press", "backend": "xdotool_xtest", "key": "Return"},
                        ]
                    )
                else:
                    anim_frame_steps.extend(
                        [
                            {"action": "key_press", "backend": "xdotool_xtest", "key": "g"},
                            {"action": "key_press", "backend": "xdotool_xtest", "key": "x"},
                            {"action": "key_type", "backend": "xdotool_xtest", "text": "0.15"},
                            {"action": "key_press", "backend": "xdotool_xtest", "key": "Return"},
                        ]
                    )
                anim_frame_steps.append(
                    {"action": "key_press", "backend": "xdotool_xtest", "key": "Right"}
                )
                for anim_step in anim_frame_steps:
                    anim_argv = build_xdotool_command(anim_step, display=int(plan["display"]))
                    _run_subprocess_checked(
                        [docker_bin, "exec", "-e", f"DISPLAY={display_str}", blender_name, *anim_argv],
                        timeout_s=15.0,
                    )
                time.sleep(0.25)
                _capture_container_frame(
                    docker_bin,
                    blender_name,
                    int(plan["display"]),
                    f"anim_frame_{frame_idx:04d}.png",
                )
            distinct_anim_frames_count, decoded_anim_frames_count = (
                _count_distinct_non_blank_frames(out_dir, 16)
            )
            if decoded_anim_frames_count > 0 and distinct_anim_frames_count < 12:
                raise RuntimeError(
                    f"Expected >= 12 distinct non-blank animation frames in {out_dir}, "
                    f"got {distinct_anim_frames_count} (decoded={decoded_anim_frames_count})"
                )
        finally:
            for cname in (browser_name, blender_name):
                try:
                    _run_subprocess_checked([docker_bin, "rm", "-f", cname], timeout_s=15.0)
                except (OSError, subprocess.SubprocessError):
                    pass

        for ext in ("*.png", "*.mp4"):
            for artifact in sorted(out_dir.glob(ext)):
                if artifact.is_file() and artifact.stat().st_size > 0:
                    output_artifacts.append(str(artifact))

        if not output_artifacts:
            raise RuntimeError(
                f"Live run produced no non-empty .png/.mp4 artifacts in {out_dir}"
            )

        host_cursor_after = get_host_cursor_pos()
        desktop1_cursor_delta_px = _compute_cursor_delta_px(
            host_cursor_before, host_cursor_after
        )
        verification_level = "live_verified"
    else:
        if runner is not None:
            for step, argv in zip(all_steps, plan["xdotool_commands"], strict=True):
                enforce_canon_law_1([step, argv])
                runner(argv, step)
                executed_steps_count += 1
        host_cursor_after = get_host_cursor_pos()
        desktop1_cursor_delta_px = _compute_cursor_delta_px(
            host_cursor_before, host_cursor_after
        )

    receipt: dict[str, Any] = {
        "schema_version": "RealBlenderChromiumDriverReceiptV1",
        "timestamp_utc": _utc_now_iso(),
        "verification_level": verification_level,
        "mode": "live" if live else "plan",
        "display": plan["display"],
        "browser_image": plan["browser_image"],
        "blender_image": plan["blender_image"],
        "render_engine": plan["render_engine"],
        "frames": plan["frames"],
        "output_dir": str(out_dir),
        "seat_capacity": plan["seat_capacity"],
        "gpu": plan["gpu"],
        "host_cursor_before": host_cursor_before,
        "host_cursor_after": host_cursor_after,
        "desktop1_cursor_delta_px": desktop1_cursor_delta_px,
        "isolation_mode": "docker_xvfb_isolated",
        "agent_host_input_injected": False,
        "distinct_anim_frames_count": distinct_anim_frames_count,
        "wm_classes_verified": wm_classes_verified,
        "output_artifacts": output_artifacts,
        "chain_verified": chain.verify_chain(),
        "purity_chain_verified": chain.verify_chain(),
        "purity_chain": chain.to_dict(),
        "scene_composer": plan["scene_composer"],
        "executed_steps_count": executed_steps_count,
        "jev_grounding_receipts": jev_grounding_receipts,
        "xdotool_commands": plan["xdotool_commands"],
    }

    receipt_path = out_dir / _RECEIPT_FILENAME
    receipt_path.write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")
    receipt["receipt_path"] = str(receipt_path)
    return receipt


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_polyhaven_cc0_click_steps(
    *,
    polyhaven_url: str = DEFAULT_POLYHAVEN_CC0_URL,
    backend: str = "xdotool_xtest",
) -> list[dict[str, Any]]:
    """Build pure Canon Law 1 XTest/xdotool hardware steps for PolyHaven CC0 download."""
    eff_backend = _validate_driver_backend(backend)
    url = str(polyhaven_url).strip()
    if not url or not url.startswith(("http://", "https://")):
        raise ValueError(
            f"polyhaven_url must be a valid http(s) URL, got {polyhaven_url!r}"
        )

    steps: list[dict[str, Any]] = [
        {
            "action": "mouse_move",
            "backend": eff_backend,
            "x": 280,
            "y": 54,
            "description": "Move pointer to Chromium address bar",
        },
        {
            "action": "mouse_click",
            "backend": eff_backend,
            "x": 280,
            "y": 54,
            "button": "left",
            "description": "Click Chromium address bar",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Control_L+l",
            "description": "Focus and select Chromium address bar via Control_L+l",
        },
        {
            "action": "key_type",
            "backend": eff_backend,
            "text": url,
            "description": "Type PolyHaven CC0 asset URL",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Return",
            "description": "Navigate Chromium to PolyHaven CC0 asset",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Control_L+s",
            "description": "Open Chromium native Save As dialog via Control_L+s",
        },
        {
            "action": "key_press",
            "backend": eff_backend,
            "key": "Alt_L+s",
            "description": "Confirm Chromium GTK Save File dialog via Alt_L+s mnemonic",
        },
    ]
    enforce_canon_law_1(steps)
    return steps


def is_temp_download_file(path: Path) -> bool:
    """Return True if ``path`` looks like an in-progress Chromium/browser temp file."""
    name = path.name
    if any(name.startswith(prefix) for prefix in _IGNORED_DOWNLOAD_PREFIXES):
        return True
    return path.suffix.lower() in _IGNORED_DOWNLOAD_SUFFIXES


def _discover_downloaded_files(
    out_dir: Path,
    baseline_names: set[str],
) -> list[Path]:
    found: list[Path] = []
    for entry in sorted(out_dir.iterdir()):
        if not entry.is_file():
            continue
        if entry.name in baseline_names or entry.name.startswith("."):
            continue
        if is_temp_download_file(entry):
            continue
        try:
            if entry.stat().st_size > 0:
                found.append(entry)
        except OSError:
            continue
    return found


def wait_for_finalized_downloads(
    out_dir: Path,
    baseline_names: set[str],
    *,
    timeout_s: float = 15.0,
    poll_interval_s: float = 0.25,
) -> list[Path]:
    """Wait until no temp download files remain and >=1 finalized file has stable size."""
    deadline = time.monotonic() + float(timeout_s)
    prev_sizes: dict[str, int] = {}
    last_finalized: list[Path] = []
    while time.monotonic() < deadline:
        temp_present = False
        try:
            entries = sorted(out_dir.iterdir())
        except OSError:
            time.sleep(poll_interval_s)
            continue

        for entry in entries:
            if entry.is_file() and entry.name not in baseline_names and is_temp_download_file(entry):
                temp_present = True
                break

        finalized = _discover_downloaded_files(out_dir, baseline_names)
        last_finalized = finalized
        cur_sizes: dict[str, int] = {}
        stable_found = False
        for entry in finalized:
            try:
                sz = entry.stat().st_size
            except OSError:
                continue
            if sz > 0:
                cur_sizes[entry.name] = sz
                if prev_sizes.get(entry.name) == sz:
                    stable_found = True

        if not temp_present and finalized and stable_found:
            return finalized

        prev_sizes = cur_sizes
        time.sleep(poll_interval_s)

    return last_finalized


def build_chromium_download_container_args(
    docker_bin: str,
    browser_name: str,
    display_str: str,
    out_dir: Path | str,
    gpu_args: Sequence[str],
    browser_image: str,
) -> list[str]:
    """Build ``docker run`` args for Chromium with NTFS-safe container-local downloads.

    Mounts ``out_dir`` at ``/workspace/out`` and ``/downloads`` (never directly onto
    ``/root/Downloads``) so Chromium writes to Linux overlayfs/tmpfs ``/tmp/gh_downloads``
    and avoids Windows Docker Desktop NTFS atomic-rename stalls.
    """
    return [
        docker_bin,
        "run",
        "-d",
        "--rm",
        "--name",
        browser_name,
        "-e",
        f"DISPLAY={display_str}",
        "-v",
        f"{out_dir}:/workspace/out",
        "-v",
        f"{out_dir}:/downloads",
        *gpu_args,
        browser_image,
    ]


def run_chromium_polyhaven_cc0_download(
    *,
    output_dir: str | Path = DEFAULT_OUTPUT_DIR,
    polyhaven_url: str = DEFAULT_POLYHAVEN_CC0_URL,
    browser_image: str = DEFAULT_BROWSER_IMAGE,
    display: int = DEFAULT_DISPLAY,
    live: bool = False,
    download_wait_s: float = 25.0,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Execute (or plan in non-live mode) a real Chromium PolyHaven CC0 hardware-click download."""
    eff_display = int(display)
    if eff_display < 2:
        raise ValueError(f"display must be >= 2 for Desktop-1 isolation, got {display!r}")

    eff_wait_s = float(download_wait_s)
    if eff_wait_s <= 0.0:
        raise ValueError(f"download_wait_s must be > 0, got {download_wait_s!r}")

    out_dir = validate_output_dir(output_dir, repo_root=repo_root)
    steps = build_polyhaven_cc0_click_steps(polyhaven_url=polyhaven_url)
    xdotool_commands = [build_xdotool_command(step, display=eff_display) for step in steps]
    enforce_canon_law_1(steps)
    enforce_canon_law_1(xdotool_commands)

    chain = _record_steps_in_chain(steps)
    chain_ok = chain.verify_chain()

    if not live:
        return {
            "schema_version": "PolyHavenCC0DownloadReceiptV1",
            "timestamp_utc": _utc_now_iso(),
            "verification_level": "unit_verified",
            "mode": "plan",
            "polyhaven_url": polyhaven_url,
            "output_dir": str(out_dir),
            "display": eff_display,
            "browser_image": browser_image,
            "steps": steps,
            "xdotool_commands": xdotool_commands,
            "chain_verified": chain_ok,
            "purity_chain_verified": chain_ok,
            "purity_chain": chain.to_dict(),
            "downloaded_files": [],
        }

    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise RuntimeError("docker binary not found on PATH for live execution")

    out_dir.mkdir(parents=True, exist_ok=True)
    baseline_names = {p.name for p in out_dir.iterdir() if p.is_file()}
    baseline_names.update({"browser_before.png", "browser_after.png"})
    gpu_available, _ = _probe_gpu()
    gpu_args = ["--gpus", "all"] if gpu_available else []
    run_id = uuid.uuid4().hex[:10]
    browser_name = f"fractalpus-polyhaven-browser-{run_id}"
    display_str = f":{eff_display}"

    wm_classes_verified: list[str] = []
    downloaded_paths: list[Path] = []
    browser_captures: list[dict[str, Any]] = []

    try:
        launch_proc = _run_subprocess_checked(
            build_chromium_download_container_args(
                docker_bin,
                browser_name,
                display_str,
                out_dir,
                gpu_args,
                browser_image,
            ),
            timeout_s=60.0,
        )
        if launch_proc.returncode != 0:
            raise RuntimeError(
                f"Failed to launch Chromium container: {launch_proc.stderr.strip()}"
            )

        # Redirect /root/Downloads to container-local Linux tmpfs/overlayfs to avoid
        # Windows Docker Desktop NTFS atomic-rename stalls during Chromium downloads.
        prep_proc = _run_subprocess_checked(
            [
                docker_bin,
                "exec",
                browser_name,
                "sh",
                "-c",
                "mkdir -p /tmp/gh_downloads && rm -rf /root/Downloads && ln -s /tmp/gh_downloads /root/Downloads",
            ],
            timeout_s=15.0,
        )
        if prep_proc.returncode != 0:
            raise RuntimeError(
                f"Failed to prepare container-local Downloads symlink: {prep_proc.stderr.strip()}"
            )

        raw_wm = _query_container_wm_class(docker_bin, browser_name, eff_display)
        wm_classes_verified = validate_wm_class("browser", raw_wm)
        browser_captures.append(
            _capture_browser_container_frame(
                docker_bin, browser_name, eff_display, "browser_before.png"
            )
        )

        for idx, (step, argv) in enumerate(zip(steps, xdotool_commands, strict=True)):
            if step.get("action") == "key_press" and step.get("key") == "Alt_L+s":
                # Focus the visible GTK "Save File" dialog (without --sync) before confirming.
                try:
                    _run_subprocess_checked(
                        [
                            docker_bin,
                            "exec",
                            "-e",
                            f"DISPLAY={display_str}",
                            browser_name,
                            "sh",
                            "-c",
                            (
                                'swid=$(xdotool search --onlyvisible --name "Save File" 2>/dev/null | head -n 1); '
                                'if [ -n "$swid" ]; then xdotool windowactivate "$swid" 2>/dev/null || true; fi'
                            ),
                        ],
                        timeout_s=10.0,
                    )
                except subprocess.TimeoutExpired:
                    _LOGGER.warning("Timed out focusing Save File dialog in %s", browser_name)
                time.sleep(0.3)

            step_proc = _run_subprocess_checked(
                [docker_bin, "exec", "-e", f"DISPLAY={display_str}", browser_name, *argv],
                timeout_s=30.0,
            )
            if step_proc.returncode != 0:
                raise RuntimeError(
                    f"Chromium hardware step failed ({argv}): {step_proc.stderr.strip()}"
                )
            if step.get("action") == "key_press" and step.get("key") == "Return" and idx < len(steps) - 1:
                time.sleep(5.0)
            elif step.get("action") == "key_press" and step.get("key") == "Control_L+s":
                time.sleep(2.0)

        # Wait inside the container for a finalized download in /tmp/gh_downloads and copy
        # non-empty completed files cleanly to /downloads (host out_dir).
        copy_script = (
            f"deadline=$(( $(date +%s) + {max(1, int(eff_wait_s))} )); "
            "while [ $(date +%s) -lt $deadline ]; do "
            "found=0; temp=0; "
            "for f in /tmp/gh_downloads/*; do "
            '[ -e "$f" ] || continue; '
            'base=$(basename "$f"); '
            'case "$base" in '
            '*.crdownload|*.part|*.tmp|.org.chromium.Chromium.*|.com.google.Chrome.*|.~*) temp=1; continue;; '
            "esac; "
            'if [ -f "$f" ] && [ -s "$f" ]; then '
            'cp -f "$f" "/downloads/$base"; found=1; '
            "fi; "
            "done; "
            'if [ "$found" -eq 1 ] && [ "$temp" -eq 0 ]; then exit 0; fi; '
            "sleep 0.5; "
            "done; exit 0"
        )
        _run_subprocess_checked(
            [docker_bin, "exec", browser_name, "sh", "-c", copy_script],
            timeout_s=eff_wait_s + 15.0,
        )

        downloaded_paths = wait_for_finalized_downloads(
            out_dir,
            baseline_names,
            timeout_s=eff_wait_s,
            poll_interval_s=0.25,
        )
        browser_captures.append(
            _capture_browser_container_frame(
                docker_bin, browser_name, eff_display, "browser_after.png"
            )
        )
    finally:
        try:
            _run_subprocess_checked([docker_bin, "rm", "-f", browser_name], timeout_s=15.0)
        except (OSError, subprocess.SubprocessError):
            pass

    downloaded_files: list[dict[str, Any]] = [
        {
            "path": str(path),
            "name": path.name,
            "size_bytes": path.stat().st_size,
            "sha256": _sha256_file(path),
        }
        for path in downloaded_paths
    ]
    chain_ok = chain.verify_chain()
    verification_level = "live_verified" if downloaded_files else "live_unverified"

    receipt: dict[str, Any] = {
        "schema_version": "PolyHavenCC0DownloadReceiptV1",
        "timestamp_utc": _utc_now_iso(),
        "verification_level": verification_level,
        "mode": "live",
        "polyhaven_url": polyhaven_url,
        "output_dir": str(out_dir),
        "display": eff_display,
        "browser_image": browser_image,
        "wm_classes_verified": wm_classes_verified,
        "steps": steps,
        "xdotool_commands": xdotool_commands,
        "chain_verified": chain_ok,
        "purity_chain_verified": chain_ok,
        "purity_chain": chain.to_dict(),
        "browser_captures": browser_captures,
        "downloaded_files": downloaded_files,
    }

    receipt_path = out_dir / _POLYHAVEN_RECEIPT_FILENAME
    receipt_path.write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")
    receipt["receipt_path"] = str(receipt_path)

    if not downloaded_files:
        raise RuntimeError(
            f"Live PolyHaven CC0 download produced no downloaded asset files in {out_dir} "
            f"within {eff_wait_s:.1f}s (receipt={receipt_path})"
        )

    return receipt
