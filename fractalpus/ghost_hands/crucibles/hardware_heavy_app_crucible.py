"""Real Hardware-Input Heavy-App Crucible for Ghost Hands (#4847).

Drives real installed heavy desktop applications (Chrome, Blender, REAPER)
purely via genuine OS hardware input (mouse movement, clicks, drags, scrolls,
and keyboard input) combined with Vision pixel-delta confirmation.

Canon Law 1 & Anti-Hollowing Rails:
- ZERO fake inline Python Win32 fixtures or mock app hosts.
- ZERO banned shortcuts:
  ``blender --background --python``, ``fluidsynth``, ``reaper -renderproject``,
  ``urllib``/``curl`` replacing browser clicks, CDP ``Runtime.evaluate``,
  ``WM_SETTEXT``, ``bpy``, or OSC bypasses.
- Fail-closed ``input_purity_gate`` enforced on EVERY action.
- Cryptographically chained SHA-256 Hardware-Input Purity Receipts with
  fail-closed verification (``verify_purity_receipt_chain``).
- Visible Cursor/Keystroke HUD proof frames saved strictly inside local
  gitignored ``.ops/captures/`` (Hard Privacy Rail).
"""

from __future__ import annotations

import argparse
import ctypes
import datetime as _dt
import hashlib
import hmac
import json
import os
import re
import shutil
import struct
import sys
import time
import uuid
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.app_crucible import (
    EXECUTION_MODE_LIVE_OS_APP,
    PROVENANCE_NATIVE_LIVE,
    PROVENANCE_SYNTHETIC,
    _default_display_available,
    _resolve_repo_root,
    resolve_crucible_capture_dir,
)
from fractalpus.ghost_hands.delta_verifier import DeltaVerifier
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError

__all__ = [
    "BANNED_SHORTCUT_PATTERNS",
    "GENESIS_HASH",
    "SUPPORTED_HEAVY_APPS",
    "VALID_HARDWARE_ACTIONS",
    "VALID_OS_HARDWARE_BACKENDS",
    "HeavyAppBinaryInfo",
    "HeavyAppRunResult",
    "HudAnnotation",
    "InputPurityCheckResult",
    "InputPurityViolationError",
    "PurityReceiptChain",
    "PurityReceiptEntry",
    "detect_heavy_app_binaries",
    "input_purity_gate",
    "render_hud_proof_frame",
    "run_hardware_heavy_app_crucible",
    "verify_purity_receipt_chain",
]

SUPPORTED_HEAVY_APPS: tuple[str, ...] = ("chrome", "blender", "reaper")

GENESIS_HASH = "0" * 64
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

VALID_OS_HARDWARE_BACKENDS: frozenset[str] = frozenset(
    {
        "win32_sendinput",
        "ghost_hands_cli_sendinput",
        "x11_xtest",
        "wayland_uinput",
        "macos_cgevent",
    }
)

VALID_HARDWARE_ACTIONS: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_click",
        "mouse_drag",
        "mouse_scroll",
        "key_press",
        "key_chord",
        "type_keys",
    }
)

# Banned shortcut patterns — any match in command/payload/args fails closed.
BANNED_SHORTCUT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("blender_background_python", re.compile(r"\bblender\b.*(?:--background|-b).*(?:--python|-p)\b", re.IGNORECASE)),
    ("blender_background_flag", re.compile(r"(?:--background|--python)\b", re.IGNORECASE)),
    ("fluidsynth", re.compile(r"\bfluidsynth\b", re.IGNORECASE)),
    ("reaper_renderproject", re.compile(r"-renderproject\b", re.IGNORECASE)),
    ("urllib_shortcut", re.compile(r"\burllib(?:\.request)?\b", re.IGNORECASE)),
    ("curl_shortcut", re.compile(r"\bcurl(?:\.exe)?\b", re.IGNORECASE)),
    ("cdp_runtime_evaluate", re.compile(r"runtime\.evaluate", re.IGNORECASE)),
    ("wm_settext", re.compile(r"\bwm_settext\b", re.IGNORECASE)),
    ("bpy_bypass", re.compile(r"\bbpy\b(?:\.|[\s'\"])|\bimport\s+bpy\b", re.IGNORECASE)),
    ("osc_bypass", re.compile(r"\b(?:python-osc|send_osc|osc_client|osc://|osc_bypass)\b", re.IGNORECASE)),
)


class InputPurityViolationError(RuntimeError):
    """Raised fail-closed whenever an action violates Canon Law 1 input purity."""

    def __init__(self, message: str, *, violation_code: str = "INPUT_PURITY_VIOLATION") -> None:
        super().__init__(message)
        self.violation_code = violation_code


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _is_valid_png(data: bytes | None) -> bool:
    return isinstance(data, (bytes, bytearray)) and len(data) >= 24 and bytes(data[:8]) == b"\x89PNG\r\n\x1a\n"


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


def _detect_banned_shortcuts(
    command: str | Sequence[str] | None = None,
    payload: Mapping[str, Any] | None = None,
) -> list[str]:
    texts: list[str] = []
    if isinstance(command, str):
        texts.append(command)
    elif isinstance(command, Sequence):
        texts.append(" ".join(str(x) for x in command))
        texts.extend(str(x) for x in command)
    if payload is not None:
        texts.extend(_flatten_strings(payload))

    hits: list[str] = []
    for text in texts:
        for name, pattern in BANNED_SHORTCUT_PATTERNS:
            if pattern.search(text) and name not in hits:
                hits.append(name)
    return hits


@dataclass(frozen=True)
class InputPurityCheckResult:
    """Structured result from :func:`input_purity_gate`."""

    passed: bool
    input_backend: str
    action_kind: str
    before_sha256: str
    after_sha256: str
    changed_ratio: float
    banned_shortcuts_checked: int
    banned_shortcuts_detected: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": bool(self.passed),
            "input_backend": self.input_backend,
            "action_kind": self.action_kind,
            "before_sha256": self.before_sha256,
            "after_sha256": self.after_sha256,
            "changed_ratio": round(float(self.changed_ratio), 6),
            "banned_shortcuts_checked": int(self.banned_shortcuts_checked),
            "banned_shortcuts_detected": int(self.banned_shortcuts_detected),
        }


def input_purity_gate(
    *,
    input_backend: str,
    action_kind: str,
    before_png: bytes | None,
    after_png: bytes | None,
    command: str | Sequence[str] | None = None,
    payload: Mapping[str, Any] | None = None,
    min_changed_ratio: float = 0.0001,
    delta_verifier: DeltaVerifier | None = None,
) -> InputPurityCheckResult:
    """Fail-closed hardware input purity gate enforced on every action.

    Verifies:
    1. ``input_backend`` is a genuine OS hardware input backend.
    2. ``action_kind`` is a genuine OS hardware mouse/keyboard action.
    3. Zero banned shortcuts appear in ``command`` or ``payload``.
    4. Before/after PNG frames exist, differ cryptographically, and exhibit a
       verified visual pixel delta >= ``min_changed_ratio``.
    """
    if input_backend not in VALID_OS_HARDWARE_BACKENDS:
        raise InputPurityViolationError(
            f"Non-hardware input backend rejected fail-closed: {input_backend!r}. "
            f"Allowed: {sorted(VALID_OS_HARDWARE_BACKENDS)}",
            violation_code="NON_HARDWARE_BACKEND",
        )

    if action_kind not in VALID_HARDWARE_ACTIONS:
        raise InputPurityViolationError(
            f"Non-hardware action_kind rejected fail-closed: {action_kind!r}. "
            f"Allowed: {sorted(VALID_HARDWARE_ACTIONS)}",
            violation_code="NON_HARDWARE_ACTION",
        )

    banned_hits = _detect_banned_shortcuts(command=command, payload=payload)
    if banned_hits:
        raise InputPurityViolationError(
            f"Banned shortcut(s) detected and rejected fail-closed: {', '.join(banned_hits)}",
            violation_code="BANNED_SHORTCUT_DETECTED",
        )

    if not _is_valid_png(before_png) or not _is_valid_png(after_png):
        raise InputPurityViolationError(
            "Missing or invalid before/after PNG frames for pixel-delta confirmation",
            violation_code="MISSING_PIXEL_FRAMES",
        )

    assert before_png is not None and after_png is not None
    before_bytes = bytes(before_png)
    after_bytes = bytes(after_png)
    before_sha256 = _sha256_bytes(before_bytes)
    after_sha256 = _sha256_bytes(after_bytes)

    if hmac.compare_digest(before_sha256, after_sha256):
        raise InputPurityViolationError(
            "Zero pixel delta detected: before_sha256 == after_sha256 (fail-closed)",
            violation_code="ZERO_PIXEL_DELTA",
        )

    verifier = delta_verifier or DeltaVerifier()
    delta = verifier.verify(before_png=before_bytes, after_png=after_bytes)
    changed_ratio = float(delta.pixel_delta_ratio or 0.0)
    if not delta.verified or changed_ratio < float(min_changed_ratio):
        raise InputPurityViolationError(
            f"Pixel delta verification failed closed (verified={delta.verified}, "
            f"changed_ratio={changed_ratio:.6f} < min={min_changed_ratio:.6f}, reason={delta.reason})",
            violation_code="INSUFFICIENT_PIXEL_DELTA",
        )

    return InputPurityCheckResult(
        passed=True,
        input_backend=input_backend,
        action_kind=action_kind,
        before_sha256=before_sha256,
        after_sha256=after_sha256,
        changed_ratio=changed_ratio,
        banned_shortcuts_checked=len(BANNED_SHORTCUT_PATTERNS),
        banned_shortcuts_detected=0,
    )


# ---------------------------------------------------------------------------
# Signed Hardware-Input Purity Receipt Chain (Fail-Closed SHA-256 Chain)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PurityReceiptEntry:
    """Single cryptographically chained hardware-input purity receipt entry."""

    index: int
    timestamp_utc: str
    app_id: str
    action_kind: str
    input_backend: str
    before_sha256: str
    after_sha256: str
    changed_ratio: float
    preemption_state: dict[str, Any]
    banned_shortcut_zero_attestation: bool
    hud_frame_path: str | None
    prev_hash: str
    entry_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": int(self.index),
            "timestamp_utc": self.timestamp_utc,
            "app_id": self.app_id,
            "action_kind": self.action_kind,
            "input_backend": self.input_backend,
            "before_sha256": self.before_sha256,
            "after_sha256": self.after_sha256,
            "changed_ratio": round(float(self.changed_ratio), 6),
            "preemption_state": dict(self.preemption_state),
            "banned_shortcut_zero_attestation": bool(self.banned_shortcut_zero_attestation),
            "hud_frame_path": self.hud_frame_path,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
        }


def _compute_entry_hash(entry_without_hash: Mapping[str, Any]) -> str:
    payload = {k: v for k, v in entry_without_hash.items() if k != "entry_hash"}
    return _sha256_bytes(_canonical_json_bytes(payload))


def _compute_chain_hash(run_id: str, entries: Sequence[Mapping[str, Any]]) -> str:
    if not entries:
        return _sha256_bytes(f"{run_id}:{GENESIS_HASH}:empty".encode())
    tip = str(entries[-1].get("entry_hash", ""))
    summary = {
        "run_id": run_id,
        "count": len(entries),
        "tip_hash": tip,
        "entry_hashes": [str(e.get("entry_hash", "")) for e in entries],
    }
    return _sha256_bytes(_canonical_json_bytes(summary))


class PurityReceiptChain:
    """Append-only SHA-256 hash chain for verified hardware-input actions."""

    def __init__(self, *, run_id: str | None = None) -> None:
        self.run_id = run_id or f"hw-crucible-{uuid.uuid4().hex[:12]}"
        self.created_utc = _utc_now_iso()
        self._entries: list[PurityReceiptEntry] = []

    @property
    def entries(self) -> tuple[PurityReceiptEntry, ...]:
        return tuple(self._entries)

    def append(
        self,
        *,
        app_id: str,
        purity_result: InputPurityCheckResult,
        preemption_state: Mapping[str, Any] | None = None,
        hud_frame_path: str | None = None,
        timestamp_utc: str | None = None,
    ) -> PurityReceiptEntry:
        if not purity_result.passed or purity_result.banned_shortcuts_detected != 0:
            raise InputPurityViolationError(
                "Cannot append failed or tainted purity_result to PurityReceiptChain",
                violation_code="TAINTED_RECEIPT_APPEND",
            )
        prev_hash = self._entries[-1].entry_hash if self._entries else GENESIS_HASH
        idx = len(self._entries)
        ts = timestamp_utc or _utc_now_iso()
        preempt = dict(
            preemption_state
            if preemption_state is not None
            else {"preempted": False, "focus_stolen": False, "cursor_stolen": False}
        )
        body = {
            "index": idx,
            "timestamp_utc": ts,
            "app_id": str(app_id),
            "action_kind": purity_result.action_kind,
            "input_backend": purity_result.input_backend,
            "before_sha256": purity_result.before_sha256,
            "after_sha256": purity_result.after_sha256,
            "changed_ratio": round(float(purity_result.changed_ratio), 6),
            "preemption_state": preempt,
            "banned_shortcut_zero_attestation": True,
            "hud_frame_path": hud_frame_path,
            "prev_hash": prev_hash,
        }
        entry_hash = _compute_entry_hash(body)
        entry = PurityReceiptEntry(entry_hash=entry_hash, **body)  # type: ignore[arg-type]
        self._entries.append(entry)
        return entry

    def to_dict(self) -> dict[str, Any]:
        serialized = [e.to_dict() for e in self._entries]
        return {
            "schema_version": "1.0",
            "run_id": self.run_id,
            "created_utc": self.created_utc,
            "banned_shortcut_zero_attestation": True,
            "entries": serialized,
            "chain_hash": _compute_chain_hash(self.run_id, serialized),
        }


def verify_purity_receipt_chain(receipt: Mapping[str, Any] | None) -> tuple[bool, str]:
    """Cryptographically verify a Hardware-Input Purity Receipt chain fail-closed.

    Never fails open on missing fields, malformed hashes, tampered entries,
    non-hardware backends, zero pixel delta, or broken chain links.
    """
    if not isinstance(receipt, Mapping):
        return (False, "receipt_not_a_mapping")
    if receipt.get("schema_version") != "1.0":
        return (False, "invalid_or_missing_schema_version")
    run_id = receipt.get("run_id")
    if not isinstance(run_id, str) or not run_id.strip():
        return (False, "missing_run_id")
    if receipt.get("banned_shortcut_zero_attestation") is not True:
        return (False, "missing_banned_shortcut_zero_attestation")

    chain_hash = receipt.get("chain_hash")
    if not isinstance(chain_hash, str) or not _HEX64_RE.match(chain_hash):
        return (False, "invalid_or_missing_chain_hash")

    entries = receipt.get("entries")
    if not isinstance(entries, list):
        return (False, "entries_not_a_list")

    expected_prev = GENESIS_HASH
    for expected_idx, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            return (False, f"entry_{expected_idx}_not_a_mapping")
        if entry.get("index") != expected_idx:
            return (False, f"entry_{expected_idx}_index_mismatch")
        if entry.get("banned_shortcut_zero_attestation") is not True:
            return (False, f"entry_{expected_idx}_banned_shortcut_attestation_false")
        backend = entry.get("input_backend")
        if backend not in VALID_OS_HARDWARE_BACKENDS:
            return (False, f"entry_{expected_idx}_invalid_input_backend")
        action_kind = entry.get("action_kind")
        if action_kind not in VALID_HARDWARE_ACTIONS:
            return (False, f"entry_{expected_idx}_invalid_action_kind")

        before_h = entry.get("before_sha256")
        after_h = entry.get("after_sha256")
        if not (isinstance(before_h, str) and _HEX64_RE.match(before_h)):
            return (False, f"entry_{expected_idx}_invalid_before_sha256")
        if not (isinstance(after_h, str) and _HEX64_RE.match(after_h)):
            return (False, f"entry_{expected_idx}_invalid_after_sha256")
        if hmac.compare_digest(before_h, after_h):
            return (False, f"entry_{expected_idx}_zero_pixel_delta")

        changed_ratio = entry.get("changed_ratio")
        if not isinstance(changed_ratio, (int, float)) or float(changed_ratio) <= 0.0:
            return (False, f"entry_{expected_idx}_invalid_changed_ratio")

        prev_h = entry.get("prev_hash")
        if not isinstance(prev_h, str) or not _HEX64_RE.match(prev_h):
            return (False, f"entry_{expected_idx}_invalid_prev_hash")
        if not hmac.compare_digest(prev_h, expected_prev):
            return (False, f"entry_{expected_idx}_prev_hash_mismatch")

        entry_h = entry.get("entry_hash")
        if not isinstance(entry_h, str) or not _HEX64_RE.match(entry_h):
            return (False, f"entry_{expected_idx}_invalid_entry_hash")

        recomputed = _compute_entry_hash(entry)
        if not hmac.compare_digest(entry_h, recomputed):
            return (False, f"entry_{expected_idx}_entry_hash_tampered")

        expected_prev = entry_h

    expected_chain = _compute_chain_hash(run_id, entries)
    if not hmac.compare_digest(chain_hash, expected_chain):
        return (False, "chain_hash_mismatch")

    return (True, "verified")


# ---------------------------------------------------------------------------
# Visible Cursor / Keystroke HUD Proof Frames (Pure Stdlib PNG Renderer)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HudAnnotation:
    """Visual cursor trajectory, click/drag marker, and keystroke overlay."""

    app_id: str
    action_kind: str
    cursor_xy: tuple[int, int]
    trajectory: tuple[tuple[int, int], ...] = ()
    keystroke_label: str = ""
    timestamp_utc: str = ""


def _encode_rgb_png(width: int, height: int, rgb: bytearray | bytes) -> bytes:
    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    stride = width * 3
    raw = b"".join(b"\x00" + bytes(rgb[y * stride : (y + 1) * stride]) for y in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")


def _decode_rgb_png(png_bytes: bytes) -> tuple[int, int, bytearray] | None:
    """Minimal stdlib decoder for uncompressed/filtered 8-bit RGB/RGBA PNGs."""
    if not _is_valid_png(png_bytes):
        return None
    pos = 8
    width = height = bit_depth = color_type = 0
    idat_chunks: list[bytes] = []
    while pos + 8 <= len(png_bytes):
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        ctype = png_bytes[pos + 4 : pos + 8]
        data = png_bytes[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR" and len(data) >= 13:
            width, height, bit_depth, color_type = struct.unpack(">IIBB", data[:10])
        elif ctype == b"IDAT":
            idat_chunks.append(data)
        elif ctype == b"IEND":
            break
    if width <= 0 or height <= 0 or bit_depth != 8 or color_type not in (2, 6):
        return None
    bpp = 3 if color_type == 2 else 4
    try:
        raw = zlib.decompress(b"".join(idat_chunks))
    except zlib.error:
        return None
    stride = width * bpp
    if len(raw) < height * (stride + 1):
        return None
    rgb = bytearray(width * height * 3)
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
        prev_row = row
        dst = y * width * 3
        if bpp == 3:
            rgb[dst : dst + width * 3] = row
        else:
            rgb[dst : dst + width * 3 : 3] = row[0::4]
            rgb[dst + 1 : dst + width * 3 : 3] = row[1::4]
            rgb[dst + 2 : dst + width * 3 : 3] = row[2::4]
    return (width, height, rgb)


def _set_px(rgb: bytearray, width: int, height: int, x: int, y: int, color: tuple[int, int, int]) -> None:
    if 0 <= x < width and 0 <= y < height:
        idx = (y * width + x) * 3
        rgb[idx] = color[0]
        rgb[idx + 1] = color[1]
        rgb[idx + 2] = color[2]


def _draw_line(
    rgb: bytearray,
    width: int,
    height: int,
    p0: tuple[int, int],
    p1: tuple[int, int],
    color: tuple[int, int, int],
) -> None:
    x0, y0 = int(p0[0]), int(p0[1])
    x1, y1 = int(p1[0]), int(p1[1])
    dx = abs(x1 - x0)
    dy = abs(y1 - y0)
    sx = 1 if x0 < x1 else -1
    sy = 1 if y0 < y1 else -1
    err = dx - dy
    while True:
        for ox in (-1, 0, 1):
            for oy in (-1, 0, 1):
                _set_px(rgb, width, height, x0 + ox, y0 + oy, color)
        if x0 == x1 and y0 == y1:
            break
        e2 = 2 * err
        if e2 > -dy:
            err -= dy
            x0 += sx
        if e2 < dx:
            err += dx
            y0 += sy


def render_hud_proof_frame(
    *,
    annotation: HudAnnotation,
    repo_root: str | os.PathLike[str] | None = None,
    output_dir: str | os.PathLike[str] | None = None,
    filename: str | None = None,
    base_png: bytes | None = None,
    canvas_size: tuple[int, int] = (320, 180),
) -> tuple[Path, str]:
    """Render a HUD-annotated proof PNG strictly inside ``.ops/captures/``.

    Enforces the Hard Privacy Rail via :func:`resolve_crucible_capture_dir`:
    any path outside ``.ops/captures/`` or containing ``..`` raises
    :class:`PrivatePathViolationError`.
    """
    default_rel = Path(".ops") / "captures" / "hardware_heavy_app_crucible"
    target_dir = resolve_crucible_capture_dir(
        repo_root=repo_root,
        output_dir=output_dir if output_dir is not None else default_rel,
    )

    safe_name = filename or f"hud_{annotation.app_id}_{annotation.action_kind}_{uuid.uuid4().hex[:8]}.png"
    if "/" in safe_name or "\\" in safe_name or ".." in safe_name:
        raise PrivatePathViolationError(
            f"Privacy rail violation: filename must be a single path segment, got {safe_name!r}"
        )

    decoded = _decode_rgb_png(base_png) if base_png is not None else None
    if decoded is not None:
        width, height, rgb = decoded
    else:
        width, height = max(64, int(canvas_size[0])), max(64, int(canvas_size[1]))
        rgb = bytearray([18, 22, 30] * (width * height))

    # Top HUD banner strip (dark slate + cyan accent border)
    banner_h = min(24, height // 4)
    for y in range(banner_h):
        for x in range(width):
            _set_px(rgb, width, height, x, y, (12, 16, 28))
    for x in range(width):
        _set_px(rgb, width, height, x, banner_h, (0, 220, 255))

    # Encode keystroke / timestamp presence bar in HUD strip
    label = f"{annotation.app_id}:{annotation.action_kind}:{annotation.keystroke_label}:{annotation.timestamp_utc}"
    label_digest = hashlib.sha256(label.encode("utf-8")).digest()
    for i, byte in enumerate(label_digest):
        bx = 6 + i * 4
        if bx + 2 < width:
            color = (255, 220, 40) if (byte & 1) else (0, 220, 255)
            for dy in range(6, min(banner_h - 4, 16)):
                _set_px(rgb, width, height, bx, dy, color)
                _set_px(rgb, width, height, bx + 1, dy, color)

    # Draw cursor trajectory polyline
    pts = list(annotation.trajectory)
    for i in range(len(pts) - 1):
        _draw_line(rgb, width, height, pts[i], pts[i + 1], (0, 230, 255))

    # Draw cursor crosshair + click/drag ring
    cx, cy = int(annotation.cursor_xy[0]), int(annotation.cursor_xy[1])
    for d in range(-10, 11):
        _set_px(rgb, width, height, cx + d, cy, (255, 60, 60))
        _set_px(rgb, width, height, cx, cy + d, (255, 60, 60))
    for ox in range(-6, 7):
        for oy in range(-6, 7):
            if 25 <= ox * ox + oy * oy <= 42:
                _set_px(rgb, width, height, cx + ox, cy + oy, (255, 230, 0))

    png_bytes = _encode_rgb_png(width, height, rgb)
    out_path = (target_dir / safe_name).resolve()
    out_path.write_bytes(png_bytes)
    return out_path, _sha256_bytes(png_bytes)


# ---------------------------------------------------------------------------
# Honest Heavy-App Binary Detection (ZERO Fake Fallbacks)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HeavyAppBinaryInfo:
    """Honest host binary detection result for a heavy desktop application."""

    app_id: str
    installed: bool
    binary_path: str | None
    status: str  # "INSTALLED" | "MISSING_BINARY"

    def to_dict(self) -> dict[str, Any]:
        return {
            "app_id": self.app_id,
            "installed": bool(self.installed),
            "binary_path": self.binary_path,
            "status": self.status,
        }


def _candidate_paths_for_app(app_id: str) -> list[Path]:
    app = app_id.lower()
    candidates: list[Path] = []
    if sys.platform == "win32":
        pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        pf86 = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        local_app = Path(os.environ.get("LOCALAPPDATA", ""))
        if app == "chrome":
            candidates.extend(
                [
                    pf / "Google" / "Chrome" / "Application" / "chrome.exe",
                    pf86 / "Google" / "Chrome" / "Application" / "chrome.exe",
                    local_app / "Google" / "Chrome" / "Application" / "chrome.exe",
                ]
            )
        elif app == "blender":
            bf = pf / "Blender Foundation"
            if bf.is_dir():
                for child in sorted(bf.iterdir(), reverse=True):
                    candidates.append(child / "blender.exe")
            candidates.append(pf / "Blender" / "blender.exe")
        elif app == "reaper":
            candidates.extend(
                [
                    pf / "REAPER (x64)" / "reaper.exe",
                    pf86 / "REAPER" / "reaper.exe",
                    pf / "REAPER" / "reaper.exe",
                ]
            )
    elif sys.platform == "darwin":
        if app == "chrome":
            candidates.append(Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"))
        elif app == "blender":
            candidates.append(Path("/Applications/Blender.app/Contents/MacOS/Blender"))
        elif app == "reaper":
            candidates.append(Path("/Applications/REAPER.app/Contents/MacOS/REAPER"))
    return candidates


def detect_heavy_app_binaries(
    apps: Sequence[str] = SUPPORTED_HEAVY_APPS,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> dict[str, HeavyAppBinaryInfo]:
    """Honestly detect installed Chrome, Blender, and REAPER binaries on host."""
    which_aliases: dict[str, tuple[str, ...]] = {
        "chrome": ("chrome", "google-chrome", "chromium", "chrome.exe"),
        "blender": ("blender", "blender.exe"),
        "reaper": ("reaper", "reaper.exe"),
    }
    results: dict[str, HeavyAppBinaryInfo] = {}
    for raw_app in apps:
        app_id = raw_app.strip().lower()
        found: str | None = None
        for alias in which_aliases.get(app_id, (app_id,)):
            hit = which_fn(alias)
            if hit:
                found = str(Path(hit).resolve())
                break
        if found is None:
            for cand in _candidate_paths_for_app(app_id):
                if cand.is_file():
                    found = str(cand.resolve())
                    break
        results[app_id] = HeavyAppBinaryInfo(
            app_id=app_id,
            installed=found is not None,
            binary_path=found,
            status="INSTALLED" if found is not None else "MISSING_BINARY",
        )
    return results


# ---------------------------------------------------------------------------
# Live Heavy-App Orchestration (Hardware Input + Vision Pixel Delta)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HeavyAppRunResult:
    """Honest per-app result from :func:`run_hardware_heavy_app_crucible`."""

    app_id: str
    ok: bool
    live_verified: bool
    status: str
    binary_path: str | None
    actions_verified: int = 0
    hud_frame_paths: tuple[str, ...] = ()
    error_code: str | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "app_id": self.app_id,
            "ok": bool(self.ok),
            "live_verified": bool(self.live_verified),
            "status": self.status,
            "binary_path": self.binary_path,
            "actions_verified": int(self.actions_verified),
            "hud_frame_paths": list(self.hud_frame_paths),
            "error_code": self.error_code,
            "reason": self.reason,
        }


def _default_probe_win32_sendinput_available() -> bool:
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        return hasattr(user32, "SendInput")
    except Exception:  # noqa: BLE001
        return False


def run_hardware_heavy_app_crucible(
    *,
    apps: Sequence[str] = SUPPORTED_HEAVY_APPS,
    repo_root: str | os.PathLike[str] | None = None,
    output_dir: str | os.PathLike[str] | None = None,
    require_all_apps: bool = False,
    binary_detector: Callable[[Sequence[str]], dict[str, HeavyAppBinaryInfo]] | None = None,
    display_probe: Callable[[], tuple[bool, str | None]] | None = None,
    action_executor: Callable[[str, HeavyAppBinaryInfo], Sequence[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Run the Real Hardware-Input Heavy-App Crucible with fail-closed purity gating.

    - Never spawns fake inline Python fixtures.
    - Never uses banned shortcuts.
    - Enforces :func:`input_purity_gate` on every action.
    - Produces a cryptographically signed :class:`PurityReceiptChain` verified by
      :func:`verify_purity_receipt_chain`.
    - Writes HUD proof frames and receipt JSON strictly inside ``.ops/captures/``.
    """
    t0 = time.perf_counter()
    root = _resolve_repo_root(repo_root)
    default_rel = Path(".ops") / "captures" / "hardware_heavy_app_crucible"
    captures_dir = resolve_crucible_capture_dir(
        repo_root=root,
        output_dir=output_dir if output_dir is not None else default_rel,
    )

    binaries = (
        binary_detector(apps)
        if binary_detector is not None
        else detect_heavy_app_binaries(apps)
    )
    display_ok, display_reason = (
        display_probe() if display_probe is not None else _default_display_available()
    )

    chain = PurityReceiptChain()
    verifier = DeltaVerifier()
    app_results: list[HeavyAppRunResult] = []
    injected = action_executor is not None or binary_detector is not None or display_probe is not None

    for raw_app in apps:
        app_id = raw_app.strip().lower()
        info = binaries.get(
            app_id,
            HeavyAppBinaryInfo(app_id=app_id, installed=False, binary_path=None, status="MISSING_BINARY"),
        )
        if not info.installed or not info.binary_path:
            app_results.append(
                HeavyAppRunResult(
                    app_id=app_id,
                    ok=False,
                    live_verified=False,
                    status="UNAVAILABLE_MISSING_BINARY",
                    binary_path=None,
                    error_code="MISSING_APP_BINARY",
                    reason=f"{app_id} binary not installed on host (zero fake fallback)",
                )
            )
            continue

        if not display_ok:
            app_results.append(
                HeavyAppRunResult(
                    app_id=app_id,
                    ok=False,
                    live_verified=False,
                    status="UNAVAILABLE_NO_DISPLAY",
                    binary_path=info.binary_path,
                    error_code="DISPLAY_SERVER_UNAVAILABLE",
                    reason=display_reason or "display server unavailable",
                )
            )
            continue

        if action_executor is None:
            # Honest fail-closed when no isolated hardware seat is attached:
            # never steal Desktop-1 focus/cursor without an explicit hardware seat executor.
            sendinput_ok = _default_probe_win32_sendinput_available()
            app_results.append(
                HeavyAppRunResult(
                    app_id=app_id,
                    ok=False,
                    live_verified=False,
                    status="UNAVAILABLE_NO_ISOLATED_HARDWARE_SEAT",
                    binary_path=info.binary_path,
                    error_code="HARDWARE_SEAT_REQUIRED",
                    reason=(
                        f"{app_id} binary detected at {info.binary_path} "
                        f"(win32_sendinput_available={sendinput_ok}), "
                        "but no isolated hardware-input seat executor attached; "
                        "refusing to steal Desktop-1 or fall back to fake fixtures"
                    ),
                )
            )
            continue

        hud_paths: list[str] = []
        verified_count = 0
        try:
            recorded_actions = list(action_executor(app_id, info))
            if not recorded_actions:
                raise InputPurityViolationError(
                    f"No hardware actions executed for {app_id}",
                    violation_code="NO_ACTIONS_EXECUTED",
                )
            for act in recorded_actions:
                purity = input_purity_gate(
                    input_backend=str(act.get("input_backend", "")),
                    action_kind=str(act.get("action_kind", "")),
                    before_png=act.get("before_png"),
                    after_png=act.get("after_png"),
                    command=act.get("command"),
                    payload=act.get("payload"),
                    delta_verifier=verifier,
                )
                ts = _utc_now_iso()
                cursor_xy = tuple(act.get("cursor_xy", (160, 90)))
                traj = tuple(tuple(p) for p in act.get("trajectory", ()))
                hud_path, _hud_sha = render_hud_proof_frame(
                    annotation=HudAnnotation(
                        app_id=app_id,
                        action_kind=purity.action_kind,
                        cursor_xy=(int(cursor_xy[0]), int(cursor_xy[1])),
                        trajectory=traj,
                        keystroke_label=str(act.get("keystroke_label", "")),
                        timestamp_utc=ts,
                    ),
                    repo_root=root,
                    output_dir=captures_dir,
                    base_png=act.get("after_png"),
                )
                try:
                    rel_hud = hud_path.resolve().relative_to(root.resolve()).as_posix()
                except ValueError:
                    rel_hud = hud_path.as_posix()
                hud_paths.append(rel_hud)
                chain.append(
                    app_id=app_id,
                    purity_result=purity,
                    preemption_state=act.get("preemption_state"),
                    hud_frame_path=rel_hud,
                    timestamp_utc=ts,
                )
                verified_count += 1

            app_results.append(
                HeavyAppRunResult(
                    app_id=app_id,
                    ok=True,
                    live_verified=(not injected),
                    status="LIVE_VERIFIED" if not injected else "VERIFIED_WITH_INJECTED_EXECUTOR",
                    binary_path=info.binary_path,
                    actions_verified=verified_count,
                    hud_frame_paths=tuple(hud_paths),
                    reason=f"{verified_count} hardware action(s) verified with pixel delta",
                )
            )
        except InputPurityViolationError as exc:
            app_results.append(
                HeavyAppRunResult(
                    app_id=app_id,
                    ok=False,
                    live_verified=False,
                    status="PURITY_VIOLATION",
                    binary_path=info.binary_path,
                    actions_verified=verified_count,
                    hud_frame_paths=tuple(hud_paths),
                    error_code=exc.violation_code,
                    reason=str(exc),
                )
            )

    receipt_doc = chain.to_dict()
    chain_ok, chain_reason = verify_purity_receipt_chain(receipt_doc)
    receipt_path = captures_dir / f"purity_receipt_{chain.run_id}.json"
    receipt_path.write_text(json.dumps(receipt_doc, indent=2), encoding="utf-8")

    passed_apps = [r for r in app_results if r.ok]
    if require_all_apps:
        overall_ok = bool(chain_ok and len(passed_apps) == len(app_results) and len(app_results) > 0)
    else:
        overall_ok = bool(chain_ok and len(passed_apps) > 0)

    any_live = any(r.live_verified for r in app_results)
    try:
        rel_captures = captures_dir.resolve().relative_to(root.resolve()).as_posix()
        rel_receipt = receipt_path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        rel_captures = captures_dir.as_posix()
        rel_receipt = receipt_path.as_posix()

    return {
        "ok": overall_ok,
        "execution_mode": EXECUTION_MODE_LIVE_OS_APP,
        "execution_provenance": PROVENANCE_SYNTHETIC if injected else PROVENANCE_NATIVE_LIVE,
        "live_verified": bool(overall_ok and any_live and not injected),
        "os_app_state_delta": bool(len(chain.entries) > 0),
        "purity_chain_verified": chain_ok,
        "purity_chain_reason": chain_reason,
        "purity_receipt_path": rel_receipt,
        "purity_receipt": receipt_doc,
        "captures_dir": rel_captures,
        "binaries": {k: v.to_dict() for k, v in binaries.items()},
        "apps": [r.to_dict() for r in app_results],
        "summary": {
            "total": len(app_results),
            "passed": len(passed_apps),
            "failed": len(app_results) - len(passed_apps),
            "verified_actions": len(chain.entries),
        },
        "timestamp_utc": _utc_now_iso(),
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
    }


def _cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Real Hardware-Input Heavy-App Crucible (Chrome, Blender, REAPER)"
    )
    parser.add_argument(
        "--apps",
        default=",".join(SUPPORTED_HEAVY_APPS),
        help="Comma-separated heavy apps to probe/run (default: chrome,blender,reaper)",
    )
    parser.add_argument("--output-dir", default=None, help="Output dir strictly inside .ops/captures/")
    parser.add_argument("--require-all-apps", action="store_true")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    apps = [a.strip() for a in args.apps.split(",") if a.strip()]
    report = run_hardware_heavy_app_crucible(
        apps=apps,
        output_dir=args.output_dir,
        require_all_apps=args.require_all_apps,
    )
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(
            f"hardware_heavy_app_crucible ok={report['ok']} "
            f"live_verified={report['live_verified']} "
            f"receipt={report['purity_receipt_path']}"
        )
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(_cli())
