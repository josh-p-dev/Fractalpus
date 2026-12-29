"""Falsifiable LIVE E2E tests for ClosedLoopAgent and Ghost Hands universal closed-loop organs."""

from __future__ import annotations

import struct
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.closed_loop_agent import (
    CLOSED_LOOP_HARD_WALLS,
    ClosedLoopAgent,
    InputActionSpec,
    ObservationFrame,
)
from fractalpus.ghost_hands.delta_verifier import DeltaVerifier
from fractalpus.ghost_hands.element_store import ElementStore
from fractalpus.ghost_hands.jev_vision_pyramid import (
    JevVisualPyramid,
    VisualMatch,
    encode_png_rgb,
    load_png_rgb,
    project_match_to_screen,
    redact_png_regions,
)
from fractalpus.ghost_hands.menu_hotkey_discovery import (
    MenuHotkeyDiscovery,
    extract_menu_tree,
)


def _make_canvas_png(
    width: int,
    height: int,
    *,
    button_rect: tuple[int, int, int, int],
    status_rect: tuple[int, int, int, int],
    status_rgb: tuple[int, int, int],
    bg_rgb: tuple[int, int, int] = (24, 24, 28),
    btn_rgb: tuple[int, int, int] = (40, 140, 220),
) -> bytes:
    """Render an RGB PNG representing the custom-drawn canvas state."""
    buf = bytearray(width * height * 3)
    for idx in range(0, len(buf), 3):
        buf[idx] = bg_rgb[0]
        buf[idx + 1] = bg_rgb[1]
        buf[idx + 2] = bg_rgb[2]

    def _fill(rect: tuple[int, int, int, int], rgb: tuple[int, int, int]) -> None:
        rx, ry, rw, rh = rect
        for y in range(max(0, ry), min(height, ry + rh)):
            row_off = y * width * 3
            for x in range(max(0, rx), min(width, rx + rw)):
                off = row_off + x * 3
                buf[off] = rgb[0]
                buf[off + 1] = rgb[1]
                buf[off + 2] = rgb[2]

    _fill(button_rect, btn_rgb)
    _fill(status_rect, status_rgb)
    return encode_png_rgb(width, height, bytes(buf))


def _make_minimal_wav_bytes() -> bytes:
    """Build a valid minimal 1-sample RIFF/WAVE PCM file."""
    data_size = 2
    riff_size = 36 + data_size
    return (
        b"RIFF"
        + struct.pack("<I", riff_size)
        + b"WAVE"
        + b"fmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, 8000, 16000, 2, 16)
        + b"data"
        + struct.pack("<I", data_size)
        + b"\x00\x00"
    )


def test_live_zero_axtree_custom_canvas_escalates_and_writes_back_to_element_store() -> None:
    """LIVE Tk custom-drawn canvas: empty UIA -> Jev box -> click -> pixel diff -> ElementStore $0 hit."""
    tkinter = pytest.importorskip("tkinter")

    width, height = 512, 512
    button_rect = (40, 40, 120, 60)  # x, y, w, h
    status_rect = (220, 40, 180, 120)
    status_colors = [(200, 40, 40), (40, 200, 80), (40, 120, 240)]

    try:
        root = tkinter.Tk()
    except tkinter.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    click_events: list[tuple[int, int]] = []
    state = {"clicks": 0}

    try:
        root.title("Zero-AXTree Custom Canvas")
        root.geometry(f"{width}x{height}+100+100")
        canvas = tkinter.Canvas(root, width=width, height=height, bg="#18181c", highlightthickness=0)
        canvas.pack()

        bx, by, bw, bh = button_rect
        sx, sy, sw, sh = status_rect
        canvas.create_rectangle(bx, by, bx + bw, by + bh, fill="#288cdc", tags=("render_btn",))
        status_item = canvas.create_rectangle(sx, sy, sx + sw, sy + sh, fill="#c82828")

        def _on_canvas_click(event: Any) -> None:
            if bx <= event.x <= bx + bw and by <= event.y <= by + bh:
                state["clicks"] += 1
                click_events.append((int(event.x), int(event.y)))
                rgb = status_colors[state["clicks"] % len(status_colors)]
                canvas.itemconfig(status_item, fill=f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}")

        canvas.bind("<Button-1>", _on_canvas_click)
        root.update()

        dpi_scale = 1.5
        win_origin = (100, 100)

        def _observe() -> ObservationFrame:
            root.update()
            rgb = status_colors[state["clicks"] % len(status_colors)]
            png = _make_canvas_png(
                width,
                height,
                button_rect=button_rect,
                status_rect=status_rect,
                status_rgb=rgb,
            )
            return ObservationFrame(
                hwnd=None,
                window_title="Zero-AXTree Custom Canvas",
                window_origin_px=win_origin,
                dpi_scale=dpi_scale,
                frame_png=png,
                uia_snapshot={},
                uia_elements=(),  # Zero UIA children for custom-drawn canvas!
                menu_snapshot=None,
            )

        def _actuate(_action: InputActionSpec, target: dict[str, Any]) -> dict[str, Any]:
            # Verify physical screen coordinates were projected from window origin + relative center.
            screen_x, screen_y = target["screen_phys_px"]
            rel_x, rel_y = target["window_rel_px"]
            assert screen_x == win_origin[0] + rel_x
            assert screen_y == win_origin[1] + rel_y
            # Fire real Tk canvas <Button-1> event at the grounded window-relative coordinates.
            canvas.event_generate("<Button-1>", x=int(rel_x), y=int(rel_y), when="now")
            root.update()
            return {"ok": True, "rel_x": rel_x, "rel_y": rel_y}

        jev_calls: list[list[dict[str, Any]]] = []

        def _fake_jev_ask_pack(
            _state: dict[str, Any],
            questions: list[dict[str, Any]],
            **_kwargs: Any,
        ) -> dict[str, Any]:
            jev_calls.append(questions)
            answers: dict[str, Any] = {}
            for q in questions:
                qtype = q.get("type")
                if qtype == "noul":
                    answers[q["id"]] = {"noul": 0.95}
                elif qtype == "box":
                    # Return normalized box around the painted button (30..110, 40..76) on 240x160
                    answers[q["id"]] = {
                        "top": by / height,
                        "bottom": (by + bh) / height,
                        "left": bx / width,
                        "right": (bx + bw) / width,
                        "confidence": 0.94,
                    }
            return {
                "model": "jev-1.16.0",
                "answers": answers,
                "input_tokens": 512,
                "output_tokens": 64,
            }

        store = ElementStore(":memory:")
        try:
            pyramid = JevVisualPyramid(ask_pack_fn=_fake_jev_ask_pack)
            agent = ClosedLoopAgent(
                element_store=store,
                visual_pyramid=pyramid,
                delta_verifier=DeltaVerifier(),
                observer=_observe,
                actuator=_actuate,
                app_origin="desktop://custom-canvas",
                route_pattern="/main",
                viewport_hash=f"{width}x{height}",
            )

            action = InputActionSpec(intent="Render Button", action_type="click")

            # Step 1: UIA empty -> escalates to Jev Vision -> real Tk click -> pixel diff -> ElementStore write-back
            step1 = agent.step(action)
            assert step1.success is True
            assert step1.dispatched is True
            assert step1.grounding_source == "jev_vision"
            assert step1.cache_written is True
            assert step1.delta is not None
            assert step1.delta.verified is True
            assert step1.delta.pixel_delta_ratio > 0.0
            assert state["clicks"] == 1
            assert len(click_events) == 1
            calls_after_step1 = len(jev_calls)
            assert calls_after_step1 >= 1

            # Step 2: Repeats same intent -> hits $0.00 local ElementStore cache (zero Jev API calls!)
            step2 = agent.step(action)
            assert step2.success is True
            assert step2.dispatched is True
            assert step2.grounding_source == "element_store"
            assert step2.cost_usd == 0.0
            assert step2.execution_kind == "local_zero_cost"
            assert step2.delta is not None
            assert step2.delta.verified is True
            assert step2.delta.pixel_delta_ratio > 0.0
            assert state["clicks"] == 2
            assert len(jev_calls) == calls_after_step1  # No new hosted vision calls
        finally:
            store.close()
    finally:
        root.destroy()


@pytest.mark.skipif(sys.platform != "win32", reason="Live Win32 HMENU extraction requires Windows")
def test_live_win32_hmenu_extraction_and_stage0_hotkey_resolution() -> None:
    """LIVE Win32 HMENU attached to Tk window -> extract_menu_tree(hwnd) -> <5ms $0.00 resolution."""
    import ctypes

    tkinter = pytest.importorskip("tkinter")
    try:
        root = tkinter.Tk()
    except tkinter.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    user32 = ctypes.windll.user32
    hmenu_root = 0
    try:
        root.title("Menu Discovery Live Fixture")
        root.update_idletasks()
        root.update()

        hwnd = int(root.wm_frame(), 16)
        # Attach a genuine Win32 string HMENU (Tk's own menus use MF_OWNERDRAW).
        mf_string = 0x0000
        mf_popup = 0x0010
        hmenu_root = user32.CreateMenu()
        hmenu_file = user32.CreatePopupMenu()
        hmenu_export = user32.CreatePopupMenu()
        user32.AppendMenuW(hmenu_export, mf_string, 1001, "Render...\tCtrl+Shift+R")
        user32.AppendMenuW(hmenu_file, mf_popup, hmenu_export, "&Export")
        user32.AppendMenuW(hmenu_root, mf_popup, hmenu_file, "&File")
        assert user32.SetMenu(hwnd, hmenu_root)
        user32.DrawMenuBar(hwnd)
        root.update()

        snapshot = extract_menu_tree(hwnd, window_title="Menu Discovery Live Fixture")

        assert snapshot.extracted_via == "win32_hmenu"
        assert snapshot.latency_ms < 50.0  # Generous CI guard on Win32 HMENU extraction

        discovery = MenuHotkeyDiscovery()
        t0 = time.perf_counter()
        match = discovery.resolve("export render", snapshot, allow_command_palette=False)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        assert match is not None
        assert match.item.path == ("File", "Export", "Render...")
        assert match.item.hotkey == "Ctrl+Shift+R"
        assert match.keys == ("ctrl", "shift", "r")
        assert match.cost_usd == 0.0
        assert match.execution_kind == "local_zero_cost"
        assert elapsed_ms < 5.0
    finally:
        root.destroy()


@pytest.mark.parametrize(
    ("expected_wall", "intent", "window_title", "uia_snapshot", "wall_signals"),
    [
        (
            "captcha_or_turnstile",
            "Click checkbox",
            "Cloudflare Turnstile - Verify you are human",
            {"label": "I am not a robot"},
            (),
        ),
        (
            "missing_login_or_mfa",
            "Submit code",
            "Sign In - Two-Factor Authentication",
            {"prompt": "Enter OTP code"},
            (),
        ),
        (
            "kyc_identity_verification",
            "Continue",
            "Identity Verification",
            {"heading": "Upload Passport / Government ID"},
            (),
        ),
        (
            "outbound_financial_spend",
            "Click Buy Now",
            "Stripe Checkout",
            {"button": "Pay Now"},
            (),
        ),
        (
            "secret_keystore_or_private_key_access",
            "Open file",
            "Wallet Manager",
            {"dialog": "Reveal seed phrase / private key"},
            (),
        ),
    ],
)
def test_all_five_immutable_hard_walls_halt_actuation(
    expected_wall: str,
    intent: str,
    window_title: str,
    uia_snapshot: dict[str, Any],
    wall_signals: tuple[str, ...],
) -> None:
    """Every one of the 5 Immutable Hard Walls must pause immediately with 0 actuator calls."""
    assert expected_wall in CLOSED_LOOP_HARD_WALLS
    actuator_calls: list[dict[str, Any]] = []

    agent = ClosedLoopAgent(
        actuator=lambda action, target: actuator_calls.append({"action": action, "target": target}) or {"ok": True},
    )
    obs = ObservationFrame(
        hwnd=None,
        window_title=window_title,
        window_origin_px=(0, 0),
        dpi_scale=1.0,
        frame_png=None,
        uia_snapshot=uia_snapshot,
        uia_elements=(),
        menu_snapshot=None,
    )
    res = agent.step(
        InputActionSpec(intent=intent, wall_signals=wall_signals),
        observation=obs,
    )

    assert res.success is False
    assert res.paused is True
    assert res.dispatched is False
    assert res.wall_triggered == expected_wall
    assert res.grounding_source == "blocked_hard_wall"
    assert actuator_calls == []


def test_delta_verifier_pixel_uia_artifact_and_redacted_jev_score(tmp_path: Path) -> None:
    """Verify DeltaVerifier local channels (pixel, UIA, .wav/.png/.pdf) + redacted hosted Jev score."""
    verifier = DeltaVerifier()

    # 1. Pixel diff
    before_png = _make_canvas_png(
        64,
        64,
        button_rect=(4, 4, 20, 20),
        status_rect=(36, 4, 20, 20),
        status_rgb=(200, 0, 0),
    )
    after_png = _make_canvas_png(
        64,
        64,
        button_rect=(4, 4, 20, 20),
        status_rect=(36, 4, 20, 20),
        status_rgb=(0, 200, 0),
    )
    px_res = verifier.verify(before_png=before_png, after_png=after_png)
    assert px_res.verified is True
    assert px_res.method == "pixel_diff"
    assert px_res.pixel_delta_ratio > 0.0
    assert px_res.cost_usd == 0.0
    assert px_res.execution_kind == "local_zero_cost"

    # 2. UIA diff
    uia_res = verifier.verify(
        before_uia={"title": "Idle", "checked": False},
        after_uia={"title": "Exported", "checked": True},
    )
    assert uia_res.verified is True
    assert uia_res.method == "uia_delta"
    assert uia_res.uia_delta is not None
    assert set(uia_res.uia_delta["changed_keys"]) == {"title", "checked"}

    # 3. Artifact magic-header receipts (.wav, .png, .pdf)
    wav_file = tmp_path / "render.wav"
    wav_file.write_bytes(_make_minimal_wav_bytes())
    png_file = tmp_path / "frame.png"
    png_file.write_bytes(after_png)
    pdf_file = tmp_path / "report.pdf"
    pdf_file.write_bytes(b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n")

    for path, expected_fmt in ((wav_file, "wav"), (png_file, "png"), (pdf_file, "pdf")):
        art_res = verifier.verify(artifact_path=path)
        assert art_res.verified is True
        assert art_res.method == "artifact_receipt"
        assert art_res.artifact_receipt is not None
        assert art_res.artifact_receipt["format"] == expected_fmt
        assert art_res.artifact_receipt["header_valid"] is True

    # 4. Privacy-redacted hosted jev-1.16.0 score escalation
    captured_wire_pngs: list[bytes] = []

    def _fake_score_pack(
        _state: dict[str, Any],
        _questions: list[dict[str, Any]],
        **kwargs: Any,
    ) -> dict[str, Any]:
        assets = kwargs.get("assets") or {}
        captured_wire_pngs.append(assets["after.png"])
        return {
            "status": "ok",
            "answer": {"delta_score": 0.92},
            "input_tokens": 400,
            "output_tokens": 32,
        }

    jev_res = verifier.verify(
        before_png=after_png,
        after_png=after_png,  # Identical pixels -> forces escalation to jev_score
        use_jev_score=True,
        sensitive_regions=[(36, 4, 20, 20)],
        ask_pack_fn=_fake_score_pack,
    )
    assert jev_res.verified is True
    assert jev_res.jev_score == pytest.approx(0.92)
    assert jev_res.execution_kind == "hosted_api"
    assert jev_res.cost_usd > 0.0
    assert len(captured_wire_pngs) == 1

    # Confirm the sensitive region (36, 4, 20, 20) was redacted to #000000 before wire dispatch!
    rw, _rh, rgb = load_png_rgb(captured_wire_pngs[0])
    sample_off = (10 * rw + 42) * 3
    assert tuple(rgb[sample_off : sample_off + 3]) == (0, 0, 0)


def test_jev_vision_pyramid_bbox_preservation_dpi_scaling_and_redaction() -> None:
    """Verify full bbox_px preservation, DPI coordinate projection, and #000000 redaction."""
    match = VisualMatch(
        query="Export Button",
        bbox_px=(20, 30, 80, 40),
        bbox_norm=(0.1, 0.2, 0.5, 0.45),
        confidence=0.95,
        noul=0.97,
        tile_id="tile_0",
    )
    serialized = match.to_dict()
    assert serialized["bbox_px"] == (20, 30, 80, 40)
    assert serialized["x1"] == 20
    assert serialized["y1"] == 30
    assert serialized["x2"] == 100
    assert serialized["y2"] == 70
    assert serialized["center_px"] == (60, 50)

    grounded = project_match_to_screen(
        match,
        window_origin_px=(100, 200),
        dpi_scale=2.0,
        image_is_physical_px=True,
        source="jev_vision",
        cost_usd=0.001,
        execution_kind="hosted_api",
    )
    assert grounded.window_rel_px == (60, 50)
    assert grounded.screen_phys_px == (160, 250)
    assert grounded.dpi_scale == 2.0

    grounded_logical = project_match_to_screen(
        match,
        window_origin_px=(100, 200),
        dpi_scale=2.0,
        image_is_physical_px=False,
        source="jev_vision",
        cost_usd=0.001,
        execution_kind="hosted_api",
    )
    assert grounded_logical.window_rel_px == (60, 50)
    assert grounded_logical.screen_phys_px == (220, 300)
    assert grounded_logical.dpi_scale == 2.0

    # Verify redact_png_regions paints sensitive region solid #000000
    png = _make_canvas_png(
        64,
        64,
        button_rect=(8, 8, 24, 24),
        status_rect=(36, 8, 20, 20),
        status_rgb=(250, 200, 100),
    )
    redacted_png, count = redact_png_regions(png, [(36, 8, 20, 20)])
    assert count == 1
    w, _h, rgb = load_png_rgb(redacted_png)
    off = (16 * w + 44) * 3
    assert tuple(rgb[off : off + 3]) == (0, 0, 0)
