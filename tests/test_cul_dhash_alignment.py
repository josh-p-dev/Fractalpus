"""Alignment tests for dHash metadata in should_short_circuit_frames."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from fractalpus.cul.jev_vision_pyramid import (
    compute_dhash_64,
    dhash_hamming_distance,
    encode_png_rgb,
    should_short_circuit_frames,
)


def _make_gradient_png(
    width: int = 36,
    height: int = 32,
    *,
    noise: int = 0,
    invert: bool = False,
) -> bytes:
    rgb = bytearray(width * height * 3)
    for y in range(height):
        for x in range(width):
            base = int((x / max(1, width - 1)) * 220)
            if invert:
                base = 220 - base
            val = max(0, min(255, base + (noise if (x + y) % 2 == 0 else -noise)))
            off = (y * width + x) * 3
            rgb[off] = val
            rgb[off + 1] = val
            rgb[off + 2] = val
    return encode_png_rgb(width, height, bytes(rgb))


def _is_hex16_lower(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 16
        and value == value.lower()
        and all(ch in "0123456789abcdef" for ch in value)
    )


@pytest.mark.parametrize("force_stdlib", [False, True])
@pytest.mark.parametrize("as_path", [False, True])
def test_exact_png_match_populates_matching_dhash(
    tmp_path: Path,
    force_stdlib: bool,
    as_path: bool,
) -> None:
    png_bytes = _make_gradient_png(36, 32, noise=0)
    expected_sha = hashlib.sha256(png_bytes).hexdigest()
    expected_dhash = compute_dhash_64(png_bytes, force_stdlib=force_stdlib)
    assert _is_hex16_lower(expected_dhash)

    if as_path:
        prev_path = tmp_path / "prev.png"
        curr_path = tmp_path / "curr.png"
        prev_path.write_bytes(png_bytes)
        curr_path.write_bytes(png_bytes)
        prev_input: bytes | Path = prev_path
        curr_input: bytes | Path = curr_path
    else:
        prev_input = png_bytes
        curr_input = bytes(png_bytes)

    skip, reason, meta = should_short_circuit_frames(
        prev_input,
        curr_input,
        force_stdlib=force_stdlib,
    )

    assert skip is True
    assert reason == "exact_sha256_match"
    assert meta["prev_sha256"] == expected_sha
    assert meta["curr_sha256"] == expected_sha
    assert meta["dhash_hamming"] == 0
    assert _is_hex16_lower(meta["prev_dhash"])
    assert _is_hex16_lower(meta["curr_dhash"])
    assert meta["prev_dhash"] == expected_dhash
    assert meta["curr_dhash"] == expected_dhash


@pytest.mark.parametrize("force_stdlib", [False, True])
def test_metadata_matches_direct_dhash_compare(force_stdlib: bool) -> None:
    frame_a = _make_gradient_png(36, 32, noise=0)
    frame_near = _make_gradient_png(36, 32, noise=3)
    frame_b = _make_gradient_png(36, 32, invert=True)

    pairs = [
        (frame_a, frame_a),
        (frame_a, frame_near),
        (frame_a, frame_b),
    ]
    for prev_png, curr_png in pairs:
        expected_prev = compute_dhash_64(prev_png, force_stdlib=force_stdlib)
        expected_curr = compute_dhash_64(curr_png, force_stdlib=force_stdlib)
        expected_hamming = dhash_hamming_distance(expected_prev, expected_curr)

        _, _, meta = should_short_circuit_frames(
            prev_png,
            curr_png,
            dhash_max_hamming=4,
            force_stdlib=force_stdlib,
        )

        assert meta["prev_dhash"] == expected_prev
        assert meta["curr_dhash"] == expected_curr
        assert meta["dhash_hamming"] == expected_hamming


@pytest.mark.parametrize("force_stdlib", [False, True])
def test_identical_non_png_blob_short_circuits_with_null_dhash(force_stdlib: bool) -> None:
    blob = b"not-a-valid-png-frame-payload-0123456789"
    expected_sha = hashlib.sha256(blob).hexdigest()

    skip, reason, meta = should_short_circuit_frames(
        blob,
        bytes(blob),
        force_stdlib=force_stdlib,
    )

    assert skip is True
    assert reason == "exact_sha256_match"
    assert meta["prev_sha256"] == expected_sha
    assert meta["curr_sha256"] == expected_sha
    assert meta["prev_dhash"] is None
    assert meta["curr_dhash"] is None
    assert meta["dhash_hamming"] == 0


@pytest.mark.parametrize("force_stdlib", [False, True])
def test_near_match_png_short_circuits_with_bounded_hamming(force_stdlib: bool) -> None:
    frame_a = _make_gradient_png(36, 32, noise=0)
    frame_near = _make_gradient_png(36, 32, noise=3)
    threshold = 4

    skip, reason, meta = should_short_circuit_frames(
        frame_a,
        frame_near,
        dhash_max_hamming=threshold,
        force_stdlib=force_stdlib,
    )

    assert skip is True
    assert reason == "dhash_near_match"
    assert meta["prev_sha256"] != meta["curr_sha256"]
    assert _is_hex16_lower(meta["prev_dhash"])
    assert _is_hex16_lower(meta["curr_dhash"])
    assert meta["dhash_hamming"] <= threshold


@pytest.mark.parametrize("force_stdlib", [False, True])
def test_distinct_png_does_not_short_circuit(force_stdlib: bool) -> None:
    frame_a = _make_gradient_png(36, 32, noise=0)
    frame_b = _make_gradient_png(36, 32, invert=True)
    threshold = 4

    skip, reason, meta = should_short_circuit_frames(
        frame_a,
        frame_b,
        dhash_max_hamming=threshold,
        force_stdlib=force_stdlib,
    )

    assert skip is False
    assert reason == "frame_changed"
    assert meta["prev_sha256"] != meta["curr_sha256"]
    assert _is_hex16_lower(meta["prev_dhash"])
    assert _is_hex16_lower(meta["curr_dhash"])
    assert meta["dhash_hamming"] > threshold
