"""CUL v2 Visual PR Verification Gate (Box A + Box Z).

Pure-stdlib Python 3.10+ coarse-to-fine visual & structural regression gate
combining:
- Box A: Deterministic PNG/PPM/SVG/HTML-snapshot visual & structural checks
  with overlapping tile-grid NCC + SSIM-proxy pruning at $0.00.
- Box Z: Fail-closed kill-switch, NativeBridge zero-stealth origin consent,
  Rust DXGI ``cul_cli.exe`` owned-window capture, and budget-gated Tier-3
  VLM escalation via ``JevVisualPyramid``.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable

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
from fractalpus.cul.errors import BlockedOriginError, KillSwitchError
from fractalpus.cul.grounding_cascade import EXECUTION_KIND_LOCAL
from fractalpus.cul.jev_vision_pyramid import (
    JevVisualPyramid,
    VisionSearchBudget,
    compute_dhash_64,
    dhash_hamming_distance,
    encode_png_rgb,
    generate_overlapping_tiles,
    load_png_rgb,
)
from fractalpus.cul.native_bridge import NativeBridge
from fractalpus.cul.native_probe import probe_rust_dxgi_cul
from fractalpus.cul.privacy_rail import (
    validate_private_capture_path,
    validate_private_output_dir,
)
from fractalpus.smartscripts.trajectory_cerebellum import HOSTED_JEV_VISION_EXECUTION_KIND

try:
    from scripts.org_vitals import SEMVER_3_0_0
except Exception:
    try:
        from fractalpus.vitals.common import SEMVER_3_0_0
    except Exception:
        SEMVER_3_0_0 = "3.0.0"

__all__ = [
    "EXECUTION_KIND_LOCAL",
    "HOSTED_JEV_VISION_EXECUTION_KIND",
    "VisualPrGateConfig",
    "TileDiffResult",
    "VisualPrReceipt",
    "VisualPrGate",
    "R7OracleResult",
    "run_visual_pr_gate",
    "run_visual_pr_gate_safe",
    "format_visual_gate_error",
    "run_cli_visual_qa",
    "run_cli_auto_pr_visual_reflex",
    "compute_image_diff_metrics",
    "verify_r7_before_after",
    "append_jev_outcome",
    "load_ppm_rgb",
    "rasterize_svg_to_rgb",
    "check_svg_structural_invariants",
    "diff_html_snapshots",
]

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"
_BROKEN_LINK_RE = re.compile(r"^(?:#|javascript:|about:blank)?$", re.IGNORECASE)


def _emit_cul_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.cul.visual_pr_gate"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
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
        "crash_count": int(crash_count),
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


# ---------------------------------------------------------------------------
# Dataclasses (Frozen Contract)
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Pure-stdlib Kill-Switch & Zero-Stealth Helpers
# ---------------------------------------------------------------------------


def _assert_kill_switch_clear(kill_switch_path: str | Path | None = None) -> None:
    """Fail-closed kill-switch check via env var and sentinel file."""
    env_val = os.environ.get("FRACTALPUS_CUL_KILL_SWITCH", "").strip().lower()
    if env_val in {"1", "true", "yes", "on", "engaged"}:
        raise KillSwitchError("FRACTALPUS_CUL_KILL_SWITCH is engaged")

    candidates: list[Path] = []
    if kill_switch_path is not None:
        candidates.append(Path(kill_switch_path))
    candidates.append(Path(".ops/cul_kill_switch"))

    for path in candidates:
        if path.exists():
            raise KillSwitchError(f"Kill-switch sentinel file present: {path}")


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


# ---------------------------------------------------------------------------
# Pure-stdlib PPM (P6 / P3) Parser
# ---------------------------------------------------------------------------


def _read_raw_bytes(source: bytes | str | Path) -> bytes:
    if isinstance(source, (bytes, bytearray)):
        return bytes(source)
    return Path(source).read_bytes()


def _decode_image_rgb_from_bytes(raw: bytes) -> tuple[int, int, bytes]:
    """Decode PNG, JPEG, PPM, or SVG bytes into ``(width, height, rgb_bytes)``."""
    if raw.startswith(_PNG_MAGIC):
        if _PILImage is not None:
            if _PILPngImagePlugin is not None:
                try:
                    with _PILPngImagePlugin.PngImageFile(io.BytesIO(raw)) as im:
                        im_rgb = im if im.mode == "RGB" else im.convert("RGB")
                        w, h = im_rgb.size
                        return w, h, im_rgb.tobytes()
                except Exception:
                    pass
            try:
                with _PILImage.open(io.BytesIO(raw), formats=("PNG",)) as im:
                    im_rgb = im if im.mode == "RGB" else im.convert("RGB")
                    w, h = im_rgb.size
                    return w, h, im_rgb.tobytes()
            except Exception:
                pass
        return load_png_rgb(raw)
    if raw.startswith(_JPEG_MAGIC):
        if _PILImage is None:
            raise ValueError("JPEG decoding requires Pillow")
        try:
            with _PILImage.open(io.BytesIO(raw), formats=("JPEG",)) as im:
                im_rgb = im if im.mode == "RGB" else im.convert("RGB")
                w, h = im_rgb.size
                return w, h, im_rgb.tobytes()
        except Exception as exc:
            raise ValueError(f"Failed to decode JPEG image: {exc}") from exc
    if raw[:2] in (b"P6", b"P3"):
        return load_ppm_rgb(raw)
    text = raw.decode("utf-8", errors="replace")
    if "<svg" in text.lower():
        return rasterize_svg_to_rgb(text)
    raise ValueError("Unsupported image format; expected PNG, JPEG, PPM (P6/P3), or SVG")


def _decode_image_rgb_fast(raw: bytes) -> tuple[int, int, Any]:
    """Decode PNG/JPEG/PPM/SVG bytes into ``(width, height, rgb_bytes_or_ndarray)``.

    When Pillow and NumPy are both available, PNG/JPEG frames are decoded via Pillow
    directly into an ``(H, W, 3)`` uint8 NumPy array to avoid extra buffer copies.
    Uses ``PngImagePlugin.PngImageFile`` directly to bypass cold ``Image.init()``
    plugin scanning while honoring ``_PILImage is None`` monkeypatches.
    """
    if raw.startswith(_PNG_MAGIC) and _PILImage is not None:
        if _PILPngImagePlugin is not None:
            try:
                with _PILPngImagePlugin.PngImageFile(io.BytesIO(raw)) as im:
                    im_rgb = im if im.mode == "RGB" else im.convert("RGB")
                    w, h = im_rgb.size
                    if _np is not None:
                        arr = _np.asarray(im_rgb, dtype=_np.uint8)
                        return w, h, arr
                    return w, h, im_rgb.tobytes()
            except Exception:
                pass
        try:
            with _PILImage.open(io.BytesIO(raw), formats=("PNG",)) as im:
                im_rgb = im if im.mode == "RGB" else im.convert("RGB")
                w, h = im_rgb.size
                if _np is not None:
                    arr = _np.asarray(im_rgb, dtype=_np.uint8)
                    return w, h, arr
                return w, h, im_rgb.tobytes()
        except Exception:
            pass
    if raw.startswith(_JPEG_MAGIC):
        if _PILImage is None:
            raise ValueError("JPEG decoding requires Pillow")
        try:
            with _PILImage.open(io.BytesIO(raw), formats=("JPEG",)) as im:
                im_rgb = im if im.mode == "RGB" else im.convert("RGB")
                w, h = im_rgb.size
                if _np is not None:
                    arr = _np.asarray(im_rgb, dtype=_np.uint8)
                    return w, h, arr
                return w, h, im_rgb.tobytes()
        except Exception as exc:
            raise ValueError(f"Failed to decode JPEG image: {exc}") from exc
    return _decode_image_rgb_from_bytes(raw)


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


# ---------------------------------------------------------------------------
# Pure-stdlib SVG Structural Checker & Deterministic Rasterizer
# ---------------------------------------------------------------------------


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
        "black": (0, 0, 0),
        "white": (255, 255, 255),
        "red": (255, 0, 0),
        "green": (0, 128, 0),
        "blue": (0, 0, 255),
        "gray": (128, 128, 128),
        "grey": (128, 128, 128),
        "yellow": (255, 255, 0),
        "cyan": (0, 255, 255),
        "magenta": (255, 0, 255),
    }
    return named.get(c, default)


def check_svg_structural_invariants(svg_text: str) -> tuple[bool, list[str]]:
    """Tier-0 structural invariant check for SVG documents."""
    findings: list[str] = []
    svg_digest = hashlib.sha256((svg_text or "").encode("utf-8", errors="replace")).hexdigest()[:16]
    if not svg_text or not svg_text.strip():
        findings = ["empty_svg_document"]
        _emit_cul_decision_effect(
            action="check_svg_structural_invariants",
            consumer_id="fractalpus.cul.visual_pr_gate.VisualPrGate",
            activation_mechanism="check_svg_structural_invariants",
            before=f"len={len(svg_text or '')}",
            after="findings=1:empty_svg_document",
            receipt_id=svg_digest,
            effective=False,
            detail={"findings_count": 1},
        )
        return False, findings

    try:
        root = ET.fromstring(svg_text)
    except ET.ParseError as exc:
        findings = [f"invalid_xml:{exc}"]
        _emit_cul_decision_effect(
            action="check_svg_structural_invariants",
            consumer_id="fractalpus.cul.visual_pr_gate.VisualPrGate",
            activation_mechanism="check_svg_structural_invariants",
            before=f"len={len(svg_text)}",
            after="findings=1:invalid_xml",
            receipt_id=svg_digest,
            effective=False,
            crash_count=1,
            detail={"findings_count": 1},
        )
        return False, findings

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
    _emit_cul_decision_effect(
        action="check_svg_structural_invariants",
        consumer_id="fractalpus.cul.visual_pr_gate.VisualPrGate",
        activation_mechanism="check_svg_structural_invariants",
        before=f"len={len(svg_text)}:drawables={drawable_count}",
        after="ok" if ok else f"findings={len(findings)}",
        receipt_id=svg_digest,
        effective=ok,
        detail={"findings_count": len(findings), "drawable_count": drawable_count},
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


# ---------------------------------------------------------------------------
# Pure-stdlib HTML Snapshot Structural Diff
# ---------------------------------------------------------------------------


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
        consumer_id="fractalpus.cul.visual_pr_gate.VisualPrGate",
        activation_mechanism="diff_html_snapshots",
        before=f"base_nodes={len(p_base.nodes)}",
        after=f"ok={ok}:cand_nodes={len(p_cand.nodes)}:findings={len(findings)}",
        receipt_id=snap_digest,
        effective=ok,
        detail={"findings_count": len(findings)},
    )
    return ok, findings


# ---------------------------------------------------------------------------
# Perceptual Tile Metrics (Pure-stdlib NCC + SSIM-proxy + ROI Shift)
# ---------------------------------------------------------------------------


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
    bits = 0
    if _np is not None and isinstance(luma_2d, _np.ndarray):
        tile = luma_2d[y : y + h, x : x + w]
        grid = [[0.0] * 9 for _ in range(8)]
        for r in range(8):
            y0 = (r * h) // 8
            y1 = max(y0 + 1, ((r + 1) * h) // 8)
            for c in range(9):
                x0 = (c * w) // 9
                x1 = max(x0 + 1, ((c + 1) * w) // 9)
                grid[r][c] = float(tile[y0:y1, x0:x1].mean())
        for r in range(8):
            row = grid[r]
            for c in range(8):
                if row[c] > row[c + 1]:
                    bits |= 1 << (r * 8 + c)
        return f"{bits:016x}"

    grid_s = [[0.0] * 9 for _ in range(8)]
    for r in range(8):
        y0 = (r * h) // 8
        y1 = max(y0 + 1, ((r + 1) * h) // 8)
        for c in range(9):
            x0 = (c * w) // 9
            x1 = max(x0 + 1, ((c + 1) * w) // 9)
            total = 0.0
            cnt = 0
            for py in range(y0, min(h, y1)):
                row_off = py * w
                for px in range(x0, min(w, x1)):
                    total += luma_2d[row_off + px]
                    cnt += 1
            grid_s[r][c] = (total / cnt) if cnt > 0 else 0.0
    for r in range(8):
        row = grid_s[r]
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


def _compute_tile_metrics(luma_a: list[float], luma_b: list[float]) -> tuple[float, float, float]:
    """Return ``(mean_abs_diff, ssim_proxy, ncc_score)`` for equal-length luma vectors."""
    n = len(luma_a)
    if n == 0:
        return 0.0, 1.0, 1.0

    mad = sum(abs(a - b) for a, b in zip(luma_a, luma_b)) / n
    mean_a = sum(luma_a) / n
    mean_b = sum(luma_b) / n

    var_a = sum((a - mean_a) ** 2 for a in luma_a) / n
    var_b = sum((b - mean_b) ** 2 for b in luma_b) / n
    cov = sum((a - mean_a) * (b - mean_b) for a, b in zip(luma_a, luma_b)) / n

    denom_ncc = math.sqrt(var_a * var_b)
    if denom_ncc < 1e-12:
        ncc = 1.0 if mad < 1e-6 else 0.0
    else:
        ncc = max(-1.0, min(1.0, cov / denom_ncc))

    c1 = 0.01 ** 2
    c2 = 0.03 ** 2
    ssim_num = (2.0 * mean_a * mean_b + c1) * (2.0 * cov + c2)
    ssim_den = (mean_a ** 2 + mean_b ** 2 + c1) * (var_a + var_b + c2)
    ssim_proxy = max(0.0, min(1.0, ssim_num / ssim_den)) if ssim_den > 0 else 1.0

    return mad, ssim_proxy, ncc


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

    denom_ncc = math.sqrt(var_a * var_b)
    if denom_ncc < 1e-12:
        ncc = 1.0 if mad < 1e-6 else 0.0
    else:
        ncc = max(-1.0, min(1.0, cov / denom_ncc))

    c1 = 0.01 ** 2
    c2 = 0.03 ** 2
    ssim_num = (2.0 * mean_a * mean_b + c1) * (2.0 * cov + c2)
    ssim_den = (mean_a ** 2 + mean_b ** 2 + c1) * (var_a + var_b + c2)
    ssim_proxy = max(0.0, min(1.0, ssim_num / ssim_den)) if ssim_den > 0 else 1.0

    return mad, ssim_proxy, ncc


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
    valid_shifts: list[tuple[int, int]] = []
    for dy in range(-max_shift, max_shift + 1):
        ny = y + dy
        if ny < 0 or ny + h > img_h:
            continue
        for dx in range(-max_shift, max_shift + 1):
            nx = x + dx
            if nx < 0 or nx + w > img_w:
                continue
            valid_shifts.append((dx, dy))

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

    denom_ncc = math.sqrt(var_a * var_b)
    if denom_ncc < 1e-12:
        ncc = 1.0 if mad < 1e-6 else 0.0
    else:
        ncc = max(-1.0, min(1.0, cov / denom_ncc))

    c1 = 0.01 ** 2
    c2 = 0.03 ** 2
    ssim_num = (2.0 * mean_a * mean_b + c1) * (2.0 * cov + c2)
    ssim_den = (mean_a ** 2 + mean_b ** 2 + c1) * (var_a + var_b + c2)
    ssim_proxy = max(0.0, min(1.0, ssim_num / ssim_den)) if ssim_den > 0 else 1.0

    return mad, ssim_proxy, ncc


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
    valid_shifts: list[tuple[int, int]] = []
    for dy in range(-max_shift, max_shift + 1):
        ny = y + dy
        if ny < 0 or ny + h > img_h:
            continue
        for dx in range(-max_shift, max_shift + 1):
            nx = x + dx
            if nx < 0 or nx + w > img_w:
                continue
            valid_shifts.append((dx, dy))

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


# ---------------------------------------------------------------------------
# VisualPrGate
# ---------------------------------------------------------------------------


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
                    consumer_id="fractalpus.cul.visual_pr_gate.run_visual_pr_gate",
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
                        consumer_id="fractalpus.cul.visual_pr_gate.run_visual_pr_gate",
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
                consumer_id="fractalpus.cul.visual_pr_gate.run_visual_pr_gate",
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
                consumer_id="fractalpus.cul.visual_pr_gate.run_visual_pr_gate",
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
            consumer_id="fractalpus.cul.visual_pr_gate.verify_r7_before_after",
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
    blank_frame_collapse = (
        not _rgb_buffers_equal(rgb_c, rgb_b) and _is_uniform_rgb(rgb_c)
    )

    if dimension_mismatch:
        metrics = {
            "baseline_sha256": base_sha,
            "candidate_sha256": cand_sha,
            "exact_match": exact_match,
            "baseline_dhash": baseline_dhash,
            "candidate_dhash": candidate_dhash,
            "dhash_hamming": dhash_hamming,
            "short_circuited": False,
            "short_circuit_reason": "dimension_mismatch",
            "blank_frame_collapse": blank_frame_collapse,
            "dimension_mismatch": True,
            "tiles_total": 0,
            "tiles_pruned": 0,
            "mutated_tiles_count": 0,
            "mean_abs_diff": 1.0,
            "min_ssim_proxy": 0.0,
            "min_ncc_score": 0.0,
        }
        _emit_cul_decision_effect(
            action="compute_image_diff_metrics",
            consumer_id="fractalpus.cul.visual_pr_gate.verify_r7_before_after",
            activation_mechanism="compute_image_diff_metrics",
            before=base_sha[:16],
            after=f"dimension_mismatch:{cand_sha[:16]}",
            receipt_id=cand_sha[:16],
            effective=True,
            detail={"short_circuit_reason": "dimension_mismatch", "dimension_mismatch": True},
        )
        return metrics

    tiles = generate_overlapping_tiles(
        w_b,
        h_b,
        grid=tile_grid,
        overlap_ratio=overlap_ratio,
    )
    tiles_total = len(tiles)

    if exact_match and not blank_frame_collapse:
        metrics = {
            "baseline_sha256": base_sha,
            "candidate_sha256": cand_sha,
            "exact_match": True,
            "baseline_dhash": baseline_dhash,
            "candidate_dhash": candidate_dhash,
            "dhash_hamming": dhash_hamming,
            "short_circuited": True,
            "short_circuit_reason": "exact_sha256_match",
            "blank_frame_collapse": False,
            "dimension_mismatch": False,
            "tiles_total": tiles_total,
            "tiles_pruned": tiles_total,
            "mutated_tiles_count": 0,
            "mean_abs_diff": 0.0,
            "min_ssim_proxy": 1.0,
            "min_ncc_score": 1.0,
        }
        _emit_cul_decision_effect(
            action="compute_image_diff_metrics",
            consumer_id="fractalpus.cul.visual_pr_gate.verify_r7_before_after",
            activation_mechanism="compute_image_diff_metrics",
            before=base_sha[:16],
            after=f"exact_sha256_match:{cand_sha[:16]}",
            receipt_id=cand_sha[:16],
            effective=True,
            detail={"short_circuit_reason": "exact_sha256_match", "tiles_total": tiles_total},
        )
        return metrics

    if (
        not blank_frame_collapse
        and dhash_hamming is not None
        and dhash_hamming <= dhash_max_hamming
    ):
        metrics = {
            "baseline_sha256": base_sha,
            "candidate_sha256": cand_sha,
            "exact_match": False,
            "baseline_dhash": baseline_dhash,
            "candidate_dhash": candidate_dhash,
            "dhash_hamming": dhash_hamming,
            "short_circuited": True,
            "short_circuit_reason": "dhash_near_match",
            "blank_frame_collapse": False,
            "dimension_mismatch": False,
            "tiles_total": tiles_total,
            "tiles_pruned": tiles_total,
            "mutated_tiles_count": 0,
            "mean_abs_diff": 0.0,
            "min_ssim_proxy": 1.0,
            "min_ncc_score": 1.0,
        }
        _emit_cul_decision_effect(
            action="compute_image_diff_metrics",
            consumer_id="fractalpus.cul.visual_pr_gate.verify_r7_before_after",
            activation_mechanism="compute_image_diff_metrics",
            before=base_sha[:16],
            after=f"dhash_near_match:{cand_sha[:16]}",
            receipt_id=cand_sha[:16],
            effective=True,
            detail={"short_circuit_reason": "dhash_near_match", "tiles_total": tiles_total},
        )
        return metrics

    mutated_tiles_count = 0
    mad_sum = 0.0
    min_ssim = 1.0
    min_ncc = 1.0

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
        luma_full_a = _rgb_to_luma_np(rgb_b, w_b, h_b)
        luma_full_b = _rgb_to_luma_np(rgb_c, w_c, h_c)
    elif use_pil:
        gray_full_a = _rgb_to_luma_pil(rgb_b, w_b, h_b)
        gray_full_b = _rgb_to_luma_pil(rgb_c, w_c, h_c)

    for _tile_id, tx, ty, tw, th in tiles:
        if use_np:
            mad, ssim_proxy, ncc = _compute_tile_metrics_np(
                luma_full_a, luma_full_b, tx, ty, tw, th
            )
        elif use_pil:
            mad, ssim_proxy, ncc = _compute_tile_metrics_pil(
                gray_full_a, gray_full_b, tx, ty, tw, th
            )
        else:
            luma_a = _extract_tile_luma(rgb_b, w_b, tx, ty, tw, th)
            luma_b = _extract_tile_luma(rgb_c, w_c, tx, ty, tw, th)
            mad, ssim_proxy, ncc = _compute_tile_metrics(luma_a, luma_b)
        mad_sum += mad
        if ssim_proxy < min_ssim:
            min_ssim = ssim_proxy
        if ncc < min_ncc:
            min_ncc = ncc
        if mad > tile_diff_threshold or ssim_proxy < ssim_min_threshold:
            mutated_tiles_count += 1

    mean_abs_diff = (mad_sum / tiles_total) if tiles_total > 0 else 0.0
    tiles_pruned = tiles_total - mutated_tiles_count
    reason = "blank_frame_collapse" if blank_frame_collapse else "frame_changed"
    metrics = {
        "baseline_sha256": base_sha,
        "candidate_sha256": cand_sha,
        "exact_match": exact_match,
        "baseline_dhash": baseline_dhash,
        "candidate_dhash": candidate_dhash,
        "dhash_hamming": dhash_hamming,
        "short_circuited": False,
        "short_circuit_reason": reason,
        "blank_frame_collapse": blank_frame_collapse,
        "dimension_mismatch": False,
        "tiles_total": tiles_total,
        "tiles_pruned": tiles_pruned,
        "mutated_tiles_count": mutated_tiles_count,
        "mean_abs_diff": round(mean_abs_diff, 6),
        "min_ssim_proxy": round(min_ssim, 6),
        "min_ncc_score": round(min_ncc, 6),
    }
    _emit_cul_decision_effect(
        action="compute_image_diff_metrics",
        consumer_id="fractalpus.cul.visual_pr_gate.verify_r7_before_after",
        activation_mechanism="compute_image_diff_metrics",
        before=base_sha[:16],
        after=f"{reason}:mutated={mutated_tiles_count}",
        receipt_id=cand_sha[:16],
        effective=True,
        detail={"short_circuit_reason": reason, "mutated_tiles_count": mutated_tiles_count},
    )
    return metrics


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

    if not provenance_verified:
        _emit_cul_decision_effect(
            action="verify_r7_before_after",
            consumer_id=caller_scope,
            activation_mechanism="verify_r7_before_after",
            before=before_sha[:16],
            after=f"UNRESOLVED:unverified_provenance:{after_sha[:16]}",
            receipt_id=effective_after_call_id or after_sha[:16],
            effective=False,
            detail={"verdict": "UNRESOLVED", "reason": "unverified_provenance"},
        )
        return R7OracleResult(
            verdict="UNRESOLVED",
            reason="unverified_provenance",
            provenance_verified=False,
            before_sha256=before_sha,
            after_sha256=after_sha,
            before_call_id=effective_before_call_id,
            after_call_id=effective_after_call_id,
            parent_event_id=effective_parent_event_id,
            diff_metrics=diff_metrics,
            outcome_emitted=False,
            outcome_path=None,
            timestamp_utc=ts,
        )

    # Clean-pair negative control (NC-P4-03)
    if (
        not defect_before
        and not diff_metrics["blank_frame_collapse"]
        and not diff_metrics["dimension_mismatch"]
        and (diff_metrics["short_circuited"] or diff_metrics["mutated_tiles_count"] == 0)
    ):
        _emit_cul_decision_effect(
            action="verify_r7_before_after",
            consumer_id=caller_scope,
            activation_mechanism="verify_r7_before_after",
            before=before_sha[:16],
            after=f"UNRESOLVED:clean_pair_no_defect:{after_sha[:16]}",
            receipt_id=effective_after_call_id or after_sha[:16],
            effective=False,
            detail={"verdict": "UNRESOLVED", "reason": "clean_pair_no_defect"},
        )
        return R7OracleResult(
            verdict="UNRESOLVED",
            reason="clean_pair_no_defect",
            provenance_verified=True,
            before_sha256=before_sha,
            after_sha256=after_sha,
            before_call_id=effective_before_call_id,
            after_call_id=effective_after_call_id,
            parent_event_id=effective_parent_event_id,
            diff_metrics=diff_metrics,
            outcome_emitted=False,
            outcome_path=None,
            timestamp_utc=ts,
        )

    if diff_metrics["blank_frame_collapse"]:
        _emit_cul_decision_effect(
            action="verify_r7_before_after",
            consumer_id=caller_scope,
            activation_mechanism="verify_r7_before_after",
            before=before_sha[:16],
            after=f"REGRESSED:blank_frame_collapse:{after_sha[:16]}",
            receipt_id=effective_after_call_id or after_sha[:16],
            effective=False,
            detail={"verdict": "REGRESSED", "reason": "blank_frame_collapse"},
        )
        return R7OracleResult(
            verdict="REGRESSED",
            reason="blank_frame_collapse",
            provenance_verified=True,
            before_sha256=before_sha,
            after_sha256=after_sha,
            before_call_id=effective_before_call_id,
            after_call_id=effective_after_call_id,
            parent_event_id=effective_parent_event_id,
            diff_metrics=diff_metrics,
            outcome_emitted=False,
            outcome_path=None,
            timestamp_utc=ts,
        )

    if diff_metrics["dimension_mismatch"]:
        _emit_cul_decision_effect(
            action="verify_r7_before_after",
            consumer_id=caller_scope,
            activation_mechanism="verify_r7_before_after",
            before=before_sha[:16],
            after=f"REGRESSED:dimension_mismatch:{after_sha[:16]}",
            receipt_id=effective_after_call_id or after_sha[:16],
            effective=False,
            detail={"verdict": "REGRESSED", "reason": "dimension_mismatch"},
        )
        return R7OracleResult(
            verdict="REGRESSED",
            reason="dimension_mismatch",
            provenance_verified=True,
            before_sha256=before_sha,
            after_sha256=after_sha,
            before_call_id=effective_before_call_id,
            after_call_id=effective_after_call_id,
            parent_event_id=effective_parent_event_id,
            diff_metrics=diff_metrics,
            outcome_emitted=False,
            outcome_path=None,
            timestamp_utc=ts,
        )

    if r_a_defect is True:
        _emit_cul_decision_effect(
            action="verify_r7_before_after",
            consumer_id=caller_scope,
            activation_mechanism="verify_r7_before_after",
            before=before_sha[:16],
            after=f"REGRESSED:defect_persists_or_regressed:{after_sha[:16]}",
            receipt_id=effective_after_call_id or after_sha[:16],
            effective=False,
            detail={"verdict": "REGRESSED", "reason": "defect_persists_or_regressed"},
        )
        return R7OracleResult(
            verdict="REGRESSED",
            reason="defect_persists_or_regressed",
            provenance_verified=True,
            before_sha256=before_sha,
            after_sha256=after_sha,
            before_call_id=effective_before_call_id,
            after_call_id=effective_after_call_id,
            parent_event_id=effective_parent_event_id,
            diff_metrics=diff_metrics,
            outcome_emitted=False,
            outcome_path=None,
            timestamp_utc=ts,
        )

    if defect_before and diff_metrics["short_circuited"]:
        _emit_cul_decision_effect(
            action="verify_r7_before_after",
            consumer_id=caller_scope,
            activation_mechanism="verify_r7_before_after",
            before=before_sha[:16],
            after=f"UNRESOLVED:no_visual_change:{after_sha[:16]}",
            receipt_id=effective_after_call_id or after_sha[:16],
            effective=False,
            detail={"verdict": "UNRESOLVED", "reason": "no_visual_change"},
        )
        return R7OracleResult(
            verdict="UNRESOLVED",
            reason="no_visual_change",
            provenance_verified=True,
            before_sha256=before_sha,
            after_sha256=after_sha,
            before_call_id=effective_before_call_id,
            after_call_id=effective_after_call_id,
            parent_event_id=effective_parent_event_id,
            diff_metrics=diff_metrics,
            outcome_emitted=False,
            outcome_path=None,
            timestamp_utc=ts,
        )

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
        _emit_cul_decision_effect(
            action="verify_r7_before_after",
            consumer_id=caller_scope,
            activation_mechanism="verify_r7_before_after",
            before=before_sha[:16],
            after=f"FIXED:defect_confirmed_fixed:{after_sha[:16]}",
            receipt_id=effective_after_call_id or after_sha[:16],
            effective=True,
            detail={"verdict": "FIXED", "reason": "defect_confirmed_fixed", "outcome_emitted": outcome_emitted},
        )
        return R7OracleResult(
            verdict="FIXED",
            reason="defect_confirmed_fixed",
            provenance_verified=True,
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

    _emit_cul_decision_effect(
        action="verify_r7_before_after",
        consumer_id=caller_scope,
        activation_mechanism="verify_r7_before_after",
        before=before_sha[:16],
        after=f"UNRESOLVED:awaiting_pass2_confirmation:{after_sha[:16]}",
        receipt_id=effective_after_call_id or after_sha[:16],
        effective=False,
        detail={"verdict": "UNRESOLVED", "reason": "awaiting_pass2_confirmation"},
    )
    return R7OracleResult(
        verdict="UNRESOLVED",
        reason="awaiting_pass2_confirmation",
        provenance_verified=True,
        before_sha256=before_sha,
        after_sha256=after_sha,
        before_call_id=effective_before_call_id,
        after_call_id=effective_after_call_id,
        parent_event_id=effective_parent_event_id,
        diff_metrics=diff_metrics,
        outcome_emitted=False,
        outcome_path=None,
        timestamp_utc=ts,
    )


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
    from fractalpus.cul.visual_qa_runner import run_visual_qa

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

    from fractalpus.cul.auto_pr_visual_reflex import run_auto_pr_visual_reflex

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
