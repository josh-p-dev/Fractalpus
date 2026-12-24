"""Unit tests for fractalpus.cul.defect_ticket."""

from __future__ import annotations

import hashlib
import pytest

from fractalpus.cul.defect_ticket import (
    SCHEMA_VERSION,
    VALID_DEFECT_CLASSES,
    VALID_ORACLE_STATUSES,
    VALID_SEVERITIES,
    DefectTicket,
    HuntDefect,
    build_defect_ticket,
    detect_all_defect_classes,
    detect_component_width_text_truncation,
    detect_geometric_container_text_overflow,
    detect_html_defects,
    detect_invalid_css_color_alpha,
    detect_z_index_occlusion_stacking,
    parse_css_color,
    validate_defect_ticket,
)

SAMPLE_SHA256 = hashlib.sha256(b"sample-frame").hexdigest()
SAMPLE_RECEIPT = "jev-call-abc123"


class TestDefectTicketSchema:
    def test_all_six_defect_classes_roundtrip(self) -> None:
        expected_classes = {
            "invalid_css_color_alpha",
            "geometric_container_text_overflow",
            "z_index_occlusion_stacking",
            "component_width_text_truncation",
            "general_visual_regression",
            "creative_media_artifact",
        }
        assert VALID_DEFECT_CLASSES == expected_classes
        assert VALID_SEVERITIES == {"P0", "P1", "P2", "P3"}
        assert VALID_ORACLE_STATUSES == {"FIXED", "REGRESSED", "UNRESOLVED"}

        for dclass in sorted(VALID_DEFECT_CLASSES):
            ticket = build_defect_ticket(
                defect_id=f"DEF-{dclass}",
                defect_class=dclass,
                severity="P1",
                bbox_px={"x": 10, "y": 20, "w": 100, "h": 40},
                suspected_selector_or_component="#btn-save",
                observed_evidence=f"Detected {dclass}",
                suggested_fix_hint="Fix it",
                jev_receipt_call_id=SAMPLE_RECEIPT,
                image_sha256=SAMPLE_SHA256,
                before_receipt_call_id="jev-before-001",
                oracle_status="FIXED",
            )
            assert ticket.schema_version == SCHEMA_VERSION
            assert validate_defect_ticket(ticket) == []
            raw = ticket.to_dict()
            reloaded = DefectTicket.from_dict(raw)
            assert reloaded == ticket

    def test_validate_negative_cases(self) -> None:
        base = {
            "schema_version": SCHEMA_VERSION,
            "defect_id": "DEF-001",
            "defect_class": "invalid_css_color_alpha",
            "severity": "P0",
            "bbox_px": {"x": 0, "y": 0, "w": 10, "h": 10},
            "suspected_selector_or_component": "#hdr",
            "observed_evidence": "Low contrast",
            "suggested_fix_hint": "Darken text",
            "jev_receipt_call_id": SAMPLE_RECEIPT,
            "image_sha256": SAMPLE_SHA256,
            "before_receipt_call_id": None,
            "oracle_status": None,
        }
        assert validate_defect_ticket(base) == []

        # Missing receipt when required
        no_receipt = dict(base, jev_receipt_call_id=None)
        assert validate_defect_ticket(no_receipt, require_receipt=True)
        assert validate_defect_ticket(no_receipt, require_receipt=False) == []

        # Bad sha256
        assert validate_defect_ticket(dict(base, image_sha256="not-a-sha"))

        # Negative bbox w/h
        assert validate_defect_ticket(dict(base, bbox_px={"x": 0, "y": 0, "w": -1, "h": 10}))
        assert validate_defect_ticket(dict(base, bbox_px={"x": 0, "y": 0, "w": 10, "h": -5}))

        # Bool is not a valid int in bbox
        assert validate_defect_ticket(dict(base, bbox_px={"x": True, "y": 0, "w": 10, "h": 10}))

        # Invalid oracle_status
        assert validate_defect_ticket(dict(base, oracle_status="MAYBE"))

        # Invalid severity
        assert validate_defect_ticket(dict(base, severity="P9"))

        # Invalid schema_version
        assert validate_defect_ticket(dict(base, schema_version="wrong.v0"))

        # Invalid defect_class
        assert validate_defect_ticket(dict(base, defect_class="unknown_class"))

        # Empty required string
        assert validate_defect_ticket(dict(base, observed_evidence="   "))

        with pytest.raises(ValueError):
            DefectTicket.from_dict(dict(base, jev_receipt_call_id=""), require_receipt=True)


class TestColorAlphaDetector:
    def test_parse_css_color_valid_and_invalid(self) -> None:
        assert parse_css_color("#fff") == (255, 255, 255, 1.0)
        assert parse_css_color("#0000") == (0, 0, 0, 0.0)
        assert parse_css_color("#112233") == (17, 34, 51, 1.0)
        parsed8 = parse_css_color("#ff000080")
        assert parsed8 is not None
        assert parsed8[:3] == (255, 0, 0)
        assert abs(parsed8[3] - (128 / 255.0)) < 1e-6

        assert parse_css_color("rgb(10, 20, 30)") == (10, 20, 30, 1.0)
        assert parse_css_color("rgba(255, 255, 255, 0.5)") == (255, 255, 255, 0.5)
        assert parse_css_color("rgba(0, 0, 0, 50%)") == (0, 0, 0, 0.5)
        assert parse_css_color("rgb(10 20 30 / 0.25)") == (10, 20, 30, 0.25)

        # Invalid hex lengths & chars
        for bad in ("#12", "#12345", "#1234567", "#123456789", "#zzzzzz"):
            assert parse_css_color(bad) is None

        # Out-of-range RGB / alpha / bad arity
        for bad in (
            "rgb(256, 0, 0)",
            "rgb(-1, 0, 0)",
            "rgba(0, 0, 0, 1.5)",
            "rgba(0, 0, 0, -0.1)",
            "rgba(0, 0, 0, 120%)",
            "rgba(0, 0, 0)",
        ):
            assert parse_css_color(bad) is None

    def test_detect_invalid_hex_rgba_and_alpha_contrast(self) -> None:
        css = """
        .bad-hex { color: #12345; background: #fff; }
        .bad-rgba { color: rgba(300, 0, 0, 1.5); }
        .invisible { color: rgba(0, 0, 0, 0); background: #ffffff; }
        .low-alpha { color: #00000018; background-color: #ffffff; }
        """
        findings = detect_invalid_css_color_alpha(css)
        reasons = {f["reason"] for f in findings}
        assert "malformed_hex_color" in reasons
        assert "invalid_rgb_rgba_syntax_or_range" in reasons
        assert "invisible_text_alpha_zero" in reasons
        assert "low_alpha_composited_contrast" in reasons

    def test_clean_css_negative_control(self) -> None:
        css = """
        .good { color: #111111; background-color: #ffffff; }
        .accent { color: rgba(255, 255, 255, 1.0); background-color: #0b3d91; }
        """
        assert detect_invalid_css_color_alpha(css) == []


class TestGeometricOverflowDetector:
    def test_svg_text_and_shape_overflow(self) -> None:
        svg = """
        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 100">
          <rect id="card" x="10" y="10" width="80" height="40" />
          <text id="label" x="15" y="30" font-size="16">Extremely Long Overflowing Label</text>
          <circle id="dot" cx="195" cy="50" r="20" />
        </svg>
        """
        findings = detect_geometric_container_text_overflow(svg)
        selectors = {f["selector"] for f in findings}
        assert "#label" in selectors
        assert "#dot" in selectors

    def test_svg_clean_negative_control(self) -> None:
        svg = """
        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 100">
          <rect id="card" x="10" y="10" width="180" height="80" />
          <text id="label" x="20" y="50" font-size="12">OK</text>
        </svg>
        """
        assert detect_geometric_container_text_overflow(svg) == []

    def test_dict_bbox_overflow_and_clean(self) -> None:
        items = [
            {
                "selector": ".pill",
                "container_bbox": {"x": 0, "y": 0, "w": 100, "h": 30},
                "content_bbox": {"x": 0, "y": 0, "w": 140, "h": 24},
            },
            {
                "selector": ".ok-pill",
                "container_bbox": {"x": 0, "y": 0, "w": 100, "h": 30},
                "content_bbox": {"x": 5, "y": 5, "w": 80, "h": 20},
            },
        ]
        findings = detect_geometric_container_text_overflow(items)
        assert len(findings) == 1
        assert findings[0]["selector"] == ".pill"


class TestZIndexOcclusionDetector:
    def test_overlap_and_hit_test_stack(self) -> None:
        elements = [
            {
                "selector": "#submit-btn",
                "bbox_px": {"x": 100, "y": 100, "w": 120, "h": 40},
                "z_index": 1,
                "interactive": True,
                "pointer_events": "auto",
                "opacity": 1.0,
            },
            {
                "selector": ".modal-backdrop",
                "bbox_px": {"x": 90, "y": 90, "w": 200, "h": 100},
                "z_index": 10,
                "interactive": False,
                "pointer_events": "auto",
                "opacity": 0.6,
            },
            {
                "selector": "#nav-link",
                "bbox_px": {"x": 400, "y": 10, "w": 80, "h": 24},
                "z_index": 1,
                "interactive": True,
                "hit_test_stack": [".banner-overlay", "#nav-link"],
            },
        ]
        findings = detect_z_index_occlusion_stacking(elements)
        selectors = {f["selector"] for f in findings}
        assert "#submit-btn" in selectors
        assert "#nav-link" in selectors

    def test_pointer_events_none_negative_control(self) -> None:
        elements = [
            {
                "selector": "#submit-btn",
                "bbox_px": {"x": 100, "y": 100, "w": 120, "h": 40},
                "z_index": 1,
                "interactive": True,
                "pointer_events": "auto",
                "opacity": 1.0,
            },
            {
                "selector": ".watermark",
                "bbox_px": {"x": 90, "y": 90, "w": 200, "h": 100},
                "z_index": 10,
                "interactive": False,
                "pointer_events": "none",
                "opacity": 0.2,
            },
        ]
        assert detect_z_index_occlusion_stacking(elements) == []


class TestWidthTruncationDetector:
    def test_scroll_width_ellipsis_and_narrow_clip(self) -> None:
        elements = [
            {
                "selector": "#title",
                "client_width": 100,
                "scroll_width": 180,
                "bbox_px": {"x": 0, "y": 0, "w": 100, "h": 24},
            },
            {
                "selector": "#subtitle",
                "style": "overflow: hidden; white-space: nowrap; text-overflow: ellipsis;",
                "bbox_px": {"x": 0, "y": 30, "w": 80, "h": 20},
            },
            {
                "selector": "#badge",
                "style": "overflow: hidden; width: 24px;",
                "text": "Long Badge",
                "bbox_px": {"x": 0, "y": 60, "w": 24, "h": 20},
            },
        ]
        findings = detect_component_width_text_truncation(elements)
        assert {f["selector"] for f in findings} == {"#title", "#subtitle", "#badge"}

    def test_clean_width_negative_control(self) -> None:
        elements = [
            {
                "selector": "#ok",
                "client_width": 150,
                "scroll_width": 150,
                "style": "overflow: visible; width: 150px;",
                "text": "Fits",
            }
        ]
        assert detect_component_width_text_truncation(elements) == []


class TestDetectAllDefectClasses:
    def test_produces_validated_tickets_and_never_fabricates_receipt(self) -> None:
        html_or_css = ".bad { color: rgba(0, 0, 0, 0); background: #fff; }"
        svg = '<svg viewBox="0 0 100 50"><text x="10" y="25" font-size="16">Overflowing Text Value</text></svg>'
        elements = [
            {"selector": "#btn", "client_width": 50, "scroll_width": 120},
        ]

        # Must fail when receipt is required and missing
        with pytest.raises(ValueError):
            detect_all_defect_classes(
                html_or_css=html_or_css,
                svg_or_boxes=svg,
                elements=elements,
                image_sha256=SAMPLE_SHA256,
                jev_receipt_call_id=None,
                require_receipt=True,
            )

        tickets = detect_all_defect_classes(
            html_or_css=html_or_css,
            svg_or_boxes=svg,
            elements=elements,
            image_sha256=SAMPLE_SHA256,
            jev_receipt_call_id=SAMPLE_RECEIPT,
            require_receipt=True,
        )
        assert len(tickets) >= 3
        classes = {t.defect_class for t in tickets}
        assert "invalid_css_color_alpha" in classes
        assert "geometric_container_text_overflow" in classes
        assert "component_width_text_truncation" in classes
        for t in tickets:
            assert validate_defect_ticket(t) == []


class TestDetectHtmlDefects:
    def test_detects_all_rescued_categories(self) -> None:
        html = """<!DOCTYPE html>
        <html>
        <head>
          <script src="https://cdn.example.com/lib.js"></script>
          <style>.hidden-btn { display: none; }</style>
        </head>
        <body>
          <button id="ghost" class="hidden-btn">Ghost</button>
          <button>No label</button>
          <img src="/logo.png">
          <a href="#">Dead</a>
          <div id="lowc" style="color: rgba(255,255,255,0.1); background-color: #ffffff;">Bad contrast</div>
          <div id="clip" style="overflow:hidden;width:20px;">Clipped</div>
          <script>window.ok = true;
        </body>
        </html>"""
        defects = detect_html_defects(html)
        assert all(isinstance(d, HuntDefect) for d in defects)
        cats = {d.category for d in defects}
        assert "hidden_control" in cats
        assert "missing_aria_label" in cats
        assert "missing_alt" in cats
        assert "broken_link" in cats
        assert "low_contrast" in cats
        assert "clipped_overflow" in cats
        assert "unbalanced_script" in cats
        assert "external_origin" in cats

        # Check HuntDefect dict fields
        sample = defects[0].to_dict()
        for key in ("defect_id", "severity", "category", "selector", "message", "auto_fixable", "fixed", "verified", "confidence"):
            assert key in sample

    def test_clean_html_returns_empty(self) -> None:
        html = """<!DOCTYPE html>
        <html lang="en">
        <head><meta charset="utf-8"><title>Clean</title></head>
        <body>
          <button id="save" aria-label="Save" style="color:#ffffff;background-color:#1f6feb;">Save</button>
          <img src="/local.png" alt="Logo">
          <a href="/home">Home</a>
          <script>window.ready = true;</script>
        </body>
        </html>"""
        assert detect_html_defects(html) == []
