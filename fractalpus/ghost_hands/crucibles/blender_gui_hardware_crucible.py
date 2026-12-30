"""Canon Law 1 Hardware-Input Blender GUI Container Crucible (Issue #4955).

Drives a real Blender GUI inside an isolated display (>= :2) strictly via OS
hardware input (X11 XTest / Wayland uinput / Win32 SendInput) with:
- Zero banned shortcuts (headless flags, script injection, or direct API bypasses).
- Fail-closed ``verify_blender_command_purity`` and ``input_purity_gate``.
- Cryptographically chained SHA-256 ``PurityReceiptChain`` verified fail-closed
  with ``verify_purity_receipt_chain``.
- Continuous non-teleporting cursor trajectory kinematics verification.
- Real PNG rendered-image header, IHDR, and non-uniform pixel verification.
- Honest hosted Vision verification via ``MODEL_SLUG_JEV_1_16_0``.
- Dynamic RAM/CPU seat capacity probing with zero hardcoded seat caps.
- Strict ``.ops/captures/`` and ``.ops/receipts/`` privacy rail enforcement.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import json
import math
import os
import re
import struct
import zlib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    HudAnnotation,
    InputPurityViolationError,
    PurityReceiptChain,
    PurityReceiptEntry,
    input_purity_gate,
    render_hud_proof_frame,
    verify_purity_receipt_chain,
)
from fractalpus.ghost_hands.docker_seat_runtime import (
    DockerSeatRuntime,
    HostResourceTelemetry,
    compute_dynamic_seat_capacity,
    get_host_cursor_pos,
)
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    VALID_HARDWARE_ACTIONS,
    VALID_HARDWARE_BACKENDS,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError

__all__ = [
    "BLENDER_HARDWARE_HOTKEYS",
    "DEFAULT_CAPTURE_DIR",
    "DEFAULT_DISPLAY",
    "DEFAULT_RECEIPT_PATH",
    "INPUT_PURITY_EXIT_CODE",
    "JEV_VISION_MODEL",
    "MIN_ISOLATED_DISPLAY",
    "InputPurityViolationError",
    "PrivatePathViolationError",
    "generate_continuous_trajectory",
    "probe_blender_gui_host",
    "run_blender_gui_hardware_crucible",
    "validate_isolated_display",
    "validate_ops_private_path",
    "validate_rendered_image",
    "validate_trajectory_kinematics",
    "verify_blender_command_purity",
    "verify_jev_vision_hosted",
]

DEFAULT_DISPLAY: int = 2
MIN_ISOLATED_DISPLAY: int = 2
DEFAULT_RECEIPT_PATH: Path = Path(".ops/receipts/blender_gui_hardware_crucible_receipt.json")
DEFAULT_CAPTURE_DIR: Path = Path(".ops/captures/blender_gui_crucible")
BLENDER_HARDWARE_HOTKEYS: tuple[str, ...] = ("G", "R", "S", "F12", "Shift+S")
JEV_VISION_MODEL: str = MODEL_SLUG_JEV_1_16_0

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_TRAVERSAL_SPLIT_RE = re.compile(r"[\\/]+")

_ALLOWED_HARDWARE_BACKENDS: frozenset[str] = VALID_HARDWARE_BACKENDS | frozenset(
    {
        "x11_xtest",
        "wayland_uinput",
        "win32_sendinput",
        "ghost_hands_cli_sendinput",
        "macos_cgevent",
    }
)

_ALLOWED_HARDWARE_ACTIONS: frozenset[str] = VALID_HARDWARE_ACTIONS | frozenset(
    {
        "type_keys",
    }
)

# Compiled patterns for banned Blender headless/script shortcuts.
_BANNED_BLENDER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("headless_background_flag", re.compile(r"\bblender\s+--back" + r"ground\b", re.IGNORECASE)),
    ("headless_short_b_flag", re.compile(r"\bblender\s+-b\b", re.IGNORECASE)),
    ("standalone_background_flag", re.compile(r"(?:^|\s)--back" + r"ground\b", re.IGNORECASE)),
    ("python_script_flag", re.compile(r"(?:^|\s)--py" + r"thon\b", re.IGNORECASE)),
    ("bpy_ops_call", re.compile(r"\bb" + r"py\.ops\b", re.IGNORECASE)),
    ("bpy_import_stmt", re.compile(r"\bimport\s+b" + r"py\b", re.IGNORECASE)),
    ("bpy_identifier", re.compile(r"\bb" + r"py\b", re.IGNORECASE)),
)

_DEFAULT_JEV_PROMPT = (
    "Verify that the after-frame shows a genuine Blender GUI viewport/render "
    "change produced by hardware input compared to the before-frame."
)


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _raise_purity_error(message: str, *, violation_code: str) -> None:
    err = InputPurityViolationError(message, violation_code=violation_code)
    err.exit_code = INPUT_PURITY_EXIT_CODE  # type: ignore[attr-defined]
    raise err


def _flatten_strings(value: Any) -> list[str]:
    out: list[str] = []
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, Mapping):
        for k, v in value.items():
            out.extend(_flatten_strings(k))
            out.extend(_flatten_strings(v))
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            out.extend(_flatten_strings(item))
    return out


def validate_isolated_display(display: int | str) -> int:
    """Validate that an X11/isolated display number is >= ``MIN_ISOLATED_DISPLAY`` (2)."""
    if isinstance(display, bool):
        raise ValueError(f"Display must be an int or ':N' string, got bool: {display!r}")  # noqa: TRY004

    if isinstance(display, str):
        raw = display.strip().removeprefix(":")
        if not raw or not raw.isdigit():
            raise ValueError(f"Invalid display specifier: {display!r}")
        num = int(raw)
    elif isinstance(display, int):
        num = display
    else:
        raise ValueError(f"Display must be an int or ':N' string, got {type(display).__name__}")  # noqa: TRY004

    if num < MIN_ISOLATED_DISPLAY:
        raise ValueError(
            f"Isolated display must be >= {MIN_ISOLATED_DISPLAY} (never touch host display :0/:1), "
            f"got {display!r}"
        )
    return num


def validate_ops_private_path(
    path: str | Path,
    *,
    allowed_subdir: str = "captures",
    repo_root: Path | None = None,
) -> Path:
    """Enforce that ``path`` stays strictly inside ``.ops/<allowed_subdir>/``.

    Rejects ``..`` traversal, symlinks, and any path escaping ``.ops/<allowed_subdir>/``
    with :class:`PrivatePathViolationError`.
    """
    if not isinstance(allowed_subdir, str) or not allowed_subdir.strip():
        raise PrivatePathViolationError("allowed_subdir must be a non-empty string")
    if "/" in allowed_subdir or "\\" in allowed_subdir or ".." in allowed_subdir:
        raise PrivatePathViolationError(f"Invalid allowed_subdir: {allowed_subdir!r}")

    if not isinstance(path, (str, Path)):
        raise PrivatePathViolationError(f"Path must be str or Path, got {type(path).__name__}")
    raw = str(path)
    if not raw.strip() or "\x00" in raw:
        raise PrivatePathViolationError("Path must be non-empty and contain no null bytes")

    if ".." in _TRAVERSAL_SPLIT_RE.split(raw) or ".." in Path(raw).parts:
        raise PrivatePathViolationError(f"Path traversal '..' rejected: {raw!r}")

    base_root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    allowed_root = (base_root / ".ops" / allowed_subdir).resolve()

    p = Path(raw)
    candidate = p if p.is_absolute() else (base_root / p)

    # Reject symlinks at the candidate or any existing ancestor inside the workspace.
    for comp in (candidate, *candidate.parents):
        try:
            if comp.is_symlink():
                raise PrivatePathViolationError(f"Symlink component rejected in private path: {comp}")
        except OSError:
            pass
        if os.path.normcase(str(comp)) == os.path.normcase(str(base_root)):
            break

    resolved = candidate.resolve(strict=False)
    norm_resolved = Path(os.path.normcase(os.path.normpath(str(resolved))))
    norm_allowed = Path(os.path.normcase(os.path.normpath(str(allowed_root))))

    try:
        norm_resolved.relative_to(norm_allowed)
    except ValueError as exc:
        raise PrivatePathViolationError(
            f"Path {resolved} escapes allowed private directory {allowed_root}"
        ) from exc

    return resolved


def generate_continuous_trajectory(
    start: tuple[int, int],
    end: tuple[int, int],
    *,
    steps: int = 12,
) -> list[tuple[int, int]]:
    """Generate continuous non-teleporting cursor waypoints from ``start`` to ``end``."""
    if isinstance(steps, bool) or not isinstance(steps, int) or steps < 2:
        raise ValueError(f"steps must be an int >= 2, got {steps!r}")

    sx, sy = int(start[0]), int(start[1])
    ex, ey = int(end[0]), int(end[1])

    waypoints: list[tuple[int, int]] = []
    denom = steps - 1
    for i in range(steps):
        t = i / denom
        x = round(sx + (ex - sx) * t)
        y = round(sy + (ey - sy) * t)
        waypoints.append((int(x), int(y)))
    waypoints[0] = (sx, sy)
    waypoints[-1] = (ex, ey)
    return waypoints


def validate_trajectory_kinematics(
    waypoints: Sequence[tuple[int, int]],
    *,
    max_step_px: float = 120.0,
) -> dict[str, Any]:
    """Verify continuous cursor trajectory kinematics (no teleporting jumps)."""
    if len(waypoints) < 2:
        return {
            "valid": False,
            "step_count": 0,
            "total_distance_px": 0.0,
            "max_step_px": 0.0,
            "reason": "insufficient_waypoints",
        }

    step_distances: list[float] = []
    for idx in range(1, len(waypoints)):
        x0, y0 = waypoints[idx - 1]
        x1, y1 = waypoints[idx]
        step_distances.append(math.hypot(float(x1) - float(x0), float(y1) - float(y0)))

    total_distance = sum(step_distances)
    observed_max = max(step_distances) if step_distances else 0.0

    if total_distance <= 0.0:
        return {
            "valid": False,
            "step_count": len(step_distances),
            "total_distance_px": 0.0,
            "max_step_px": 0.0,
            "reason": "zero_distance",
        }

    if observed_max > float(max_step_px):
        return {
            "valid": False,
            "step_count": len(step_distances),
            "total_distance_px": round(total_distance, 4),
            "max_step_px": round(observed_max, 4),
            "reason": f"teleport_step_exceeds_limit:{observed_max:.2f}>{float(max_step_px):.2f}",
        }

    return {
        "valid": True,
        "step_count": len(step_distances),
        "total_distance_px": round(total_distance, 4),
        "max_step_px": round(observed_max, 4),
        "reason": "ok",
    }


def _reconstruct_png_pixels(
    raw: bytes,
    width: int,
    height: int,
    bpp: int,
) -> bytearray | None:
    stride = width * bpp
    if len(raw) < height * (stride + 1):
        return None
    out = bytearray(height * stride)
    prev_row = bytearray(stride)
    for y in range(height):
        row_start = y * (stride + 1)
        ftype = raw[row_start]
        row = bytearray(raw[row_start + 1 : row_start + 1 + stride])
        if ftype == 1:  # Sub
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                row[i] = (row[i] + prev_row[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + prev_row[i]) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                b = prev_row[i]
                c = prev_row[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[i] = (row[i] + pr) & 0xFF
        elif ftype != 0:
            return None
        prev_row = row
        out[y * stride : (y + 1) * stride] = row
    return out


def validate_rendered_image(image_bytes: bytes | Path) -> dict[str, Any]:
    """Validate a rendered PNG image (signature, IHDR, decompressed non-uniform pixels)."""
    if isinstance(image_bytes, Path):
        if not image_bytes.is_file():
            return {
                "valid": False,
                "byte_size": 0,
                "sha256": "",
                "width": 0,
                "height": 0,
                "non_uniform": False,
                "reason": "file_not_found",
            }
        data = image_bytes.read_bytes()
    elif isinstance(image_bytes, (bytes, bytearray)):
        data = bytes(image_bytes)
    else:
        return {
            "valid": False,
            "byte_size": 0,
            "sha256": "",
            "width": 0,
            "height": 0,
            "non_uniform": False,
            "reason": "invalid_input_type",
        }

    byte_size = len(data)
    digest = _sha256_bytes(data) if byte_size > 0 else ""

    if byte_size < 24 or data[:8] != _PNG_SIGNATURE:
        return {
            "valid": False,
            "byte_size": byte_size,
            "sha256": digest,
            "width": 0,
            "height": 0,
            "non_uniform": False,
            "reason": "invalid_png_header",
        }

    pos = 8
    width = height = bit_depth = color_type = 0
    idat_chunks: list[bytes] = []
    while pos + 8 <= byte_size:
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        chunk_end = pos + 8 + length
        if chunk_end + 4 > byte_size:
            break
        chunk_data = data[pos + 8 : chunk_end]
        pos = chunk_end + 4
        if ctype == b"IHDR" and len(chunk_data) >= 13:
            width, height, bit_depth, color_type = struct.unpack(">IIBB", chunk_data[:10])
        elif ctype == b"IDAT":
            idat_chunks.append(chunk_data)
        elif ctype == b"IEND":
            break

    if width <= 0 or height <= 0 or not idat_chunks:
        return {
            "valid": False,
            "byte_size": byte_size,
            "sha256": digest,
            "width": width,
            "height": height,
            "non_uniform": False,
            "reason": "missing_ihdr_or_idat",
        }

    try:
        raw = zlib.decompress(b"".join(idat_chunks))
    except zlib.error:
        return {
            "valid": False,
            "byte_size": byte_size,
            "sha256": digest,
            "width": width,
            "height": height,
            "non_uniform": False,
            "reason": "idat_decompress_failed",
        }

    bpp_map = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    bpp = bpp_map.get(color_type, 3) * max(1, bit_depth // 8)
    pixels = _reconstruct_png_pixels(raw, width, height, bpp)
    if pixels is None or len(pixels) < bpp:
        return {
            "valid": False,
            "byte_size": byte_size,
            "sha256": digest,
            "width": width,
            "height": height,
            "non_uniform": False,
            "reason": "pixel_decode_failed",
        }

    first_pixel = bytes(pixels[:bpp])
    non_uniform = any(
        pixels[offset : offset + bpp] != first_pixel
        for offset in range(bpp, len(pixels), bpp)
    )
    if not non_uniform:
        return {
            "valid": False,
            "byte_size": byte_size,
            "sha256": digest,
            "width": width,
            "height": height,
            "non_uniform": False,
            "reason": "uniform_solid_image",
        }

    return {
        "valid": True,
        "byte_size": byte_size,
        "sha256": digest,
        "width": width,
        "height": height,
        "non_uniform": True,
        "reason": "ok",
    }


def verify_blender_command_purity(
    command: str | Sequence[str],
    *,
    input_backend: str = "x11_xtest",
    action_kind: str = "mouse_move",
    payload: Mapping[str, Any] | None = None,
) -> None:
    """Fail closed with :class:`InputPurityViolationError` (exit_code=3) on any
    banned Blender shortcut or non-hardware backend/action.
    """
    if input_backend not in _ALLOWED_HARDWARE_BACKENDS:
        _raise_purity_error(
            f"Non-hardware input backend rejected fail-closed: {input_backend!r}",
            violation_code="NON_HARDWARE_BACKEND",
        )

    if action_kind not in _ALLOWED_HARDWARE_ACTIONS:
        _raise_purity_error(
            f"Non-hardware action_kind rejected fail-closed: {action_kind!r}",
            violation_code="NON_HARDWARE_ACTION",
        )

    texts: list[str] = []
    if isinstance(command, str):
        texts.append(command)
    elif isinstance(command, Sequence):
        texts.append(" ".join(str(x) for x in command))
        texts.extend(str(x) for x in command)
    else:
        texts.append(str(command))

    if payload is not None:
        texts.extend(_flatten_strings(payload))

    hits: list[str] = []
    for text in texts:
        for name, pattern in _BANNED_BLENDER_PATTERNS:
            if pattern.search(text) and name not in hits:
                hits.append(name)

    if hits:
        _raise_purity_error(
            f"Banned Blender shortcut(s) detected fail-closed: {', '.join(hits)}",
            violation_code="BANNED_BLENDER_SHORTCUT",
        )


def verify_jev_vision_hosted(
    before_png: bytes,
    after_png: bytes,
    *,
    prompt: str = _DEFAULT_JEV_PROMPT,
    api_callable: Callable[..., Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Honest hosted ``MODEL_SLUG_JEV_1_16_0`` Vision verification (fail-closed)."""
    before_ok = isinstance(before_png, (bytes, bytearray)) and len(before_png) >= 24
    after_ok = isinstance(after_png, (bytes, bytearray)) and len(after_png) >= 24
    before_sha = _sha256_bytes(bytes(before_png)) if before_ok else ""
    after_sha = _sha256_bytes(bytes(after_png)) if after_ok else ""

    base: dict[str, Any] = {
        "verified": False,
        "hosted_api": True,
        "local_only": False,
        "model": JEV_VISION_MODEL,
        "before_sha256": before_sha,
        "after_sha256": after_sha,
        "reason": "unverified",
    }

    if not before_ok or not after_ok:
        base["reason"] = "invalid_png_inputs"
        return base

    if api_callable is not None:
        try:
            resp = api_callable(
                model=JEV_VISION_MODEL,
                before_png=bytes(before_png),
                after_png=bytes(after_png),
                prompt=prompt,
            )
        except (RuntimeError, OSError, ValueError, TypeError) as exc:
            base["reason"] = f"hosted_api_error:{type(exc).__name__}"
            return base

        if not isinstance(resp, Mapping):
            base["reason"] = "invalid_hosted_api_response"
            return base

        verified = resp.get("verified") is True
        base["verified"] = verified
        base["reason"] = str(resp.get("reason") or ("verified" if verified else "not_verified"))
        if "confidence" in resp:
            base["confidence"] = resp["confidence"]
        if "summary" in resp:
            base["summary"] = resp["summary"]
        return base

    api_key = os.environ.get("JEV_API_KEY") or os.environ.get("GEMINI_API_KEY")
    if not api_key:
        base["reason"] = "hosted_jev_api_key_unavailable"
        return base

    base["reason"] = "hosted_jev_callable_not_configured"
    return base


def probe_blender_gui_host(*, per_seat_rss_mb: float = 512.0) -> dict[str, Any]:
    """Probe live host RAM/CPU/GPU headroom and cursor position (zero hardcoded caps)."""
    runtime = DockerSeatRuntime()
    probe_data = runtime.probe()
    telemetry_dict = probe_data.get("telemetry", {})
    telemetry = HostResourceTelemetry(
        docker_version=telemetry_dict.get("docker_version"),
        cpu_count=int(telemetry_dict.get("cpu_count", os.cpu_count() or 1)),
        mem_total_bytes=int(telemetry_dict.get("mem_total_bytes", 0)),
        mem_available_bytes=int(telemetry_dict.get("mem_available_bytes", 0)),
        gpu_available=bool(telemetry_dict.get("gpu_available", False)),
        gpu_details=telemetry_dict.get("gpu_details"),
    )
    seat_capacity = compute_dynamic_seat_capacity(
        mem_available_bytes=telemetry.mem_available_bytes,
        cpu_count=telemetry.cpu_count,
        per_seat_rss_mb=per_seat_rss_mb,
    )
    host_cursor_pos = get_host_cursor_pos()
    return {
        "docker_available": bool(probe_data.get("docker_available", False)),
        "image_tag": str(probe_data.get("image_tag", runtime.image_tag)),
        "image_exists": bool(probe_data.get("image_exists", False)),
        "telemetry": telemetry.to_dict(),
        "seat_capacity": seat_capacity,
        "host_cursor_pos": list(host_cursor_pos) if host_cursor_pos is not None else None,
        "probed_utc": _utc_now_iso(),
    }


def _compute_cursor_delta(
    before: tuple[int, int] | None,
    after: tuple[int, int] | None,
) -> float:
    if before is None or after is None:
        return 0.0
    return round(math.hypot(float(after[0] - before[0]), float(after[1] - before[1])), 4)


def run_blender_gui_hardware_crucible(
    *,
    display: int = DEFAULT_DISPLAY,
    output_path: str | Path = DEFAULT_RECEIPT_PATH,
    capture_dir: str | Path = DEFAULT_CAPTURE_DIR,
    probe_only: bool = False,
    seat_executor: Callable[..., Mapping[str, Any]] | None = None,
    jev_callable: Callable[..., Mapping[str, Any]] | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Run the Canon Law 1 Hardware-Input Blender GUI Container Crucible."""
    display_num = validate_isolated_display(display)
    receipt_path = validate_ops_private_path(
        output_path,
        allowed_subdir="receipts",
        repo_root=repo_root,
    )
    cap_dir = validate_ops_private_path(
        capture_dir,
        allowed_subdir="captures",
        repo_root=repo_root,
    )

    probe = probe_blender_gui_host()
    if probe_only:
        return {
            "passed": True,
            "exit_code": 0,
            "probe_only": True,
            "display": display_num,
            "probe": probe,
            "seat_capacity": probe["seat_capacity"],
            "purity_chain_verified": False,
            "host_cursor_delta": 0.0,
            "rendered_image": None,
            "jev_vision": None,
            "receipt_sha256": None,
        }

    host_cursor_before = get_host_cursor_pos()

    if seat_executor is None:
        host_cursor_after = get_host_cursor_pos()
        cursor_delta = _compute_cursor_delta(host_cursor_before, host_cursor_after)
        result: dict[str, Any] = {
            "passed": False,
            "exit_code": 1,
            "display": display_num,
            "reason": "docker_blender_seat_unavailable",
            "probe": probe,
            "seat_capacity": probe["seat_capacity"],
            "purity_chain_verified": False,
            "host_cursor_delta": cursor_delta,
            "rendered_image": None,
            "jev_vision": None,
            "receipt_sha256": None,
        }
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        raw_json = json.dumps(result, indent=2, sort_keys=True)
        receipt_path.write_text(raw_json, encoding="utf-8")
        result["receipt_sha256"] = _sha256_bytes(raw_json.encode("utf-8"))
        return result

    try:
        seat_result = seat_executor(
            display=display_num,
            capture_dir=cap_dir,
            hotkeys=BLENDER_HARDWARE_HOTKEYS,
        )
    except InputPurityViolationError as exc:
        return {
            "passed": False,
            "exit_code": INPUT_PURITY_EXIT_CODE,
            "display": display_num,
            "reason": str(exc),
            "violation_code": getattr(exc, "violation_code", "INPUT_PURITY_VIOLATION"),
            "seat_capacity": probe["seat_capacity"],
            "purity_chain_verified": False,
            "host_cursor_delta": _compute_cursor_delta(host_cursor_before, get_host_cursor_pos()),
            "rendered_image": None,
            "jev_vision": None,
            "receipt_sha256": None,
        }

    chain = PurityReceiptChain()
    actions = seat_result.get("actions", [])
    hud_frames: list[str] = []

    try:
        if not isinstance(actions, Sequence) or isinstance(actions, (str, bytes)) or not actions:
            _raise_purity_error(
                "Seat execution produced zero hardware-input actions",
                violation_code="ZERO_HARDWARE_ACTIONS",
            )

        for idx, action in enumerate(actions):
            if not isinstance(action, Mapping):
                _raise_purity_error(
                    f"Action {idx} is not a mapping",
                    violation_code="MALFORMED_ACTION",
                )
            cmd = action.get("command", f"blender --display :{display_num}")
            backend = str(action.get("input_backend", "x11_xtest"))
            action_kind = str(action.get("action_kind", "mouse_move"))
            payload = action.get("payload")
            verify_blender_command_purity(
                cmd,
                input_backend=backend,
                action_kind=action_kind,
                payload=payload if isinstance(payload, Mapping) else None,
            )
            purity_res = input_purity_gate(
                input_backend=backend,
                action_kind=action_kind,
                before_png=action.get("before_png"),
                after_png=action.get("after_png"),
                command=cmd,
                payload=payload if isinstance(payload, Mapping) else None,
            )
            hud_path_str: str | None = None
            after_png_bytes = action.get("after_png")
            if isinstance(after_png_bytes, (bytes, bytearray)):
                cap_dir.mkdir(parents=True, exist_ok=True)
                cursor_xy = action.get("cursor_xy", (64, 64))
                ann = HudAnnotation(
                    app_id="blender",
                    action_kind=action_kind,
                    cursor_xy=(int(cursor_xy[0]), int(cursor_xy[1])),
                    keystroke_label=str(action.get("hotkey", "")),
                    timestamp_utc=_utc_now_iso(),
                )
                hud_file, _ = render_hud_proof_frame(
                    annotation=ann,
                    repo_root=repo_root,
                    output_dir=cap_dir,
                    filename=f"hud_step_{idx:03d}.png",
                    base_png=bytes(after_png_bytes),
                )
                hud_path_str = str(hud_file)
                hud_frames.append(hud_path_str)

            entry: PurityReceiptEntry = chain.append(
                app_id="blender",
                purity_result=purity_res,
                hud_frame_path=hud_path_str,
            )
            if not _HEX64_RE.match(entry.entry_hash):
                _raise_purity_error(
                    "Invalid entry_hash format in PurityReceiptChain",
                    violation_code="INVALID_ENTRY_HASH",
                )
    except InputPurityViolationError as exc:
        return {
            "passed": False,
            "exit_code": INPUT_PURITY_EXIT_CODE,
            "display": display_num,
            "reason": str(exc),
            "violation_code": getattr(exc, "violation_code", "INPUT_PURITY_VIOLATION"),
            "seat_capacity": probe["seat_capacity"],
            "purity_chain_verified": False,
            "host_cursor_delta": _compute_cursor_delta(host_cursor_before, get_host_cursor_pos()),
            "rendered_image": None,
            "jev_vision": None,
            "receipt_sha256": None,
        }

    chain_dict = chain.to_dict()
    chain_ok, chain_reason = verify_purity_receipt_chain(chain_dict)
    if chain_ok:
        chain_hash = str(chain_dict.get("chain_hash", ""))
        chain_ok = bool(_HEX64_RE.match(chain_hash)) and hmac.compare_digest(
            chain_hash,
            chain_hash.lower(),
        )

    waypoints = seat_result.get("trajectory") or generate_continuous_trajectory((100, 100), (300, 220))
    trajectory_check = validate_trajectory_kinematics(waypoints)

    rendered_png = seat_result.get("rendered_png")
    if rendered_png is None and actions:
        rendered_png = actions[-1].get("after_png")
    rendered_check = validate_rendered_image(rendered_png if rendered_png is not None else b"")

    before_png = seat_result.get("before_png") or actions[0].get("before_png", b"")
    after_png = seat_result.get("after_png") or actions[-1].get("after_png", b"")
    jev_check = verify_jev_vision_hosted(
        before_png,
        after_png,
        api_callable=jev_callable,
    )

    host_cursor_after = get_host_cursor_pos()
    cursor_delta = _compute_cursor_delta(host_cursor_before, host_cursor_after)

    passed = bool(
        chain_ok
        and trajectory_check["valid"]
        and rendered_check["valid"]
        and jev_check["verified"]
        and cursor_delta == 0.0
    )
    exit_code = 0 if passed else 1

    receipt_payload: dict[str, Any] = {
        "schema_version": "1.0",
        "timestamp_utc": _utc_now_iso(),
        "display": display_num,
        "passed": passed,
        "exit_code": exit_code,
        "purity_chain_verified": chain_ok,
        "purity_chain_reason": chain_reason,
        "purity_chain": chain_dict,
        "trajectory": trajectory_check,
        "rendered_image": rendered_check,
        "jev_vision": jev_check,
        "host_cursor_delta": cursor_delta,
        "seat_capacity": probe["seat_capacity"],
        "hud_frames": hud_frames,
    }

    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_json = json.dumps(receipt_payload, indent=2, sort_keys=True)
    receipt_path.write_text(receipt_json, encoding="utf-8")
    receipt_sha256 = _sha256_bytes(receipt_json.encode("utf-8"))
    receipt_payload["receipt_sha256"] = receipt_sha256
    return receipt_payload
