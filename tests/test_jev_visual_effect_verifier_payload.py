"""Behavioral tests for JevVisualEffectVerifier live jev-1.16.0 Vision payload."""

from __future__ import annotations

import base64
import io
import json
import os
import struct
import zlib
from pathlib import Path
from typing import Any

import pytest

from fractalpus import cli, commands
from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.ghost_hands import jev_verifier as jev_verifier_mod
from fractalpus.ghost_hands.jev_verifier import (
    MAX_LIVE_IMAGE_DIMENSION,
    MIN_LIVE_IMAGE_DIMENSION,
    JevVisualEffectVerifier,
    _extract_live_image_assets,
    extract_live_image_assets,
    normalize_live_image_bytes,
    validate_live_image_payload,
)
from fractalpus.smartscripts.jev_s1_adapter import JevS1Decision


def _make_png_bytes(width: int, height: int, rgb: tuple[int, int, int] = (24, 160, 88)) -> bytes:
    """Create a valid uncompressed RGB PNG image using stdlib only."""
    r, g, b = rgb
    raw_row = b"\x00" + bytes([r, g, b]) * width
    raw = raw_row * height

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(raw)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _make_jpeg_bytes(width: int, height: int, rgb: tuple[int, int, int] = (32, 96, 180)) -> bytes:
    """Create a valid baseline RGB JPEG image via Pillow."""
    PIL_Image = pytest.importorskip("PIL.Image")
    buf = io.BytesIO()
    PIL_Image.new("RGB", (width, height), rgb).save(buf, format="JPEG", progressive=False)
    return buf.getvalue()


def _png_dimensions(raw: bytes) -> tuple[int, int]:
    assert raw.startswith(b"\x89PNG\r\n\x1a\n")
    w, h = struct.unpack(">II", raw[16:24])
    return int(w), int(h)


def _assert_no_key_substring_collision(keys: list[str]) -> None:
    for i, k1 in enumerate(keys):
        for j, k2 in enumerate(keys):
            if i != j:
                assert k1 not in k2, f"Asset key collision: {k1!r} is a substring of {k2!r}"


def test_single_image_extract_and_validate() -> None:
    png = _make_png_bytes(320, 320)
    wire_state, assets = extract_live_image_assets(png)
    assert assets is not None
    assert len(assets) == 1

    keys = list(assets.keys())
    _assert_no_key_substring_collision(keys)
    asset_id = keys[0]
    assert wire_state["image"] == asset_id
    assert not asset_id.startswith("$")

    asset = assets[asset_id]
    assert asset["type"] == "image"
    assert asset["format"] in {"png", "jpeg"}
    b64 = asset["data_base64"]
    assert b64.isascii()
    assert not b64.startswith("data:")
    assert not any(ch.isspace() for ch in b64)
    decoded = base64.b64decode(b64, validate=True)
    assert decoded.startswith(b"\x89PNG\r\n\x1a\n")

    validation = validate_live_image_payload(wire_state, assets, enable_images=True)
    assert validation["valid"] is True
    assert validation["asset_count"] == 1
    assert validation["enable_images"] is True
    assert validation["errors"] == []


def test_multi_image_extract_alias_and_collision_free_keys() -> None:
    assert _extract_live_image_assets is extract_live_image_assets

    before = _make_png_bytes(320, 320, (40, 40, 48))
    after = _make_png_bytes(320, 320, (24, 180, 96))
    state = {"before_image": before, "after_image": after, "note": "click submit"}

    wire_state, assets = extract_live_image_assets(state)
    assert assets is not None
    assert len(assets) == 2

    keys = list(assets.keys())
    _assert_no_key_substring_collision(keys)
    assert wire_state["before_image"] in assets
    assert wire_state["after_image"] in assets
    assert wire_state["before_image"] != wire_state["after_image"]
    assert not wire_state["before_image"].startswith("$")
    assert not wire_state["after_image"].startswith("$")
    assert wire_state["note"] == "click submit"

    validation = validate_live_image_payload(wire_state, assets, enable_images=True)
    assert validation["valid"] is True
    assert validation["asset_count"] == 2
    assert validation["errors"] == []


def test_validate_live_image_payload_rejects_invalid_cases() -> None:
    png = _make_png_bytes(320, 320)
    wire_state, assets = extract_live_image_assets({"image": png})
    assert assets is not None

    # enable_images=False must fail when assets are present.
    res_disabled = validate_live_image_payload(wire_state, assets, enable_images=False)
    assert res_disabled["valid"] is False
    assert res_disabled["errors"]

    # Substring-colliding keys must fail.
    b64 = base64.b64encode(png).decode("ascii")
    colliding_assets = {
        "img": {"type": "image", "format": "png", "data_base64": b64},
        "img_1": {"type": "image", "format": "png", "data_base64": b64},
    }
    res_collide = validate_live_image_payload(
        {"before_image": "img", "after_image": "img_1"},
        colliding_assets,
        enable_images=True,
    )
    assert res_collide["valid"] is False
    assert res_collide["errors"]

    # Legacy $-prefixed reference mismatch must fail.
    asset_id = next(iter(assets.keys()))
    res_dollar = validate_live_image_payload(
        {"image": f"${asset_id}"},
        assets,
        enable_images=True,
    )
    assert res_dollar["valid"] is False
    assert res_dollar["errors"]


def test_normalize_live_image_bytes_png_jpeg_and_uri() -> None:
    png = _make_png_bytes(320, 300)
    out_png, fmt_png, (w, h) = normalize_live_image_bytes(png)
    assert fmt_png == "png"
    assert (w, h) == (320, 300)
    assert out_png.startswith(b"\x89PNG\r\n\x1a\n")

    # data: URI string input is decoded and normalized.
    data_uri = f"data:image/png;base64,{base64.b64encode(png).decode('ascii')}"
    out_uri, fmt_uri, (uw, uh) = normalize_live_image_bytes(data_uri)
    assert fmt_uri == "png"
    assert (uw, uh) == (320, 300)
    assert out_uri.startswith(b"\x89PNG\r\n\x1a\n")

    # JPEG encoding preserved.
    jpeg = _make_jpeg_bytes(320, 300)
    out_jpeg, fmt_jpeg, (jw, jh) = normalize_live_image_bytes(jpeg)
    assert fmt_jpeg == "jpeg"
    assert (jw, jh) == (320, 300)
    assert out_jpeg.startswith(b"\xff\xd8\xff")


def test_normalize_live_image_bytes_pads_small_and_downscales_oversized() -> None:
    pytest.importorskip("PIL.Image")

    small = _make_png_bytes(64, 64)
    out_small, fmt_small, (sw, sh) = normalize_live_image_bytes(small)
    assert fmt_small == "png"
    assert sw >= MIN_LIVE_IMAGE_DIMENSION
    assert sh >= MIN_LIVE_IMAGE_DIMENSION
    assert _png_dimensions(out_small) == (sw, sh)

    large = _make_png_bytes(2000, 1000)
    out_large, fmt_large, (lw, lh) = normalize_live_image_bytes(large)
    assert fmt_large == "png"
    assert max(lw, lh) <= MAX_LIVE_IMAGE_DIMENSION
    assert lw > lh  # Aspect ratio preserved (2:1).
    assert _png_dimensions(out_large) == (lw, lh)


def test_normalize_live_image_bytes_rejects_corrupt_and_empty() -> None:
    with pytest.raises(ValueError):
        normalize_live_image_bytes(b"")
    with pytest.raises(ValueError):
        normalize_live_image_bytes(b"not-an-image")
    with pytest.raises(ValueError):
        normalize_live_image_bytes("data:image/png;base64,not-valid-base64!!!")


def test_verifier_default_model_and_fail_closed_without_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in ("JEV_API_KEY", "SYSTEMONE_API_KEY", "TYPESAFE_API_KEY"):
        monkeypatch.delenv(key, raising=False)

    verifier = JevVisualEffectVerifier()
    assert verifier.model == MODEL_SLUG_JEV_1_16_0

    png = _make_png_bytes(320, 320)
    receipt = verifier.verify_effect({"image": png}, "Confirmation badge appeared.")
    assert receipt.status == "error"
    assert receipt.state == "abstained"
    assert receipt.verified is False
    assert receipt.hosted_jev_available is False


def test_verifier_live_call_pack_forwards_enable_images_and_assets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JEV_API_KEY", "test-placeholder-value")
    captured: dict[str, Any] = {}

    def _fake_ask_s1_pack(*args: Any, **kwargs: Any) -> JevS1Decision:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return JevS1Decision(
            status="ok",
            answer={
                "answers": {
                    "effect_occurred": {"noul": 0.92},
                    "effect_choice": {"choice": "effect_confirmed"},
                    "effect_choice_rev": {"choice": "effect_confirmed"},
                    "effect_score": {"score": 0.9, "score_mad_confidence": 0.45},
                }
            },
            answered_model=MODEL_SLUG_JEV_1_16_0,
            call_id="call_test_001",
            input_tokens=100,
            output_tokens=20,
            estimated_cost_usd=0.0001,
            latency_ms=12.5,
        )

    monkeypatch.setattr(jev_verifier_mod, "ask_s1_pack", _fake_ask_s1_pack)

    verifier = JevVisualEffectVerifier()
    before = _make_png_bytes(320, 320, (20, 20, 24))
    after = _make_png_bytes(320, 320, (24, 180, 96))
    receipt = verifier.verify_effect(
        {"before_image": before, "after_image": after},
        "Green confirmation badge appeared.",
    )
    assert receipt.status == "ok"
    assert receipt.hosted_jev_available is True
    assert captured["kwargs"].get("enable_images") is True
    assets = captured["kwargs"].get("assets")
    assert isinstance(assets, dict)
    assert len(assets) == 2
    _assert_no_key_substring_collision(list(assets.keys()))


def test_cli_gh_jev_vision_probe_synthetic_validate_only(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc_cmd = commands.discover_commands()["gh-jev-vision-probe"].dispatch(
        ["--validate-only", "--synthetic", "--json"]
    )
    out_cmd = capsys.readouterr().out
    assert rc_cmd == 0
    payload_cmd = json.loads(out_cmd)
    assert payload_cmd["verification_level"] == "unit_verified"
    assert payload_cmd["hosted_api_called"] is False
    assert payload_cmd["validation"]["valid"] is True
    assert "data_base64" not in out_cmd

    rc_cli = cli.main(["gh-jev-vision-probe", "--validate-only", "--synthetic", "--json"])
    out_cli = capsys.readouterr().out
    assert rc_cli == 0
    payload_cli = json.loads(out_cli)
    assert payload_cli["verification_level"] == "unit_verified"
    assert payload_cli["hosted_api_called"] is False
    assert payload_cli["validation"]["valid"] is True
    assert "data_base64" not in out_cli


def test_cli_gh_jev_vision_probe_before_after_and_missing_path(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    p1 = tmp_path / "before.png"
    p2 = tmp_path / "after.png"
    p1.write_bytes(_make_png_bytes(320, 320, (30, 30, 36)))
    p2.write_bytes(_make_png_bytes(320, 320, (24, 180, 96)))

    rc = cli.main(
        [
            "gh-jev-vision-probe",
            "--before",
            str(p1),
            "--after",
            str(p2),
            "--validate-only",
            "--json",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out)
    assert payload["validation"]["valid"] is True
    assert payload["validation"]["asset_count"] == 2
    _assert_no_key_substring_collision(payload["validation"]["asset_keys"])

    missing = tmp_path / "does_not_exist.png"
    rc_missing = cli.main(
        ["gh-jev-vision-probe", "--image", str(missing), "--validate-only", "--json"]
    )
    capsys.readouterr()
    assert rc_missing == 2


@pytest.mark.skipif(
    not any(os.environ.get(k) for k in ("JEV_API_KEY", "SYSTEMONE_API_KEY", "TYPESAFE_API_KEY")),
    reason="Hosted Jev API key not configured",
)
def test_live_hosted_jev_vision_multi_frame() -> None:
    before = _make_png_bytes(320, 320, (24, 24, 30))
    after = _make_png_bytes(320, 320, (24, 180, 96))
    receipt = JevVisualEffectVerifier().verify_effect(
        {"before_image": before, "after_image": after},
        "The screen changed to a solid green confirmation state in the after frame.",
    )
    assert receipt.status == "ok"
    assert receipt.hosted_jev_available is True
    assert len(receipt.call_ids) >= 1
