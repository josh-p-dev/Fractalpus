"""Canonical visual defect ticket schema, deterministic detectors, and HTML defect scanner.

Provides:
- ``DefectTicket`` frozen dataclass & validation schema (``fractalpus.visual_defect.v1``)
- Deterministic detectors for the four core visual defect classes:
  1. ``invalid_css_color_alpha`` (CSS color/hex/rgba parsing + alpha-composited WCAG contrast)
  2. ``geometric_container_text_overflow`` (SVG bounds + structured dict container overflow)
  3. ``z_index_occlusion_stacking`` (stacking/occlusion overlap + hit-test stack checks)
  4. ``component_width_text_truncation`` (``scroll_width > client_width + 1`` & ellipsis/clipping)
- ``detect_all_defect_classes`` orchestrator producing validated ``DefectTicket`` objects
- Rescued ``HuntDefect`` and ``detect_html_defects`` for DOM/HTML regression scanning

Pure Python 3.10+ standard library only.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from html.parser import HTMLParser
from typing import Any

__all__ = [
    "SCHEMA_VERSION",
    "VALID_DEFECT_CLASSES",
    "VALID_SEVERITIES",
    "VALID_ORACLE_STATUSES",
    "VALID_RECEIPT_KINDS",
    "DefectTicket",
    "validate_defect_ticket",
    "build_defect_ticket",
    "parse_css_color",
    "detect_invalid_css_color_alpha",
    "detect_geometric_container_text_overflow",
    "detect_z_index_occlusion_stacking",
    "detect_component_width_text_truncation",
    "detect_all_defect_classes",
    "HuntDefect",
    "detect_html_defects",
]

SCHEMA_VERSION = "fractalpus.visual_defect.v1"

VALID_DEFECT_CLASSES = frozenset(
    {
        "invalid_css_color_alpha",
        "geometric_container_text_overflow",
        "z_index_occlusion_stacking",
        "component_width_text_truncation",
        "general_visual_regression",
        "creative_media_artifact",
    }
)

VALID_SEVERITIES = frozenset({"P0", "P1", "P2", "P3"})

VALID_ORACLE_STATUSES = frozenset({"FIXED", "REGRESSED", "UNRESOLVED"})

VALID_RECEIPT_KINDS = frozenset({"jev_hosted", "local_deterministic"})

_SEVERITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_HEX_TOKEN_RE = re.compile(r"#([0-9a-zA-Z]+)")
_FUNC_COLOR_RE = re.compile(r"\b(rgba?)\s*\(([^)]*)\)", re.IGNORECASE)
_NAMED_COLORS: dict[str, tuple[int, int, int, float]] = {
    "black": (0, 0, 0, 1.0),
    "white": (255, 255, 255, 1.0),
    "red": (255, 0, 0, 1.0),
    "green": (0, 128, 0, 1.0),
    "blue": (0, 0, 255, 1.0),
    "gray": (128, 128, 128, 1.0),
    "grey": (128, 128, 128, 1.0),
    "yellow": (255, 255, 0, 1.0),
    "cyan": (0, 255, 255, 1.0),
    "magenta": (255, 0, 255, 1.0),
    "transparent": (0, 0, 0, 0.0),
}

_REQUIRED_TEXT_FIELDS = (
    "defect_id",
    "suspected_selector_or_component",
    "observed_evidence",
    "suggested_fix_hint",
)


def _normalize_bbox(bbox: Mapping[str, Any]) -> dict[str, int]:
    return {
        "x": int(bbox["x"]),
        "y": int(bbox["y"]),
        "w": int(bbox["w"]),
        "h": int(bbox["h"]),
    }


def _extract_bbox_from_element(elem: Mapping[str, Any]) -> dict[str, int]:
    raw = elem.get("bbox_px") or elem.get("rect")
    if isinstance(raw, Mapping):
        x = raw.get("x", 0)
        y = raw.get("y", 0)
        w = raw.get("w", raw.get("width", 0))
        h = raw.get("h", raw.get("height", 0))
        return {"x": int(round(float(x))), "y": int(round(float(y))), "w": max(0, int(round(float(w)))), "h": max(0, int(round(float(h))))}
    return {"x": 0, "y": 0, "w": 0, "h": 0}


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _emit_organ_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: str | os.PathLike[str] | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.defect_ticket"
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
        "crash_count": 1 if crashed else 0,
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
            phase=f"ghost_hands:{action}",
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


@dataclass(frozen=True)
class DefectTicket:
    """Canonical structured ticket describing a single visual defect."""

    defect_id: str
    defect_class: str
    severity: str
    bbox_px: dict[str, int]
    suspected_selector_or_component: str
    observed_evidence: str
    suggested_fix_hint: str
    jev_receipt_call_id: str | None
    image_sha256: str
    schema_version: str = SCHEMA_VERSION
    before_receipt_call_id: str | None = None
    oracle_status: str | None = None
    receipt_kind: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "defect_id": self.defect_id,
            "defect_class": self.defect_class,
            "severity": self.severity,
            "bbox_px": dict(self.bbox_px),
            "suspected_selector_or_component": self.suspected_selector_or_component,
            "observed_evidence": self.observed_evidence,
            "suggested_fix_hint": self.suggested_fix_hint,
            "jev_receipt_call_id": self.jev_receipt_call_id,
            "image_sha256": self.image_sha256,
            "before_receipt_call_id": self.before_receipt_call_id,
            "oracle_status": self.oracle_status,
            "receipt_kind": self.receipt_kind,
        }

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        require_receipt: bool = True,
    ) -> DefectTicket:
        errors = validate_defect_ticket(data, require_receipt=require_receipt)
        if errors:
            raise ValueError(f"Invalid DefectTicket: {'; '.join(errors)}")
        raw_bbox = data["bbox_px"]
        return cls(
            defect_id=str(data["defect_id"]),
            defect_class=str(data["defect_class"]),
            severity=str(data["severity"]),
            bbox_px=_normalize_bbox(raw_bbox),
            suspected_selector_or_component=str(data["suspected_selector_or_component"]),
            observed_evidence=str(data["observed_evidence"]),
            suggested_fix_hint=str(data["suggested_fix_hint"]),
            jev_receipt_call_id=data.get("jev_receipt_call_id"),
            image_sha256=str(data["image_sha256"]).lower(),
            schema_version=str(data.get("schema_version", SCHEMA_VERSION)),
            before_receipt_call_id=data.get("before_receipt_call_id"),
            oracle_status=data.get("oracle_status"),
            receipt_kind=data.get("receipt_kind"),
        )


def validate_defect_ticket(
    ticket: DefectTicket | Mapping[str, Any],
    *,
    require_receipt: bool = True,
) -> list[str]:
    """Validate a ``DefectTicket`` or mapping. Returns a list of error strings (empty = valid)."""
    data: Mapping[str, Any] = ticket.to_dict() if isinstance(ticket, DefectTicket) else ticket
    if not isinstance(data, Mapping):
        return ["ticket must be a DefectTicket or mapping"]

    errors: list[str] = []

    schema_version = data.get("schema_version")
    if schema_version != SCHEMA_VERSION:
        errors.append(f"schema_version must be {SCHEMA_VERSION!r}, got {schema_version!r}")

    defect_class = data.get("defect_class")
    if defect_class not in VALID_DEFECT_CLASSES:
        errors.append(f"invalid defect_class: {defect_class!r}")

    severity = data.get("severity")
    if severity not in VALID_SEVERITIES:
        errors.append(f"invalid severity: {severity!r}")

    oracle_status = data.get("oracle_status")
    if oracle_status is not None and oracle_status not in VALID_ORACLE_STATUSES:
        errors.append(f"invalid oracle_status: {oracle_status!r}")

    receipt_kind = data.get("receipt_kind")
    if receipt_kind is not None and receipt_kind not in VALID_RECEIPT_KINDS:
        errors.append(f"invalid receipt_kind: {receipt_kind!r}")

    bbox = data.get("bbox_px")
    if not isinstance(bbox, Mapping):
        errors.append("bbox_px must be a mapping with keys x, y, w, h")
    else:
        for key in ("x", "y", "w", "h"):
            if key not in bbox:
                errors.append(f"bbox_px missing required key {key!r}")
            elif not _is_strict_int(bbox[key]):
                errors.append(f"bbox_px[{key!r}] must be an int, got {type(bbox[key]).__name__}")
        if _is_strict_int(bbox.get("w")) and bbox["w"] < 0:
            errors.append(f"bbox_px['w'] must be >= 0, got {bbox['w']}")
        if _is_strict_int(bbox.get("h")) and bbox["h"] < 0:
            errors.append(f"bbox_px['h'] must be >= 0, got {bbox['h']}")

    image_sha = data.get("image_sha256")
    if not isinstance(image_sha, str) or not _SHA256_RE.match(image_sha):
        errors.append("image_sha256 must be a 64-character hex string")

    for field_name in _REQUIRED_TEXT_FIELDS:
        val = data.get(field_name)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"{field_name} must be a non-empty string")

    receipt_id = data.get("jev_receipt_call_id")
    if require_receipt:
        if not isinstance(receipt_id, str) or not receipt_id.strip():
            errors.append("jev_receipt_call_id must be a non-empty string when require_receipt=True")
    elif receipt_id is not None and not isinstance(receipt_id, str):
        errors.append("jev_receipt_call_id must be a string or None")

    before_id = data.get("before_receipt_call_id")
    if before_id is not None and not isinstance(before_id, str):
        errors.append("before_receipt_call_id must be a string or None")

    return errors


def build_defect_ticket(
    *,
    defect_id: str,
    defect_class: str,
    severity: str,
    bbox_px: Mapping[str, int],
    suspected_selector_or_component: str,
    observed_evidence: str,
    suggested_fix_hint: str,
    jev_receipt_call_id: str | None,
    image_sha256: str,
    before_receipt_call_id: str | None = None,
    oracle_status: str | None = None,
    receipt_kind: str | None = None,
    require_receipt: bool = True,
) -> DefectTicket:
    """Construct and validate a ``DefectTicket`` instance."""
    ticket = DefectTicket(
        defect_id=defect_id,
        defect_class=defect_class,
        severity=severity,
        bbox_px=_normalize_bbox(bbox_px),
        suspected_selector_or_component=suspected_selector_or_component,
        observed_evidence=observed_evidence,
        suggested_fix_hint=suggested_fix_hint,
        jev_receipt_call_id=jev_receipt_call_id,
        image_sha256=image_sha256.lower() if isinstance(image_sha256, str) else "",
        schema_version=SCHEMA_VERSION,
        before_receipt_call_id=before_receipt_call_id,
        oracle_status=oracle_status,
        receipt_kind=receipt_kind,
    )
    errors = validate_defect_ticket(ticket, require_receipt=require_receipt)
    if errors:
        raise ValueError(f"Invalid DefectTicket: {'; '.join(errors)}")
    _emit_organ_decision_effect(
        action="build_defect_ticket",
        consumer_id="fractalpus.ghost_hands.defect_ticket.DefectTicket",
        activation_mechanism="fractalpus.ghost_hands.defect_ticket:build_defect_ticket",
        before="raw_ticket_fields",
        after=f"ticket:{ticket.defect_class}:{ticket.severity}",
        receipt_id=ticket.defect_id,
        effective=True,
        detail={
            "defect_class": ticket.defect_class,
            "severity": ticket.severity,
            "receipt_kind": ticket.receipt_kind,
        },
    )
    return ticket


# ---------------------------------------------------------------------------
# Color parsing & WCAG alpha-composited contrast
# ---------------------------------------------------------------------------

def _is_hex_digits(s: str) -> bool:
    return bool(s) and all(c in "0123456789abcdefABCDEF" for c in s)


def _parse_alpha_token(raw: str) -> float | None:
    tok = raw.strip()
    if not tok:
        return None
    if tok.endswith("%"):
        try:
            pct = float(tok[:-1].strip())
        except ValueError:
            return None
        if not math.isfinite(pct) or pct < 0.0 or pct > 100.0:
            return None
        return pct / 100.0
    try:
        val = float(tok)
    except ValueError:
        return None
    if not math.isfinite(val) or val < 0.0 or val > 1.0:
        return None
    return val


def _parse_rgb_channel(raw: str) -> int | None:
    tok = raw.strip()
    if not tok:
        return None
    if tok.endswith("%"):
        try:
            pct = float(tok[:-1].strip())
        except ValueError:
            return None
        if not math.isfinite(pct) or pct < 0.0 or pct > 100.0:
            return None
        return int(round((pct / 100.0) * 255.0))
    try:
        val = float(tok)
    except ValueError:
        return None
    if not math.isfinite(val) or val < 0.0 or val > 255.0:
        return None
    return int(round(val))


def parse_css_color(raw: str) -> tuple[int, int, int, float] | None:
    """Parse a CSS hex, ``rgb()``, ``rgba()``, or basic named color into ``(r, g, b, a)``.

    Returns ``None`` if the string is malformed or contains out-of-range components.
    """
    if not isinstance(raw, str):
        return None
    s = raw.strip().lower()
    if not s:
        return None

    if s in _NAMED_COLORS:
        return _NAMED_COLORS[s]

    if s.startswith("#"):
        hex_part = s[1:]
        if not _is_hex_digits(hex_part):
            return None
        if len(hex_part) == 3:
            r = int(hex_part[0] * 2, 16)
            g = int(hex_part[1] * 2, 16)
            b = int(hex_part[2] * 2, 16)
            return (r, g, b, 1.0)
        if len(hex_part) == 4:
            r = int(hex_part[0] * 2, 16)
            g = int(hex_part[1] * 2, 16)
            b = int(hex_part[2] * 2, 16)
            a = int(hex_part[3] * 2, 16) / 255.0
            return (r, g, b, a)
        if len(hex_part) == 6:
            r = int(hex_part[0:2], 16)
            g = int(hex_part[2:4], 16)
            b = int(hex_part[4:6], 16)
            return (r, g, b, 1.0)
        if len(hex_part) == 8:
            r = int(hex_part[0:2], 16)
            g = int(hex_part[2:4], 16)
            b = int(hex_part[4:6], 16)
            a = int(hex_part[6:8], 16) / 255.0
            return (r, g, b, a)
        return None

    m = re.fullmatch(r"(rgba?)\s*\(([^)]*)\)", s)
    if not m:
        return None
    fn = m.group(1)
    inner = m.group(2).strip()
    if not inner:
        return None

    # Support comma syntax and modern space/slash syntax: rgb(r g b / a)
    if "/" in inner:
        left, right = inner.split("/", 1)
        if "/" in right:
            return None
        rgb_parts = left.replace(",", " ").split()
        alpha_raw = right.strip()
        if len(rgb_parts) != 3:
            return None
        alpha = _parse_alpha_token(alpha_raw)
        if alpha is None:
            return None
    elif "," in inner:
        parts = [p.strip() for p in inner.split(",")]
        if fn == "rgba":
            if len(parts) != 4:
                return None
            rgb_parts = parts[:3]
            alpha = _parse_alpha_token(parts[3])
            if alpha is None:
                return None
        else:
            if len(parts) not in (3, 4):
                return None
            rgb_parts = parts[:3]
            alpha = _parse_alpha_token(parts[3]) if len(parts) == 4 else 1.0
            if alpha is None:
                return None
    else:
        parts = inner.split()
        if fn == "rgb" and len(parts) == 3:
            rgb_parts = parts
            alpha = 1.0
        else:
            return None

    r = _parse_rgb_channel(rgb_parts[0])
    g = _parse_rgb_channel(rgb_parts[1])
    b = _parse_rgb_channel(rgb_parts[2])
    if r is None or g is None or b is None:
        return None
    return (r, g, b, alpha)


def _srgb_to_linear(channel_255: float) -> float:
    c = max(0.0, min(1.0, channel_255 / 255.0))
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _relative_luminance(rgb: tuple[float, float, float]) -> float:
    r, g, b = rgb
    return 0.2126 * _srgb_to_linear(r) + 0.7152 * _srgb_to_linear(g) + 0.0722 * _srgb_to_linear(b)


def _alpha_composite(
    fg: tuple[int, int, int, float],
    bg: tuple[int, int, int, float],
) -> tuple[float, float, float]:
    fg_a = fg[3]
    bg_a = bg[3]
    out_a = fg_a + bg_a * (1.0 - fg_a)
    if out_a <= 0.0:
        return (255.0, 255.0, 255.0)
    r = (fg[0] * fg_a + bg[0] * bg_a * (1.0 - fg_a)) / out_a
    g = (fg[1] * fg_a + bg[1] * bg_a * (1.0 - fg_a)) / out_a
    b = (fg[2] * fg_a + bg[2] * bg_a * (1.0 - fg_a)) / out_a
    return (r, g, b)


def _wcag_contrast_ratio(fg: tuple[int, int, int, float], bg: tuple[int, int, int, float]) -> float:
    bg_eff = _alpha_composite(bg, (255, 255, 255, 1.0)) if bg[3] < 1.0 else (float(bg[0]), float(bg[1]), float(bg[2]))
    fg_eff = _alpha_composite(fg, (int(round(bg_eff[0])), int(round(bg_eff[1])), int(round(bg_eff[2])), 1.0))
    l1 = _relative_luminance(fg_eff)
    l2 = _relative_luminance(bg_eff)
    brighter = max(l1, l2)
    darker = min(l1, l2)
    return (brighter + 0.05) / (darker + 0.05)


_STYLE_DECL_RE = re.compile(r"([a-zA-Z-]+)\s*:\s*([^;{}]+)")


def _extract_css_blocks(html_or_css: str) -> list[tuple[str, dict[str, str]]]:
    """Extract ``(selector, {prop: value})`` pairs from CSS rules and inline HTML style attributes."""
    blocks: list[tuple[str, dict[str, str]]] = []
    # 1. Inline HTML style="..." attributes
    for m in re.finditer(r"<([a-zA-Z][a-zA-Z0-9_-]*)\b([^>]*)>", html_or_css):
        tag = m.group(1).lower()
        attr_str = m.group(2)
        style_m = re.search(r"""style\s*=\s*(["'])(.*?)\1""", attr_str, re.IGNORECASE | re.DOTALL)
        if not style_m:
            continue
        id_m = re.search(r"""\bid\s*=\s*(["'])(.*?)\1""", attr_str, re.IGNORECASE)
        cls_m = re.search(r"""\bclass\s*=\s*(["'])(.*?)\1""", attr_str, re.IGNORECASE)
        if id_m and id_m.group(2).strip():
            sel = f"#{id_m.group(2).strip()}"
        elif cls_m and cls_m.group(2).strip():
            sel = f"{tag}.{cls_m.group(2).strip().split()[0]}"
        else:
            sel = tag
        decls = {k.strip().lower(): v.strip() for k, v in _STYLE_DECL_RE.findall(style_m.group(2))}
        if decls:
            blocks.append((sel, decls))

    # 2. CSS rule blocks inside <style> tags or standalone CSS
    style_tags = re.findall(r"<style\b[^>]*>(.*?)</style>", html_or_css, re.IGNORECASE | re.DOTALL)
    css_sources = style_tags if style_tags else ([html_or_css] if "<" not in html_or_css else [])
    for css in css_sources:
        cleaned = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
        for rule_m in re.finditer(r"([^{}]+)\{([^{}]*)\}", cleaned):
            sel = " ".join(rule_m.group(1).strip().split())
            decls = {k.strip().lower(): v.strip() for k, v in _STYLE_DECL_RE.findall(rule_m.group(2))}
            if decls:
                blocks.append((sel or "css-rule", decls))
    return blocks


def _strip_important(val: str) -> str:
    return re.sub(r"\s*!\s*important\s*$", "", val, flags=re.IGNORECASE).strip()


def _extract_first_color_token(val: str) -> str | None:
    cleaned = _strip_important(val)
    fn_m = _FUNC_COLOR_RE.search(cleaned)
    if fn_m:
        return fn_m.group(0)
    hex_m = _HEX_TOKEN_RE.search(cleaned)
    if hex_m:
        return hex_m.group(0)
    first_word = cleaned.split()[0].lower() if cleaned.split() else ""
    if first_word in _NAMED_COLORS:
        return first_word
    return None


def detect_invalid_css_color_alpha(html_or_css: str) -> list[dict[str, Any]]:
    """Detect malformed CSS colors/hex-alpha tokens, invisible alpha==0 text, and low-contrast collisions."""
    if not isinstance(html_or_css, str) or not html_or_css.strip():
        return []

    findings: list[dict[str, Any]] = []
    blocks = _extract_css_blocks(html_or_css)
    color_props = ("color", "background-color", "background", "border-color", "fill", "stroke")

    for sel, decls in blocks:
        parsed_color_vals: dict[str, tuple[int, int, int, float]] = {}

        for prop in color_props:
            if prop not in decls:
                continue
            raw_val = _strip_important(decls[prop])
            # Check malformed hex tokens inside the declaration value
            for hm in _HEX_TOKEN_RE.finditer(raw_val):
                tok = hm.group(0)
                if parse_css_color(tok) is None:
                    findings.append(
                        {
                            "defect_class": "invalid_css_color_alpha",
                            "severity": "P1",
                            "selector": sel,
                            "property": prop,
                            "token": tok,
                            "reason": "malformed_hex_color",
                            "evidence": f"Invalid hex color token {tok!r} in {prop} on {sel}.",
                            "fix_hint": "Use valid 3/4/6/8-digit hex (#rgb, #rgba, #rrggbb, #rrggbbaa).",
                            "bbox_px": {"x": 0, "y": 0, "w": 0, "h": 0},
                        }
                    )
            # Check malformed rgb()/rgba() tokens
            for fm in _FUNC_COLOR_RE.finditer(raw_val):
                tok = fm.group(0)
                if parse_css_color(tok) is None:
                    findings.append(
                        {
                            "defect_class": "invalid_css_color_alpha",
                            "severity": "P1",
                            "selector": sel,
                            "property": prop,
                            "token": tok,
                            "reason": "invalid_rgb_rgba_syntax_or_range",
                            "evidence": f"Invalid CSS color function {tok!r} in {prop} on {sel}.",
                            "fix_hint": "Ensure rgb()/rgba() has valid arity, channels in 0..255, and alpha in 0..1 or 0%..100%.",
                            "bbox_px": {"x": 0, "y": 0, "w": 0, "h": 0},
                        }
                    )

            first_tok = _extract_first_color_token(raw_val)
            if first_tok is not None:
                parsed = parse_css_color(first_tok)
                if parsed is not None:
                    parsed_color_vals[prop] = parsed

        fg = parsed_color_vals.get("color")
        bg = parsed_color_vals.get("background-color") or parsed_color_vals.get("background")

        if fg is not None and fg[3] == 0.0:
            findings.append(
                {
                    "defect_class": "invalid_css_color_alpha",
                    "severity": "P0",
                    "selector": sel,
                    "property": "color",
                    "token": decls.get("color", ""),
                    "reason": "invisible_text_alpha_zero",
                    "evidence": f"Foreground text color on {sel} has alpha == 0 (invisible text).",
                    "fix_hint": "Set text color alpha > 0 with WCAG contrast ratio >= 3.0.",
                    "bbox_px": {"x": 0, "y": 0, "w": 0, "h": 0},
                }
            )
        elif fg is not None and bg is not None:
            ratio = _wcag_contrast_ratio(fg, bg)
            if ratio < 3.0:
                findings.append(
                    {
                        "defect_class": "invalid_css_color_alpha",
                        "severity": "P0",
                        "selector": sel,
                        "property": "color/background",
                        "contrast_ratio": round(ratio, 3),
                        "reason": "low_alpha_composited_contrast",
                        "evidence": (
                            f"Alpha-composited contrast ratio on {sel} is {ratio:.2f}:1 (< 3.0:1)."
                        ),
                        "fix_hint": "Increase foreground/background luminance contrast or alpha opacity to reach >= 4.5:1.",
                        "bbox_px": {"x": 0, "y": 0, "w": 0, "h": 0},
                    }
                )

    return findings


# ---------------------------------------------------------------------------
# Geometric container & text overflow detector
# ---------------------------------------------------------------------------

def _parse_svg_float(val: str | None, default: float = 0.0) -> float:
    if val is None:
        return default
    m = re.match(r"\s*([+-]?(?:\d+\.?\d*|\.\d+))", str(val))
    if not m:
        return default
    try:
        return float(m.group(1))
    except ValueError:
        return default


def _local_tag(tag: str) -> str:
    return tag.split("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _detect_svg_overflow(svg_source: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    try:
        root = ET.fromstring(svg_source.strip())
    except ET.ParseError:
        return findings

    vb_raw = root.attrib.get("viewBox") or root.attrib.get("viewbox")
    vb: tuple[float, float, float, float] | None = None
    if vb_raw:
        parts = [p for p in re.split(r"[\s,]+", vb_raw.strip()) if p]
        if len(parts) == 4:
            try:
                vb = (float(parts[0]), float(parts[1]), float(parts[2]), float(parts[3]))
            except ValueError:
                vb = None
    if vb is None:
        w = _parse_svg_float(root.attrib.get("width"), 0.0)
        h = _parse_svg_float(root.attrib.get("height"), 0.0)
        if w > 0 and h > 0:
            vb = (0.0, 0.0, w, h)

    containers: list[tuple[str, float, float, float, float]] = []
    for elem in root.iter():
        t = _local_tag(elem.tag)
        elem_id = elem.attrib.get("id", t)
        if t == "rect":
            rx = _parse_svg_float(elem.attrib.get("x"))
            ry = _parse_svg_float(elem.attrib.get("y"))
            rw = _parse_svg_float(elem.attrib.get("width"))
            rh = _parse_svg_float(elem.attrib.get("height"))
            if rw > 0 and rh > 0:
                containers.append((f"#{elem_id}" if elem.attrib.get("id") else "rect", rx, ry, rx + rw, ry + rh))
            if vb is not None and (rx < vb[0] - 0.5 or ry < vb[1] - 0.5 or rx + rw > vb[0] + vb[2] + 0.5 or ry + rh > vb[1] + vb[3] + 0.5):
                findings.append(
                    {
                        "defect_class": "geometric_container_text_overflow",
                        "severity": "P1",
                        "selector": f"#{elem_id}" if elem.attrib.get("id") else "rect",
                        "reason": "rect_exceeds_viewbox",
                        "evidence": f"SVG <rect> ({elem_id}) exceeds viewBox bounds.",
                        "fix_hint": "Expand viewBox or reposition/resize the <rect> to fit within bounds.",
                        "bbox_px": {"x": int(round(rx)), "y": int(round(ry)), "w": max(0, int(round(rw))), "h": max(0, int(round(rh)))},
                    }
                )
        elif t == "circle":
            cx = _parse_svg_float(elem.attrib.get("cx"))
            cy = _parse_svg_float(elem.attrib.get("cy"))
            r = _parse_svg_float(elem.attrib.get("r"))
            if vb is not None and r > 0 and (cx - r < vb[0] - 0.5 or cy - r < vb[1] - 0.5 or cx + r > vb[0] + vb[2] + 0.5 or cy + r > vb[1] + vb[3] + 0.5):
                findings.append(
                    {
                        "defect_class": "geometric_container_text_overflow",
                        "severity": "P1",
                        "selector": f"#{elem_id}" if elem.attrib.get("id") else "circle",
                        "reason": "circle_exceeds_viewbox",
                        "evidence": f"SVG <circle> ({elem_id}) exceeds viewBox bounds.",
                        "fix_hint": "Expand viewBox or reduce radius/reposition the <circle>.",
                        "bbox_px": {"x": int(round(cx - r)), "y": int(round(cy - r)), "w": max(0, int(round(2 * r))), "h": max(0, int(round(2 * r)))},
                    }
                )
        elif t == "ellipse":
            cx = _parse_svg_float(elem.attrib.get("cx"))
            cy = _parse_svg_float(elem.attrib.get("cy"))
            rx = _parse_svg_float(elem.attrib.get("rx"))
            ry = _parse_svg_float(elem.attrib.get("ry"))
            if vb is not None and (rx > 0 or ry > 0) and (cx - rx < vb[0] - 0.5 or cy - ry < vb[1] - 0.5 or cx + rx > vb[0] + vb[2] + 0.5 or cy + ry > vb[1] + vb[3] + 0.5):
                findings.append(
                    {
                        "defect_class": "geometric_container_text_overflow",
                        "severity": "P1",
                        "selector": f"#{elem_id}" if elem.attrib.get("id") else "ellipse",
                        "reason": "ellipse_exceeds_viewbox",
                        "evidence": f"SVG <ellipse> ({elem_id}) exceeds viewBox bounds.",
                        "fix_hint": "Expand viewBox or resize/reposition the <ellipse>.",
                        "bbox_px": {"x": int(round(cx - rx)), "y": int(round(cy - ry)), "w": max(0, int(round(2 * rx))), "h": max(0, int(round(2 * ry)))},
                    }
                )

    for elem in root.iter():
        if _local_tag(elem.tag) != "text":
            continue
        text_content = "".join(elem.itertext()).strip()
        if not text_content:
            continue
        elem_id = elem.attrib.get("id", "text")
        sel = f"#{elem_id}" if elem.attrib.get("id") else "text"
        font_size = _parse_svg_float(elem.attrib.get("font-size"), 14.0)
        style_attr = elem.attrib.get("style", "")
        if "font-size" in style_attr.lower():
            m_fs = re.search(r"font-size\s*:\s*([0-9.]+)", style_attr, re.IGNORECASE)
            if m_fs:
                font_size = float(m_fs.group(1))
        est_w = font_size * len(text_content) * 0.58
        est_h = font_size
        tx = _parse_svg_float(elem.attrib.get("x"))
        ty = _parse_svg_float(elem.attrib.get("y"))
        anchor = (elem.attrib.get("text-anchor") or "start").strip().lower()
        if anchor == "middle":
            x0, x1 = tx - est_w / 2.0, tx + est_w / 2.0
        elif anchor == "end":
            x0, x1 = tx - est_w, tx
        else:
            x0, x1 = tx, tx + est_w
        y0, y1 = ty - est_h, ty

        bbox = {"x": int(round(x0)), "y": int(round(y0)), "w": max(0, int(round(est_w))), "h": max(0, int(round(est_h)))}

        if vb is not None and (x0 < vb[0] - 0.5 or y0 < vb[1] - 0.5 or x1 > vb[0] + vb[2] + 0.5 or y1 > vb[1] + vb[3] + 0.5):
            findings.append(
                {
                    "defect_class": "geometric_container_text_overflow",
                    "severity": "P1",
                    "selector": sel,
                    "reason": "text_exceeds_viewbox",
                    "evidence": f"SVG <text> ({text_content[:40]!r}) overflows viewBox bounds (est width={est_w:.1f}px).",
                    "fix_hint": "Reduce font-size, wrap text, or widen the SVG viewBox.",
                    "bbox_px": bbox,
                }
            )
            continue

        for c_sel, cx0, cy0, cx1, cy1 in containers:
            # Check if the text origin sits inside this container rect
            if cx0 <= tx <= cx1 and cy0 <= ty <= cy1:
                if x0 < cx0 - 0.5 or x1 > cx1 + 0.5 or y0 < cy0 - 0.5 or y1 > cy1 + 0.5:
                    findings.append(
                        {
                            "defect_class": "geometric_container_text_overflow",
                            "severity": "P1",
                            "selector": sel,
                            "container": c_sel,
                            "reason": "text_exceeds_container_rect",
                            "evidence": (
                                f"SVG <text> ({text_content[:40]!r}) overflows container {c_sel} "
                                f"(text [{x0:.1f},{x1:.1f}] vs rect [{cx0:.1f},{cx1:.1f}])."
                            ),
                            "fix_hint": f"Widen container {c_sel} or wrap/shorten text {sel}.",
                            "bbox_px": bbox,
                        }
                    )
                    break

    return findings


def detect_geometric_container_text_overflow(
    source: str | Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Detect geometric container/text overflow in SVG markup or structured bbox dicts."""
    if isinstance(source, str):
        if "<svg" in source.lower():
            return _detect_svg_overflow(source)
        return []

    findings: list[dict[str, Any]] = []
    for item in source:
        if not isinstance(item, Mapping):
            continue
        c_bbox = item.get("container_bbox")
        t_bbox = item.get("content_bbox")
        if not isinstance(c_bbox, Mapping) or not isinstance(t_bbox, Mapping):
            continue
        sel = str(item.get("selector") or "element")
        cx = float(c_bbox.get("x", 0))
        cy = float(c_bbox.get("y", 0))
        cw = float(c_bbox.get("w", c_bbox.get("width", 0)))
        ch = float(c_bbox.get("h", c_bbox.get("height", 0)))
        tx = float(t_bbox.get("x", 0))
        ty = float(t_bbox.get("y", 0))
        tw = float(t_bbox.get("w", t_bbox.get("width", 0)))
        th = float(t_bbox.get("h", t_bbox.get("height", 0)))

        overflow_right = (tx + tw) - (cx + cw)
        overflow_bottom = (ty + th) - (cy + ch)
        overflow_left = cx - tx
        overflow_top = cy - ty
        if overflow_right > 1.0 or overflow_bottom > 1.0 or overflow_left > 1.0 or overflow_top > 1.0:
            findings.append(
                {
                    "defect_class": "geometric_container_text_overflow",
                    "severity": "P1",
                    "selector": sel,
                    "reason": "content_bbox_exceeds_container",
                    "evidence": (
                        f"Content bbox for {sel} overflows container "
                        f"(L={overflow_left:.1f}, T={overflow_top:.1f}, R={overflow_right:.1f}, B={overflow_bottom:.1f})."
                    ),
                    "fix_hint": "Increase container dimensions or allow content wrapping/scrolling.",
                    "bbox_px": {
                        "x": int(round(tx)),
                        "y": int(round(ty)),
                        "w": max(0, int(round(tw))),
                        "h": max(0, int(round(th))),
                    },
                }
            )
    return findings


# ---------------------------------------------------------------------------
# Z-index occlusion & stacking detector
# ---------------------------------------------------------------------------

def _rect_intersection_area(a: dict[str, int], b: dict[str, int]) -> float:
    x0 = max(a["x"], b["x"])
    y0 = max(a["y"], b["y"])
    x1 = min(a["x"] + a["w"], b["x"] + b["w"])
    y1 = min(a["y"] + a["h"], b["y"] + b["h"])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    return float((x1 - x0) * (y1 - y0))


def detect_z_index_occlusion_stacking(elements: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Detect interactive elements occluded by higher-z/later opaque pointer-events layers or hit-test mismatches."""
    findings: list[dict[str, Any]] = []
    if not elements:
        return findings

    parsed: list[tuple[int, Mapping[str, Any], str, dict[str, int], int, bool, str, float]] = []
    for idx, elem in enumerate(elements):
        if not isinstance(elem, Mapping):
            continue
        sel = str(elem.get("selector") or f"element-{idx}")
        bbox = _extract_bbox_from_element(elem)
        try:
            z = int(elem.get("z_index", 0) or 0)
        except (TypeError, ValueError):
            z = 0
        interactive = bool(elem.get("interactive", False))
        pointer_events = str(elem.get("pointer_events", "auto")).strip().lower()
        try:
            opacity = float(elem.get("opacity", 1.0) if elem.get("opacity") is not None else 1.0)
        except (TypeError, ValueError):
            opacity = 1.0
        parsed.append((idx, elem, sel, bbox, z, interactive, pointer_events, opacity))

    reported: set[str] = set()

    for idx, elem, sel, bbox, z, interactive, _pe, _op in parsed:
        # 1. Explicit occluded_by or hit_test_stack / elements_from_point check
        explicit_occ = elem.get("occluded_by")
        hit_stack = elem.get("hit_test_stack") or elem.get("elements_from_point")
        if interactive and explicit_occ:
            findings.append(
                {
                    "defect_class": "z_index_occlusion_stacking",
                    "severity": "P0",
                    "selector": sel,
                    "occluded_by": str(explicit_occ),
                    "reason": "explicit_occlusion",
                    "evidence": f"Interactive target {sel} is occluded by {explicit_occ}.",
                    "fix_hint": f"Adjust z-index or stacking context so {sel} sits above {explicit_occ}.",
                    "bbox_px": bbox,
                }
            )
            reported.add(sel)
            continue

        if interactive and isinstance(hit_stack, Sequence) and not isinstance(hit_stack, (str, bytes)) and len(hit_stack) > 0:
            top = str(hit_stack[0])
            if top and top != sel:
                findings.append(
                    {
                        "defect_class": "z_index_occlusion_stacking",
                        "severity": "P0",
                        "selector": sel,
                        "occluded_by": top,
                        "reason": "hit_test_stack_mismatch",
                        "evidence": f"Hit-test top element for {sel} is {top} instead of target.",
                        "fix_hint": f"Ensure {top} does not intercept pointer events over {sel} (set pointer-events:none or raise z-index).",
                        "bbox_px": bbox,
                    }
                )
                reported.add(sel)
                continue

        # 2. Geometric overlap check for interactive targets
        if not interactive or sel in reported:
            continue
        target_area = float(bbox["w"] * bbox["h"])
        if target_area <= 0.0:
            continue
        for o_idx, _o_elem, o_sel, o_bbox, o_z, _o_int, o_pe, o_op in parsed:
            if o_idx == idx:
                continue
            if o_pe == "none" or o_op <= 0.05:
                continue
            if o_z < z or (o_z == z and o_idx < idx):
                continue
            inter_area = _rect_intersection_area(bbox, o_bbox)
            ratio = inter_area / target_area
            if ratio >= 0.25:
                findings.append(
                    {
                        "defect_class": "z_index_occlusion_stacking",
                        "severity": "P0",
                        "selector": sel,
                        "occluded_by": o_sel,
                        "overlap_ratio": round(ratio, 3),
                        "reason": "z_index_overlap_occlusion",
                        "evidence": (
                            f"Interactive target {sel} (z={z}) is {ratio * 100:.0f}% covered by "
                            f"{o_sel} (z={o_z}, pointer-events={o_pe})."
                        ),
                        "fix_hint": f"Lower z-index of {o_sel}, set pointer-events:none, or raise z-index of {sel}.",
                        "bbox_px": bbox,
                    }
                )
                reported.add(sel)
                break

    return findings


# ---------------------------------------------------------------------------
# Component width & text truncation detector
# ---------------------------------------------------------------------------

def detect_component_width_text_truncation(elements: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Detect clipped/truncated component text via scroll_width, ellipsis, or narrow overflow:hidden styles."""
    findings: list[dict[str, Any]] = []
    for idx, elem in enumerate(elements):
        if not isinstance(elem, Mapping):
            continue
        sel = str(elem.get("selector") or f"element-{idx}")
        bbox = _extract_bbox_from_element(elem)
        style_raw = str(elem.get("style") or "").lower()
        compact_style = style_raw.replace(" ", "")
        text = str(elem.get("text") or "")

        client_w = elem.get("client_width")
        scroll_w = elem.get("scroll_width")
        if client_w is not None and scroll_w is not None:
            try:
                cw = float(client_w)
                sw = float(scroll_w)
            except (TypeError, ValueError):
                cw, sw = 0.0, 0.0
            if cw > 0.0 and sw > cw + 1.0:
                findings.append(
                    {
                        "defect_class": "component_width_text_truncation",
                        "severity": "P1",
                        "selector": sel,
                        "client_width": cw,
                        "scroll_width": sw,
                        "reason": "scroll_width_exceeds_client_width",
                        "evidence": f"Element {sel} overflows horizontally (scrollWidth={sw:.1f} > clientWidth={cw:.1f}).",
                        "fix_hint": "Widen component, allow wrapping, or use responsive min-width.",
                        "bbox_px": bbox,
                    }
                )
                continue

        has_ellipsis = "text-overflow:ellipsis" in compact_style or bool(elem.get("truncated", False))
        has_overflow_hidden = "overflow:hidden" in compact_style
        if has_ellipsis:
            findings.append(
                {
                    "defect_class": "component_width_text_truncation",
                    "severity": "P1",
                    "selector": sel,
                    "reason": "text_overflow_ellipsis",
                    "evidence": f"Element {sel} applies text-overflow:ellipsis truncation.",
                    "fix_hint": "Increase container width or expose full text without clipping.",
                    "bbox_px": bbox,
                }
            )
            continue

        if has_overflow_hidden:
            m_w = re.search(r"(?:^|;)width:(\d+(?:\.\d+)?)px", compact_style)
            if m_w:
                fixed_w = float(m_w.group(1))
                try:
                    font_size = float(elem.get("font_size", 14.0) or 14.0)
                except (TypeError, ValueError):
                    font_size = 14.0
                est_text_w = len(text) * font_size * 0.58 if text else 0.0
                if fixed_w < 40.0 or (est_text_w > 0.0 and est_text_w > fixed_w + 1.0):
                    findings.append(
                        {
                            "defect_class": "component_width_text_truncation",
                            "severity": "P1",
                            "selector": sel,
                            "reason": "narrow_fixed_width_overflow_hidden",
                            "evidence": (
                                f"Element {sel} clips content with overflow:hidden and fixed width {fixed_w:.0f}px."
                            ),
                            "fix_hint": "Remove fixed narrow width or allow wrapping/expansion.",
                            "bbox_px": bbox,
                        }
                    )
    return findings


# ---------------------------------------------------------------------------
# Unified detector -> DefectTicket list
# ---------------------------------------------------------------------------

def detect_all_defect_classes(
    *,
    html_or_css: str = "",
    svg_or_boxes: str | Sequence[Mapping[str, Any]] = (),
    elements: Sequence[Mapping[str, Any]] = (),
    image_sha256: str = "",
    jev_receipt_call_id: str | None = None,
    receipt_kind: str | None = None,
    require_receipt: bool = True,
) -> list[DefectTicket]:
    """Run all applicable deterministic detectors and return validated ``DefectTicket`` objects.

    Never fabricates a ``jev_receipt_call_id``. When ``require_receipt=True`` and
    findings exist without a caller-provided ``jev_receipt_call_id``, ticket validation
    raises ``ValueError``.
    """
    raw_findings: list[dict[str, Any]] = []
    if html_or_css:
        raw_findings.extend(detect_invalid_css_color_alpha(html_or_css))
    if svg_or_boxes:
        raw_findings.extend(detect_geometric_container_text_overflow(svg_or_boxes))
    if elements:
        raw_findings.extend(detect_z_index_occlusion_stacking(elements))
        raw_findings.extend(detect_component_width_text_truncation(elements))

    if not raw_findings:
        _emit_organ_decision_effect(
            action="detect_all_defect_classes",
            consumer_id="fractalpus.ghost_hands.defect_ticket.DefectTicket",
            activation_mechanism="fractalpus.ghost_hands.defect_ticket:detect_all_defect_classes",
            before="visual_inputs",
            after="tickets:0",
            receipt_id=f"detect_all:{(image_sha256 or 'none')[:12]}:0",
            effective=False,
            detail={"ticket_count": 0},
        )
        return []

    tickets: list[DefectTicket] = []
    for idx, f in enumerate(raw_findings, start=1):
        dclass = str(f["defect_class"])
        selector = str(f.get("selector", "element"))
        digest_seed = f"{dclass}:{selector}:{f.get('reason', '')}:{idx}".encode("utf-8")
        short_hash = hashlib.sha256(digest_seed).hexdigest()[:8]
        ticket = build_defect_ticket(
            defect_id=f"DEF-{idx:03d}-{short_hash}",
            defect_class=dclass,
            severity=str(f.get("severity", "P1")),
            bbox_px=f.get("bbox_px", {"x": 0, "y": 0, "w": 0, "h": 0}),
            suspected_selector_or_component=selector,
            observed_evidence=str(f.get("evidence", "")),
            suggested_fix_hint=str(f.get("fix_hint", "Inspect and fix visual defect.")),
            jev_receipt_call_id=jev_receipt_call_id,
            image_sha256=image_sha256,
            receipt_kind=receipt_kind,
            require_receipt=require_receipt,
        )
        tickets.append(ticket)
    _emit_organ_decision_effect(
        action="detect_all_defect_classes",
        consumer_id="fractalpus.ghost_hands.defect_ticket.DefectTicket",
        activation_mechanism="fractalpus.ghost_hands.defect_ticket:detect_all_defect_classes",
        before="visual_inputs",
        after=f"tickets:{len(tickets)}",
        receipt_id=f"detect_all:{(image_sha256 or 'none')[:12]}:{len(tickets)}",
        effective=bool(tickets),
        detail={"ticket_count": len(tickets)},
    )
    return tickets


# ---------------------------------------------------------------------------
# Rescued HuntDefect & detect_html_defects (compatible with counterfactual_harness)
# ---------------------------------------------------------------------------

_INTERACTIVE_TAGS = frozenset({"button", "input", "select", "textarea", "a"})
_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_IMPORTANT_RE = re.compile(r"\s*!\s*important\s*$", flags=re.IGNORECASE)
_CSS_NUM_RE = re.compile(r"^([+-]?(?:\d+\.?\d*|\.\d+))")
_TRANSFORM_ZERO_SCALE_RE = re.compile(
    r"\bscale(?:x|y)?\s*\(\s*0+(?:\.0+)?(?:\s*[,)])|\bscale\s*\([^)]*,\s*0+(?:\.0+)?\s*\)",
    flags=re.IGNORECASE,
)
_SCRIPT_OPEN_RE = re.compile(r"<script\b[^>]*>", re.IGNORECASE)
_SCRIPT_CLOSE_RE = re.compile(r"</script\s*>", re.IGNORECASE)
_EXTERNAL_ORIGIN_RE = re.compile(
    r"""<(?:script|link|img)\b[^>]*\b(?:src|href)\s*=\s*["']\s*https?://[^"']+["']""",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class HuntDefect:
    """Single ranked UI/visual defect discovered during an HTML defect scan."""

    defect_id: str
    severity: str
    category: str
    selector: str
    message: str
    auto_fixable: bool = False
    fixed: bool = False
    verified: bool = False
    confidence: float = 0.9

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _merge_css_decls(
    base: dict[str, tuple[str, bool]],
    override: dict[str, tuple[str, bool]],
) -> dict[str, tuple[str, bool]]:
    merged = dict(base)
    for prop, (val, is_imp) in override.items():
        if prop not in merged:
            merged[prop] = (val, is_imp)
        else:
            _, cur_imp = merged[prop]
            if is_imp or not cur_imp:
                merged[prop] = (val, is_imp)
    return merged


def _parse_css_declarations(style: str) -> dict[str, tuple[str, bool]]:
    cleaned = re.sub(r"/\*.*?\*/", "", style, flags=re.DOTALL)
    decls: dict[str, tuple[str, bool]] = {}
    for part in cleaned.split(";"):
        if ":" not in part:
            continue
        raw_prop, raw_val = part.split(":", 1)
        prop = raw_prop.strip().lower()
        val = " ".join(raw_val.strip().lower().split())
        if not prop or not val:
            continue
        is_imp = False
        if _IMPORTANT_RE.search(val):
            is_imp = True
            val = _IMPORTANT_RE.sub("", val).strip()
        if not val:
            continue
        if prop not in decls or is_imp or not decls[prop][1]:
            decls[prop] = (val, is_imp)
    return decls


def _parse_css_number(val: str) -> float | None:
    m = _CSS_NUM_RE.match(val.strip())
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _evaluate_hidden_decls(decls: dict[str, tuple[str, bool]]) -> str | None:
    if not decls:
        return None
    disp = decls.get("display", ("", False))[0]
    if disp == "none":
        return "display:none"
    vis = decls.get("visibility", ("", False))[0]
    if vis in ("hidden", "collapse"):
        return f"visibility:{vis}"
    if "opacity" in decls:
        op = _parse_css_number(decls["opacity"][0])
        if op is not None and op <= 0.0:
            return "opacity:0"
    if "width" in decls:
        w = _parse_css_number(decls["width"][0])
        min_w = _parse_css_number(decls["min-width"][0]) if "min-width" in decls else None
        if w is not None and w == 0.0 and not (min_w is not None and min_w > 0.0):
            return "width:0"
    if "height" in decls:
        h = _parse_css_number(decls["height"][0])
        min_h = _parse_css_number(decls["min-height"][0]) if "min-height" in decls else None
        if h is not None and h == 0.0 and not (min_h is not None and min_h > 0.0):
            return "height:0"
    if "transform" in decls and _TRANSFORM_ZERO_SCALE_RE.search(decls["transform"][0]):
        return "transform:scale(0)"
    return None


def _extract_css_rules(html: str) -> list[tuple[str, dict[str, tuple[str, bool]]]]:
    rules: list[tuple[str, dict[str, tuple[str, bool]]]] = []
    for style_match in re.finditer(r"<style\b[^>]*>(.*?)</style>", html, flags=re.IGNORECASE | re.DOTALL):
        css = re.sub(r"/\*.*?\*/", "", style_match.group(1), flags=re.DOTALL)
        for rule_match in re.finditer(r"([^{}]+)\{([^{}]*)\}", css):
            decls = _parse_css_declarations(rule_match.group(2))
            if not decls:
                continue
            for raw_sel in rule_match.group(1).split(","):
                sel = " ".join(raw_sel.strip().lower().split())
                if sel:
                    rules.append((sel, decls))
    return rules


def _selector_matches(sel: str, tag: str, attrs: dict[str, str]) -> bool:
    m = re.fullmatch(r"([a-z][a-z0-9_-]*)?((?:[#.][a-z0-9_-]+)*)", sel)
    if not m:
        return False
    sel_tag, qualifiers = m.group(1), m.group(2)
    if sel_tag and sel_tag != tag:
        return False
    if qualifiers:
        elem_id = attrs.get("id", "").strip().lower()
        elem_classes = set(attrs.get("class", "").strip().lower().split())
        for kind, name in re.findall(r"([#.])([a-z0-9_-]+)", qualifiers):
            if kind == "#" and elem_id != name:
                return False
            if kind == "." and name not in elem_classes:
                return False
    return bool(sel_tag or qualifiers)


def _element_hidden_reason(
    tag: str,
    attrs: dict[str, str],
    css_rules: Sequence[tuple[str, dict[str, tuple[str, bool]]]],
) -> str | None:
    if "hidden" in attrs:
        return "hidden attribute"
    merged: dict[str, tuple[str, bool]] = {}
    for sel, decls in css_rules:
        if _selector_matches(sel, tag, attrs):
            merged = _merge_css_decls(merged, decls)
    inline_style = attrs.get("style", "")
    if inline_style:
        merged = _merge_css_decls(merged, _parse_css_declarations(inline_style))
    return _evaluate_hidden_decls(merged)


class _DefectScanParser(HTMLParser):
    """Lightweight stdlib HTML parser for deterministic UI defect scanning."""

    def __init__(self, css_rules: Sequence[tuple[str, dict[str, tuple[str, bool]]]] = ()) -> None:
        super().__init__(convert_charrefs=True)
        self.defects: list[HuntDefect] = []
        self._counter = 0
        self._css_rules = css_rules
        self._ancestor_hidden: list[tuple[str, str | None]] = []

    def _next_id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}-{self._counter:03d}"

    @staticmethod
    def _selector(tag: str, attrs: dict[str, str]) -> str:
        elem_id = attrs.get("id", "").strip()
        if elem_id:
            return f"#{elem_id}"
        cls = attrs.get("class", "").strip().split()
        if cls:
            return f"{tag}.{cls[0]}"
        return tag

    def handle_starttag(self, tag: str, raw_attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attrs = {k.lower(): (v or "") for k, v in raw_attrs}
        sel = self._selector(t, attrs)
        style_raw = attrs.get("style", "")
        style = style_raw.lower()

        own_hidden = _element_hidden_reason(t, attrs, self._css_rules)
        ancestor_hidden = next((r for _, r in reversed(self._ancestor_hidden) if r), None)
        hidden_reason = own_hidden or ancestor_hidden

        # 0. Hidden interactive controls
        if t in _INTERACTIVE_TAGS and not (t == "input" and attrs.get("type", "text").lower() == "hidden"):
            if hidden_reason:
                self.defects.append(
                    HuntDefect(
                        defect_id=self._next_id("VIS"),
                        severity="P0",
                        category="hidden_control",
                        selector=sel,
                        message=f"Interactive <{t}> ({sel}) is hidden ({hidden_reason}).",
                        auto_fixable=False,
                        confidence=0.98,
                    )
                )

        if t not in _VOID_TAGS:
            self._ancestor_hidden.append((t, own_hidden))

        # 1. Interactive element missing accessible label
        if t in ("button", "input", "select", "textarea"):
            if t == "button":
                has_label = bool(attrs.get("aria-label", "").strip() or attrs.get("title", "").strip())
                if not has_label and not attrs.get("id", "").strip():
                    self.defects.append(
                        HuntDefect(
                            defect_id=self._next_id("A11Y"),
                            severity="P1",
                            category="missing_aria_label",
                            selector=sel,
                            message=f"Interactive <{t}> lacks aria-label or id.",
                            auto_fixable=True,
                            confidence=0.92,
                        )
                    )
            elif t == "input" and attrs.get("type", "text").lower() not in ("hidden", "submit", "button"):
                if not any(attrs.get(k, "").strip() for k in ("aria-label", "placeholder", "title", "id")):
                    self.defects.append(
                        HuntDefect(
                            defect_id=self._next_id("A11Y"),
                            severity="P1",
                            category="missing_aria_label",
                            selector=sel,
                            message="Input element lacks accessible label or placeholder.",
                            auto_fixable=True,
                            confidence=0.93,
                        )
                    )

        # 2. Image missing alt attribute
        if t == "img" and not attrs.get("alt", "").strip():
            self.defects.append(
                HuntDefect(
                    defect_id=self._next_id("A11Y"),
                    severity="P2",
                    category="missing_alt",
                    selector=sel,
                    message="<img> element is missing non-empty alt text.",
                    auto_fixable=True,
                    confidence=0.95,
                )
            )

        # 3. Broken/placeholder anchor href
        if t == "a":
            href = attrs.get("href", "").strip().lower()
            if href in ("", "#", "javascript:void(0)", "javascript:"):
                self.defects.append(
                    HuntDefect(
                        defect_id=self._next_id("NAV"),
                        severity="P2",
                        category="broken_link",
                        selector=sel,
                        message=f"Anchor has non-navigable href={href!r}.",
                        auto_fixable=False,
                        confidence=0.88,
                    )
                )

        # 4. Real alpha-composited contrast / invalid color check on inline styles
        if style_raw:
            decls = {k.strip().lower(): v.strip() for k, v in _STYLE_DECL_RE.findall(style_raw)}
            fg_tok = _extract_first_color_token(decls.get("color", "")) if "color" in decls else None
            bg_raw = decls.get("background-color") or decls.get("background")
            bg_tok = _extract_first_color_token(bg_raw) if bg_raw else None
            fg = parse_css_color(fg_tok) if fg_tok else None
            bg = parse_css_color(bg_tok) if bg_tok else None
            if fg is not None and fg[3] == 0.0:
                self.defects.append(
                    HuntDefect(
                        defect_id=self._next_id("CTR"),
                        severity="P0",
                        category="low_contrast",
                        selector=sel,
                        message="Foreground text color has alpha == 0 (invisible text).",
                        auto_fixable=True,
                        confidence=0.98,
                    )
                )
            elif fg is not None and bg is not None:
                ratio = _wcag_contrast_ratio(fg, bg)
                if ratio < 3.0:
                    self.defects.append(
                        HuntDefect(
                            defect_id=self._next_id("CTR"),
                            severity="P0",
                            category="low_contrast",
                            selector=sel,
                            message=f"Foreground and background colors collide (contrast {ratio:.2f}:1 < 3.0:1).",
                            auto_fixable=True,
                            confidence=0.97,
                        )
                    )

        # 5. Inline clipping / overflow:hidden with fixed tiny width
        compact_style = style.replace(" ", "")
        if "overflow:hidden" in compact_style and t in ("button", "div", "section"):
            m_w = re.search(r"width:(\d+)px", compact_style)
            if m_w and int(m_w.group(1)) < 40:
                self.defects.append(
                    HuntDefect(
                        defect_id=self._next_id("LAY"),
                        severity="P1",
                        category="clipped_overflow",
                        selector=sel,
                        message=f"Element has overflow:hidden with narrow fixed width ({m_w.group(1)}px).",
                        auto_fixable=True,
                        confidence=0.91,
                    )
                )

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        for idx in range(len(self._ancestor_hidden) - 1, -1, -1):
            if self._ancestor_hidden[idx][0] == t:
                del self._ancestor_hidden[idx:]
                break


def detect_html_defects(html: str) -> list[HuntDefect]:
    """Detect and rank UI/visual/a11y regressions in an HTML snapshot."""
    src = html or ""
    css_rules = _extract_css_rules(src)
    parser = _DefectScanParser(css_rules=css_rules)
    parser.feed(src)
    parser.close()

    defects = list(parser.defects)

    # Balanced <script> tags check (inlined; zero external QA module imports)
    script_open = len(_SCRIPT_OPEN_RE.findall(src))
    script_close = len(_SCRIPT_CLOSE_RE.findall(src))
    if script_open != script_close:
        defects.append(
            HuntDefect(
                defect_id=f"DOM-{len(defects) + 1:03d}",
                severity="P0",
                category="unbalanced_script",
                selector="script",
                message=f"Unbalanced <script> / </script> tags detected (open={script_open}, close={script_close}).",
                auto_fixable=False,
                confidence=0.99,
            )
        )

    # External origin reference check (inlined)
    ext_origins = _EXTERNAL_ORIGIN_RE.findall(src)
    if ext_origins:
        defects.append(
            HuntDefect(
                defect_id=f"SEC-{len(defects) + 1:03d}",
                severity="P1",
                category="external_origin",
                selector="head",
                message=f"External origin reference(s) detected: {len(ext_origins)}.",
                auto_fixable=False,
                confidence=0.94,
            )
        )

    defects.sort(key=lambda d: (_SEVERITY_RANK.get(d.severity, 9), -d.confidence, d.defect_id))
    _emit_organ_decision_effect(
        action="detect_html_defects",
        consumer_id="fractalpus.ghost_hands.counterfactual_harness",
        activation_mechanism="fractalpus.ghost_hands.defect_ticket:detect_html_defects",
        before="html_snapshot",
        after=f"hunt_defects:{len(defects)}",
        receipt_id=f"html_scan:{len(defects)}",
        effective=bool(defects),
        detail={"defect_count": len(defects)},
    )
    return defects
