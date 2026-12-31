"""Tests for Ghost Hands Wave 2 clean-room seat_runtime + perception modules."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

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
    redact_sensitive_regions,
)
from fractalpus.ghost_hands.seat_runtime import (
    CanonLawViolationError,
    CapturedFrame,
    HardwareInputEvent,
    IsolatedDisplayContainerSeat,
    NativeWindowsVirtualDesktopSeat,
    SeatRuntimeManager,
    SeatSurface,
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
    assert "xvfb" in lower
    assert "xdotool" in lower
    assert "libvulkan1" in lower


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
