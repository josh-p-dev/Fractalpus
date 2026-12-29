"""Canonical VisualVerificationEngine — unified CUL visual verification hub.

Consolidates the former standalone runners into one canonical engine:
- Visual PR Gate (``visual_pr_gate.py`` shim)
- Parallel 2-Tab A/B Diff Runner (``ab_diff_runner.py`` shim)
- Visual QA Pipeline (``visual_qa_runner.py`` shim)

All shared helpers (organ decision-effect emission, fail-closed kill-switch
check, private ``.ops/captures/`` containment, model/semver constants, and
``defect_emitter`` ticket integration) live here once.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import errno
import hashlib
import io
import ipaddress
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

if os.name == "nt":
    import msvcrt
else:
    import fcntl

try:
    import numpy as _np  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional fast-path
    _np = None

try:
    from PIL import (  # type: ignore[import-not-found]
        Image as _PILImage,
        ImageChops as _PILImageChops,
        ImageStat as _PILImageStat,
        PngImagePlugin as _PILPngImagePlugin,
    )
except Exception:  # pragma: no cover - optional fast-path
    _PILImage = None
    _PILImageChops = None
    _PILImageStat = None
    _PILPngImagePlugin = None

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands.cdp_channel import (
    CDPChannelManager,
    OwnedBrowser,
    TargetAllowlist,
    WebSocketCDPTransport,
    find_chromium_executable,
    has_websockets,
)
from fractalpus.ghost_hands.defect_emitter import (
    append_defect_jsonl,
    build_dogfood_defect_record,
)
from fractalpus.ghost_hands.element_store import ElementStore
from fractalpus.ghost_hands.errors import BlockedOriginError, KillSwitchError
from fractalpus.ghost_hands.grounding_cascade import EXECUTION_KIND_LOCAL
from fractalpus.ghost_hands.hybrid_dispatch import get_foreground_window, get_window_pid
from fractalpus.ghost_hands.jev_vision_pyramid import (
    JevVisualPyramid,
    VisionSearchBudget,
    compute_dhash_64,
    dhash_hamming_distance,
    encode_png_rgb,
    generate_overlapping_tiles,
    load_png_rgb,
)
from fractalpus.ghost_hands.native_bridge import NativeBridge, normalize_origin
from fractalpus.ghost_hands.native_probe import probe_rust_dxgi_cul
from fractalpus.ghost_hands.privacy_rail import (
    PrivatePathViolationError,
    validate_private_capture_path as _canonical_validate_private_capture_path,
    validate_private_output_dir,
)
from fractalpus.ghost_hands.trace_validator import serialize_trace_v1
from fractalpus.smartscripts.trajectory_cerebellum import HOSTED_JEV_VISION_EXECUTION_KIND

try:
    from scripts.config_loader import MODEL_SLUG_JEV_1_16_0
except Exception:
    MODEL_SLUG_JEV_1_16_0 = "jev-1.16.0"

try:
    from scripts.org_vitals import SEMVER_3_0_0
except Exception:
    try:
        from fractalpus.vitals.common import SEMVER_3_0_0
    except Exception:
        SEMVER_3_0_0 = "3.0.0"

IMMUTABLE_WALLS: frozenset[str] = frozenset(
    {
        "captcha_or_turnstile",
        "missing_login_or_mfa",
        "kyc_identity_verification",
        "outbound_financial_spend",
        "secret_keystore_or_private_key_access",
    }
)


def _emit_visual_decision_effect(
    *,
    organ_id: str = "fractalpus.ghost_hands.visual_engine",
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    effective_crashes = int(crash_count) or (1 if crashed else 0)
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": effective_crashes,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"cul:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None

def _emit_cul_decision_effect(**kwargs: Any) -> dict[str, Any] | None:
    return _emit_visual_decision_effect(organ_id="fractalpus.ghost_hands.visual_pr_gate", **kwargs)


def _emit_ab_diff_decision_effect(**kwargs: Any) -> dict[str, Any] | None:
    return _emit_visual_decision_effect(organ_id="fractalpus.ghost_hands.ab_diff_runner", **kwargs)


def _assert_kill_switch_clear(
    ops_dir: Path | str | None = None,
    kill_switch_path: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> None:
    """Fail-closed check for the ``.ops/ghost_hands_kill_switch`` (or legacy ``.ops/cul_kill_switch``) file or env var."""
    for env_name in (
        "FRACTALPUS_GHOST_HANDS_KILL_SWITCH",
        "GHOST_HANDS_KILL_SWITCH",
        "FRACTALPUS_CUL_KILL_SWITCH",
        "CUL_KILL_SWITCH",
    ):
        env_val = str(os.environ.get(env_name, "")).strip().lower()
        if env_val in {"1", "true", "yes", "on", "engaged"}:
            raise KillSwitchError(f"{env_name} environment variable is engaged")

    candidates: list[Path] = []
    if kill_switch_path is not None:
        p = Path(kill_switch_path)
        if p.is_dir():
            candidates.append(p / "ghost_hands_kill_switch")
            candidates.append(p / "cul_kill_switch")
        else:
            candidates.append(p)
    if ops_dir is not None:
        p = Path(ops_dir)
        if p.is_dir():
            candidates.append(p / "ghost_hands_kill_switch")
            candidates.append(p / "cul_kill_switch")
        elif p.exists():
            candidates.append(p)
    if repo_root is not None:
        candidates.append(Path(repo_root) / ".ops" / "ghost_hands_kill_switch")
        candidates.append(Path(repo_root) / ".ops" / "cul_kill_switch")
    ops_env = Path(os.environ.get("FRACTALPUS_OPS_DIR", ".ops"))
    candidates.append(ops_env / "ghost_hands_kill_switch")
    candidates.append(ops_env / "cul_kill_switch")

    seen: set[Path] = set()
    for ks_path in candidates:
        if ks_path in seen:
            continue
        seen.add(ks_path)
        if ks_path.exists():
            try:
                content = ks_path.read_text(encoding="utf-8", errors="ignore").strip().lower()
            except OSError:
                raise KillSwitchError(f"Unable to read kill switch file: {ks_path}")
            if content not in {"0", "false", "off"}:
                raise KillSwitchError(f"CUL kill switch engaged: {ks_path}")


# --- Visual PR Gate ---

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"
_BROKEN_LINK_RE = re.compile(r"^(?:#|javascript:|about:blank)?$", re.IGNORECASE)


# --- Dataclasses (Frozen Contract) ---


@dataclass
class VisualPrGateConfig:
    """Configuration for :class:`VisualPrGate`."""

    tile_grid: tuple[int, int] | None = None
    overlap_ratio: float = 0.20
    tile_diff_threshold: float = 0.02
    ssim_min_threshold: float = 0.92
    confidence_threshold: float = 0.85
    roi_shift_tolerance_px: int = 4
    paid_budget_usd: float = 0.0
    kill_switch_path: str | Path | None = None
    cul_cli_bin: str | Path | None = None
    hwnd: str | None = None
    allow_tier3_vlm: bool = False
    dhash_max_hamming: int = 4
    culd_client: Any | None = None


@dataclass(frozen=True)
class TileDiffResult:
    """Per-tile perceptual diff metrics from Tier 1/Tier 2."""

    tile_id: str
    bbox_px: tuple[int, int, int, int]
    mean_abs_diff: float
    ssim_proxy: float
    ncc_score: float
    mutated: bool
    shift_px: tuple[int, int] = (0, 0)
    dhash_hamming: int = 0


@dataclass
class VisualPrReceipt:
    """Cryptographic zero-stealth audit receipt for a Visual PR Gate run."""

    schema_version: str = "1.0"
    verdict: str = "PASS"
    mode: str = "headless_ci"
    baseline_sha256: str = ""
    candidate_sha256: str = ""
    tiles_total: int = 0
    tiles_pruned: int = 0
    prune_ratio: float = 0.0
    mutated_tiles: list[TileDiffResult] = field(default_factory=list)
    tier0_passed: bool = True
    tier0_findings: list[str] = field(default_factory=list)
    tier1_confidence: float = 1.0
    tier2_roi_shifts: dict[str, tuple[int, int]] = field(default_factory=dict)
    tier3_escalated: bool = False
    tier3_cost_usd: float = 0.0
    total_cost_usd: float = 0.0
    kill_switch_clear: bool = True
    zero_stealth_verified: bool = True
    dxgi_probe: dict[str, Any] | None = None
    markdown_table: str = ""
    timestamp_utc: str = ""
    execution_kind: str = EXECUTION_KIND_LOCAL
    dhash_pruned_tiles: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a JSON-compatible dictionary."""
        return asdict(self)


# --- Pure-stdlib Kill-Switch & Zero-Stealth Helpers ---


_DEFAULT_ALLOWED_ORIGINS = frozenset({
    "http://127.0.0.1:8080",
    "http://localhost:8080",
    "https://127.0.0.1:8080",
    "https://localhost:8080",
})


def _verify_zero_stealth_consent(
    origin: str = "http://127.0.0.1:8080",
    *,
    allowed_origins: set[str] | frozenset[str] | None = None,
) -> bool:
    """Verify NativeBridge origin validation / zero-stealth consent."""
    consent_env = os.environ.get("FRACTALPUS_CUL_ZERO_STEALTH_CONSENT", "").strip().lower()
    if consent_env in {"0", "false", "no", "off", "denied"}:
        return False
    allowlist = set(allowed_origins) if allowed_origins is not None else set(_DEFAULT_ALLOWED_ORIGINS)
    bridge = NativeBridge(allowed_origins=allowlist)
    return bool(bridge.validate_origin(origin))


# --- Pure-stdlib PPM (P6 / P3) Parser ---


def _read_raw_bytes(source: bytes | str | Path) -> bytes:
    if isinstance(source, (bytes, bytearray)):
        return bytes(source)
    return Path(source).read_bytes()


def _decode_pil_rgb(raw: bytes, fmt: str, *, as_np: bool = False) -> tuple[int, int, Any]:
    """Decode PNG/JPEG bytes via Pillow into ``(width, height, rgb_bytes_or_ndarray)``."""
    im_ctx = None
    if fmt == "PNG" and _PILPngImagePlugin is not None:
        try:
            im_ctx = _PILPngImagePlugin.PngImageFile(io.BytesIO(raw))
        except Exception:
            im_ctx = None
    if im_ctx is None:
        im_ctx = _PILImage.open(io.BytesIO(raw), formats=(fmt,))
    with im_ctx as im:
        im_rgb = im if im.mode == "RGB" else im.convert("RGB")
        w, h = im_rgb.size
        if as_np and _np is not None:
            return w, h, _np.asarray(im_rgb, dtype=_np.uint8)
        return w, h, im_rgb.tobytes()


def _decode_image_rgb_fast(raw: bytes) -> tuple[int, int, Any]:
    """Decode PNG/JPEG/PPM/SVG bytes into ``(width, height, rgb_bytes_or_ndarray)``."""
    if raw.startswith(_PNG_MAGIC):
        if _PILImage is not None:
            try:
                return _decode_pil_rgb(raw, "PNG", as_np=True)
            except Exception:
                pass
        return load_png_rgb(raw)
    if raw.startswith(_JPEG_MAGIC):
        if _PILImage is None:
            raise ValueError("JPEG decoding requires Pillow")
        try:
            return _decode_pil_rgb(raw, "JPEG", as_np=True)
        except Exception as exc:
            raise ValueError(f"Failed to decode JPEG image: {exc}") from exc
    if raw[:2] in (b"P6", b"P3"):
        return load_ppm_rgb(raw)
    text = raw.decode("utf-8", errors="replace")
    if "<svg" in text.lower():
        return rasterize_svg_to_rgb(text)
    raise ValueError("Unsupported image format; expected PNG, JPEG, PPM (P6/P3), or SVG")


def _decode_image_rgb_from_bytes(raw: bytes) -> tuple[int, int, bytes]:
    """Decode PNG, JPEG, PPM, or SVG bytes into ``(width, height, rgb_bytes)``."""
    w, h, rgb = _decode_image_rgb_fast(raw)
    if _np is not None and isinstance(rgb, _np.ndarray):
        return w, h, rgb.tobytes()
    return w, h, rgb


def _rgb_buffers_equal(a: Any, b: Any) -> bool:
    """Compare two RGB buffers (bytes or uint8 ndarrays) for exact equality."""
    if a is b:
        return True
    if _np is not None and (isinstance(a, _np.ndarray) or isinstance(b, _np.ndarray)):
        arr_a = a if isinstance(a, _np.ndarray) else _np.frombuffer(a, dtype=_np.uint8)
        arr_b = b if isinstance(b, _np.ndarray) else _np.frombuffer(b, dtype=_np.uint8)
        if arr_a.shape != arr_b.shape:
            if arr_a.size != arr_b.size:
                return False
            arr_a = arr_a.reshape(-1)
            arr_b = arr_b.reshape(-1)
        return bool(_np.array_equal(arr_a, arr_b))
    return bool(a == b)


def _is_uniform_rgb(rgb: Any) -> bool:
    """Return True if all RGB pixels in ``rgb`` (bytes or ndarray) are identical."""
    if _np is not None:
        if isinstance(rgb, _np.ndarray):
            if rgb.size < 3 or (rgb.size % 3) != 0:
                return False
            flat = rgb.reshape((-1, 3))
        else:
            if len(rgb) < 3 or (len(rgb) % 3) != 0:
                return False
            flat = _np.frombuffer(rgb, dtype=_np.uint8).reshape((-1, 3))
        p0 = flat[0]
        if not (
            _np.array_equal(flat[-1], p0)
            and _np.array_equal(flat[flat.shape[0] // 2], p0)
        ):
            return False
        return bool(_np.all(flat == p0))
    if len(rgb) < 3:
        return False
    first_px = rgb[:3]
    return bool(rgb == first_px * (len(rgb) // 3))


def load_ppm_rgb(source: bytes | str | Path) -> tuple[int, int, bytes]:
    """Parse a binary P6 or ASCII P3 PPM image into ``(width, height, rgb_bytes)``."""
    data = _read_raw_bytes(source)
    if len(data) < 3 or data[:2] not in (b"P6", b"P3"):
        raise ValueError("Not a valid P6 or P3 PPM image")

    magic = data[:2].decode("ascii")
    idx = 2
    n = len(data)
    tokens: list[bytes] = []

    while len(tokens) < 3 and idx < n:
        ch = data[idx : idx + 1]
        if ch in (b" ", b"\t", b"\r", b"\n"):
            idx += 1
            continue
        if ch == b"#":
            nl = data.find(b"\n", idx)
            idx = n if nl == -1 else nl + 1
            continue
        start = idx
        while idx < n and data[idx : idx + 1] not in (b" ", b"\t", b"\r", b"\n", b"#"):
            idx += 1
        tokens.append(data[start:idx])

    if len(tokens) < 3:
        raise ValueError("Truncated PPM header")

    width = int(tokens[0])
    height = int(tokens[1])
    maxval = int(tokens[2])
    if width <= 0 or height <= 0 or maxval <= 0 or maxval > 65535:
        raise ValueError(f"Invalid PPM dimensions or maxval: {width}x{height} max={maxval}")

    # Skip single whitespace byte after maxval
    if idx < n and data[idx : idx + 1] in (b" ", b"\t", b"\r", b"\n"):
        idx += 1

    expected = width * height * 3
    if magic == "P6":
        pixel_bytes = data[idx:]
        if maxval != 255:
            scale = 255.0 / maxval
            pixel_bytes = bytes(min(255, int(round(b * scale))) for b in pixel_bytes[:expected])
        if len(pixel_bytes) < expected:
            raise ValueError(f"Truncated P6 pixel data: got {len(pixel_bytes)}, expected {expected}")
        return width, height, pixel_bytes[:expected]

    # P3 ASCII
    text_tokens = data[idx:].decode("ascii", errors="replace").split()
    if len(text_tokens) < expected:
        raise ValueError(f"Truncated P3 pixel data: got {len(text_tokens)}, expected {expected}")
    scale = 255.0 / maxval if maxval != 255 else 1.0
    rgb = bytes(min(255, max(0, int(round(int(tok) * scale)))) for tok in text_tokens[:expected])
    return width, height, rgb


# --- Pure-stdlib SVG Structural Checker & Deterministic Rasterizer ---


def _parse_color_hex(color_str: str | None, default: tuple[int, int, int] = (255, 255, 255)) -> tuple[int, int, int]:
    if not color_str:
        return default
    c = color_str.strip().lower()
    if c in ("none", "transparent"):
        return default
    if c.startswith("#"):
        hex_part = c[1:]
        if len(hex_part) == 3:
            return tuple(int(ch * 2, 16) for ch in hex_part)  # type: ignore[return-value]
        if len(hex_part) == 6:
            return (int(hex_part[0:2], 16), int(hex_part[2:4], 16), int(hex_part[4:6], 16))
    named = {
        "black": (0, 0, 0), "white": (255, 255, 255), "red": (255, 0, 0), "green": (0, 128, 0),
        "blue": (0, 0, 255), "gray": (128, 128, 128), "grey": (128, 128, 128),
        "yellow": (255, 255, 0), "cyan": (0, 255, 255), "magenta": (255, 0, 255),
    }
    return named.get(c, default)


def check_svg_structural_invariants(svg_text: str) -> tuple[bool, list[str]]:
    """Tier-0 structural invariant check for SVG documents."""
    findings: list[str] = []
    svg_digest = hashlib.sha256((svg_text or "").encode("utf-8", errors="replace")).hexdigest()[:16]
    def _emit_svg(before: str, after: str, ok: bool, count: int, crash: int = 0, extra: dict[str, Any] | None = None) -> None:
        _emit_cul_decision_effect(
            action="check_svg_structural_invariants",
            consumer_id="fractalpus.ghost_hands.visual_pr_gate.VisualPrGate",
            activation_mechanism="check_svg_structural_invariants",
            before=before, after=after, receipt_id=svg_digest, effective=ok, crash_count=crash,
            detail={"findings_count": count, **(extra or {})},
        )

    if not svg_text or not svg_text.strip():
        _emit_svg(f"len={len(svg_text or '')}", "findings=1:empty_svg_document", False, 1)
        return False, ["empty_svg_document"]

    try:
        root = ET.fromstring(svg_text)
    except ET.ParseError as exc:
        _emit_svg(f"len={len(svg_text)}", "findings=1:invalid_xml", False, 1, crash=1)
        return False, [f"invalid_xml:{exc}"]

    tag_name = root.tag.split("}")[-1].lower()
    if tag_name != "svg":
        findings.append(f"root_not_svg:{tag_name}")

    view_box = root.attrib.get("viewBox", "").strip()
    if not view_box:
        w_attr = root.attrib.get("width", "").strip()
        h_attr = root.attrib.get("height", "").strip()
        if not (w_attr and h_attr):
            findings.append("missing_viewBox_and_dimensions")
    else:
        parts = view_box.replace(",", " ").split()
        if len(parts) != 4:
            findings.append(f"malformed_viewBox:{view_box}")
        else:
            try:
                vb_w = float(parts[2])
                vb_h = float(parts[3])
                if vb_w <= 0 or vb_h <= 0:
                    findings.append(f"zero_or_negative_viewBox:{vb_w}x{vb_h}")
            except ValueError:
                findings.append(f"non_numeric_viewBox:{view_box}")

    drawable_count = 0
    for elem in root.iter():
        local_tag = elem.tag.split("}")[-1].lower()
        if local_tag == "script":
            findings.append("forbidden_script_tag")
        if local_tag in ("rect", "circle", "ellipse", "line", "polyline", "polygon", "path", "text", "image"):
            drawable_count += 1
        for attr in ("href", "{http://www.w3.org/1999/xlink}href", "src"):
            val = elem.attrib.get(attr)
            if val is not None:
                sval = val.strip()
                if sval == "" or sval.lower().startswith(("javascript:", "about:blank")):
                    findings.append(f"broken_asset_link:{local_tag}:{attr}={val!r}")
                elif sval == "#" or (local_tag in ("image", "img") and not sval.startswith(("http://", "https://", "data:", "#")) and not Path(sval).exists()):
                    findings.append(f"broken_asset_link:{local_tag}:{attr}={val!r}")

    if drawable_count == 0:
        findings.append("blank_frame_no_drawable_elements")

    if "prefers-reduced-motion" not in svg_text and ("<animate" in svg_text.lower() or "@keyframes" in svg_text.lower()):
        findings.append("missing_prefers_reduced_motion_for_animation")

    ok = len(findings) == 0
    _emit_svg(
        f"len={len(svg_text)}:drawables={drawable_count}",
        "ok" if ok else f"findings={len(findings)}",
        ok, len(findings), extra={"drawable_count": drawable_count},
    )
    return ok, findings


def rasterize_svg_to_rgb(
    svg_text: str,
    *,
    default_width: int = 128,
    default_height: int = 128,
) -> tuple[int, int, bytes]:
    """Deterministically rasterize basic SVG primitives into an RGB buffer."""
    try:
        root = ET.fromstring(svg_text)
    except ET.ParseError:
        return default_width, default_height, bytes([255] * (default_width * default_height * 3))
    width, height = default_width, default_height
    vb = root.attrib.get("viewBox", "").strip()
    if vb:
        parts = vb.replace(",", " ").split()
        if len(parts) == 4:
            try:
                width = max(8, min(1024, int(float(parts[2]))))
                height = max(8, min(1024, int(float(parts[3]))))
            except ValueError:
                pass

    buf = bytearray([255] * (width * height * 3))

    def _fill_rect(x0: int, y0: int, x1: int, y1: int, rgb: tuple[int, int, int]) -> None:
        rx0 = max(0, min(width, x0))
        rx1 = max(0, min(width, x1))
        ry0 = max(0, min(height, y0))
        ry1 = max(0, min(height, y1))
        r, g, b = rgb
        for py in range(ry0, ry1):
            row_off = py * width * 3
            for px in range(rx0, rx1):
                off = row_off + px * 3
                buf[off] = r
                buf[off + 1] = g
                buf[off + 2] = b

    for elem in root.iter():
        local_tag = elem.tag.split("}")[-1].lower()
        fill = _parse_color_hex(elem.attrib.get("fill"), default=(0, 0, 0))
        if elem.attrib.get("fill", "").strip().lower() in ("none", "transparent"):
            continue
        if local_tag == "rect":
            try:
                x = int(float(elem.attrib.get("x", "0")))
                y = int(float(elem.attrib.get("y", "0")))
                w = int(float(elem.attrib.get("width", "0")))
                h = int(float(elem.attrib.get("height", "0")))
                _fill_rect(x, y, x + w, y + h, fill)
            except ValueError:
                continue
        elif local_tag == "circle":
            try:
                cx = int(float(elem.attrib.get("cx", "0")))
                cy = int(float(elem.attrib.get("cy", "0")))
                r_rad = int(float(elem.attrib.get("r", "0")))
                _fill_rect(cx - r_rad, cy - r_rad, cx + r_rad, cy + r_rad, fill)
            except ValueError:
                continue

    return width, height, bytes(buf)


# --- Pure-stdlib HTML Snapshot Structural Diff ---


class _DomSkeletonParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.nodes: list[tuple[str, str, str]] = []
        self.has_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "script":
            self.has_script = True
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        self.nodes.append((t, attr_map.get("id", ""), attr_map.get("class", "")))


def diff_html_snapshots(baseline_html: str, candidate_html: str) -> tuple[bool, list[str]]:
    """Compare two HTML snapshots structurally at Tier 0 ($0.00)."""
    p_base = _DomSkeletonParser()
    p_cand = _DomSkeletonParser()
    p_base.feed(baseline_html)
    p_cand.feed(candidate_html)

    findings: list[str] = []
    if not p_cand.nodes:
        findings.append("empty_candidate_dom")
    if p_base.nodes != p_cand.nodes:
        findings.append(
            f"dom_structure_changed:base_nodes={len(p_base.nodes)}:cand_nodes={len(p_cand.nodes)}"
        )
    if p_cand.has_script and not p_base.has_script:
        findings.append("unexpected_script_tag_added")

    ok = len(findings) == 0
    snap_digest = hashlib.sha256(
        (baseline_html + "\x00" + candidate_html).encode("utf-8", errors="replace")
    ).hexdigest()[:16]
    _emit_cul_decision_effect(
        action="diff_html_snapshots",
        consumer_id="fractalpus.ghost_hands.visual_pr_gate.VisualPrGate",
        activation_mechanism="diff_html_snapshots",
        before=f"base_nodes={len(p_base.nodes)}",
        after=f"ok={ok}:cand_nodes={len(p_cand.nodes)}:findings={len(findings)}",
        receipt_id=snap_digest,
        effective=ok,
        detail={"findings_count": len(findings)},
    )
    return ok, findings


# --- Perceptual Tile Metrics (Pure-stdlib NCC + SSIM-proxy + ROI Shift) ---


def _rgb_to_rgba_bytes(rgb: Any, w: int, h: int) -> bytes:
    """Convert raw RGB bytes or ``(H, W, 3)`` uint8 ndarray to tightly packed RGBA bytes."""
    if _np is not None:
        if isinstance(rgb, _np.ndarray):
            arr = (
                rgb
                if rgb.shape == (h, w, 3) and rgb.dtype == _np.uint8
                else _np.asarray(rgb, dtype=_np.uint8).reshape((h, w, 3))
            )
        else:
            arr = _np.frombuffer(rgb, dtype=_np.uint8).reshape((h, w, 3))
        rgba = _np.empty((h, w, 4), dtype=_np.uint8)
        rgba[:, :, :3] = arr
        rgba[:, :, 3] = 255
        return rgba.tobytes()

    raw = bytes(rgb)
    out = bytearray(w * h * 4)
    src_i = 0
    dst_i = 0
    total = w * h
    for _ in range(total):
        out[dst_i] = raw[src_i]
        out[dst_i + 1] = raw[src_i + 1]
        out[dst_i + 2] = raw[src_i + 2]
        out[dst_i + 3] = 255
        src_i += 3
        dst_i += 4
    return bytes(out)


def _compute_tile_dhash_64_from_luma_2d(luma_2d: Any, x: int, y: int, w: int, h: int) -> str:
    """Compute 64-bit horizontal gradient dHash (16-char hex) for a tile crop on a float luma grid."""
    if w <= 0 or h <= 0:
        return "0" * 16
    use_np_arr = _np is not None and isinstance(luma_2d, _np.ndarray)
    tile = luma_2d[y : y + h, x : x + w] if use_np_arr else None
    grid = [[0.0] * 9 for _ in range(8)]
    for r in range(8):
        y0, y1 = (r * h) // 8, max((r * h) // 8 + 1, ((r + 1) * h) // 8)
        for c in range(9):
            x0, x1 = (c * w) // 9, max((c * w) // 9 + 1, ((c + 1) * w) // 9)
            if use_np_arr:
                grid[r][c] = float(tile[y0:y1, x0:x1].mean())
            else:
                vals = [luma_2d[py * w + px] for py in range(y0, min(h, y1)) for px in range(x0, min(w, x1))]
                grid[r][c] = (sum(vals) / len(vals)) if vals else 0.0
    bits = 0
    for r in range(8):
        row = grid[r]
        for c in range(8):
            if row[c] > row[c + 1]:
                bits |= 1 << (r * 8 + c)
    return f"{bits:016x}"


def _compute_tile_dhash_64_from_pil(gray_im: Any, x: int, y: int, w: int, h: int) -> str:
    """Compute 64-bit horizontal gradient dHash (16-char hex) for a tile crop on a PIL 'L' image."""
    if w <= 0 or h <= 0:
        return "0" * 16
    tile = gray_im.crop((x, y, x + w, y + h))
    resample = getattr(getattr(_PILImage, "Resampling", _PILImage), "BOX", 4)
    small = tile.resize((9, 8), resample=resample)
    px = list(small.tobytes())
    bits = 0
    for r in range(8):
        row_off = r * 9
        for c in range(8):
            if px[row_off + c] > px[row_off + c + 1]:
                bits |= 1 << (r * 8 + c)
    return f"{bits:016x}"


def _compute_tile_dhash_hamming(
    *,
    use_np: bool,
    use_pil: bool,
    luma_full_a: Any,
    luma_full_b: Any,
    gray_full_a: Any,
    gray_full_b: Any,
    luma_a_flat: list[float] | None,
    luma_b_flat: list[float] | None,
    tx: int,
    ty: int,
    tw: int,
    th: int,
) -> int:
    if use_np:
        ha = _compute_tile_dhash_64_from_luma_2d(luma_full_a, tx, ty, tw, th)
        hb = _compute_tile_dhash_64_from_luma_2d(luma_full_b, tx, ty, tw, th)
    elif use_pil:
        ha = _compute_tile_dhash_64_from_pil(gray_full_a, tx, ty, tw, th)
        hb = _compute_tile_dhash_64_from_pil(gray_full_b, tx, ty, tw, th)
    else:
        assert luma_a_flat is not None and luma_b_flat is not None
        ha = _compute_tile_dhash_64_from_luma_2d(luma_a_flat, tx, ty, tw, th)
        hb = _compute_tile_dhash_64_from_luma_2d(luma_b_flat, tx, ty, tw, th)
    return dhash_hamming_distance(ha, hb)


def _extract_tile_luma(
    rgb: bytes,
    img_w: int,
    x: int,
    y: int,
    w: int,
    h: int,
) -> list[float]:
    luma: list[float] = []
    for py in range(y, y + h):
        row_off = py * img_w * 3
        for px in range(x, x + w):
            off = row_off + px * 3
            r = rgb[off]
            g = rgb[off + 1]
            b = rgb[off + 2]
            luma.append((0.299 * r + 0.587 * g + 0.114 * b) / 255.0)
    return luma


def _ncc_ssim(mean_a: float, mean_b: float, var_a: float, var_b: float, cov: float, mad: float) -> tuple[float, float, float]:
    denom_ncc = math.sqrt(var_a * var_b)
    ncc = (1.0 if mad < 1e-6 else 0.0) if denom_ncc < 1e-12 else max(-1.0, min(1.0, cov / denom_ncc))
    c1, c2 = 0.01 ** 2, 0.03 ** 2
    ssim_den = (mean_a ** 2 + mean_b ** 2 + c1) * (var_a + var_b + c2)
    ssim_proxy = max(0.0, min(1.0, (2.0 * mean_a * mean_b + c1) * (2.0 * cov + c2) / ssim_den)) if ssim_den > 0 else 1.0
    return mad, ssim_proxy, ncc


def _valid_roi_shifts(img_w: int, img_h: int, x: int, y: int, w: int, h: int, max_shift: int) -> list[tuple[int, int]]:
    return [
        (dx, dy)
        for dy in range(-max_shift, max_shift + 1)
        if 0 <= y + dy and y + dy + h <= img_h
        for dx in range(-max_shift, max_shift + 1)
        if 0 <= x + dx and x + dx + w <= img_w
    ]


def _compute_tile_metrics(luma_a: list[float], luma_b: list[float]) -> tuple[float, float, float]:
    """Return ``(mean_abs_diff, ssim_proxy, ncc_score)`` for equal-length luma vectors."""
    n = len(luma_a)
    if n == 0:
        return 0.0, 1.0, 1.0
    mad = sum(abs(a - b) for a, b in zip(luma_a, luma_b)) / n
    mean_a, mean_b = sum(luma_a) / n, sum(luma_b) / n
    var_a = sum((a - mean_a) ** 2 for a in luma_a) / n
    var_b = sum((b - mean_b) ** 2 for b in luma_b) / n
    cov = sum((a - mean_a) * (b - mean_b) for a, b in zip(luma_a, luma_b)) / n
    return _ncc_ssim(mean_a, mean_b, var_a, var_b, cov, mad)


def _estimate_roi_shift(
    rgb_a: bytes,
    rgb_b: bytes,
    img_w: int,
    img_h: int,
    x: int,
    y: int,
    w: int,
    h: int,
    max_shift: int,
) -> tuple[int, int]:
    """Tier-2 bounded local search for (dx, dy) shift on a mutated tile."""
    if max_shift <= 0:
        return (0, 0)
    luma_a = _extract_tile_luma(rgb_a, img_w, x, y, w, h)
    best_shift = (0, 0)
    best_mad = float("inf")

    for dy in range(-max_shift, max_shift + 1):
        ny = y + dy
        if ny < 0 or ny + h > img_h:
            continue
        for dx in range(-max_shift, max_shift + 1):
            nx = x + dx
            if nx < 0 or nx + w > img_w:
                continue
            luma_b = _extract_tile_luma(rgb_b, img_w, nx, ny, w, h)
            mad = sum(abs(a - b) for a, b in zip(luma_a, luma_b)) / len(luma_a)
            if mad < best_mad:
                best_mad = mad
                best_shift = (dx, dy)

    return best_shift


def _rgb_to_luma_np(rgb: Any, w: int, h: int) -> Any:
    """Convert raw RGB bytes or ``(H, W, 3)`` uint8 ndarray into float32 luma in ``[0, 1]``."""
    if isinstance(rgb, _np.ndarray):
        arr = (
            rgb
            if rgb.shape == (h, w, 3) and rgb.dtype == _np.uint8
            else _np.asarray(rgb, dtype=_np.uint8).reshape((h, w, 3))
        )
    else:
        arr = _np.frombuffer(rgb, dtype=_np.uint8).reshape((h, w, 3))
    wr = _np.float32(0.299 / 255.0)
    wg = _np.float32(0.587 / 255.0)
    wb = _np.float32(0.114 / 255.0)
    if h <= 32 or w == 0:
        out = _np.multiply(arr[:, :, 0], wr, dtype=_np.float32)
        tmp = _np.multiply(arr[:, :, 1], wg, dtype=_np.float32)
        out += tmp
        _np.multiply(arr[:, :, 2], wb, out=tmp)
        out += tmp
        return out
    rows = 32
    out = _np.empty((h, w), dtype=_np.float32)
    tmp = _np.empty((rows, w), dtype=_np.float32)
    for y0 in range(0, h, rows):
        y1 = min(h, y0 + rows)
        t = tmp[: y1 - y0]
        o = out[y0:y1]
        s = arr[y0:y1]
        _np.multiply(s[:, :, 0], wr, out=o)
        _np.multiply(s[:, :, 1], wg, out=t)
        o += t
        _np.multiply(s[:, :, 2], wb, out=t)
        o += t
    return out


def _compute_tile_metrics_np(
    luma_a: Any,
    luma_b: Any,
    x: int,
    y: int,
    w: int,
    h: int,
) -> tuple[float, float, float]:
    """Vectorized NumPy tile metrics matching pure-stdlib semantics."""
    a = luma_a[y : y + h, x : x + w]
    b = luma_b[y : y + h, x : x + w]
    n = a.size
    if n == 0:
        return 0.0, 1.0, 1.0

    af = a if a.dtype == _np.float32 else a.astype(_np.float32, copy=False)
    bf = b if b.dtype == _np.float32 else b.astype(_np.float32, copy=False)
    inv_n = 1.0 / n

    da = _np.subtract(af, bf)
    _np.abs(da, out=da)
    mad = float(da.sum(dtype=_np.float32)) * inv_n
    if mad == 0.0:
        return 0.0, 1.0, 1.0

    mean_a = float(af.sum(dtype=_np.float32)) * inv_n
    mean_b = float(bf.sum(dtype=_np.float32)) * inv_n

    # Reuse the contiguous (h, w) float32 buffer `da` and use BLAS sdot on 1D views.
    _np.subtract(af, _np.float32(mean_a), out=da)
    db = _np.subtract(bf, _np.float32(mean_b))
    da_1d = da.ravel()
    db_1d = db.ravel()
    var_a = max(0.0, float(_np.dot(da_1d, da_1d)) * inv_n)
    var_b = max(0.0, float(_np.dot(db_1d, db_1d)) * inv_n)
    cov = float(_np.dot(da_1d, db_1d)) * inv_n
    return _ncc_ssim(mean_a, mean_b, var_a, var_b, cov, mad)


def _estimate_roi_shift_np(
    luma_a: Any,
    luma_b: Any,
    x: int,
    y: int,
    w: int,
    h: int,
    max_shift: int,
) -> tuple[int, int]:
    """Tier-2 vectorized NumPy local shift search (2-stage for large tiles)."""
    if max_shift <= 0 or w <= 0 or h <= 0:
        return (0, 0)

    img_h, img_w = luma_a.shape
    valid_shifts = _valid_roi_shifts(img_w, img_h, x, y, w, h, max_shift)
    if not valid_shifts:
        return (0, 0)

    patch_a = luma_a[y : y + h, x : x + w]
    if patch_a.size == 0:
        return (0, 0)

    pa_f32 = patch_a if patch_a.dtype == _np.float32 else patch_a.astype(_np.float32, copy=False)

    s = 4
    if w * h <= 16384 or h < s or w < s:
        best_shift = (0, 0)
        best_mad = float("inf")
        buf = _np.empty_like(pa_f32)
        for dx, dy in valid_shifts:
            pb = luma_b[y + dy : y + dy + h, x + dx : x + dx + w]
            pb_f32 = pb if pb.dtype == _np.float32 else pb.astype(_np.float32, copy=False)
            _np.subtract(pa_f32, pb_f32, out=buf)
            _np.abs(buf, out=buf)
            mad = float(buf.mean(dtype=_np.float64))
            if mad < best_mad:
                best_mad = mad
                best_shift = (dx, dy)
                if mad == 0.0:
                    return best_shift
        return best_shift

    # Stage 1: Exact 4x4 box-sum sweep via separable 4-tap float32 sums
    # (prevents thin-stroke aliasing; sums avoid multiplying the full box grid by 1/16).
    h_s = h // s
    w_s = w // s
    ch = h_s * s
    cw = w_s * s
    pa_sum = (
        pa_f32[:ch, :cw]
        .reshape(h_s, s, w_s, s)
        .sum(axis=(1, 3), dtype=_np.float32)
    )

    min_y = min(y + dy for _, dy in valid_shifts)
    max_y = max(y + dy for _, dy in valid_shifts) + ch
    min_x = min(x + dx for dx, _ in valid_shifts)
    max_x = max(x + dx for dx, _ in valid_shifts) + cw
    sub_b = luma_b[min_y:max_y, min_x:max_x]
    sub_b_f32 = sub_b if sub_b.dtype == _np.float32 else sub_b.astype(_np.float32, copy=False)
    hsum = _np.add(sub_b_f32[:, :-3], sub_b_f32[:, 1:-2])
    hsum += sub_b_f32[:, 2:-1]
    hsum += sub_b_f32[:, 3:]
    box_f32 = _np.add(hsum[:-3, :], hsum[1:-2, :])
    box_f32 += hsum[2:-1, :]
    box_f32 += hsum[3:, :]

    coarse_scores: list[tuple[float, int, int, int]] = []
    coarse_buf = _np.empty_like(pa_sum)
    for idx, (dx, dy) in enumerate(valid_shifts):
        y0 = (y + dy) - min_y
        x0 = (x + dx) - min_x
        _np.subtract(pa_sum, box_f32[y0 : y0 + ch : s, x0 : x0 + cw : s], out=coarse_buf)
        _np.abs(coarse_buf, out=coarse_buf)
        csum = float(coarse_buf.sum(dtype=_np.float32))
        coarse_scores.append((csum, idx, dx, dy))

    coarse_scores.sort(key=lambda item: (item[0], item[1]))
    # Order Stage 2 best-coarse-first to tighten monotonic early-exit bound immediately.
    candidates: list[tuple[int, int, int]] = [
        (item[2], item[3], item[1]) for item in coarse_scores[:6]
    ]
    if (0, 0) in valid_shifts and all((dx, dy) != (0, 0) for dx, dy, _idx in candidates):
        candidates.append((0, 0, valid_shifts.index((0, 0))))

    # Stage 2: exact full-resolution SAD over selected candidates with
    # cache-friendly 32-row strips and exact monotonic early-exit pruning.
    pa_full = _np.ascontiguousarray(pa_f32)
    strip = min(32, h)
    buf = _np.empty((strip, w), dtype=_np.float32)
    best_shift = (0, 0)
    best_sum = float("inf")
    best_idx = 10**9
    for dx, dy, idx in candidates:
        pb = luma_b[y + dy : y + dy + h, x + dx : x + dx + w]
        pb_f32 = pb if pb.dtype == _np.float32 else pb.astype(_np.float32, copy=False)
        running = 0.0
        aborted = False
        for r0 in range(0, h, strip):
            r1 = min(h, r0 + strip)
            b_sl = buf[: r1 - r0]
            _np.subtract(pa_full[r0:r1], pb_f32[r0:r1], out=b_sl)
            _np.abs(b_sl, out=b_sl)
            running += float(b_sl.sum(dtype=_np.float32))
            if running > best_sum:
                aborted = True
                break
        if not aborted and (running < best_sum or (running == best_sum and idx < best_idx)):
            best_sum = running
            best_shift = (dx, dy)
            best_idx = idx
            if running == 0.0:
                return best_shift
    return best_shift


def _rgb_to_luma_pil(rgb: bytes, w: int, h: int) -> Any:
    """Convert raw RGB bytes into a PIL grayscale ('L') image."""
    return _PILImage.frombytes("RGB", (w, h), rgb).convert("L")


def _pil_diff_mad(img_a: Any, img_b: Any) -> float:
    """Compute mean absolute difference in ``[0, 1]`` for equal-size 'L' images."""
    hist = _PILImageChops.difference(img_a, img_b).histogram()
    total_px = sum(hist)
    if total_px == 0:
        return 0.0
    weighted = sum(val * count for val, count in enumerate(hist))
    return weighted / (255.0 * total_px)


def _compute_tile_metrics_pil(
    gray_a: Any,
    gray_b: Any,
    x: int,
    y: int,
    w: int,
    h: int,
) -> tuple[float, float, float]:
    """Fast Pillow fallback tile metrics matching pure-stdlib semantics."""
    if w <= 0 or h <= 0:
        return 0.0, 1.0, 1.0

    box = (x, y, x + w, y + h)
    tile_a = gray_a.crop(box)
    tile_b = gray_b.crop(box)

    mad = _pil_diff_mad(tile_a, tile_b)
    if mad == 0.0:
        return 0.0, 1.0, 1.0

    stat_a = _PILImageStat.Stat(tile_a)
    stat_b = _PILImageStat.Stat(tile_b)
    mean_a = stat_a.mean[0] / 255.0
    mean_b = stat_b.mean[0] / 255.0
    inv_255_sq = 1.0 / (255.0 * 255.0)
    var_a = stat_a.var[0] * inv_255_sq
    var_b = stat_b.var[0] * inv_255_sq

    if w * h <= 4096:
        raw_a = tile_a.tobytes()
        raw_b = tile_b.tobytes()
        n = len(raw_a)
        ma_255 = stat_a.mean[0]
        mb_255 = stat_b.mean[0]
        cov = (
            sum((pa - ma_255) * (pb - mb_255) for pa, pb in zip(raw_a, raw_b)) / n
        ) * inv_255_sq
    else:
        rw = min(w, 64)
        rh = min(h, 64)
        bilinear = getattr(_PILImage, "Resampling", _PILImage).BILINEAR
        raw_a = tile_a.resize((rw, rh), bilinear).tobytes()
        raw_b = tile_b.resize((rw, rh), bilinear).tobytes()
        n = len(raw_a)
        s_ma = sum(raw_a) / n
        s_mb = sum(raw_b) / n
        s_va = (sum((pa - s_ma) ** 2 for pa in raw_a) / n) * inv_255_sq
        s_vb = (sum((pb - s_mb) ** 2 for pb in raw_b) / n) * inv_255_sq
        s_cov = (
            sum((pa - s_ma) * (pb - s_mb) for pa, pb in zip(raw_a, raw_b)) / n
        ) * inv_255_sq
        s_denom = math.sqrt(s_va * s_vb)
        if s_denom < 1e-12:
            cov = 0.0
        else:
            corr = max(-1.0, min(1.0, s_cov / s_denom))
            cov = corr * math.sqrt(var_a * var_b)
    return _ncc_ssim(mean_a, mean_b, var_a, var_b, cov, mad)


def _estimate_roi_shift_pil(
    gray_a: Any,
    gray_b: Any,
    x: int,
    y: int,
    w: int,
    h: int,
    max_shift: int,
) -> tuple[int, int]:
    """Tier-2 Pillow fallback local shift search (2-stage for large tiles)."""
    if max_shift <= 0 or w <= 0 or h <= 0:
        return (0, 0)

    img_w, img_h = gray_a.size
    valid_shifts = _valid_roi_shifts(img_w, img_h, x, y, w, h, max_shift)
    if not valid_shifts:
        return (0, 0)

    tile_a = gray_a.crop((x, y, x + w, y + h))
    if w * h <= 16384:
        best_shift = (0, 0)
        best_mad = float("inf")
        for dx, dy in valid_shifts:
            tile_b = gray_b.crop((x + dx, y + dy, x + dx + w, y + dy + h))
            mad = _pil_diff_mad(tile_a, tile_b)
            if mad < best_mad:
                best_mad = mad
                best_shift = (dx, dy)
        return best_shift

    cw = max(1, w // 4)
    ch = max(1, h // 4)
    bilinear = getattr(_PILImage, "Resampling", _PILImage).BILINEAR
    tile_a_coarse = tile_a.resize((cw, ch), bilinear)
    coarse_scores: list[tuple[float, int, int, int]] = []
    for idx, (dx, dy) in enumerate(valid_shifts):
        tile_b_coarse = gray_b.crop((x + dx, y + dy, x + dx + w, y + dy + h)).resize(
            (cw, ch), bilinear
        )
        cmad = _pil_diff_mad(tile_a_coarse, tile_b_coarse)
        coarse_scores.append((cmad, idx, dx, dy))

    coarse_scores.sort(key=lambda item: (item[0], item[1]))
    top_map: dict[tuple[int, int], int] = {
        (item[2], item[3]): item[1] for item in coarse_scores[:5]
    }
    if (0, 0) in valid_shifts and (0, 0) not in top_map:
        top_map[(0, 0)] = valid_shifts.index((0, 0))
    candidates = [shift for shift, _idx in sorted(top_map.items(), key=lambda kv: kv[1])]

    best_shift = (0, 0)
    best_mad = float("inf")
    for dx, dy in candidates:
        tile_b = gray_b.crop((x + dx, y + dy, x + dx + w, y + dy + h))
        mad = _pil_diff_mad(tile_a, tile_b)
        if mad < best_mad:
            best_mad = mad
            best_shift = (dx, dy)
    return best_shift


# --- VisualPrGate ---


class VisualPrGate:
    """Coarse-to-fine Visual PR Verification Gate (Tier 0 -> 1 -> 2 -> 3)."""

    def __init__(self, config: VisualPrGateConfig | None = None) -> None:
        self.config = config or VisualPrGateConfig()

    def _load_image_rgb(self, source: bytes | str | Path) -> tuple[int, int, bytes, bytes]:
        """Load PNG, PPM, or SVG into ``(width, height, rgb_bytes, raw_bytes)``."""
        raw = _read_raw_bytes(source)
        w, h, rgb = _decode_image_rgb_from_bytes(raw)
        return w, h, rgb, raw

    def format_pr_markdown(self, receipt: VisualPrReceipt) -> str:
        """Render a GitHub PR comment Markdown summary table from a receipt."""
        lines = [
            f"### CUL v2 Visual PR Gate — `{receipt.verdict}` ({receipt.mode})",
            "",
            "| Metric | Value |",
            "| :--- | :--- |",
            f"| Verdict | **{receipt.verdict}** |",
            f"| Baseline SHA-256 | `{receipt.baseline_sha256[:16]}...` |",
            f"| Candidate SHA-256 | `{receipt.candidate_sha256[:16]}...` |",
            f"| Tiles (Total / Pruned) | `{receipt.tiles_total}` / `{receipt.tiles_pruned}` ({receipt.prune_ratio:.1%}) |",
            f"| Mutated Tiles | `{len(receipt.mutated_tiles)}` |",
            f"| Tier 0 Passed | `{receipt.tier0_passed}` |",
            f"| Tier 1 Confidence | `{receipt.tier1_confidence:.3f}` |",
            f"| Tier 3 Escalated | `{receipt.tier3_escalated}` (`${receipt.tier3_cost_usd:.4f}`) |",
            f"| Execution Kind | `{receipt.execution_kind}` |",
            f"| Total Cost | `${receipt.total_cost_usd:.4f}` |",
            f"| Kill-Switch Clear | `{receipt.kill_switch_clear}` |",
            f"| Zero-Stealth Verified | `{receipt.zero_stealth_verified}` |",
        ]
        return "\n".join(lines)

    def _run_tiered_pixel_gate(
        self,
        *,
        w_base: int,
        h_base: int,
        rgb_base: Any,
        raw_base: bytes,
        w_cand: int,
        h_cand: int,
        rgb_cand: Any,
        raw_cand: bytes,
        mode: str,
        target_label: str,
        tier0_passed: bool,
        tier0_findings: list[str],
        dxgi_probe: dict[str, Any] | None = None,
        ask_pack_fn: Callable[..., Any] | None = None,
    ) -> VisualPrReceipt:
        base_sha = hashlib.sha256(raw_base).hexdigest()
        cand_sha = hashlib.sha256(raw_cand).hexdigest()
        ts = datetime.now(timezone.utc).isoformat()
        zero_stealth = _verify_zero_stealth_consent()

        if not _rgb_buffers_equal(rgb_cand, rgb_base) and _is_uniform_rgb(rgb_cand):
            tier0_passed = False
            tier0_findings = list(tier0_findings) + ["blank_frame_collapse:candidate_uniform_frame"]

        if (w_base, h_base) != (w_cand, h_cand):
            findings = list(tier0_findings) + [
                f"dimension_mismatch:{w_base}x{h_base}_vs_{w_cand}x{h_cand}"
            ]
            receipt = VisualPrReceipt(
                verdict="FAIL",
                mode=mode,
                baseline_sha256=base_sha,
                candidate_sha256=cand_sha,
                tier0_passed=False,
                tier0_findings=findings,
                tier1_confidence=0.0,
                kill_switch_clear=True,
                zero_stealth_verified=zero_stealth,
                dxgi_probe=dxgi_probe,
                timestamp_utc=ts,
            )
            receipt.markdown_table = self.format_pr_markdown(receipt)
            return receipt

        # Tier 1: Coarse overlapping tile sweep ($0.00)
        tiles = generate_overlapping_tiles(
            w_base,
            h_base,
            grid=self.config.tile_grid,
            overlap_ratio=self.config.overlap_ratio,
        )
        mutated_tiles: list[TileDiffResult] = []
        tier2_shifts: dict[str, tuple[int, int]] = {}
        dhash_pruned_tiles = 0

        # Optional Rust culd perception_batch_diff fast-path probe (fail-open to local Python/NumPy dHash).
        culd_client = self.config.culd_client
        if culd_client is not None and hasattr(culd_client, "perception_batch_diff"):
            try:
                rgba_cand = _rgb_to_rgba_bytes(rgb_cand, w_cand, h_cand)
                culd_client.perception_batch_diff(
                    surface_id=0,
                    width=w_cand,
                    height=h_cand,
                    pixels_rgba=rgba_cand,
                    tile_size=max(16, min(w_cand, h_cand) // 4) if min(w_cand, h_cand) >= 64 else max(1, min(w_cand, h_cand)),
                    max_hamming=int(self.config.dhash_max_hamming),
                )
            except Exception:
                pass

        if base_sha == cand_sha and _rgb_buffers_equal(rgb_base, rgb_cand):
            # Tier 1 exact SHA-256 fast path: skip per-pixel tile math entirely
            tiles_total = len(tiles)
            tiles_pruned = tiles_total
            dhash_pruned_tiles = tiles_total
            prune_ratio = 1.0
        else:
            tile_results: list[TileDiffResult] = []
            use_np = _np is not None
            use_pil = (not use_np) and (
                _PILImage is not None
                and _PILImageChops is not None
                and _PILImageStat is not None
            )
            luma_full_a: Any = None
            luma_full_b: Any = None
            gray_full_a: Any = None
            gray_full_b: Any = None

            if use_np:
                luma_full_a = _rgb_to_luma_np(rgb_base, w_base, h_base)
                luma_full_b = _rgb_to_luma_np(rgb_cand, w_cand, h_cand)
            elif use_pil:
                gray_full_a = _rgb_to_luma_pil(rgb_base, w_base, h_base)
                gray_full_b = _rgb_to_luma_pil(rgb_cand, w_cand, h_cand)

            for tile_id, tx, ty, tw, th in tiles:
                luma_a_flat: list[float] | None = None
                luma_b_flat: list[float] | None = None
                if use_np:
                    mad, ssim_proxy, ncc = _compute_tile_metrics_np(
                        luma_full_a, luma_full_b, tx, ty, tw, th
                    )
                elif use_pil:
                    mad, ssim_proxy, ncc = _compute_tile_metrics_pil(
                        gray_full_a, gray_full_b, tx, ty, tw, th
                    )
                else:
                    luma_a_flat = _extract_tile_luma(rgb_base, w_base, tx, ty, tw, th)
                    luma_b_flat = _extract_tile_luma(rgb_cand, w_cand, tx, ty, tw, th)
                    mad, ssim_proxy, ncc = _compute_tile_metrics(luma_a_flat, luma_b_flat)

                if mad == 0.0:
                    tile_dhash_hamming = 0
                else:
                    tile_dhash_hamming = _compute_tile_dhash_hamming(
                        use_np=use_np,
                        use_pil=use_pil,
                        luma_full_a=luma_full_a,
                        luma_full_b=luma_full_b,
                        gray_full_a=gray_full_a,
                        gray_full_b=gray_full_b,
                        luma_a_flat=luma_a_flat,
                        luma_b_flat=luma_b_flat,
                        tx=tx,
                        ty=ty,
                        tw=tw,
                        th=th,
                    )

                is_mutated = (
                    mad > self.config.tile_diff_threshold
                    or ssim_proxy < self.config.ssim_min_threshold
                )
                if not is_mutated and tile_dhash_hamming <= self.config.dhash_max_hamming:
                    dhash_pruned_tiles += 1

                shift_px = (0, 0)
                if is_mutated:
                    # Tier 2: Fine ROI shift localization on mutated tile only ($0.00)
                    if use_np:
                        shift_px = _estimate_roi_shift_np(
                            luma_full_a,
                            luma_full_b,
                            tx,
                            ty,
                            tw,
                            th,
                            self.config.roi_shift_tolerance_px,
                        )
                    elif use_pil:
                        shift_px = _estimate_roi_shift_pil(
                            gray_full_a,
                            gray_full_b,
                            tx,
                            ty,
                            tw,
                            th,
                            self.config.roi_shift_tolerance_px,
                        )
                    else:
                        shift_px = _estimate_roi_shift(
                            rgb_base,
                            rgb_cand,
                            w_base,
                            h_base,
                            tx,
                            ty,
                            tw,
                            th,
                            self.config.roi_shift_tolerance_px,
                        )
                    tier2_shifts[tile_id] = shift_px

                td = TileDiffResult(
                    tile_id=tile_id,
                    bbox_px=(tx, ty, tw, th),
                    mean_abs_diff=round(mad, 6),
                    ssim_proxy=round(ssim_proxy, 6),
                    ncc_score=round(ncc, 6),
                    mutated=is_mutated,
                    shift_px=shift_px,
                    dhash_hamming=tile_dhash_hamming,
                )
                tile_results.append(td)
                if is_mutated:
                    mutated_tiles.append(td)

            tiles_total = len(tile_results)
            tiles_pruned = tiles_total - len(mutated_tiles)
            prune_ratio = (tiles_pruned / tiles_total) if tiles_total > 0 else 1.0

        # Tier 1 confidence: 1.0 when all tiles match, lower when ambiguous
        if not mutated_tiles:
            tier1_confidence = 1.0
        else:
            avg_ssim = sum(t.ssim_proxy for t in mutated_tiles) / len(mutated_tiles)
            tier1_confidence = max(0.0, min(1.0, avg_ssim))

        # Tier 3: Budget-gated VLM escalation ONLY when ambiguous & allowed
        tier3_escalated = False
        tier3_cost_usd = 0.0
        if (
            mutated_tiles
            and tier1_confidence < self.config.confidence_threshold
            and self.config.allow_tier3_vlm
            and self.config.paid_budget_usd > 0.0
            and ask_pack_fn is not None
        ):
            budget = VisionSearchBudget(max_cost_usd=self.config.paid_budget_usd)
            pyramid = JevVisualPyramid(ask_pack_fn=ask_pack_fn, default_budget=budget)
            cand_bytes = (
                rgb_cand.tobytes()
                if (_np is not None and isinstance(rgb_cand, _np.ndarray))
                else rgb_cand
            )
            cand_png = (
                raw_cand
                if raw_cand.startswith(_PNG_MAGIC)
                else encode_png_rgb(w_cand, h_cand, cand_bytes)
            )
            if hasattr(pyramid, "escalate_changed_rois"):
                esc_res = pyramid.escalate_changed_rois(
                    cand_png,
                    mutated_tiles,
                    rubric=f"visual regression in {target_label}",
                    paid_budget_usd=self.config.paid_budget_usd,
                    allow_tier3_vlm=self.config.allow_tier3_vlm,
                    confidence_threshold=self.config.confidence_threshold,
                    local_confidence=tier1_confidence,
                )
                if isinstance(esc_res, dict):
                    tier3_cost_usd = float(esc_res.get("cost_usd", 0.0))
                    tier3_escalated = bool(esc_res.get("escalated", False))
                    for f in esc_res.get("findings", []):
                        tier0_findings.append(f"tier3:{f.get('label') or f.get('query', 'defect')}")
                    if esc_res.get("findings"):
                        tier0_passed = False
                else:
                    tier3_cost_usd = float(getattr(esc_res, "estimated_cost_usd", 0.0))
                    tier3_escalated = True
            else:
                esc_res = pyramid.find_target(
                    cand_png,
                    query=f"visual regression in {target_label}",
                )
                tier3_cost_usd = float(getattr(esc_res, "cost_usd_est", None) or getattr(esc_res, "estimated_cost_usd", 0.0) or 0.0)
                tier3_escalated = True

        # Verdict
        if not tier0_passed:
            verdict = "FAIL"
        elif not mutated_tiles:
            verdict = "PASS"
        elif all(
            abs(s[0]) <= self.config.roi_shift_tolerance_px
            and abs(s[1]) <= self.config.roi_shift_tolerance_px
            for s in tier2_shifts.values()
        ) and tier1_confidence >= self.config.confidence_threshold:
            verdict = "WARN"
        else:
            verdict = "FAIL"

        execution_kind = (
            HOSTED_JEV_VISION_EXECUTION_KIND if tier3_escalated else EXECUTION_KIND_LOCAL
        )
        if not tier3_escalated:
            tier3_cost_usd = 0.0

        receipt = VisualPrReceipt(
            verdict=verdict,
            mode=mode,
            baseline_sha256=base_sha,
            candidate_sha256=cand_sha,
            tiles_total=tiles_total,
            tiles_pruned=tiles_pruned,
            prune_ratio=round(prune_ratio, 6),
            mutated_tiles=mutated_tiles,
            tier0_passed=tier0_passed,
            tier0_findings=tier0_findings,
            tier1_confidence=round(tier1_confidence, 6),
            tier2_roi_shifts=tier2_shifts,
            tier3_escalated=tier3_escalated,
            tier3_cost_usd=round(tier3_cost_usd, 6),
            total_cost_usd=round(tier3_cost_usd, 6),
            kill_switch_clear=True,
            zero_stealth_verified=zero_stealth,
            dxgi_probe=dxgi_probe,
            timestamp_utc=ts,
            execution_kind=execution_kind,
            dhash_pruned_tiles=dhash_pruned_tiles,
        )
        receipt.markdown_table = self.format_pr_markdown(receipt)
        return receipt

    def verify_pair(
        self,
        baseline: bytes | str | Path,
        candidate: bytes | str | Path,
        *,
        mode: str = "headless_ci",
        target_label: str = "frame",
        ask_pack_fn: Callable[..., Any] | None = None,
        dxgi_probe: dict[str, Any] | None = None,
    ) -> VisualPrReceipt:
        """Verify a baseline/candidate image pair (PNG, PPM, SVG, or HTML snapshot)."""
        try:
            _assert_kill_switch_clear(self.config.kill_switch_path)
            if mode == "live_dxgi" and (
                dxgi_probe is None
                or not dxgi_probe.get("capture_ok")
                or dxgi_probe.get("kill_switch_engaged") is True
            ):
                receipt = VisualPrReceipt(
                    verdict="FAIL",
                    mode=mode,
                    baseline_sha256="",
                    candidate_sha256="",
                    tier0_passed=False,
                    tier0_findings=["live_dxgi_requires_valid_capture_probe"],
                    tier1_confidence=0.0,
                    kill_switch_clear=dxgi_probe.get("kill_switch_engaged") is not True if dxgi_probe else True,
                    zero_stealth_verified=False,
                    dxgi_probe=dxgi_probe,
                    timestamp_utc=datetime.now(timezone.utc).isoformat(),
                )
                receipt.markdown_table = self.format_pr_markdown(receipt)
                _emit_cul_decision_effect(
                    action="run_visual_pr_gate",
                    consumer_id="fractalpus.ghost_hands.visual_pr_gate.run_visual_pr_gate",
                    activation_mechanism="VisualPrGate.verify_pair",
                    before=f"mode={mode}:target={target_label}",
                    after=f"verdict={receipt.verdict}",
                    receipt_id=f"{mode}:{target_label}",
                    effective=False,
                    detail={"mode": mode, "target_label": target_label, "reason": "invalid_dxgi_probe"},
                )
                return receipt
            raw_b = _read_raw_bytes(baseline)
            raw_c = _read_raw_bytes(candidate)
            if not raw_b.startswith(_PNG_MAGIC) and raw_b[:2] not in (b"P6", b"P3"):
                text_b = raw_b.decode("utf-8", errors="replace")
                text_c = raw_c.decode("utf-8", errors="replace")
                if "<html" in text_b.lower() or "<!doctype html" in text_b.lower() or "<html" in text_c.lower():
                    ok, findings = diff_html_snapshots(text_b, text_c)
                    receipt = VisualPrReceipt(
                        verdict="PASS" if ok else "FAIL",
                        mode=mode,
                        baseline_sha256=hashlib.sha256(raw_b).hexdigest(),
                        candidate_sha256=hashlib.sha256(raw_c).hexdigest(),
                        tier0_passed=ok,
                        tier0_findings=findings,
                        tier1_confidence=1.0 if ok else 0.0,
                        kill_switch_clear=True,
                        zero_stealth_verified=_verify_zero_stealth_consent(),
                        timestamp_utc=datetime.now(timezone.utc).isoformat(),
                    )
                    receipt.markdown_table = self.format_pr_markdown(receipt)
                    _emit_cul_decision_effect(
                        action="run_visual_pr_gate",
                        consumer_id="fractalpus.ghost_hands.visual_pr_gate.run_visual_pr_gate",
                        activation_mechanism="VisualPrGate.verify_pair",
                        before=receipt.baseline_sha256[:16],
                        after=f"verdict={receipt.verdict}:{receipt.candidate_sha256[:16]}",
                        receipt_id=receipt.candidate_sha256[:16] or target_label,
                        effective=receipt.verdict != "FAIL",
                        detail={"mode": mode, "target_label": target_label, "tier0_passed": ok},
                    )
                    return receipt
            w_b, h_b, rgb_b = _decode_image_rgb_fast(raw_b)
            if raw_b == raw_c:
                w_c, h_c, rgb_c = w_b, h_b, rgb_b
            else:
                w_c, h_c, rgb_c = _decode_image_rgb_fast(raw_c)
            tier0_passed = True
            tier0_findings: list[str] = []
            if not raw_c.startswith(_PNG_MAGIC) and not raw_c.startswith(_JPEG_MAGIC) and raw_c[:2] not in (b"P6", b"P3"):
                cand_text = raw_c.decode("utf-8", errors="replace")
                if "<svg" in cand_text.lower():
                    tier0_passed, tier0_findings = check_svg_structural_invariants(cand_text)
            receipt = self._run_tiered_pixel_gate(
                w_base=w_b,
                h_base=h_b,
                rgb_base=rgb_b,
                raw_base=raw_b,
                w_cand=w_c,
                h_cand=h_c,
                rgb_cand=rgb_c,
                raw_cand=raw_c,
                mode=mode,
                target_label=target_label,
                tier0_passed=tier0_passed,
                tier0_findings=tier0_findings,
                ask_pack_fn=ask_pack_fn,
            )
            _emit_cul_decision_effect(
                action="run_visual_pr_gate",
                consumer_id="fractalpus.ghost_hands.visual_pr_gate.run_visual_pr_gate",
                activation_mechanism="VisualPrGate.verify_pair",
                before=receipt.baseline_sha256[:16],
                after=f"verdict={receipt.verdict}:{receipt.candidate_sha256[:16]}",
                receipt_id=receipt.candidate_sha256[:16] or target_label,
                effective=receipt.verdict != "FAIL",
                detail={"mode": mode, "target_label": target_label, "tier0_passed": receipt.tier0_passed},
            )
            return receipt
        except Exception as exc:
            _emit_cul_decision_effect(
                action="run_visual_pr_gate",
                consumer_id="fractalpus.ghost_hands.visual_pr_gate.run_visual_pr_gate",
                activation_mechanism="VisualPrGate.verify_pair",
                before=f"mode={mode}:target={target_label}",
                after=f"error:{type(exc).__name__}",
                receipt_id=f"{mode}:{target_label}",
                effective=False,
                crash_count=1,
                detail={"mode": mode, "target_label": target_label, "error_type": type(exc).__name__},
            )
            raise

    def verify_svg_pair(
        self,
        baseline_svg: str | Path,
        candidate_svg: str | Path,
        *,
        target_label: str = "svg",
    ) -> VisualPrReceipt:
        """Verify an SVG pair with Tier-0 structural invariants + rasterized tile diff."""
        _assert_kill_switch_clear(self.config.kill_switch_path)
        base_text = Path(baseline_svg).read_text(encoding="utf-8") if isinstance(baseline_svg, Path) or (
            isinstance(baseline_svg, str) and "<svg" not in baseline_svg.lower() and Path(baseline_svg).exists()
        ) else str(baseline_svg)
        cand_text = Path(candidate_svg).read_text(encoding="utf-8") if isinstance(candidate_svg, Path) or (
            isinstance(candidate_svg, str) and "<svg" not in candidate_svg.lower() and Path(candidate_svg).exists()
        ) else str(candidate_svg)

        tier0_ok, tier0_findings = check_svg_structural_invariants(cand_text)
        raw_b = base_text.encode("utf-8")
        raw_c = cand_text.encode("utf-8")

        if not tier0_ok:
            receipt = VisualPrReceipt(
                verdict="FAIL",
                mode="headless_ci",
                baseline_sha256=hashlib.sha256(raw_b).hexdigest(),
                candidate_sha256=hashlib.sha256(raw_c).hexdigest(),
                tier0_passed=False,
                tier0_findings=tier0_findings,
                tier1_confidence=0.0,
                kill_switch_clear=True,
                zero_stealth_verified=_verify_zero_stealth_consent(),
                timestamp_utc=datetime.now(timezone.utc).isoformat(),
            )
            receipt.markdown_table = self.format_pr_markdown(receipt)
            return receipt

        w_b, h_b, rgb_b = rasterize_svg_to_rgb(base_text)
        w_c, h_c, rgb_c = rasterize_svg_to_rgb(cand_text)
        return self._run_tiered_pixel_gate(
            w_base=w_b,
            h_base=h_b,
            rgb_base=rgb_b,
            raw_base=raw_b,
            w_cand=w_c,
            h_cand=h_c,
            rgb_cand=rgb_c,
            raw_cand=raw_c,
            mode="headless_ci",
            target_label=target_label,
            tier0_passed=True,
            tier0_findings=[],
        )

    def verify_live_dxgi(
        self,
        baseline_png: bytes | str | Path,
        *,
        hwnd: str | None = None,
        cul_cli_bin: str | Path | None = None,
        screenshot_out: str | Path | None = None,
    ) -> VisualPrReceipt:
        """Capture live owned-window frame via Rust DXGI ``cul_cli`` and verify."""
        _assert_kill_switch_clear(self.config.kill_switch_path)
        consent_ok = _verify_zero_stealth_consent()
        raw_b = _read_raw_bytes(baseline_png)
        base_sha = hashlib.sha256(raw_b).hexdigest()
        if not consent_ok:
            receipt = VisualPrReceipt(
                verdict="FAIL",
                mode="live_dxgi",
                baseline_sha256=base_sha,
                candidate_sha256="",
                tier0_passed=False,
                tier0_findings=["zero_stealth_consent_denied"],
                tier1_confidence=0.0,
                kill_switch_clear=True,
                zero_stealth_verified=False,
                timestamp_utc=datetime.now(timezone.utc).isoformat(),
            )
            receipt.markdown_table = self.format_pr_markdown(receipt)
            return receipt

        if screenshot_out is not None:
            screenshot_out = validate_private_capture_path(screenshot_out)

        probe = probe_rust_dxgi_cul(
            cul_bin_path=cul_cli_bin or self.config.cul_cli_bin,
            hwnd=hwnd or self.config.hwnd,
            screenshot_path=screenshot_out,
        )

        if (
            not probe.get("capture_ok")
            or probe.get("kill_switch_engaged") is True
            or probe.get("screenshot_fresh") is False
            or screenshot_out is None
            or not Path(screenshot_out).exists()
        ):
            receipt = VisualPrReceipt(
                verdict="FAIL",
                mode="live_dxgi",
                baseline_sha256=base_sha,
                candidate_sha256="",
                tier0_passed=False,
                tier0_findings=[f"dxgi_capture_unavailable:{probe.get('reason', 'capture_failed')}"],
                tier1_confidence=0.0,
                kill_switch_clear=True,
                zero_stealth_verified=_verify_zero_stealth_consent(),
                dxgi_probe=probe,
                timestamp_utc=datetime.now(timezone.utc).isoformat(),
            )
            receipt.markdown_table = self.format_pr_markdown(receipt)
            return receipt

        w_b, h_b, rgb_b, _ = self._load_image_rgb(raw_b)
        w_c, h_c, rgb_c, raw_c = self._load_image_rgb(Path(screenshot_out))
        return self._run_tiered_pixel_gate(
            w_base=w_b,
            h_base=h_b,
            rgb_base=rgb_b,
            raw_base=raw_b,
            w_cand=w_c,
            h_cand=h_c,
            rgb_cand=rgb_c,
            raw_cand=raw_c,
            mode="live_dxgi",
            target_label="live_dxgi",
            tier0_passed=True,
            tier0_findings=[],
            dxgi_probe=probe,
        )


def _load_image_rgb_any(source: bytes | str | Path) -> tuple[int, int, bytes, bytes]:
    """Load PNG, PPM, or SVG into ``(width, height, rgb_bytes, raw_bytes)``."""
    raw = _read_raw_bytes(source)
    w, h, rgb = _decode_image_rgb_from_bytes(raw)
    return w, h, rgb, raw


def compute_image_diff_metrics(
    baseline: bytes | str | Path,
    candidate: bytes | str | Path,
    *,
    tile_grid: tuple[int, int] | None = None,
    overlap_ratio: float = 0.20,
    tile_diff_threshold: float = 0.02,
    ssim_min_threshold: float = 0.92,
    dhash_max_hamming: int = 4,
) -> dict[str, Any]:
    """Compute SHA-256, 64-bit dHash, and overlapping tile-grid perceptual diff metrics."""
    try:
        raw_b = _read_raw_bytes(baseline)
        raw_c = _read_raw_bytes(candidate)
        w_b, h_b, rgb_b = _decode_image_rgb_fast(raw_b)
        if raw_b == raw_c:
            w_c, h_c, rgb_c = w_b, h_b, rgb_b
        else:
            w_c, h_c, rgb_c = _decode_image_rgb_fast(raw_c)
    except Exception as exc:
        _emit_cul_decision_effect(
            action="compute_image_diff_metrics",
            consumer_id="fractalpus.ghost_hands.visual_pr_gate.verify_r7_before_after",
            activation_mechanism="compute_image_diff_metrics",
            before="image_pair",
            after=f"error:{type(exc).__name__}",
            receipt_id=type(exc).__name__,
            effective=False,
            crash_count=1,
            detail={"error_type": type(exc).__name__},
        )
        raise

    base_sha = hashlib.sha256(raw_b).hexdigest()
    cand_sha = hashlib.sha256(raw_c).hexdigest()
    exact_match = base_sha == cand_sha

    if raw_b.startswith(_PNG_MAGIC):
        base_png = raw_b
    else:
        b_bytes = (
            rgb_b.tobytes()
            if (_np is not None and isinstance(rgb_b, _np.ndarray))
            else rgb_b
        )
        base_png = encode_png_rgb(w_b, h_b, b_bytes)
    if raw_c.startswith(_PNG_MAGIC):
        cand_png = raw_c
    else:
        c_bytes = (
            rgb_c.tobytes()
            if (_np is not None and isinstance(rgb_c, _np.ndarray))
            else rgb_c
        )
        cand_png = encode_png_rgb(w_c, h_c, c_bytes)

    baseline_dhash: str | None = None
    candidate_dhash: str | None = None
    dhash_hamming: int | None = None
    try:
        baseline_dhash = compute_dhash_64(base_png)
        candidate_dhash = compute_dhash_64(cand_png)
        dhash_hamming = dhash_hamming_distance(baseline_dhash, candidate_dhash)
    except (ValueError, OSError):
        baseline_dhash = None
        candidate_dhash = None
        dhash_hamming = None

    dimension_mismatch = (w_b, h_b) != (w_c, h_c)
    blank_frame_collapse = (not _rgb_buffers_equal(rgb_c, rgb_b)) and _is_uniform_rgb(rgb_c)

    def _finish(
        *,
        short_circuited: bool,
        reason: str,
        tiles_total: int,
        tiles_pruned: int,
        mutated: int,
        mean_abs_diff: float,
        min_ssim: float,
        min_ncc: float,
        detail_extra: dict[str, Any],
    ) -> dict[str, Any]:
        metrics = {
            "baseline_sha256": base_sha,
            "candidate_sha256": cand_sha,
            "exact_match": exact_match,
            "baseline_dhash": baseline_dhash,
            "candidate_dhash": candidate_dhash,
            "dhash_hamming": dhash_hamming,
            "short_circuited": short_circuited,
            "short_circuit_reason": reason,
            "blank_frame_collapse": blank_frame_collapse,
            "dimension_mismatch": dimension_mismatch,
            "tiles_total": tiles_total,
            "tiles_pruned": tiles_pruned,
            "mutated_tiles_count": mutated,
            "mean_abs_diff": round(mean_abs_diff, 6),
            "min_ssim_proxy": round(min_ssim, 6),
            "min_ncc_score": round(min_ncc, 6),
        }
        _emit_cul_decision_effect(
            action="compute_image_diff_metrics",
            consumer_id="fractalpus.ghost_hands.visual_pr_gate.verify_r7_before_after",
            activation_mechanism="compute_image_diff_metrics",
            before=base_sha[:16],
            after=f"{reason}:{cand_sha[:16]}" if short_circuited or dimension_mismatch else f"{reason}:mutated={mutated}",
            receipt_id=cand_sha[:16],
            effective=True,
            detail={"short_circuit_reason": reason, **detail_extra},
        )
        return metrics

    if dimension_mismatch:
        return _finish(short_circuited=False, reason="dimension_mismatch", tiles_total=0, tiles_pruned=0, mutated=0, mean_abs_diff=1.0, min_ssim=0.0, min_ncc=0.0, detail_extra={"dimension_mismatch": True})

    tiles = generate_overlapping_tiles(w_b, h_b, grid=tile_grid, overlap_ratio=overlap_ratio)
    tiles_total = len(tiles)

    if exact_match and not blank_frame_collapse:
        return _finish(short_circuited=True, reason="exact_sha256_match", tiles_total=tiles_total, tiles_pruned=tiles_total, mutated=0, mean_abs_diff=0.0, min_ssim=1.0, min_ncc=1.0, detail_extra={"tiles_total": tiles_total})

    if not blank_frame_collapse and dhash_hamming is not None and dhash_hamming <= dhash_max_hamming:
        return _finish(short_circuited=True, reason="dhash_near_match", tiles_total=tiles_total, tiles_pruned=tiles_total, mutated=0, mean_abs_diff=0.0, min_ssim=1.0, min_ncc=1.0, detail_extra={"tiles_total": tiles_total})

    mutated_tiles_count = 0
    mad_sum, min_ssim, min_ncc = 0.0, 1.0, 1.0
    use_np = _np is not None
    use_pil = (not use_np) and (_PILImage is not None and _PILImageChops is not None and _PILImageStat is not None)
    luma_full_a = _rgb_to_luma_np(rgb_b, w_b, h_b) if use_np else None
    luma_full_b = _rgb_to_luma_np(rgb_c, w_c, h_c) if use_np else None
    gray_full_a = _rgb_to_luma_pil(rgb_b, w_b, h_b) if use_pil else None
    gray_full_b = _rgb_to_luma_pil(rgb_c, w_c, h_c) if use_pil else None

    for _tile_id, tx, ty, tw, th in tiles:
        if use_np:
            mad, ssim_proxy, ncc = _compute_tile_metrics_np(luma_full_a, luma_full_b, tx, ty, tw, th)
        elif use_pil:
            mad, ssim_proxy, ncc = _compute_tile_metrics_pil(gray_full_a, gray_full_b, tx, ty, tw, th)
        else:
            mad, ssim_proxy, ncc = _compute_tile_metrics(
                _extract_tile_luma(rgb_b, w_b, tx, ty, tw, th),
                _extract_tile_luma(rgb_c, w_c, tx, ty, tw, th),
            )
        mad_sum += mad
        if ssim_proxy < min_ssim:
            min_ssim = ssim_proxy
        if ncc < min_ncc:
            min_ncc = ncc
        if mad > tile_diff_threshold or ssim_proxy < ssim_min_threshold:
            mutated_tiles_count += 1

    mean_abs_diff = (mad_sum / tiles_total) if tiles_total > 0 else 0.0
    reason = "blank_frame_collapse" if blank_frame_collapse else "frame_changed"
    return _finish(
        short_circuited=False,
        reason=reason,
        tiles_total=tiles_total,
        tiles_pruned=tiles_total - mutated_tiles_count,
        mutated=mutated_tiles_count,
        mean_abs_diff=mean_abs_diff,
        min_ssim=min_ssim,
        min_ncc=min_ncc,
        detail_extra={"mutated_tiles_count": mutated_tiles_count},
    )


@dataclass
class R7OracleResult:
    """Result of an R7 before/after visual diff oracle evaluation."""

    verdict: str
    reason: str
    provenance_verified: bool
    before_sha256: str
    after_sha256: str
    before_call_id: str | None
    after_call_id: str | None
    parent_event_id: str | None
    diff_metrics: dict[str, Any]
    outcome_emitted: bool
    outcome_path: str | None
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize oracle result to a JSON-compatible dictionary."""
        return asdict(self)


def append_jev_outcome(
    record: dict[str, Any],
    *,
    outcomes_path: str | Path = ".ops/jev_outcomes.jsonl",
) -> Path:
    """Safely append a single JSONL outcome record with cross-platform file locking."""
    target = Path(outcomes_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(target.name + ".lock")
    payload = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")

    with open(lock_path, "a+b") as lock_file:
        if os.name == "nt":
            lock_file.seek(0)
            if lock_file.tell() == 0:
                lock_file.write(b"0")
                lock_file.flush()
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            try:
                with open(target, "ab") as out_file:
                    out_file.write(payload)
                    out_file.flush()
                    os.fsync(out_file.fileno())
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                with open(target, "ab") as out_file:
                    out_file.write(payload)
                    out_file.flush()
                    os.fsync(out_file.fileno())
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    return target


def _collect_digests(value: Any, out: set[str]) -> None:
    if isinstance(value, str):
        s = value.strip().lower()
        if s:
            out.add(s)
    elif isinstance(value, dict):
        for v in value.values():
            _collect_digests(v, out)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            _collect_digests(item, out)


def _get_receipt_attr(receipt: Any, key: str) -> Any:
    if receipt is None:
        return None
    if isinstance(receipt, dict):
        return receipt.get(key)
    return getattr(receipt, key, None)


def _extract_receipt_fields(receipt: Any) -> tuple[str | None, str | None, set[str], bool | None]:
    """Extract ``(call_id, parent_event_id, frame_sha256s, defect_present)`` from a receipt."""
    if receipt is None:
        return None, None, set(), None

    raw_call_id = _get_receipt_attr(receipt, "call_id")
    call_id = str(raw_call_id).strip() if isinstance(raw_call_id, str) and raw_call_id.strip() else None

    raw_parent = _get_receipt_attr(receipt, "parent_event_id")
    parent_event_id = str(raw_parent).strip() if isinstance(raw_parent, str) and raw_parent.strip() else None

    digests: set[str] = set()
    for dkey in ("image_digests", "image_sha256", "sha256", "frame_sha256"):
        _collect_digests(_get_receipt_attr(receipt, dkey), digests)

    defect_present: bool | None = None
    raw_defect = _get_receipt_attr(receipt, "defect_present")
    if isinstance(raw_defect, bool):
        defect_present = raw_defect
    else:
        raw_verdict = _get_receipt_attr(receipt, "verdict")
        if isinstance(raw_verdict, str):
            v = raw_verdict.strip().upper()
            if v in {"FAIL", "REGRESSED", "DEFECT"}:
                defect_present = True
            elif v in {"PASS", "FIXED", "CLEAN"}:
                defect_present = False
        if defect_present is None:
            raw_score = _get_receipt_attr(receipt, "score")
            if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
                defect_present = float(raw_score) >= 0.5
        if defect_present is None:
            raw_answer = _get_receipt_attr(receipt, "answer")
            if isinstance(raw_answer, bool):
                defect_present = raw_answer
            elif isinstance(raw_answer, (int, float)):
                defect_present = float(raw_answer) >= 0.5
            elif isinstance(raw_answer, str):
                a = raw_answer.strip().upper()
                if a in {"FAIL", "REGRESSED", "DEFECT", "YES", "TRUE"}:
                    defect_present = True
                elif a in {"PASS", "FIXED", "CLEAN", "NO", "FALSE"}:
                    defect_present = False

    return call_id, parent_event_id, digests, defect_present


def verify_r7_before_after(
    before_frame: bytes | str | Path,
    after_frame: bytes | str | Path,
    *,
    before_receipt: Any = None,
    after_receipt: Any = None,
    before_call_id: str | None = None,
    after_call_id: str | None = None,
    parent_event_id: str | None = None,
    expected_before_sha256: str | None = None,
    expected_after_sha256: str | None = None,
    defect_before: bool = True,
    ask_pack_fn: Callable[..., Any] | None = None,
    config: VisualPrGateConfig | None = None,
    outcomes_path: str | Path = ".ops/jev_outcomes.jsonl",
    emit_outcome: bool = True,
    caller_scope: str = "cul.visual_pr_gate",
) -> R7OracleResult:
    """Verify a before/after visual frame pair with fail-closed R7 provenance checks."""
    del ask_pack_fn
    cfg = config or VisualPrGateConfig()
    ts = datetime.now(timezone.utc).isoformat()

    raw_before = _read_raw_bytes(before_frame)
    raw_after = _read_raw_bytes(after_frame)
    before_sha = hashlib.sha256(raw_before).hexdigest()
    after_sha = hashlib.sha256(raw_after).hexdigest()

    r_b_call_id, _r_b_parent, r_b_digests, _r_b_defect = _extract_receipt_fields(before_receipt)
    r_a_call_id, r_a_parent, r_a_digests, r_a_defect = _extract_receipt_fields(after_receipt)

    effective_before_call_id = (
        before_call_id.strip()
        if isinstance(before_call_id, str) and before_call_id.strip()
        else r_b_call_id
    )
    effective_after_call_id = (
        after_call_id.strip()
        if isinstance(after_call_id, str) and after_call_id.strip()
        else r_a_call_id
    )
    effective_parent_event_id = (
        parent_event_id.strip()
        if isinstance(parent_event_id, str) and parent_event_id.strip()
        else r_a_parent
    )

    exp_before = (
        expected_before_sha256.strip().lower()
        if isinstance(expected_before_sha256, str) and expected_before_sha256.strip()
        else None
    )
    exp_after = (
        expected_after_sha256.strip().lower()
        if isinstance(expected_after_sha256, str) and expected_after_sha256.strip()
        else None
    )

    before_digest_present = bool(r_b_digests) or exp_before is not None
    before_digest_ok = before_digest_present
    if exp_before is not None and exp_before != before_sha:
        before_digest_ok = False
    if r_b_digests and before_sha not in r_b_digests:
        before_digest_ok = False

    after_digest_present = bool(r_a_digests) or exp_after is not None
    after_digest_ok = after_digest_present
    if exp_after is not None and exp_after != after_sha:
        after_digest_ok = False
    if r_a_digests and after_sha not in r_a_digests:
        after_digest_ok = False

    provenance_verified = bool(
        effective_before_call_id
        and effective_after_call_id
        and effective_parent_event_id
        and effective_parent_event_id == effective_before_call_id
        and before_digest_ok
        and after_digest_ok
    )

    diff_metrics = compute_image_diff_metrics(
        raw_before,
        raw_after,
        tile_grid=cfg.tile_grid,
        overlap_ratio=cfg.overlap_ratio,
        tile_diff_threshold=cfg.tile_diff_threshold,
        ssim_min_threshold=cfg.ssim_min_threshold,
    )

    def _r7(
        verdict: str,
        reason: str,
        *,
        prov_ok: bool = True,
        effective: bool = False,
        outcome_emitted: bool = False,
        outcome_path_str: str | None = None,
        extra_detail: dict[str, Any] | None = None,
    ) -> R7OracleResult:
        detail = {"verdict": verdict, "reason": reason, **(extra_detail or {})}
        _emit_cul_decision_effect(
            action="verify_r7_before_after",
            consumer_id=caller_scope,
            activation_mechanism="verify_r7_before_after",
            before=before_sha[:16],
            after=f"{verdict}:{reason}:{after_sha[:16]}",
            receipt_id=effective_after_call_id or after_sha[:16],
            effective=effective,
            detail=detail,
        )
        return R7OracleResult(
            verdict=verdict,
            reason=reason,
            provenance_verified=prov_ok,
            before_sha256=before_sha,
            after_sha256=after_sha,
            before_call_id=effective_before_call_id,
            after_call_id=effective_after_call_id,
            parent_event_id=effective_parent_event_id,
            diff_metrics=diff_metrics,
            outcome_emitted=outcome_emitted,
            outcome_path=outcome_path_str,
            timestamp_utc=ts,
        )

    if not provenance_verified:
        return _r7("UNRESOLVED", "unverified_provenance", prov_ok=False)

    # Clean-pair negative control (NC-P4-03)
    if (
        not defect_before
        and not diff_metrics["blank_frame_collapse"]
        and not diff_metrics["dimension_mismatch"]
        and (diff_metrics["short_circuited"] or diff_metrics["mutated_tiles_count"] == 0)
    ):
        return _r7("UNRESOLVED", "clean_pair_no_defect")

    if diff_metrics["blank_frame_collapse"]:
        return _r7("REGRESSED", "blank_frame_collapse")

    if diff_metrics["dimension_mismatch"]:
        return _r7("REGRESSED", "dimension_mismatch")

    if r_a_defect is True:
        return _r7("REGRESSED", "defect_persists_or_regressed")

    if defect_before and diff_metrics["short_circuited"]:
        return _r7("UNRESOLVED", "no_visual_change")

    if defect_before and not diff_metrics["short_circuited"] and r_a_defect is False:
        outcome_emitted = False
        outcome_path_str: str | None = None
        if emit_outcome and provenance_verified:
            record = {
                "schema_version": SEMVER_3_0_0,
                "event_type": "outcome",
                "label_type": "defect_confirmed_fixed",
                "y_true": 1,
                "caller_scope": caller_scope,
                "call_id": effective_before_call_id,
                "after_call_id": effective_after_call_id,
                "parent_event_id": effective_before_call_id,
                "before_sha256": before_sha,
                "after_sha256": after_sha,
                "verdict": "FIXED",
                "timestamp_utc": ts,
            }
            written_path = append_jev_outcome(record, outcomes_path=outcomes_path)
            outcome_emitted = True
            outcome_path_str = str(written_path)
        return _r7(
            "FIXED",
            "defect_confirmed_fixed",
            effective=True,
            outcome_emitted=outcome_emitted,
            outcome_path_str=outcome_path_str,
            extra_detail={"outcome_emitted": outcome_emitted},
        )

    return _r7("UNRESOLVED", "awaiting_pass2_confirmation")


def format_visual_gate_error(
    exc: BaseException,
    *,
    context: str | None = None,
) -> dict[str, Any]:
    """Format an exception from the visual PR gate into a deterministic error dict."""
    if isinstance(exc, FileNotFoundError):
        code = "file_not_found"
    elif isinstance(exc, PermissionError):
        code = "permission_denied"
    elif isinstance(exc, OSError):
        code = "os_error"
    elif isinstance(exc, ValueError):
        code = "invalid_input"
    elif isinstance(exc, KillSwitchError):
        code = "kill_switch"
    elif isinstance(exc, BlockedOriginError):
        code = "blocked_origin"
    else:
        code = "runtime_error"

    payload: dict[str, Any] = {
        "ok": False,
        "verdict": "FAIL",
        "error": code,
        "detail": str(exc),
    }
    filename = getattr(exc, "filename", None)
    if filename is not None:
        payload["path"] = str(filename)
    if context is not None:
        payload["context"] = context
    return payload


def run_visual_pr_gate(
    baseline: bytes | str | Path,
    candidate: bytes | str | Path,
    *,
    config: VisualPrGateConfig | None = None,
    mode: str = "headless_ci",
    target_label: str = "frame",
    ask_pack_fn: Callable[..., Any] | None = None,
) -> VisualPrReceipt:
    """Convenience entry point for running :class:`VisualPrGate`."""
    gate = VisualPrGate(config=config)
    return gate.verify_pair(
        baseline,
        candidate,
        mode=mode,
        target_label=target_label,
        ask_pack_fn=ask_pack_fn,
    )


def run_visual_pr_gate_safe(
    baseline: bytes | str | Path,
    candidate: bytes | str | Path,
    *,
    config: VisualPrGateConfig | None = None,
    mode: str = "headless_ci",
    target_label: str = "frame",
    ask_pack_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run :func:`run_visual_pr_gate` and return a deterministic JSON-safe dict.

    Input/filesystem errors are translated via :func:`format_visual_gate_error`.
    Safety exceptions (``KillSwitchError``, ``BlockedOriginError``) propagate
    fail-closed.
    """
    try:
        receipt = run_visual_pr_gate(
            baseline,
            candidate,
            config=config,
            mode=mode,
            target_label=target_label,
            ask_pack_fn=ask_pack_fn,
        )
    except (FileNotFoundError, PermissionError, OSError, ValueError) as exc:
        return format_visual_gate_error(exc, context=target_label)
    return {"ok": receipt.verdict != "FAIL", **receipt.to_dict()}


def run_cli_visual_qa(
    *,
    target: str,
    out_path: str | Path | None = None,
    db_path: str | Path | None = None,
    trace_path: str | Path | None = None,
    cul_bin: str | Path | None = None,
    vision_mode: str = "jev-pyramid",
    kill_switch_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Run the v3 Visual-QA pipeline against a local file or loopback URL."""
    from fractalpus.ghost_hands.visual_qa_runner import run_visual_qa

    return run_visual_qa(
        target=target,
        out_path=out_path,
        db_path=db_path,
        trace_path=trace_path,
        cul_bin=cul_bin,
        vision_mode=vision_mode,
        kill_switch_path=kill_switch_path,
        repo_root=repo_root,
    )


def run_cli_auto_pr_visual_reflex(
    *,
    repo_root: str | Path = ".",
    base_ref: str = "origin/main",
    head_ref: str = "HEAD",
    explicit_files: list[str] | tuple[str, ...] | None = None,
    live: bool | None = None,
    offline: bool = False,
    screenshots_dir: str | Path | None = None,
    outcomes_path: str | Path | None = None,
    receipts_path: str | Path | None = None,
    model: str = HOSTED_JEV_MODEL_ID,
    strict: bool = False,
    ask_pack_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run the Auto-CUL Visual PR Gate + optional Jev-1.16.0 vision reflex."""
    if screenshots_dir is not None:
        screenshots_dir = validate_private_output_dir(
            screenshots_dir,
            repo_root=repo_root if (Path(repo_root) / ".git").exists() else None,
        )

    from fractalpus.ghost_hands.auto_pr_visual_reflex import run_auto_pr_visual_reflex

    return run_auto_pr_visual_reflex(
        repo_root=repo_root,
        base_ref=base_ref,
        head_ref=head_ref,
        explicit_files=explicit_files,
        live=live,
        offline=offline,
        screenshots_dir=screenshots_dir,
        outcomes_path=outcomes_path,
        receipts_path=receipts_path,
        model=model,
        strict=strict,
        ask_pack_fn=ask_pack_fn,
    )

# --- Parallel 2-Tab A/B Diff Runner ---

SCHEMA_VERSION = "fractalpus.ghost_hands.ab_diff.v1"

_ALLOWED_TOP_LEVEL_KEYS = frozenset({"assertions"})
_ALLOWED_ASSERTION_KEYS = frozenset(
    {"id", "expected_verdict", "expected", "description", "check", "notes"}
)
_ALLOWED_CHECK_NAMES = frozenset(
    {
        "visibility",
        "dom_state",
        "screenshot",
        "console_errors",
        "network_errors",
        "focus_preservation",
    }
)
_SUPPORTED_JOURNEY_ACTIONS = frozenset({"wait_ready", "click", "type", "eval", "wait"})


def _no_duplicate_keys_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key {key!r} is not allowed")
        obj[key] = value
    return obj


def _extract_session_errors(events: Sequence[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """Extract (console_errors, network_errors) from CDP event dicts for one session."""
    console_errors: list[str] = []
    network_errors: list[str] = []
    for evt in events:
        method = evt.get("method")
        params = evt.get("params") if isinstance(evt.get("params"), dict) else {}
        if method == "Runtime.consoleAPICalled":
            if params.get("type") == "error":
                args = params.get("args") or []
                parts = [
                    str(a.get("value") if "value" in a else a.get("description", ""))
                    for a in args
                    if isinstance(a, dict)
                ]
                msg = " ".join(p for p in parts if p).strip() or "console.error"
                console_errors.append(msg)
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") if isinstance(params.get("exceptionDetails"), dict) else {}
            exc = details.get("exception") if isinstance(details.get("exception"), dict) else {}
            desc = str(exc.get("description") or details.get("text") or "Runtime.exceptionThrown")
            console_errors.append(desc)
        elif method == "Log.entryAdded":
            entry = params.get("entry") if isinstance(params.get("entry"), dict) else {}
            if entry.get("level") == "error":
                console_errors.append(str(entry.get("text") or "Log.entryAdded error"))
        elif method == "Network.loadingFailed":
            err_text = str(params.get("errorText") or "loadingFailed")
            network_errors.append(f"loadingFailed: {err_text}")
        elif method == "Network.responseReceived":
            resp = params.get("response") if isinstance(params.get("response"), dict) else {}
            status = resp.get("status")
            if isinstance(status, (int, float)) and status >= 400:
                resp_url = str(resp.get("url") or "")
                network_errors.append(f"HTTP {int(status)}: {resp_url}")
    return console_errors, network_errors

DEFAULT_JOURNEY: list[dict[str, Any]] = [{"action": "wait_ready"}]

_VISIBILITY_JS = r"""(() => {
  const isVisible = (el) => {
    if (!el || el.nodeType !== 1) return false;
    let cur = el;
    while (cur && cur.nodeType === 1) {
      const style = window.getComputedStyle(cur);
      if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse') {
        return false;
      }
      if (parseFloat(style.opacity || '1') === 0) {
        return false;
      }
      cur = cur.parentElement;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };
  const body = document.body;
  const bodyRect = body ? body.getBoundingClientRect() : { width: 0, height: 0 };
  const bodyVisible = isVisible(body);
  const candidates = Array.from(document.querySelectorAll('button, a, input, select, textarea, [role="button"], h1, h2, h3, main'));
  const visibleCount = candidates.filter(isVisible).length;
  const hiddenCount = candidates.length - visibleCount;
  return {
    body_visible: bodyVisible,
    body_width: bodyRect.width,
    body_height: bodyRect.height,
    interactive_total: candidates.length,
    interactive_visible: visibleCount,
    interactive_hidden: hiddenCount,
  };
})()"""

_DOM_STATE_JS = r"""(() => {
  const body = document.body;
  const text = body ? (body.innerText || '') : '';
  return {
    ready_state: document.readyState || '',
    title: document.title || '',
    url: window.location.href || '',
    text_length: text.length,
    text_preview: text.slice(0, 200),
    element_count: document.querySelectorAll('*').length,
  };
})()"""


def _normalize_verdict(raw: Any, *, entry_id: str, key_name: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(
            f"Assertion {entry_id!r} key {key_name!r} must be a string "
            f"('PASS', 'FAIL', 'pass', or 'defect'), got {type(raw).__name__}"
        )
    token = raw.strip()
    lower = token.lower()
    if lower == "pass":
        return "PASS"
    if lower in ("fail", "defect"):
        return "FAIL"
    raise ValueError(
        f"Assertion {entry_id!r} has invalid {key_name!r} value {raw!r}; "
        "expected 'PASS'/'FAIL' (or 'pass'/'defect')"
    )


def load_blind_assertions(path: Path) -> dict[str, Any]:
    """Load and strictly validate a blind CoS assertion JSON file.

    Fails closed with a descriptive ``ValueError`` if the file is empty,
    invalid JSON, has unexpected keys, duplicate IDs, or ambiguous verdict keys.
    """
    raw_text = Path(path).read_text(encoding="utf-8")
    if not raw_text.strip():
        raise ValueError(f"Blind assertions file is empty: {path}")
    try:
        data = json.loads(raw_text, object_pairs_hook=_no_duplicate_keys_hook)
    except ValueError as exc:
        raise ValueError(f"Invalid JSON in blind assertions file {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(
            f"Blind assertions file {path} must contain a top-level JSON object, "
            f"got {type(data).__name__}"
        )

    received_top = sorted(data.keys())
    unknown_top = sorted(set(data.keys()) - _ALLOWED_TOP_LEVEL_KEYS)
    if unknown_top:
        raise ValueError(
            f"Unexpected top-level keys in blind assertions file {path}: "
            f"expected {sorted(_ALLOWED_TOP_LEVEL_KEYS)}, received {received_top} "
            f"(unknown: {unknown_top})"
        )

    if "assertions" not in data:
        raise ValueError(
            f"Missing required top-level key 'assertions' in {path}: "
            f"expected {sorted(_ALLOWED_TOP_LEVEL_KEYS)}, received {received_top}"
        )

    entries = data["assertions"]
    if not isinstance(entries, list):
        raise ValueError(
            f"Top-level 'assertions' in {path} must be a list, got {type(entries).__name__}"
        )
    if not entries:
        raise ValueError(f"Top-level 'assertions' list in {path} must not be empty")

    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(
                f"Assertion entry at index {idx} in {path} must be an object, "
                f"got {type(entry).__name__}"
            )
        received_keys = sorted(entry.keys())
        unknown_keys = sorted(set(entry.keys()) - _ALLOWED_ASSERTION_KEYS)
        if unknown_keys:
            raise ValueError(
                f"Unexpected keys in assertion entry {idx} of {path}: "
                f"expected subset of {sorted(_ALLOWED_ASSERTION_KEYS)}, "
                f"received {received_keys} (unknown: {unknown_keys})"
            )

        entry_id = entry.get("id")
        if not isinstance(entry_id, str) or not entry_id.strip():
            raise ValueError(
                f"Assertion entry {idx} in {path} must have a non-empty string 'id'"
            )
        clean_id = entry_id.strip()
        if clean_id in seen_ids:
            raise ValueError(f"Duplicate assertion id {clean_id!r} in {path}")
        seen_ids.add(clean_id)

        has_expected_verdict = "expected_verdict" in entry
        has_expected = "expected" in entry
        if has_expected_verdict and has_expected:
            raise ValueError(
                f"Assertion {clean_id!r} in {path} specifies both 'expected_verdict' "
                "and 'expected'; provide only one to avoid ambiguity"
            )
        if not has_expected_verdict and not has_expected:
            raise ValueError(
                f"Assertion {clean_id!r} in {path} must include 'expected_verdict' "
                f"(or alias 'expected'); received keys {received_keys}"
            )

        key_name = "expected_verdict" if has_expected_verdict else "expected"
        verdict = _normalize_verdict(entry[key_name], entry_id=clean_id, key_name=key_name)

        norm_entry: dict[str, Any] = {
            "id": clean_id,
            "expected_verdict": verdict,
        }
        for opt_key in ("description", "check", "notes"):
            if opt_key in entry and entry[opt_key] is not None:
                val = entry[opt_key]
                if not isinstance(val, str):
                    raise ValueError(
                        f"Assertion {clean_id!r} in {path} key {opt_key!r} must be a string, "
                        f"got {type(val).__name__}"
                    )
                if opt_key == "check":
                    clean_check = val.strip()
                    if clean_check not in _ALLOWED_CHECK_NAMES:
                        raise ValueError(
                            f"Assertion {clean_id!r} in {path} has invalid 'check' value "
                            f"{val!r}; expected one of {sorted(_ALLOWED_CHECK_NAMES)}"
                        )
                    norm_entry[opt_key] = clean_check
                else:
                    norm_entry[opt_key] = val
        normalized.append(norm_entry)

    return {"assertions": normalized, "path": str(path)}


def load_journey(path: Path | None) -> list[dict[str, Any]]:
    """Load and validate an optional semantic journey JSON file."""
    if path is None:
        return list(DEFAULT_JOURNEY)
    raw_text = Path(path).read_text(encoding="utf-8")
    if not raw_text.strip():
        raise ValueError(f"Journey file is empty: {path}")
    data = json.loads(raw_text)
    if isinstance(data, dict) and "steps" in data:
        steps = data["steps"]
    elif isinstance(data, list):
        steps = data
    else:
        raise ValueError(
            f"Journey file {path} must be a list of step objects or an object with 'steps'"
        )
    if not isinstance(steps, list) or not steps:
        raise ValueError(f"Journey steps in {path} must be a non-empty list")
    validated: list[dict[str, Any]] = []
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            raise ValueError(f"Journey step {idx} in {path} must be an object")
        action = str(step.get("action", "")).strip()
        if action not in _SUPPORTED_JOURNEY_ACTIONS:
            raise ValueError(
                f"Unsupported journey action {action!r} at step {idx}; "
                f"expected one of {sorted(_SUPPORTED_JOURNEY_ACTIONS)}"
            )
        validated.append(dict(step))
    return validated


@dataclass
class TabSnapshot:
    """Captured visual, DOM, console, network, and focus state for one tab."""

    url: str
    role: str
    visibility: dict[str, Any] = field(default_factory=dict)
    dom_state: dict[str, Any] = field(default_factory=dict)
    screenshot_sha256: str = ""
    screenshot_bytes: int = 0
    screenshot_dhash: str = ""
    screenshot_png_bytes: bytes | None = None
    console_errors: list[str] = field(default_factory=list)
    network_errors: list[str] = field(default_factory=list)
    focus_stolen: int = 0
    duration_s: float = 0.0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("screenshot_png_bytes", None)
        return data


@dataclass
class ABDiffReceipt:
    """Structured A/B diff verification receipt."""

    schema_version: str
    verdict: str
    ok: bool
    baseline_url: str
    candidate_url: str
    focus_stolen: int
    checks: dict[str, dict[str, Any]]
    regressions: list[dict[str, Any]]
    assertions_applied: int
    assertions_path: str | None
    assertion_results: list[dict[str, Any]]
    baseline_snapshot: TabSnapshot
    candidate_snapshot: TabSnapshot

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "verdict": self.verdict,
            "ok": self.ok,
            "baseline_url": self.baseline_url,
            "candidate_url": self.candidate_url,
            "focus_stolen": self.focus_stolen,
            "checks": self.checks,
            "regressions": self.regressions,
            "assertions_applied": self.assertions_applied,
            "assertions_path": self.assertions_path,
            "assertion_results": self.assertion_results,
            "baseline_snapshot": self.baseline_snapshot.to_dict(),
            "candidate_snapshot": self.candidate_snapshot.to_dict(),
        }


def compare_tab_snapshots(
    baseline: TabSnapshot,
    candidate: TabSnapshot,
    *,
    assertions: dict[str, Any] | None = None,
    dhash_max_hamming: int = 4,
) -> ABDiffReceipt:
    """Pure comparison of baseline and candidate tab snapshots."""
    regressions: list[dict[str, Any]] = []
    checks: dict[str, dict[str, Any]] = {}

    def _add_check(
        name: str,
        ok: bool,
        *,
        message: str = "",
        base: Any = None,
        cand: Any = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        checks[name] = {"ok": ok, "baseline": base, "candidate": cand, **(extra or {})}
        if not ok:
            regressions.append({"check": name, "message": message, "baseline": base, "candidate": cand})

    if baseline.error or candidate.error:
        _add_check(
            "tab_error",
            False,
            message="One or both tabs encountered an execution error.",
            base=baseline.error,
            cand=candidate.error,
        )

    # 1. Visibility check (computed style + ancestor walk + bounding rect)
    vis_missing = not baseline.visibility or not candidate.visibility
    base_vis_ok = bool(baseline.visibility.get("body_visible", False))
    cand_vis_ok = bool(candidate.visibility.get("body_visible", False))
    base_vis_count = int(baseline.visibility.get("interactive_visible", 0) or 0)
    cand_vis_count = int(candidate.visibility.get("interactive_visible", 0) or 0)
    vis_regressed = vis_missing or (base_vis_ok and not cand_vis_ok) or (cand_vis_count < base_vis_count)
    _add_check(
        "visibility",
        not vis_regressed,
        message="Visibility probe data missing." if vis_missing else "Candidate tab lost visibility compared to baseline.",
        base=baseline.visibility,
        cand=candidate.visibility,
    )

    # 2. DOM state check
    dom_missing = not baseline.dom_state or not candidate.dom_state
    base_ready = str(baseline.dom_state.get("ready_state", ""))
    cand_ready = str(candidate.dom_state.get("ready_state", ""))
    base_text_len = int(baseline.dom_state.get("text_length", 0) or 0)
    cand_text_len = int(candidate.dom_state.get("text_length", 0) or 0)
    base_elems = int(baseline.dom_state.get("element_count", 0) or 0)
    cand_elems = int(candidate.dom_state.get("element_count", 0) or 0)
    step_failed = any(isinstance(s, dict) and s.get("ok") is False for s in (candidate.dom_state.get("steps") or []))
    dom_regressed = (
        dom_missing
        or step_failed
        or (base_ready == "complete" and cand_ready != "complete")
        or (base_text_len > 0 and cand_text_len == 0)
        or (base_elems > 0 and cand_elems == 0)
    )
    _add_check(
        "dom_state",
        not dom_regressed,
        message="DOM state probe data missing." if dom_missing else "Candidate DOM state regressed compared to baseline.",
        base=baseline.dom_state,
        cand=candidate.dom_state,
        extra={"text_length_delta": cand_text_len - base_text_len, "element_count_delta": cand_elems - base_elems},
    )

    # 3. Screenshot SHA-256 + 64-bit dHash perceptual short-circuit (fail closed if empty)
    ss_same = bool(
        baseline.screenshot_sha256
        and candidate.screenshot_sha256
        and baseline.screenshot_sha256 == candidate.screenshot_sha256
    )
    ss_missing = baseline.screenshot_bytes <= 0 or candidate.screenshot_bytes <= 0
    dhash_hamming: int | None = None
    perceptual_match = ss_same
    short_circuited = ss_same
    short_circuit_reason = "exact_sha256_match" if ss_same else "frame_changed"
    baseline_dhash = baseline.screenshot_dhash or None
    candidate_dhash = candidate.screenshot_dhash or None
    diff_metrics: dict[str, Any] | None = None

    if baseline.screenshot_png_bytes is not None and candidate.screenshot_png_bytes is not None:
        try:
            diff_metrics = compute_image_diff_metrics(
                baseline.screenshot_png_bytes, candidate.screenshot_png_bytes, dhash_max_hamming=dhash_max_hamming
            )
            dhash_hamming = diff_metrics.get("dhash_hamming")
            baseline_dhash = diff_metrics.get("baseline_dhash") or baseline_dhash
            candidate_dhash = diff_metrics.get("candidate_dhash") or candidate_dhash
            short_circuited = bool(diff_metrics.get("short_circuited", False))
            short_circuit_reason = str(diff_metrics.get("short_circuit_reason", short_circuit_reason))
            perceptual_match = ss_same or (
                dhash_hamming is not None
                and dhash_hamming <= dhash_max_hamming
                and not bool(diff_metrics.get("blank_frame_collapse", False))
                and not bool(diff_metrics.get("dimension_mismatch", False))
            )
        except (ValueError, OSError):
            diff_metrics = None
    elif baseline.screenshot_dhash and candidate.screenshot_dhash:
        try:
            dhash_hamming = dhash_hamming_distance(baseline.screenshot_dhash, candidate.screenshot_dhash)
            if not ss_same and dhash_hamming <= dhash_max_hamming:
                perceptual_match = short_circuited = True
                short_circuit_reason = "dhash_near_match"
        except ValueError:
            dhash_hamming = None

    screenshot_check: dict[str, Any] = {
        "ok": not ss_missing,
        "identical": ss_same,
        "baseline_sha256": baseline.screenshot_sha256,
        "candidate_sha256": candidate.screenshot_sha256,
        "baseline_bytes": baseline.screenshot_bytes,
        "candidate_bytes": candidate.screenshot_bytes,
        "dhash_hamming": dhash_hamming,
        "perceptual_match": perceptual_match,
        "short_circuited": short_circuited,
        "short_circuit_reason": short_circuit_reason,
        "baseline_dhash": baseline_dhash,
        "candidate_dhash": candidate_dhash,
    }
    if diff_metrics is not None:
        screenshot_check["diff_metrics"] = diff_metrics
    checks["screenshot"] = screenshot_check
    if ss_missing:
        regressions.append({
            "check": "screenshot",
            "message": "Screenshot capture failed or was empty on one or both tabs.",
            "baseline": baseline.screenshot_bytes,
            "candidate": candidate.screenshot_bytes,
        })

    # 4-5. Console & network errors checks
    for err_key, base_errs, cand_errs, msg in (
        ("console_errors", baseline.console_errors, candidate.console_errors, "Candidate emitted more console errors than baseline."),
        ("network_errors", baseline.network_errors, candidate.network_errors, "Candidate emitted more network errors than baseline."),
    ):
        _add_check(
            err_key,
            len(cand_errs) <= len(base_errs),
            message=msg,
            base=list(base_errs),
            cand=list(cand_errs),
            extra={"baseline_count": len(base_errs), "candidate_count": len(cand_errs)},
        )

    # 6. Focus preservation check
    base_fs, cand_fs = int(baseline.focus_stolen), int(candidate.focus_stolen)
    total_focus_stolen = base_fs + cand_fs
    focus_ok = total_focus_stolen == 0
    checks["focus_preservation"] = {
        "ok": focus_ok,
        "focus_stolen": total_focus_stolen,
        "baseline_focus_stolen": base_fs,
        "candidate_focus_stolen": cand_fs,
    }
    if not focus_ok:
        regressions.append({
            "check": "focus_preservation",
            "message": "OS window focus was stolen during the A/B diff run.",
            "baseline": base_fs,
            "candidate": cand_fs,
        })

    detected_verdict = "PASS" if not regressions else "FAIL"

    # Score blind assertions against detected checks/verdict without leaking expectations.
    try:
        assertion_results: list[dict[str, Any]] = []
        assertions_path: str | None = None
        if assertions is not None:
            assertions_path = assertions.get("path")
            for entry in assertions.get("assertions", []):
                expected = str(entry["expected_verdict"])
                check_name = entry.get("check")
                if check_name is not None:
                    if check_name not in checks:
                        raise ValueError(
                            f"Assertion {entry['id']!r} references unknown check {check_name!r}; "
                            f"expected one of {sorted(_ALLOWED_CHECK_NAMES)}"
                        )
                    actual = "PASS" if checks[check_name]["ok"] else "FAIL"
                else:
                    actual = detected_verdict
                passed = actual == expected
                assertion_results.append(
                    {
                        "id": entry["id"],
                        "check": check_name,
                        "expected_verdict": expected,
                        "actual_verdict": actual,
                        "passed": passed,
                    }
                )

        all_assertions_passed = all(r["passed"] for r in assertion_results)
        final_verdict = "PASS" if (not regressions and all_assertions_passed) else "FAIL"

        receipt = ABDiffReceipt(
            schema_version=SCHEMA_VERSION,
            verdict=final_verdict,
            ok=(final_verdict == "PASS"),
            baseline_url=baseline.url,
            candidate_url=candidate.url,
            focus_stolen=total_focus_stolen,
            checks=checks,
            regressions=regressions,
            assertions_applied=len(assertion_results),
            assertions_path=assertions_path,
            assertion_results=assertion_results,
            baseline_snapshot=baseline,
            candidate_snapshot=candidate,
        )
    except Exception:
        _emit_ab_diff_decision_effect(
            action="compare_tab_snapshots",
            consumer_id="cul.ab_diff.verdict_consumer",
            activation_mechanism="fractalpus/cul/ab_diff_runner.py:compare_tab_snapshots",
            before="uncompared_snapshots",
            after="comparison_error",
            receipt_id=hashlib.sha256(
                f"{baseline.url}|{candidate.url}|error".encode("utf-8")
            ).hexdigest()[:12],
            effective=False,
            crashed=True,
        )
        raise

    digest = hashlib.sha256(
        f"{baseline.url}|{candidate.url}|{final_verdict}|{len(regressions)}".encode("utf-8")
    ).hexdigest()[:12]
    _emit_ab_diff_decision_effect(
        action="compare_tab_snapshots",
        consumer_id="cul.ab_diff.verdict_consumer",
        activation_mechanism="fractalpus/cul/ab_diff_runner.py:compare_tab_snapshots",
        before="uncompared_snapshots",
        after=f"verdict:{final_verdict}",
        receipt_id=f"ab_diff:{digest}",
        effective=True,
        detail={
            "verdict": final_verdict,
            "regressions": len(regressions),
            "assertions_applied": len(assertion_results),
            "focus_stolen": total_focus_stolen,
        },
    )
    return receipt


async def _run_tab_journey(
    manager: CDPChannelManager,
    session_id: str,
    url: str,
    role: str,
    journey: list[dict[str, Any]],
    *,
    timeout: float,
    browser_pid: int | None,
    initial_hwnd: int | None,
    events_by_session: dict[str, list[dict[str, Any]]] | None = None,
    screenshot_format: str = "jpeg",
    jpeg_quality: int = 80,
) -> TabSnapshot:
    started = time.monotonic()
    console_errors: list[str] = []
    network_errors: list[str] = []
    step_snapshots: list[dict[str, Any]] = []
    focus_stolen = 0
    error: str | None = None
    visibility: dict[str, Any] = {}
    dom_state: dict[str, Any] = {}
    screenshot_sha256 = ""
    screenshot_bytes = 0
    screenshot_dhash = ""
    screenshot_png_bytes: bytes | None = None

    def _check_focus() -> None:
        nonlocal focus_stolen
        if browser_pid is None:
            return
        cur_hwnd = get_foreground_window()
        if cur_hwnd is None or cur_hwnd == initial_hwnd:
            return
        if get_window_pid(cur_hwnd) == browser_pid:
            focus_stolen += 1

    try:
        await manager.send_command(session_id, "Page.enable", timeout=timeout)
        await manager.send_command(session_id, "Runtime.enable", timeout=timeout)
        await manager.send_command(session_id, "Log.enable", timeout=timeout)
        await manager.send_command(session_id, "Network.enable", timeout=timeout)
        nav_resp = await manager.send_command(
            session_id, "Page.navigate", {"url": url}, timeout=timeout
        )
        nav_err = (nav_resp.get("result") or {}).get("errorText")
        if nav_err:
            raise RuntimeError(f"Page.navigate failed for {url!r}: {nav_err}")

        for step in journey:
            action = str(step.get("action", "")).strip()
            if action == "wait_ready":
                deadline = time.monotonic() + timeout
                ready_val: Any = None
                while time.monotonic() < deadline:
                    resp = await manager.send_command(
                        session_id,
                        "Runtime.evaluate",
                        {"expression": "document.readyState", "returnByValue": True},
                        timeout=timeout,
                    )
                    eval_result = resp.get("result") or {}
                    if "exceptionDetails" in eval_result:
                        raise RuntimeError(
                            f"Runtime.evaluate exception during wait_ready: {eval_result['exceptionDetails']}"
                        )
                    ready_val = (eval_result.get("result") or {}).get("value")
                    if ready_val == "complete":
                        break
                    await asyncio.sleep(0.05)
                if ready_val != "complete":
                    raise RuntimeError(
                        f"Timed out waiting for document.readyState == 'complete' (got {ready_val!r})"
                    )
            elif action == "wait":
                seconds = float(step.get("seconds", 0.1))
                await asyncio.sleep(max(0.0, seconds))
            elif action == "click":
                selector = str(step.get("selector", ""))
                expr = (
                    f"(() => {{ const el = document.querySelector({json.dumps(selector)}); "
                    "if (!el) return false; el.click(); return true; })()"
                )
                resp = await manager.send_command(
                    session_id,
                    "Runtime.evaluate",
                    {"expression": expr, "returnByValue": True},
                    timeout=timeout,
                )
                eval_result = resp.get("result") or {}
                if "exceptionDetails" in eval_result:
                    raise RuntimeError(
                        f"Journey click raised JS exception for {selector!r}: {eval_result['exceptionDetails']}"
                    )
                ok = bool((eval_result.get("result") or {}).get("value"))
                step_snapshots.append({"action": "click", "selector": selector, "ok": ok})
                if not ok:
                    raise RuntimeError(f"Journey click failed: selector {selector!r} not found")
            elif action == "type":
                selector = str(step.get("selector", ""))
                text = str(step.get("text", ""))
                expr = (
                    f"(() => {{ const el = document.querySelector({json.dumps(selector)}); "
                    f"if (!el) return false; el.value = {json.dumps(text)}; "
                    "el.dispatchEvent(new Event('input', {bubbles: true})); "
                    "el.dispatchEvent(new Event('change', {bubbles: true})); return true; })()"
                )
                resp = await manager.send_command(
                    session_id,
                    "Runtime.evaluate",
                    {"expression": expr, "returnByValue": True},
                    timeout=timeout,
                )
                eval_result = resp.get("result") or {}
                if "exceptionDetails" in eval_result:
                    raise RuntimeError(
                        f"Journey type raised JS exception for {selector!r}: {eval_result['exceptionDetails']}"
                    )
                ok = bool((eval_result.get("result") or {}).get("value"))
                step_snapshots.append({"action": "type", "selector": selector, "ok": ok})
                if not ok:
                    raise RuntimeError(f"Journey type failed: selector {selector!r} not found")
            elif action == "eval":
                expression = str(step.get("expression", "null"))
                resp = await manager.send_command(
                    session_id,
                    "Runtime.evaluate",
                    {"expression": expression, "returnByValue": True},
                    timeout=timeout,
                )
                eval_result = resp.get("result") or {}
                if "exceptionDetails" in eval_result:
                    raise RuntimeError(
                        f"Journey eval raised JS exception: {eval_result['exceptionDetails']}"
                    )
                val = (eval_result.get("result") or {}).get("value")
                step_snapshots.append({"action": "eval", "value": val})
            _check_focus()

        vis_resp = await manager.send_command(
            session_id,
            "Runtime.evaluate",
            {"expression": _VISIBILITY_JS, "returnByValue": True},
            timeout=timeout,
        )
        vis_result = vis_resp.get("result") or {}
        if "exceptionDetails" in vis_result:
            raise RuntimeError(f"Visibility probe raised JS exception: {vis_result['exceptionDetails']}")
        vis_val = (vis_result.get("result") or {}).get("value")
        if not isinstance(vis_val, dict) or not vis_val:
            raise RuntimeError(f"Visibility probe returned empty/malformed payload: {vis_val!r}")
        visibility = vis_val

        dom_resp = await manager.send_command(
            session_id,
            "Runtime.evaluate",
            {"expression": _DOM_STATE_JS, "returnByValue": True},
            timeout=timeout,
        )
        dom_result = dom_resp.get("result") or {}
        if "exceptionDetails" in dom_result:
            raise RuntimeError(f"DOM state probe raised JS exception: {dom_result['exceptionDetails']}")
        dom_val = (dom_result.get("result") or {}).get("value")
        if not isinstance(dom_val, dict) or not dom_val:
            raise RuntimeError(f"DOM state probe returned empty/malformed payload: {dom_val!r}")
        dom_state = dict(dom_val)
        preview = str(dom_state.pop("text_preview", ""))
        dom_state["text_sha256"] = hashlib.sha256(preview.encode("utf-8")).hexdigest()
        if step_snapshots:
            dom_state["steps"] = step_snapshots

        if screenshot_format.lower() in {"jpeg", "jpg"}:
            capture_params: dict[str, Any] = {"format": "jpeg", "quality": int(jpeg_quality)}
        else:
            capture_params = {"format": "png"}
        ss_resp = await manager.send_command(
            session_id,
            "Page.captureScreenshot",
            capture_params,
            timeout=timeout,
        )
        ss_b64 = ss_resp.get("result", {}).get("data")
        if not (isinstance(ss_b64, str) and ss_b64):
            raise RuntimeError("Page.captureScreenshot returned empty payload")
        raw = base64.b64decode(ss_b64)
        screenshot_bytes = len(raw)
        screenshot_sha256 = hashlib.sha256(raw).hexdigest()
        screenshot_png_bytes = raw
        try:
            screenshot_dhash = compute_dhash_64(raw)
        except (ValueError, OSError):
            try:
                w, h, rgb = _decode_image_rgb_from_bytes(raw)
                screenshot_dhash = compute_dhash_64(encode_png_rgb(w, h, rgb))
            except (ValueError, OSError):
                screenshot_dhash = ""

        _check_focus()
    except Exception as exc:
        error = str(exc)

    if events_by_session is not None:
        c_errs, n_errs = _extract_session_errors(events_by_session.get(session_id, ()))
        console_errors.extend(c_errs)
        network_errors.extend(n_errs)

    return TabSnapshot(
        url=url,
        role=role,
        visibility=visibility,
        dom_state=dom_state,
        screenshot_sha256=screenshot_sha256,
        screenshot_bytes=screenshot_bytes,
        screenshot_dhash=screenshot_dhash,
        screenshot_png_bytes=screenshot_png_bytes,
        console_errors=console_errors,
        network_errors=network_errors,
        focus_stolen=focus_stolen,
        duration_s=round(time.monotonic() - started, 4),
        error=error,
    )


async def _run_live_two_tab(
    baseline_url: str,
    candidate_url: str,
    journey: list[dict[str, Any]],
    *,
    headless: bool = True,
    timeout: float = 15.0,
    screenshot_format: str = "jpeg",
    jpeg_quality: int = 80,
) -> tuple[TabSnapshot, TabSnapshot]:
    if not find_chromium_executable():
        raise RuntimeError("No Chromium/Chrome/Edge executable found on this host")
    if not has_websockets():
        raise RuntimeError("The 'websockets' package is required for live CDP A/B diff")

    initial_hwnd = get_foreground_window()
    with OwnedBrowser(headless=headless, startup_timeout=timeout) as browser:
        events_by_session: dict[str, list[dict[str, Any]]] = {}

        def _on_event(msg: dict[str, Any]) -> None:
            sid = msg.get("sessionId")
            if isinstance(sid, str) and sid:
                events_by_session.setdefault(sid, []).append(msg)

        async with WebSocketCDPTransport(
            browser.browser_ws_url,
            connect_timeout=timeout,
            command_timeout=timeout,
            event_handler=_on_event,
        ) as transport:
            base_ctx_id: str | None = None
            cand_ctx_id: str | None = None
            try:
                base_ctx = await transport.send(
                    {"id": 899001, "method": "Target.createBrowserContext", "params": {}}
                )
                cand_ctx = await transport.send(
                    {"id": 899002, "method": "Target.createBrowserContext", "params": {}}
                )
                base_ctx_id = str(base_ctx["result"]["browserContextId"])
                cand_ctx_id = str(cand_ctx["result"]["browserContextId"])

                base_target = await transport.send(
                    {
                        "id": 899003,
                        "method": "Target.createTarget",
                        "params": {"url": "about:blank", "browserContextId": base_ctx_id},
                    }
                )
                cand_target = await transport.send(
                    {
                        "id": 899004,
                        "method": "Target.createTarget",
                        "params": {"url": "about:blank", "browserContextId": cand_ctx_id},
                    }
                )
                base_tid = str(base_target["result"]["targetId"])
                cand_tid = str(cand_target["result"]["targetId"])

                attach_base = await transport.send(
                    {
                        "id": 900001,
                        "method": "Target.attachToTarget",
                        "params": {"targetId": base_tid, "flatten": True},
                    }
                )
                attach_cand = await transport.send(
                    {
                        "id": 900002,
                        "method": "Target.attachToTarget",
                        "params": {"targetId": cand_tid, "flatten": True},
                    }
                )
                base_sid = str(attach_base["result"]["sessionId"])
                cand_sid = str(attach_cand["result"]["sessionId"])

                allowlist = TargetAllowlist(
                    allowed_target_ids=(base_tid, cand_tid),
                    allow_all_origins=True,
                )
                manager = CDPChannelManager(transport, allowlist)
                manager.register_tab(base_tid, base_sid, baseline_url, url=baseline_url)
                manager.register_tab(cand_tid, cand_sid, candidate_url, url=candidate_url)

                base_snap, cand_snap = await asyncio.gather(
                    _run_tab_journey(
                        manager,
                        base_sid,
                        baseline_url,
                        "baseline",
                        journey,
                        timeout=timeout,
                        browser_pid=browser.pid,
                        initial_hwnd=initial_hwnd,
                        events_by_session=events_by_session,
                        screenshot_format=screenshot_format,
                        jpeg_quality=jpeg_quality,
                    ),
                    _run_tab_journey(
                        manager,
                        cand_sid,
                        candidate_url,
                        "candidate",
                        journey,
                        timeout=timeout,
                        browser_pid=browser.pid,
                        initial_hwnd=initial_hwnd,
                        events_by_session=events_by_session,
                        screenshot_format=screenshot_format,
                        jpeg_quality=jpeg_quality,
                    ),
                )
                return base_snap, cand_snap
            finally:
                for idx, ctx_id in enumerate((base_ctx_id, cand_ctx_id)):
                    if ctx_id:
                        try:
                            await transport.send(
                                {
                                    "id": 899900 + idx,
                                    "method": "Target.disposeBrowserContext",
                                    "params": {"browserContextId": ctx_id},
                                }
                            )
                        except Exception:
                            pass


RunnerCallback = Callable[..., Any]


async def run_ab_diff(
    baseline_url: str,
    candidate_url: str,
    *,
    assertions_path: Path | None = None,
    journey_path: Path | None = None,
    headless: bool = True,
    timeout: float = 15.0,
    runner: RunnerCallback | None = None,
    screenshots_dir: Path | str | None = None,
    screenshot_format: str = "jpeg",
    jpeg_quality: int = 80,
) -> ABDiffReceipt:
    """Run a parallel 2-tab CDP A/B diff and return a structured receipt."""
    try:
        validated_dir: Path | None = None
        if screenshots_dir is not None:
            from fractalpus.ghost_hands.visual_qa_runner import (
                enforce_capture_ring_buffer,
                validate_private_capture_path,
                write_capture_metadata,
            )

            validated_dir = validate_private_capture_path(screenshots_dir)

        assertions = load_blind_assertions(Path(assertions_path)) if assertions_path else None
        journey = load_journey(Path(journey_path) if journey_path else None)

        if runner is not None:
            result = runner(
                baseline_url,
                candidate_url,
                journey,
                headless=headless,
                timeout=timeout,
            )
            if asyncio.iscoroutine(result):
                baseline_snap, candidate_snap = await result
            else:
                baseline_snap, candidate_snap = result
        else:
            baseline_snap, candidate_snap = await _run_live_two_tab(
                baseline_url,
                candidate_url,
                journey,
                headless=headless,
                timeout=timeout,
                screenshot_format=screenshot_format,
                jpeg_quality=jpeg_quality,
            )

        if validated_dir is not None:
            validated_dir.mkdir(parents=True, exist_ok=True)
            fmt_is_jpeg = screenshot_format.lower() in {"jpeg", "jpg"}
            for name, snap in (("baseline", baseline_snap), ("candidate", candidate_snap)):
                raw = snap.screenshot_png_bytes
                if not raw:
                    continue
                if raw.startswith(b"\xff\xd8\xff"):
                    ext, codec, qual = "jpg", "jpeg", int(jpeg_quality)
                elif raw.startswith(b"\x89PNG"):
                    ext, codec, qual = "png", "png", None
                elif fmt_is_jpeg:
                    ext, codec, qual = "jpg", "jpeg", int(jpeg_quality)
                else:
                    ext, codec, qual = "png", "png", None
                out_path = validated_dir / f"{name}.{ext}"
                out_path.write_bytes(raw)
                write_capture_metadata(
                    out_path,
                    capture_root=validated_dir,
                    codec=codec,
                    quality=qual,
                )
            enforce_capture_ring_buffer(validated_dir)

        receipt = compare_tab_snapshots(baseline_snap, candidate_snap, assertions=assertions)
    except Exception:
        _emit_ab_diff_decision_effect(
            action="run_ab_diff",
            consumer_id="cul.ab_diff.receipt_consumer",
            activation_mechanism="fractalpus/cul/ab_diff_runner.py:run_ab_diff",
            before="pending_ab_diff",
            after="run_error",
            receipt_id=hashlib.sha256(
                f"{baseline_url}|{candidate_url}|error".encode("utf-8")
            ).hexdigest()[:12],
            effective=False,
            crashed=True,
        )
        raise

    digest = hashlib.sha256(
        f"{baseline_url}|{candidate_url}|{receipt.verdict}|{len(receipt.regressions)}".encode(
            "utf-8"
        )
    ).hexdigest()[:12]
    _emit_ab_diff_decision_effect(
        action="run_ab_diff",
        consumer_id="cul.ab_diff.receipt_consumer",
        activation_mechanism="fractalpus/cul/ab_diff_runner.py:run_ab_diff",
        before="pending_ab_diff",
        after=f"receipt:{receipt.verdict}",
        receipt_id=f"ab_diff:{digest}",
        effective=True,
        detail={
            "verdict": receipt.verdict,
            "regressions": len(receipt.regressions),
            "assertions_applied": receipt.assertions_applied,
            "focus_stolen": receipt.focus_stolen,
            "headless": bool(headless),
        },
    )
    return receipt


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus cul ab-diff",
        description="Run a parallel 2-tab CDP A/B visual & behavioral diff.",
    )
    parser.add_argument("--baseline-url", required=True, help="Baseline URL for tab A.")
    parser.add_argument("--candidate-url", required=True, help="Candidate URL for tab B.")
    parser.add_argument(
        "--assertions-path",
        "--rubric-path",
        dest="assertions_path",
        default=None,
        help="Optional blind CoS assertions JSON path (alias: --rubric-path).",
    )
    parser.add_argument(
        "--journey-path",
        dest="journey_path",
        default=None,
        help="Optional semantic journey JSON path.",
    )
    parser.add_argument(
        "--output",
        dest="output",
        default=None,
        help="Optional path to write the JSON receipt.",
    )
    parser.add_argument(
        "--screenshots-dir",
        dest="screenshots_dir",
        default=None,
        help="Optional private directory to persist baseline/candidate captures with metadata.",
    )
    parser.add_argument(
        "--headless",
        dest="headless",
        action="store_true",
        default=True,
        help="Run Chromium headless (default: True).",
    )
    parser.add_argument(
        "--no-headless",
        dest="headless",
        action="store_false",
        help="Run Chromium off-screen instead of headless.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="Per-tab command/navigation timeout in seconds (default: 15.0).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit receipt JSON to stdout.",
    )
    return parser


def _classify_cli_error(exc: BaseException) -> str:
    if isinstance(exc, FileNotFoundError):
        return "file_not_found"
    if isinstance(exc, PermissionError):
        return "permission_denied"
    if isinstance(exc, IsADirectoryError):
        return "is_a_directory"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, OSError):
        return "os_error"
    if isinstance(exc, (json.JSONDecodeError, ValueError)):
        return "invalid_input"
    return "runtime_error"


def ab_diff_main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    try:
        receipt = asyncio.run(
            run_ab_diff(
                str(args.baseline_url),
                str(args.candidate_url),
                assertions_path=Path(args.assertions_path) if args.assertions_path else None,
                journey_path=Path(args.journey_path) if args.journey_path else None,
                headless=bool(args.headless),
                timeout=float(args.timeout),
                screenshots_dir=Path(args.screenshots_dir) if args.screenshots_dir else None,
            )
        )
        payload = receipt.to_dict()
        if args.output:
            out_path = Path(args.output)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except Exception as exc:
        _emit_ab_diff_decision_effect(
            action="main",
            consumer_id="cul.ab_diff.cli_output_consumer",
            activation_mechanism="fractalpus/cul/ab_diff_runner.py:main",
            before="cli_invoked",
            after="cli_error",
            receipt_id=hashlib.sha256(
                f"{args.baseline_url}|{args.candidate_url}|cli_error".encode("utf-8")
            ).hexdigest()[:12],
            effective=False,
            crashed=True,
        )
        err_payload: dict[str, Any] = {
            "ok": False,
            "verdict": "FAIL",
            "error": _classify_cli_error(exc),
            "detail": str(exc),
        }
        filename = getattr(exc, "filename", None)
        if filename is not None:
            err_payload["path"] = str(filename)
        if args.json:
            print(json.dumps(err_payload))
        else:
            print(json.dumps(err_payload), file=sys.stderr)
        return 1

    _emit_ab_diff_decision_effect(
        action="main",
        consumer_id="cul.ab_diff.cli_output_consumer",
        activation_mechanism="fractalpus/cul/ab_diff_runner.py:main",
        before="cli_invoked",
        after=f"cli_verdict:{receipt.verdict}",
        receipt_id=hashlib.sha256(
            f"{args.baseline_url}|{args.candidate_url}|{receipt.verdict}".encode("utf-8")
        ).hexdigest()[:12],
        effective=True,
        detail={
            "verdict": receipt.verdict,
            "regressions": len(receipt.regressions),
            "output_written": bool(args.output),
        },
    )
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"ab-diff verdict={receipt.verdict} "
            f"regressions={len(receipt.regressions)} "
            f"assertions={receipt.assertions_applied} "
            f"focus_stolen={receipt.focus_stolen}"
        )
    return 0 if receipt.verdict == "PASS" else 1


__all__ = [
    "ABDiffReceipt",
    "DEFAULT_JOURNEY",
    "SCHEMA_VERSION",
    "TabSnapshot",
    "_build_arg_parser",
    "compare_tab_snapshots",
    "load_blind_assertions",
    "load_journey",
    "ab_diff_main",
    "run_ab_diff",
]


if __name__ == "__main__":
    raise SystemExit(ab_diff_main())

# --- Visual QA Pipeline ---

DEFAULT_CAPTURE_CODEC = "jpeg"
DEFAULT_CAPTURE_QUALITY = 80
DEFAULT_RING_BUFFER_MAX_BYTES = 500 * 1024 * 1024
DEFAULT_CAPTURE_TTL_HOURS = 24.0
CAPTURE_META_SCHEMA_VERSION = "1.0"
_CAPTURE_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png"})


class CaptureContainmentError(PrivatePathViolationError):
    """Raised when a Visual QA capture path violates private containment rules."""

_VALID_VISION_MODES = frozenset({"dom-only", "jev-pyramid"})
_BLOCKING_SEVERITIES = frozenset({"error", "critical", "high", "blocking"})
_KILL_SWITCH_TRUE_VALUES = frozenset({"1", "true", "yes", "on", "engaged"})
_VIEWPORT_WIDTH = 1280
_VIEWPORT_HEIGHT = 720
_VIEWPORT_HASH = f"{_VIEWPORT_WIDTH}x{_VIEWPORT_HEIGHT}"
_MAX_LOOKUP_PROBES = 100
_MAX_INDEXED_ELEMENTS = 5000
_EXPLICIT_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:([\\/]|$)")
_FALLBACK_TAGS = frozenset(
    {
        "button",
        "a",
        "input",
        "select",
        "textarea",
        "h1",
        "h2",
        "h3",
        "nav",
        "main",
        "form",
        "header",
        "footer",
        "img",
    }
)
_FALLBACK_ROLES = frozenset({"button", "link", "textbox", "navigation", "main"})
_SKIP_TEXT_TAGS = frozenset({"script", "style", "noscript", "template"})

_DOM_AUDIT_JS = r"""() => { const viewportW = window.innerWidth; const viewportH = window.innerHeight; const rootEl = document.documentElement;
const bodyEl = document.body; const rootScrollW = Math.max( rootEl ? rootEl.scrollWidth : 0, bodyEl ? bodyEl.scrollWidth : 0 );
const rootScrollH = Math.max( rootEl ? rootEl.scrollHeight : 0, bodyEl ? bodyEl.scrollHeight : 0 ); const cssEscape = (val) => {
if (window.CSS && typeof window.CSS.escape === "function") { return window.CSS.escape(val); }
return String(val).replace(/[^a-zA-Z0-9_-]/g, "\\$&"); }; const buildSelector = (el) => { if (!el || el.nodeType !== 1) return "document";
if (el.id) return "#" + cssEscape(el.id); const parts = []; let cur = el; let depth = 0;
while (cur && cur.nodeType === 1 && cur !== document.body && cur !== document.documentElement && depth < 4) {
let part = cur.tagName.toLowerCase(); if (cur.id) { parts.unshift("#" + cssEscape(cur.id)); break; }
const cls = typeof cur.className === "string" ? cur.className.trim().split(/\s+/).filter(Boolean).slice(0, 2) : []; if (cls.length) {
part += "." + cls.map(cssEscape).join("."); } if (cur.parentElement) { const siblings = Array.from(cur.parentElement.children).filter(
(s) => s.tagName === cur.tagName ); if (siblings.length > 1) { part += `:nth-of-type(${siblings.indexOf(cur) + 1})`; } }
parts.unshift(part); cur = cur.parentElement; depth += 1; } return parts.join(" > ") || el.tagName.toLowerCase(); };
const describeElement = (el) => { if (!el || el.nodeType !== 1) return "document"; const tag = el.tagName.toLowerCase();
const idPart = el.id ? "#" + el.id : "";
const text = (el.innerText || el.textContent || el.getAttribute("aria-label") || el.getAttribute("alt") || "") .trim() .replace(/\s+/g, " ")
.slice(0, 40); return text ? `<${tag}${idPart}> "${text}"` : `<${tag}${idPart}>`; }; const hasHiddenAncestor = (el) => { let cur = el;
while (cur && cur.nodeType === 1) { if (cur.hasAttribute("hidden")) return true; const cs = window.getComputedStyle(cur);
if (cs.display === "none" || cs.visibility === "hidden") return true; cur = cur.parentElement; } return false; };
const isBackgroundOpaque = (bg) => { if (!bg) return false; const norm = bg.trim().toLowerCase();
if (!norm || norm === "transparent") return false;
const rgbaMatch = norm.match(/^rgba\(\s*[\d.]+\s*,\s*[\d.]+\s*,\s*[\d.]+\s*,\s*([\d.]+)\s*\)$/); if (rgbaMatch) {
return parseFloat(rgbaMatch[1]) > 0.05; } return true; }; const isVisuallyOpaqueOccluder = (hit, target) => { let cur = hit;
while (cur && cur.nodeType === 1 && cur !== document.body && cur !== document.documentElement && !cur.contains(target)) {
const cs = window.getComputedStyle(cur); const opacity = parseFloat(cs.opacity || "1");
if (cs.display === "none" || cs.visibility === "hidden" || opacity <= 0.05) { return null; }
const hasBg = isBackgroundOpaque(cs.backgroundColor) || (cs.backgroundImage && cs.backgroundImage !== "none");
if (hasBg || cs.pointerEvents !== "none") { return { el: cur, zIndex: cs.zIndex || "auto" }; } cur = cur.parentElement; } return null; };
const defects = []; const allBodyEls = Array.from(document.querySelectorAll("body *")); if (rootScrollW > viewportW + 1) {
const overflowing = []; for (const el of allBodyEls) { if (hasHiddenAncestor(el)) continue; const rect = el.getBoundingClientRect();
if (rect.width > 0 && rect.height > 0 && (rect.right > viewportW + 1 || rect.left < -1)) { overflowing.push({ el, rect }); } }
const overflowSet = new Set(overflowing.map((o) => o.el)); const leafOverflowing = overflowing.filter((o) => {
for (const child of Array.from(o.el.querySelectorAll("*"))) { if (overflowSet.has(child)) return false; } return true; });
const chosen = (leafOverflowing.length ? leafOverflowing : overflowing).slice(0, 15); if (chosen.length === 0) { defects.push({
kind: "horizontal_overflow", severity: "error", selector: "document", element: "document",
detail: `Document scrollWidth (${rootScrollW}px) exceeds viewport innerWidth (${viewportW}px) by ${Math.round(rootScrollW - viewportW)}px`,
source: "dom_geometry", }); } else { for (const item of chosen) { const rightDelta = item.rect.right - viewportW;
const leftDelta = -item.rect.left; const delta = Math.max(rightDelta, leftDelta); defects.push({ kind: "horizontal_overflow",
severity: "error", selector: buildSelector(item.el), element: describeElement(item.el),
detail: `Element overflows horizontal viewport (${viewportW}px, scrollWidth=${rootScrollW}px) by ${Math.round(delta)}px (left=${Math.round(item.rect.left)}, right=${Math.round(item.rect.right)})`,
source: "dom_geometry", }); } } }
const interactiveSelector = 'button, a[href], input:not([type="hidden"]), select, textarea, [role="button"], [tabindex]:not([tabindex="-1"])';
const interactiveEls = Array.from(document.querySelectorAll(interactiveSelector)); for (const el of interactiveEls) {
if (hasHiddenAncestor(el)) continue; const cs = window.getComputedStyle(el); const opacity = parseFloat(cs.opacity || "1");
if (cs.display === "none" || cs.visibility === "hidden" || opacity <= 0) continue; const rect = el.getBoundingClientRect();
if (rect.width === 0 || rect.height === 0) { defects.push({ kind: "zero_size_control", severity: "error", selector: buildSelector(el),
element: describeElement(el),
detail: `Visible interactive control has zero rendered dimension (${Math.round(rect.width)}x${Math.round(rect.height)}px)`,
source: "dom_geometry", }); continue; } if (rect.width <= 1 || rect.height <= 1) continue; const cx = rect.left + rect.width / 2;
const cy = rect.top + rect.height / 2; if (cx < 0 || cx > viewportW || cy < 0 || cy > viewportH) continue; const samplePoints = [
[cx, cy, true], [rect.left + rect.width * 0.25, rect.top + rect.height * 0.25, false],
[rect.left + rect.width * 0.75, rect.top + rect.height * 0.25, false],
[rect.left + rect.width * 0.25, rect.top + rect.height * 0.75, false],
[rect.left + rect.width * 0.75, rect.top + rect.height * 0.75, false], ]; let occludedCount = 0; let firstOccluder = null;
let centerOccluded = false; let validPoints = 0; for (const [px, py, isCenter] of samplePoints) {
if (px < 0 || px > viewportW || py < 0 || py > viewportH) continue; validPoints += 1;
const hits = document.elementsFromPoint ? document.elementsFromPoint(px, py) : []; const topEl = hits.length > 0 ? hits[0] : null;
if (topEl && topEl !== el && !el.contains(topEl) && !topEl.contains(el)) { const occluder = isVisuallyOpaqueOccluder(topEl, el);
if (occluder) { occludedCount += 1; if (isCenter) centerOccluded = true; if (!firstOccluder) firstOccluder = occluder; } } }
if (firstOccluder) { const occDesc = describeElement(firstOccluder.el); const occSel = buildSelector(firstOccluder.el); defects.push({
kind: "element_occlusion", severity: "error", selector: buildSelector(el), element: describeElement(el),
detail: `Occluded by ${occDesc} (${occSel}, z-index=${firstOccluder.zIndex}) at ${occludedCount}/${validPoints} sample points (center=${centerOccluded})`,
source: "dom_geometry", }); } } const imgEls = Array.from(document.querySelectorAll("img")); for (const img of imgEls) {
if (hasHiddenAncestor(img)) continue; const cs = window.getComputedStyle(img);
if (cs.display === "none" || cs.visibility === "hidden") continue; if (!img.complete || img.naturalWidth === 0) {
const src = img.getAttribute("src") || ""; defects.push({ kind: "broken_image", severity: "error", selector: buildSelector(img),
element: describeElement(img), detail: `Image failed to load (src="${src}", complete=${img.complete}, naturalWidth=${img.naturalWidth})`,
source: "dom_geometry", }); } }
const skipTextTags = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "TEMPLATE", "INPUT", "TEXTAREA", "SELECT", "OPTION"]);
for (const el of allBodyEls) { if (skipTextTags.has(el.tagName)) continue; if (hasHiddenAncestor(el)) continue;
const hasDirectText = Array.from(el.childNodes).some( (n) => n.nodeType === 3 && n.textContent && n.textContent.trim().length > 0 );
if (!hasDirectText) continue; const cs = window.getComputedStyle(el); const opacity = parseFloat(cs.opacity || "1");
if (cs.display === "none" || cs.visibility === "hidden" || opacity <= 0) continue; if (cs.textOverflow === "ellipsis") continue;
const ov = cs.overflow; const ovX = cs.overflowX || ov; const ovY = cs.overflowY || ov;
const clipsX = ovX === "hidden" || ovX === "clip" || ov === "hidden" || ov === "clip";
const clipsY = ovY === "hidden" || ovY === "clip" || ov === "hidden" || ov === "clip"; if (!clipsX && !clipsY) continue;
if (el.clientWidth <= 0 || el.clientHeight <= 0) continue; const clipDeltaX = clipsX ? el.scrollWidth - el.clientWidth : 0;
const clipDeltaY = clipsY ? el.scrollHeight - el.clientHeight : 0; if (clipDeltaX > 2 || clipDeltaY > 2) {
const maxClip = Math.max(clipDeltaX, clipDeltaY); const severity = maxClip > 10 ? "error" : "warning"; defects.push({ kind: "clipped_text",
severity, selector: buildSelector(el), element: describeElement(el),
detail: `Text clipped with overflow (${ovX}/${ovY}): scroll=${el.scrollWidth}x${el.scrollHeight}, client=${el.clientWidth}x${el.clientHeight}, overflow_px=${Math.round(clipDeltaX)}x${Math.round(clipDeltaY)}`,
source: "dom_geometry", }); } }
const extractSelector = 'button, a[href], input:not([type="hidden"]), select, textarea, [role="button"], [role="link"], [role="textbox"], [role="navigation"], [role="main"], h1, h2, h3, nav, main, form, header, footer, img';
const candidateEls = Array.from(document.querySelectorAll(extractSelector)).slice(0, 250); const elements = [];
for (let idx = 0; idx < candidateEls.length; idx += 1) { const el = candidateEls[idx]; const tag = el.tagName.toLowerCase();
const roleTag = (el.getAttribute("role") || tag).toLowerCase(); const rect = el.getBoundingClientRect(); const attrParts = [];
for (const attrName of ["id", "name", "type", "aria-label", "data-testid", "placeholder", "alt", "href", "src", "title"]) {
const val = el.getAttribute(attrName); if (val) attrParts.push(`${attrName}=${val.slice(0, 80)}`); }
const visibleText = (el.innerText || el.textContent || el.getAttribute("aria-label") || el.getAttribute("alt") || el.getAttribute("placeholder") || "")
.trim() .replace(/\s+/g, " ") .slice(0, 200); const idSlug = (el.id || el.getAttribute("data-testid") || el.getAttribute("name") || "")
.toLowerCase() .replace(/[^a-z0-9_-]+/g, "_") .replace(/^_+|_+$/g, "") .slice(0, 32);
const elementKey = idSlug ? `${roleTag}_${idx}_${idSlug}` : `${roleTag}_${idx}`; elements.push({ element_key: elementKey, role_tag: roleTag,
attrs: attrParts.join(" "), visible_text: visibleText,
bbox: [Math.round(rect.x), Math.round(rect.y), Math.round(rect.width), Math.round(rect.height)], selector: buildSelector(el), }); } return {
viewport: { width: viewportW, height: viewportH }, document_scroll: { width: rootScrollW, height: rootScrollH }, defects, elements, }; }
"""


def _normalize_for_compare(path: Path) -> Path:
    return Path(os.path.normcase(str(path)))


def _is_same_or_relative(cand: Path, base: Path) -> bool:
    c = _normalize_for_compare(cand)
    b = _normalize_for_compare(base)
    try:
        c.relative_to(b)
        return True
    except ValueError:
        return False


def _parse_iso_ts(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _safe_telemetry_digest(value: Any) -> str:
    """Return an opaque 12-hex SHA-256 digest without raising on surrogate paths."""
    try:
        raw = str(value).encode("utf-8", errors="surrogateescape")
    except Exception:
        raw = repr(value).encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()[:12]


def validate_private_capture_path(
    path: str | Path,
    *,
    repo_root: str | Path | None = None,
) -> Path:
    """Validate that a capture path stays outside git repos and the legacy tempdir."""
    path_digest = _safe_telemetry_digest(path)
    try:
        resolved = _canonical_validate_private_capture_path(path, repo_root=repo_root)
    except PrivatePathViolationError as exc:
        _emit_visual_decision_effect(
            organ_id="fractalpus.ghost_hands.visual_qa_runner",
            action="validate_private_capture_path",
            consumer_id="fractalpus.ghost_hands.visual_qa_runner.run_visual_qa",
            activation_mechanism="private_path_containment_gate",
            before=f"unvalidated:{path_digest}",
            after="rejected:private_path_violation",
            receipt_id=f"vqa_path:{path_digest}",
            effective=False,
            crash_count=0,
            detail={
                "reason_code": "private_path_violation",
                "path_digest": path_digest,
            },
        )
        raise CaptureContainmentError(str(exc)) from exc

    raw_path = Path(path).expanduser()
    logical = Path(os.path.abspath(str(raw_path)))

    legacy_resolved = Path(tempfile.gettempdir()).resolve(strict=False) / "fractalpus_visual_qa"
    legacy_raw = Path(os.path.abspath(tempfile.gettempdir())) / "fractalpus_visual_qa"
    for candidate in (logical, resolved):
        for legacy in (legacy_resolved, legacy_raw):
            if _is_same_or_relative(candidate, legacy):
                _emit_visual_decision_effect(
                    organ_id="fractalpus.ghost_hands.visual_qa_runner",
                    action="validate_private_capture_path",
                    consumer_id="fractalpus.ghost_hands.visual_qa_runner.run_visual_qa",
                    activation_mechanism="private_path_containment_gate",
                    before=f"unvalidated:{path_digest}",
                    after="rejected:legacy_tempdir",
                    receipt_id=f"vqa_path:{path_digest}",
                    effective=False,
                    crash_count=0,
                    detail={
                        "reason_code": "legacy_tempdir",
                        "path_digest": path_digest,
                    },
                )
                raise CaptureContainmentError(
                    f"Capture path must not use legacy tempdir ({legacy}): {candidate}"
                )

    resolved_digest = _safe_telemetry_digest(resolved)
    _emit_visual_decision_effect(
        organ_id="fractalpus.ghost_hands.visual_qa_runner",
        action="validate_private_capture_path",
        consumer_id="fractalpus.ghost_hands.visual_qa_runner.run_visual_qa",
        activation_mechanism="private_path_containment_gate",
        before=f"unvalidated:{path_digest}",
        after=f"allowed:{resolved_digest}",
        receipt_id=f"vqa_path:{path_digest}",
        effective=True,
        crash_count=0,
        detail={
            "reason_code": "allowed",
            "path_digest": path_digest,
        },
    )
    return resolved


def resolve_visual_qa_capture_root(*, repo_root: str | Path | None = None) -> Path:
    """Resolve and validate the canonical private Visual QA capture root directory."""
    env_capture_root = os.environ.get("FRACTALPUS_VISUAL_QA_CAPTURE_ROOT", "").strip()
    if env_capture_root:
        return validate_private_capture_path(Path(env_capture_root).expanduser(), repo_root=repo_root)

    env_ops_root = os.environ.get("FRACTALPUS_OPS_ROOT", "").strip()
    if env_ops_root:
        return validate_private_capture_path(
            Path(env_ops_root).expanduser() / "dogfood" / "visual_qa",
            repo_root=repo_root,
        )

    return validate_private_capture_path(
        Path.home() / ".local" / "share" / "fractalpus" / "dogfood" / "visual_qa",
        repo_root=repo_root,
    )


def write_capture_metadata(
    capture_path: str | Path,
    *,
    capture_root: str | Path,
    codec: str = DEFAULT_CAPTURE_CODEC,
    quality: int | None = DEFAULT_CAPTURE_QUALITY,
    max_ring_buffer_bytes: int = DEFAULT_RING_BUFFER_MAX_BYTES,
    ttl_hours: float = DEFAULT_CAPTURE_TTL_HOURS,
    sha256: str | None = None,
    size_bytes: int | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Atomically write `<capture_path>.meta.json` sidecar metadata."""
    cap_path = Path(capture_path)
    norm_codec = codec.strip().lower()
    if norm_codec == "jpg":
        norm_codec = "jpeg"

    if (size_bytes is None or sha256 is None) and cap_path.is_file():
        try:
            data = cap_path.read_bytes()
        except OSError:
            data = None
        if data is not None:
            if size_bytes is None:
                size_bytes = len(data)
            if sha256 is None:
                sha256 = hashlib.sha256(data).hexdigest()

    now_dt = datetime.now(timezone.utc)
    expires_dt = now_dt + timedelta(hours=float(ttl_hours))
    meta_dict: dict[str, Any] = {
        "schema_version": CAPTURE_META_SCHEMA_VERSION,
        "created_utc": now_dt.isoformat(),
        "expires_utc": expires_dt.isoformat(),
        "ttl_hours": float(ttl_hours),
        "codec": norm_codec,
        "quality": int(quality) if (norm_codec == "jpeg" and quality is not None) else None,
        "max_ring_buffer_bytes": int(max_ring_buffer_bytes),
        "size_bytes": int(size_bytes) if size_bytes is not None else 0,
        "sha256": sha256,
        "capture_root": str(capture_root),
    }
    meta_path = Path(str(cap_path) + ".meta.json")
    meta_receipt = (
        f"vqa_meta:{sha256[:12]}"
        if sha256
        else f"vqa_meta:{hashlib.sha256(str(meta_path).encode('utf-8')).hexdigest()[:12]}"
    )
    try:
        _atomic_write_text(
            meta_path,
            json.dumps(meta_dict, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        )
    except Exception as exc:
        _emit_visual_decision_effect(
            organ_id="fractalpus.ghost_hands.visual_qa_runner",
            action="write_capture_metadata",
            consumer_id="fractalpus.ghost_hands.visual_qa_runner.enforce_capture_ring_buffer",
            activation_mechanism="capture_metadata_sidecar_write",
            before=f"meta_missing:{meta_path.name}",
            after=f"write_error:{type(exc).__name__}",
            receipt_id=meta_receipt,
            effective=False,
            detail={"meta_path": str(meta_path), "error": str(exc)},
        )
        raise
    _emit_visual_decision_effect(
        organ_id="fractalpus.ghost_hands.visual_qa_runner",
        action="write_capture_metadata",
        consumer_id="fractalpus.ghost_hands.visual_qa_runner.enforce_capture_ring_buffer",
        activation_mechanism="capture_metadata_sidecar_write",
        before=f"meta_missing:{meta_path.name}",
        after=f"meta_written:{meta_path.name}:{meta_dict['size_bytes']}",
        receipt_id=meta_receipt,
        effective=True,
        detail={"codec": norm_codec, "size_bytes": meta_dict["size_bytes"]},
    )
    return meta_path, meta_dict


def enforce_capture_ring_buffer(
    capture_root: str | Path,
    *,
    max_bytes: int = DEFAULT_RING_BUFFER_MAX_BYTES,
    ttl_hours: float = DEFAULT_CAPTURE_TTL_HOURS,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Enforce TTL expiry and FIFO byte budget on capture images and their .meta.json sidecars."""
    ring_receipt = f"vqa_ring:{hashlib.sha256(str(capture_root).encode('utf-8')).hexdigest()[:12]}"
    try:
        resolved_root = validate_private_capture_path(capture_root)
    except CaptureContainmentError as exc:
        _emit_visual_decision_effect(
            organ_id="fractalpus.ghost_hands.visual_qa_runner",
            action="enforce_capture_ring_buffer",
            consumer_id="fractalpus.ghost_hands.visual_qa_runner.run_visual_qa",
            activation_mechanism="capture_ring_buffer_ttl_fifo",
            before=f"root={capture_root}",
            after=f"rejected:{type(exc).__name__}",
            receipt_id=ring_receipt,
            effective=False,
            detail={"error": str(exc)},
        )
        raise
    max_bytes_i = int(max_bytes)
    if not resolved_root.exists():
        _emit_visual_decision_effect(
            organ_id="fractalpus.ghost_hands.visual_qa_runner",
            action="enforce_capture_ring_buffer",
            consumer_id="fractalpus.ghost_hands.visual_qa_runner.run_visual_qa",
            activation_mechanism="capture_ring_buffer_ttl_fifo",
            before=f"root_missing:max_bytes={max_bytes_i}",
            after="remaining=0:bytes=0:evicted=0",
            receipt_id=ring_receipt,
            effective=True,
        )
        return {
            "capture_root": str(resolved_root),
            "evicted_expired": [],
            "evicted_fifo": [],
            "remaining_files": 0,
            "remaining_bytes": 0,
            "max_bytes": max_bytes_i,
        }

    current_ts = float(now_ts) if now_ts is not None else time.time()
    ttl_seconds = float(ttl_hours) * 3600.0
    entries: list[dict[str, Any]] = []

    try:
        dir_entries = list(resolved_root.iterdir())
    except OSError as exc:
        _emit_visual_decision_effect(
            organ_id="fractalpus.ghost_hands.visual_qa_runner",
            action="enforce_capture_ring_buffer",
            consumer_id="fractalpus.ghost_hands.visual_qa_runner.run_visual_qa",
            activation_mechanism="capture_ring_buffer_ttl_fifo",
            before=f"root={resolved_root}:max_bytes={max_bytes_i}",
            after=f"iterdir_error:{type(exc).__name__}",
            receipt_id=ring_receipt,
            effective=False,
            detail={"error": str(exc)},
        )
        return {
            "capture_root": str(resolved_root),
            "evicted_expired": [],
            "evicted_fifo": [],
            "remaining_files": 0,
            "remaining_bytes": 0,
            "max_bytes": max_bytes_i,
        }

    for entry in dir_entries:
        if entry.is_symlink():
            continue
        if not entry.is_file():
            continue
        if entry.suffix.lower() not in _CAPTURE_IMAGE_SUFFIXES:
            continue
        entry_resolved = entry.resolve(strict=False)
        if not _is_same_or_relative(entry_resolved, resolved_root):
            continue

        try:
            st = entry.stat()
        except OSError:
            continue
        img_size = st.st_size
        mtime = st.st_mtime

        meta_path = Path(str(entry) + ".meta.json")
        meta_valid = False
        meta_size = 0
        expires_ts: float | None = None
        created_ts: float | None = None
        if meta_path.exists() and not meta_path.is_symlink() and meta_path.is_file():
            meta_resolved = meta_path.resolve(strict=False)
            if _is_same_or_relative(meta_resolved, resolved_root):
                meta_valid = True
                try:
                    meta_size = meta_path.stat().st_size
                    meta_payload = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(meta_payload, dict):
                        expires_ts = _parse_iso_ts(meta_payload.get("expires_utc"))
                        created_ts = _parse_iso_ts(meta_payload.get("created_utc"))
                except (OSError, ValueError, TypeError):
                    pass

        is_expired = False
        if expires_ts is not None and current_ts >= expires_ts:
            is_expired = True
        elif current_ts - mtime > ttl_seconds:
            is_expired = True

        entries.append(
            {
                "path": entry,
                "meta_path": meta_path if meta_valid else None,
                "size": img_size + meta_size,
                "sort_ts": created_ts if created_ts is not None else mtime,
                "name": entry.name,
                "expired": is_expired,
            }
        )

    def _unlink_entry(item: dict[str, Any]) -> None:
        try:
            item["path"].unlink()
        except OSError:
            pass
        mp = item["meta_path"]
        if mp is not None:
            try:
                mp.unlink()
            except OSError:
                pass

    evicted_expired: list[str] = []
    remaining: list[dict[str, Any]] = []
    for item in entries:
        if item["expired"]:
            _unlink_entry(item)
            evicted_expired.append(item["name"])
        else:
            remaining.append(item)

    total_bytes = sum(item["size"] for item in remaining)
    evicted_fifo: list[str] = []
    if total_bytes > max_bytes_i:
        remaining.sort(key=lambda x: (x["sort_ts"], x["name"]))
        kept: list[dict[str, Any]] = []
        for item in remaining:
            if total_bytes > max_bytes_i:
                _unlink_entry(item)
                total_bytes -= item["size"]
                evicted_fifo.append(item["name"])
            else:
                kept.append(item)
        remaining = kept

    _emit_visual_decision_effect(
        organ_id="fractalpus.ghost_hands.visual_qa_runner",
        action="enforce_capture_ring_buffer",
        consumer_id="fractalpus.ghost_hands.visual_qa_runner.run_visual_qa",
        activation_mechanism="capture_ring_buffer_ttl_fifo",
        before=f"entries={len(entries)}:max_bytes={max_bytes_i}",
        after=(
            f"remaining={len(remaining)}:bytes={max(0, total_bytes)}"
            f":evicted={len(evicted_expired) + len(evicted_fifo)}"
        ),
        receipt_id=ring_receipt,
        effective=True,
        detail={
            "evicted_expired_count": len(evicted_expired),
            "evicted_fifo_count": len(evicted_fifo),
            "remaining_files": len(remaining),
            "remaining_bytes": max(0, total_bytes),
        },
    )
    return {
        "capture_root": str(resolved_root),
        "evicted_expired": evicted_expired,
        "evicted_fifo": evicted_fifo,
        "remaining_files": len(remaining),
        "remaining_bytes": max(0, total_bytes),
        "max_bytes": max_bytes_i,
    }


def _is_loopback_host(hostname: str) -> bool:
    """Return True strictly for localhost or loopback IP addresses."""
    host = hostname.lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate_and_resolve_target(
    target: str,
    repo_root: str | Path | None = None,
) -> tuple[str, str, str, Path | None]:
    """Validate target strictly and return (navigate_url, app_origin, route_pattern, resolved_file)."""
    if not isinstance(target, str) or not target.strip():
        raise ValueError("Visual QA target must be a non-empty string")

    raw_target = target.strip()
    lower_target = raw_target.lower()

    if lower_target.startswith(("http://", "https://")):
        parsed = urlsplit(raw_target)
        normalized_origin = normalize_origin(raw_target)
        hostname = parsed.hostname
        if not hostname or not _is_loopback_host(hostname):
            raise BlockedOriginError(
                f"Visual QA HTTP(S) target must use a strict loopback host (got {hostname!r})",
                details={"target": raw_target, "origin": normalized_origin, "hostname": hostname},
            )
        route_pattern = parsed.path or "/"
        return raw_target, normalized_origin, route_pattern, None

    if lower_target.startswith("file://"):
        parsed = urlsplit(raw_target)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            raise BlockedOriginError(
                f"Visual QA file:// target must not reference a remote host ({parsed.netloc!r})",
                details={"target": raw_target, "netloc": parsed.netloc},
            )
        local_path = Path(urllib.request.url2pathname(parsed.path))
        resolved = local_path.resolve()
        if not resolved.is_file():
            raise FileNotFoundError(
                errno.ENOENT,
                f"Visual QA target file not found: {resolved}",
                str(resolved),
            )
        return resolved.as_uri(), "file://local", resolved.name or "/", resolved

    if _EXPLICIT_SCHEME_RE.match(raw_target) and not _WINDOWS_DRIVE_RE.match(raw_target):
        scheme = raw_target.split(":", 1)[0].lower()
        raise BlockedOriginError(
            f"Unsupported URL scheme for Visual QA target: {scheme!r}",
            details={"target": raw_target, "scheme": scheme},
        )

    candidate = Path(raw_target).expanduser()
    if not candidate.is_file() and repo_root is not None and not candidate.is_absolute():
        repo_candidate = Path(repo_root) / raw_target
        if repo_candidate.is_file():
            candidate = repo_candidate
    if not candidate.is_file():
        raise FileNotFoundError(
            errno.ENOENT,
            f"Visual QA target file not found: {target}",
            str(candidate),
        )

    resolved = candidate.resolve()
    route_pattern = resolved.name or "/"
    if repo_root is not None:
        try:
            route_pattern = "/" + resolved.relative_to(Path(repo_root).resolve()).as_posix()
        except ValueError:
            pass
    return resolved.as_uri(), "file://local", route_pattern, resolved


def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 LF text to *path* using a sibling temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _slugify(value: str, default: str = "target", max_len: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "_", value.lower()).strip("_-")
    if not slug:
        return default
    return slug[:max_len]


def _write_trace(
    trace_path: Path,
    *,
    target_label: str,
    ok: bool,
    start_ns: int,
) -> None:
    """Write a trace file atomically (canonical v1 NDJSON for .ndjson/.jsonl, JSON object otherwise)."""
    run_digest = hashlib.sha256(f"{target_label}:{start_ns}".encode("utf-8")).hexdigest()[:10]
    run_slug = f"vqa_{run_digest}"
    target_slug = _slugify(target_label, default="page")
    t0 = max(0, start_ns // 1000)

    def _ev(
        seq: int,
        kind: str,
        *,
        ref: int | None = None,
        approval: int | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        return {
            "v": 1,
            "run": run_slug,
            "seq": seq,
            "t_us": t0 + seq,
            "source": "sim",
            "agent": "visual_qa",
            "task": "visual_qa_audit",
            "seat": 0,
            "epoch": 0,
            "scene": 0,
            "target": target_slug,
            "branch": "main",
            "approval": approval,
            "kind": kind,
            "ref": ref,
            "reason": reason,
        }

    if ok:
        events = [
            _ev(0, "observe"),
            _ev(1, "approve", ref=0),
            _ev(2, "dispatch", ref=0, approval=1),
            _ev(3, "verify", ref=2),
        ]
    else:
        events = [
            _ev(0, "observe"),
            _ev(1, "block", ref=0, reason="visual_defect"),
        ]

    if trace_path.suffix.lower() in {".ndjson", ".jsonl"}:
        content = serialize_trace_v1(events)
    else:
        payload = {
            "v": 1,
            "run": run_slug,
            "ok": ok,
            "target": target_label,
            "events": events,
        }
        content = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    _atomic_write_text(trace_path, content)

class _StaticHtmlFallbackParser(HTMLParser):
    """Stdlib HTML parser fallback when Playwright/Chromium is unavailable."""

    def __init__(self, base_file: Path | None) -> None:
        super().__init__(convert_charrefs=True)
        self.base_file = base_file
        self.elements: list[dict[str, Any]] = []
        self.defects: list[dict[str, Any]] = []
        self._skip_depth = 0
        self._active_stack: list[dict[str, Any]] = []
        self._counter = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l in _SKIP_TEXT_TAGS:
            self._skip_depth += 1
            return

        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag_l == "img":
            self._check_local_image(attr_map)

        role = attr_map.get("role", "").strip().lower()
        input_type = attr_map.get("type", "").strip().lower()
        is_hidden_input = tag_l == "input" and input_type == "hidden"
        should_index = (
            not is_hidden_input
            and (tag_l in _FALLBACK_TAGS or role in _FALLBACK_ROLES)
        )
        if should_index:
            idx = self._counter
            self._counter += 1
            role_tag = role or tag_l
            id_raw = attr_map.get("id") or attr_map.get("data-testid") or attr_map.get("name") or ""
            id_slug = _slugify(id_raw, default="", max_len=32)
            elem_key = f"{role_tag}_{idx}_{id_slug}" if id_slug else f"{role_tag}_{idx}"
            selector = f"#{attr_map['id']}" if attr_map.get("id") else tag_l
            attr_parts = [f"{k}={attr_map[k][:80]}" for k in ("id", "name", "type", "aria-label", "data-testid", "placeholder", "alt", "href", "src", "title") if attr_map.get(k)]
            fallback_text = attr_map.get("aria-label") or attr_map.get("alt") or attr_map.get("placeholder") or attr_map.get("title") or ""
            entry: dict[str, Any] = {
                "element_key": elem_key,
                "role_tag": role_tag,
                "attrs": " ".join(attr_parts),
                "visible_text": fallback_text.strip()[:200],
                "bbox": None,
                "selector": selector,
                "_tag": tag_l,
                "_text_parts": [],
            }
            self.elements.append(entry)
            if tag_l not in {"img", "input"}:
                self._active_stack.append(entry)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in _SKIP_TEXT_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        for idx in range(len(self._active_stack) - 1, -1, -1):
            if self._active_stack[idx]["_tag"] == tag_l:
                entry = self._active_stack.pop(idx)
                joined = " ".join(entry["_text_parts"]).strip()
                if joined:
                    entry["visible_text"] = re.sub(r"\s+", " ", joined)[:200]
                break

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        text = data.strip()
        if not text:
            return
        for entry in self._active_stack:
            entry["_text_parts"].append(text)

    def _add_img_defect(self, selector: str, elem_desc: str, detail: str) -> None:
        self.defects.append({"kind": "broken_image", "severity": "error", "selector": selector, "element": elem_desc, "detail": detail, "source": "static_html_fallback"})

    def _check_local_image(self, attr_map: dict[str, str]) -> None:
        src = attr_map.get("src", "").strip()
        selector = f"#{attr_map['id']}" if attr_map.get("id") else "img"
        elem_desc = f"<img#{attr_map['id']}>" if attr_map.get("id") else "<img>"
        if not src:
            self._add_img_defect(selector, elem_desc, "Image element has empty src attribute")
            return
        lower_src = src.lower()
        if self.base_file is None or lower_src.startswith(("data:", "http://", "https://", "blob:")):
            return
        if lower_src.startswith("file://"):
            parsed = urlsplit(src)
            if parsed.netloc and parsed.netloc.lower() != "localhost":
                return
            img_path = Path(urllib.request.url2pathname(parsed.path))
        else:
            clean_rel = urlsplit(src).path
            if not clean_rel:
                return
            img_path = self.base_file.parent / urllib.request.url2pathname(clean_rel)
        if not img_path.resolve().is_file():
            self._add_img_defect(selector, elem_desc, f'Local image file not found: "{src}" (resolved to {img_path})')

    def finalize(self) -> list[dict[str, Any]]:
        for entry in self.elements:
            parts = entry.pop("_text_parts", [])
            entry.pop("_tag", None)
            if parts and not entry["visible_text"]:
                entry["visible_text"] = re.sub(r"\s+", " ", " ".join(parts))[:200]
        return self.elements


def _capture_with_playwright(
    navigate_url: str,
    screenshot_file: Path,
    *,
    codec: str = DEFAULT_CAPTURE_CODEC,
    quality: int = DEFAULT_CAPTURE_QUALITY,
) -> tuple[str, str, dict[str, Any]]:
    """Capture a 1280x720 screenshot and run the injected DOM geometry audit."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(
                viewport={"width": _VIEWPORT_WIDTH, "height": _VIEWPORT_HEIGHT},
                device_scale_factor=1,
            )
            page = context.new_page()
            page.goto(navigate_url, wait_until="load", timeout=15000)
            final_parsed = urlsplit(page.url)
            if final_parsed.scheme.lower() in {"http", "https"} and (
                not final_parsed.hostname or not _is_loopback_host(final_parsed.hostname)
            ):
                raise BlockedOriginError(
                    f"Blocked redirect to non-loopback origin: {page.url}",
                    details={"redirect_url": page.url},
                )
            try:
                page.wait_for_timeout(150)
                page.evaluate(
                    """() => Promise.all(
                        Array.from(document.images || []).map(img =>
                            img.complete ? Promise.resolve() : new Promise(resolve => {
                                img.addEventListener('load', resolve, { once: true });
                                img.addEventListener('error', resolve, { once: true });
                                setTimeout(resolve, 1500);
                            })
                        )
                    )"""
                )
            except Exception:
                pass
            screenshot_file.parent.mkdir(parents=True, exist_ok=True)
            norm_codec = codec.strip().lower()
            if norm_codec in {"jpeg", "jpg"}:
                page.screenshot(
                    path=str(screenshot_file),
                    full_page=False,
                    type="jpeg",
                    quality=int(quality),
                )
            else:
                page.screenshot(path=str(screenshot_file), full_page=False, type="png")
            audit_payload = page.evaluate(_DOM_AUDIT_JS)
        finally:
            browser.close()

    screenshot_bytes = screenshot_file.read_bytes()
    screenshot_sha256 = hashlib.sha256(screenshot_bytes).hexdigest()
    return str(screenshot_file), screenshot_sha256, audit_payload


class _LoopbackOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent HTTP fallback fetches from redirecting off loopback hosts."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved = urljoin(req.full_url, newurl)
        parsed = urlsplit(resolved)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname or not _is_loopback_host(parsed.hostname):
            raise BlockedOriginError(
                f"Blocked redirect to non-loopback origin: {resolved}",
                details={"redirect_url": resolved},
            )
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _capture_static_fallback(
    navigate_url: str,
    resolved_file: Path | None,
    playwright_error: str,
) -> dict[str, Any]:
    """Static HTML fallback when Playwright or headless Chromium is unavailable."""
    html_text = ""
    fetch_error: str | None = None
    if resolved_file is not None:
        try:
            html_text = resolved_file.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            fetch_error = f"{type(exc).__name__}: {exc}"
    else:
        opener = urllib.request.build_opener(_LoopbackOnlyRedirectHandler)
        try:
            with opener.open(navigate_url, timeout=5) as resp:
                raw = resp.read(2 * 1024 * 1024)
                html_text = raw.decode("utf-8", errors="replace")
        except BlockedOriginError:
            raise
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            fetch_error = f"{type(exc).__name__}: {exc}"

    parser = _StaticHtmlFallbackParser(base_file=resolved_file)
    if html_text:
        parser.feed(html_text)
        parser.close()
    elements = parser.finalize()
    return {
        "viewport": {"width": _VIEWPORT_WIDTH, "height": _VIEWPORT_HEIGHT},
        "document_scroll": None,
        "defects": parser.defects,
        "elements": elements,
        "fallback_reason": playwright_error,
        "fetch_error": fetch_error,
    }


def _index_and_benchmark_elements(
    elements: list[dict[str, Any]],
    *,
    db_path: str | Path | None,
    app_origin: str,
    route_pattern: str,
) -> tuple[int, float, float]:
    """Index extracted elements into ElementStore and measure Tier-0/BM25F lookup latency."""
    store_target: str | Path = db_path if db_path is not None else ":memory:"
    with ElementStore(store_target) as store:
        for elem in elements:
            store.upsert(
                app_origin,
                route_pattern,
                elem["element_key"],
                role_tag=elem["role_tag"],
                attrs=elem["attrs"],
                visible_text=elem["visible_text"],
                bbox=elem["bbox"],
                viewport_hash=_VIEWPORT_HASH,
                locator={"css": elem["selector"]},
            )

        probes: list[str] = []
        for elem in elements:
            query_text = (elem["visible_text"] or elem["attrs"] or elem["role_tag"] or elem["element_key"]).strip()
            if query_text:
                probes.append(query_text[:120])
            if len(probes) >= _MAX_LOOKUP_PROBES:
                break

        if not probes:
            return len(elements), 0.0, 1.0

        timings_ms: list[float] = []
        resolved = 0
        for query_text in probes:
            t0 = time.perf_counter()
            tier0_hit = store.lookup_tier0(
                query_text,
                app_origin=app_origin,
                route_pattern=route_pattern,
                viewport_hash=_VIEWPORT_HASH,
            )
            if tier0_hit is not None:
                resolved += 1
            else:
                hits = store.search(
                    query_text,
                    app_origin=app_origin,
                    route_pattern=route_pattern,
                    viewport_hash=_VIEWPORT_HASH,
                    limit=1,
                )
                if hits:
                    resolved += 1
            timings_ms.append((time.perf_counter() - t0) * 1000.0)

        timings_ms.sort()
        p99_idx = min(len(timings_ms) - 1, max(0, math.ceil(0.99 * len(timings_ms)) - 1))
        p99_ms = round(timings_ms[p99_idx], 4)
        resolution_rate = round(resolved / len(probes), 4)
        return len(elements), p99_ms, resolution_rate


def _resolve_default_ask_pack() -> Callable[..., Any]:
    from fractalpus.jev_adapter import ask_pack

    return ask_pack


def _run_vision_audit(
    vision_mode: str,
    screenshot_path: str | None,
    *,
    pyramid_cls: Any | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Run optional Jev Visual Pyramid inspection without ever crashing or discarding DOM defects."""
    if vision_mode == "dom-only":
        return (
            {
                "skipped": True,
                "mode": "dom-only",
                "status": "skipped",
                "defects_found": 0,
                "cost_usd": 0.0,
            },
            [],
        )

    if screenshot_path is None:
        return (
            {
                "skipped": True,
                "mode": "jev-pyramid",
                "status": "degraded",
                "reason": "no_screenshot_available",
                "defects_found": 0,
                "cost_usd": 0.0,
            },
            [],
        )

    try:
        ask_pack = _resolve_default_ask_pack()
        cls = pyramid_cls if pyramid_cls is not None else JevVisualPyramid
        pyramid = cls(ask_pack_fn=ask_pack)
        result = pyramid.inspect_visual_defects(
            screenshot_path,
            rubric=(
                "Inspect for visual defects: horizontal overflow, element occlusion or overlap, "
                "broken or missing images, zero-size interactive controls, clipped or truncated text, "
                "or layout corruption."
            ),
            budget=VisionSearchBudget(
                max_requests=64,
                max_tiles=64,
                max_cost_usd=50.0,
                max_seconds=180.0,
            ),
        )
    except KillSwitchError:
        raise
    except Exception as exc:
        return (
            {
                "skipped": False,
                "mode": "jev-pyramid",
                "status": "degraded",
                "abstained": True,
                "abstain_reason": "jev_unavailable",
                "error": f"{type(exc).__name__}: {exc}",
                "defects_found": 0,
                "requests_made": 0,
                "cost_usd": 0.0,
                "answered_model": None,
            },
            [],
        )

    vision_defects: list[dict[str, Any]] = []
    for match in result.matches:
        vision_defects.append(
            {
                "kind": match.label or "visual_defect",
                "severity": (match.severity or "warning").lower(),
                "selector": f"tile:{match.tile_id}",
                "element": f"bbox:{list(match.bbox_px)}",
                "detail": f"{match.query} (confidence={match.confidence:.2f}, noul={match.noul:.2f})",
                "source": "jev_vision",
                "bbox_px": list(match.bbox_px),
            }
        )

    status = "abstained" if (result.abstained and not result.matches) else "ok"
    return (
        {
            "skipped": False,
            "mode": "jev-pyramid",
            "status": status,
            "abstained": bool(result.abstained),
            "abstain_reason": result.abstain_reason,
            "defects_found": len(result.matches),
            "requests_made": int(result.requests_made),
            "cost_usd": round(float(result.estimated_cost_usd), 6),
            "answered_model": result.answered_model,
        },
        vision_defects,
    )


def _build_assertions(defects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Summarize deterministic DOM/visual checks as structured assertion records."""
    checks = (
        ("horizontal_overflow", True),
        ("element_occlusion", True),
        ("broken_image", True),
        ("zero_size_control", True),
        ("clipped_text", False),
    )
    assertions: list[dict[str, Any]] = []
    for kind, any_blocks in checks:
        matching = [d for d in defects if d.get("kind") == kind]
        blocking = [
            d for d in matching if str(d.get("severity", "")).lower() in _BLOCKING_SEVERITIES
        ]
        passed = (len(matching) == 0) if any_blocks else (len(blocking) == 0)
        assertions.append(
            {
                "name": kind,
                "passed": passed,
                "defect_count": len(matching),
                "blocking_count": len(blocking),
            }
        )
    return assertions


def run_visual_qa(
    *,
    target: str,
    out_path: str | Path | None = None,
    db_path: str | Path | None = None,
    trace_path: str | Path | None = None,
    cul_bin: str | Path | None = None,
    vision_mode: str = "jev-pyramid",
    kill_switch_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    screenshot_format: str | None = None,
    jpeg_quality: int = DEFAULT_CAPTURE_QUALITY,
    max_ring_buffer_bytes: int = DEFAULT_RING_BUFFER_MAX_BYTES,
    ttl_hours: float = DEFAULT_CAPTURE_TTL_HOURS,
) -> dict[str, Any]:
    """Run the real v3 Visual-QA pipeline against a local file or loopback HTTP(S) target."""
    _ = cul_bin  # Reserved for compatibility with caller contract.
    target_digest = _safe_telemetry_digest(target)
    run_receipt_fallback = f"vqa_run:{_safe_telemetry_digest(f'{target}:{vision_mode}')}"

    try:
        # 1. Fail-closed validation BEFORE launching Playwright or touching files.
        _assert_kill_switch_clear(kill_switch_path=kill_switch_path, repo_root=repo_root)
        if not isinstance(vision_mode, str) or vision_mode not in _VALID_VISION_MODES:
            raise ValueError(
                f"Unsupported vision_mode: {vision_mode!r}. Expected one of {sorted(_VALID_VISION_MODES)}."
            )
        navigate_url, app_origin, route_pattern, resolved_file = _validate_and_resolve_target(
            target, repo_root=repo_root
        )

        t_start = time.perf_counter()
        start_ns = time.time_ns()

        # 2. Private capture containment & Option B codec resolution BEFORE launching Playwright.
        effective_repo_root = (
            repo_root
            if (repo_root is not None and (Path(repo_root) / ".git").exists())
            else None
        )
        norm_fmt = screenshot_format.strip().lower() if isinstance(screenshot_format, str) else None
        if out_path is None:
            capture_root = resolve_visual_qa_capture_root(repo_root=effective_repo_root)
            codec = "png" if norm_fmt == "png" else DEFAULT_CAPTURE_CODEC
            sha12 = hashlib.sha256(target.strip().encode("utf-8")).hexdigest()[:12]
            screenshot_file = capture_root / f"{sha12}{'.png' if codec == 'png' else '.jpg'}"
            validate_private_capture_path(screenshot_file, repo_root=effective_repo_root)
        else:
            validate_private_capture_path(out_path, repo_root=effective_repo_root)
            out_p = Path(out_path)
            out_suffix = out_p.suffix.lower()
            if norm_fmt in {"jpeg", "jpg"}:
                codec = "jpeg"
                screenshot_file = out_p.with_suffix(".jpg")
            elif norm_fmt == "png":
                codec = "png"
                screenshot_file = out_p.with_suffix(".png")
            elif out_suffix in {".jpg", ".jpeg"}:
                codec = "jpeg"
                screenshot_file = out_p
            elif out_suffix in {".json", ".png"}:
                codec = "png"
                screenshot_file = out_p.with_suffix(".png")
            else:
                codec = DEFAULT_CAPTURE_CODEC
                screenshot_file = out_p.with_suffix(".jpg")
            validate_private_capture_path(screenshot_file, repo_root=effective_repo_root)
            capture_root = screenshot_file.parent

        # 3. Real visual capture via Playwright headless Chromium (+ clean static fallback).
        screenshot_path: str | None = None
        screenshot_sha256: str | None = None
        screenshot_meta_path: str | None = None
        capture_backend = "playwright"
        try:
            screenshot_path, screenshot_sha256, audit_payload = _capture_with_playwright(
                navigate_url,
                screenshot_file,
                codec=codec,
                quality=jpeg_quality,
            )
            meta_path, _ = write_capture_metadata(
                screenshot_file,
                capture_root=capture_root,
                codec=codec,
                quality=jpeg_quality if codec == "jpeg" else None,
                max_ring_buffer_bytes=max_ring_buffer_bytes,
                ttl_hours=ttl_hours,
                sha256=screenshot_sha256,
            )
            screenshot_meta_path = str(meta_path)
            enforce_capture_ring_buffer(
                capture_root,
                max_bytes=max_ring_buffer_bytes,
                ttl_hours=ttl_hours,
            )
        except BlockedOriginError:
            raise
        except Exception as exc:
            capture_backend = "static_html_fallback"
            screenshot_path = None
            screenshot_sha256 = None
            screenshot_meta_path = None
            audit_payload = _capture_static_fallback(
                navigate_url,
                resolved_file,
                playwright_error=f"{type(exc).__name__}: {exc}",
            )

        defects: list[dict[str, Any]] = list(audit_payload.get("defects", []))
        elements: list[dict[str, Any]] = list(audit_payload.get("elements", []))
        fetch_error = audit_payload.get("fetch_error")
        if fetch_error:
            defects.append(
                {
                    "kind": "capture_error",
                    "severity": "error",
                    "selector": "document",
                    "element": target,
                    "detail": f"Failed to load target: {fetch_error}",
                    "source": "dom_geometry",
                }
            )

        # 4. ElementStore BM25F indexing & lookup latency measurement.
        elements_indexed, element_store_p99_ms, zero_dollar_rate = _index_and_benchmark_elements(
            elements,
            db_path=db_path,
            app_origin=app_origin,
            route_pattern=route_pattern,
        )
        if fetch_error:
            zero_dollar_rate = 0.0

        # 5. Optional Jev Vision Pyramid inspection (never crashes or discards DOM defects).
        vision_audit, vision_defects = _run_vision_audit(vision_mode, screenshot_path)
        defects.extend(vision_defects)

        assertions = _build_assertions(defects)
        if fetch_error:
            assertions.append(
                {
                    "name": "capture_succeeded",
                    "passed": False,
                    "defect_count": 1,
                    "blocking_count": 1,
                    "detail": fetch_error,
                }
            )
        else:
            assertions.append(
                {
                    "name": "capture_succeeded",
                    "passed": True,
                    "defect_count": 0,
                    "blocking_count": 0,
                }
            )
        blocking_defects = [
            d for d in defects if str(d.get("severity", "")).lower() in _BLOCKING_SEVERITIES
        ]
        ok = len(blocking_defects) == 0

        dom_audit: dict[str, Any] = {
            "capture_backend": capture_backend,
            "viewport": audit_payload.get("viewport"),
            "document_scroll": audit_payload.get("document_scroll"),
            "defect_count": sum(1 for d in defects if d.get("source") != "jev_vision"),
            "blocking_count": sum(
                1
                for d in defects
                if d.get("source") != "jev_vision"
                and str(d.get("severity", "")).lower() in _BLOCKING_SEVERITIES
            ),
            "elements_found": len(elements),
        }
        if capture_backend == "static_html_fallback":
            dom_audit["fallback_reason"] = audit_payload.get("fallback_reason")
            if audit_payload.get("fetch_error"):
                dom_audit["fetch_error"] = audit_payload["fetch_error"]

        trace_path_str: str | None = None
        if trace_path is not None:
            trace_file = Path(trace_path)
            _write_trace(trace_file, target_label=route_pattern, ok=ok, start_ns=start_ns)
            trace_path_str = str(trace_file)

        out_path_str: str | None = str(Path(out_path)) if out_path is not None else None
        latency_ms = round((time.perf_counter() - t_start) * 1000.0, 2)

        result: dict[str, Any] = {
            "ok": ok,
            "target": target,
            "vision_mode": vision_mode,
            "capture_backend": capture_backend,
            "screenshot_path": screenshot_path,
            "screenshot_sha256": screenshot_sha256,
            "screenshot_codec": codec,
            "screenshot_meta_path": screenshot_meta_path,
            "capture_root": str(capture_root),
            "defects": defects,
            "assertions": assertions,
            "elements_indexed": elements_indexed,
            "element_store_p99_ms": element_store_p99_ms,
            "zero_dollar_local_resolution_rate": zero_dollar_rate,
            "dom_audit": dom_audit,
            "vision_audit": vision_audit,
            "trace_path": trace_path_str,
            "out_path": out_path_str,
            "latency_ms": latency_ms,
        }

        if out_path is not None and Path(out_path).resolve(strict=False) != screenshot_file.resolve(strict=False):
            _atomic_write_text(
                Path(out_path),
                json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
            )
    except Exception as exc:
        _emit_visual_decision_effect(
            organ_id="fractalpus.ghost_hands.visual_qa_runner",
            action="run_visual_qa",
            consumer_id="fractalpus.ghost_hands.visual_qa_runner",
            activation_mechanism="visual_qa_pipeline_audit",
            before=f"target={target_digest}:mode={vision_mode}",
            after=f"exception:{type(exc).__name__}",
            receipt_id=run_receipt_fallback,
            effective=False,
            crash_count=1,
            detail={
                "reason_code": "exception",
                "error_type": type(exc).__name__,
                "target_digest": target_digest,
            },
        )
        raise

    _emit_visual_decision_effect(
        organ_id="fractalpus.ghost_hands.visual_qa_runner",
        action="run_visual_qa",
        consumer_id="fractalpus.ghost_hands.visual_qa_runner",
        activation_mechanism="visual_qa_pipeline_audit",
        before=f"target={target_digest}:mode={vision_mode}",
        after=f"ok={ok}:backend={capture_backend}:defects={len(defects)}",
        receipt_id=(
            f"vqa_run:{screenshot_sha256[:12]}"
            if screenshot_sha256
            else run_receipt_fallback
        ),
        effective=bool(ok),
        crash_count=0,
        detail={
            "capture_backend": capture_backend,
            "blocking_defects": len(blocking_defects),
            "elements_indexed": elements_indexed,
            "target_digest": target_digest,
        },
    )
    return result


class VisualVerificationEngine:
    """Unified canonical facade for CUL visual verification workflows."""

    def __init__(self, *, ops_dir: Path | str | None = None) -> None:
        self.ops_dir = Path(ops_dir) if ops_dir is not None else None
        self.immutable_walls = IMMUTABLE_WALLS
        self.model_slug = MODEL_SLUG_JEV_1_16_0
        self.semver = SEMVER_3_0_0

    def assert_kill_switch_clear(self, ops_dir: Path | str | None = None) -> None:
        _assert_kill_switch_clear(ops_dir if ops_dir is not None else self.ops_dir)

    def ab_diff(self, **kwargs: Any) -> Any:
        call_kwargs = dict(kwargs)
        ops_dir = call_kwargs.pop("ops_dir", None)
        self.assert_kill_switch_clear(ops_dir)
        return run_ab_diff(**call_kwargs)

    def pr_gate(self, **kwargs: Any) -> Any:
        call_kwargs = dict(kwargs)
        ops_dir = call_kwargs.pop("ops_dir", None)
        self.assert_kill_switch_clear(ops_dir)
        return run_visual_pr_gate(**call_kwargs)

    def pr_gate_safe(self, **kwargs: Any) -> Any:
        call_kwargs = dict(kwargs)
        ops_dir = call_kwargs.pop("ops_dir", None)
        self.assert_kill_switch_clear(ops_dir)
        return run_visual_pr_gate_safe(**call_kwargs)

    def visual_qa(self, **kwargs: Any) -> Any:
        call_kwargs = dict(kwargs)
        ops_dir = call_kwargs.pop("ops_dir", None)
        self.assert_kill_switch_clear(ops_dir)
        return run_visual_qa(**call_kwargs)

    def verify_r7(self, **kwargs: Any) -> Any:
        return verify_r7_before_after(**kwargs)

    def emit_defect(
        self,
        *,
        jsonl_path: Path | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        record = build_dogfood_defect_record(**kwargs)
        if jsonl_path is not None:
            append_defect_jsonl(jsonl_path, record)
        return record

