"""Tests for Ghost Hands Wave 2 clean-room seat_runtime + perception modules."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import urllib.request
from pathlib import Path
from typing import Any, Self

import pytest

from fractalpus.budget.ledger import HOSTED_JEV_ENDPOINT
from fractalpus.ghost_hands import perception, seat_runtime
from fractalpus.ghost_hands.perception import (
    AxElement,
    build_som_index,
    capture_normalized_frame,
    compute_pixel_delta,
    decode_png,
    encode_png,
    extract_readonly_ax_elements,
    ground_with_hosted_jev,
    prepare_png_for_jev_vision,
    redact_sensitive_regions,
    unmap_jev_box_to_px,
)
from fractalpus.ghost_hands.seat_runtime import (
    INPUT_KEYBOARD,
    INPUT_MOUSE,
    KEYEVENTF_KEYUP,
    KEYEVENTF_UNICODE,
    MOUSEEVENTF_ABSOLUTE,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_MOVE,
    MOUSEEVENTF_VIRTUALDESK,
    MOUSEEVENTF_WHEEL,
    CanonLawViolationError,
    CapturedFrame,
    HardwareInputEvent,
    IsolatedDisplayContainerSeat,
    NativeWindowsVirtualDesktopSeat,
    SeatRuntimeManager,
    SeatSurface,
    build_win32_sendinput_structs,
    probe_system_headroom,
)
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_solid_png(
    width: int,
    height: int,
    rgba: tuple[int, int, int, int],
) -> bytes:
    pixels = bytes(rgba) * (width * height)
    return encode_png(width, height, pixels, channels=4)


def _make_mutated_png(
    width: int,
    height: int,
    base_rgba: tuple[int, int, int, int],
    patch_box: tuple[int, int, int, int],
    patch_rgba: tuple[int, int, int, int],
) -> bytes:
    buf = bytearray(bytes(base_rgba) * (width * height))
    x1, y1, x2, y2 = patch_box
    for y in range(y1, y2):
        for x in range(x1, x2):
            idx = (y * width + x) * 4
            buf[idx : idx + 4] = bytes(patch_rgba)
    return encode_png(width, height, bytes(buf), channels=4)


def _make_captured_frame(png_bytes: bytes, width: int, height: int) -> CapturedFrame:
    return CapturedFrame(
        png_bytes=png_bytes,
        width=width,
        height=height,
        seat_id="seat-test",
        surface_kind="native_windows_virtual_desktop",
        timestamp_ns=123456789,
        frame_sha256=hashlib.sha256(png_bytes).hexdigest(),
    )


class _StubSeatDriver:
    def __init__(self, png_bytes: bytes, width: int = 8, height: int = 8) -> None:
        self._png = png_bytes
        self._width = width
        self._height = height
        self.events: list[HardwareInputEvent] = []

    def capture_frame(self, *args: Any, **kwargs: Any) -> bytes:
        return self._png

    def read_ax_tree(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "role": "window",
            "name": "Workspace",
            "bbox": [0, 0, self._width, self._height],
            "children": [
                {
                    "element_id": "btn-ok",
                    "role": "button",
                    "name": "Confirm",
                    "bbox": [2, 2, 6, 6],
                }
            ],
        }

    def is_human_active(self, *args: Any, **kwargs: Any) -> bool:
        return False

    def send_hardware_input(self, event: HardwareInputEvent, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.events.append(event)
        return {"ok": True, "kind": event.kind}


def test_dual_surface_parity() -> None:
    png = _make_solid_png(8, 8, (10, 20, 30, 255))
    native_driver = _StubSeatDriver(png)
    container_driver = _StubSeatDriver(png)

    native_seat = NativeWindowsVirtualDesktopSeat(
        seat_id="native-1",
        desktop_index=2,
        driver=native_driver,
    )
    container_seat = IsolatedDisplayContainerSeat(
        seat_id="container-1",
        driver=container_driver,
    )

    for seat in (native_seat, container_seat):
        assert isinstance(seat, SeatSurface)
        frame = capture_normalized_frame(seat)
        assert isinstance(frame, CapturedFrame)
        assert frame.width == 8
        assert frame.height == 8
        tree = seat.read_ax_tree()
        assert isinstance(tree, dict)
        receipt = seat.send_hardware_input(HardwareInputEvent(kind="mouse_click", x=4, y=4))
        assert receipt.executed is True
        assert receipt.seat_id == seat.seat_id


def test_desktop_1_protection_and_human_yield_telemetry() -> None:
    png = _make_solid_png(4, 4, (0, 128, 255, 255))
    driver = _StubSeatDriver(png, width=4, height=4)

    with pytest.raises(CanonLawViolationError):
        NativeWindowsVirtualDesktopSeat(seat_id="bad-d1", desktop_index=1, driver=driver)

    with pytest.raises(CanonLawViolationError):
        NativeWindowsVirtualDesktopSeat(seat_id="bad-d0", desktop_index=0, driver=driver)

    with pytest.raises(CanonLawViolationError):
        NativeWindowsVirtualDesktopSeat(
            seat_id="bad-steal",
            desktop_index=2,
            allow_desktop_1_focus_steal=True,
            driver=driver,
        )

    seat = NativeWindowsVirtualDesktopSeat(seat_id="safe-d2", desktop_index=2, driver=driver)
    yield_info = seat.check_human_yield()
    assert yield_info["desktop_1_protected"] is True
    assert yield_info["budget_us"] == 14.0
    assert yield_info["yield_latency_us"] >= 0.0
    assert "human_active" in yield_info
    assert "within_budget" in yield_info


@pytest.mark.parametrize(
    "forbidden_kind",
    [
        "cdp_js",
        "runtime_evaluate",
        "wm_settext",
        "cli_bypass",
        "api_bypass",
        "script_inject",
    ],
)
def test_canon_law_1_rejects_bypass_actions(forbidden_kind: str) -> None:
    png = _make_solid_png(4, 4, (50, 50, 50, 255))
    seat = NativeWindowsVirtualDesktopSeat(
        seat_id="canon-seat",
        desktop_index=2,
        driver=_StubSeatDriver(png, width=4, height=4),
    )
    with pytest.raises(CanonLawViolationError):
        seat.send_hardware_input(HardwareInputEvent(kind=forbidden_kind))


def test_canon_law_1_rejects_ax_writes() -> None:
    png = _make_solid_png(4, 4, (50, 50, 50, 255))
    seat = NativeWindowsVirtualDesktopSeat(
        seat_id="ax-seat",
        desktop_index=2,
        driver=_StubSeatDriver(png, width=4, height=4),
    )
    with pytest.raises(CanonLawViolationError):
        seat.write_ax_tree({"name": "nope"})
    with pytest.raises(CanonLawViolationError):
        seat.mutate_ax({"name": "nope"})
    with pytest.raises(CanonLawViolationError):
        seat.read_ax_tree(allow_write=True)
    with pytest.raises(CanonLawViolationError):
        extract_readonly_ax_elements({"role": "window"}, allow_write=True)
    with pytest.raises(CanonLawViolationError):
        extract_readonly_ax_elements({"role": "window"}, mutate=True)
    with pytest.raises(CanonLawViolationError):
        extract_readonly_ax_elements({"role": "textbox", "action": "set_value"})


def test_seat_runtime_manager_lifecycle_and_headroom() -> None:
    headroom = probe_system_headroom()
    assert headroom.cpu_count >= 1
    assert headroom.recommended_seats >= 1

    mgr = SeatRuntimeManager()
    png = _make_solid_png(4, 4, (12, 34, 56, 255))
    seat = mgr.create_seat(
        "native_windows_virtual_desktop",
        seat_id="mgr-seat-1",
        desktop_index=2,
        driver=_StubSeatDriver(png, width=4, height=4),
    )
    assert seat.seat_id == "mgr-seat-1"
    listed = mgr.list_seats()
    assert any(entry["seat_id"] == "mgr-seat-1" for entry in listed)
    assert mgr.release_seat("mgr-seat-1") is True
    assert mgr.release_seat("mgr-seat-1") is False


def test_pixel_delta_real_computation() -> None:
    before = _make_solid_png(10, 10, (100, 150, 200, 255))
    identical_delta = compute_pixel_delta(before, before)
    assert identical_delta.changed_ratio == 0.0
    assert identical_delta.changed_pixels == 0
    assert identical_delta.total_pixels == 100
    assert identical_delta.changed_bbox is None

    after = _make_mutated_png(10, 10, (100, 150, 200, 255), (2, 3, 5, 6), (255, 0, 0, 255))
    mutated_delta = compute_pixel_delta(before, after)
    # Patch covers x in {2,3,4} (3 px) and y in {3,4,5} (3 px) => 9 px changed out of 100.
    assert mutated_delta.changed_pixels == 9
    assert mutated_delta.total_pixels == 100
    assert mutated_delta.changed_ratio == pytest.approx(9 / 100)
    assert mutated_delta.changed_bbox == (2, 3, 4, 5)
    assert mutated_delta.before_sha256 != mutated_delta.after_sha256


def test_redact_sensitive_regions_paints_black() -> None:
    src = _make_solid_png(8, 8, (120, 180, 240, 255))
    redacted = redact_sensitive_regions(src, [(2, 2, 5, 5)])
    w, h, ch, px = decode_png(redacted)
    assert (w, h, ch) == (8, 8, 4)

    for y in range(h):
        for x in range(w):
            i = (y * w + x) * ch
            if 2 <= x < 5 and 2 <= y < 5:
                assert (px[i], px[i + 1], px[i + 2]) == (0, 0, 0)
            else:
                assert (px[i], px[i + 1], px[i + 2]) == (120, 180, 240)


def test_som_index_and_hosted_jev_grounding_receipt() -> None:
    src = _make_solid_png(10, 10, (200, 200, 200, 255))
    frame = _make_captured_frame(src, 10, 10)
    ax_elements = [
        AxElement(element_id="el-1", role="button", name="Run", bbox=(1, 1, 5, 5)),
        AxElement(element_id="el-2", role="textbox", name="Secret", bbox=(6, 6, 9, 9)),
    ]
    som = build_som_index(frame, ax_elements)
    assert len(som.marks) == 2
    assert som.lookup[1].center == (3, 3)

    captured_payload: dict[str, Any] = {}

    def _fake_transport(payload: dict[str, Any]) -> dict[str, Any]:
        captured_payload.update(payload)
        return {"target_mark_id": 1, "confidence": 0.94}

    receipt = ground_with_hosted_jev(
        frame,
        "Click Run",
        sensitive_regions=[(6, 6, 9, 9)],
        ax_elements=ax_elements,
        transport=_fake_transport,
    )
    assert receipt.model == MODEL_SLUG_JEV_1_16_0
    assert receipt.execution_kind == "hosted_api"
    assert receipt.redaction_applied is True
    assert receipt.redacted_regions_count == 1
    assert receipt.target_mark_id == 1
    assert receipt.confidence == pytest.approx(0.94)
    assert receipt.frame_sha256 != receipt.redacted_frame_sha256

    sent_png = base64.b64decode(captured_payload["image_png_b64"])
    w, _h, ch, px = decode_png(sent_png)
    secret_idx = (7 * w + 7) * ch
    assert (px[secret_idx], px[secret_idx + 1], px[secret_idx + 2]) == (0, 0, 0)


def test_generic_ghost_seat_dockerfile() -> None:
    dockerfile = (REPO_ROOT / "docker" / "ghost_seat" / "Dockerfile").read_text(encoding="utf-8")
    lower = dockerfile.lower()
    forbidden_apps = (
        "blender",
        "lmms",
        "reaper",
        "polyhaven",
        "photoshop",
        "audacity",
        "gimp",
        "davinci",
        "premiere",
        "ableton",
        "flstudio",
        "cubase",
        "maya",
        "houdini",
        "zbrush",
    )
    for app in forbidden_apps:
        assert app not in lower
    assert 'ENTRYPOINT ["python3", "/opt/ghost_seat/seat_controller.py"]' in dockerfile
    for pkg in (
        "xvfb",
        "xdotool",
        "libvulkan1",
        "scrot",
        "chromium",
        "x11-apps",
        "xterm",
        "x11-utils",
        "python3-pil",
        "fonts-dejavu-core",
    ):
        assert pkg in lower


def test_cli_entrypoints(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    rc_sr = seat_runtime.main(["status"])
    assert rc_sr == 0
    sr_out = json.loads(capsys.readouterr().out)
    assert sr_out["ok"] is True

    rc_p = perception.main(["status"])
    assert rc_p == 0
    p_out = json.loads(capsys.readouterr().out)
    assert p_out["ok"] is True
    assert p_out["model"] == MODEL_SLUG_JEV_1_16_0

    before = tmp_path / "before.png"
    after = tmp_path / "after.png"
    before.write_bytes(_make_solid_png(4, 4, (0, 0, 0, 255)))
    after.write_bytes(_make_mutated_png(4, 4, (0, 0, 0, 255), (0, 0, 2, 2), (255, 255, 255, 255)))
    rc_delta = perception.main(["pixel-delta", str(before), str(after)])
    assert rc_delta == 0
    delta_out = json.loads(capsys.readouterr().out)
    assert delta_out["changed_pixels"] == 4
    assert delta_out["total_pixels"] == 16
    assert delta_out["changed_ratio"] == pytest.approx(0.25)


def test_ghost_hands_seat_perception_organ_dispatch(tmp_path: Path) -> None:
    from fractalpus.mcp_server.gen3_organs import ghost_hands_seat_perception_organ

    assert ghost_hands_seat_perception_organ.ORGAN_META["name"] == "ghost_hands_seat_perception"

    status_out = ghost_hands_seat_perception_organ.handle({"action": "status"}, REPO_ROOT)
    assert status_out["ok"] is True
    assert status_out["organ"] == "ghost_hands_seat_perception"
    assert status_out["action"] == "status"
    assert isinstance(status_out["active_seats"], list)

    probe_out = ghost_hands_seat_perception_organ.handle({"action": "probe"}, REPO_ROOT)
    assert probe_out["ok"] is True
    assert probe_out["action"] == "probe"

    p_out = ghost_hands_seat_perception_organ.handle({"action": "perception-status"}, REPO_ROOT)
    assert p_out["ok"] is True
    assert p_out["organ"] == "ghost_hands_seat_perception"
    assert p_out["model"] == MODEL_SLUG_JEV_1_16_0

    before = tmp_path / "b.png"
    after = tmp_path / "a.png"
    before.write_bytes(_make_solid_png(4, 4, (0, 0, 0, 255)))
    after.write_bytes(_make_mutated_png(4, 4, (0, 0, 0, 255), (0, 0, 2, 2), (255, 255, 255, 255)))
    delta_out = ghost_hands_seat_perception_organ.handle(
        {"action": "pixel-delta", "before": str(before), "after": str(after)},
        REPO_ROOT,
    )
    assert delta_out["ok"] is True
    assert delta_out["changed_pixels"] == 4
    assert delta_out["total_pixels"] == 16
    assert delta_out["changed_ratio"] == pytest.approx(0.25)


def test_ground_with_hosted_jev_endpoint_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    src = _make_solid_png(4, 4, (10, 20, 30, 255))
    frame = _make_captured_frame(src, 4, 4)
    seen: list[tuple[str, str]] = []

    def _stub_default_transport(
        payload: dict[str, Any], *, api_key: str, endpoint: str = ""
    ) -> dict[str, Any]:
        seen.append((api_key, endpoint))
        return {"target_mark_id": 1, "confidence": 0.9}

    monkeypatch.setattr(perception, "_default_jev_transport", _stub_default_transport)
    monkeypatch.setenv("JEV_API_ENDPOINT", "https://env.jev.example/v1")

    ground_with_hosted_jev(frame, "Click", api_key="k1")
    ground_with_hosted_jev(frame, "Click", api_key="k2", endpoint="https://explicit.jev.example/v1")

    assert seen == [
        ("k1", "https://env.jev.example/v1"),
        ("k2", "https://explicit.jev.example/v1"),
    ]


def _load_seat_controller_module() -> Any:
    path = REPO_ROOT / "docker" / "ghost_seat" / "seat_controller.py"
    spec = importlib.util.spec_from_file_location("ghost_seat_controller_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_jev_default_endpoint_matches_ledger_constant() -> None:
    assert perception._DEFAULT_JEV_ENDPOINT == HOSTED_JEV_ENDPOINT
    assert HOSTED_JEV_ENDPOINT.startswith("https://")
    assert HOSTED_JEV_ENDPOINT.endswith("/v1/systemone")


def test_prepare_png_for_jev_vision_pad_downscale_and_unmap_roundtrip() -> None:
    small_png = _make_solid_png(100, 120, (255, 64, 32, 255))
    prep_small, frame_small, orig_small = prepare_png_for_jev_vision(small_png)
    assert orig_small == (100, 120)
    sw, sh, sch, spx = decode_png(prep_small)
    assert (sw, sh) == (280, 280)
    assert frame_small == pytest.approx((90 / 280, 80 / 280, 100 / 280, 120 / 280))
    # Corner must be padded #000000, center must retain source color.
    assert (spx[0], spx[1], spx[2]) == (0, 0, 0)
    ci = (140 * sw + 140) * sch
    assert (spx[ci], spx[ci + 1], spx[ci + 2]) == (255, 64, 32)

    # Exact round-trip unmap for padded image.
    fx, fy, fw, fh = frame_small
    orig_box = (12, 24, 50, 40)
    tx = fx + (orig_box[0] / orig_small[0]) * fw
    ty = fy + (orig_box[1] / orig_small[1]) * fh
    tr = fx + ((orig_box[0] + orig_box[2]) / orig_small[0]) * fw
    tb = fy + ((orig_box[1] + orig_box[3]) / orig_small[1]) * fh
    assert unmap_jev_box_to_px(
        {"left": tx, "top": ty, "right": tr, "bottom": tb},
        frame_small,
        orig_small,
    ) == orig_box

    large_png = _make_solid_png(2000, 1000, (10, 200, 30, 255))
    prep_large, frame_large, orig_large = prepare_png_for_jev_vision(large_png)
    assert orig_large == (2000, 1000)
    lw, lh, _lch, _lpx = decode_png(prep_large)
    assert (lw, lh) == (1568, 784)
    assert frame_large == pytest.approx((0.0, 0.0, 1.0, 1.0))

    # Exact round-trip unmap for downscaled image.
    large_box = (200, 100, 400, 300)
    assert unmap_jev_box_to_px(
        {
            "left": large_box[0] / 2000,
            "top": large_box[1] / 1000,
            "right": (large_box[0] + large_box[2]) / 2000,
            "bottom": (large_box[1] + large_box[3]) / 1000,
        },
        frame_large,
        orig_large,
    ) == large_box


def test_ground_with_hosted_jev_typesafe_http_and_receipt_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = _make_solid_png(280, 280, (40, 80, 120, 255))
    frame = _make_captured_frame(src, 280, 280)
    captured_requests: list[urllib.request.Request] = []

    fake_api_response = {
        "answers": {
            "present": {"noul": 0.92},
            "locate": {
                "box": {"left": 0.1, "top": 0.2, "right": 0.5, "bottom": 0.6},
            },
        },
        "usage": {"input_tokens": 1200, "output_tokens": 45},
    }

    class _FakeResp(io.BytesIO):
        def __init__(self, payload: dict[str, Any]) -> None:
            super().__init__(json.dumps(payload).encode("utf-8"))
            self.headers = {"x-typesafe-request-id": "req-jev-001"}

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            self.close()

    def _fake_urlopen(req: urllib.request.Request, timeout: int = 30) -> _FakeResp:
        captured_requests.append(req)
        return _FakeResp(fake_api_response)

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    receipt = ground_with_hosted_jev(frame, "Click Submit", api_key="test-jev-key")
    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req.full_url == HOSTED_JEV_ENDPOINT
    headers_lower = {k.lower(): v for k, v in req.header_items()}
    assert headers_lower["typesafe-danger-zone-images"] == "true"
    assert headers_lower["authorization"] == "Bearer test-jev-key"
    assert headers_lower["content-type"] == "application/json"

    sent_body = json.loads((req.data or b"{}").decode("utf-8"))
    for required_key in ("model", "state", "assets", "questions"):
        assert required_key in sent_body
    assert "image_png_b64" not in sent_body
    assert sent_body["model"] == MODEL_SLUG_JEV_1_16_0

    assert receipt.call_id == "req-jev-001"
    assert receipt.latency_ms >= 0.0
    assert receipt.input_tokens == 1200
    assert receipt.output_tokens == 45
    assert receipt.cost_usd == pytest.approx(1200 * 0.021 / 1_000_000)
    assert receipt.noul_probability == pytest.approx(0.92)
    assert receipt.confidence == pytest.approx(0.92)
    assert receipt.target_bbox_px == (28, 56, 112, 112)


def test_native_seat_warm_yield_budget_and_win32_sendinput_structs() -> None:
    png = _make_solid_png(8, 8, (10, 20, 30, 255))
    seat = NativeWindowsVirtualDesktopSeat(
        seat_id="win-structs",
        desktop_index=2,
        driver=_StubSeatDriver(png),
    )
    # Warm up before sampling sub-14us yield latency.
    for _ in range(5):
        seat.check_human_yield()
    samples = [seat.check_human_yield() for _ in range(20)]
    assert all(s["budget_us"] == 14.0 for s in samples)
    assert all(s["desktop_1_protected"] is True for s in samples)
    assert min(s["yield_latency_us"] for s in samples) < 14.0
    assert any(s["within_budget"] is True for s in samples)

    click_structs = build_win32_sendinput_structs(
        HardwareInputEvent(kind="mouse_click", x=960, y=540, button="left"),
        screen_width=1920,
        screen_height=1080,
    )
    assert len(click_structs) == 3
    assert click_structs[0].type == INPUT_MOUSE
    assert click_structs[0].u.mi.dwFlags == (
        MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
    )
    assert click_structs[1].u.mi.dwFlags == MOUSEEVENTF_LEFTDOWN
    assert click_structs[2].u.mi.dwFlags == MOUSEEVENTF_LEFTUP

    drag_structs = build_win32_sendinput_structs(
        HardwareInputEvent(kind="mouse_drag", x=100, y=200, end_x=500, end_y=600, button="left"),
        screen_width=1920,
        screen_height=1080,
    )
    assert len(drag_structs) == 4
    assert drag_structs[1].u.mi.dwFlags == MOUSEEVENTF_LEFTDOWN
    assert drag_structs[3].u.mi.dwFlags == MOUSEEVENTF_LEFTUP

    scroll_structs = build_win32_sendinput_structs(
        HardwareInputEvent(kind="mouse_scroll", delta_y=2),
    )
    assert len(scroll_structs) == 1
    assert scroll_structs[0].u.mi.dwFlags == MOUSEEVENTF_WHEEL
    assert scroll_structs[0].u.mi.mouseData == 240

    combo_structs = build_win32_sendinput_structs(
        HardwareInputEvent(kind="key_combo", keys=("ctrl", "shift", "s")),
    )
    assert len(combo_structs) == 6
    assert all(s.type == INPUT_KEYBOARD for s in combo_structs)
    assert [s.u.ki.wVk for s in combo_structs[:3]] == [0x11, 0x10, 0x53]
    assert [s.u.ki.wVk for s in combo_structs[3:]] == [0x53, 0x10, 0x11]
    assert all(s.u.ki.dwFlags == 0 for s in combo_structs[:3])
    assert all(s.u.ki.dwFlags == KEYEVENTF_KEYUP for s in combo_structs[3:])

    text_structs = build_win32_sendinput_structs(
        HardwareInputEvent(kind="text_type", text="Hi"),
    )
    assert len(text_structs) == 4
    assert text_structs[0].u.ki.wScan == ord("H")
    assert text_structs[0].u.ki.dwFlags == KEYEVENTF_UNICODE
    assert text_structs[1].u.ki.dwFlags == (KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)
    assert text_structs[2].u.ki.wScan == ord("i")
    assert text_structs[3].u.ki.dwFlags == (KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)


def test_isolated_container_seat_docker_exec_commands() -> None:
    import subprocess

    png = _make_solid_png(6, 6, (10, 20, 30, 255))
    recorded_cmds: list[list[str]] = []

    def _fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(cmd))
        if "capture-png" in cmd:
            stdout = json.dumps(
                {
                    "ok": True,
                    "width": 6,
                    "height": 6,
                    "png_base64": base64.b64encode(png).decode("ascii"),
                }
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True}), stderr="")

    seat = IsolatedDisplayContainerSeat(
        seat_id="docker-seat-1",
        container_name="ghost-seat-0",
        display_num=101,
        width=6,
        height=6,
        runner=_fake_runner,
    )

    frame = seat.capture_frame()
    assert frame.png_bytes == png
    assert frame.width == 6
    assert frame.height == 6
    assert recorded_cmds[0] == [
        "docker",
        "exec",
        "ghost-seat-0",
        "python3",
        "/opt/ghost_seat/seat_controller.py",
        "capture-png",
        "--display",
        ":101",
        "--base64",
    ]

    receipt = seat.send_hardware_input(
        HardwareInputEvent(kind="mouse_click", x=3, y=4, button="right")
    )
    assert receipt.executed is True
    assert receipt.hardware_path == "x11_xtest_xdotool"
    assert recorded_cmds[1] == [
        "docker",
        "exec",
        "ghost-seat-0",
        "python3",
        "/opt/ghost_seat/seat_controller.py",
        "send-input",
        "--display",
        ":101",
        "--kind",
        "mouse_click",
        "--x",
        "3",
        "--y",
        "4",
        "--button",
        "right",
    ]


def test_seat_controller_cli_and_xdotool_command_construction(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sc = _load_seat_controller_module()

    assert sc.build_capture_png_command("/tmp/frame.png") == ["scrot", "-o", "/tmp/frame.png"]
    move_cmd = sc.build_xdotool_command("mouse_move", x=10, y=20)
    assert "--sync" not in move_cmd
    assert move_cmd == ["xdotool", "mousemove", "10", "20"]

    click_cmd = sc.build_xdotool_command("mouse_click", x=10, y=20, button="left")
    assert "--sync" not in click_cmd
    assert click_cmd == ["xdotool", "mousemove", "10", "20", "click", "1"]

    dbl_cmd = sc.build_xdotool_command("double_click", x=10, y=20, button="left")
    assert "--sync" not in dbl_cmd
    assert dbl_cmd == ["xdotool", "mousemove", "10", "20", "click", "--repeat", "2", "--delay", "50", "1"]

    down_cmd = sc.build_xdotool_command("mouse_down", x=10, y=20, button="left")
    assert "--sync" not in down_cmd
    assert down_cmd == ["xdotool", "mousemove", "10", "20", "mousedown", "1"]

    up_cmd = sc.build_xdotool_command("mouse_up", x=10, y=20, button="left")
    assert "--sync" not in up_cmd
    assert up_cmd == ["xdotool", "mousemove", "10", "20", "mouseup", "1"]

    drag_cmd = sc.build_xdotool_command("mouse_drag", x=1, y=2, end_x=30, end_y=40)
    assert "--sync" not in drag_cmd
    assert drag_cmd == [
        "xdotool",
        "mousemove",
        "1",
        "2",
        "mousedown",
        "1",
        "mousemove",
        "30",
        "40",
        "mouseup",
        "1",
    ]

    scroll_cmd = sc.build_xdotool_command("scroll", x=5, y=5, delta_y=-240)
    assert "--sync" not in scroll_cmd
    assert scroll_cmd == [
        "xdotool",
        "mousemove",
        "5",
        "5",
        "click",
        "--repeat",
        "2",
        "5",
    ]

    assert sc.build_xdotool_command("hotkey", keys="ctrl,c") == ["xdotool", "key", "ctrl+c"]
    assert sc.build_xdotool_command("type", text="hello") == [
        "xdotool",
        "type",
        "--delay",
        "12",
        "--",
        "hello",
    ]
    assert sc.build_xdotool_command("text_type", text="hello") == [
        "xdotool",
        "type",
        "--delay",
        "12",
        "--",
        "hello",
    ]

    captured_calls: list[tuple[str, dict[str, Any]]] = []

    def _stub_capture(display: str, out_path: str | None = None, include_base64: bool = False) -> dict[str, Any]:
        captured_calls.append(("capture-png", {"display": display, "out": out_path, "base64": include_base64}))
        return {"ok": True, "display": display, "bytes": 42}

    def _stub_send_input(display: str, kind: str, **kwargs: Any) -> dict[str, Any]:
        captured_calls.append(("send-input", {"display": display, "kind": kind, **kwargs}))
        return {"ok": True, "display": display, "kind": kind}

    monkeypatch.setattr(sc, "capture_png", _stub_capture)
    monkeypatch.setattr(sc, "send_input", _stub_send_input)

    monkeypatch.setattr(
        "sys.argv",
        ["seat_controller.py", "capture-png", "--display", ":100", "--base64"],
    )
    sc.main()
    cap_out = json.loads(capsys.readouterr().out)
    assert cap_out["ok"] is True

    monkeypatch.setattr(
        "sys.argv",
        [
            "seat_controller.py",
            "send-input",
            "--display",
            ":100",
            "--kind",
            "mouse_click",
            "--x",
            "15",
            "--y",
            "25",
            "--button",
            "right",
        ],
    )
    sc.main()
    in_out = json.loads(capsys.readouterr().out)
    assert in_out["ok"] is True

    assert captured_calls[0] == ("capture-png", {"display": ":100", "out": None, "base64": True})
    assert captured_calls[1][0] == "send-input"
    assert captured_calls[1][1]["display"] == ":100"
    assert captured_calls[1][1]["kind"] == "mouse_click"
    assert captured_calls[1][1]["x"] == 15
    assert captured_calls[1][1]["y"] == 25
    assert captured_calls[1][1]["button"] == "right"


def test_seat_controller_serve_http_cli_and_endpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    import threading

    sc = _load_seat_controller_module()

    called: dict[str, Any] = {}

    def _stub_serve_http(host: str = "0.0.0.0", port: int = 8765) -> int:
        called["host"] = host
        called["port"] = port
        return 0

    monkeypatch.setattr(sc, "serve_http", _stub_serve_http)
    monkeypatch.setattr(
        "sys.argv",
        ["seat_controller.py", "serve-http", "--host", "127.0.0.1", "--port", "9999"],
    )
    with pytest.raises(SystemExit) as excinfo:
        sc.main()
    assert excinfo.value.code == 0
    assert called == {"host": "127.0.0.1", "port": 9999}

    fake_png = _make_solid_png(4, 4, (12, 34, 56, 255))
    monkeypatch.setattr(
        sc,
        "_capture_png_bytes",
        lambda display: (True, fake_png, "scrot", ""),
    )

    recorded_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(sc.subprocess, "run", _fake_run)

    server = sc.create_http_server(host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base}/health", timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8")) == {"ok": True, "mode": "serve-http"}

        cap_req = urllib.request.Request(
            f"{base}/seat/capture",
            data=json.dumps({"display": ":100"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(cap_req, timeout=5) as resp:
            assert resp.status == 200
            assert resp.headers.get("Content-Type") == "image/png"
            assert resp.read() == fake_png

        in_req = urllib.request.Request(
            f"{base}/seat/input",
            data=json.dumps(
                {
                    "display": ":100",
                    "kind": "mouse_click",
                    "x": 120,
                    "y": 80,
                    "button": "left",
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(in_req, timeout=5) as resp:
            assert resp.status == 200
            in_body = json.loads(resp.read().decode("utf-8"))
            assert in_body["ok"] is True
            assert in_body["hardware_path"] == "x11_xdotool"
            assert in_body["cmd"] == ["xdotool", "mousemove", "120", "80", "click", "1"]
            assert recorded_cmds == [["xdotool", "mousemove", "120", "80", "click", "1"]]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
