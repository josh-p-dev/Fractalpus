"""Behavioral tests for the logo-free animated banner and hero artwork assets."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BANNER_PATH = REPO_ROOT / "assets" / "fractalpus-banner.svg"
HERO_PATH = REPO_ROOT / "assets" / "fractalpus-hero.jpg"

EXPECTED_ARIA_LABEL = (
    "Fractalpus — The Antigravity plugin that makes your swarms better, "
    "cheaper, and faster so you can actually ship the full thing."
)
EXPECTED_SUBTITLE_LINE_1 = (
    "The Antigravity plugin that makes your swarms better, cheaper, and faster"
)
EXPECTED_SUBTITLE_LINE_2 = "so you can actually ship the full thing."
FORBIDDEN_LOGO_IDS = (
    "fpb-mantleGrad",
    "fpb-eyeIris",
    "fpb-cosmosBg",
    "fpb-armGradL",
    "fpb-armGradR",
)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def test_banner_svg_is_valid_logo_free_and_animated() -> None:
    assert BANNER_PATH.is_file(), f"Missing banner asset: {BANNER_PATH}"
    raw_svg = BANNER_PATH.read_text(encoding="utf-8")
    root = ET.fromstring(raw_svg)

    assert _local_name(root.tag) == "svg"
    assert root.attrib.get("aria-label") == EXPECTED_ARIA_LABEL

    view_box = root.attrib.get("viewBox", "").split()
    assert len(view_box) == 4, f"Unexpected viewBox: {root.attrib.get('viewBox')!r}"
    vb_x, vb_y, vb_w, vb_h = (float(part) for part in view_box)
    assert vb_x == 0.0 and vb_y == 0.0
    assert vb_w == 1200.0
    assert vb_h in (220.0, 240.0)

    text_elements = [el for el in root.iter() if _local_name(el.tag) == "text"]
    text_values = ["".join(el.itertext()).strip() for el in text_elements]
    assert "FRACTALPUS" in text_values
    assert EXPECTED_SUBTITLE_LINE_1 in text_values
    assert EXPECTED_SUBTITLE_LINE_2 in text_values

    for el in text_elements:
        x_val = float(el.attrib["x"])
        assert 0.0 <= x_val < vb_w, f"Text x={x_val} out of bounds for width {vb_w}"

    ids = {el.attrib["id"] for el in root.iter() if "id" in el.attrib}
    for forbidden_id in FORBIDDEN_LOGO_IDS:
        assert forbidden_id not in ids, f"Leftover logo def ID present: {forbidden_id}"
        assert forbidden_id not in raw_svg, f"Leftover logo ID referenced: {forbidden_id}"

    tags = {_local_name(el.tag) for el in root.iter()}
    assert "animateMotion" in tags
    assert "animate" in tags


def test_hero_jpg_is_valid_exif_free_and_within_size_budget() -> None:
    assert HERO_PATH.is_file(), f"Missing hero artwork: {HERO_PATH}"
    data = HERO_PATH.read_bytes()

    assert data.startswith(b"\xff\xd8\xff"), "Hero image missing valid JPEG SOI header"
    assert data.endswith(b"\xff\xd9"), "Hero image missing valid JPEG EOI trailer"
    assert 50 * 1024 < len(data) <= 500 * 1024, (
        f"Hero image size {len(data)} bytes outside (50 KB, 500 KB] budget"
    )
    assert b"Exif\x00\x00" not in data, "Hero image must not contain EXIF metadata"
