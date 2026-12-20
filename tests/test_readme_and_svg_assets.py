"""Tests for flagship README animated SVG assets, hygiene, and relative links."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import unquote

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
ASSETS_DIR = REPO_ROOT / "assets"
README_PATH = REPO_ROOT / "README.md"

MAX_ANIMATED_SVG_BYTES = 80 * 1024  # 81920 bytes

EXPECTED_ANIMATED_SVGS: tuple[str, ...] = (
    "fractal-topology-animated.svg",
    "shift-relay-animated.svg",
    "fractalpus-cul-animated.svg",
    "cross-harness-triad-animated.svg",
    "model-gearing-engine-animated.svg",
    "rsi-flywheel-animated.svg",
    "control-plane-architecture-animated.svg",
    "fractalwire-4gen-animated.svg",
    "grand-experiment-honesty-ladder-animated.svg",
)

STALE_STRINGS: tuple[str, ...] = (
    "wave 7",
    "v1.6.0",
    "1.9.0",
    "v1.9.0",
)

IGNORED_LINK_PREFIXES: tuple[str, ...] = (
    "http://",
    "https://",
    "mailto:",
    "data:",
    "#",
)

_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(\s*([^)]+?)\s*\)")
_HTML_IMG_SRC_RE = re.compile(r"<img\b[^>]*?\bsrc\s*=\s*([\"'])(.*?)\1", flags=re.I | re.S)
_HTML_A_HREF_RE = re.compile(r"<a\b[^>]*?\bhref\s*=\s*([\"'])(.*?)\1", flags=re.I | re.S)


def _local_name(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _line_of_offset(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _all_animated_svg_paths() -> list[Path]:
    """Return sorted union of the 9 expected animated SVGs and all assets/*-animated.svg files."""
    by_name: dict[str, Path] = {name: ASSETS_DIR / name for name in EXPECTED_ANIMATED_SVGS}
    if ASSETS_DIR.is_dir():
        for path in ASSETS_DIR.glob("*-animated.svg"):
            if path.is_file():
                by_name[path.name] = path
    return [by_name[name] for name in sorted(by_name)]


def _parse_viewbox(viewbox: str) -> tuple[float, float, float, float]:
    parts = [p for p in re.split(r"[\s,]+", viewbox.strip()) if p]
    if len(parts) != 4:
        raise ValueError(f"expected 4 numeric tokens, got {len(parts)} in viewBox={viewbox!r}")
    x, y, width, height = (float(p) for p in parts)
    if width <= 0 or height <= 0:
        raise ValueError(
            f"width and height must be positive, got width={width}, height={height} in viewBox={viewbox!r}"
        )
    return x, y, width, height


def _clean_link_target(raw_target: str, *, is_markdown: bool) -> str:
    target = raw_target.strip()
    if is_markdown:
        # Strip optional markdown link title (e.g., path/to/file.md "Title")
        if target.startswith("<") and ">" in target:
            target = target[1 : target.index(">")].strip()
        else:
            target = target.split(None, 1)[0]
    return target.strip()


def _extract_readme_links(text: str) -> list[tuple[int, str]]:
    """Return (line_number, raw_target) pairs for markdown and HTML links/images in README."""
    found: list[tuple[int, str]] = []
    for m in _MD_LINK_RE.finditer(text):
        target = _clean_link_target(m.group(1), is_markdown=True)
        if target:
            found.append((_line_of_offset(text, m.start()), target))
    for pattern in (_HTML_IMG_SRC_RE, _HTML_A_HREF_RE):
        for m in pattern.finditer(text):
            target = _clean_link_target(m.group(2), is_markdown=False)
            if target:
                found.append((_line_of_offset(text, m.start()), target))
    return found


def _is_ignored_link(target: str) -> bool:
    lower = target.lower()
    return any(lower.startswith(prefix) for prefix in IGNORED_LINK_PREFIXES)


def _strip_fragment_and_query(target: str) -> str:
    path_part = target.split("#", 1)[0].split("?", 1)[0]
    return unquote(path_part).replace("\\", "/")


def _is_asset_svg_or_doc_md(rel_path: str) -> bool:
    normalized = rel_path.lstrip("./")
    return (normalized.startswith("assets/") and normalized.lower().endswith(".svg")) or (
        normalized.startswith("docs/") and normalized.lower().endswith(".md")
    )


def _animated_svg_params() -> list[pytest.param]:
    return [pytest.param(path, id=path.name) for path in _all_animated_svg_paths()]


# ---------------------------------------------------------------------------
# Animated SVG Asset Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("filename", EXPECTED_ANIMATED_SVGS)
def test_expected_animated_svg_exists(filename: str) -> None:
    svg_path = ASSETS_DIR / filename
    assert svg_path.is_file(), f"Missing expected animated SVG: {svg_path}"


@pytest.mark.parametrize("svg_path", _animated_svg_params())
def test_animated_svg_parses_as_valid_xml_with_positive_viewbox(svg_path: Path) -> None:
    assert svg_path.is_file(), f"Missing animated SVG: {svg_path}"
    try:
        root = ET.parse(svg_path).getroot()
    except ET.ParseError as exc:
        pytest.fail(f"{svg_path}: XML parse error: {exc}")

    assert _local_name(root.tag).lower() == "svg", (
        f"{svg_path}: expected <svg> root element, got {root.tag!r}"
    )

    viewbox = (root.attrib.get("viewBox") or "").strip()
    assert viewbox, f"{svg_path}: missing or empty viewBox attribute"
    try:
        _parse_viewbox(viewbox)
    except ValueError as exc:
        pytest.fail(f"{svg_path}: invalid viewBox: {exc}")


@pytest.mark.parametrize("svg_path", _animated_svg_params())
def test_animated_svg_has_non_empty_title_and_desc(svg_path: Path) -> None:
    assert svg_path.is_file(), f"Missing animated SVG: {svg_path}"
    try:
        root = ET.parse(svg_path).getroot()
    except ET.ParseError as exc:
        pytest.fail(f"{svg_path}: XML parse error: {exc}")

    titles = [
        "".join(elem.itertext()).strip()
        for elem in root.iter()
        if _local_name(elem.tag).lower() == "title"
    ]
    descs = [
        "".join(elem.itertext()).strip()
        for elem in root.iter()
        if _local_name(elem.tag).lower() == "desc"
    ]

    assert any(titles), f"{svg_path}: missing non-empty <title> element (found {len(titles)})"
    assert any(descs), f"{svg_path}: missing non-empty <desc> element (found {len(descs)})"


@pytest.mark.parametrize("svg_path", _animated_svg_params())
def test_animated_svg_supports_light_and_dark_color_schemes(svg_path: Path) -> None:
    assert svg_path.is_file(), f"Missing animated SVG: {svg_path}"
    raw_text = svg_path.read_text(encoding="utf-8")

    missing: list[str] = []
    if not re.search(r"prefers-color-scheme\s*:\s*light", raw_text, flags=re.I):
        missing.append("prefers-color-scheme: light")
    if not re.search(r"prefers-color-scheme\s*:\s*dark", raw_text, flags=re.I):
        missing.append("prefers-color-scheme: dark")

    assert not missing, f"{svg_path}: missing color-scheme media query value(s): {', '.join(missing)}"


@pytest.mark.parametrize("svg_path", _animated_svg_params())
def test_animated_svg_under_size_limit(svg_path: Path) -> None:
    assert svg_path.is_file(), f"Missing animated SVG: {svg_path}"
    size = svg_path.stat().st_size
    assert size < MAX_ANIMATED_SVG_BYTES, (
        f"{svg_path}: file size {size} bytes >= {MAX_ANIMATED_SVG_BYTES} bytes (80 KB limit)"
    )


@pytest.mark.parametrize("svg_path", _animated_svg_params())
def test_animated_svg_has_no_script_tags(svg_path: Path) -> None:
    assert svg_path.is_file(), f"Missing animated SVG: {svg_path}"
    raw_text = svg_path.read_text(encoding="utf-8")

    raw_match = re.search(r"<script\b|<script", raw_text, flags=re.I)
    if raw_match:
        line_no = _line_of_offset(raw_text, raw_match.start())
        pytest.fail(
            f"{svg_path}:{line_no}: forbidden raw <script> occurrence {raw_match.group(0)!r}"
        )

    try:
        root = ET.parse(svg_path).getroot()
    except ET.ParseError as exc:
        pytest.fail(f"{svg_path}: XML parse error: {exc}")

    script_elems = [elem.tag for elem in root.iter() if _local_name(elem.tag).lower() == "script"]
    assert not script_elems, f"{svg_path}: forbidden <script> XML element(s): {script_elems}"


@pytest.mark.parametrize("svg_path", _animated_svg_params())
def test_animated_svg_has_no_stale_wave_or_version_strings(svg_path: Path) -> None:
    assert svg_path.is_file(), f"Missing animated SVG: {svg_path}"
    raw_text = svg_path.read_text(encoding="utf-8")
    violations: list[str] = []

    for line_no, line in enumerate(raw_text.splitlines(), start=1):
        lower_line = line.lower()
        for stale in STALE_STRINGS:
            if stale in lower_line:
                violations.append(f"{svg_path}:{line_no}: contains stale {stale!r} in {line.strip()!r}")

    assert not violations, "Stale string(s) found:\n" + "\n".join(violations)


# ---------------------------------------------------------------------------
# README Relative Link & Showcase Coverage Tests
# ---------------------------------------------------------------------------


def test_readme_relative_asset_and_doc_links_resolve() -> None:
    assert README_PATH.is_file(), f"Missing README: {README_PATH}"
    text = README_PATH.read_text(encoding="utf-8")
    broken: list[str] = []

    for line_no, raw_target in _extract_readme_links(text):
        if _is_ignored_link(raw_target):
            continue
        rel_path = _strip_fragment_and_query(raw_target)
        if not rel_path or not _is_asset_svg_or_doc_md(rel_path):
            continue
        resolved = (REPO_ROOT / rel_path).resolve()
        if not resolved.is_file():
            broken.append(
                f"{README_PATH}:{line_no}: broken link {raw_target!r} -> {REPO_ROOT / rel_path}"
            )

    assert not broken, "Broken README relative link(s):\n" + "\n".join(broken)


def test_readme_references_all_expected_animated_svgs() -> None:
    assert README_PATH.is_file(), f"Missing README: {README_PATH}"
    text = README_PATH.read_text(encoding="utf-8")

    referenced_files = {
        Path(_strip_fragment_and_query(target)).name
        for _, target in _extract_readme_links(text)
        if not _is_ignored_link(target)
        and _strip_fragment_and_query(target).lower().endswith(".svg")
    }

    missing = [name for name in EXPECTED_ANIMATED_SVGS if name not in referenced_files]
    assert not missing, (
        f"{README_PATH}: missing link/embed reference(s) to animated SVG(s): "
        + ", ".join(f"assets/{name}" for name in missing)
    )
