"""Behavioral tests for Ghost Hands visual effect verifier (issue #4486).

All image fixtures are generated synthetically in ``tmp_path`` using pure
Python stdlib (``struct``, ``zlib``) — no committed screenshots and no external
imaging dependencies.
"""

from __future__ import annotations

import json
import os
import struct
import types
import zlib
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cli import build_parser
from fractalpus.cli import main as cli_main
from fractalpus.ghost_hands.visual_effect_verifier import (
    DEFAULT_CAPTURE_PROVENANCE,
    VisualEffectReceipt,
    VisualEffectVerifier,
    append_visual_effect_receipt,
    compute_frame_delta,
    verify_visual_effect,
)


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _apply_png_filter(
    raw_rows: list[bytes],
    *,
    bpp: int,
    filter_type: int,
) -> bytes:
    """Encode scanlines using PNG filter type 0..4."""
    out = bytearray()
    stride = len(raw_rows[0])
    prev = bytes(stride)
    for row in raw_rows:
        out.append(filter_type)
        if filter_type == 0:  # None
            out.extend(row)
        elif filter_type == 1:  # Sub
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                out.append((row[i] - left) & 0xFF)
        elif filter_type == 2:  # Up
            for i in range(stride):
                out.append((row[i] - prev[i]) & 0xFF)
        elif filter_type == 3:  # Average
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev[i]
                out.append((row[i] - ((left + up) >> 1)) & 0xFF)
        elif filter_type == 4:  # Paeth
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev[i]
                up_left = prev[i - bpp] if i >= bpp else 0
                out.append((row[i] - _paeth_predictor(left, up, up_left)) & 0xFF)
        else:
            raise ValueError(f"Unsupported filter_type={filter_type}")
        prev = row
    return bytes(out)


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def make_synthetic_png(
    width: int,
    height: int,
    *,
    color_type: int = 2,
    filter_type: int = 0,
    bg: tuple[int, ...] = (16, 24, 32),
    rects: list[tuple[int, int, int, int, tuple[int, ...]]] | None = None,
) -> bytes:
    """Generate a valid 8-bit RGB (2) or RGBA (6) PNG using stdlib only."""
    if color_type == 2:
        bpp = 3
        bg_px = bg[:3] if len(bg) >= 3 else (bg[0], bg[0], bg[0])
    elif color_type == 6:
        bpp = 4
        bg_px = bg[:4] if len(bg) == 4 else (*bg[:3], 255)
    else:
        raise ValueError(f"Unsupported color_type={color_type}")

    grid = [bytearray(bytes(bg_px) * width) for _ in range(height)]
    for rx, ry, rw, rh, color in rects or []:
        px = color[:bpp] if len(color) >= bpp else (*color[:3], 255)[:bpp]
        px_bytes = bytes(px)
        for y in range(max(0, ry), min(height, ry + rh)):
            for x in range(max(0, rx), min(width, rx + rw)):
                off = x * bpp
                grid[y][off : off + bpp] = px_bytes

    raw_rows = [bytes(r) for r in grid]
    filtered = _apply_png_filter(raw_rows, bpp=bpp, filter_type=filter_type)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    idat = zlib.compress(filtered, level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _fake_decision(**overrides: Any) -> types.SimpleNamespace:
    defaults: dict[str, Any] = {
        "status": "ok",
        "answer": {"answers": {"effect_verified": 0.92}},
        "call_id": "jev-call-4486-test",
        "answered_model": "jev-1.16.0",
        "requested_model": "jev-1.16.0",
        "latency_ms": 42.5,
        "attempts": 1,
        "cache_hit": False,
        "error_code": None,
        "fallback_reason": None,
        "http_status": 200,
        "error": None,
    }
    defaults.update(overrides)
    return types.SimpleNamespace(**defaults)


# ---------------------------------------------------------------------------
# 1. Identical / blocked no-op frames
# ---------------------------------------------------------------------------


def test_identical_frames_short_circuit_and_retry_bounds(tmp_path: Path) -> None:
    img = make_synthetic_png(32, 32, color_type=2, filter_type=0, bg=(10, 20, 30))
    before = tmp_path / "before.png"
    after = tmp_path / "after.png"
    before.write_bytes(img)
    after.write_bytes(img)

    calls: list[Any] = []

    def fail_if_called(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        raise AssertionError("jev_caller must not be invoked for identical frames")

    r_retry = verify_visual_effect(
        before,
        after,
        expected_effect="button turns green",
        retry_count=0,
        max_retries=2,
        jev_caller=fail_if_called,
    )
    assert r_retry.hosted_api_called is False
    assert r_retry.before_hash == r_retry.after_hash
    assert r_retry.changed_ratio == 0.0
    assert r_retry.effect_verified is False
    assert r_retry.action == "retry_reground"
    assert r_retry.jev_receipt_id is None
    assert calls == []

    delta = compute_frame_delta(before, after)
    assert delta.before_hash == delta.after_hash
    assert delta.changed_ratio == 0.0
    assert delta.phash_hamming_distance == 0
    assert delta.is_zero_change is True

    r_escalate = verify_visual_effect(
        before,
        after,
        expected_effect="button turns green",
        retry_count=2,
        max_retries=2,
        jev_caller=fail_if_called,
    )
    assert r_escalate.hosted_api_called is False
    assert r_escalate.effect_verified is False
    assert r_escalate.action == "escalate"
    assert calls == []


# ---------------------------------------------------------------------------
# 2. Real changed synthetic PNG frames (filters 0..4, RGB/RGBA, ROI, fallback)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("filter_type", [0, 1, 2, 3, 4])
@pytest.mark.parametrize("color_type", [2, 6])
def test_png_filters_and_color_types_delta_and_phash(
    tmp_path: Path, filter_type: int, color_type: int
) -> None:
    before_bytes = make_synthetic_png(
        32,
        32,
        color_type=color_type,
        filter_type=filter_type,
        bg=(10, 20, 30, 255),
        rects=[(0, 0, 16, 32, (200, 210, 220, 255))],
    )
    after_bytes = make_synthetic_png(
        32,
        32,
        color_type=color_type,
        filter_type=filter_type,
        bg=(10, 20, 30, 255),
        rects=[(16, 0, 16, 32, (240, 50, 40, 255))],
    )
    before = tmp_path / f"b_c{color_type}_f{filter_type}.png"
    after = tmp_path / f"a_c{color_type}_f{filter_type}.png"
    before.write_bytes(before_bytes)
    after.write_bytes(after_bytes)

    delta = compute_frame_delta(before, after)
    assert delta.is_zero_change is False
    assert delta.changed_ratio == pytest.approx(1.0)
    assert delta.before_phash is not None
    assert delta.after_phash is not None
    assert delta.before_phash != delta.after_phash
    assert delta.phash_hamming_distance is not None
    assert delta.phash_hamming_distance > 0
    for key in (
        "roi_box",
        "roi_changed_ratio",
        "roi_before_hash",
        "roi_after_hash",
        "dimensions_before",
        "dimensions_after",
    ):
        assert key in delta.roi_delta
    assert delta.roi_delta["dimensions_before"] == [32, 32]
    assert delta.roi_delta["dimensions_after"] == [32, 32]


def test_roi_scoped_delta_inside_and_outside() -> None:
    before_bytes = make_synthetic_png(20, 20, color_type=2, filter_type=1, bg=(0, 0, 0))
    after_bytes = make_synthetic_png(
        20,
        20,
        color_type=2,
        filter_type=4,
        bg=(0, 0, 0),
        rects=[(12, 12, 4, 4, (255, 255, 255))],
    )

    outside = compute_frame_delta(before_bytes, after_bytes, roi=(0, 0, 8, 8))
    assert outside.is_zero_change is True
    assert outside.roi_delta["roi_box"] == [0, 0, 8, 8]
    assert outside.roi_delta["roi_changed_ratio"] == 0.0
    assert outside.roi_delta["roi_before_hash"] == outside.roi_delta["roi_after_hash"]
    assert outside.changed_ratio == pytest.approx(16 / 400)

    inside = compute_frame_delta(before_bytes, after_bytes, roi=(10, 10, 8, 8))
    assert inside.is_zero_change is False
    assert inside.roi_delta["roi_box"] == [10, 10, 8, 8]
    assert inside.roi_delta["roi_changed_ratio"] == pytest.approx(16 / 64)
    assert inside.roi_delta["roi_before_hash"] != inside.roi_delta["roi_after_hash"]


def test_mismatched_dimensions_and_non_png_fallback() -> None:
    small = make_synthetic_png(16, 16, bg=(10, 10, 10))
    large = make_synthetic_png(24, 16, bg=(10, 10, 10))
    mismatched = compute_frame_delta(small, large)
    assert mismatched.is_zero_change is False
    assert mismatched.changed_ratio == pytest.approx(1.0)
    assert mismatched.roi_delta["dimensions_before"] == [16, 16]
    assert mismatched.roi_delta["dimensions_after"] == [24, 16]

    raw_a = b"not-a-png-payload-alpha"
    raw_b = b"not-a-png-payload-bravo"
    fallback_diff = compute_frame_delta(raw_a, raw_b)
    assert fallback_diff.is_zero_change is False
    assert fallback_diff.changed_ratio == pytest.approx(1.0)
    assert fallback_diff.before_phash is None
    assert fallback_diff.after_phash is None
    assert fallback_diff.phash_hamming_distance is None


# ---------------------------------------------------------------------------
# 3. Receipt writer
# ---------------------------------------------------------------------------


def test_append_visual_effect_receipt_creates_dirs_and_writes_clean_jsonl(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "nested" / "dir" / "visual_effects.jsonl"
    receipt = VisualEffectReceipt(
        timestamp_utc="2026-12-30T03:00:00Z",
        before_hash="a" * 64,
        after_hash="b" * 64,
        before_phash="0011223344556677",
        after_phash="ffeeddccbbaa9988",
        changed_ratio=0.25,
        roi_delta={
            "roi_box": [0, 0, 10, 10],
            "roi_changed_ratio": 0.25,
            "roi_before_hash": "c" * 64,
            "roi_after_hash": "d" * 64,
            "dimensions_before": [20, 20],
            "dimensions_after": [20, 20],
        },
        expected_effect="modal opened",
        effect_verified=True,
        action="confirmed",
        reason="jev_vision_confirmed",
        jev_receipt_id="jev-123",
        hosted_api_called=True,
        model="jev-1.16.0",
        confidence=0.95,
        latency_ms=12.3,
        retry_count=0,
        max_retries=2,
        error=None,
    )

    out_path = append_visual_effect_receipt(receipt, ledger)
    assert out_path == ledger
    lines = ledger.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["effect_verified"] is True
    assert parsed["action"] == "confirmed"
    assert "data:image/" not in lines[0]


# ---------------------------------------------------------------------------
# 4. Hosted Jev Vision contract (stubbed jev_caller)
# ---------------------------------------------------------------------------


def _changed_png_pair() -> tuple[bytes, bytes]:
    before = make_synthetic_png(24, 24, color_type=2, filter_type=0, bg=(20, 20, 20))
    after = make_synthetic_png(
        24,
        24,
        color_type=2,
        filter_type=0,
        bg=(20, 20, 20),
        rects=[(4, 4, 12, 12, (20, 220, 80))],
    )
    return before, after


def test_jev_vision_confirmed_contract() -> None:
    before, after = _changed_png_pair()
    captured: dict[str, Any] = {}

    def stub_caller(state: Any, questions: Any, **kwargs: Any) -> Any:
        captured["state"] = state
        captured["questions"] = questions
        captured["kwargs"] = kwargs
        return _fake_decision(answer={"answers": {"effect_verified": 0.91}})

    verifier = VisualEffectVerifier(jev_caller=stub_caller, confidence_threshold=0.7)
    receipt = verifier.verify(before, after, expected_effect="green badge appeared")

    assert captured["kwargs"]["enable_images"] is True
    assert captured["kwargs"]["assets"] == {"before.png": before, "after.png": after}
    assert captured["kwargs"]["capture_provenance"] == DEFAULT_CAPTURE_PROVENANCE
    assert captured["kwargs"]["emit_receipt"] is True
    assert any(q.get("type") == "noul" for q in captured["questions"])

    assert receipt.effect_verified is True
    assert receipt.action == "confirmed"
    assert receipt.hosted_api_called is True
    assert receipt.jev_receipt_id == "jev-call-4486-test"


def test_jev_vision_rejected_retries_then_escalates() -> None:
    before, after = _changed_png_pair()

    def stub_caller(*args: Any, **kwargs: Any) -> Any:
        return _fake_decision(answer={"answers": {"effect_verified": 0.25}})

    r0 = verify_visual_effect(
        before,
        after,
        expected_effect="dialog closed",
        retry_count=0,
        max_retries=2,
        jev_caller=stub_caller,
    )
    assert r0.effect_verified is False
    assert r0.action == "retry_reground"
    assert r0.hosted_api_called is True

    r_max = verify_visual_effect(
        before,
        after,
        expected_effect="dialog closed",
        retry_count=2,
        max_retries=2,
        jev_caller=stub_caller,
    )
    assert r_max.effect_verified is False
    assert r_max.action == "escalate"


def test_jev_vision_fail_closed_missing_api_key_and_http_500_redaction() -> None:
    before, after = _changed_png_pair()

    def missing_key_caller(*args: Any, **kwargs: Any) -> Any:
        return _fake_decision(
            status="error",
            answer=None,
            attempts=0,
            error_code="missing_api_key",
            http_status=None,
            error="JEV_API_KEY is not set",
        )

    r_missing = verify_visual_effect(
        before,
        after,
        expected_effect="panel expanded",
        retry_count=0,
        max_retries=2,
        jev_caller=missing_key_caller,
    )
    assert r_missing.effect_verified is False
    assert r_missing.hosted_api_called is False
    assert r_missing.action == "escalate"

    secret = "sk-" + "secret-test-1234567890"

    def http_500_caller(*args: Any, **kwargs: Any) -> Any:
        return _fake_decision(
            status="error",
            answer=None,
            attempts=1,
            error_code="http_error",
            http_status=500,
            error=f"Upstream 500 with key {secret}",
        )

    r_500 = verify_visual_effect(
        before,
        after,
        expected_effect="panel expanded",
        retry_count=0,
        max_retries=2,
        jev_caller=http_500_caller,
    )
    assert r_500.effect_verified is False
    assert r_500.hosted_api_called is True
    assert r_500.action == "retry_reground"
    assert r_500.error is not None
    assert secret not in r_500.error


# ---------------------------------------------------------------------------
# 5. Live CLI entrypoint test
# ---------------------------------------------------------------------------


def test_cli_cul_verify_effect_registered_and_behaviors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = build_parser()
    assert parser is not None
    with pytest.raises(SystemExit) as exc_info:
        cli_main(["gh-verify-effect", "--help"])
    assert exc_info.value.code == 0
    capsys.readouterr()

    img = make_synthetic_png(16, 16, bg=(10, 20, 30))
    before = tmp_path / "before.png"
    after = tmp_path / "after.png"
    before.write_bytes(img)
    after.write_bytes(img)

    code = cli_main(
        [
            "gh-verify-effect",
            "--before",
            str(before),
            "--after",
            str(after),
            "--expect",
            "color changed",
            "--json",
        ]
    )
    out = capsys.readouterr().out
    assert code == 1
    payload = json.loads(out)
    assert payload["hosted_api_called"] is False
    assert payload["effect_verified"] is False

    missing_code = cli_main(
        [
            "gh-verify-effect",
            "--before",
            str(tmp_path / "does_not_exist.png"),
            "--after",
            str(after),
            "--expect",
            "color changed",
            "--json",
        ]
    )
    missing_out = capsys.readouterr().out
    assert missing_code == 1
    missing_payload = json.loads(missing_out)
    assert missing_payload["ok"] is False

    for bad_roi in ("1,2,0,4", "bad"):
        roi_code = cli_main(
            [
                "gh-verify-effect",
                "--before",
                str(before),
                "--after",
                str(after),
                "--expect",
                "color changed",
                "--roi",
                bad_roi,
                "--json",
            ]
        )
        roi_out = capsys.readouterr().out
        assert roi_code == 1
        roi_payload = json.loads(roi_out)
        assert roi_payload["ok"] is False


# ---------------------------------------------------------------------------
# 6. Live hosted jev-1.16.0 Vision test (gated on API key)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not (os.environ.get("JEV_API_KEY") or os.environ.get("SYSTEMONE_API_KEY")),
    reason="No Jev API key configured",
)
def test_live_hosted_jev_vision_effect_verifier(tmp_path: Path) -> None:
    before, after = _changed_png_pair()
    before_path = tmp_path / "live_before.png"
    after_path = tmp_path / "live_after.png"
    before_path.write_bytes(before)
    after_path.write_bytes(after)

    receipt = verify_visual_effect(
        before_path,
        after_path,
        expected_effect="a bright green square appeared near the center",
        jev_receipt_ledger_path=str(tmp_path / "jev_receipts.jsonl"),
        receipt_ledger_path=str(tmp_path / "visual_effects.jsonl"),
    )
    assert receipt.hosted_api_called is True
    assert receipt.jev_receipt_id
    assert receipt.latency_ms >= 0.0
    assert receipt.before_hash != receipt.after_hash
