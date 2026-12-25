"""Behavioral tests for cellular desktop backends and the native macOS backend."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.cul.backends import (
    DesktopBackendProtocol,
    discover_backends,
    get_backend,
    register_backend,
    unregister_backend,
)
from fractalpus.cul.backends.macos import (
    K_CG_EVENT_FLAG_MASK_COMMAND,
    K_CG_EVENT_FLAG_MASK_SHIFT,
    K_CG_EVENT_KEY_DOWN,
    K_CG_EVENT_KEY_UP,
    K_CG_EVENT_LEFT_MOUSE_DOWN,
    K_CG_EVENT_LEFT_MOUSE_DRAGGED,
    K_CG_EVENT_LEFT_MOUSE_UP,
    K_CG_EVENT_MOUSE_MOVED,
    K_CG_EVENT_RIGHT_MOUSE_DOWN,
    K_CG_EVENT_RIGHT_MOUSE_UP,
    K_CG_EVENT_SCROLL_WHEEL,
    MACOS_VIRTUAL_KEYCODES,
    CGEventDescriptor,
    MacOSBackend,
    is_private_capture_path,
    normalize_ax_tree,
    resolve_hotkey_sequence,
)
from fractalpus.cul.grounding_cascade import AXNode
from fractalpus.cul.jev_vision_pyramid import encode_png_rgb, load_png_rgb


class FakeMacOSBridge:
    """Injectable fake CoreGraphics/ApplicationServices bridge for cross-platform tests."""

    def __init__(
        self,
        *,
        ax_trusted: bool = True,
        screen_recording: bool = True,
        raw_ax_tree: list[dict[str, Any]] | None = None,
        raw_windows: list[dict[str, Any]] | None = None,
        capture_png: bytes | None = None,
    ) -> None:
        self.ax_trusted = ax_trusted
        self.screen_recording = screen_recording
        self.raw_ax_tree = raw_ax_tree or []
        self.raw_windows = raw_windows or []
        self.capture_png = capture_png
        self.posted_events: list[CGEventDescriptor] = []
        self.focused_calls: list[dict[str, Any]] = []
        self.capture_calls: list[tuple[Path, int | None]] = []

    def is_accessibility_trusted(self) -> bool:
        return self.ax_trusted

    def has_screen_recording_permission(self) -> bool:
        return self.screen_recording

    def post_event(self, event: CGEventDescriptor) -> bool:
        self.posted_events.append(event)
        return True

    def fetch_raw_ax_tree(
        self,
        *,
        pid: int | None = None,
        max_depth: int = 6,
    ) -> list[dict[str, Any]]:
        return list(self.raw_ax_tree)

    def list_raw_windows(self) -> list[dict[str, Any]]:
        return list(self.raw_windows)

    def focus_raw_window(
        self,
        *,
        window_id: int | None = None,
        pid: int | None = None,
        title_substring: str | None = None,
    ) -> bool:
        self.focused_calls.append(
            {"window_id": window_id, "pid": pid, "title_substring": title_substring}
        )
        return window_id == 42 or pid == 1234 or (title_substring == "Terminal")

    def capture_screen(
        self,
        output_path: Path,
        *,
        window_id: int | None = None,
    ) -> bool:
        self.capture_calls.append((output_path, window_id))
        if self.capture_png is not None:
            output_path.write_bytes(self.capture_png)
            return True
        return False


def test_dynamic_backend_discovery_and_protocol_conformance() -> None:
    discovered = discover_backends()
    assert "macos" in discovered

    backend = get_backend("darwin")
    assert backend is not None
    assert backend.backend_name == "macos"
    assert isinstance(backend, DesktopBackendProtocol)

    by_name = get_backend(backend_name="macos")
    assert isinstance(by_name, MacOSBackend)


def test_custom_backend_registration_without_switchboards() -> None:
    class DummyBackend(MacOSBackend):
        backend_name = "dummy_test_os"
        supported_platforms = ("plan9",)

    register_backend("dummy_test_os", DummyBackend)
    try:
        resolved = get_backend("plan9")
        assert resolved is not None
        assert resolved.backend_name == "dummy_test_os"
    finally:
        assert unregister_backend("dummy_test_os") is True


def test_honest_non_macos_platform_mismatch() -> None:
    bridge = FakeMacOSBridge(ax_trusted=True, screen_recording=True)
    backend = MacOSBackend(bridge=bridge, platform_provider=lambda: "win32")

    caps = backend.probe_capabilities()
    assert caps.available is False
    assert caps.reason == "platform_mismatch"
    assert caps.platform_id == "win32"

    click_res = backend.click(10, 20)
    assert click_res.ok is False
    assert click_res.reason == "platform_mismatch"
    assert bridge.posted_events == []

    cap_res = backend.capture_frame()
    assert cap_res.ok is False
    assert cap_res.reason == "platform_mismatch"


def test_permission_gate_fails_closed_when_accessibility_untrusted() -> None:
    bridge = FakeMacOSBridge(ax_trusted=False, screen_recording=True)
    backend = MacOSBackend(bridge=bridge, platform_provider=lambda: "darwin")

    caps = backend.probe_capabilities()
    assert caps.available is False
    assert caps.reason == "accessibility_permission_denied"
    assert "System Settings -> Privacy & Security -> Accessibility" in caps.remediation

    for result in (
        backend.click(100, 200),
        backend.double_click(100, 200),
        backend.right_click(100, 200),
        backend.drag(0, 0, 50, 50),
        backend.scroll(0, -5),
        backend.type_text("hello"),
        backend.hotkey("cmd", "c"),
        backend.focus_window(pid=1234),
    ):
        assert result.ok is False
        assert result.reason == "accessibility_permission_denied"

    assert backend.query_ax_tree() == []
    assert bridge.posted_events == []


def test_cgevent_mouse_click_double_click_right_click_drag_scroll() -> None:
    bridge = FakeMacOSBridge(ax_trusted=True, screen_recording=True)
    backend = MacOSBackend(
        bridge=bridge,
        platform_provider=lambda: "darwin",
        sleep_fn=lambda _: None,
    )

    res_click = backend.click(120, 240)
    assert res_click.ok is True
    assert [e.event_type for e in bridge.posted_events] == [
        K_CG_EVENT_MOUSE_MOVED,
        K_CG_EVENT_LEFT_MOUSE_DOWN,
        K_CG_EVENT_LEFT_MOUSE_UP,
    ]

    bridge.posted_events.clear()
    res_dbl = backend.double_click(50, 60)
    assert res_dbl.ok is True
    assert [e.click_count for e in bridge.posted_events[1:]] == [1, 1, 2, 2]

    bridge.posted_events.clear()
    res_right = backend.right_click(80, 90)
    assert res_right.ok is True
    assert res_right.action == "right_click"
    assert [e.event_type for e in bridge.posted_events] == [
        K_CG_EVENT_MOUSE_MOVED,
        K_CG_EVENT_RIGHT_MOUSE_DOWN,
        K_CG_EVENT_RIGHT_MOUSE_UP,
    ]

    bridge.posted_events.clear()
    res_drag = backend.drag(10, 10, 110, 60, steps=4, duration_s=0.05)
    assert res_drag.ok is True
    drag_events = [e for e in bridge.posted_events if e.event_type == K_CG_EVENT_LEFT_MOUSE_DRAGGED]
    assert len(drag_events) == 4
    assert (drag_events[-1].x, drag_events[-1].y) == (110.0, 60.0)
    assert bridge.posted_events[-1].event_type == K_CG_EVENT_LEFT_MOUSE_UP

    bridge.posted_events.clear()
    res_scroll = backend.scroll(delta_x=2, delta_y=-12, x=300, y=400)
    assert res_scroll.ok is True
    assert [e.event_type for e in bridge.posted_events] == [
        K_CG_EVENT_MOUSE_MOVED,
        K_CG_EVENT_SCROLL_WHEEL,
    ]
    assert bridge.posted_events[-1].delta_x == 2
    assert bridge.posted_events[-1].delta_y == -12


def test_cgevent_hotkey_and_unicode_typing() -> None:
    flags, keycodes = resolve_hotkey_sequence(("cmd", "shift", "p"))
    assert flags == (K_CG_EVENT_FLAG_MASK_COMMAND | K_CG_EVENT_FLAG_MASK_SHIFT)
    assert keycodes == [MACOS_VIRTUAL_KEYCODES["p"]]

    with pytest.raises(ValueError, match="Unsupported macOS key token"):
        resolve_hotkey_sequence(("cmd", "nonexistent_key"))

    bridge = FakeMacOSBridge(ax_trusted=True, screen_recording=True)
    backend = MacOSBackend(
        bridge=bridge,
        platform_provider=lambda: "darwin",
        sleep_fn=lambda _: None,
    )

    res_hotkey = backend.hotkey("cmd", "shift", "p")
    assert res_hotkey.ok is True
    assert [(e.event_type, e.keycode, e.flags) for e in bridge.posted_events] == [
        (K_CG_EVENT_KEY_DOWN, MACOS_VIRTUAL_KEYCODES["p"], flags),
        (K_CG_EVENT_KEY_UP, MACOS_VIRTUAL_KEYCODES["p"], flags),
    ]

    bad_hotkey = backend.hotkey("cmd")
    assert bad_hotkey.ok is False
    assert bad_hotkey.reason == "invalid_hotkey"

    bridge.posted_events.clear()
    res_type = backend.type_text("Hié")
    assert res_type.ok is True
    assert len(bridge.posted_events) == 6
    assert [e.unicode_text for e in bridge.posted_events if e.key_down] == ["H", "i", "é"]


def test_ax_tree_normalization_into_grounding_axnodes() -> None:
    raw_tree = [
        {
            "AXRole": "AXWindow",
            "AXTitle": "Settings",
            "AXPosition": {"x": 100, "y": 50},
            "AXSize": {"width": 800, "height": 600},
            "AXEnabled": True,
            "AXChildren": [
                {
                    "AXRole": "AXButton",
                    "AXTitle": "Save",
                    "AXIdentifier": "btn_save",
                    "AXPosition": {"x": 700, "y": 580},
                    "AXSize": {"width": 80, "height": 32},
                    "AXEnabled": True,
                },
                {
                    "AXRole": "AXButton",
                    "AXDescription": "Disabled Action",
                    "AXEnabled": False,
                },
            ],
        }
    ]
    nodes = normalize_ax_tree(raw_tree, max_depth=4)
    assert len(nodes) == 3
    assert all(isinstance(n, AXNode) for n in nodes)
    assert nodes[0].role == "window"
    assert nodes[0].structural_path == "window[0]"
    assert nodes[0].bbox == (100, 50, 800, 600)
    assert nodes[1].node_id == "btn_save"
    assert nodes[1].role == "button"
    assert nodes[1].name == "Save"
    assert nodes[1].structural_path == "window[0]/button[0]"
    assert nodes[2].name == "Disabled Action"
    assert nodes[2].enabled is False
    assert nodes[2].structural_path == "window[0]/button[1]"

    bridge = FakeMacOSBridge(ax_trusted=True, raw_ax_tree=raw_tree)
    backend = MacOSBackend(bridge=bridge, platform_provider=lambda: "darwin")
    queried = backend.query_ax_tree(max_depth=4)
    assert len(queried) == 3


def test_capture_frame_enforces_hard_privacy_rail_and_black_redaction(tmp_path: Path) -> None:
    # 4x4 bright white PNG
    width, height = 4, 4
    rgb = bytes([255, 255, 255] * (width * height))
    white_png = encode_png_rgb(width, height, rgb)

    bridge = FakeMacOSBridge(
        ax_trusted=True,
        screen_recording=True,
        capture_png=white_png,
    )
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    backend = MacOSBackend(
        bridge=bridge,
        platform_provider=lambda: "darwin",
        repo_root=repo_root,
    )

    # Reject a path outside .ops/captures/ and temp
    outside = Path("D:/public_docs/leak.png") if Path("D:/").exists() else Path("/public/leak.png")
    assert is_private_capture_path(outside, repo_root=repo_root) is False
    rejected = backend.capture_frame(output_path=outside)
    assert rejected.ok is False
    assert rejected.reason == "privacy_rail_violation"
    assert bridge.capture_calls == []

    # Accept .ops/captures/ and apply #000000 redaction to top-left 2x2 region
    private_target = repo_root / ".ops" / "captures" / "test.cul-capture.png"
    res = backend.capture_frame(
        output_path=private_target,
        window_id=77,
        sensitive_regions=[(0, 0, 2, 2)],
    )
    assert res.ok is True
    assert res.width == 4
    assert res.height == 4
    assert res.redacted_regions == ((0, 0, 2, 2),)
    assert bridge.capture_calls == [(private_target, 77)]

    rw, rh, pixels = load_png_rgb(private_target.read_bytes())
    assert (rw, rh) == (4, 4)
    # Top-left pixel (0, 0) must be pure black #000000
    assert tuple(pixels[0:3]) == (0, 0, 0)
    # Bottom-right pixel (3, 3) must remain white
    idx = (3 * 4 + 3) * 3
    assert tuple(pixels[idx : idx + 3]) == (255, 255, 255)


def test_capture_frame_fails_closed_without_screen_recording_permission(tmp_path: Path) -> None:
    bridge = FakeMacOSBridge(ax_trusted=True, screen_recording=False)
    backend = MacOSBackend(
        bridge=bridge,
        platform_provider=lambda: "darwin",
        repo_root=tmp_path,
    )
    res = backend.capture_frame()
    assert res.ok is False
    assert res.reason == "screen_recording_permission_denied"
    assert "Screen Recording" in res.metadata.get("remediation", "")


def test_list_and_focus_windows() -> None:
    bridge = FakeMacOSBridge(
        ax_trusted=True,
        raw_windows=[
            {"window_id": 42, "title": "Terminal", "owner_name": "Terminal", "pid": 1234}
        ],
    )
    backend = MacOSBackend(bridge=bridge, platform_provider=lambda: "darwin")

    windows = backend.list_windows()
    assert len(windows) == 1
    assert windows[0].window_id == 42
    assert windows[0].title == "Terminal"

    focused = backend.focus_window(window_id=42)
    assert focused.ok is True
    missing = backend.focus_window(window_id=999)
    assert missing.ok is False
    assert missing.reason == "window_not_found"
