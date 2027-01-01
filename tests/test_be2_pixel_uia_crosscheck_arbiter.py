"""Tests for BE-2 (#8158) pixel-hash + read-only AX-tree cross-check arbiter."""

from __future__ import annotations

import ast
import hashlib
import json
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands.live_perception_roundtrip_proof import (
    run_perception_roundtrip_proof,
)
from fractalpus.ghost_hands.perception import AxElement, encode_png
from fractalpus.ghost_hands.pixel_uia_crosscheck_arbiter import (
    crosscheck_pixel_uia,
    write_crosscheck_receipt,
)
from fractalpus.ghost_hands.seat_runtime import CanonLawViolationError, CapturedFrame


def _make_png(width: int = 8, height: int = 8, fill: tuple[int, int, int] = (20, 40, 60)) -> bytes:
    """Build a solid RGB PNG of the given dimensions."""
    raw = bytes([fill[0], fill[1], fill[2]]) * (width * height)
    return encode_png(width, height, raw, channels=3)


def _make_frame(png_bytes: bytes, width: int = 8, height: int = 8) -> CapturedFrame:
    """Wrap PNG bytes in a valid ``CapturedFrame``."""
    return CapturedFrame(
        png_bytes=png_bytes,
        width=width,
        height=height,
        seat_id="seat_test",
        surface_kind="desktop",
        timestamp_ns=time.time_ns(),
        frame_sha256=hashlib.sha256(png_bytes).hexdigest(),
        origin_px=(0, 0),
        dpi_scale=1.0,
    )


def _fake_transport(_payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "model": HOSTED_JEV_MODEL_ID,
        "execution_kind": "hosted_api",
        "call_id": "call-be2-test",
        "cost_usd": 0.0001,
        "box": [0.1, 0.1, 0.5, 0.5],
    }


def test_matching_bounds_and_identical_pixels_pass() -> None:
    png = _make_png(10, 10, (100, 120, 140))
    elems = [AxElement(element_id="btn_1", role="button", name="ok", bbox=(1, 1, 5, 5))]
    report = crosscheck_pixel_uia(png, elems, previous_frame_png=png)

    assert report.ok is True
    assert report.dispatch_allowed is True
    assert report.verification_level == "unit_verified"
    assert report.total_elements == 1
    assert report.desynced_count == 0
    assert report.out_of_bounds_count == 0
    assert report.stale_count == 0
    assert report.elements[0].changed_ratio == 0.0
    assert report.elements[0].region_pixel_sha256 == report.elements[0].previous_pixel_sha256


def test_mutated_pixels_detect_stale_or_desynced_control() -> None:
    before_png = _make_png(10, 10, (10, 20, 30))
    after_png = _make_png(10, 10, (200, 20, 30))
    elems = [AxElement(element_id="ctrl_1", role="button", name="submit", bbox=(2, 2, 6, 6))]

    report = crosscheck_pixel_uia(after_png, elems, previous_frame_png=before_png)

    assert report.ok is False
    assert report.dispatch_allowed is False
    assert report.desynced_count == 1
    assert report.stale_count == 1
    assert report.elements[0].stale_or_desynced is True
    assert report.elements[0].changed_ratio == 1.0
    assert "pixel_divergence_from_previous" in report.elements[0].reasons


def test_expected_region_hash_mismatch_fails_closed() -> None:
    png = _make_png(8, 8, (50, 50, 50))
    elems = [AxElement(element_id="field_a", role="textbox", name="input", bbox=(0, 0, 4, 4))]

    report = crosscheck_pixel_uia(
        png,
        elems,
        expected_region_hashes={"field_a": "0" * 64},
    )

    assert report.ok is False
    assert report.dispatch_allowed is False
    assert report.desynced_count == 1
    assert "expected_region_hash_mismatch" in report.elements[0].reasons


def test_out_of_bounds_and_degenerate_bounds_detected() -> None:
    png = _make_png(8, 8, (15, 25, 35))
    elems = [
        AxElement(element_id="oob", role="button", name="offscreen", bbox=(-1, 0, 10, 8)),
        AxElement(element_id="deg", role="label", name="empty", bbox=(4, 4, 4, 6)),
    ]

    report = crosscheck_pixel_uia(png, elems)

    assert report.ok is False
    assert report.dispatch_allowed is False
    assert report.out_of_bounds_count == 1
    assert report.elements[0].out_of_bounds is True
    assert "out_of_bounds" in report.elements[0].reasons
    assert report.elements[1].degenerate_bounds is True
    assert "degenerate_bounds" in report.elements[1].reasons


def test_canon_law_1_fail_closed_on_write_or_mutate() -> None:
    png = _make_png(6, 6)
    elems = [AxElement(element_id="x", role="button", name="x", bbox=(0, 0, 2, 2))]

    with pytest.raises(CanonLawViolationError):
        crosscheck_pixel_uia(png, elems, allow_write=True)

    with pytest.raises(CanonLawViolationError):
        crosscheck_pixel_uia(png, elems, mutate=True)


def test_honesty_ladder_blocks_unproven_live_verified() -> None:
    png = _make_png(6, 6)
    with pytest.raises(ValueError, match="Honesty Ladder"):
        crosscheck_pixel_uia(png, (), verification_level="live_verified", live_verified=False)


def test_atomic_receipt_write_matches_report_sha256(tmp_path: Path) -> None:
    png = _make_png(8, 8, (77, 88, 99))
    elems = [AxElement(element_id="ok_btn", role="button", name="ok", bbox=(1, 1, 4, 4))]
    receipt_file = tmp_path / "crosscheck" / "receipt.json"

    report = crosscheck_pixel_uia(png, elems, receipt_path=receipt_file)
    assert receipt_file.is_file()
    loaded = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert loaded["report_sha256"] == report.report_sha256
    assert loaded["verification_level"] == "unit_verified"
    assert loaded["dispatch_allowed"] is True

    second_file = tmp_path / "crosscheck" / "receipt2.json"
    written = write_crosscheck_receipt(report, second_file)
    assert written == second_file
    assert json.loads(second_file.read_text(encoding="utf-8"))["report_sha256"] == (
        report.report_sha256
    )


def test_roundtrip_proof_populates_and_serializes_crosscheck(tmp_path: Path) -> None:
    png = _make_png(8, 8, (30, 60, 90))
    frame = _make_frame(png, 8, 8)
    ax_tree = {
        "role": "window",
        "name": "root",
        "bbox": [0, 0, 8, 8],
        "children": [
            {"id": "child_1", "role": "button", "name": "go", "bbox": [1, 1, 5, 5]},
        ],
    }
    receipt_file = tmp_path / "proof_crosscheck.json"

    report = run_perception_roundtrip_proof(
        frame,
        ax_tree=ax_tree,
        transport=_fake_transport,
        api_key="test-key",
        crosscheck_receipt_path=receipt_file,
    )

    assert report.ok is True
    assert report.pixel_uia_crosscheck is not None
    assert report.pixel_uia_crosscheck.ok is True
    assert report.pixel_uia_crosscheck.total_elements == 2
    serialized = report.to_dict()
    assert serialized["pixel_uia_crosscheck"]["report_sha256"] == (
        report.pixel_uia_crosscheck.report_sha256
    )
    assert receipt_file.is_file()


def test_arbiter_uses_only_stdlib_and_repo_imports() -> None:
    source_path = (
        Path(__file__).resolve().parent.parent
        / "fractalpus"
        / "ghost_hands"
        / "pixel_uia_crosscheck_arbiter.py"
    )
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    allowed_roots = {
        "__future__",
        "collections",
        "dataclasses",
        "fractalpus",
        "hashlib",
        "json",
        "pathlib",
        "typing",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in allowed_roots
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            assert node.module.split(".")[0] in allowed_roots
