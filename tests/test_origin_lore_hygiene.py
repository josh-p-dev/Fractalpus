"""Hygiene and integrity tests for origin lore assets and documentation."""

from __future__ import annotations

import re
import struct
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
LORE_DIR = REPO_ROOT / "assets" / "lore"
LORE_ASSETS = (
    LORE_DIR / "por-que-no-los-dos-may22.jpg",
    LORE_DIR / "fractalpus-octopus-fractalis-agenticus-aug28.jpg",
)
ORIGIN_DOC = REPO_ROOT / "docs" / "ORIGIN_AND_PHILOSOPHY.md"
README_FILE = REPO_ROOT / "README.md"
HYGIENE_SCRIPT = REPO_ROOT / "scripts" / "check_public_hygiene.py"

MAX_ASSET_BYTES = 1_000_000
LOCAL_PATH_PATTERNS = (b"C:\\Users\\", b"/Users/", b"/home/")
STANDALONE_MARKERS = frozenset({0x01, 0xD0, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8, 0xD9})
MARKDOWN_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
HTML_ATTR_LINK_RE = re.compile(r"""(?:src|href)\s*=\s*["']([^"']+)["']""", re.IGNORECASE)


def scan_jpeg_markers_before_sos(data: bytes) -> list[tuple[int, bytes]]:
    """Parse JPEG markers before SOS (0xFFDA) and return (marker, payload) pairs."""
    if len(data) < 4 or data[:2] != b"\xFF\xD8":
        raise ValueError("Missing JPEG SOI marker (0xFFD8)")

    segments: list[tuple[int, bytes]] = []
    pos = 2
    n = len(data)

    while pos < n:
        if data[pos] != 0xFF:
            raise ValueError(f"Expected marker prefix 0xFF at offset {pos}, got 0x{data[pos]:02X}")

        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            raise ValueError("Truncated JPEG marker after 0xFF prefix")

        marker = data[pos]
        pos += 1

        if marker == 0x00:
            raise ValueError(f"Unexpected stuffed byte 0xFF00 at offset {pos - 2}")

        if marker == 0xDA:  # Start of Scan (SOS)
            segments.append((marker, b""))
            break

        if marker in STANDALONE_MARKERS:
            segments.append((marker, b""))
            if marker == 0xD9:
                break
            continue

        if pos + 2 > n:
            raise ValueError(f"Truncated length field for marker 0xFF{marker:02X} at offset {pos}")

        length = struct.unpack(">H", data[pos : pos + 2])[0]
        if length < 2:
            raise ValueError(f"Invalid segment length {length} for marker 0xFF{marker:02X}")

        payload_end = pos + length
        if payload_end > n:
            raise ValueError(
                f"Truncated segment for marker 0xFF{marker:02X}: "
                f"declared length {length} exceeds remaining bytes {n - pos}"
            )

        segments.append((marker, data[pos + 2 : payload_end]))
        pos = payload_end

    return segments


def find_forbidden_metadata_markers(data: bytes) -> list[str]:
    """Return human-readable names of any APP0-APP15 or COM markers before SOS."""
    found: list[str] = []
    for marker, _payload in scan_jpeg_markers_before_sos(data):
        if 0xE0 <= marker <= 0xEF:
            found.append(f"APP{marker - 0xE0} (0xFF{marker:02X})")
        elif marker == 0xFE:
            found.append("COM (0xFFFE)")
    return found


def find_local_path_leaks(data: bytes) -> list[bytes]:
    """Return any machine-local path byte sequences found in raw bytes."""
    return [pattern for pattern in LOCAL_PATH_PATTERNS if pattern in data]


def _make_minimal_jpeg(extra_segments: bytes = b"") -> bytes:
    """Build a minimal valid JPEG container with optional injected segments."""
    sos_and_eoi = b"\xFF\xDA\x00\x02\x00\xFF\xD9"
    return b"\xFF\xD8" + extra_segments + sos_and_eoi


def _extract_relative_targets(markdown_text: str) -> list[str]:
    """Extract non-URL, non-anchor markdown and HTML relative link/image targets."""
    targets: list[str] = []
    raw_targets = MARKDOWN_LINK_RE.findall(markdown_text) + HTML_ATTR_LINK_RE.findall(markdown_text)
    for raw_target in raw_targets:
        target = raw_target.strip().split()[0].split("#", 1)[0]
        if not target or target.startswith(("http://", "https://", "mailto:")):
            continue
        targets.append(target)
    return targets


@pytest.mark.parametrize("asset_path", LORE_ASSETS, ids=lambda p: p.name)
def test_lore_asset_presence_and_bounds(asset_path: Path) -> None:
    assert asset_path.is_file(), f"Missing lore asset: {asset_path}"
    data = asset_path.read_bytes()
    assert len(data) > 0, f"Lore asset is empty: {asset_path}"
    assert len(data) <= MAX_ASSET_BYTES, (
        f"Lore asset {asset_path.name} exceeds {MAX_ASSET_BYTES} bytes: {len(data)}"
    )
    assert data.startswith(b"\xFF\xD8"), f"Lore asset missing JPEG SOI: {asset_path.name}"
    assert data.endswith(b"\xFF\xD9"), f"Lore asset missing JPEG EOI: {asset_path.name}"


@pytest.mark.parametrize("asset_path", LORE_ASSETS, ids=lambda p: p.name)
def test_lore_asset_exif_and_path_clean(asset_path: Path) -> None:
    assert asset_path.is_file(), f"Missing lore asset: {asset_path}"
    data = asset_path.read_bytes()
    forbidden = find_forbidden_metadata_markers(data)
    assert forbidden == [], f"Forbidden metadata markers in {asset_path.name}: {forbidden}"
    leaks = find_local_path_leaks(data)
    assert leaks == [], f"Local path leaks in {asset_path.name}: {leaks}"


def test_negative_mutation_app1_exif_rejected() -> None:
    payload = b"Exif\x00\x00II*\x00"
    app1_segment = b"\xFF\xE1" + struct.pack(">H", len(payload) + 2) + payload
    mutated = _make_minimal_jpeg(app1_segment)
    forbidden = find_forbidden_metadata_markers(mutated)
    assert forbidden == ["APP1 (0xFFE1)"]


def test_negative_mutation_com_segment_rejected() -> None:
    payload = b"created-locally"
    com_segment = b"\xFF\xFE" + struct.pack(">H", len(payload) + 2) + payload
    mutated = _make_minimal_jpeg(com_segment)
    forbidden = find_forbidden_metadata_markers(mutated)
    assert forbidden == ["COM (0xFFFE)"]


def test_negative_mutation_local_path_bytes_rejected() -> None:
    sample_path = b"C:\\" + b"Users\\" + b"example\\secret.txt"
    mutated = _make_minimal_jpeg() + sample_path
    leaks = find_local_path_leaks(mutated)
    assert leaks == [b"C:\\Users\\"]


def test_negative_mutation_truncated_segment_raises() -> None:
    truncated = b"\xFF\xD8\xFF\xE1\x00\x10short"
    with pytest.raises(ValueError, match="Truncated segment"):
        scan_jpeg_markers_before_sos(truncated)


def test_origin_doc_links_to_both_lore_assets() -> None:
    assert ORIGIN_DOC.is_file(), f"Missing origin doc: {ORIGIN_DOC}"
    raw = ORIGIN_DOC.read_bytes()
    assert find_local_path_leaks(raw) == [], "Local path leak in docs/ORIGIN_AND_PHILOSOPHY.md"

    text = raw.decode("utf-8")
    resolved_targets: set[Path] = set()
    for target in _extract_relative_targets(text):
        resolved = (ORIGIN_DOC.parent / target).resolve()
        if resolved.is_file():
            resolved_targets.add(resolved)

    for asset_path in LORE_ASSETS:
        expected = asset_path.resolve()
        assert expected in resolved_targets, (
            f"{ORIGIN_DOC.name} does not reference {asset_path.name} via a valid relative link"
        )
        assert expected.parent == LORE_DIR.resolve()


def test_readme_links_origin_doc_and_valid_assets() -> None:
    assert README_FILE.is_file(), f"Missing README: {README_FILE}"
    raw = README_FILE.read_bytes()
    assert find_local_path_leaks(raw) == [], "Local path leak in README.md"

    text = raw.decode("utf-8")
    targets = _extract_relative_targets(text)
    origin_resolved = ORIGIN_DOC.resolve()
    linked_origin = False

    for target in targets:
        resolved = (README_FILE.parent / target).resolve()
        if resolved == origin_resolved:
            linked_origin = True
            assert resolved.is_file(), f"Broken origin doc link in README.md: {target}"
        elif "assets/lore" in target.replace("\\", "/"):
            assert resolved.is_file(), f"Broken lore asset link in README.md: {target}"

    assert linked_origin, "README.md does not link to docs/ORIGIN_AND_PHILOSOPHY.md"


def test_public_hygiene_script_passes() -> None:
    assert HYGIENE_SCRIPT.is_file(), f"Missing hygiene script: {HYGIENE_SCRIPT}"
    result = subprocess.run(
        [sys.executable, "-B", str(HYGIENE_SCRIPT)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"check_public_hygiene.py exited {result.returncode}\n"
        f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )
