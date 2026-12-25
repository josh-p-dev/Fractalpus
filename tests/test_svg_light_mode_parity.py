"""Parity, hygiene, and Playwright pixel-luminance tests for README SVG assets."""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
ASSETS_DIR = REPO_ROOT / "assets"

SVG_NS = "{http://www.w3.org/2000/svg}"
XLINK_HREF_ATTR = "{http://www.w3.org/1999/xlink}href"
MAX_ANIMATED_SVG_BYTES = 80 * 1024  # 81920 bytes

TARGET_SVGS: tuple[str, ...] = (
    "fractalpus-v3-living-organism.svg",
    "grand-experiment-honesty-ladder-animated.svg",
    "model-gearing-engine-animated.svg",
    "fractalpus-v3-banner.svg",
)

ALLOWED_URL_PREFIXES: tuple[str, ...] = (
    "http://www.w3.org/",
    "https://www.w3.org/",
)


def _local_name(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _parse_viewbox(viewbox: str) -> tuple[float, float, float, float]:
    parts = [p for p in re.split(r"[\s,]+", viewbox.strip()) if p]
    if len(parts) != 4:
        raise ValueError(f"Invalid viewBox: {viewbox!r}")
    x, y, w, h = (float(p) for p in parts)
    if w <= 0 or h <= 0:
        raise ValueError(f"Non-positive viewBox dimensions: {viewbox!r}")
    return x, y, w, h


def _parse_numeric_dim(raw: str | None) -> float | None:
    if raw is None:
        return None
    s = raw.strip()
    if s.endswith("%"):
        return None
    s = re.sub(r"px$", "", s)
    try:
        return float(s)
    except ValueError:
        return None


def _parse_rect_dimension(raw: str | None, viewbox_dim: float) -> float | None:
    if raw is None:
        return None
    s = raw.strip()
    if s.endswith("%"):
        try:
            return (float(s[:-1]) / 100.0) * viewbox_dim
        except ValueError:
            return None
    s = re.sub(r"px$", "", s)
    try:
        return float(s)
    except ValueError:
        return None


def _extract_style_text(root: ET.Element) -> str:
    return "\n".join(
        elem.text
        for elem in root.iter()
        if _local_name(elem.tag).lower() == "style" and elem.text
    )


def _extract_media_block(style_text: str, query_regex: str) -> str:
    cleaned = re.sub(r"/\*.*?\*/", "", style_text, flags=re.S)
    m = re.search(query_regex, cleaned, flags=re.I)
    if not m:
        return ""
    brace = cleaned.find("{", m.end() - 1)
    if brace == -1:
        return ""
    depth = 1
    j = brace + 1
    while j < len(cleaned) and depth > 0:
        if cleaned[j] == "{":
            depth += 1
        elif cleaned[j] == "}":
            depth -= 1
        j += 1
    return cleaned[brace + 1 : j - 1]


def _relative_luminance(rgb: tuple[int, int, int]) -> float:
    def _channel(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * _channel(r) + 0.7152 * _channel(g) + 0.0722 * _channel(b)


def _validate_sanitizer(svg_path: Path) -> list[str]:
    errors: list[str] = []
    raw_text = svg_path.read_text(encoding="utf-8")

    if re.search(r"<\s*script\b", raw_text, flags=re.I):
        errors.append("banned <script> tag")
    if re.search(r"<\s*foreignObject\b", raw_text, flags=re.I):
        errors.append("banned <foreignObject> tag")
    if re.search(r"javascript\s*:", raw_text, flags=re.I):
        errors.append("banned javascript: URI")
    if re.search(r"data\s*:", raw_text, flags=re.I):
        errors.append("banned data: URI")
    if re.search(r"@import\b", raw_text, flags=re.I):
        errors.append("banned @import rule")

    for url_match in re.finditer(r"https?://[^\s\"'<>)]+", raw_text, flags=re.I):
        url = url_match.group(0)
        if not any(url.startswith(prefix) for prefix in ALLOWED_URL_PREFIXES):
            errors.append(f"banned external URL: {url}")

    root = ET.parse(svg_path).getroot()
    for elem in root.iter():
        tag_local = _local_name(elem.tag).lower()
        if tag_local in ("script", "foreignobject"):
            errors.append(f"banned element <{tag_local}>")
        for attr_name in elem.attrib:
            if _local_name(attr_name).lower().startswith("on"):
                errors.append(f"banned event handler attribute {attr_name!r}")

    return errors


def _validate_id_integrity(svg_path: Path) -> list[str]:
    errors: list[str] = []
    root = ET.parse(svg_path).getroot()
    seen_ids: set[str] = set()
    dup_ids: set[str] = set()

    for elem in root.iter():
        elem_id = elem.attrib.get("id")
        if elem_id is not None:
            if elem_id in seen_ids:
                dup_ids.add(elem_id)
            seen_ids.add(elem_id)

    for dup in sorted(dup_ids):
        errors.append(f"duplicate id={dup!r}")

    raw_text = svg_path.read_text(encoding="utf-8")
    for ref in re.findall(r"url\(\s*#([^)\s'\"]+)\s*\)", raw_text):
        if ref not in seen_ids:
            errors.append(f"dangling url(#{ref})")

    for elem in root.iter():
        for attr in ("href", XLINK_HREF_ATTR):
            val = elem.attrib.get(attr)
            if val and val.startswith("#"):
                ref = val[1:]
                if ref not in seen_ids:
                    errors.append(f"dangling {attr}=#{ref}")

    return errors


# ---------------------------------------------------------------------------
# 1. Cross-SVG XML, Explicit Dimensions, Sanitizer & ID Integrity Checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("filename", TARGET_SVGS)
def test_target_svg_exists_valid_xml_and_explicit_dimensions(filename: str) -> None:
    svg_path = ASSETS_DIR / filename
    assert svg_path.is_file(), f"Missing SVG: {svg_path}"
    root = ET.parse(svg_path).getroot()
    assert root.tag == f"{SVG_NS}svg", f"{filename}: unexpected root tag {root.tag!r}"

    viewbox = (root.attrib.get("viewBox") or "").strip()
    assert viewbox, f"{filename}: missing viewBox"
    _, _, vb_w, vb_h = _parse_viewbox(viewbox)

    raw_w = root.attrib.get("width")
    raw_h = root.attrib.get("height")
    w = _parse_numeric_dim(raw_w)
    h = _parse_numeric_dim(raw_h)
    assert w is not None and h is not None, (
        f"{filename}: expected explicit numeric width/height, got width={raw_w!r}, height={raw_h!r}"
    )
    assert w == vb_w, f"{filename}: width={w} does not match viewBox width={vb_w}"
    assert h == vb_h, f"{filename}: height={h} does not match viewBox height={vb_h}"


@pytest.mark.parametrize("filename", TARGET_SVGS)
def test_target_svg_sanitizer_clean(filename: str) -> None:
    svg_path = ASSETS_DIR / filename
    errors = _validate_sanitizer(svg_path)
    assert not errors, f"{filename}: sanitizer violations: {errors}"


@pytest.mark.parametrize("filename", TARGET_SVGS)
def test_target_svg_id_integrity(filename: str) -> None:
    svg_path = ASSETS_DIR / filename
    errors = _validate_id_integrity(svg_path)
    assert not errors, f"{filename}: ID integrity violations: {errors}"


# ---------------------------------------------------------------------------
# 2. Living Organism SVG Light/Dark Parity & Timing Chip
# ---------------------------------------------------------------------------


def test_living_organism_color_schemes_and_full_bleed_bg() -> None:
    svg_path = ASSETS_DIR / "fractalpus-v3-living-organism.svg"
    root = ET.parse(svg_path).getroot()
    style_text = _extract_style_text(root)

    assert re.search(r"@media\s*\(\s*prefers-color-scheme\s*:\s*light\s*\)", style_text, flags=re.I)
    assert re.search(r"@media\s*\(\s*prefers-color-scheme\s*:\s*dark\s*\)", style_text, flags=re.I)

    _, _, vb_w, vb_h = _parse_viewbox(root.attrib["viewBox"])
    vb_area = vb_w * vb_h
    found_bg_rect = False
    for elem in root.iter():
        if _local_name(elem.tag) != "rect":
            continue
        rw = _parse_rect_dimension(elem.attrib.get("width"), vb_w)
        rh = _parse_rect_dimension(elem.attrib.get("height"), vb_h)
        if rw is None or rh is None or rw * rh < 0.95 * vb_area:
            continue
        fill = (elem.attrib.get("fill") or "").strip().lower()
        opacity = float(elem.attrib.get("opacity", "1"))
        fill_opacity = float(elem.attrib.get("fill-opacity", "1"))
        if fill not in ("none", "transparent") and opacity > 0.95 and fill_opacity > 0.95:
            found_bg_rect = True
            break
    assert found_bg_rect, "Missing opaque full-bleed background <rect> (>= 95% of viewBox)"

    light_block = _extract_media_block(
        style_text, r"@media\s*\(\s*prefers-color-scheme\s*:\s*light\s*\)"
    )
    assert light_block, "Failed to extract @media (prefers-color-scheme: light) block"

    # Collect hex colors declared directly in the light block plus any <defs> element referenced via url(#id)
    id_map = {elem.attrib["id"]: elem for elem in root.iter() if "id" in elem.attrib}
    referenced_defs_chunks: list[str] = [light_block]
    for ref_id in re.findall(r"url\(\s*#([^)\s'\"]+)\s*\)", light_block):
        if ref_id in id_map:
            referenced_defs_chunks.append(ET.tostring(id_map[ref_id], encoding="unicode"))
    light_palette_blob = "\n".join(referenced_defs_chunks).lower()

    for expected_hex in ("#f8fafc", "#ffffff", "#0f172a"):
        assert expected_hex in light_palette_blob, (
            f"Light-mode overrides/defs missing expected palette hex {expected_hex}"
        )


def test_living_organism_timing_chip_version_qualified() -> None:
    svg_path = ASSETS_DIR / "fractalpus-v3-living-organism.svg"
    raw_text = svg_path.read_text(encoding="utf-8")
    assert "<61s" not in raw_text and "&lt;61s" not in raw_text, (
        "Found bare '<61s' without version context"
    )
    assert "v3.0.0: 60.65s" in raw_text, "Expected version-qualified 'v3.0.0: 60.65s' timing chip"


# ---------------------------------------------------------------------------
# 3. Honesty Ladder SVG Parity & Size Limit
# ---------------------------------------------------------------------------


def test_honesty_ladder_size_and_scientific_parity() -> None:
    svg_path = ASSETS_DIR / "grand-experiment-honesty-ladder-animated.svg"
    size = svg_path.stat().st_size
    assert size < MAX_ANIMATED_SVG_BYTES, f"File size {size} >= {MAX_ANIMATED_SVG_BYTES} bytes"

    root = ET.parse(svg_path).getroot()
    id_map = {elem.attrib["id"]: elem for elem in root.iter() if "id" in elem.attrib}

    assert "col-measured" in id_map, "Missing #col-measured group"
    measured_text = " ".join(" ".join(id_map["col-measured"].itertext()).split())
    assert "K-3" in measured_text, "#col-measured missing K-3"
    assert "+22.20%" in measured_text, "#col-measured missing +22.20%"
    assert "q=3.18e-6" in measured_text, "#col-measured missing q=3.18e-6"

    full_text = " ".join(" ".join(root.itertext()).split())
    assert "UNIT_VERIFIED" in full_text, "Missing UNIT_VERIFIED tier labeling"
    assert "E/F/G" in full_text, "Missing E/F/G in UNIT_VERIFIED labeling"
    assert "I-1" in full_text and "M-1" in full_text, "Missing I-1/M-1 in UNIT_VERIFIED labeling"

    assert "J-4" in full_text, "Missing J-4 entry"
    assert "mech. cured" in full_text, "Missing 'mech. cured' qualifier for J-4"
    assert "acc. inconclusive" in full_text, "Missing 'acc. inconclusive' qualifier for J-4"

    descs = [
        " ".join("".join(elem.itertext()).split())
        for elem in root.iter()
        if _local_name(elem.tag).lower() == "desc"
    ]
    assert descs, "Missing <desc> element"
    desc_text = " ".join(descs)
    for required in ("K-3", "UNIT_VERIFIED", "I-1", "M-1", "mech. cured", "acc. inconclusive"):
        assert required in desc_text, f"<desc> missing required term {required!r}"


# ---------------------------------------------------------------------------
# 4. Model Gearing Engine SVG Visible Copy & Reduced Motion
# ---------------------------------------------------------------------------


def test_model_gearing_engine_visible_copy_and_reduced_motion() -> None:
    svg_path = ASSETS_DIR / "model-gearing-engine-animated.svg"
    root = ET.parse(svg_path).getroot()
    text_elements = [
        " ".join("".join(elem.itertext()).split())
        for elem in root.iter()
        if _local_name(elem.tag).lower() == "text"
    ]

    assert any("4 Mutable Gears · CoDel + AIMD + USL" in t for t in text_elements), (
        "Missing visible <text> with '4 Mutable Gears · CoDel + AIMD + USL'"
    )
    assert not any("prefers-reduced-motion" in t.lower() for t in text_elements), (
        "Visible <text> must not contain 'prefers-reduced-motion'"
    )

    style_text = _extract_style_text(root)
    assert re.search(
        r"@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)", style_text, flags=re.I
    ), "Missing @media (prefers-reduced-motion: reduce) in <style>"


# ---------------------------------------------------------------------------
# 5. Playwright Pixel-Luminance Smoke Test (Light vs Dark)
# ---------------------------------------------------------------------------


def _render_svg_screenshot_png(svg_path: Path, *, color_scheme: str) -> bytes:
    playwright_sync = pytest.importorskip("playwright.sync_api")
    root = ET.parse(svg_path).getroot()
    _, _, vb_w, vb_h = _parse_viewbox(root.attrib["viewBox"])
    svg_markup = svg_path.read_text(encoding="utf-8")
    bg_hex = "#ffffff" if color_scheme == "light" else "#0d1117"
    html = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<style>"
        f"html,body{{margin:0;padding:0;background:{bg_hex};overflow:hidden;}}"
        "svg{display:block;}"
        "</style></head>"
        f"<body>{svg_markup}</body></html>"
    )
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch()
            try:
                page = browser.new_page(
                    viewport={"width": int(vb_w), "height": int(vb_h)},
                    color_scheme=color_scheme,
                    device_scale_factor=1,
                )
                page.set_content(html, wait_until="load")
                page.wait_for_timeout(300)
                return page.screenshot(full_page=True)
            finally:
                browser.close()
    except Exception as exc:
        pytest.skip(f"Playwright Chromium unavailable: {exc}")


def test_living_organism_playwright_luminance_light_vs_dark() -> None:
    pil_image = pytest.importorskip("PIL.Image")
    svg_path = ASSETS_DIR / "fractalpus-v3-living-organism.svg"

    light_png = _render_svg_screenshot_png(svg_path, color_scheme="light")
    dark_png = _render_svg_screenshot_png(svg_path, color_scheme="dark")

    def _mean_canvas_luminance(png_bytes: bytes) -> float:
        img = pil_image.open(io.BytesIO(png_bytes)).convert("RGB")
        # Quiet bottom-left canvas border inside rx=18 frame, clear of footer text
        samples = [img.getpixel((x, y)) for x in range(36, 96, 10) for y in range(498, 512, 4)]
        return sum(_relative_luminance(px) for px in samples) / len(samples)

    light_lum = _mean_canvas_luminance(light_png)
    dark_lum = _mean_canvas_luminance(dark_png)

    assert light_lum > 0.80, f"Expected light-mode canvas luminance > 0.80, got {light_lum:.4f}"
    assert dark_lum < 0.15, f"Expected dark-mode canvas luminance < 0.15, got {dark_lum:.4f}"
