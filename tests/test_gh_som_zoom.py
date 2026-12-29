"""Behavioral E2E tests for Set-of-Mark (SoM) overlay & coarse-to-fine crop zoom grounder."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.commands import discover_commands, get_command_spec
from fractalpus.commands.gh_som_zoom_cmd import cmd_gh_som_zoom, register_parser
from fractalpus.ghost_hands.jev_vision_pyramid import (
    VisionSearchBudget,
    encode_png_rgb,
    load_png_rgb,
)
from fractalpus.ghost_hands.som_zoom_grounder import (
    SomZoomGrounder,
    assign_mark_id,
    bbox_to_roi_norm_milli,
    build_som_overlay,
    compute_zoom_crop_bbox,
    project_crop_bbox_to_frame,
    render_bitmap_text_rgb,
)


def _draw_filled_rect(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    w: int,
    h: int,
    rgb: tuple[int, int, int],
) -> None:
    x0 = max(0, x)
    y0 = max(0, y)
    x1 = min(width, x + w)
    y1 = min(height, y + h)
    stride = width * 3
    row = bytes(rgb) * (x1 - x0)
    for py in range(y0, y1):
        off = py * stride + x0 * 3
        buf[off : off + len(row)] = row


def _make_dense_toolbar_scene(
    width: int = 1920,
    height: int = 1080,
    *,
    target_rect: tuple[int, int, int, int] = (412, 26, 16, 16),
    sensitive_rect: tuple[int, int, int, int] | None = None,
) -> bytes:
    """Build a synthetic zero-AXTree dark canvas/CAD scene with a dense toolbar."""
    buf = bytearray([24, 28, 34]) * (width * height)
    # Dense top toolbar row of crisp high-contrast icons
    for idx in range(10):
        ix = 40 + idx * 52
        iy = 24
        color = (70 + idx * 14, 150, 220 - idx * 10)
        _draw_filled_rect(buf, width, height, ix, iy, 22, 22, color)

    # Small sub-24px target widget inside the dense scene
    tx, ty, tw, th = target_rect
    _draw_filled_rect(buf, width, height, tx, ty, tw, th, (255, 220, 40))
    _draw_filled_rect(buf, width, height, tx + 4, ty + 4, max(2, tw - 8), max(2, th - 8), (220, 40, 40))

    # Optional bright sensitive region (e.g. password / API key box)
    if sensitive_rect is not None:
        sx, sy, sw, sh = sensitive_rect
        _draw_filled_rect(buf, width, height, sx, sy, sw, sh, (255, 255, 255))
        _draw_filled_rect(buf, width, height, sx + 4, sy + 4, max(2, sw - 8), max(2, sh - 8), (20, 240, 120))

    return encode_png_rgb(width, height, bytes(buf))


def _region_is_solid_black(png_bytes: bytes, rect: tuple[int, int, int, int]) -> bool:
    w, h, rgb = load_png_rgb(png_bytes, force_stdlib=True)
    rx, ry, rw, rh = rect
    stride = w * 3
    for y in range(max(0, ry), min(h, ry + rh)):
        row_off = y * stride
        for x in range(max(0, rx), min(w, rx + rw)):
            off = row_off + x * 3
            if rgb[off] != 0 or rgb[off + 1] != 0 or rgb[off + 2] != 0:
                return False
    return True


def test_som_overlay_renders_stdlib_badges_on_dense_1080p_scene() -> None:
    scene = _make_dense_toolbar_scene(1920, 1080)
    overlay = build_som_overlay(scene, force_stdlib=True, min_box_px=8, badge_scale=1)

    assert overlay.width == 1920
    assert overlay.height == 1080
    assert overlay.redaction_applied is False
    assert overlay.redacted_regions_count == 0
    assert len(overlay.candidates) >= 8
    assert overlay.candidates[0].mark_id == "1"
    # Verify bitmap overlay actually painted distinct pixels onto the frame copy
    assert overlay.overlay_png != overlay.redacted_png
    w, h, raw_rgb = load_png_rgb(overlay.redacted_png, force_stdlib=True)
    ow, oh, over_rgb = load_png_rgb(overlay.overlay_png, force_stdlib=True)
    assert (w, h) == (ow, oh)
    assert raw_rgb != over_rgb

    # Verify normalized coordinates stay strictly inside [0..1000]
    for cand in overlay.candidates:
        x0, y0, x1, y1 = cand.roi_norm_milli
        assert 0 <= x0 <= x1 <= 1000
        assert 0 <= y0 <= y1 <= 1000


def test_bitmap_font_and_alphanumeric_mark_ids() -> None:
    buf = bytearray([0, 0, 0]) * (64 * 24)
    drawn_w, drawn_h = render_bitmap_text_rgb(buf, 64, 24, "1A?", 2, 2, (255, 255, 255), scale=1)
    assert drawn_w == 3 * 5 + 2
    assert drawn_h == 7
    assert any(b > 0 for b in buf)

    assert assign_mark_id(0, alphanumeric=False) == "1"
    assert assign_mark_id(9, alphanumeric=False) == "10"
    assert assign_mark_id(0, alphanumeric=True) == "1"
    assert assign_mark_id(9, alphanumeric=True) == "A"
    assert assign_mark_id(35, alphanumeric=True) == "11"


def test_redaction_applied_before_overlay_and_wire_send() -> None:
    sensitive = (1200, 400, 180, 50)
    scene = _make_dense_toolbar_scene(1920, 1080, sensitive_rect=sensitive)
    captured_wire_images: list[bytes] = []

    def fake_hosted_client(*, overlay_png: bytes, candidates, stage: str, zoom_depth: int, **kwargs):
        captured_wire_images.append(overlay_png)
        return {
            "mark_id": candidates[0].mark_id if candidates else None,
            "bbox_px": list(candidates[0].bbox_px) if candidates else None,
            "confidence": 0.91,
            "input_tokens": 1200,
            "output_tokens": 0,
            "call_id": f"jev_test_{stage}_{zoom_depth}",
        }

    grounder = SomZoomGrounder(
        vision_client=fake_hosted_client,
        max_zoom_depth=1,
        force_stdlib=True,
    )
    result = grounder.ground(
        scene,
        query="small yellow icon in toolbar",
        sensitive_regions=[sensitive],
        use_hosted_jev=True,
    )

    assert result.redaction_applied is True
    assert result.redacted_regions_count == 1
    assert len(captured_wire_images) >= 1
    # Coarse wire payload must have pure #000000 pixels across the entire sensitive region
    assert _region_is_solid_black(captured_wire_images[0], sensitive)


def test_iterative_coarse_to_fine_zoom_refines_sub24px_widget() -> None:
    target = (620, 300, 16, 16)
    scene = _make_dense_toolbar_scene(1280, 720, target_rect=target)
    stages_seen: list[tuple[str, int]] = []

    def fake_zoom_client(*, overlay_png: bytes, candidates, stage: str, zoom_depth: int, **kwargs):
        stages_seen.append((stage, zoom_depth))
        if stage == "coarse":
            # Deliberately return a coarse focus box offset by 28px from the true sub-24px widget
            return {
                "mark_id": "1",
                "bbox_px": [target[0] - 28, target[1] - 20, 76, 60],
                "confidence": 0.52,
                "input_tokens": 1000,
                "output_tokens": 0,
            }
        # On zoomed crop, return the tightly localized sub-24px icon inside crop coordinates
        best = min(
            candidates,
            key=lambda c: c.bbox_px[2] * c.bbox_px[3],
        )
        return {
            "mark_id": best.mark_id,
            "bbox_px": list(best.bbox_px),
            "confidence": 0.94,
            "input_tokens": 450,
            "output_tokens": 0,
        }

    grounder = SomZoomGrounder(
        vision_client=fake_zoom_client,
        zoom_factor=3.0,
        max_zoom_depth=2,
        min_crop_px=96,
        force_stdlib=True,
    )
    res = grounder.ground(scene, query="sub-24px yellow CAD node", use_hosted_jev=True)

    assert res.hit is True
    assert res.zoom_depth >= 1
    assert ("coarse", 0) in stages_seen
    assert any(stage == "zoom" and d >= 1 for stage, d in stages_seen)
    assert res.execution_kind == "hosted_api"
    assert res.model_id == HOSTED_JEV_MODEL_ID
    assert res.endpoint == HOSTED_JEV_ENDPOINT
    assert res.tokens_used > 0
    expected_cost = estimate_hosted_jev_cost_usd(res.tokens_used, 0)
    assert res.estimated_cost_usd == expected_cost
    assert res.click_xy is not None
    assert res.roi_norm_milli is not None
    # Zoom pass refined the click much closer to the true sub-24px widget center than the coarse guess
    true_cx, true_cy = target[0] + target[2] // 2, target[1] + target[3] // 2
    coarse_cx, coarse_cy = target[0] - 28 + 38, target[1] - 20 + 30
    refined_err = abs(res.click_xy[0] - true_cx) + abs(res.click_xy[1] - true_cy)
    coarse_err = abs(coarse_cx - true_cx) + abs(coarse_cy - true_cy)
    assert refined_err < coarse_err


def test_coordinate_projection_and_roi_norm_milli_exactness() -> None:
    frame = (1920, 1080)
    crop = compute_zoom_crop_bbox((900, 500, 20, 20), frame, zoom_factor=3.0, min_crop_px=100)
    ox, oy, cw, ch = crop
    assert 0 <= ox <= 1920 - cw
    assert 0 <= oy <= 1080 - ch

    local_box = (12, 18, 16, 16)
    projected = project_crop_bbox_to_frame(local_box, (ox, oy), frame)
    assert projected == (ox + 12, oy + 18, 16, 16)

    norm = bbox_to_roi_norm_milli((960, 540, 192, 108), frame)
    assert norm == (500, 500, 600, 600)


def test_unkeyed_local_fallback_and_budget_governance(monkeypatch) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    target = (412, 26, 16, 16)
    scene = _make_dense_toolbar_scene(640, 360, target_rect=target)

    # Unkeyed local fallback
    local_grounder = SomZoomGrounder(max_zoom_depth=1, force_stdlib=True)
    res_local = local_grounder.ground(
        scene,
        query="toolbar icon",
        expected_bbox=target,
    )
    assert res_local.hit is True
    assert res_local.execution_kind == "local_zero_cost"
    assert res_local.tokens_used == 0
    assert res_local.estimated_cost_usd == 0.0
    assert res_local.model_id is None

    # Budget max_requests=1 caps hosted calls to exactly 1
    calls = 0

    def counting_client(*, candidates, **kwargs):
        nonlocal calls
        calls += 1
        return {
            "mark_id": candidates[0].mark_id if candidates else None,
            "bbox_px": list(candidates[0].bbox_px) if candidates else None,
            "confidence": 0.60,
            "input_tokens": 500,
            "output_tokens": 0,
        }

    budgeted = SomZoomGrounder(
        vision_client=counting_client,
        budget=VisionSearchBudget(max_requests=1, max_cost_usd=0.25, max_seconds=10.0),
        max_zoom_depth=3,
        force_stdlib=True,
    )
    res_budgeted = budgeted.ground(scene, query="toolbar icon", use_hosted_jev=True)
    assert calls == 1
    assert res_budgeted.execution_kind == "hosted_api"
    assert res_budgeted.estimated_cost_usd == estimate_hosted_jev_cost_usd(500, 0)


def test_cli_command_cell_discovery_and_execution(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    discover_commands(reload=True)
    spec = get_command_spec("gh-som-zoom")
    assert spec is not None
    assert spec.name == "gh-som-zoom"

    scene_path = tmp_path / "scene.png"
    out_overlay = tmp_path / "overlay.png"
    scene_path.write_bytes(_make_dense_toolbar_scene(640, 360, target_rect=(200, 120, 16, 16)))

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_parser(sub)

    args = parser.parse_args(
        [
            "gh-som-zoom",
            "--image",
            str(scene_path),
            "--query",
            "small button",
            "--out-overlay",
            str(out_overlay),
            "--redact",
            "10,10,40,20",
            "--json",
        ]
    )
    rc = cmd_gh_som_zoom(args)
    assert rc == 0
    assert out_overlay.is_file()
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["execution_kind"] == "local_zero_cost"
    assert payload["redaction_applied"] is True
    assert payload["redacted_regions_count"] == 1
    assert isinstance(payload["roi_norm_milli"], list) and len(payload["roi_norm_milli"]) == 4
