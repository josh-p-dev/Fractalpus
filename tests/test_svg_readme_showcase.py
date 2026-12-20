"""Tests for Issue #264 (Epic #262): SVG showcase assets, hygiene, and README/doc links."""

from __future__ import annotations

import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

SVG_NS = "{http://www.w3.org/2000/svg}"
XLINK_HREF_ATTR = "{http://www.w3.org/1999/xlink}href"

ALL_SVGS = (
    "assets/logo.svg",
    "assets/fractal-topology-animated.svg",
    "assets/shift-relay-animated.svg",
    "assets/model-gearing-engine-animated.svg",
    "assets/cross-harness-triad-animated.svg",
    "assets/fractalpus-cul-animated.svg",
    "assets/rsi-flywheel-animated.svg",
)

NEW_SVGS = (
    "assets/model-gearing-engine-animated.svg",
    "assets/cross-harness-triad-animated.svg",
    "assets/fractalpus-cul-animated.svg",
    "assets/rsi-flywheel-animated.svg",
)

ANIMATED_SVGS = tuple(p for p in ALL_SVGS if p.endswith("-animated.svg"))

ALLOWED_URL_PREFIXES = (
    "http://www.w3.org/",
    "https://www.w3.org/",
)

STALE_PROSE_PATTERNS = (
    r"\b11-Command\b",
    r"\b11 CLI commands\b",
    r"\b11 Top-Level\b",
    r"\b16-Command\b",
    r"\b16 CLI commands\b",
    r"\b16 Top-Level\b",
    r"\b10 scripts\b",
    r"scripts/,\s*10 files",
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
    chunks: list[str] = []
    for elem in root.iter():
        if _local_name(elem.tag).lower() == "style" and elem.text:
            chunks.append(elem.text)
    return "\n".join(chunks)


def _parse_css_rules(style_text: str) -> dict[str, str]:
    """Extract simple selector -> declaration body mappings (ignoring @keyframes blocks)."""
    # Strip comments
    cleaned = re.sub(r"/\*.*?\*/", "", style_text, flags=re.S)
    rules: dict[str, str] = {}

    def _walk(text: str) -> None:
        i = 0
        n = len(text)
        while i < n:
            brace = text.find("{", i)
            if brace == -1:
                break
            header = text[i:brace].strip()
            # Find matching closing brace
            depth = 1
            j = brace + 1
            while j < n and depth > 0:
                if text[j] == "{":
                    depth += 1
                elif text[j] == "}":
                    depth -= 1
                j += 1
            body = text[brace + 1 : j - 1]
            if header.startswith("@media"):
                _walk(body)
            elif header.startswith("@keyframes"):
                pass
            elif header:
                for sel in header.split(","):
                    s = sel.strip()
                    if s:
                        rules[s] = rules.get(s, "") + "\n" + body
            i = j

    _walk(cleaned)
    return rules


def _parse_keyframes(style_text: str) -> dict[str, tuple[float, float]]:
    """Extract @keyframes name -> (from_dashoffset, to_dashoffset) when both are specified."""
    cleaned = re.sub(r"/\*.*?\*/", "", style_text, flags=re.S)
    result: dict[str, tuple[float, float]] = {}
    for m in re.finditer(r"@keyframes\s+([A-Za-z0-9_-]+)\s*\{", cleaned):
        name = m.group(1)
        start = m.end()
        depth = 1
        j = start
        while j < len(cleaned) and depth > 0:
            if cleaned[j] == "{":
                depth += 1
            elif cleaned[j] == "}":
                depth -= 1
            j += 1
        body = cleaned[start : j - 1]
        from_val: float | None = None
        to_val: float | None = None
        for km in re.finditer(r"(from|0%|to|100%)\s*\{([^}]*)\}", body, flags=re.I):
            stop = km.group(1).lower()
            decls = km.group(2)
            dm = re.search(r"stroke-dashoffset\s*:\s*(-?\d+(?:\.\d+)?)", decls, flags=re.I)
            if dm:
                val = float(dm.group(1))
                if stop in ("from", "0%"):
                    from_val = val
                elif stop in ("to", "100%"):
                    to_val = val
        if from_val is not None and to_val is not None:
            result[name] = (from_val, to_val)
    return result


def validate_svg_xml_and_bounds(svg_path: Path) -> ET.Element:
    """Validate XML parse, SVG root namespace, viewBox, and file size (< 1_000_000 bytes)."""
    size = svg_path.stat().st_size
    if size >= 1_000_000:
        raise ValueError(f"{svg_path.name}: size {size} >= 1_000_000 bytes")
    tree = ET.parse(svg_path)
    root = tree.getroot()
    if root.tag != f"{SVG_NS}svg":
        raise ValueError(f"{svg_path.name}: unexpected root tag {root.tag!r}")
    viewbox = root.attrib.get("viewBox")
    if not viewbox:
        raise ValueError(f"{svg_path.name}: missing viewBox attribute")
    _parse_viewbox(viewbox)
    return root


def validate_svg_sanitizer(svg_path: Path) -> list[str]:
    """Return list of GitHub sanitizer violations found in an SVG file."""
    errors: list[str] = []
    raw_text = svg_path.read_text(encoding="utf-8")

    # Quick raw-text checks for banned tags/schemes/imports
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

    # External URLs outside w3.org namespaces
    for url_match in re.finditer(r"https?://[^\s\"'<>)]+", raw_text, flags=re.I):
        url = url_match.group(0)
        if not any(url.startswith(prefix) for prefix in ALLOWED_URL_PREFIXES):
            errors.append(f"banned external URL: {url}")

    # Attribute-level checks
    try:
        root = ET.parse(svg_path).getroot()
        for elem in root.iter():
            tag_local = _local_name(elem.tag).lower()
            if tag_local in ("script", "foreignobject"):
                errors.append(f"banned element <{tag_local}>")
            for attr_name in elem.attrib:
                local_attr = _local_name(attr_name).lower()
                if local_attr.startswith("on"):
                    errors.append(f"banned event handler attribute {attr_name!r}")
    except ET.ParseError as exc:
        errors.append(f"XML parse error: {exc}")

    return errors


def validate_new_svg_features(svg_path: Path) -> list[str]:
    """Validate color-scheme, reduced-motion, animations, and opaque full-bleed background rect."""
    errors: list[str] = []
    root = ET.parse(svg_path).getroot()
    style_text = _extract_style_text(root)

    if not re.search(r"@media\s*\(\s*prefers-color-scheme\s*:", style_text, flags=re.I):
        errors.append("missing @media (prefers-color-scheme: ...)")
    if not re.search(r"@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)", style_text, flags=re.I):
        errors.append("missing @media (prefers-reduced-motion: reduce)")

    has_keyframes = bool(re.search(r"@keyframes\s+[A-Za-z0-9_-]+", style_text))
    has_animate_motion = any(_local_name(e.tag) == "animateMotion" for e in root.iter())
    if not (has_keyframes or has_animate_motion):
        errors.append("missing animations (@keyframes or <animateMotion>)")

    _, _, vb_w, vb_h = _parse_viewbox(root.attrib["viewBox"])
    vb_area = vb_w * vb_h
    found_bg_rect = False
    for elem in root.iter():
        if _local_name(elem.tag) != "rect":
            continue
        rw = _parse_rect_dimension(elem.attrib.get("width"), vb_w)
        rh = _parse_rect_dimension(elem.attrib.get("height"), vb_h)
        if rw is None or rh is None:
            continue
        if rw * rh < 0.95 * vb_area:
            continue
        fill = (elem.attrib.get("fill") or "").strip().lower()
        opacity_str = elem.attrib.get("opacity")
        fill_opacity_str = elem.attrib.get("fill-opacity")
        opacity = float(opacity_str) if opacity_str is not None else 1.0
        fill_opacity = float(fill_opacity_str) if fill_opacity_str is not None else 1.0
        if fill not in ("none", "transparent") and opacity > 0.95 and fill_opacity > 0.95:
            found_bg_rect = True
            break
    if not found_bg_rect:
        errors.append("missing opaque full-bleed background <rect> (>= 95% of viewBox)")

    return errors


def validate_dashoffset_periods(svg_path: Path) -> list[str]:
    """Check M263-1: for animated stroke classes in <style>, abs(from - to) % sum(dasharray) == 0."""
    errors: list[str] = []
    root = ET.parse(svg_path).getroot()
    style_text = _extract_style_text(root)
    if not style_text:
        return errors

    keyframes = _parse_keyframes(style_text)
    if not keyframes:
        return errors

    rules = _parse_css_rules(style_text)
    for selector, decls in rules.items():
        da_match = re.search(r"stroke-dasharray\s*:\s*([^;]+)", decls, flags=re.I)
        if not da_match:
            continue
        nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", da_match.group(1))]
        if not nums:
            continue
        period = sum(nums)
        if period <= 0:
            continue

        anim_names: list[str] = []
        for am in re.finditer(r"animation(?:-name)?\s*:\s*([^;]+)", decls, flags=re.I):
            for token in re.findall(r"[A-Za-z_][A-Za-z0-9_-]*", am.group(1)):
                if token in keyframes:
                    anim_names.append(token)

        for anim_name in anim_names:
            start, end = keyframes[anim_name]
            delta = abs(start - end)
            remainder = delta % period
            if remainder > 1e-6 and abs(remainder - period) > 1e-6:
                errors.append(
                    f"{selector} ({anim_name}): |{start} - {end}| = {delta} "
                    f"is not divisible by dasharray sum {period} (remainder {remainder})"
                )

    return errors


def validate_id_integrity(svg_path: Path) -> list[str]:
    """Check M263-2: zero duplicate IDs and all internal #id references resolve."""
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


def find_broken_svg_links(markdown_path: Path, base_dir: Path) -> list[str]:
    """Return list of local .svg links referenced in markdown that do not exist on disk."""
    text = markdown_path.read_text(encoding="utf-8")
    broken: list[str] = []
    # Match src="...svg" and markdown image/link (...svg)
    candidates: set[str] = set()
    for m in re.finditer(r'src\s*=\s*["\']([^"\']+\.svg)(?:[?#][^"\']*)?["\']', text, flags=re.I):
        candidates.add(m.group(1))
    for m in re.finditer(r'\]\(\s*([^)\s]+\.svg)(?:[?#][^)\s]*)?\s*\)', text, flags=re.I):
        candidates.add(m.group(1))

    for link in sorted(candidates):
        if re.match(r"^https?://", link, flags=re.I):
            continue
        target = (base_dir / link).resolve()
        if not target.is_file():
            broken.append(link)
    return broken


# ---------------------------------------------------------------------------
# Repository Asset & Documentation Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel_path", ALL_SVGS)
def test_svg_exists_and_valid_xml(rel_path: str) -> None:
    svg_path = REPO_ROOT / rel_path
    assert svg_path.is_file(), f"Missing SVG: {rel_path}"
    validate_svg_xml_and_bounds(svg_path)


@pytest.mark.parametrize("rel_path", ALL_SVGS)
def test_svg_github_sanitizer_clean(rel_path: str) -> None:
    svg_path = REPO_ROOT / rel_path
    assert svg_path.is_file(), f"Missing SVG: {rel_path}"
    errors = validate_svg_sanitizer(svg_path)
    assert not errors, f"{rel_path}: {errors}"


@pytest.mark.parametrize("rel_path", NEW_SVGS)
def test_new_svg_features(rel_path: str) -> None:
    svg_path = REPO_ROOT / rel_path
    assert svg_path.is_file(), f"Missing new SVG: {rel_path}"
    errors = validate_new_svg_features(svg_path)
    assert not errors, f"{rel_path}: {errors}"


@pytest.mark.parametrize("rel_path", ANIMATED_SVGS)
def test_animated_svg_dashoffset_periods(rel_path: str) -> None:
    svg_path = REPO_ROOT / rel_path
    assert svg_path.is_file(), f"Missing animated SVG: {rel_path}"
    errors = validate_dashoffset_periods(svg_path)
    assert not errors, f"{rel_path}: {errors}"


@pytest.mark.parametrize("rel_path", ALL_SVGS)
def test_svg_id_integrity(rel_path: str) -> None:
    svg_path = REPO_ROOT / rel_path
    assert svg_path.is_file(), f"Missing SVG: {rel_path}"
    errors = validate_id_integrity(svg_path)
    assert not errors, f"{rel_path}: {errors}"


@pytest.mark.parametrize(
    ("doc_rel", "link_base_rel"),
    [
        ("README.md", "."),
        ("docs/ARCHITECTURE.md", "docs"),
    ],
)
def test_markdown_svg_links_resolve_and_embed_new_svgs(doc_rel: str, link_base_rel: str) -> None:
    doc_path = REPO_ROOT / doc_rel
    assert doc_path.is_file(), f"Missing doc: {doc_rel}"
    broken = find_broken_svg_links(doc_path, REPO_ROOT / link_base_rel)
    assert not broken, f"{doc_rel} has broken SVG links: {broken}"

    text = doc_path.read_text(encoding="utf-8")
    for svg_rel in NEW_SVGS:
        filename = Path(svg_rel).name
        assert filename in text, f"{doc_rel} does not embed {svg_rel}"


@pytest.mark.parametrize("doc_rel", ("README.md", "llms.txt"))
def test_stale_prose_absent(doc_rel: str) -> None:
    doc_path = REPO_ROOT / doc_rel
    assert doc_path.is_file(), f"Missing doc: {doc_rel}"
    text = doc_path.read_text(encoding="utf-8")
    hits = [pat for pat in STALE_PROSE_PATTERNS if re.search(pat, text, flags=re.I)]
    assert not hits, f"{doc_rel} contains stale prose matching: {hits}"


def test_check_public_hygiene_passes() -> None:
    script = REPO_ROOT / "scripts" / "check_public_hygiene.py"
    assert script.is_file(), "Missing scripts/check_public_hygiene.py"
    proc = subprocess.run(
        [sys.executable, str(script)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Hygiene check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


# ---------------------------------------------------------------------------
# Negative-Control Mutant Tests
# ---------------------------------------------------------------------------


def test_mutant_invalid_xml(tmp_path: Path) -> None:
    bad = tmp_path / "bad.svg"
    bad.write_text('<svg xmlns="http://www.w3.org/2000/svg"><g></svg>', encoding="utf-8")
    with pytest.raises(ET.ParseError):
        validate_svg_xml_and_bounds(bad)


def test_mutant_script_tag(tmp_path: Path) -> None:
    bad = tmp_path / "script.svg"
    bad.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
        "<script>alert(1)</script></svg>",
        encoding="utf-8",
    )
    errors = validate_svg_sanitizer(bad)
    assert any("script" in e.lower() for e in errors), f"Expected script error, got: {errors}"


def test_mutant_external_url(tmp_path: Path) -> None:
    bad = tmp_path / "ext.svg"
    bad.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
        '<image href="https://example.com/tracker.png"/></svg>',
        encoding="utf-8",
    )
    errors = validate_svg_sanitizer(bad)
    assert any("https://example.com/" in e for e in errors), f"Expected external URL error, got: {errors}"


def test_mutant_broken_markdown_svg_link(tmp_path: Path) -> None:
    doc = tmp_path / "README.md"
    doc.write_text("![broken](assets/missing-showcase-animated.svg)\n", encoding="utf-8")
    broken = find_broken_svg_links(doc, tmp_path)
    assert broken == ["assets/missing-showcase-animated.svg"]


def test_mutant_bad_dashoffset_period(tmp_path: Path) -> None:
    bad = tmp_path / "dash.svg"
    bad.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
        "<style>"
        ".flow { stroke-dasharray: 10 6; animation: dashmove 2s linear infinite; }"
        "@keyframes dashmove { from { stroke-dashoffset: 0; } to { stroke-dashoffset: 26; } }"
        "</style>"
        '<path class="flow" d="M0 0 L100 100"/>'
        "</svg>",
        encoding="utf-8",
    )
    errors = validate_dashoffset_periods(bad)
    assert errors, "Expected dashoffset period error for 26 % 16 != 0"


def test_mutant_dangling_and_duplicate_id(tmp_path: Path) -> None:
    bad = tmp_path / "ids.svg"
    bad.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
        '<defs><linearGradient id="g1"/></defs>'
        '<rect id="g1" width="10" height="10" fill="url(#missing)"/>'
        "</svg>",
        encoding="utf-8",
    )
    errors = validate_id_integrity(bad)
    assert any("duplicate id='g1'" in e for e in errors), f"Expected duplicate id error, got: {errors}"
    assert any("dangling url(#missing)" in e for e in errors), f"Expected dangling url error, got: {errors}"
