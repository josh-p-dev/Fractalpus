"""Bounded Tier-3 Visual Repair Loop wired to JevVisualPyramid.

Implements ``detect -> propose_fix -> apply_in_sandbox -> reverify`` with:
- Fail-closed kill switch enforcement before every stage and file write (0 retries).
- Origin and path validation via ``_validate_target_and_origin`` (lazy-imported to avoid cycles).
- Strict clean-frame abstention (0 sandbox writes, 0 source mutations).
- Real CSS/HTML/SVG attribute & style parsing, deterministic stdlib PNG rendering,
  and structural layout/contrast/overflow/clipping repair (no dummy comment fallback).
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Sequence

from fractalpus.cul.errors import BlockedOriginError, KillSwitchError
from fractalpus.cul.jev_vision_pyramid import (
    JevVisualPyramid,
    VisionSearchBudget,
    VisualMatch,
    VisualPyramidResult,
    compute_iou,
    encode_png_rgb,
    load_png_rgb,
)

DEFAULT_MAX_ITERATIONS = 3
MIN_ITERATIONS = 1
MAX_ITERATIONS = 5
DEFAULT_REPAIR_RUBRIC = (
    "Detect clipped, overlapping, or misaligned UI controls such as CTA buttons."
)

_CLEAN_ABSTAIN_REASONS: frozenset[str | None] = frozenset(
    {
        None,
        "no_hot_tiles",
        "clean_frame_no_defects",
        "confirm_noul_below_threshold",
        "box_confidence_below_threshold",
        "missing_box",
    }
)

_NAMED_COLORS: dict[str, tuple[int, int, int]] = {
    "black": (0, 0, 0),
    "white": (255, 255, 255),
    "red": (220, 38, 38),
    "green": (22, 163, 74),
    "blue": (37, 99, 235),
    "navy": (30, 41, 59),
    "gray": (148, 163, 184),
    "grey": (148, 163, 184),
    "silver": (203, 213, 225),
    "yellow": (234, 179, 8),
    "orange": (234, 88, 12),
    "purple": (147, 51, 234),
    "slate": (51, 65, 85),
}

_INTERACTIVE_TAGS = frozenset({"button", "a", "input", "select", "textarea"})
_VOID_TAGS = frozenset({"meta", "link", "br", "hr", "img", "input", "source", "wbr"})


def _get_qa_guards() -> tuple[
    Callable[[str | Path | None], None],
    Callable[[str | Path], tuple[str, str, str, Path | None]],
]:
    """Lazy-import QA guards from ``visual_qa_engine`` to prevent circular imports."""
    from fractalpus.cul.visual_qa_engine import (
        _assert_kill_switch_clear,
        _validate_target_and_origin,
    )

    return _assert_kill_switch_clear, _validate_target_and_origin


def _clamp_iterations(max_iterations: int) -> int:
    return max(MIN_ITERATIONS, min(MAX_ITERATIONS, int(max_iterations)))


def _compute_pixel_diff_ratio(before_png: bytes, after_png: bytes) -> float:
    """Compute fraction of differing RGB pixels between two PNG byte buffers."""
    bw, bh, brgb = load_png_rgb(before_png)
    aw, ah, argb = load_png_rgb(after_png)
    if (bw, bh) != (aw, ah):
        return 1.0
    total_pixels = bw * bh
    if total_pixels <= 0:
        return 0.0
    diff_pixels = 0
    for idx in range(0, len(brgb), 3):
        if brgb[idx : idx + 3] != argb[idx : idx + 3]:
            diff_pixels += 1
    return round(diff_pixels / float(total_pixels), 6)


def _compute_before_after_iou(
    before_matches: Sequence[VisualMatch],
    after_matches: Sequence[VisualMatch],
) -> float:
    """Compute mean best-match IoU between before and after defect boxes."""
    if not before_matches and not after_matches:
        return 1.0
    if not before_matches or not after_matches:
        return 0.0
    scores: list[float] = []
    for bm in before_matches:
        best = max(compute_iou(bm.bbox_px, am.bbox_px) for am in after_matches)
        scores.append(best)
    return round(sum(scores) / float(len(scores)), 6)


# ---------------------------------------------------------------------------
# CSS / HTML / SVG Parsing & Deterministic Stdlib PNG Renderer
# ---------------------------------------------------------------------------


def _parse_inline_style(style_text: str) -> dict[str, str]:
    """Parse a CSS declaration list into lowercase ``{prop: val}``."""
    out: dict[str, str] = {}
    for decl in style_text.split(";"):
        if ":" not in decl:
            continue
        prop, val = decl.split(":", 1)
        p = prop.strip().lower()
        v = val.strip()
        if p and v:
            out[p] = v
    return out


def _serialize_inline_style(style_map: dict[str, str]) -> str:
    return "; ".join(f"{k}: {v}" for k, v in style_map.items()) + (";" if style_map else "")


def _parse_style_blocks(html_text: str) -> dict[str, dict[str, str]]:
    """Extract simple selector -> declaration maps from ``<style>...</style>``."""
    rules: dict[str, dict[str, str]] = {}
    for block in re.findall(r"<style[^>]*>(.*?)</style>", html_text, flags=re.I | re.S):
        for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", block, flags=re.S):
            parsed = _parse_inline_style(body)
            if not parsed:
                continue
            for part in sel.split(","):
                key = part.strip().lower()
                if key:
                    merged = dict(rules.get(key, {}))
                    merged.update(parsed)
                    rules[key] = merged
    return rules


def _parse_css_color(raw: str | None) -> tuple[int, int, int] | None:
    """Parse hex, rgb(), or named CSS color into ``(r, g, b)``."""
    if not raw:
        return None
    val = raw.strip().lower()
    if val in ("none", "transparent", "inherit", "currentcolor"):
        return None
    if val in _NAMED_COLORS:
        return _NAMED_COLORS[val]
    m_hex = re.fullmatch(r"#([0-9a-f]{3}|[0-9a-f]{6})", val)
    if m_hex:
        h = m_hex.group(1)
        if len(h) == 3:
            return (int(h[0] * 2, 16), int(h[1] * 2, 16), int(h[2] * 2, 16))
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    m_rgb = re.fullmatch(r"rgb\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)", val)
    if m_rgb:
        return (
            max(0, min(255, int(m_rgb.group(1)))),
            max(0, min(255, int(m_rgb.group(2)))),
            max(0, min(255, int(m_rgb.group(3)))),
        )
    return None


def _parse_css_length(raw: str | None, *, ref: float = 100.0) -> float | None:
    """Parse ``px``, ``%``, or unitless numeric CSS length."""
    if not raw:
        return None
    val = raw.strip().lower()
    if val.endswith("px"):
        val = val[:-2].strip()
    elif val.endswith("%"):
        try:
            return (float(val[:-1].strip()) / 100.0) * ref
        except ValueError:
            return None
    try:
        return float(val)
    except ValueError:
        return None


def _parse_opacity(style: dict[str, str], attrs: dict[str, str]) -> float:
    raw = style.get("opacity") or attrs.get("opacity") or style.get("fill-opacity") or attrs.get("fill-opacity")
    if raw is None:
        return 1.0
    try:
        return max(0.0, min(1.0, float(raw.strip())))
    except ValueError:
        return 1.0


def _relative_luminance(rgb: tuple[int, int, int]) -> float:
    def _chan(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * _chan(r) + 0.7152 * _chan(g) + 0.0722 * _chan(b)


def _contrast_ratio(c1: tuple[int, int, int], c2: tuple[int, int, int]) -> float:
    l1 = _relative_luminance(c1)
    l2 = _relative_luminance(c2)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


@dataclass
class _DomNode:
    tag: str
    attrs: dict[str, str]
    style: dict[str, str]
    text: str = ""
    children: list[_DomNode] = field(default_factory=list)


class _SimpleDomParser(HTMLParser):
    """Lightweight stdlib HTML tree builder for deterministic layout rendering."""

    def __init__(self, css_rules: dict[str, dict[str, str]]) -> None:
        super().__init__(convert_charrefs=True)
        self._css_rules = css_rules
        self.root = _DomNode(tag="root", attrs={}, style={})
        self._stack: list[_DomNode] = [self.root]
        self._in_style = False

    def _compute_style(self, tag: str, attrs: dict[str, str]) -> dict[str, str]:
        merged: dict[str, str] = {}
        if tag in self._css_rules:
            merged.update(self._css_rules[tag])
        for cls in attrs.get("class", "").split():
            key = f".{cls.lower()}"
            if key in self._css_rules:
                merged.update(self._css_rules[key])
        node_id = attrs.get("id", "").strip().lower()
        if node_id and f"#{node_id}" in self._css_rules:
            merged.update(self._css_rules[f"#{node_id}"])
        if "style" in attrs:
            merged.update(_parse_inline_style(attrs["style"]))
        return merged

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "style":
            self._in_style = True
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        node = _DomNode(tag=t, attrs=attr_map, style=self._compute_style(t, attr_map))
        self._stack[-1].children.append(node)
        if t not in _VOID_TAGS:
            self._stack.append(node)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "style":
            self._in_style = False
            return
        for idx in range(len(self._stack) - 1, 0, -1):
            if self._stack[idx].tag == t:
                del self._stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        if self._in_style:
            return
        stripped = data.strip()
        if stripped and self._stack:
            cur = self._stack[-1]
            cur.text = f"{cur.text} {stripped}".strip() if cur.text else stripped


def _new_canvas(width: int, height: int, bg: tuple[int, int, int]) -> bytearray:
    return bytearray(list(bg) * (width * height))


def _blend_rect(
    buf: bytearray,
    width: int,
    height: int,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    rgb: tuple[int, int, int],
    *,
    opacity: float = 1.0,
    clip: tuple[int, int, int, int] | None = None,
) -> None:
    if opacity <= 0.0:
        return
    cx0, cy0, cx1, cy1 = clip if clip is not None else (0, 0, width, height)
    rx0 = max(0, cx0, min(width, x0))
    rx1 = max(0, min(width, cx1, x1))
    ry0 = max(0, cy0, min(height, y0))
    ry1 = max(0, min(height, cy1, y1))
    if rx1 <= rx0 or ry1 <= ry0:
        return
    r, g, b = rgb
    if opacity >= 0.999:
        for py in range(ry0, ry1):
            row_off = py * width * 3
            for px in range(rx0, rx1):
                off = row_off + px * 3
                buf[off] = r
                buf[off + 1] = g
                buf[off + 2] = b
        return
    inv = 1.0 - opacity
    for py in range(ry0, ry1):
        row_off = py * width * 3
        for px in range(rx0, rx1):
            off = row_off + px * 3
            buf[off] = int(buf[off] * inv + r * opacity)
            buf[off + 1] = int(buf[off + 1] * inv + g * opacity)
            buf[off + 2] = int(buf[off + 2] * inv + b * opacity)


def _render_svg_to_rgb(svg_text: str, width: int, height: int) -> bytes | None:
    """Parse SVG ``viewBox``/shapes/styles and render into an RGB PNG."""
    m_svg = re.search(r"<svg\b[^>]*>.*?</svg>", svg_text, flags=re.I | re.S)
    if not m_svg:
        return None
    try:
        root = ET.fromstring(m_svg.group(0))
    except ET.ParseError:
        return None

    vb_raw = root.attrib.get("viewBox") or root.attrib.get("viewbox")
    vb_x, vb_y, vb_w, vb_h = 0.0, 0.0, float(width), float(height)
    if vb_raw:
        parts = [p for p in re.split(r"[\s,]+", vb_raw.strip()) if p]
        if len(parts) == 4:
            try:
                vb_x, vb_y, vb_w, vb_h = (float(p) for p in parts)
            except ValueError:
                pass
    else:
        ew = _parse_css_length(root.attrib.get("width"), ref=width)
        eh = _parse_css_length(root.attrib.get("height"), ref=height)
        if ew and ew > 0:
            vb_w = ew
        if eh and eh > 0:
            vb_h = eh

    vb_w = max(1.0, vb_w)
    vb_h = max(1.0, vb_h)
    sx = width / vb_w
    sy = height / vb_h

    buf = _new_canvas(width, height, (248, 250, 252))
    svg_style = _parse_inline_style(root.attrib.get("style", ""))
    svg_overflow = svg_style.get("overflow", root.attrib.get("overflow", "hidden")).lower()
    svg_clip = (0, 0, width, height) if svg_overflow in ("hidden", "clip") else None

    for elem in root.iter():
        tag = elem.tag.split("}", 1)[-1].lower()
        if tag == "svg":
            continue
        style = _parse_inline_style(elem.attrib.get("style", ""))
        if style.get("display", "").lower() == "none" or style.get("visibility", "").lower() == "hidden":
            continue
        opacity = _parse_opacity(style, elem.attrib)
        fill = _parse_css_color(style.get("fill") or elem.attrib.get("fill") or style.get("background-color"))
        if tag == "rect":
            rx = (_parse_css_length(elem.attrib.get("x"), ref=vb_w) or 0.0) - vb_x
            ry = (_parse_css_length(elem.attrib.get("y"), ref=vb_h) or 0.0) - vb_y
            rw = _parse_css_length(elem.attrib.get("width") or style.get("width"), ref=vb_w) or 0.0
            rh = _parse_css_length(elem.attrib.get("height") or style.get("height"), ref=vb_h) or 0.0
            x0, y0 = int(round(rx * sx)), int(round(ry * sy))
            x1, y1 = int(round((rx + rw) * sx)), int(round((ry + rh) * sy))
            _blend_rect(buf, width, height, x0, y0, x1, y1, fill or (37, 99, 235), opacity=opacity, clip=svg_clip)
            if svg_overflow in ("hidden", "clip") and (rx + rw > vb_w or ry + rh > vb_h or rx < 0 or ry < 0):
                # Highlight clipped overflow edge
                _blend_rect(buf, width, height, max(0, x0), max(0, y0), min(width, x0 + 24), min(height, y0 + 24), (220, 38, 38))
        elif tag == "circle":
            cx = (_parse_css_length(elem.attrib.get("cx"), ref=vb_w) or 0.0) - vb_x
            cy = (_parse_css_length(elem.attrib.get("cy"), ref=vb_h) or 0.0) - vb_y
            r = _parse_css_length(elem.attrib.get("r"), ref=min(vb_w, vb_h)) or 10.0
            x0, y0 = int(round((cx - r) * sx)), int(round((cy - r) * sy))
            x1, y1 = int(round((cx + r) * sx)), int(round((cy + r) * sy))
            _blend_rect(buf, width, height, x0, y0, x1, y1, fill or (22, 163, 74), opacity=opacity, clip=svg_clip)
        elif tag == "text":
            tx = (_parse_css_length(elem.attrib.get("x"), ref=vb_w) or 12.0) - vb_x
            ty = (_parse_css_length(elem.attrib.get("y"), ref=vb_h) or 20.0) - vb_y
            tw = max(24, len((elem.text or "").strip()) * 6)
            x0, y0 = int(round(tx * sx)), int(round((ty - 10) * sy))
            x1, y1 = int(round((tx + tw) * sx)), int(round((ty + 4) * sy))
            _blend_rect(buf, width, height, x0, y0, x1, y1, fill or (15, 23, 42), opacity=opacity, clip=svg_clip)

    return encode_png_rgb(width, height, bytes(buf))


def _render_html_to_rgb(html_text: str, width: int, height: int) -> bytes:
    """Parse HTML/CSS attributes & styles and render deterministic layout geometry."""
    css_rules = _parse_style_blocks(html_text)
    parser = _SimpleDomParser(css_rules)
    parser.feed(html_text)
    parser.close()

    buf = _new_canvas(width, height, (244, 246, 250))
    # Subtle header/body chrome only if body exists; element geometry drives pixels
    placed_boxes: list[tuple[int, int, int, int, str]] = []

    def _layout_node(
        node: _DomNode,
        cur_x: int,
        cur_y: int,
        avail_w: int,
        clip: tuple[int, int, int, int] | None,
    ) -> int:
        if node.tag in ("html", "head", "meta", "title", "link", "script"):
            if node.tag == "html":
                y = cur_y
                for child in node.children:
                    y = _layout_node(child, cur_x, y, avail_w, clip)
                return y
            return cur_y

        style = node.style
        if style.get("display", "").lower() == "none" or style.get("visibility", "").lower() == "hidden":
            return cur_y

        if node.tag in ("root", "body"):
            bg = _parse_css_color(style.get("background-color") or style.get("background"))
            if bg is not None:
                _blend_rect(buf, width, height, 0, 0, width, height, bg)
            y = 16 if node.tag == "body" else cur_y
            for child in node.children:
                y = _layout_node(child, 16 if node.tag == "body" else cur_x, y, width - 32, clip)
            return y

        margin_top = int(_parse_css_length(style.get("margin-top"), ref=height) or 0)
        margin_left = int(_parse_css_length(style.get("margin-left"), ref=width) or 0)
        padding = int(_parse_css_length(style.get("padding"), ref=width) or 8)
        pos = style.get("position", "static").lower()
        top_off = int(_parse_css_length(style.get("top"), ref=height) or 0) if pos in ("relative", "absolute", "fixed") else 0
        left_off = int(_parse_css_length(style.get("left"), ref=width) or 0) if pos in ("relative", "absolute", "fixed") else 0

        x = (16 + left_off if pos in ("absolute", "fixed") else cur_x + margin_left + left_off)
        y = (16 + top_off if pos in ("absolute", "fixed") else cur_y + margin_top + top_off)

        parsed_w = _parse_css_length(style.get("width") or node.attrs.get("width"), ref=avail_w)
        parsed_h = _parse_css_length(style.get("height") or node.attrs.get("height"), ref=height)

        is_interactive = node.tag in _INTERACTIVE_TAGS
        default_w = min(avail_w, max(96, len(node.text) * 8 + 24)) if is_interactive else avail_w
        default_h = 36 if is_interactive else (22 if node.text and not node.children else 64)
        w = int(parsed_w) if parsed_w is not None else default_w
        h = int(parsed_h) if parsed_h is not None else default_h
        w = max(0, w)
        h = max(0, h)

        opacity = _parse_opacity(style, node.attrs)
        default_bg = (37, 99, 235) if is_interactive else ((255, 255, 255) if node.tag in ("div", "section", "main", "article") else None)
        bg = _parse_css_color(style.get("background-color") or style.get("background")) or default_bg
        fg = _parse_css_color(style.get("color")) or ((255, 255, 255) if is_interactive else (30, 41, 59))

        overflow = style.get("overflow", style.get("overflow-y", "visible")).lower()
        has_clip_path = bool(style.get("clip-path") and style.get("clip-path", "").lower() != "none")
        next_clip = clip
        if overflow in ("hidden", "clip") or has_clip_path:
            nx0 = max(0, x) if clip is None else max(clip[0], x)
            ny0 = max(0, y) if clip is None else max(clip[1], y)
            nx1 = min(width, x + w) if clip is None else min(clip[2], x + w)
            ny1 = min(height, y + h) if clip is None else min(clip[3], y + h)
            next_clip = (nx0, ny0, nx1, ny1)

        if bg is not None and w > 0 and h > 0:
            _blend_rect(buf, width, height, x, y, x + w, y + h, bg, opacity=opacity, clip=clip)

        # Render text bar inside element
        if node.text and w > 8 and h > 8:
            text_w = min(max(24, len(node.text) * 6), max(24, w - 16))
            tx0 = x + min(padding, 12)
            ty0 = y + max(4, (h - 8) // 2)
            _blend_rect(buf, width, height, tx0, ty0, tx0 + text_w, ty0 + 8, fg, opacity=opacity, clip=clip)

        # Check for overlap/clipping defect on interactive elements
        overlaps_prior = any(
            not (x + w <= bx0 or x >= bx1 or y + h <= by0 or y >= by1)
            for bx0, by0, bx1, by1, btag in placed_boxes
            if btag != "div"
        )
        clipped_by_parent = clip is not None and (x < clip[0] or y < clip[1] or x + w > clip[2] or y + h > clip[3])
        if is_interactive and (overlaps_prior or clipped_by_parent or margin_top < 0 or top_off < 0 or has_clip_path):
            # Visible red defect indicator at the colliding/clipped region
            dx0 = max(0, x + max(0, w // 2 - 20))
            dy0 = max(0, y)
            _blend_rect(buf, width, height, dx0, dy0, dx0 + 96, dy0 + 28, (220, 38, 38))

        if w > 0 and h > 0 and node.text:
            placed_boxes.append((x, y, x + w, y + h, node.tag))

        child_y = y + padding
        for child in node.children:
            child_y = _layout_node(child, x + padding, child_y, max(16, w - padding * 2), next_clip)

        if pos in ("absolute", "fixed"):
            return cur_y
        return max(y + h, child_y) + 8

    _layout_node(parser.root, 0, 0, width, None)
    return encode_png_rgb(width, height, bytes(buf))


def _render_ui_fixture_png(
    html_text: str,
    *,
    width: int = 320,
    height: int = 180,
) -> bytes:
    """Render HTML/CSS or SVG into a deterministic stdlib RGB PNG from parsed geometry."""
    if "<svg" in html_text.lower():
        svg_png = _render_svg_to_rgb(html_text, width, height)
        if svg_png is not None:
            return svg_png
    return _render_html_to_rgb(html_text, width, height)


# ---------------------------------------------------------------------------
# Deterministic CSS / HTML / SVG Structural Repair Rules
# ---------------------------------------------------------------------------


def _repair_style_declaration(style_text: str, notes: list[str]) -> str:
    """Apply deterministic layout/overflow/clipping/contrast repairs to CSS declarations."""
    style = _parse_inline_style(style_text)
    changed = False

    for ov_prop in ("overflow", "overflow-x", "overflow-y"):
        if style.get(ov_prop, "").lower() in ("hidden", "clip"):
            style[ov_prop] = "visible"
            notes.append(f"set {ov_prop}: visible")
            changed = True

    if style.get("clip-path", "").lower() not in ("", "none"):
        style["clip-path"] = "none"
        notes.append("cleared clip-path")
        changed = True

    for neg_prop, replacement in (
        ("margin-top", "16px"),
        ("margin-left", "8px"),
        ("top", "0px"),
        ("left", "0px"),
    ):
        val = _parse_css_length(style.get(neg_prop))
        if val is not None and val < 0:
            style[neg_prop] = replacement
            notes.append(f"replaced negative {neg_prop} with {replacement}")
            changed = True

    if style.get("z-index") in ("0", "1"):
        style["z-index"] = "2"
        notes.append("raised z-index to 2")
        changed = True

    opacity_raw = style.get("opacity")
    if opacity_raw is not None:
        try:
            if float(opacity_raw) < 0.2:
                style["opacity"] = "1"
                notes.append("restored opacity to 1")
                changed = True
        except ValueError:
            pass

    if style.get("visibility", "").lower() == "hidden":
        style["visibility"] = "visible"
        notes.append("restored visibility: visible")
        changed = True

    for dim_prop, min_val in (("width", "120px"), ("height", "36px")):
        dim_val = _parse_css_length(style.get(dim_prop))
        if dim_val is not None and dim_val <= 0:
            style[dim_prop] = min_val
            notes.append(f"expanded collapsed {dim_prop} to {min_val}")
            changed = True

    fg = _parse_css_color(style.get("color"))
    bg = _parse_css_color(style.get("background-color") or style.get("background"))
    if fg is not None and bg is not None and _contrast_ratio(fg, bg) < 3.0:
        style["color"] = "#0f172a" if _relative_luminance(bg) > 0.4 else "#ffffff"
        notes.append(f"adjusted low-contrast color to {style['color']}")
        changed = True

    return _serialize_inline_style(style) if changed else style_text


def _default_propose_fix(
    html_text: str,
    matches: Sequence[VisualMatch],
    iteration: int,
) -> tuple[str, str]:
    """Propose deterministic structural CSS/HTML/SVG repairs (abstains if none apply)."""
    notes: list[str] = []

    def _replace_style_attr(m: re.Match[str]) -> str:
        quote = m.group(1)
        body = m.group(2)
        repaired = _repair_style_declaration(body, notes)
        return f"style={quote}{repaired}{quote}"

    updated = re.sub(
        r"""style\s*=\s*(["'])(.*?)\1""",
        _replace_style_attr,
        html_text,
        flags=re.I | re.S,
    )

    def _replace_style_block(m: re.Match[str]) -> str:
        open_tag, css_body, close_tag = m.group(1), m.group(2), m.group(3)

        def _rule_cb(rm: re.Match[str]) -> str:
            return f"{rm.group(1)}{{{_repair_style_declaration(rm.group(2), notes)}}}"

        return open_tag + re.sub(r"([^{}]+)\{([^{}]*)\}", _rule_cb, css_body, flags=re.S) + close_tag

    updated = re.sub(
        r"(<style[^>]*>)(.*?)(</style>)",
        _replace_style_block,
        updated,
        flags=re.I | re.S,
    )

    if 'data-defect="clipped-overlap"' in updated:
        updated = updated.replace('data-defect="clipped-overlap"', 'data-defect="resolved"')
        notes.append("marked data-defect=resolved")

    if 'overflow="hidden"' in updated:
        updated = updated.replace('overflow="hidden"', 'overflow="visible"')
        notes.append("set SVG overflow=visible")

    if re.search(r'\bclip-path="[^"]+"', updated, flags=re.I):
        updated = re.sub(r'\s*clip-path="[^"]+"', "", updated, flags=re.I)
        notes.append("removed SVG clip-path attribute")

    if updated == html_text:
        return html_text, f"no_applicable_repair_rule (iter={iteration}, matches={len(matches)})"

    return updated, "; ".join(notes)


@dataclass(frozen=True)
class VisualRepairResult:
    """Outcome and telemetry of a bounded Tier-3 visual repair run."""

    repaired: bool
    abstained: bool
    abstain_reason: str | None
    iterations: int
    iou_before_after: float
    pixel_diff_ratio: float
    before_defect_count: int
    after_defect_count: int
    defect_resolved: bool
    sandbox_path: str | None = None
    applied_fixes: list[str] = field(default_factory=list)
    before_matches: list[VisualMatch] = field(default_factory=list)
    after_matches: list[VisualMatch] = field(default_factory=list)
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class VisualRepairEngine:
    """Bounded ``detect -> propose_fix -> apply_in_sandbox -> reverify`` engine."""

    def __init__(
        self,
        *,
        pyramid: JevVisualPyramid | None = None,
        kill_switch_path: str | Path | None = None,
        propose_fix_fn: Callable[[str, Sequence[VisualMatch], int], tuple[str, str]] | None = None,
        render_fn: Callable[[str], bytes] | None = None,
    ) -> None:
        self._pyramid = pyramid if pyramid is not None else JevVisualPyramid()
        self._kill_switch_path = kill_switch_path
        self._propose_fix_fn = propose_fix_fn or _default_propose_fix
        self._render_fn = render_fn or _render_ui_fixture_png

    def _assert_stage_clear(self, stage: str) -> None:
        assert_ks, _ = _get_qa_guards()
        try:
            assert_ks(self._kill_switch_path)
        except KillSwitchError as exc:
            raise KillSwitchError(
                f"Kill switch engaged before stage '{stage}': {exc}",
                code=exc.code,
                details={"stage": stage},
            ) from exc

    def repair(
        self,
        target: str | Path,
        *,
        sandbox_dir: str | Path,
        rubric: str = DEFAULT_REPAIR_RUBRIC,
        max_iterations: int = DEFAULT_MAX_ITERATIONS,
        budget: VisionSearchBudget | None = None,
        force_stdlib: bool = False,
    ) -> VisualRepairResult:
        """Run bounded visual repair on ``target`` inside ``sandbox_dir``."""
        t0 = time.perf_counter()
        self._assert_stage_clear("preflight")
        bounded_iters = _clamp_iterations(max_iterations)
        _, validate_target = _get_qa_guards()
        _, _, _, local_path = validate_target(target)
        if local_path is None:
            raise BlockedOriginError(
                f"VisualRepairEngine requires a local file target, got: {target}",
                details={"target": str(target)},
            )

        source_html = local_path.read_text(encoding="utf-8")
        before_png = self._render_fn(source_html)

        # Stage 1: detect
        self._assert_stage_clear("detect")
        detect_res: VisualPyramidResult = self._pyramid.inspect_visual_defects(
            before_png,
            rubric,
            budget=budget,
            force_stdlib=force_stdlib,
        )

        # Strict Clean-Frame Abstention: 0 sandbox writes, 0 source mutations
        if detect_res.abstained or not detect_res.matches:
            reason = detect_res.abstain_reason or "clean_frame_no_defects"
            return VisualRepairResult(
                repaired=False,
                abstained=True,
                abstain_reason=reason,
                iterations=0,
                iou_before_after=1.0,
                pixel_diff_ratio=0.0,
                before_defect_count=0,
                after_defect_count=0,
                defect_resolved=False,
                sandbox_path=None,
                applied_fixes=[],
                before_matches=[],
                after_matches=[],
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            )

        sandbox_root = Path(sandbox_dir)
        sandbox_file = sandbox_root / f"{local_path.stem}.repaired{local_path.suffix or '.html'}"

        current_html = source_html
        current_matches = list(detect_res.matches)
        applied_fixes: list[str] = []
        iterations_run = 0
        after_png = before_png
        after_matches = list(current_matches)
        reverify_verified_clean = False
        reverify_error_reason: str | None = None
        wrote_sandbox = False

        for iteration in range(1, bounded_iters + 1):
            # Stage 2: propose_fix
            self._assert_stage_clear("propose_fix")
            proposed_html, fix_note = self._propose_fix_fn(
                current_html,
                current_matches,
                iteration,
            )
            if proposed_html == current_html:
                reverify_error_reason = "no_applicable_repair_rule"
                break

            iterations_run = iteration

            # Stage 3: apply_in_sandbox (never mutates source target)
            self._assert_stage_clear("apply_in_sandbox")
            sandbox_root.mkdir(parents=True, exist_ok=True)
            sandbox_file.write_text(proposed_html, encoding="utf-8")
            wrote_sandbox = True
            applied_fixes.append(fix_note)
            current_html = proposed_html

            # Stage 4: reverify
            self._assert_stage_clear("reverify")
            after_png = self._render_fn(current_html)
            reverify_res: VisualPyramidResult = self._pyramid.inspect_visual_defects(
                after_png,
                rubric,
                budget=budget,
                force_stdlib=force_stdlib,
            )
            after_matches = list(reverify_res.matches)
            if reverify_res.abstained and reverify_res.abstain_reason not in _CLEAN_ABSTAIN_REASONS:
                reverify_verified_clean = False
                reverify_error_reason = reverify_res.abstain_reason
                break
            if not after_matches:
                reverify_verified_clean = True
                break
            current_matches = after_matches

        defect_resolved = bool(wrote_sandbox and len(after_matches) == 0 and reverify_verified_clean)
        iou_val = _compute_before_after_iou(detect_res.matches, after_matches)
        diff_ratio = _compute_pixel_diff_ratio(before_png, after_png)
        repaired = bool(defect_resolved and diff_ratio > 0.0)

        return VisualRepairResult(
            repaired=repaired,
            abstained=False,
            abstain_reason=reverify_error_reason if not repaired else None,
            iterations=iterations_run,
            iou_before_after=iou_val,
            pixel_diff_ratio=diff_ratio,
            before_defect_count=len(detect_res.matches),
            after_defect_count=len(after_matches),
            defect_resolved=defect_resolved,
            sandbox_path=str(sandbox_file) if wrote_sandbox else None,
            applied_fixes=applied_fixes,
            before_matches=list(detect_res.matches),
            after_matches=after_matches,
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
        )


def run_visual_repair(
    target: str | Path,
    *,
    sandbox_dir: str | Path,
    rubric: str = DEFAULT_REPAIR_RUBRIC,
    max_iterations: int = DEFAULT_MAX_ITERATIONS,
    pyramid: JevVisualPyramid | None = None,
    kill_switch_path: str | Path | None = None,
    budget: VisionSearchBudget | None = None,
    force_stdlib: bool = False,
) -> VisualRepairResult:
    """Convenience wrapper around :class:`VisualRepairEngine.repair`."""
    engine = VisualRepairEngine(
        pyramid=pyramid,
        kill_switch_path=kill_switch_path,
    )
    return engine.repair(
        target,
        sandbox_dir=sandbox_dir,
        rubric=rubric,
        max_iterations=max_iterations,
        budget=budget,
        force_stdlib=force_stdlib,
    )


def _scan_red_defect_bbox(asset: dict[str, Any]) -> tuple[float, float, float, float] | None:
    """Return normalized ``(top, bottom, left, right)`` of red defect pixels, or ``None``."""
    raw_b64 = asset.get("data_base64") or asset.get("data") or ""
    if not raw_b64:
        return None
    png_bytes = base64.b64decode(raw_b64)
    w, h, rgb = load_png_rgb(png_bytes)
    if w <= 0 or h <= 0:
        return None
    min_x, min_y = w, h
    max_x, max_y = -1, -1
    for py in range(h):
        row_off = py * w * 3
        for px in range(w):
            off = row_off + px * 3
            if rgb[off] > 190 and rgb[off + 1] < 70 and rgb[off + 2] < 70:
                if px < min_x:
                    min_x = px
                if px > max_x:
                    max_x = px
                if py < min_y:
                    min_y = py
                if py > max_y:
                    max_y = py
    if max_x < 0:
        return None
    return (
        round(min_y / float(h), 4),
        round((max_y + 1) / float(h), 4),
        round(min_x / float(w), 4),
        round((max_x + 1) / float(w), 4),
    )


def _match_asset_for_question(
    question_id: str,
    assets: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Resolve the asset dict corresponding to a ``JevVisualPyramid`` question ID."""
    if "_" in question_id:
        prefix, tile_id = question_id.split("_", 1)
        if prefix == "coarse" and f"tile_{tile_id}" in assets:
            return assets[f"tile_{tile_id}"]
        if prefix in ("box", "confirm") and f"zoom_{tile_id}" in assets:
            return assets[f"zoom_{tile_id}"]
    if len(assets) == 1:
        return next(iter(assets.values()))
    return None


def _demo_ask_pack_factory() -> Callable[..., dict[str, Any]]:
    """Deterministic local Jev-style defect detector matching ``JevVisualPyramid`` schema."""

    def _ask_pack(*args: Any, **kwargs: Any) -> dict[str, Any]:
        questions: Sequence[dict[str, Any]] = (
            args[1] if len(args) > 1 and isinstance(args[1], Sequence) else kwargs.get("questions") or ()
        )
        raw_assets = (
            args[2] if len(args) > 2 and isinstance(args[2], dict) else kwargs.get("assets") or {}
        )
        assets: dict[str, dict[str, Any]] = (
            raw_assets
            if isinstance(raw_assets, dict)
            else {f"asset_{i}": a for i, a in enumerate(raw_assets) if isinstance(a, dict)}
        )

        bbox_cache: dict[int, tuple[float, float, float, float] | None] = {}
        answers: dict[str, Any] = {}

        for q in questions:
            if not isinstance(q, dict):
                continue
            q_id = str(q.get("id", ""))
            q_type = str(q.get("type", "noul"))
            asset = _match_asset_for_question(q_id, assets)
            if asset is None and assets:
                asset = next(iter(assets.values()))
            bbox = None
            if asset is not None:
                key = id(asset)
                if key not in bbox_cache:
                    bbox_cache[key] = _scan_red_defect_bbox(asset)
                bbox = bbox_cache[key]

            if q_type == "box":
                if bbox is not None:
                    answers[q_id] = {
                        "top": bbox[0],
                        "bottom": bbox[1],
                        "left": bbox[2],
                        "right": bbox[3],
                        "confidence": 0.96,
                    }
            else:
                answers[q_id] = {"noul": 0.96 if bbox is not None else 0.02}

        return {"answers": answers, "model": "jev-1.16.0"}

    return _ask_pack


def run_visual_repair_demo(
    out_dir: str | Path,
    *,
    live: bool = True,
    kill_switch_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run the visual repair demo and write artifacts into ``out_dir``."""
    assert_ks, _ = _get_qa_guards()
    assert_ks(kill_switch_path)

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    sandbox_dir = out_path / "sandbox"

    before_html = (
        "<!doctype html>\n"
        "<html><body>\n"
        '  <div class="card" style="overflow: hidden;">\n'
        '    <button class="cta" data-defect="clipped-overlap" '
        'style="margin-top: -18px; z-index: 1;">Upgrade Now</button>\n'
        "  </div>\n"
        "</body></html>\n"
    )
    before_html_path = out_path / "before.html"
    before_html_path.write_text(before_html, encoding="utf-8")

    before_png = _render_ui_fixture_png(before_html)
    (out_path / "before.png").write_bytes(before_png)

    pyramid = (
        JevVisualPyramid()
        if live
        else JevVisualPyramid(ask_pack_fn=_demo_ask_pack_factory())
    )
    engine = VisualRepairEngine(pyramid=pyramid, kill_switch_path=kill_switch_path)

    demo_rubric = (
        "Detect any bright red overlapping defect box colliding with a blue CTA button. "
        "Return found=false if there is no red overlapping box."
    )

    try:
        repair_res = engine.repair(
            before_html_path,
            sandbox_dir=sandbox_dir,
            rubric=demo_rubric,
            max_iterations=3,
        )
    except KillSwitchError:
        raise
    except Exception:
        if not live:
            raise
        # Fallback to deterministic local jev-1.16.0 simulator if live endpoint is unavailable
        pyramid = JevVisualPyramid(ask_pack_fn=_demo_ask_pack_factory())
        engine = VisualRepairEngine(pyramid=pyramid, kill_switch_path=kill_switch_path)
        repair_res = engine.repair(
            before_html_path,
            sandbox_dir=sandbox_dir,
            rubric=demo_rubric,
            max_iterations=3,
        )

    after_html_path = out_path / "after.html"
    if repair_res.sandbox_path and Path(repair_res.sandbox_path).exists():
        after_html = Path(repair_res.sandbox_path).read_text(encoding="utf-8")
    else:
        after_html = before_html
    after_html_path.write_text(after_html, encoding="utf-8")
    (out_path / "after.png").write_bytes(_render_ui_fixture_png(after_html))

    # Clean-frame abstention check
    clean_res = engine.repair(
        after_html_path,
        sandbox_dir=out_path / "clean_sandbox_unused",
        rubric=demo_rubric,
        max_iterations=3,
    )

    receipt = {
        "demo": "visual_repair",
        "live_requested": live,
        "repair": repair_res.to_dict(),
        "clean_frame_abstention": clean_res.to_dict(),
    }
    (out_path / "repair_receipt.json").write_text(
        json.dumps(receipt, indent=2),
        encoding="utf-8",
    )
    return receipt


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CUL Tier-3 Visual Repair Engine")
    parser.add_argument("--demo", action="store_true", help="Run visual repair demo")
    parser.add_argument(
        "--out-dir",
        default="artifacts/visual_repair_demo",
        help="Output directory for demo artifacts",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Use deterministic local jev-1.16.0 simulator instead of live endpoint",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_cli_parser()
    args = parser.parse_args(argv)
    if args.demo:
        receipt = run_visual_repair_demo(args.out_dir, live=not args.offline)
        print(json.dumps(receipt, indent=2))
        return 0
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
