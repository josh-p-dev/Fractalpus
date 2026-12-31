"""SVG structural checks, rasterizer, and HTML DOM skeleton diffing."""

from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.visual_cells.effects import _emit_ghost_hands_decision_effect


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
        _emit_ghost_hands_decision_effect(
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
                if sval == "" or sval.lower().startswith(("javascript:", "about:blank")) or sval == "#" or (local_tag in ("image", "img") and not sval.startswith(("http://", "https://", "data:", "#")) and not Path(sval).exists()):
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
    _emit_ghost_hands_decision_effect(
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
