"""Cross-platform Ghost Hands native CUL backend tests (WN3-08).

Covers Windows, Linux (AT-SPI2 / Wayland / X11), and macOS (AXUIElement /
screencapture / TCC / Retina HiDPI) backends, fail-closed safety rails,
and real CLI end-to-end execution with isolated octopus-ledger verification.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.ghost_hands.backends import (
    GhostHandsPlatformBackend,
    LinuxAtSpiWaylandBackend,
    MacOsAxScreenCaptureBackend,
    SubprocessResult,
    WindowsNativePlatformBackend,
    detect_platform,
    get_platform_backend,
    invoke_runner_safe,
    probe_all_backends,
)
from fractalpus.ghost_hands.backends.linux_atspi_wayland import (
    build_actuation_command,
    build_atspi_probe_command,
    build_capture_command,
    parse_atspi_tree,
    parse_xrandr_monitors,
)
from fractalpus.ghost_hands.backends.macos_ax_screencapture import (
    TccPreflightReport,
    backing_pixels_to_points,
    build_ax_jxa_command,
    build_cgevent_action_plan,
    build_screencapture_command,
    parse_ax_hierarchy,
    points_to_backing_pixels,
)
from fractalpus.ghost_hands.errors import (
    AuthGateError,
    KillSwitchError,
    PermissionDeniedError,
)
from fractalpus.ghost_hands.gta1_grounding_judge import MonitorDpiGeometry, RoiNormMilli
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError

REPO_ROOT = Path(__file__).resolve().parent.parent


def _no_tools(_name: str) -> str | None:
    return None


def _make_which(available: set[str]):
    def _which(name: str) -> str | None:
        return f"stub:{name}" if name in available else None

    return _which


def _read_ledger_jsonl_entries(ops_dir: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    if not ops_dir.exists():
        return entries
    for path in sorted(ops_dir.rglob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                entries.append(obj)
    return entries


def _make_cli_env(ops_dir: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["FRACTALPUS_OPS_DIR"] = str(ops_dir)
    env["PYTHONPATH"] = str(REPO_ROOT)
    return env


def _assert_contract_and_effect(payload: dict[str, Any], *, expect_effective: bool | None = None) -> None:
    contract = payload["decision_contract"]
    effect = payload["decision_effect"]
    assert contract["schema_version"] == "DecisionContractV1"
    assert contract["producer_id"]
    assert contract["identified_consumer"]
    assert contract["activation_mechanism"]
    assert effect["schema_version"] == "DecisionEffectV1"
    assert effect["producer_id"]
    assert effect["claimed_state"] in ("EFFECTIVE", "INVOKED")
    expected_state = "EFFECTIVE" if effect["behavioral_delta"]["changed"] else "INVOKED"
    assert effect["claimed_state"] == expected_state
    if expect_effective is not None:
        assert effect["behavioral_delta"]["changed"] is expect_effective


def _make_isolated_backends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    kill_switch = tmp_path / "ops" / "ghost_hands_kill_switch"
    fake_repo = tmp_path / "fake_repo"
    (fake_repo / ".git").mkdir(parents=True, exist_ok=True)
    common = dict(
        which_fn=_make_which({"gdbus", "grim", "ydotool", "wtype", "xdotool", "import", "Xvfb", "weston", "screencapture", "osascript", "ghost_hands_cli"}),
        kill_switch_path=kill_switch,
        repo_root=fake_repo,
        ops_dir=ops_dir,
    )
    win = WindowsNativePlatformBackend(platform_override="win32", **common)
    lin = LinuxAtSpiWaylandBackend(env={"WAYLAND_DISPLAY": "wayland-0"}, platform_override="linux", **common)
    mac = MacOsAxScreenCaptureBackend(
        platform_override="darwin",
        macos_version="14.5",
        tcc_probe_fn=lambda: {"accessibility_trusted": True, "screen_capture_allowed": True},
        **common,
    )
    return win, lin, mac, kill_switch, fake_repo, ops_dir


# ---------------------------------------------------------------------------
# 1-3. Protocol parity, platform detection, router & probe_all_backends
# ---------------------------------------------------------------------------


def test_protocol_parity_all_three_backends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    win, lin, mac, _, _, _ = _make_isolated_backends(tmp_path, monkeypatch)
    for backend, expected_platform in ((win, "windows"), (lin, "linux"), (mac, "macos")):
        assert isinstance(backend, GhostHandsPlatformBackend)
        assert backend.platform == expected_platform
        assert backend.backend_name


def test_detect_platform_aliases_and_invalid_override() -> None:
    assert detect_platform("win32") == "windows"
    assert detect_platform("windows") == "windows"
    assert detect_platform("darwin") == "macos"
    assert detect_platform("macos") == "macos"
    assert detect_platform("linux") == "linux"
    with pytest.raises(ValueError):
        detect_platform("beos_9000")


def test_get_platform_backend_routing_and_probe_all_backends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    kill_switch = ops_dir / "ghost_hands_kill_switch"
    win_b = get_platform_backend(platform_override="win32", which_fn=_no_tools, kill_switch_path=kill_switch, ops_dir=ops_dir)
    lin_b = get_platform_backend(platform_override="linux", env={"DISPLAY": ":0"}, which_fn=_no_tools, kill_switch_path=kill_switch, ops_dir=ops_dir)
    mac_b = get_platform_backend(platform_override="darwin", which_fn=_no_tools, kill_switch_path=kill_switch, ops_dir=ops_dir)
    assert isinstance(win_b, WindowsNativePlatformBackend)
    assert isinstance(lin_b, LinuxAtSpiWaylandBackend)
    assert isinstance(mac_b, MacOsAxScreenCaptureBackend)

    reports = probe_all_backends(which_fn=_no_tools, kill_switch_path=kill_switch, ops_dir=ops_dir)
    assert {"windows", "linux", "macos"}.issubset(reports)
    for name, report in reports.items():
        assert report.platform == name
        assert report.to_dict()["platform"] == name


# ---------------------------------------------------------------------------
# 4-7. DPI / Retina scaling and multi-monitor ROI math
# ---------------------------------------------------------------------------


def test_linux_wayland_fractional_dpi_roi_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, lin, _, _, _, _ = _make_isolated_backends(tmp_path, monkeypatch)
    for scale in (1.25, 1.5, 2.0):
        mon = MonitorDpiGeometry(
            monitor_id=f"wl-{scale}",
            origin_x=0,
            origin_y=0,
            width_px=2560,
            height_px=1440,
            dpi_scale=scale,
        )
        phys_box = (320, 180, 640, 360)
        roi_phys = lin.normalize_roi_milli(phys_box, mon, space="physical", box_format="xywh")
        assert isinstance(roi_phys, RoiNormMilli)
        back_phys = lin.denormalize_roi_milli(roi_phys, mon, space="physical", box_format="xywh")
        for got, exp in zip(back_phys, phys_box):
            assert abs(got - exp) <= 4

        log_box = (round(phys_box[0] / scale), round(phys_box[1] / scale), round(phys_box[2] / scale), round(phys_box[3] / scale))
        roi_log = lin.normalize_roi_milli(log_box, mon, space="logical", box_format="xywh")
        back_log = lin.denormalize_roi_milli(roi_log, mon, space="logical", box_format="xywh")
        for got, exp in zip(back_log, log_box):
            assert abs(got - exp) <= 4
        assert abs(roi_phys.x0 - roi_log.x0) <= 3
        assert abs(roi_phys.y0 - roi_log.y0) <= 3


def test_linux_x11_multi_monitor_nonzero_origin_roi_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    lin = LinuxAtSpiWaylandBackend(env={"DISPLAY": ":0"}, which_fn=_no_tools, kill_switch_path=ops_dir / "ghost_hands_kill_switch", ops_dir=ops_dir)
    secondary = MonitorDpiGeometry(
        monitor_id="HDMI-1",
        origin_x=2560,
        origin_y=120,
        width_px=1920,
        height_px=1080,
        dpi_scale=1.0,
    )
    box = (2560 + 480, 120 + 270, 960, 540)
    roi = lin.normalize_roi_milli(box, secondary, space="physical", box_format="xywh")
    assert abs(roi.x0 - 250) <= 1
    assert abs(roi.y0 - 250) <= 1
    assert abs(roi.x1 - 750) <= 1
    assert abs(roi.y1 - 750) <= 1
    restored = lin.denormalize_roi_milli(roi, secondary, space="physical", box_format="xywh")
    for got, exp in zip(restored, box):
        assert abs(got - exp) <= 3


def test_parse_xrandr_monitors_primary_and_secondary_origins() -> None:
    sample = "\n".join([
        "Screen 0: minimum 8 x 8, current 4480 x 1440, maximum 32767 x 32767",
        "DP-1 connected primary 2560x1440+0+0 (normal left inverted right x axis y axis) 597mm x 336mm",
        "HDMI-1 connected 1920x1080+2560+180 (normal left inverted right x axis y axis) 527mm x 296mm",
        "DP-2 disconnected (normal left inverted right x axis y axis)",
    ])
    monitors = parse_xrandr_monitors(sample, scale_overrides={"DP-1": 1.25})
    assert [m.monitor_id for m in monitors] == ["DP-1", "HDMI-1"]
    assert monitors[0].width_px == 2560
    assert monitors[0].height_px == 1440
    assert monitors[0].origin_x == 0
    assert monitors[0].origin_y == 0
    assert monitors[0].dpi_scale == 1.25
    assert monitors[1].origin_x == 2560
    assert monitors[1].origin_y == 180
    assert monitors[1].dpi_scale == 1.0


def test_macos_retina_points_backing_pixels_round_trip_2x_3x() -> None:
    for scale in (2.0, 3.0):
        pt_pair = (120, 240)
        px_pair = points_to_backing_pixels(pt_pair, scale)
        assert px_pair == (int(round(120 * scale)), int(round(240 * scale)))
        assert backing_pixels_to_points(px_pair, scale) == pt_pair

        pt_box = (50, 75, 400, 200)
        px_box = points_to_backing_pixels(pt_box, scale)
        assert px_box == (int(round(50 * scale)), int(round(75 * scale)), int(round(400 * scale)), int(round(200 * scale)))
        assert backing_pixels_to_points(px_box, scale) == pt_box


@pytest.mark.parametrize("bad_scale", [0, -1, -2.5, math.nan, math.inf])
def test_macos_retina_invalid_backing_scale_raises(bad_scale: float) -> None:
    with pytest.raises(ValueError):
        points_to_backing_pixels((10, 20), bad_scale)
    with pytest.raises(ValueError):
        backing_pixels_to_points((10, 20, 30, 40), bad_scale)


def test_macos_retina_multi_display_roi_consistency_points_vs_backing_px(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, mac, _, _, _ = _make_isolated_backends(tmp_path, monkeypatch)
    for scale in (2.0, 3.0):
        mon = MonitorDpiGeometry(
            monitor_id=f"retina-{scale}",
            origin_x=int(1440 * scale),
            origin_y=0,
            width_px=int(1440 * scale),
            height_px=int(900 * scale),
            dpi_scale=scale,
        )
        logical_box = (1440 + 360, 225, 720, 450)
        backing_box = points_to_backing_pixels(logical_box, scale)
        roi_logical = mac.normalize_roi_milli(logical_box, mon, space="logical", box_format="xywh")
        roi_physical = mac.normalize_roi_milli(backing_box, mon, space="physical", box_format="xywh")
        assert roi_logical == roi_physical
        assert roi_physical.x0 == 250
        assert roi_physical.y0 == 250
        assert roi_physical.x1 == 750
        assert roi_physical.y1 == 750


# ---------------------------------------------------------------------------
# 8-11. Linux AT-SPI2, Wayland/X11 probes, capture/actuation, isolated sessions
# ---------------------------------------------------------------------------


def test_linux_parse_atspi_tree_json_with_roi_norm_milli() -> None:
    mon = MonitorDpiGeometry(monitor_id="DP-1", origin_x=0, origin_y=0, width_px=1000, height_px=1000, dpi_scale=1.0)
    raw = json.dumps({
        "nodes": [
            {
                "id": "node-1",
                "role": "push button",
                "name": "Submit",
                "extents": [100, 200, 300, 100],
                "enabled": True,
                "focused": True,
                "pid": 4242,
            }
        ]
    })
    snap = parse_atspi_tree(raw, monitor=mon, root_name="dialog")
    assert snap.platform == "linux"
    assert snap.root_name == "dialog"
    assert snap.nodes[0].role == "push button"
    assert snap.nodes[0].name == "Submit"
    assert snap.nodes[0].focused is True
    assert snap.nodes[0].pid == 4242
    assert snap.nodes[0].roi_norm_milli == RoiNormMilli(100, 200, 400, 300)


def test_linux_parse_atspi_tree_textual_gdbus_output() -> None:
    mon = MonitorDpiGeometry(monitor_id="DP-1", origin_x=0, origin_y=0, width_px=1000, height_px=500, dpi_scale=1.0)
    raw = 'node=/org/a11y/atspi/accessible/1 role=push button name="Save" extents=(100,50,200,100) enabled=true focused=false pid=777'
    snap = parse_atspi_tree(raw, monitor=mon)
    node = snap.nodes[0]
    assert node.node_id == "/org/a11y/atspi/accessible/1"
    assert node.role == "push button"
    assert node.name == "Save"
    assert node.bounds_px == (100, 50, 200, 100)
    assert node.enabled is True
    assert node.focused is False
    assert node.pid == 777
    assert node.roi_norm_milli == RoiNormMilli(100, 100, 300, 300)


def test_linux_inspect_accessibility_tree_via_injected_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    calls: list[list[str]] = []

    def _runner(argv):
        calls.append(list(argv))
        if "GetAddress" in " ".join(argv):
            return SubprocessResult(returncode=0, stdout="('unix:path=/tmp/atspi-bus',)")
        return SubprocessResult(
            returncode=0,
            stdout=json.dumps([{"id": "n1", "role": "entry", "name": "Search", "bounds": [20, 40, 200, 30]}]),
        )

    lin = LinuxAtSpiWaylandBackend(
        env={"WAYLAND_DISPLAY": "wayland-0"},
        which_fn=_make_which({"gdbus", "grim"}),
        runner_fn=_runner,
        kill_switch_path=ops_dir / "ghost_hands_kill_switch",
        ops_dir=ops_dir,
        platform_override="linux",
    )
    addr_snap = lin.inspect_accessibility_tree()
    assert calls and calls[0][0] == "gdbus"
    assert addr_snap.raw_format == "address_only"
    assert addr_snap.nodes == ()

    node_snap = lin.inspect_accessibility_tree(target="/org/a11y/atspi/accessible/root")
    assert node_snap.nodes[0].name == "Search"


def test_linux_wayland_session_and_pipewire_portal_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    def _runner(argv):
        if "introspect" in argv and "org.freedesktop.portal.Desktop" in argv:
            return SubprocessResult(returncode=0, stdout="interface org.freedesktop.portal.ScreenCast {}")
        return SubprocessResult(returncode=0, stdout="")

    lin = LinuxAtSpiWaylandBackend(
        env={"WAYLAND_DISPLAY": "wayland-0", "XDG_SESSION_TYPE": "wayland"},
        which_fn=_make_which({"gdbus", "ydotool", "weston"}),
        runner_fn=_runner,
        kill_switch_path=ops_dir / "ghost_hands_kill_switch",
        ops_dir=ops_dir,
        platform_override="linux",
    )
    report = lin.probe_capabilities()
    assert report.display_server == "wayland"
    assert report.tools["pipewire_screencast"] is True
    assert report.metadata["pipewire_screencast"] is True
    assert report.capture_available is True
    assert report.actuation_available is True
    assert report.isolated_session_available is True


def test_linux_x11_session_probe_detects_display_and_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    lin = LinuxAtSpiWaylandBackend(
        env={"DISPLAY": ":1", "XDG_SESSION_TYPE": "x11"},
        which_fn=_make_which({"busctl", "import", "xdotool", "Xvfb"}),
        kill_switch_path=ops_dir / "ghost_hands_kill_switch",
        ops_dir=ops_dir,
        platform_override="linux",
    )
    report = lin.probe_capabilities()
    assert report.display_server == "x11"
    assert report.accessibility_available is True
    assert report.capture_available is True
    assert report.actuation_available is True
    assert report.isolated_session_available is True


def test_linux_headless_fallback_and_capture_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    lin = LinuxAtSpiWaylandBackend(
        env={},
        which_fn=_no_tools,
        kill_switch_path=ops_dir / "ghost_hands_kill_switch",
        ops_dir=ops_dir,
        platform_override="linux",
    )
    assert lin.probe_capabilities().display_server == "headless"

    strat_grim, cmd_grim = build_capture_command("out.png", display_server="wayland", geometry=(10, 20, 300, 200))
    assert "grim" in strat_grim
    assert cmd_grim[0] == "grim"
    assert "-g" in cmd_grim

    strat_portal, cmd_portal = build_capture_command("out.png", display_server="wayland", use_portal=True)
    assert "portal" in strat_portal.lower() or "pipewire" in strat_portal.lower()
    assert "org.freedesktop.portal.ScreenCast.CreateSession" in " ".join(cmd_portal)

    strat_x11, cmd_x11 = build_capture_command("out.png", display_server="x11", window_id="0x1234")
    assert strat_x11
    assert cmd_x11[0] == "import"
    assert "-window" in cmd_x11

    with pytest.raises(ValueError):
        build_capture_command("out.png", display_server="wayland", geometry=(0, 0, 0, 100))
    with pytest.raises(ValueError):
        build_capture_command("out.png", display_server="x11", geometry=(0, 0, 100, -5))


def test_linux_actuation_command_builders_wayland_and_x11() -> None:
    wl_click = build_actuation_command("left_click", display_server="wayland", x=100, y=200, which_map={"ydotool": True})
    assert wl_click[0] == "ydotool"
    assert "100" in wl_click and "200" in wl_click

    wl_type = build_actuation_command("type_text", display_server="wayland", text="hello", which_map={"wtype": True})
    assert wl_type[0] == "wtype"
    assert "hello" in wl_type

    x11_click = build_actuation_command("left_click", display_server="x11", x=50, y=60)
    assert x11_click[0] == "xdotool"
    assert "50" in x11_click and "60" in x11_click

    x11_type = build_actuation_command("type_text", display_server="x11", text="world")
    assert x11_type[0] == "xdotool"
    assert "world" in x11_type


def test_linux_plan_isolated_session_xvfb_and_weston(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    x11_lin = LinuxAtSpiWaylandBackend(
        env={"DISPLAY": ":0"},
        which_fn=_make_which({"Xvfb"}),
        kill_switch_path=ops_dir / "ghost_hands_kill_switch",
        ops_dir=ops_dir,
        platform_override="linux",
    )
    xvfb_plan = x11_lin.plan_isolated_session(display_id=":99", width_px=1280, height_px=720)
    assert xvfb_plan.command[0] == "Xvfb"
    assert ":99" in xvfb_plan.command
    assert xvfb_plan.env_overrides["DISPLAY"] == ":99"
    assert xvfb_plan.available is True

    wl_lin = LinuxAtSpiWaylandBackend(
        env={"WAYLAND_DISPLAY": "wayland-0"},
        which_fn=_make_which({"weston"}),
        kill_switch_path=ops_dir / "ghost_hands_kill_switch",
        ops_dir=ops_dir,
        platform_override="linux",
    )
    weston_plan = wl_lin.plan_isolated_session(width_px=1920, height_px=1080)
    assert weston_plan.command[0] == "weston"
    assert "--backend=headless" in weston_plan.command
    assert "WAYLAND_DISPLAY" in weston_plan.env_overrides
    assert weston_plan.available is True


# ---------------------------------------------------------------------------
# 12-14. macOS AXUIElement, TCC preflight, screencapture, JXA escaping
# ---------------------------------------------------------------------------


def test_macos_parse_ax_hierarchy_json_with_retina_scale() -> None:
    mon = MonitorDpiGeometry(monitor_id="main", origin_x=0, origin_y=0, width_px=2000, height_px=1000, dpi_scale=2.0)
    raw = json.dumps([
        {
            "AXRole": "AXButton",
            "AXTitle": "Continue",
            "AXPosition": {"x": 100, "y": 100},
            "AXSize": {"width": 200, "height": 50},
            "AXEnabled": True,
            "AXFocused": True,
            "pid": 999,
        }
    ])
    snap = parse_ax_hierarchy(raw, monitor=mon, backing_scale=2.0)
    assert snap.platform == "macos"
    node = snap.nodes[0]
    assert node.role == "AXButton"
    assert node.name == "Continue"
    assert node.bounds_px == (200, 200, 400, 100)
    assert node.enabled is True
    assert node.focused is True
    assert node.roi_norm_milli == RoiNormMilli(100, 200, 300, 300)


def test_macos_parse_ax_hierarchy_textual_dump_with_retina_scale() -> None:
    mon = MonitorDpiGeometry(monitor_id="main", origin_x=0, origin_y=0, width_px=2000, height_px=2000, dpi_scale=2.0)
    raw = 'AXButton title="OK" position=(100,200) size=(80,30) enabled=true focused=false'
    snap = parse_ax_hierarchy(raw, monitor=mon, backing_scale=2.0)
    node = snap.nodes[0]
    assert node.role == "AXButton"
    assert node.name == "OK"
    assert node.bounds_px == (200, 400, 160, 60)
    assert node.enabled is True
    assert node.focused is False
    assert node.roi_norm_milli == RoiNormMilli(100, 200, 180, 230)


def test_macos_tcc_preflight_non_darwin_ci_skip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    mac = MacOsAxScreenCaptureBackend(
        platform_override="win32",
        which_fn=_no_tools,
        kill_switch_path=ops_dir / "ghost_hands_kill_switch",
        ops_dir=ops_dir,
    )
    report = mac.tcc_preflight()
    assert isinstance(report, TccPreflightReport)
    assert report.is_darwin is False
    assert report.method == "non_darwin_skipped"
    assert report.all_granted is False


def test_macos_tcc_preflight_all_granted_and_missing_hints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    granted = MacOsAxScreenCaptureBackend(
        platform_override="darwin",
        tcc_probe_fn=lambda: {"accessibility_trusted": True, "screen_capture_allowed": True},
        kill_switch_path=ops_dir / "ghost_hands_kill_switch",
        ops_dir=ops_dir,
    ).tcc_preflight()
    assert granted.all_granted is True
    assert granted.method == "injected_probe"

    missing_ax = MacOsAxScreenCaptureBackend(
        platform_override="darwin",
        tcc_probe_fn=lambda: {"accessibility_trusted": False, "screen_capture_allowed": True},
        kill_switch_path=ops_dir / "ghost_hands_kill_switch",
        ops_dir=ops_dir,
    ).tcc_preflight()
    assert missing_ax.all_granted is False
    assert any("Accessibility" in h for h in missing_ax.remediation_hints)

    missing_sr = MacOsAxScreenCaptureBackend(
        platform_override="darwin",
        tcc_probe_fn=lambda: {"accessibility_trusted": True, "screen_capture_allowed": False},
        kill_switch_path=ops_dir / "ghost_hands_kill_switch",
        ops_dir=ops_dir,
    ).tcc_preflight()
    assert missing_sr.all_granted is False
    assert any("Screen Recording" in h for h in missing_sr.remediation_hints)


def test_macos_build_screencapture_command_window_region_and_validation() -> None:
    cmd_win = build_screencapture_command("shot.png", cg_window_id=4242, silent=True, include_shadow=False)
    assert cmd_win[0] == "screencapture"
    assert "-x" in cmd_win
    assert "-o" in cmd_win
    assert "-l" in cmd_win
    assert "4242" in cmd_win
    assert cmd_win[-1] == "shot.png"

    cmd_reg = build_screencapture_command("reg.png", region=(10, 20, 300, 200))
    assert "-R" in cmd_reg
    assert "10,20,300,200" in cmd_reg

    with pytest.raises(ValueError):
        build_screencapture_command("bad.png", cg_window_id=0)
    with pytest.raises(ValueError):
        build_screencapture_command("bad.png", cg_window_id=-10)
    with pytest.raises(ValueError):
        build_screencapture_command("bad.png", cg_window_id=True)  # type: ignore[arg-type]


def test_macos_build_ax_jxa_command_escapes_js_string() -> None:
    adversarial = 'Finder"); doShellScript("id"); //'
    cmd = build_ax_jxa_command(adversarial)
    assert cmd[:4] == ("osascript", "-l", "JavaScript", "-e")
    script = cmd[4]
    assert "attr(w, 'AXEnabled')" in script
    assert "attr(w, 'AXFocused')" in script
    assert "AXEnabled: true" not in script
    assert "AXFocused: true" not in script
    assert json.dumps(adversarial) in script

    pid_cmd = build_ax_jxa_command(4321)
    assert "unixId: 4321" in pid_cmd[4]


# ---------------------------------------------------------------------------
# 15-18. Fail-closed Tier-B/A, kill switch, Hard Privacy Rail
# ---------------------------------------------------------------------------


def test_fail_closed_tier_b_payment_checkout_blocked_all_platforms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    win, lin, mac, _, _, _ = _make_isolated_backends(tmp_path, monkeypatch)
    for backend in (win, lin, mac):
        with pytest.raises(PermissionDeniedError):
            backend.perform_action("checkout_pay", target="stripe_checkout", surface="desktop")


def test_fail_closed_tier_b_external_send_email_and_delete_prod_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    win, lin, mac, _, _, _ = _make_isolated_backends(tmp_path, monkeypatch)
    for backend in (win, lin, mac):
        with pytest.raises(PermissionDeniedError):
            backend.perform_action("send_email", target="recipient", surface="desktop")
        with pytest.raises(PermissionDeniedError):
            backend.perform_action("delete_prod", target="production_db", surface="desktop")


def test_fail_closed_tier_b_login_captcha_raises_auth_gate_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    win, lin, mac, _, _, _ = _make_isolated_backends(tmp_path, monkeypatch)
    for backend in (win, lin, mac):
        with pytest.raises(AuthGateError):
            backend.perform_action("solve_captcha", target="login_gate", surface="desktop")


def test_tier_a_allowed_on_isolated_desktop_and_unarmed_foreground_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    win, lin, mac, _, _, _ = _make_isolated_backends(tmp_path, monkeypatch)
    for backend in (win, lin, mac):
        click = backend.perform_action("left_click", x=100, y=100, surface="desktop", execute=False)
        assert click.allowed is True
        typed = backend.perform_action("type_text", text="ping", surface="desktop", execute=False)
        assert typed.allowed is True
        shot = backend.perform_action("screenshot", surface="desktop", execute=False)
        assert shot.allowed is True
        assert shot.ok is False and shot.dispatched is False and shot.command == ()
        with pytest.raises(PermissionDeniedError):
            backend.perform_action(
                "left_click",
                x=100,
                y=100,
                surface="foreground_copilot",
                arm_foreground_copilot=False,
            )


def test_fail_closed_kill_switch_blocks_all_ops_all_platforms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    win, lin, mac, kill_switch, _, _ = _make_isolated_backends(tmp_path, monkeypatch)
    assert win._policy.kill_switch_path == kill_switch
    assert lin.policy.kill_switch_path == kill_switch
    assert mac.policy.kill_switch_path == kill_switch
    kill_switch.parent.mkdir(parents=True, exist_ok=True)
    kill_switch.write_text("engaged", encoding="utf-8")
    ext_shot = tmp_path / "external_captures" / "shot.cul-capture.png"
    for backend in (win, lin, mac):
        with pytest.raises(KillSwitchError):
            backend.capture_screen(ext_shot, execute=False)
        with pytest.raises(KillSwitchError):
            backend.perform_action("left_click", x=10, y=10, execute=False)
        with pytest.raises(KillSwitchError):
            backend.inspect_accessibility_tree()
        with pytest.raises(KillSwitchError):
            backend.self_test()


def test_privacy_rail_rejects_fake_git_repo_and_traversal_all_platforms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    win, lin, mac, _, fake_repo, _ = _make_isolated_backends(tmp_path, monkeypatch)
    inside_repo = fake_repo / "shot.cul-capture.png"
    traversal_path = str(tmp_path / "external_captures" / ".." / "escape.cul-capture.png")
    for backend in (win, lin, mac):
        with pytest.raises(PrivatePathViolationError):
            backend.capture_screen(inside_repo, execute=False)
        with pytest.raises(PrivatePathViolationError):
            backend.capture_screen(traversal_path, execute=False)


def test_privacy_rail_accepts_external_temp_capture_path_linux_and_macos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, lin, mac, _, _, _ = _make_isolated_backends(tmp_path, monkeypatch)
    ext_dir = tmp_path / "external_captures"
    ext_dir.mkdir(parents=True, exist_ok=True)
    ext_shot = ext_dir / "shot.cul-capture.png"
    for backend in (lin, mac):
        receipt = backend.capture_screen(ext_shot, execute=False)
        assert receipt.ok is False
        assert receipt.dry_run is True
        assert receipt.error == "NOT_IMPLEMENTED_ON_OS"
        assert receipt.output_path is not None


# ---------------------------------------------------------------------------
# 19. Astra Pass-1 & Verifier Regression Tests (P0/P1/P2)
# ---------------------------------------------------------------------------


def test_p0_macos_screenshot_rejects_text_and_never_sends_keystroke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, mac, _, _, _ = _make_isolated_backends(tmp_path, monkeypatch)
    called: list[list[str]] = []
    mac._runner_fn = lambda argv: (called.append(list(argv)) or SubprocessResult(0, "", ""))
    with pytest.raises(ValueError):
        mac.perform_action("screenshot", text="ping", execute=True)
    assert called == []
    with pytest.raises(ValueError):
        build_cgevent_action_plan("screenshot", text="ping")


def test_p1_macos_pointer_stubs_fail_closed_and_key_chord_keeps_modifiers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, mac, _, _, _ = _make_isolated_backends(tmp_path, monkeypatch)
    called: list[list[str]] = []
    mac._runner_fn = lambda argv: (called.append(list(argv)) or SubprocessResult(0, "", ""))
    click_res = mac.perform_action("left_click", x=10, y=20, execute=True)
    drag_res = mac.perform_action("drag", x=10, y=20, execute=True)
    assert click_res.ok is False and click_res.dispatched is False and click_res.command == ()
    assert drag_res.ok is False and drag_res.dispatched is False and drag_res.command == ()
    assert called == []

    chord_plan = build_cgevent_action_plan("key_chord", keys=["cmd", "c"])
    assert chord_plan["supported_jxa"] is True
    assert "command down" in chord_plan["jxa_argv"][4]

    ret_plan = build_cgevent_action_plan("key_chord", keys=["cmd", "Return"])
    assert "keyCode(36" in ret_plan["jxa_argv"][4]
    assert "command down" in ret_plan["jxa_argv"][4]


def test_p1_invoke_runner_safe_missing_returncode_fails_closed_and_forwards_env() -> None:
    res_map = invoke_runner_safe(["echo", "x"], runner_fn=lambda argv: {})
    assert res_map.returncode != 0
    res_bool = invoke_runner_safe(["echo", "x"], runner_fn=lambda argv: {"returncode": True})
    assert res_bool.returncode != 0

    probe = invoke_runner_safe(
        [sys.executable, "-c", "import os; print(os.environ.get('WN308_TEST_ENV', ''))"],
        env={**os.environ, "WN308_TEST_ENV": "propagated_ok"},
    )
    assert probe.returncode == 0
    assert probe.stdout.strip() == "propagated_ok"


def test_p1_linux_drag_sequence_and_capture_artifact_verification(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    wl_drag = build_actuation_command("drag", display_server="wayland", x=10, y=20, to_x=100, to_y=200)
    assert "0x40" in wl_drag and "0x80" in wl_drag and "100" in wl_drag and "200" in wl_drag
    x11_drag = build_actuation_command("drag", display_server="x11", x=10, y=20, to_x=100, to_y=200)
    assert "mousedown" in x11_drag and "mouseup" in x11_drag and "--" in x11_drag

    ext_dir = tmp_path / "external_captures"
    ext_dir.mkdir(parents=True, exist_ok=True)
    ext_shot = ext_dir / "cap.cul-capture.png"

    # PipeWire CreateSession-only fails closed on execute=True
    lin_portal = LinuxAtSpiWaylandBackend(
        env={"WAYLAND_DISPLAY": "wayland-0"},
        which_fn=_make_which({"gdbus"}),
        runner_fn=lambda argv: SubprocessResult(0, "interface org.freedesktop.portal.ScreenCast {}"),
        kill_switch_path=ops_dir / "ghost_hands_kill_switch",
        ops_dir=ops_dir,
        platform_override="linux",
    )
    portal_res = lin_portal.capture_screen(ext_shot, execute=True)
    assert portal_res.ok is False

    # Wayland window_id rejected instead of widening capture scope
    lin_wl = LinuxAtSpiWaylandBackend(
        env={"WAYLAND_DISPLAY": "wayland-0"},
        which_fn=_make_which({"grim"}),
        runner_fn=lambda argv: SubprocessResult(0, ""),
        kill_switch_path=ops_dir / "ghost_hands_kill_switch",
        ops_dir=ops_dir,
        platform_override="linux",
    )
    with pytest.raises(ValueError):
        lin_wl.capture_screen(ext_shot, window_id="0x1234", execute=False)

    # Missing artifact on rc=0 fails closed
    no_file = lin_wl.capture_screen(ext_shot, execute=True)
    assert no_file.ok is False

    # Non-empty artifact succeeds
    def _write_png(argv):
        ext_shot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16)
        return SubprocessResult(0, "")

    lin_wl._runner_fn = _write_png
    with_file = lin_wl.capture_screen(ext_shot, execute=True)
    assert with_file.ok is True


def test_p1_geometry_negative_origins_logical_grim_and_window_id_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, lin, mac, _, _, _ = _make_isolated_backends(tmp_path, monkeypatch)
    ext_shot = tmp_path / "external_captures" / "geom.cul-capture.png"

    mon_15 = MonitorDpiGeometry(width_px=2560, height_px=1440, dpi_scale=1.5)
    wl_cap = lin.capture_screen(ext_shot, monitor=mon_15, execute=False)
    assert wl_cap.command == ("grim", "-g", "0,0 1707x960", str(ext_shot))

    _, x11_crop = build_capture_command("out.png", display_server="x11", geometry=(-1920, 0, 1920, 1080))
    assert "1920x1080-1920+0" in x11_crop

    x11_move = build_actuation_command("move", display_server="x11", x=-500, y=200)
    assert x11_move == ("xdotool", "mousemove", "--sync", "--", "-500", "200")

    with pytest.raises(ValueError):
        mac.capture_screen(ext_shot, window_id=3.9, execute=False)  # type: ignore[arg-type]
    win_cap = mac.capture_screen(ext_shot, window_id=42, monitor=mon_15, execute=False)
    assert win_cap.width_px is None and win_cap.height_px is None

    # Mixed-DPI macOS origin offset
    sec = MonitorDpiGeometry(monitor_id="ext", origin_x=2880, origin_y=0, width_px=1920, height_px=1080, dpi_scale=1.0, logical_origin_x=1440, logical_origin_y=0)
    snap = parse_ax_hierarchy(
        json.dumps([{"AXRole": "AXButton", "AXTitle": "Go", "AXPosition": {"x": 1920, "y": 270}, "AXSize": {"width": 480, "height": 270}}]),
        monitor=sec,
        backing_scale=1.0,
    )
    assert snap.nodes[0].bounds_px == (2880 + 480, 270, 480, 270)
    assert snap.nodes[0].roi_norm_milli == RoiNormMilli(250, 250, 500, 500)


def test_p2_leading_dash_guards_and_tcc_none_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, lin, _, _, _, _ = _make_isolated_backends(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        build_capture_command("-foo.png", display_server="wayland")
    with pytest.raises(ValueError):
        build_capture_command("out.png", display_server="x11", window_id="-verbose")
    with pytest.raises(ValueError):
        build_screencapture_command("-foo.png")
    with pytest.raises(ValueError):
        build_actuation_command("key_press", display_server="wayland", keys=["-k"], which_map={"ydotool": True})
    with pytest.raises(ValueError):
        lin.plan_isolated_session(display_id="-bad")
    with pytest.raises(ValueError):
        build_atspi_probe_command(target="bad path")

    ops_dir = tmp_path / "ops"
    mac_none = MacOsAxScreenCaptureBackend(
        platform_override="darwin",
        macos_version="14.5",
        which_fn=_make_which({"screencapture", "osascript"}),
        tcc_probe_fn=lambda: {"accessibility_trusted": None, "screen_capture_allowed": None},
        kill_switch_path=ops_dir / "ghost_hands_kill_switch",
        ops_dir=ops_dir,
    )
    rep_none = mac_none.probe_capabilities()
    assert rep_none.accessibility_available is False
    assert rep_none.capture_available is False
    assert rep_none.available is False

    def _boom():
        raise RuntimeError("tcc unavailable")

    mac_err = MacOsAxScreenCaptureBackend(
        platform_override="darwin",
        macos_version="14.5",
        tcc_probe_fn=_boom,
        kill_switch_path=ops_dir / "ghost_hands_kill_switch",
        ops_dir=ops_dir,
    )
    assert mac_err.tcc_preflight().all_granted is False


def test_p1_tool_absent_self_test_is_not_effective(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    lin = LinuxAtSpiWaylandBackend(
        env={}, which_fn=_no_tools, kill_switch_path=ops_dir / "ghost_hands_kill_switch", ops_dir=ops_dir, platform_override="linux",
    )
    res = lin.self_test()
    assert res.capability_report is not None and res.capability_report.available is False
    assert res.decision_effect["claimed_state"] == "INVOKED"
    assert res.decision_effect["behavioral_delta"]["changed"] is False


# ---------------------------------------------------------------------------
# 19. CLI E2E verification with isolated ledger JSONL emission
# ---------------------------------------------------------------------------


def test_cli_e2e_probe_and_capabilities_emit_contracts_and_ledger(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops"
    env = _make_cli_env(ops_dir)

    probe_proc = subprocess.run(
        [sys.executable, "scripts/fractalpus_cli.py", "hands", "backends", "probe", "--json"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert probe_proc.returncode == 0, f"stderr={probe_proc.stderr} stdout={probe_proc.stdout}"
    probe_data = json.loads(probe_proc.stdout)
    assert probe_data["ok"] is True
    assert probe_data["command"] == "probe"
    assert probe_data["platform"] in {"windows", "linux", "macos"}
    assert "report" in probe_data
    _assert_contract_and_effect(probe_data)

    cap_proc = subprocess.run(
        [sys.executable, "scripts/fractalpus_cli.py", "hands", "backends", "capabilities", "--platform", "all", "--json"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert cap_proc.returncode == 0, f"stderr={cap_proc.stderr} stdout={cap_proc.stdout}"
    cap_data = json.loads(cap_proc.stdout)
    assert cap_data["ok"] is True
    assert cap_data["command"] == "capabilities"
    assert {"windows", "linux", "macos"}.issubset(cap_data["capabilities"])
    _assert_contract_and_effect(cap_data)

    entries = _read_ledger_jsonl_entries(ops_dir)
    assert any(e.get("organ_id") == "fractalpus.commands.hands_cmd" for e in entries)


def test_cli_e2e_self_test_all_platforms_emits_contracts_and_ledger(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops"
    env = _make_cli_env(ops_dir)

    proc = subprocess.run(
        [sys.executable, "scripts/fractalpus_cli.py", "hands", "backends", "self-test", "--platform", "all", "--json"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr} stdout={proc.stdout}"
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["command"] == "self-test"
    assert {"windows", "linux", "macos"}.issubset(data["results"])
    for plat in ("windows", "linux", "macos"):
        assert data["results"][plat]["ok"] is True
    # Off-Linux/off-macOS host with unavailable backends must NOT claim EFFECTIVE credit
    _assert_contract_and_effect(data, expect_effective=False)

    entries = _read_ledger_jsonl_entries(ops_dir)
    assert any(e.get("organ_id") == "fractalpus.commands.hands_cmd" for e in entries)
