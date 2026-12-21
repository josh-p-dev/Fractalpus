"""Regression guards for README.md markdown fence integrity and SVG asset rendering."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
README_PATH = REPO_ROOT / "README.md"

_OPEN_FENCE_RE = re.compile(r"^ {0,3}(`{3,})[^`]*$")
_ASSET_IMG_RE = re.compile(r'<img\s+[^>]*src="(assets/[^"]+)"')
_ASSET_LINK_RE = re.compile(r"\]\((assets/[^)#?\s]+)\)")
_FILE_URI_RE = re.compile(r"file:///", re.IGNORECASE)


def _scan_fences(lines: list[str]) -> tuple[bool, list[tuple[int, str, bool]]]:
    """Scan lines using CommonMark backtick fence rules.

    Returns ``(in_fence_at_eof, [(line_no, line, in_fence), ...])``.
    """
    in_fence = False
    fence_len = 0
    annotated: list[tuple[int, str, bool]] = []

    for idx, line in enumerate(lines, start=1):
        if not in_fence:
            m = _OPEN_FENCE_RE.match(line)
            if m:
                in_fence = True
                fence_len = len(m.group(1))
                annotated.append((idx, line, True))
                continue
        else:
            close_re = re.compile(rf"^ {{0,3}}`{{{fence_len},}}\s*$")
            if close_re.match(line):
                in_fence = False
                fence_len = 0
                annotated.append((idx, line, True))
                continue

        annotated.append((idx, line, in_fence))

    return in_fence, annotated


def test_readme_code_fences_balanced_and_svgs_not_swallowed() -> None:
    lines = README_PATH.read_text(encoding="utf-8").splitlines()
    in_fence_at_eof, annotated = _scan_fences(lines)
    assert not in_fence_at_eof, "README.md has an unclosed backtick code fence at EOF"

    swallowed_imgs: list[tuple[int, str]] = []
    rendered_imgs: list[str] = []
    for line_no, line, inside_fence in annotated:
        for match in _ASSET_IMG_RE.finditer(line):
            src = match.group(1)
            if inside_fence:
                swallowed_imgs.append((line_no, src))
            else:
                rendered_imgs.append(src)

    assert not swallowed_imgs, f"SVG/image tags swallowed inside code fence: {swallowed_imgs}"
    animated_svgs = [p for p in rendered_imgs if p.endswith("-animated.svg")]
    assert len(animated_svgs) >= 9, f"Expected >= 9 animated SVGs outside fences, got {len(animated_svgs)}: {animated_svgs}"
    assert "assets/logo.svg" in rendered_imgs, "assets/logo.svg must be rendered outside code fences"


def test_readme_asset_references_exist_and_svgs_valid_xml() -> None:
    text = README_PATH.read_text(encoding="utf-8")
    referenced = set(_ASSET_IMG_RE.findall(text)) | set(_ASSET_LINK_RE.findall(text))
    assert referenced, "Expected README.md to reference assets/*"

    for rel_path in sorted(referenced):
        target = REPO_ROOT / rel_path
        assert target.is_file(), f"Missing asset referenced in README.md: {rel_path}"

    svg_files = sorted((REPO_ROOT / "assets").glob("*.svg"))
    assert svg_files, "Expected SVG files under assets/"
    for svg_path in svg_files:
        tree = ET.parse(svg_path)
        root_tag = tree.getroot().tag
        assert root_tag.endswith("svg"), f"Invalid SVG root tag in {svg_path.name}: {root_tag}"


def test_core_markdown_docs_have_balanced_fences() -> None:
    candidates: list[Path] = []
    for name in ("README.md", "CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md"):
        p = REPO_ROOT / name
        if p.is_file():
            candidates.append(p)
    docs_dir = REPO_ROOT / "docs"
    if docs_dir.is_dir():
        candidates.extend(sorted(docs_dir.glob("*.md")))

    unbalanced: list[str] = []
    for md_path in candidates:
        lines = md_path.read_text(encoding="utf-8").splitlines()
        in_fence_at_eof, _ = _scan_fences(lines)
        if in_fence_at_eof:
            unbalanced.append(str(md_path.relative_to(REPO_ROOT)))

    assert not unbalanced, f"Unclosed backtick code fences at EOF in: {unbalanced}"


def test_no_non_portable_file_uri_links_in_docs_or_readme() -> None:
    """Reject non-portable file:/// URI links across README.md and docs/**/*.md."""
    candidates: list[Path] = []
    if README_PATH.is_file():
        candidates.append(README_PATH)
    docs_dir = REPO_ROOT / "docs"
    if docs_dir.is_dir():
        candidates.extend(sorted(docs_dir.rglob("*.md")))

    hits: list[tuple[str, int, str]] = []
    for md_path in candidates:
        rel_path = md_path.relative_to(REPO_ROOT).as_posix()
        for line_no, line in enumerate(md_path.read_text(encoding="utf-8").splitlines(), start=1):
            if _FILE_URI_RE.search(line):
                snippet = line.strip()[:120]
                hits.append((rel_path, line_no, snippet))

    assert not hits, (
        "Found non-portable file:/// URI link(s) in README/docs:\n"
        + "\n".join(f"  - ({rel_path}, line {line_no}): {snippet}" for rel_path, line_no, snippet in hits)
    )
