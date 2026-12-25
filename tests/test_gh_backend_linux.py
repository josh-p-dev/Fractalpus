"""Behavioral tests for the native Linux Ghost Hands backend (Issue #2091)."""

from __future__ import annotations

import hashlib
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cul.backends.linux import (
    BACKEND_NAME,
    PRIVACY_REDACTION_RGB,
    CommandResult,
    LinuxNativeBackend,
    build_capture_command,
    build_click_command,
    build_drag_command,
    build_focus_window_command,
    build_hotkey_command,
    build_scroll_command,
    build_type_text_command,
    collect_atspi_tree,
    detect_linux_session,
    normalize_atspi_node,
    parse_wmctrl_output,
    self_register_backend,
    validate_private_capture_path,
)
from fractalpus.cul.errors import PermissionDeniedError, TerminalUIError
from fractalpus.cul.grounding_cascade import AXNode
from fractalpus.cul.jev_vision_pyramid import encode_png_rgb, load_png_rgb


def _make_which(*available: str):
    allowed = set(available)
    return lambda name: f"/usr/bin/{name}" if name in allowed else None


def _make_solid_png(width: int = 16, height: int = 16, rgb: tuple[int, int, int] = (20, 120, 220)) -> bytes:
    return encode_png_rgb(width, height, bytes(rgb) * (width * height))


class _FakeExtents:
    def __init__(self, x: int, y: int, width: int, height: int) -> None:
        self.x = x
        self.y = y
        self.width = width
        self.height = height


class _FakeStateSet:
    def __init__(self, states: set[str]) -> None:
        self._states = states

    def contains(self, state: Any) -> bool:
        return str(state).lower() in self._states

    def get_states(self) -> list[str]:
        return sorted(self._states)


class _FakeAtspiNode:
    def __init__(
        self,
        role: str,
        name: str,
        *,
        extents: tuple[int, int, int, int] = (10, 20, 100, 40),
        states: set[str] | None = None,
        children: list[_FakeAtspiNode] | None = None,
        description: str = "",
        accessible_id: str = "",
    ) -> None:
        self._role = role
        self._name = name
        self._extents = _FakeExtents(*extents)
        self._state_set = _FakeStateSet(states if states is not None else {"enabled", "sensitive"})
        self._children = list(children or [])
        self._description = description
        self._accessible_id = accessible_id

    def get_role_name(self) -> str:
        return self._role

    def get_name(self) -> str:
        return self._name

    def get_extents(self, _coord_type: int) -> _FakeExtents:
        return self._extents

    def get_state_set(self) -> _FakeStateSet:
        return self._state_set

    def get_child_count(self) -> int:
        return len(self._children)

    def get_child_at_index(self, index: int) -> _FakeAtspiNode:
        return self._children[index]

    def get_description(self) -> str:
        return self._description

    def get_accessible_id(self) -> str:
        return self._accessible_id


# ---------------------------------------------------------------------------
# 1. Honest non-Linux behavior & session auto-detection
# ---------------------------------------------------------------------------


def test_non_linux_reports_unavailable_platform_mismatch() -> None:
    for platform_name in ("win32", "darwin"):
        info = detect_linux_session(
            env={"DISPLAY": ":0"},
            platform_name=platform_name,
            which=_make_which("xdotool", "scrot"),
        )
        assert info.is_linux is False
        assert info.available is False
        assert info.protocol == "unsupported"
        assert info.reason == "platform_mismatch"

        backend = LinuxNativeBackend(session=info)
        with pytest.raises(PermissionDeniedError) as exc_info:
            backend.click(10, 20)
        assert exc_info.value.code == "platform_mismatch"

        with pytest.raises(PermissionDeniedError) as cap_exc:
            backend.capture_screen()
        assert cap_exc.value.code == "platform_mismatch"


def test_wayland_detection_prefers_ydotool_and_fails_closed_without_uinput() -> None:
    env = {"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0"}
    info_denied = detect_linux_session(
        env=env,
        platform_name="linux",
        which=_make_which("ydotool", "grim", "gdbus"),
        path_writable=lambda _p: False,
        atspi_probe=lambda: "gi",
        portal_probe=lambda: True,
        xtest_probe=lambda: False,
    )
    assert info_denied.protocol == "wayland"
    assert info_denied.input_tool == "ydotool"
    assert info_denied.capture_tool == "grim"
    assert info_denied.uinput_writable is False
    assert info_denied.available is False
    assert info_denied.reason == "uinput_permission_denied"

    backend = LinuxNativeBackend(session=info_denied)
    with pytest.raises(PermissionDeniedError) as exc_info:
        backend.click(50, 60)
    assert exc_info.value.code == "uinput_permission_denied"

    info_ok = detect_linux_session(
        env=env,
        platform_name="linux",
        which=_make_which("ydotool", "grim", "swaymsg"),
        path_writable=lambda _p: True,
        atspi_probe=lambda: "dbus",
        portal_probe=lambda: False,
        xtest_probe=lambda: False,
    )
    assert info_ok.available is True
    assert info_ok.reason is None
    assert info_ok.atspi_available is True
    assert info_ok.atspi_backend == "dbus"
    assert info_ok.window_tool == "swaymsg"


def test_wayland_wtype_and_pipewire_portal_fallback() -> None:
    info = detect_linux_session(
        env={"WAYLAND_DISPLAY": "wayland-1"},
        platform_name="linux",
        which=_make_which("wtype", "gdbus"),
        path_writable=lambda _p: False,
        atspi_probe=lambda: None,
        portal_probe=lambda: True,
        xtest_probe=lambda: False,
    )
    assert info.available is True
    assert info.protocol == "wayland"
    assert info.input_tool == "wtype"
    assert info.capture_tool == "pipewire_portal"
    assert info.portal_available is True


def test_x11_detection_and_headless_fail_closed() -> None:
    x11_info = detect_linux_session(
        env={"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"},
        platform_name="linux",
        which=_make_which("xdotool", "scrot", "wmctrl"),
        path_writable=lambda _p: False,
        atspi_probe=lambda: "gi",
        portal_probe=lambda: False,
        xtest_probe=lambda: True,
    )
    assert x11_info.available is True
    assert x11_info.protocol == "x11"
    assert x11_info.input_tool == "xdotool"
    assert x11_info.capture_tool == "scrot"
    assert x11_info.window_tool == "wmctrl"

    headless = detect_linux_session(
        env={},
        platform_name="linux",
        which=_make_which("xdotool", "scrot"),
        path_writable=lambda _p: False,
        atspi_probe=lambda: None,
        portal_probe=lambda: False,
        xtest_probe=lambda: False,
    )
    assert headless.protocol == "headless"
    assert headless.available is False
    assert headless.reason == "missing_display"


# ---------------------------------------------------------------------------
# 2. Actuation parity via injectable runner (X11 & Wayland)
# ---------------------------------------------------------------------------


def test_x11_full_actuation_parity_via_runner() -> None:
    calls: list[tuple[list[str], str | None]] = []

    def fake_runner(cmd: list[str], *, input_text: str | None = None) -> CommandResult:
        calls.append((list(cmd), input_text))
        if cmd[0] == "wmctrl" and "-l" in cmd:
            return CommandResult(
                returncode=0,
                stdout=(
                    "0x04a00003  0 12345  100  200 1280  720 dev-host Terminal - bash\n"
                    "0x04a00007  1 23456    0    0 1920 1080 dev-host Browser\n"
                ),
            )
        return CommandResult(returncode=0)

    backend = LinuxNativeBackend(
        env={"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"},
        platform_name="linux",
        which=_make_which("xdotool", "scrot", "wmctrl"),
        path_writable=lambda _p: False,
        atspi_probe=lambda: "gi",
        portal_probe=lambda: False,
        xtest_probe=lambda: False,
        runner=fake_runner,
    )

    assert backend.click(120, 240).ok is True
    assert backend.double_click(120, 240).ok is True
    assert backend.right_click(120, 240).ok is True
    assert backend.drag(10, 20, 300, 400).ok is True
    assert backend.scroll(100, 200, dx=2, dy=-3).ok is True
    assert backend.type_text("héllo 🌍").ok is True
    assert backend.hotkey("ctrl", "shift", "t").ok is True
    windows = backend.list_windows()
    assert len(windows) == 2
    assert windows[0].window_id == "0x04a00003"
    assert windows[0].title == "Terminal - bash"
    assert windows[0].bbox == (100, 200, 1280, 720)
    assert backend.focus_window(windows[0].window_id).ok is True

    cmds = [c[0] for c in calls]
    assert cmds[0] == ["xdotool", "mousemove", "--sync", "120", "240", "click", "--repeat", "1", "1"]
    assert cmds[1] == ["xdotool", "mousemove", "--sync", "120", "240", "click", "--repeat", "2", "1"]
    assert cmds[2] == ["xdotool", "mousemove", "--sync", "120", "240", "click", "--repeat", "1", "3"]
    assert "mousedown" in cmds[3] and "mouseup" in cmds[3]
    assert cmds[4][:4] == ["xdotool", "mousemove", "--sync", "100"]
    assert cmds[5] == ["xdotool", "type", "--clearmodifiers", "--", "héllo 🌍"]
    assert cmds[6] == ["xdotool", "key", "--clearmodifiers", "ctrl+shift+t"]
    assert cmds[-1] == ["wmctrl", "-i", "-a", "0x04a00003"]


def test_wayland_command_builders_and_dotool_stdin() -> None:
    assert build_click_command("ydotool", 10, 20, button="left", count=1)[0] == [
        "ydotool",
        "mousemove",
        "--absolute",
        "-x",
        "10",
        "-y",
        "20",
        "click",
        "0xC0",
    ]
    dotool_cmd, dotool_in = build_drag_command("dotool", 1, 2, 3, 4, button="left")
    assert dotool_cmd == ["dotool"]
    assert dotool_in == "mouseto 1 2\nbuttondown left\nmouseto 3 4\nbuttonup left\n"

    assert build_scroll_command("ydotool", 0, 0, dx=1, dy=-2)[0] == [
        "ydotool",
        "mousemove",
        "-w",
        "-x",
        "1",
        "-y",
        "-2",
    ]
    assert build_type_text_command("wtype", "café ☕")[0] == ["wtype", "--", "café ☕"]
    assert build_hotkey_command("wtype", ["ctrl", "c"])[0] == [
        "wtype",
        "-M",
        "ctrl",
        "-k",
        "c",
        "-m",
        "ctrl",
    ]
    capture_path = Path("/tmp/.ops/captures/a.png")
    assert build_capture_command("grim", capture_path, region=(1, 2, 30, 40)) == [
        "grim",
        "-g",
        "1,2 30x40",
        str(capture_path),
    ]
    assert build_focus_window_command("swaymsg", "42") == ["swaymsg", "[con_id=42]", "focus"]


def test_runner_errors_map_to_typed_cul_exceptions() -> None:
    def failing_uinput(_cmd: list[str], *, input_text: str | None = None) -> CommandResult:
        return CommandResult(returncode=1, stderr="failed to open /dev/uinput: Permission denied")

    backend = LinuxNativeBackend(
        env={"WAYLAND_DISPLAY": "wayland-0"},
        platform_name="linux",
        which=_make_which("ydotool", "grim"),
        path_writable=lambda _p: True,
        atspi_probe=lambda: None,
        portal_probe=lambda: False,
        xtest_probe=lambda: False,
        runner=failing_uinput,
    )
    with pytest.raises(PermissionDeniedError) as exc_info:
        backend.click(1, 1)
    assert exc_info.value.code == "uinput_permission_denied"

    def failing_other(_cmd: list[str], *, input_text: str | None = None) -> CommandResult:
        return CommandResult(returncode=2, stderr="window not found")

    backend2 = LinuxNativeBackend(
        env={"DISPLAY": ":0"},
        platform_name="linux",
        which=_make_which("xdotool"),
        path_writable=lambda _p: False,
        atspi_probe=lambda: None,
        portal_probe=lambda: False,
        xtest_probe=lambda: False,
        runner=failing_other,
    )
    with pytest.raises(TerminalUIError) as term_exc:
        backend2.click(1, 1)
    assert term_exc.value.code == "actuation_failed"


def test_wayland_sway_window_listing() -> None:
    sway_tree = json.dumps(
        {
            "type": "root",
            "nodes": [
                {
                    "type": "con",
                    "id": 99,
                    "name": "Editor",
                    "pid": 4321,
                    "focused": True,
                    "app_id": "code",
                    "rect": {"x": 0, "y": 24, "width": 1600, "height": 900},
                    "nodes": [],
                    "floating_nodes": [],
                }
            ],
            "floating_nodes": [],
        }
    )
    backend = LinuxNativeBackend(
        env={"WAYLAND_DISPLAY": "wayland-0"},
        platform_name="linux",
        which=_make_which("wtype", "swaymsg"),
        path_writable=lambda _p: False,
        atspi_probe=lambda: None,
        portal_probe=lambda: False,
        xtest_probe=lambda: False,
        runner=lambda cmd, **_kw: CommandResult(0, stdout=sway_tree if cmd[0] == "swaymsg" else ""),
    )
    windows = backend.list_windows()
    assert len(windows) == 1
    assert windows[0].window_id == "99"
    assert windows[0].focused is True
    assert windows[0].protocol == "wayland"


# ---------------------------------------------------------------------------
# 3. AT-SPI2 normalization into AXNode
# ---------------------------------------------------------------------------


def test_atspi_object_and_dict_normalization_and_cycle_guard() -> None:
    child = _FakeAtspiNode(
        "push button",
        "Submit",
        extents=(120, 220, 80, 32),
        states={"enabled", "sensitive"},
        description="Submit form",
        accessible_id="btn-submit",
    )
    disabled_child = _FakeAtspiNode(
        "push button",
        "Cancel",
        extents=(210, 220, 80, 32),
        states={"disabled"},
    )
    root = _FakeAtspiNode("frame", "Dialog", extents=(0, 0, 400, 300), children=[child, disabled_child])
    # Introduce a synthetic cycle to ensure traversal terminates safely.
    root._children.append(root)

    nodes = collect_atspi_tree(root)
    assert len(nodes) == 3
    assert all(isinstance(n, AXNode) for n in nodes)
    assert nodes[1].node_id == "btn-submit"
    assert nodes[1].role == "push button"
    assert nodes[1].name == "Submit"
    assert nodes[1].bbox == (120, 220, 80, 32)
    assert nodes[1].enabled is True
    assert nodes[1].structural_path == "/frame[0]/push button[0]"
    assert nodes[2].enabled is False

    dict_node = normalize_atspi_node(
        {
            "role": "text",
            "name": "Email",
            "extents": {"x": 10, "y": 20, "width": 200, "height": 30},
            "states": ["sensitive"],
        },
        parent_path="/window[0]",
        index=1,
    )
    assert dict_node.bbox == (10, 20, 200, 30)
    assert dict_node.enabled is True
    assert dict_node.structural_path == "/window[0]/text[1]"
    assert dict_node.metadata["backend"] == "at-spi2"


# ---------------------------------------------------------------------------
# 4. Hard Privacy Rail & #000000 sensitive-region redaction
# ---------------------------------------------------------------------------


def test_privacy_rail_blocks_paths_outside_private_captures(tmp_path: Path) -> None:
    outside = tmp_path / "public_leak.png"
    with pytest.raises(PermissionDeniedError) as exc_info:
        validate_private_capture_path(outside)
    assert exc_info.value.code == "privacy_rail_violation"

    escape = tmp_path / ".ops" / "captures" / ".." / ".." / "escaped.png"
    with pytest.raises(PermissionDeniedError) as esc_exc:
        validate_private_capture_path(escape, allowed_root=tmp_path)
    assert esc_exc.value.code == "privacy_rail_violation"

    allowed = tmp_path / ".ops" / "captures" / "ok.png"
    resolved = validate_private_capture_path(allowed, allowed_root=tmp_path)
    assert resolved == allowed.resolve()


def test_capture_screen_enforces_privacy_rail_and_black_redaction(tmp_path: Path) -> None:
    source_png = _make_solid_png(16, 16, (25, 130, 240))

    def fake_capture_runner(cmd: list[str], *, input_text: str | None = None) -> CommandResult:
        out_path = Path(cmd[-1])
        out_path.write_bytes(source_png)
        return CommandResult(returncode=0)

    backend = LinuxNativeBackend(
        env={"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0"},
        platform_name="linux",
        which=_make_which("wtype", "grim"),
        path_writable=lambda _p: False,
        atspi_probe=lambda: None,
        portal_probe=lambda: False,
        xtest_probe=lambda: False,
        runner=fake_capture_runner,
        capture_root=tmp_path,
    )

    result = backend.capture_screen(sensitive_regions=((2, 2, 4, 4),))
    assert result.is_private is True
    assert ".ops" in result.path.parts and "captures" in result.path.parts
    assert result.redacted_regions_count == 1
    assert result.sha256 == hashlib.sha256(result.path.read_bytes()).hexdigest()

    width, height, rgb = load_png_rgb(result.path, force_stdlib=True)
    assert (width, height) == (16, 16)
    # Inside redacted region (3, 3) must be solid #000000
    inside_idx = (3 * width + 3) * 3
    assert tuple(rgb[inside_idx : inside_idx + 3]) == PRIVACY_REDACTION_RGB
    # Outside redacted region (12, 12) stays original color
    outside_idx = (12 * width + 12) * 3
    assert tuple(rgb[outside_idx : outside_idx + 3]) == (25, 130, 240)


def test_parse_wmctrl_ignores_malformed_lines() -> None:
    sample = "not a valid line\n0x00123456 -1 999 0 0 800 600 host Dock\n"
    wins = parse_wmctrl_output(sample)
    assert len(wins) == 1
    assert wins[0].desktop == -1
    assert wins[0].title == "Dock"


def test_self_register_backend_handles_registry_module(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_pkg = types.ModuleType("fractalpus.cul.backends")
    registry: dict[str, Any] = {}
    fake_pkg.BACKEND_REGISTRY = registry  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.cul.backends", fake_pkg)

    assert self_register_backend() is True
    assert registry[BACKEND_NAME] is LinuxNativeBackend
