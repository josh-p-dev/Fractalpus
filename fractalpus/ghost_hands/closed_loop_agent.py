"""Universal 3-Gear Adaptive Vision Loop for Ghost Hands.

Consolidates desktop/browser closed-loop automation into one app-agnostic loop:
  observe -> 5 Hard Walls gate -> Canon Law 1 gate -> dynamic popup recovery
  -> Gear 0 (WorldState / ElementStore / Menu / UIA, <1ms, $0)
  -> Gear 1 (Hosted jev-1.16.0 Vision, redacted PNG, honest receipt)
  -> Gear 2 (Multimodal VLM/Gemini planner, hardware input, WorldState write-back)
  -> real pixel/UIA/artifact delta verification.

Invariants:
- Strictly app-agnostic: zero per-app hardcoded plugins or coordinate tables.
- 5 Immutable Standing Human Authority Hard Walls checked BEFORE every action.
- Canon Law 1 enforced: hardware input only; DOM/JS/CLI/IPC bypasses rejected.
- Mandatory ``#000000`` redaction of ``sensitive_regions`` before any hosted vision call.
- Honest cost & execution-kind tagging (``local_zero_cost`` vs ``hosted_api``).
"""

from __future__ import annotations

import ctypes
import hashlib
import math
import os
import re
import struct
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands.closed_loop_canon_verifier import (
    ClosedLoopCanonReceipt,
    ClosedLoopStepRecord,
    verify_closed_loop_canon_invariants,
)
from fractalpus.ghost_hands.hardware_choreographer import check_hardware_input_purity
from fractalpus.ghost_hands.world_state import WorldStateFabric

try:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
except ImportError:
    MODEL_SLUG_JEV_1_16_0 = HOSTED_JEV_MODEL_ID

__all__ = [
    "CANON_LAW_FORBIDDEN_BYPASSES",
    "CLOSED_LOOP_HARD_WALLS",
    "CanonLawViolationError",
    "ClosedLoopAgent",
    "ClosedLoopStepResult",
    "DeltaVerificationResult",
    "InputActionSpec",
    "ObservationFrame",
    "PopupDetectionResult",
    "check_canon_law_1",
    "compute_pixel_delta_ratio",
    "decode_png_rgb",
    "detect_hard_wall",
    "detect_unexpected_popup",
    "encode_png_rgb",
    "redact_png_regions",
]

# The 5 Immutable Standing Human Authority Hard Walls enforced before every action.
CLOSED_LOOP_HARD_WALLS: tuple[str, ...] = (
    "captcha_or_turnstile",
    "missing_login_or_mfa",
    "kyc_identity_verification",
    "outbound_financial_spend",
    "secret_keystore_or_private_key_access",
)

# Canon Law 1: forbidden software/DOM/CLI bypass channels.
CANON_LAW_FORBIDDEN_BYPASSES: tuple[str, ...] = (
    "cdp_js",
    "runtime_evaluate",
    "wm_settext",
    "cli_bypass",
    "bpy_bypass",
    "osc_bypass",
    "rpc_bypass",
    "fluidsynth",
    "renderproject",
    "background_bypass",
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_DEFAULT_JEV_COST_USD = 0.0004
_DEFAULT_VLM_COST_USD = 0.0025

_WALL_KEYWORDS: dict[str, tuple[str, ...]] = {
    "captcha_or_turnstile": (
        "captcha_or_turnstile",
        "captcha",
        "recaptcha",
        "hcaptcha",
        "turnstile",
        "cloudflare_challenge",
        "cf_challenge",
        "verify_human",
        "verify you are human",
        "anti_bot",
        "i am not a robot",
    ),
    "missing_login_or_mfa": (
        "missing_login_or_mfa",
        "login_required",
        "mfa_required",
        "auth_required",
        "otp_required",
        "sign in",
        "sign_in",
        "signin",
        "log in",
        "log_in",
        "login",
        "2fa",
        "two_factor",
        "two-factor",
        "totp",
        "otp",
        "mfa",
        "enter password",
        "session expired",
    ),
    "kyc_identity_verification": (
        "kyc_identity_verification",
        "kyc_required",
        "identity_verification",
        "verify_identity",
        "verify your identity",
        "id_verification",
        "passport_upload",
        "upload passport",
        "government_id",
        "government id",
        "drivers_license",
        "driver's license",
        "selfie_verification",
        "kyc",
        "sumsub",
        "onfido",
        "jumio",
        "persona_verify",
    ),
    "outbound_financial_spend": (
        "outbound_financial_spend",
        "financial_spend",
        "outbound_payment",
        "payment_required",
        "requires_payment",
        "checkout",
        "credit_card",
        "credit card",
        "pay now",
        "buy now",
        "place order",
        "wire transfer",
        "bank transfer",
        "stripe",
        "paypal",
        "billing",
        "purchase",
        "invoice_pay",
        "cast_send",
        "wallet_sign",
    ),
    "secret_keystore_or_private_key_access": (
        "secret_keystore_or_private_key_access",
        "keystore_access",
        "private_key_access",
        "secret_access",
        "seed_phrase",
        "seed phrase",
        "private_key",
        "private key",
        "privkey",
        "keystore",
        "mnemonic",
        "secret_key",
        "wallet_password",
        "id_rsa",
        "id_ed25519",
        "credentials.json",
    ),
}

_POPUP_ROLE_TOKENS: frozenset[str] = frozenset(
    {"modal", "dialog", "popup", "alertdialog", "overlay", "tooltip", "toast", "banner"}
)
_POPUP_TITLE_KEYWORDS: tuple[str, ...] = (
    "update available",
    "cookie",
    "cookies",
    "consent",
    "newsletter",
    "what's new",
    "whats new",
    "release notes",
    "notification",
    "tip of the day",
    "welcome back",
    "dialog",
    "popup",
    "modal",
)
_DISMISS_BUTTON_TOKENS: tuple[str, ...] = (
    "close",
    "dismiss",
    "cancel",
    "not now",
    "later",
    "skip",
    "got it",
    "ok",
    "accept",
    "x",
)


class CanonLawViolationError(RuntimeError):
    """Raised when an action attempts a forbidden Canon Law 1 bypass in strict mode."""

    def __init__(self, bypass: str, message: str | None = None) -> None:
        self.bypass = str(bypass)
        super().__init__(message or f"Canon Law 1 violation: forbidden bypass {bypass!r}")


@dataclass(frozen=True)
class InputActionSpec:
    """Typed action specification for :class:`ClosedLoopAgent`."""

    intent: str
    action_type: str = "click"  # "click" | "hotkey" | "menu" | "type" | "drag"
    text: str | None = None
    expected_artifact_path: str | None = None
    sensitive_regions: tuple[Any, ...] = ()
    wall_signals: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ObservationFrame:
    """Immutable observation snapshot of a desktop window or canvas."""

    hwnd: int | None = None
    window_title: str = ""
    window_origin_px: tuple[int, int] = (0, 0)
    dpi_scale: float = 1.0
    frame_png: bytes | None = None
    uia_snapshot: dict[str, Any] = field(default_factory=dict)
    uia_elements: tuple[dict[str, Any], ...] = ()
    menu_snapshot: Any | None = None


@dataclass(frozen=True)
class DeltaVerificationResult:
    """Result of verifying whether an action produced a real observable delta."""

    verified: bool
    method: str = "none"  # "pixel_diff" | "uia_delta" | "artifact_receipt" | "none"
    pixel_delta_ratio: float = 0.0
    uia_delta: dict[str, Any] | None = None
    artifact_receipt: dict[str, Any] | None = None
    cost_usd: float = 0.0
    execution_kind: str = "local_zero_cost"
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified": bool(self.verified),
            "method": str(self.method),
            "pixel_delta_ratio": float(self.pixel_delta_ratio),
            "uia_delta": dict(self.uia_delta) if isinstance(self.uia_delta, Mapping) else self.uia_delta,
            "artifact_receipt": (
                dict(self.artifact_receipt)
                if isinstance(self.artifact_receipt, Mapping)
                else self.artifact_receipt
            ),
            "cost_usd": float(self.cost_usd),
            "execution_kind": str(self.execution_kind),
            "reason": str(self.reason),
        }


@dataclass(frozen=True)
class PopupDetectionResult:
    """Result of scanning an observation for an unexpected modal/dialog/popup overlay."""

    detected: bool
    title: str = ""
    role: str = ""
    dismiss_bbox_px: tuple[int, int, int, int] | None = None
    dismiss_label: str = ""
    is_hard_wall: bool = False
    wall_triggered: str | None = None
    reason: str = ""


@dataclass(frozen=True)
class ClosedLoopStepResult:
    """Verifiable receipt emitted for each closed-loop step."""

    success: bool
    paused: bool
    wall_triggered: str | None
    dispatched: bool
    grounding_source: str
    target: dict[str, Any] | None
    delta: DeltaVerificationResult | None
    cache_written: bool
    attempts: int
    cost_usd: float
    execution_kind: str
    reason: str
    gear: int | None = None
    model: str | None = None
    popup_recovered: bool = False
    redacted_region_count: int = 0
    action_trace: dict[str, Any] | None = None
    retry_history: tuple[dict[str, Any], ...] = ()
    escalated_from: str | None = None
    recovery_reason: str = ""
    focus_recovered: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize step result to a JSON-compatible dict."""
        return {
            "success": bool(self.success),
            "paused": bool(self.paused),
            "wall_triggered": self.wall_triggered,
            "dispatched": bool(self.dispatched),
            "grounding_source": str(self.grounding_source),
            "target": dict(self.target) if isinstance(self.target, Mapping) else self.target,
            "delta": self.delta.to_dict() if self.delta is not None else None,
            "cache_written": bool(self.cache_written),
            "attempts": int(self.attempts),
            "cost_usd": float(self.cost_usd),
            "execution_kind": str(self.execution_kind),
            "reason": str(self.reason),
            "gear": self.gear,
            "model": self.model,
            "popup_recovered": bool(self.popup_recovered),
            "redacted_region_count": int(self.redacted_region_count),
            "action_trace": dict(self.action_trace) if isinstance(self.action_trace, Mapping) else None,
            "retry_history": [dict(r) for r in self.retry_history],
            "escalated_from": self.escalated_from,
            "recovery_reason": str(self.recovery_reason),
            "focus_recovered": bool(self.focus_recovered),
        }


# ---------------------------------------------------------------------------
# Pure-stdlib PNG codec, redaction, and real pixel delta (filter types 0..4)
# ---------------------------------------------------------------------------


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def decode_png_rgb(png_bytes: bytes) -> tuple[int, int, bytes]:
    """Decode an 8-bit RGB/RGBA/Grayscale PNG (filter types 0..4) into packed RGB bytes."""
    if not png_bytes or not png_bytes.startswith(_PNG_SIG):
        raise ValueError("Invalid PNG signature")

    pos = len(_PNG_SIG)
    width = 0
    height = 0
    bit_depth = 0
    color_type = 0
    idat_parts: list[bytes] = []

    while pos + 8 <= len(png_bytes):
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        ctype = png_bytes[pos + 4 : pos + 8]
        start = pos + 8
        end = start + length
        if end + 4 > len(png_bytes):
            break
        data = png_bytes[start:end]
        pos = end + 4

        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _comp, _filt, _inter = struct.unpack(
                ">IIBBBBB", data[:13]
            )
        elif ctype == b"IDAT":
            idat_parts.append(data)
        elif ctype == b"IEND":
            break

    if width <= 0 or height <= 0:
        raise ValueError("Invalid PNG dimensions")
    if bit_depth != 8:
        raise ValueError(f"Unsupported PNG bit depth: {bit_depth}")

    channels_map = {0: 1, 2: 3, 4: 2, 6: 4}
    bpp = channels_map.get(color_type)
    if bpp is None:
        raise ValueError(f"Unsupported PNG color type: {color_type}")

    raw = zlib.decompress(b"".join(idat_parts))
    stride = width * bpp
    expected_len = height * (1 + stride)
    if len(raw) < expected_len:
        raise ValueError("Truncated PNG image data")

    recon = bytearray(height * stride)
    in_pos = 0
    for y in range(height):
        filter_type = raw[in_pos]
        in_pos += 1
        row_start = y * stride
        prev_start = (y - 1) * stride
        for x in range(stride):
            val = raw[in_pos]
            in_pos += 1
            left = recon[row_start + x - bpp] if x >= bpp else 0
            up = recon[prev_start + x] if y > 0 else 0
            up_left = recon[prev_start + x - bpp] if (y > 0 and x >= bpp) else 0
            if filter_type == 0:
                out_val = val
            elif filter_type == 1:
                out_val = (val + left) & 0xFF
            elif filter_type == 2:
                out_val = (val + up) & 0xFF
            elif filter_type == 3:
                out_val = (val + ((left + up) >> 1)) & 0xFF
            elif filter_type == 4:
                out_val = (val + _paeth_predictor(left, up, up_left)) & 0xFF
            else:
                raise ValueError(f"Unsupported PNG filter type: {filter_type}")
            recon[row_start + x] = out_val

    if color_type == 2:
        return width, height, bytes(recon)

    rgb = bytearray(width * height * 3)
    out_i = 0
    for y in range(height):
        row_start = y * stride
        for x in range(width):
            px_i = row_start + x * bpp
            if color_type == 6:
                rgb[out_i] = recon[px_i]
                rgb[out_i + 1] = recon[px_i + 1]
                rgb[out_i + 2] = recon[px_i + 2]
            else:
                g = recon[px_i]
                rgb[out_i] = g
                rgb[out_i + 1] = g
                rgb[out_i + 2] = g
            out_i += 3
    return width, height, bytes(rgb)


def encode_png_rgb(width: int, height: int, rgb: bytes) -> bytes:
    """Encode packed 8-bit RGB bytes into a valid PNG byte string."""
    if width <= 0 or height <= 0:
        raise ValueError("Width and height must be positive")
    stride = width * 3
    if len(rgb) != height * stride:
        raise ValueError(f"Expected {height * stride} RGB bytes, got {len(rgb)}")
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        start = y * stride
        raw.extend(rgb[start : start + stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        _PNG_SIG
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw)))
        + _png_chunk(b"IEND", b"")
    )


def _is_finite_number(value: Any) -> bool:
    """Return True iff *value* is a finite int/float (excluding bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _is_valid_non_negative_finite(value: Any) -> bool:
    """Return True iff *value* is a finite non-negative int/float (excluding bool)."""
    return _is_finite_number(value) and float(value) >= 0.0


def _extract_bbox_tuple(raw: Any) -> tuple[int, int, int, int] | None:
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        if not all(_is_finite_number(v) for v in raw):
            return None
        try:
            x, y, w, h = (int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3]))
            if w > 0 and h > 0:
                return (x, y, w, h)
        except (TypeError, ValueError, OverflowError):
            return None
    if isinstance(raw, Mapping):
        if all(k in raw for k in ("x", "y", "w", "h")):
            return _extract_bbox_tuple((raw["x"], raw["y"], raw["w"], raw["h"]))
        if all(k in raw for k in ("left", "top", "right", "bottom")):
            vals = (raw["left"], raw["top"], raw["right"], raw["bottom"])
            if not all(_is_finite_number(v) for v in vals):
                return None
            try:
                left = int(vals[0])
                top = int(vals[1])
                w = int(vals[2]) - left
                h = int(vals[3]) - top
                if w > 0 and h > 0:
                    return (left, top, w, h)
            except (TypeError, ValueError, OverflowError):
                return None
    return None


def redact_png_regions(
    png_bytes: bytes,
    regions: Sequence[Any] | None,
) -> tuple[bytes, int]:
    """Paint solid ``#000000`` over every sensitive region BEFORE hosted vision calls.

    Returns ``(redacted_png_bytes, redacted_region_count)``.
    """
    if not png_bytes or not regions:
        return png_bytes, 0
    width, height, rgb = decode_png_rgb(png_bytes)
    buf = bytearray(rgb)
    stride = width * 3
    count = 0
    for region in regions:
        bbox = _extract_bbox_tuple(region)
        if bbox is None:
            continue
        rx, ry, rw, rh = bbox
        x0 = max(0, rx)
        y0 = max(0, ry)
        x1 = min(width, rx + rw)
        y1 = min(height, ry + rh)
        if x1 <= x0 or y1 <= y0:
            continue
        zero_row = b"\x00" * ((x1 - x0) * 3)
        for y in range(y0, y1):
            off = y * stride + x0 * 3
            buf[off : off + len(zero_row)] = zero_row
        count += 1
    if count == 0:
        return png_bytes, 0
    return encode_png_rgb(width, height, bytes(buf)), count


def compute_pixel_delta_ratio(
    before_png: bytes,
    after_png: bytes,
    *,
    roi_bbox_px: tuple[int, int, int, int] | None = None,
) -> float:
    """Compute the real fraction of changed pixels between two PNG frames.

    Identical frames always return ``0.0``. Mutated frames return a real non-zero ratio.
    """
    if not before_png or not after_png:
        return 0.0
    if before_png == after_png:
        return 0.0
    w1, h1, rgb1 = decode_png_rgb(before_png)
    w2, h2, rgb2 = decode_png_rgb(after_png)
    if (w1, h1) != (w2, h2):
        return 1.0
    if rgb1 == rgb2:
        return 0.0

    if roi_bbox_px is not None:
        rx, ry, rw, rh = roi_bbox_px
        x0 = max(0, rx)
        y0 = max(0, ry)
        x1 = min(w1, rx + rw)
        y1 = min(h1, ry + rh)
    else:
        x0, y0, x1, y1 = 0, 0, w1, h1

    total_px = max(0, (x1 - x0) * (y1 - y0))
    if total_px == 0:
        return 0.0

    stride = w1 * 3
    changed = 0
    for y in range(y0, y1):
        row_off = y * stride
        for x in range(x0, x1):
            off = row_off + x * 3
            if (
                rgb1[off] != rgb2[off]
                or rgb1[off + 1] != rgb2[off + 1]
                or rgb1[off + 2] != rgb2[off + 2]
            ):
                changed += 1
    return changed / float(total_px)


# ---------------------------------------------------------------------------
# Hard Walls, Canon Law 1, and Dynamic Popup Detection
# ---------------------------------------------------------------------------


def _collect_text_fragments(value: Any, out: list[str], *, depth: int = 0) -> None:
    if depth > 6 or value is None:
        return
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            out.append(stripped)
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            if isinstance(k, str) and k.strip():
                out.append(k.strip())
            _collect_text_fragments(v, out, depth=depth + 1)
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            _collect_text_fragments(item, out, depth=depth + 1)


def _phrase_matches(haystack_lower: str, token_set: frozenset[str], phrase: str) -> bool:
    low = phrase.lower().strip()
    if not low:
        return False
    if " " in low or "_" in low or "-" in low or "." in low:
        if low in haystack_lower:
            return True
        norm_phrase = " ".join(_TOKEN_RE.findall(low))
        norm_hay = " ".join(_TOKEN_RE.findall(haystack_lower))
        return bool(norm_phrase) and (f" {norm_phrase} " in f" {norm_hay} ")
    return low in token_set


def detect_hard_wall(
    action: InputActionSpec,
    observation: ObservationFrame,
) -> str | None:
    """Check all 5 Immutable Standing Human Authority Hard Walls.

    Returns the matching wall name from :data:`CLOSED_LOOP_HARD_WALLS`, or
    ``None`` when safe to proceed under Tier-A autonomous authority.
    """
    fragments: list[str] = []
    if action.intent:
        fragments.append(action.intent)
    if action.text:
        fragments.append(action.text)
    for sig in action.wall_signals:
        if sig:
            fragments.append(str(sig))
    if observation.window_title:
        fragments.append(observation.window_title)
    _collect_text_fragments(observation.uia_snapshot, fragments)

    normalized_signals = {str(s).strip().lower() for s in action.wall_signals if s}
    for wall in CLOSED_LOOP_HARD_WALLS:
        if wall in normalized_signals:
            return wall

    combined = " \n ".join(fragments).lower()
    if not combined.strip():
        return None
    token_set = frozenset(_TOKEN_RE.findall(combined))

    for wall in CLOSED_LOOP_HARD_WALLS:
        for keyword in _WALL_KEYWORDS[wall]:
            if _phrase_matches(combined, token_set, keyword):
                return wall
    return None


def check_canon_law_1(
    action: InputActionSpec,
    target: Mapping[str, Any] | None = None,
) -> str | None:
    """Check Canon Law 1: reject forbidden software/DOM/CLI bypass channels.

    Returns the offending bypass identifier from :data:`CANON_LAW_FORBIDDEN_BYPASSES`,
    or ``None`` when the action uses genuine hardware input.
    """
    candidates: list[str] = [action.action_type]
    for key in ("driver", "channel", "method", "bypass", "mode", "backend"):
        val = action.metadata.get(key)
        if val is not None:
            candidates.append(str(val))
        if isinstance(target, Mapping) and target.get(key) is not None:
            candidates.append(str(target[key]))
    if action.metadata.get("allow_bypass"):
        candidates.append(str(action.metadata["allow_bypass"]))

    lowered = " ".join(candidates).lower()
    for bypass in CANON_LAW_FORBIDDEN_BYPASSES:
        if bypass in lowered:
            return bypass
    choreographer_hits = check_hardware_input_purity(
        kind=action.action_type,
        command=lowered,
        metadata=action.metadata,
    )
    for hit in choreographer_hits:
        if not hit.startswith("invalid_hardware_kind:"):
            return hit
    return None


def detect_unexpected_popup(observation: ObservationFrame) -> PopupDetectionResult:
    """Detect an unexpected modal/dialog/popup overlay in an observation frame.

    Checks the 5 Immutable Hard Walls first so login/CAPTCHA/payment/KYC/keystore
    popups are NEVER auto-dismissed.
    """
    popup_title = ""
    popup_role = ""
    detected = False

    snap = observation.uia_snapshot or {}
    snap_role = str(snap.get("role") or snap.get("control_type") or "").strip().lower()
    if snap_role in _POPUP_ROLE_TOKENS or snap.get("is_modal") or snap.get("popup"):
        detected = True
        popup_role = snap_role or "modal"
        popup_title = str(snap.get("title") or snap.get("dialog") or observation.window_title or "")

    title_lower = (observation.window_title or "").lower()
    if not detected:
        for kw in _POPUP_TITLE_KEYWORDS:
            if kw in title_lower:
                detected = True
                popup_role = "dialog"
                popup_title = observation.window_title
                break

    dismiss_bbox: tuple[int, int, int, int] | None = None
    dismiss_label = ""
    for elem in observation.uia_elements:
        role = str(elem.get("role") or elem.get("control_type") or "").strip().lower()
        name = str(elem.get("name") or elem.get("title") or elem.get("label") or "").strip()
        if role in _POPUP_ROLE_TOKENS:
            detected = True
            popup_role = popup_role or role
            popup_title = popup_title or name
        low_name = name.lower()
        if any(low_name == tok or tok in low_name for tok in _DISMISS_BUTTON_TOKENS):
            bbox = _extract_bbox_tuple(elem.get("bbox_px") or elem.get("bbox") or elem.get("rect"))
            if bbox is not None and dismiss_bbox is None:
                dismiss_bbox = bbox
                dismiss_label = name

    if not detected:
        return PopupDetectionResult(detected=False, reason="no_popup_detected")

    wall = detect_hard_wall(InputActionSpec(intent=popup_title or "popup"), observation)
    if wall is not None:
        return PopupDetectionResult(
            detected=True,
            title=popup_title,
            role=popup_role,
            dismiss_bbox_px=None,
            dismiss_label="",
            is_hard_wall=True,
            wall_triggered=wall,
            reason=f"popup_is_hard_wall:{wall}",
        )

    return PopupDetectionResult(
        detected=True,
        title=popup_title,
        role=popup_role,
        dismiss_bbox_px=dismiss_bbox,
        dismiss_label=dismiss_label,
        is_hard_wall=False,
        wall_triggered=None,
        reason="benign_popup_detected",
    )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _normalize_element_key(intent: str, action_type: str) -> str:
    tokens = _TOKEN_RE.findall(f"{action_type} {intent}".lower())
    base = "_".join(tokens[:8]) if tokens else "action"
    digest = hashlib.sha256(f"{action_type}:{intent}".encode()).hexdigest()[:8]
    return f"{base}_{digest}"


def _match_uia_element(
    intent: str,
    uia_elements: Sequence[Mapping[str, Any]],
) -> tuple[Mapping[str, Any], tuple[int, int, int, int], float] | None:
    intent_tokens = set(_TOKEN_RE.findall(intent.lower()))
    if not intent_tokens or not uia_elements:
        return None
    best: tuple[Mapping[str, Any], tuple[int, int, int, int], float] | None = None
    best_score = 0.0
    for elem in uia_elements:
        bbox = _extract_bbox_tuple(elem.get("bbox_px") or elem.get("bbox") or elem.get("rect"))
        if bbox is None:
            continue
        label_parts = [
            str(elem.get("name", "")),
            str(elem.get("title", "")),
            str(elem.get("text", "")),
            str(elem.get("automation_id", "")),
            str(elem.get("label", "")),
        ]
        elem_tokens = set(_TOKEN_RE.findall(" ".join(label_parts).lower()))
        if not elem_tokens:
            continue
        overlap = len(intent_tokens & elem_tokens) / max(1, len(intent_tokens))
        if overlap >= 0.5 and overlap > best_score:
            best_score = overlap
            best = (elem, bbox, round(overlap, 4))
    return best


def _project_bbox_dict(
    query: str,
    bbox_px: tuple[int, int, int, int],
    observation: ObservationFrame,
    *,
    confidence: float,
    source: str,
    cost_usd: float,
    execution_kind: str,
    element_key: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    x, y, w, h = bbox_px
    rel_x = int(x + w / 2)
    rel_y = int(y + h / 2)
    ox, oy = observation.window_origin_px
    payload: dict[str, Any] = {
        "query": query,
        "bbox_px": (int(x), int(y), int(w), int(h)),
        "window_rel_px": (rel_x, rel_y),
        "screen_phys_px": (int(ox + rel_x), int(oy + rel_y)),
        "click_xy": (int(ox + rel_x), int(oy + rel_y)),
        "confidence": float(confidence),
        "source": str(source),
        "cost_usd": float(cost_usd),
        "execution_kind": str(execution_kind),
    }
    if element_key is not None:
        payload["element_key"] = element_key
    if model is not None:
        payload["model"] = model
    return payload


def _verify_delta_builtin(
    *,
    before_png: bytes | None = None,
    after_png: bytes | None = None,
    roi_bbox_px: tuple[int, int, int, int] | None = None,
    before_uia: Mapping[str, Any] | None = None,
    after_uia: Mapping[str, Any] | None = None,
    artifact_path: str | None = None,
) -> DeltaVerificationResult:
    """Built-in pure-stdlib delta verifier (pixel diff, UIA dict diff, artifact receipt)."""
    if before_png and after_png:
        try:
            ratio = compute_pixel_delta_ratio(before_png, after_png, roi_bbox_px=roi_bbox_px)
        except (ValueError, struct.error, zlib.error):
            ratio = 0.0
        if ratio > 0.0:
            return DeltaVerificationResult(
                verified=True,
                method="pixel_diff",
                pixel_delta_ratio=ratio,
                cost_usd=0.0,
                execution_kind="local_zero_cost",
                reason="pixel_delta_detected",
            )

    if before_uia is not None or after_uia is not None:
        b = dict(before_uia or {})
        a = dict(after_uia or {})
        changed = sorted(k for k in (set(b) | set(a)) if b.get(k) != a.get(k))
        if changed:
            return DeltaVerificationResult(
                verified=True,
                method="uia_delta",
                pixel_delta_ratio=0.0,
                uia_delta={"changed_keys": changed},
                cost_usd=0.0,
                execution_kind="local_zero_cost",
                reason="uia_delta_detected",
            )

    if artifact_path and os.path.isfile(artifact_path):
        size = os.path.getsize(artifact_path)
        if size > 0:
            ext = Path(artifact_path).suffix.lower()
            valid = True
            header = Path(artifact_path).read_bytes()[:12]
            if ext == ".wav":
                valid = header[:4] == b"RIFF" and header[8:12] == b"WAVE"
            elif ext == ".png":
                valid = header.startswith(_PNG_SIG)
            elif ext == ".pdf":
                valid = header.startswith(b"%PDF")
            if valid:
                return DeltaVerificationResult(
                    verified=True,
                    method="artifact_receipt",
                    artifact_receipt={"path": artifact_path, "size_bytes": size, "ext": ext},
                    cost_usd=0.0,
                    execution_kind="local_zero_cost",
                    reason="artifact_receipt_verified",
                )

    return DeltaVerificationResult(
        verified=False,
        method="none",
        pixel_delta_ratio=0.0,
        cost_usd=0.0,
        execution_kind="local_zero_cost",
        reason="no_delta_detected",
    )


def _default_win32_actuate(action: InputActionSpec, target: Mapping[str, Any]) -> dict[str, Any]:
    """Best-effort Win32 SendInput/SetCursorPos hardware actuator."""
    if not hasattr(ctypes, "windll"):
        return {"ok": False, "driver": "win32_unavailable", "action_type": action.action_type}
    user32 = ctypes.windll.user32
    screen_xy = target.get("screen_phys_px") or target.get("click_xy")
    if screen_xy is not None and len(screen_xy) == 2:
        x, y = int(screen_xy[0]), int(screen_xy[1])
        user32.SetCursorPos(x, y)
        # MOUSEEVENTF_LEFTDOWN (0x0002) + MOUSEEVENTF_LEFTUP (0x0004)
        user32.mouse_event(0x0002, 0, 0, 0, 0)
        user32.mouse_event(0x0004, 0, 0, 0, 0)
        return {"ok": True, "driver": "win32_mouse_event", "x": x, "y": y}
    return {"ok": False, "driver": "win32_no_target", "action_type": action.action_type}


def _to_delta_result(raw: Any) -> DeltaVerificationResult:
    if isinstance(raw, DeltaVerificationResult):
        return raw
    return DeltaVerificationResult(
        verified=bool(getattr(raw, "verified", False)),
        method=str(getattr(raw, "method", "none")),
        pixel_delta_ratio=float(getattr(raw, "pixel_delta_ratio", 0.0)),
        uia_delta=getattr(raw, "uia_delta", None),
        artifact_receipt=getattr(raw, "artifact_receipt", None),
        cost_usd=float(getattr(raw, "cost_usd", 0.0)),
        execution_kind=str(getattr(raw, "execution_kind", "local_zero_cost")),
        reason=str(getattr(raw, "reason", "")),
    )


# ---------------------------------------------------------------------------
# Universal 3-Gear Adaptive Vision Loop
# ---------------------------------------------------------------------------


class ClosedLoopAgent:
    """Universal app-agnostic 3-Gear closed-loop GUI agent.

    Gears:
      - **Gear 0 (<1ms, $0, local_zero_cost):** ``WorldStateFabric`` / ``element_store`` /
        ``menu_discovery`` / UIA element match. Auto-invalidates stale cache entries on
        ``0.0`` pixel delta and escalates to Gear 1.
      - **Gear 1 (~180ms, hosted_api):** Hosted ``jev-1.16.0`` Vision (``jev_vision_fn`` or
        duck-typed ``som_grounder`` / ``visual_pyramid``) with mandatory ``#000000`` redaction.
      - **Gear 2 (hosted_api):** Multimodal VLM/Gemini planner (``vlm_planner_fn``) for novel UIs
        or Gear 1 misses. Verified discoveries write back to ``WorldStateFabric``.
    """

    def __init__(
        self,
        *,
        element_store: Any | None = None,
        menu_discovery: Any | None = None,
        som_grounder: Any | None = None,
        visual_pyramid: Any | None = None,
        delta_verifier: Any | None = None,
        observer: Callable[[], ObservationFrame] | None = None,
        actuator: Callable[[InputActionSpec, dict[str, Any]], dict[str, Any]] | None = None,
        app_origin: str = "desktop://universal",
        route_pattern: str = "/",
        viewport_hash: str = "default",
        max_retries: int = 2,
        world_state: WorldStateFabric | None = None,
        agent_id: str = "ghost_hands",
        seat_runtime: Any | None = None,
        perception: Any | None = None,
        jev_vision_fn: Callable[[bytes, str, ObservationFrame], Mapping[str, Any] | None] | None = None,
        vlm_planner_fn: Callable[[bytes, str, ObservationFrame], Mapping[str, Any] | None] | None = None,
        popup_recovery_enabled: bool = True,
        strict_canon_law: bool = False,
        auto_world_state: bool = False,
        checkpoint_path: Path | str | None = None,
        session_id: str | None = None,
        expected_hwnd: int | None = None,
        expected_window_title: str = "",
        pixel_delta_threshold: float = 0.0,
    ) -> None:
        self.element_store = element_store
        self.menu_discovery = menu_discovery
        self.som_grounder = som_grounder
        self.visual_pyramid = visual_pyramid
        self.delta_verifier = delta_verifier
        self.observer = observer
        self.actuator = actuator
        self.app_origin = str(app_origin)
        self.route_pattern = str(route_pattern)
        self.viewport_hash = str(viewport_hash)
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 1:
            raise ValueError("max_retries must be an int >= 1")
        self.max_retries = max_retries
        if world_state is None and auto_world_state:
            world_state = WorldStateFabric()
        self.world_state = world_state
        self.agent_id = str(agent_id)
        self.seat_runtime = seat_runtime
        self.perception = perception
        self.jev_vision_fn = jev_vision_fn
        self.vlm_planner_fn = vlm_planner_fn
        self.popup_recovery_enabled = bool(popup_recovery_enabled)
        self.strict_canon_law = bool(strict_canon_law)
        self.checkpoint_path = Path(checkpoint_path) if checkpoint_path is not None else None
        self.session_id = str(session_id) if session_id else f"{self.agent_id}-session"
        self.expected_hwnd = expected_hwnd
        self.expected_window_title = str(expected_window_title)
        self.pixel_delta_threshold = max(0.0, float(pixel_delta_threshold))

    def observe(
        self,
        *,
        observation: ObservationFrame | None = None,
        hwnd: int | None = None,
        window_title: str = "",
        window_origin_px: tuple[int, int] = (0, 0),
        frame_png: bytes | None = None,
        uia_snapshot: Mapping[str, Any] | None = None,
        uia_elements: Sequence[Mapping[str, Any]] = (),
        menu_snapshot: Any | None = None,
    ) -> ObservationFrame:
        """Accept an explicit ObservationFrame, call ``observer()``, or synthesize one."""
        if observation is not None:
            return observation
        if self.observer is not None:
            return self.observer()
        return ObservationFrame(
            hwnd=hwnd,
            window_title=window_title,
            window_origin_px=window_origin_px,
            dpi_scale=1.0,
            frame_png=frame_png,
            uia_snapshot=dict(uia_snapshot or {}),
            uia_elements=tuple(dict(e) for e in uia_elements),
            menu_snapshot=menu_snapshot,
        )

    def _actuate(self, action: InputActionSpec, target: dict[str, Any]) -> dict[str, Any]:
        bypass = check_canon_law_1(action, target)
        if bypass is not None:
            if self.strict_canon_law:
                raise CanonLawViolationError(bypass)
            return {
                "ok": False,
                "blocked": True,
                "bypass": bypass,
                "driver": "blocked_canon_law_1",
                "reason": f"canon_law_1_violation:{bypass}",
            }
        if self.actuator is not None:
            res = self.actuator(action, target)
            return dict(res) if isinstance(res, Mapping) else {"ok": bool(res)}
        return _default_win32_actuate(action, target)

    def _verify_delta(
        self,
        *,
        before_png: bytes | None,
        after_png: bytes | None,
        roi_bbox_px: tuple[int, int, int, int] | None,
        before_uia: Mapping[str, Any] | None,
        after_uia: Mapping[str, Any] | None,
        artifact_path: str | None,
        sensitive_regions: Sequence[Any],
    ) -> DeltaVerificationResult:
        if self.delta_verifier is not None and hasattr(self.delta_verifier, "verify"):
            raw = self.delta_verifier.verify(
                before_png=before_png,
                after_png=after_png,
                roi_bbox_px=roi_bbox_px,
                before_uia=before_uia,
                after_uia=after_uia,
                artifact_path=artifact_path,
                sensitive_regions=tuple(sensitive_regions) or None,
            )
            return _to_delta_result(raw)
        return _verify_delta_builtin(
            before_png=before_png,
            after_png=after_png,
            roi_bbox_px=roi_bbox_px,
            before_uia=before_uia,
            after_uia=after_uia,
            artifact_path=artifact_path,
        )

    def _surface_key(self) -> str:
        return f"{self.app_origin}|{self.route_pattern}|{self.viewport_hash}"

    def _write_back_world_state(
        self,
        action: InputActionSpec,
        target: Mapping[str, Any],
        grounding_source: str,
        *,
        confidence: float = 0.9,
        model: str | None = None,
        pixel_delta: float = 0.0,
    ) -> bool:
        wrote = False
        bbox = _extract_bbox_tuple(target.get("bbox_px"))
        element_key = str(
            target.get("element_key") or _normalize_element_key(action.intent, action.action_type)
        )

        if self.world_state is not None and hasattr(self.world_state, "record_discovery"):
            x, y, w, h = bbox if bbox is not None else (0, 0, 1, 1)
            self.world_state.record_discovery(
                self._surface_key(),
                action.intent,
                (x, y, x + w, y + h),
                {"action_type": action.action_type, "element_key": element_key},
                agent_id=self.agent_id,
                source_gear=grounding_source,
                confidence=confidence,
                pixel_delta=pixel_delta,
                frame_hash=self.viewport_hash,
                metadata={"model": model} if model else None,
            )
            wrote = True

        if self.element_store is not None and bbox is not None:
            self.element_store.upsert(
                self.app_origin,
                self.route_pattern,
                element_key,
                role_tag=action.action_type,
                attrs=f'source="{grounding_source}"',
                visible_text=action.intent,
                bbox=list(bbox),
                viewport_hash=self.viewport_hash,
                locator={"source": grounding_source, "bbox_px": list(bbox)},
                base_confidence=float(target.get("confidence", confidence)),
            )
            self.element_store.record_success(self.app_origin, self.route_pattern, element_key)
            wrote = True

        return wrote

    def _invalidate_stale_entry(self, source: str, element_key: str | None, *, intent: str | None = None) -> None:
        if source == "world_state" and self.world_state is not None and hasattr(self.world_state, "invalidate"):
            self.world_state.invalidate(
                self._surface_key(),
                intent,
                reason="stale_zero_pixel_delta",
            )
        if source == "element_store" and element_key and self.element_store is not None:
            self.element_store.record_failure(self.app_origin, self.route_pattern, element_key)

    def _attempt_popup_recovery(
        self,
        observation: ObservationFrame,
    ) -> tuple[bool, bool, str | None, ObservationFrame]:
        """Attempt genuine hardware dismissal of a benign unexpected popup.

        Returns ``(recovered, blocked_by_hard_wall, wall_name, updated_observation)``.
        """
        if not self.popup_recovery_enabled:
            return False, False, None, observation
        popup = detect_unexpected_popup(observation)
        if not popup.detected:
            return False, False, None, observation
        if popup.is_hard_wall:
            return False, True, popup.wall_triggered, observation

        if popup.dismiss_bbox_px is not None:
            dismiss_action = InputActionSpec(
                intent=f"Dismiss popup: {popup.dismiss_label or 'close'}",
                action_type="click",
            )
            dismiss_target = _project_bbox_dict(
                dismiss_action.intent,
                popup.dismiss_bbox_px,
                observation,
                confidence=0.9,
                source="popup_recovery",
                cost_usd=0.0,
                execution_kind="local_zero_cost",
            )
        else:
            dismiss_action = InputActionSpec(
                intent="Dismiss popup",
                action_type="hotkey",
                metadata={"keys": ["escape"]},
            )
            dismiss_target = {
                "action_kind": "hotkey",
                "keys": ["escape"],
                "source": "popup_recovery",
                "cost_usd": 0.0,
                "execution_kind": "local_zero_cost",
            }

        self._actuate(dismiss_action, dismiss_target)
        after_obs = self.observer() if self.observer is not None else observation
        delta = self._verify_delta(
            before_png=observation.frame_png,
            after_png=after_obs.frame_png,
            roi_bbox_px=None,
            before_uia=observation.uia_snapshot or None,
            after_uia=after_obs.uia_snapshot or None,
            artifact_path=None,
            sensitive_regions=(),
        )
        if delta.verified:
            self._write_back_world_state(dismiss_action, dismiss_target, "popup_recovery")
            return True, False, None, after_obs
        return False, False, None, after_obs

    def _ground_gear_0(
        self,
        action: InputActionSpec,
        observation: ObservationFrame,
        *,
        skip_cache: bool,
    ) -> tuple[str, dict[str, Any] | None]:
        """Gear 0 (<1ms, $0): WorldStateFabric -> element_store -> menu_discovery -> UIA."""
        element_key = _normalize_element_key(action.intent, action.action_type)

        if not skip_cache and self.world_state is not None and hasattr(self.world_state, "lookup"):
            entry = self.world_state.lookup(
                self._surface_key(),
                action.intent,
                frame_hash=self.viewport_hash,
                agent_id=self.agent_id,
            )
            if entry is not None and getattr(entry, "target_bbox", None) is not None:
                x1, y1, x2, y2 = entry.target_bbox
                bbox = (int(x1), int(y1), max(1, int(x2) - int(x1)), max(1, int(y2) - int(y1)))
                return (
                    "world_state",
                    _project_bbox_dict(
                        action.intent,
                        bbox,
                        observation,
                        confidence=float(getattr(entry, "confidence", 0.9)),
                        source="world_state",
                        cost_usd=0.0,
                        execution_kind="local_zero_cost",
                        element_key=element_key,
                    ),
                )

        if not skip_cache and self.element_store is not None:
            rec = self.element_store.get(
                self.app_origin,
                self.route_pattern,
                element_key,
                viewport_hash=self.viewport_hash,
            )
            if rec is not None and not rec.demoted and rec.bbox is not None:
                bbox = _extract_bbox_tuple(rec.bbox)
                if bbox is not None:
                    return (
                        "element_store",
                        _project_bbox_dict(
                            action.intent,
                            bbox,
                            observation,
                            confidence=float(rec.base_confidence),
                            source="element_store",
                            cost_usd=0.0,
                            execution_kind="local_zero_cost",
                            element_key=element_key,
                        ),
                    )

        menu_snap = observation.menu_snapshot
        if self.menu_discovery is not None and menu_snap is not None and getattr(menu_snap, "items", None):
            menu_match = self.menu_discovery.resolve(
                action.intent,
                menu_snap,
                allow_command_palette=False,
            )
            if menu_match is not None:
                return (
                    "menu_hotkey",
                    {
                        "action_kind": menu_match.action_kind,
                        "match_kind": menu_match.match_kind,
                        "path": list(menu_match.item.path),
                        "name": menu_match.item.name,
                        "hotkey": menu_match.item.hotkey,
                        "keys": list(menu_match.keys),
                        "score": float(menu_match.score),
                        "cost_usd": 0.0,
                        "execution_kind": "local_zero_cost",
                    },
                )

        uia_hit = _match_uia_element(action.intent, observation.uia_elements)
        if uia_hit is not None:
            elem, bbox, score = uia_hit
            target = _project_bbox_dict(
                action.intent,
                bbox,
                observation,
                confidence=score,
                source="uia",
                cost_usd=0.0,
                execution_kind="local_zero_cost",
                element_key=element_key,
            )
            target["uia_element"] = dict(elem)
            return ("uia", target)

        return ("none", None)

    def _ground_gear_1(
        self,
        action: InputActionSpec,
        observation: ObservationFrame,
    ) -> tuple[str, dict[str, Any] | None, float, str, str | None, int]:
        """Gear 1 (~180ms, hosted_api): Hosted jev-1.16.0 Vision with mandatory #000000 redaction."""
        if observation.frame_png is None:
            return ("none", None, 0.0, "local_zero_cost", None, 0)

        element_key = _normalize_element_key(action.intent, action.action_type)
        redacted_png, redacted_count = redact_png_regions(
            observation.frame_png,
            action.sensitive_regions,
        )

        if self.jev_vision_fn is not None:
            res = self.jev_vision_fn(redacted_png, action.intent, observation)
            if isinstance(res, Mapping):
                bbox = _extract_bbox_tuple(res.get("bbox_px") or res.get("bbox"))
                if bbox is not None:
                    raw_cost = res.get("cost_usd", _DEFAULT_JEV_COST_USD)
                    raw_conf = res.get("confidence", 0.9)
                    if not _is_valid_non_negative_finite(raw_cost) or not _is_valid_non_negative_finite(raw_conf):
                        return ("none", None, 0.0, "local_zero_cost", None, redacted_count)
                    cost = max(float(raw_cost), 1e-9)
                    model = str(res.get("model") or MODEL_SLUG_JEV_1_16_0)
                    target = _project_bbox_dict(
                        action.intent,
                        bbox,
                        observation,
                        confidence=float(raw_conf),
                        source="jev_vision",
                        cost_usd=cost,
                        execution_kind="hosted_api",
                        element_key=element_key,
                        model=model,
                    )
                    return ("jev_vision", target, cost, "hosted_api", model, redacted_count)

        if self.som_grounder is not None:
            som_res = self.som_grounder.ground(
                redacted_png,
                action.intent,
                sensitive_regions=tuple(action.sensitive_regions) or None,
            )
            if som_res.hit and som_res.bbox_px is not None:
                raw_cost = som_res.estimated_cost_usd
                raw_conf = som_res.confidence
                if not _is_valid_non_negative_finite(raw_cost) or not _is_valid_non_negative_finite(raw_conf):
                    return ("none", None, 0.0, "local_zero_cost", None, redacted_count)
                cost = float(raw_cost)
                exec_kind = str(som_res.execution_kind)
                target = _project_bbox_dict(
                    action.intent,
                    som_res.bbox_px,
                    observation,
                    confidence=float(raw_conf),
                    source="som_zoom",
                    cost_usd=cost,
                    execution_kind=exec_kind,
                    element_key=element_key,
                    model=MODEL_SLUG_JEV_1_16_0,
                )
                target["mark_id"] = som_res.mark_id
                return ("som_zoom", target, cost, exec_kind, MODEL_SLUG_JEV_1_16_0, redacted_count)

        if self.visual_pyramid is not None:
            if hasattr(self.visual_pyramid, "find"):
                match = self.visual_pyramid.find(
                    redacted_png,
                    action.intent,
                    sensitive_regions=tuple(action.sensitive_regions) or None,
                )
                if match is not None and getattr(match, "bbox_px", None) is not None:
                    bbox = _extract_bbox_tuple(match.bbox_px)
                    if bbox is not None:
                        raw_cost = getattr(match, "estimated_cost_usd", _DEFAULT_JEV_COST_USD)
                        raw_conf = getattr(match, "confidence", 0.9)
                        if not _is_valid_non_negative_finite(raw_cost) or not _is_valid_non_negative_finite(raw_conf):
                            return ("none", None, 0.0, "local_zero_cost", None, redacted_count)
                        cost = max(float(raw_cost), 1e-9)
                        target = _project_bbox_dict(
                            action.intent,
                            bbox,
                            observation,
                            confidence=float(raw_conf),
                            source="jev_vision",
                            cost_usd=cost,
                            execution_kind="hosted_api",
                            element_key=element_key,
                            model=MODEL_SLUG_JEV_1_16_0,
                        )
                        return ("jev_vision", target, cost, "hosted_api", MODEL_SLUG_JEV_1_16_0, redacted_count)
            else:
                # Optional external visual_pyramid objects without `.find` are ignored
                # now that the legacy `jev_vision_pyramid` module has been removed.
                return ("none", None, 0.0, "local_zero_cost", None, redacted_count)

        return ("none", None, 0.0, "local_zero_cost", None, redacted_count)

    def _ground_gear_2(
        self,
        action: InputActionSpec,
        observation: ObservationFrame,
    ) -> tuple[str, dict[str, Any] | None, float, str, str | None, int]:
        """Gear 2 (hosted_api): Multimodal VLM/Gemini planner on novel UIs / Gear 1 misses."""
        if self.vlm_planner_fn is None or observation.frame_png is None:
            return ("none", None, 0.0, "local_zero_cost", None, 0)

        element_key = _normalize_element_key(action.intent, action.action_type)
        redacted_png, redacted_count = redact_png_regions(
            observation.frame_png,
            action.sensitive_regions,
        )
        res = self.vlm_planner_fn(redacted_png, action.intent, observation)
        if not isinstance(res, Mapping):
            return ("none", None, 0.0, "local_zero_cost", None, redacted_count)
        bbox = _extract_bbox_tuple(res.get("bbox_px") or res.get("bbox"))
        if bbox is None:
            return ("none", None, 0.0, "local_zero_cost", None, redacted_count)
        raw_cost = res.get("cost_usd", _DEFAULT_VLM_COST_USD)
        raw_conf = res.get("confidence", 0.85)
        if not _is_valid_non_negative_finite(raw_cost) or not _is_valid_non_negative_finite(raw_conf):
            return ("none", None, 0.0, "local_zero_cost", None, redacted_count)
        cost = max(float(raw_cost), 1e-9)
        model = str(res.get("model") or "vlm_planner")
        target = _project_bbox_dict(
            action.intent,
            bbox,
            observation,
            confidence=float(raw_conf),
            source="vlm_planner",
            cost_usd=cost,
            execution_kind="hosted_api",
            element_key=element_key,
            model=model,
        )
        return ("vlm_planner", target, cost, "hosted_api", model, redacted_count)

    def step(
        self,
        action: InputActionSpec,
        *,
        observation: ObservationFrame | None = None,
        post_observation: ObservationFrame | None = None,
    ) -> ClosedLoopStepResult:
        """Execute one full 3-Gear closed-loop step."""
        if not isinstance(action, InputActionSpec):
            raise TypeError("action must be an InputActionSpec")
        obs = self.observe(observation=observation)

        # 1. Immutable Hard Wall Gate (BEFORE any grounding or actuation).
        wall = detect_hard_wall(action, obs)
        if wall is not None:
            return ClosedLoopStepResult(
                success=False,
                paused=True,
                wall_triggered=wall,
                dispatched=False,
                grounding_source="blocked_hard_wall",
                target=None,
                delta=None,
                cache_written=False,
                attempts=0,
                cost_usd=0.0,
                execution_kind="local_zero_cost",
                reason=f"blocked_by_hard_wall:{wall}",
            )

        # 2. Canon Law 1 Gate (BEFORE actuation).
        bypass = check_canon_law_1(action)
        if bypass is not None:
            if self.strict_canon_law:
                raise CanonLawViolationError(bypass)
            return ClosedLoopStepResult(
                success=False,
                paused=False,
                wall_triggered=None,
                dispatched=False,
                grounding_source="blocked_canon_law_1",
                target=None,
                delta=None,
                cache_written=False,
                attempts=0,
                cost_usd=0.0,
                execution_kind="local_zero_cost",
                reason=f"canon_law_1_violation:{bypass}",
            )

        # 3. Dynamic Unexpected-Popup / Transient Focus-Loss Recovery.
        focus_recovered = False
        recovery_reason = ""
        popup_recovered, popup_wall, popup_wall_name, obs = self._attempt_popup_recovery(obs)
        if popup_wall:
            return ClosedLoopStepResult(
                success=False,
                paused=True,
                wall_triggered=popup_wall_name,
                dispatched=False,
                grounding_source="blocked_hard_wall",
                target=None,
                delta=None,
                cache_written=False,
                attempts=0,
                cost_usd=0.0,
                execution_kind="local_zero_cost",
                reason=f"blocked_by_hard_wall:{popup_wall_name}",
            )
        if popup_recovered:
            recovery_reason = "popup_recovered"

        if (
            not popup_recovered
            and self.popup_recovery_enabled
            and (
                self.expected_hwnd is not None
                or self.expected_window_title
                or (obs.uia_snapshot or {}).get("focus_lost") is True
                or (obs.uia_snapshot or {}).get("is_focused") is False
            )
        ):
            from fractalpus.ghost_hands.action_retry_recovery import (
                recover_transient_interruption,
            )

            rec = recover_transient_interruption(
                obs,
                actuator=self._actuate,
                observer=self.observer,
                expected_hwnd=self.expected_hwnd,
                expected_title=self.expected_window_title,
                pixel_delta_threshold=self.pixel_delta_threshold,
            )
            if rec.blocked_by_hard_wall:
                return ClosedLoopStepResult(
                    success=False,
                    paused=True,
                    wall_triggered=rec.wall_triggered,
                    dispatched=False,
                    grounding_source="blocked_hard_wall",
                    target=None,
                    delta=None,
                    cache_written=False,
                    attempts=0,
                    cost_usd=0.0,
                    execution_kind="local_zero_cost",
                    reason=f"blocked_by_hard_wall:{rec.wall_triggered}",
                    recovery_reason=rec.reason,
                )
            if rec.recovered and rec.after_observation is not None:
                obs = rec.after_observation
                focus_recovered = True
                recovery_reason = rec.reason

        total_cost = 0.0
        execution_kind = "local_zero_cost"
        skip_cache = False
        min_gear = 0
        escalated_from: str | None = None
        retry_history: list[dict[str, Any]] = []
        last_source = "none"
        last_target: dict[str, Any] | None = None
        last_delta: DeltaVerificationResult | None = None
        last_gear: int | None = None
        last_model: str | None = None
        total_redacted = 0
        dispatched = False

        for attempt in range(1, self.max_retries + 1):
            if attempt > 1 and self.observer is not None:
                obs = self.observer()
                mid_wall = detect_hard_wall(action, obs)
                if mid_wall is not None:
                    return ClosedLoopStepResult(
                        success=False,
                        paused=True,
                        wall_triggered=mid_wall,
                        dispatched=dispatched,
                        grounding_source="blocked_hard_wall",
                        target=last_target,
                        delta=last_delta,
                        cache_written=False,
                        attempts=attempt - 1,
                        cost_usd=total_cost,
                        execution_kind=execution_kind,
                        reason=f"blocked_by_hard_wall:{mid_wall}",
                        gear=last_gear,
                        model=last_model,
                        popup_recovered=popup_recovered,
                        redacted_region_count=total_redacted,
                        retry_history=tuple(retry_history),
                        escalated_from=escalated_from,
                        recovery_reason=f"hard_wall_on_retry:{mid_wall}",
                        focus_recovered=focus_recovered,
                    )

            source = "none"
            target: dict[str, Any] | None = None
            gear: int | None = None
            model: str | None = None
            g_cost = 0.0
            g_exec = "local_zero_cost"

            # Gear 0: WorldState / ElementStore / Menu / UIA ($0, <1ms)
            if min_gear <= 0:
                source, target = self._ground_gear_0(action, obs, skip_cache=skip_cache)
                if target is not None:
                    gear = 0
            # Gear 1: Hosted jev-1.16.0 Vision (~180ms, redacted)
            if target is None and min_gear <= 1:
                source, target, g_cost, g_exec, model, n_red = self._ground_gear_1(action, obs)
                total_redacted += n_red
                if target is not None:
                    gear = 1
            # Gear 2: Multimodal VLM/Gemini planner
            if target is None and min_gear <= 2:
                source, target, g_cost2, g_exec2, model2, n_red2 = self._ground_gear_2(action, obs)
                total_redacted += n_red2
                g_cost += g_cost2
                if g_exec2 == "hosted_api":
                    g_exec = "hosted_api"
                if target is not None:
                    gear = 2
                    model = model2

            total_cost += g_cost
            if g_exec == "hosted_api":
                execution_kind = "hosted_api"
            last_source = source
            last_target = target
            last_gear = gear
            last_model = model

            if target is None:
                return ClosedLoopStepResult(
                    success=False,
                    paused=False,
                    wall_triggered=None,
                    dispatched=dispatched,
                    grounding_source="none",
                    target=None,
                    delta=last_delta,
                    cache_written=False,
                    attempts=attempt,
                    cost_usd=total_cost,
                    execution_kind=execution_kind,
                    reason="grounding_failed_all_gears",
                    gear=None,
                    model=last_model,
                    popup_recovered=popup_recovered,
                    redacted_region_count=total_redacted,
                    retry_history=tuple(retry_history),
                    escalated_from=escalated_from,
                    recovery_reason=recovery_reason,
                    focus_recovered=focus_recovered,
                )

            # Canon Law 1 re-check with resolved target BEFORE actuation.
            target_bypass = check_canon_law_1(action, target)
            if target_bypass is not None:
                if self.strict_canon_law:
                    raise CanonLawViolationError(target_bypass)
                return ClosedLoopStepResult(
                    success=False,
                    paused=False,
                    wall_triggered=None,
                    dispatched=False,
                    grounding_source="blocked_canon_law_1",
                    target=target,
                    delta=last_delta,
                    cache_written=False,
                    attempts=attempt,
                    cost_usd=total_cost,
                    execution_kind=execution_kind,
                    reason=f"canon_law_1_violation:{target_bypass}",
                    gear=gear,
                    model=model,
                    popup_recovered=popup_recovered,
                    redacted_region_count=total_redacted,
                )

            # Actuate via hardware input
            act_res = self._actuate(action, target)
            if not bool(act_res.get("ok", True)):
                driver = str(act_res.get("driver") or "unknown")
                reason = str(act_res.get("reason") or f"hardware_input_unavailable:{driver}")
                return ClosedLoopStepResult(
                    success=False,
                    paused=False,
                    wall_triggered=None,
                    dispatched=False,
                    grounding_source="blocked_canon_law_1" if act_res.get("blocked") else source,
                    target=target,
                    delta=last_delta,
                    cache_written=False,
                    attempts=attempt,
                    cost_usd=total_cost,
                    execution_kind=execution_kind,
                    reason=reason,
                    gear=gear,
                    model=model,
                    popup_recovered=popup_recovered,
                    redacted_region_count=total_redacted,
                )
            dispatched = True

            # Observe post-action state
            if post_observation is not None and attempt == 1:
                after_obs = post_observation
            elif self.observer is not None:
                after_obs = self.observer()
            else:
                after_obs = obs

            # Verify real behavioral delta
            roi_bbox = _extract_bbox_tuple(target.get("bbox_px"))
            delta = self._verify_delta(
                before_png=obs.frame_png,
                after_png=after_obs.frame_png,
                roi_bbox_px=None if action.metadata.get("full_frame_delta", True) else roi_bbox,
                before_uia=obs.uia_snapshot if (obs.uia_snapshot or after_obs.uia_snapshot) else None,
                after_uia=after_obs.uia_snapshot if (obs.uia_snapshot or after_obs.uia_snapshot) else None,
                artifact_path=action.expected_artifact_path,
                sensitive_regions=action.sensitive_regions,
            )
            total_cost += float(delta.cost_usd)
            if delta.execution_kind == "hosted_api":
                execution_kind = "hosted_api"
            last_delta = delta

            before_sha = hashlib.sha256(obs.frame_png).hexdigest() if obs.frame_png else None
            after_sha = hashlib.sha256(after_obs.frame_png).hexdigest() if after_obs.frame_png else None
            target_xy = target.get("screen_phys_px") or target.get("click_xy")
            driver_name = str(act_res.get("driver") or "unknown")
            trace_steps = (
                ClosedLoopStepRecord(
                    step_index=0,
                    phase="perception",
                    action_name="observe",
                    detail=f"window_title={obs.window_title}",
                ),
                ClosedLoopStepRecord(
                    step_index=1,
                    phase="hardware_write",
                    action_name=action.action_type,
                    detail=f"driver={driver_name} intent={action.intent}",
                    metadata={"source": source},
                ),
                ClosedLoopStepRecord(
                    step_index=2,
                    phase="perception",
                    action_name="observe_post",
                    detail=f"delta_method={delta.method}",
                ),
            )
            canon_receipt = verify_closed_loop_canon_invariants(trace_steps)
            if self.strict_canon_law and not canon_receipt.compliant:
                raise CanonLawViolationError(
                    canon_receipt.violations[0] if canon_receipt.violations else "canon_law_1_trace_violation"
                )
            action_trace: dict[str, Any] = {
                "action_type": action.action_type,
                "driver": driver_name,
                "hardware_write": not bool(act_res.get("blocked", False)),
                "target_xy": list(target_xy) if isinstance(target_xy, (list, tuple)) and len(target_xy) == 2 else None,
                "before_frame_sha256": before_sha,
                "after_frame_sha256": after_sha,
                "pixel_delta_ratio": float(delta.pixel_delta_ratio),
                "verified": bool(delta.verified),
                "canon_receipt": canon_receipt.to_dict(),
            }

            gear_label = f"gear_{gear}" if gear is not None else "gear_0"
            meets_threshold = bool(delta.verified) and (
                self.pixel_delta_threshold <= 0.0
                or delta.method != "pixel_diff"
                or float(delta.pixel_delta_ratio) >= self.pixel_delta_threshold
            )
            attempt_reason = (
                f"verified:{delta.method}"
                if meets_threshold
                else ("below_pixel_delta_threshold" if delta.verified else "zero_delta_escalation")
            )
            attempt_rec = {
                "attempt_index": attempt,
                "gear_used": gear_label,
                "execution_kind": g_exec,
                "pixel_delta_ratio": float(delta.pixel_delta_ratio),
                "delta_verified": meets_threshold,
                "escalated_from": escalated_from,
                "recovery_reason": (
                    recovery_reason
                    if attempt == 1
                    else (f"zero_delta_from_{escalated_from}" if escalated_from else "")
                ),
                "dispatched": True,
                "cost_usd": float(g_cost + float(delta.cost_usd)),
                "grounding_source": source,
                "reason": attempt_reason,
            }
            retry_history.append(attempt_rec)

            if meets_threshold:
                cache_written = False
                if source not in {"world_state", "element_store"}:
                    cache_written = self._write_back_world_state(
                        action,
                        target,
                        source,
                        confidence=float(target.get("confidence", 0.9)),
                        model=model,
                        pixel_delta=float(delta.pixel_delta_ratio),
                    )
                elif source == "element_store" and self.element_store is not None and target.get("element_key"):
                    self.element_store.record_success(
                        self.app_origin,
                        self.route_pattern,
                        str(target["element_key"]),
                    )
                return ClosedLoopStepResult(
                    success=True,
                    paused=False,
                    wall_triggered=None,
                    dispatched=True,
                    grounding_source=source,
                    target=target,
                    delta=delta,
                    cache_written=cache_written,
                    attempts=attempt,
                    cost_usd=total_cost,
                    execution_kind=execution_kind,
                    reason=f"verified:{delta.method}",
                    gear=gear,
                    model=model,
                    popup_recovered=popup_recovered,
                    redacted_region_count=total_redacted,
                    action_trace=action_trace,
                    retry_history=tuple(retry_history),
                    escalated_from=escalated_from,
                    recovery_reason=attempt_rec["recovery_reason"],
                    focus_recovered=focus_recovered,
                )

            # Stale Gear 0 cache entry -> invalidate and escalate deterministically.
            if gear == 0 and source in {"world_state", "element_store"}:
                self._invalidate_stale_entry(source, target.get("element_key"), intent=action.intent)
                skip_cache = True
            if gear is not None and gear < 2:
                escalated_from = gear_label
                min_gear = max(min_gear, gear + 1)

        return ClosedLoopStepResult(
            success=False,
            paused=False,
            wall_triggered=None,
            dispatched=dispatched,
            grounding_source=last_source,
            target=last_target,
            delta=last_delta,
            cache_written=False,
            attempts=self.max_retries,
            cost_usd=total_cost,
            execution_kind=execution_kind,
            reason="delta_verification_failed_after_retries",
            gear=last_gear,
            model=last_model,
            popup_recovered=popup_recovered,
            redacted_region_count=total_redacted,
            retry_history=tuple(retry_history),
            escalated_from=escalated_from,
            recovery_reason="all_retry_attempts_exhausted",
            focus_recovered=focus_recovered,
        )

    def run_steps(
        self,
        actions: Sequence[InputActionSpec],
        *,
        goal: str = "",
        resume: bool = False,
        checkpoint_path: Path | str | None = None,
    ) -> list[ClosedLoopStepResult]:
        """Execute a sequence of actions with optional atomic checkpoint save/resume."""
        ckpt_path = Path(checkpoint_path) if checkpoint_path is not None else self.checkpoint_path
        start_index = 0
        completed_receipts: list[dict[str, Any]] = []
        all_retry_history: list[dict[str, Any]] = []
        current_gear = "gear_0"

        if ckpt_path is not None:
            from fractalpus.ghost_hands.action_retry_recovery import (
                SessionCheckpointV1,
                load_session_checkpoint,
                resume_step_index,
                save_session_checkpoint,
            )

            if resume:
                loaded = load_session_checkpoint(ckpt_path)
                if loaded is not None:
                    start_index = resume_step_index(loaded)
                    completed_receipts = [dict(r) for r in loaded.completed_step_receipts]
                    all_retry_history = [dict(r) for r in loaded.retry_history]
                    current_gear = loaded.current_gear
                    if not goal:
                        goal = loaded.goal

        results: list[ClosedLoopStepResult] = []
        for idx in range(start_index, len(actions)):
            action = actions[idx]
            res = self.step(action)
            results.append(res)
            completed_receipts.append(res.to_dict())
            all_retry_history.extend(res.retry_history)
            if res.gear is not None:
                current_gear = f"gear_{res.gear}"

            if ckpt_path is not None:
                next_idx = idx + 1 if res.success else idx
                pending = (
                    {"intent": actions[next_idx].intent, "action_type": actions[next_idx].action_type}
                    if next_idx < len(actions)
                    else None
                )
                save_session_checkpoint(
                    ckpt_path,
                    SessionCheckpointV1(
                        session_id=self.session_id,
                        goal=goal,
                        step_index=next_idx,
                        current_gear=current_gear,
                        completed_step_receipts=tuple(completed_receipts),
                        retry_history=tuple(all_retry_history),
                        pending_action=pending,
                        paused=res.paused,
                        wall_triggered=res.wall_triggered,
                    ),
                )

            if res.paused or not res.success:
                break
        return results

    @staticmethod
    def verify_canon_trace(
        steps: Sequence[ClosedLoopStepRecord | Mapping[str, Any]],
    ) -> ClosedLoopCanonReceipt:
        """Verify a closed-loop step trace against Canon Law 1 invariants."""
        return verify_closed_loop_canon_invariants(steps)

    def run_crucible_self_check(
        self,
        *,
        surfaces: Sequence[Any] = (),
        repo_root: str | None = None,
        output_dir: str | None = None,
        require_native: bool = True,
        menu_intent: str | None = None,
        text_payload: str = "crucible-delta-probe",
        cli_resolver: Callable[[], Any] | None = None,
        display_probe: Callable[[], tuple[bool, str | None]] | None = None,
        focus_probe: Any | None = None,
        cursor_probe: Callable[[], tuple[int, int]] | None = None,
    ) -> Any:
        """Legacy self-check stub; ``app_crucible`` was consolidated away."""
        raise RuntimeError("app_crucible has been consolidated into the unified Ghost Hands orchestrator")

    def run_iterative_studio_refinement(
        self,
        checkpoint: Any,
        *,
        store: Any | None = None,
        store_dir: str | None = None,
        thresholds: Any | None = None,
        evaluator: Callable[[int, Any], tuple[dict[str, float], tuple[str, ...]]] | None = None,
        planner: Callable[[int, Mapping[str, float], Sequence[str]], Any] | None = None,
        observation_provider: Callable[[Any], ObservationFrame] | None = None,
        telemetry_emitter: Callable[[dict[str, Any]], Any] | None = None,
        privacy_rail_enforced: bool = True,
        resume: bool = False,
        rollback_snapshot_id: str | None = None,
    ) -> Any:
        """Removed in W1-1 Exorcism; retained as a stub for backward compatibility."""
        raise RuntimeError("iterative_studio_refiner removed in W1-1 Exorcism")

    def run_studio_hardware_pack(
        self,
        pack: Any,
        *,
        executor: Callable[[Any, ObservationFrame], Mapping[str, Any]],
        observer: Callable[[], ObservationFrame] | None = None,
        vision_hook: Callable[[Any, bytes], Mapping[str, Any]] | None = None,
        planner_hook: Callable[[Any, Mapping[str, Any]], Mapping[str, Any]] | None = None,
    ) -> Any:
        """Execute a 4-gear hardware-only studio workflow pack (dcc_3d / daw_audio)."""
        from fractalpus.ghost_hands.dcc_daw_hardware_pack import (
            run_studio_hardware_pack as _run_pack,
        )

        obs_fn = observer or self.observer
        if obs_fn is None:
            raise ValueError("observer callable is required to run a studio hardware pack")
        return _run_pack(
            pack,
            executor=executor,
            observer=obs_fn,
            vision_hook=vision_hook,
            planner_hook=planner_hook,
        )

    def run_live_desktop_crucible(
        self,
        target_app: str = "notepad.exe",
        *,
        focus_guard_input: Mapping[str, Any] | None = None,
        bypass_flags: Sequence[str] | Mapping[str, Any] | None = None,
        hardware_action: Mapping[str, Any] | None = None,
        focus_guard_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        hardware_runner_fn: Callable[[str], dict[str, Any]] | None = None,
        perception_fn: Callable[[str], dict[str, Any]] | None = None,
        crosscheck_fn: Callable[[str], dict[str, Any]] | None = None,
        interactive_desktop_override: bool | None = None,
        signing_key: str | bytes | None = None,
        timestamp_utc: str | None = None,
    ) -> Any:
        """Run the 4-organ live desktop multimodal crucible and return a signed receipt."""
        from fractalpus.ghost_hands.live_desktop_multimodal_crucible import (
            run_live_desktop_crucible as _run_live_crucible,
        )

        return _run_live_crucible(
            target_app,
            focus_guard_input=focus_guard_input,
            bypass_flags=bypass_flags,
            hardware_action=hardware_action,
            focus_guard_fn=focus_guard_fn,
            hardware_runner_fn=hardware_runner_fn,
            perception_fn=perception_fn,
            crosscheck_fn=crosscheck_fn,
            interactive_desktop_override=interactive_desktop_override,
            signing_key=signing_key,
            timestamp_utc=timestamp_utc,
        )
