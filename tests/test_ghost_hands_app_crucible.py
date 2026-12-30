"""Behavioral tests for the Universal Desktop App Live Crucible (#4421)."""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.app_crucible import (
    CRUCIBLE_SCENARIO_IDS,
    SurfaceDescriptor,
    UniversalAppCrucible,
    check_native_availability,
    resolve_crucible_capture_dir,
    run_universal_app_crucible,
)
from fractalpus.ghost_hands.closed_loop_agent import (
    ClosedLoopAgent,
    InputActionSpec,
    ObservationFrame,
)
from fractalpus.ghost_hands.hdesk_barrier import ForegroundSnapshot
from fractalpus.ghost_hands.menu_hotkey_discovery import extract_menu_tree
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError
from fractalpus.ghost_hands.prove_live import main as prove_live_main
from fractalpus.ghost_hands.prove_live import (
    prove_live,
    run_prove_live,
)


def _make_png(color: tuple[int, int, int], size: tuple[int, int] = (64, 48)) -> bytes:
    """Encode a solid-color RGB PNG using only Python stdlib (no Pillow required)."""
    width, height = size
    r, g, b = (int(c) & 0xFF for c in color)

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes((r, g, b)) * width
    raw = row * height
    idat = zlib.compress(raw)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


class _StaticFocusProbe:
    """Deterministic focus probe for testing zero-focus-theft and drift detection."""

    def __init__(self, snapshots: list[ForegroundSnapshot]) -> None:
        self._snapshots = list(snapshots)
        self._idx = 0

    def snapshot(self) -> ForegroundSnapshot:
        snap = self._snapshots[min(self._idx, len(self._snapshots) - 1)]
        self._idx += 1
        return snap

    def restore_foreground(self, hwnd: int) -> bool:
        return True


def _build_generic_surface(
    surface_id: str = "generic-surface-1",
    *,
    color: tuple[int, int, int] = (20, 40, 80),
    value: str = "",
) -> SurfaceDescriptor:
    menu_snap = extract_menu_tree(
        uia_tree=[
            {
                "name": "File",
                "children": [
                    {"name": "Export...", "hotkey": "Ctrl+Shift+E", "enabled": True},
                    {"name": "Save", "hotkey": "Ctrl+S", "enabled": True},
                ],
            },
            {
                "name": "Edit",
                "children": [
                    {"name": "Undo", "hotkey": "Ctrl+Z", "enabled": True},
                ],
            },
        ],
        window_title="Generic Surface",
    )
    return SurfaceDescriptor(
        surface_id=surface_id,
        hwnd=1001,
        window_title="Generic Surface",
        viewport_size_px=(640, 480),
        menu_snapshot=menu_snap,
        uia_snapshot={"status": "ready", "text": value, "slider": 0},
        frame_png=_make_png(color),
    )


def test_all_five_universal_crucible_scenarios_pass(tmp_path: Path) -> None:
    """End-to-end verification of all 5 universal scenarios with real pixel & UIA deltas."""
    state: dict[str, Any] = {
        "color": (20, 40, 80),
        "text": "",
        "slider": 0,
        "menu_triggered": False,
        "actions": [],
    }
    base_surface = _build_generic_surface("surface-a")
    second_surface = _build_generic_surface("surface-b")

    def _observe(surf: SurfaceDescriptor) -> SurfaceDescriptor:
        return SurfaceDescriptor(
            surface_id=surf.surface_id,
            hwnd=surf.hwnd,
            window_title=surf.window_title,
            viewport_size_px=surf.viewport_size_px,
            menu_snapshot=surf.menu_snapshot,
            uia_snapshot={
                "status": "exported" if state["menu_triggered"] else "ready",
                "text": state["text"],
                "slider": state["slider"],
            },
            frame_png=_make_png(state["color"]),
        )

    def _dispatch(action_kind: str, surf: SurfaceDescriptor, payload: dict[str, Any]) -> dict[str, Any]:
        state["actions"].append((action_kind, surf.surface_id, payload))
        if action_kind == "menu_hotkey":
            state["menu_triggered"] = True
            state["color"] = (30, 140, 60)
        elif action_kind == "text_entry":
            state["text"] = str(payload.get("text", ""))
            state["color"] = (180, 90, 20)
        elif action_kind == "drag_gesture":
            state["slider"] = int(payload["end_xy"][0])
            state["color"] = (120, 40, 180)
        return {"dispatched": True, "action_kind": action_kind}

    stable_focus = _StaticFocusProbe(
        [ForegroundSnapshot(hwnd=5555, desktop_name="Default", window_title="User Window")]
    )
    fake_cli = tmp_path / "ghost-hands-cli"
    fake_cli.write_text("", encoding="utf-8")

    crucible = UniversalAppCrucible(
        repo_root=tmp_path,
        focus_probe=stable_focus,
        cursor_probe=lambda: (420, 310),
        cli_resolver=lambda: fake_cli,
        display_probe=lambda: (True, None),
        action_dispatcher=_dispatch,
        surface_observer=_observe,
    )
    report = crucible.run(surfaces=[base_surface, second_surface], require_native=True)
    data = report.to_dict()

    assert report.ok is True
    assert report.verification_status == "SYNTHETIC_VERIFIED"
    assert report.verification_status != "LIVE_VERIFIED"
    assert report.execution_provenance == "synthetic"
    assert tuple(s.scenario_id for s in report.scenarios) == CRUCIBLE_SCENARIO_IDS
    assert all(s.ok for s in report.scenarios)

    # Scenario 1: Menu & hotkey discovery
    s1 = data["scenario_map"]["menu_hotkey_discovery"]
    assert s1["ok"] is True
    assert s1["receipt"]["resolved_action"]["hotkey"] == "Ctrl+Shift+E"
    assert s1["receipt"]["delta"]["verified"] is True

    # Scenario 2: Text entry + DeltaVerifier
    s2 = data["scenario_map"]["text_entry_delta"]
    assert s2["ok"] is True
    assert s2["receipt"]["delta"]["verified"] is True
    assert s2["receipt"]["delta"]["pixel_delta_ratio"] > 0.0

    # Scenario 3: Drag gesture + DeltaVerifier
    s3 = data["scenario_map"]["drag_gesture_delta"]
    assert s3["ok"] is True
    assert s3["receipt"]["distance_px"] > 0
    assert s3["receipt"]["delta"]["verified"] is True

    # Scenario 4: Multi-window background isolation invariants
    s4 = data["scenario_map"]["multi_window_isolation"]
    assert s4["ok"] is True
    assert data["focus_stolen"] is False
    assert data["cursor_stolen"] is False
    assert data["cursor_displacement_px"] == 0
    assert s4["receipt"]["focus_stolen"] is False
    assert s4["receipt"]["cursor_stolen"] is False
    assert s4["receipt"]["cursor_displacement_px"] == 0

    # Scenario 5: Native availability confirmed
    s5 = data["scenario_map"]["fail_closed_unavailability"]
    assert s5["ok"] is True


def test_isolation_detects_focus_and_cursor_theft(tmp_path: Path) -> None:
    """Multi-window isolation must fail closed if foreground HWND or cursor moves."""
    drifting_focus = _StaticFocusProbe(
        [
            ForegroundSnapshot(hwnd=100, desktop_name="Default", window_title="User"),
            ForegroundSnapshot(hwnd=999, desktop_name="Default", window_title="Stolen"),
            ForegroundSnapshot(hwnd=999, desktop_name="Default", window_title="Stolen"),
        ]
    )
    cursor_calls = iter([(100, 100), (103, 104)])
    crucible = UniversalAppCrucible(
        repo_root=tmp_path,
        focus_probe=drifting_focus,
        cursor_probe=lambda: next(cursor_calls),
        action_dispatcher=lambda kind, surf, payload: {"dispatched": True},
    )
    scenario, telemetry = crucible.run_multi_window_isolation_scenario(
        [_build_generic_surface("s1")]
    )

    assert scenario.ok is False
    assert scenario.error_code == "ISOLATION_VIOLATION"
    assert telemetry.focus_stolen is True
    assert telemetry.cursor_stolen is True
    assert telemetry.cursor_displacement_px == pytest.approx(5.0)
    assert telemetry.isolated is False


@pytest.mark.parametrize(
    ("cli_present", "display_present", "expected_code"),
    [
        (False, True, "NATIVE_CLI_UNAVAILABLE"),
        (True, False, "DISPLAY_SERVER_UNAVAILABLE"),
        (False, False, "NATIVE_CLI_AND_DISPLAY_UNAVAILABLE"),
    ],
)
def test_fail_closed_when_native_cli_or_display_unavailable(
    tmp_path: Path,
    cli_present: bool,
    display_present: bool,
    expected_code: str,
) -> None:
    """Crucible must NEVER fake ok=True when native CLI or display server is unavailable."""
    fake_cli = tmp_path / "ghost-hands-cli"
    fake_cli.write_text("", encoding="utf-8")

    avail = check_native_availability(
        repo_root=tmp_path,
        cli_resolver=(lambda: fake_cli) if cli_present else (lambda: None),
        display_probe=lambda: (display_present, None if display_present else "no_display"),
    )
    assert avail.available is False
    assert avail.error_code == expected_code
    assert avail.unavailable_reason

    receipt = run_universal_app_crucible(
        repo_root=tmp_path,
        require_native=True,
        cli_resolver=(lambda: fake_cli) if cli_present else (lambda: None),
        display_probe=lambda: (display_present, None if display_present else "no_display"),
    )
    assert receipt["ok"] is False
    assert receipt["verification_status"] == "UNAVAILABLE"
    assert receipt["error_code"] == expected_code
    assert receipt["unavailable_reason"]
    assert receipt["reason"]


def test_zero_app_overfitting_in_app_crucible_source() -> None:
    """Verify app_crucible.py contains zero hardcoded app names or app-specific scripts."""
    src_path = Path(__file__).resolve().parent.parent / "fractalpus" / "ghost_hands" / "app_crucible.py"
    source_lower = src_path.read_text(encoding="utf-8").lower()
    forbidden_app_tokens = (
        "reaper",
        "audacity",
        "blender",
        "photoshop",
        "notepad",
        "calculator",
        "ableton",
        "vscode",
    )
    for token in forbidden_app_tokens:
        assert token not in source_lower, f"Hardcoded app token {token!r} found in app_crucible.py"


def test_privacy_rail_enforces_ops_captures_containment(tmp_path: Path) -> None:
    """Crucible capture paths must stay strictly inside .ops/captures/."""
    default_dir = resolve_crucible_capture_dir(repo_root=tmp_path)
    assert default_dir == (tmp_path / ".ops" / "captures" / "app_crucible").resolve()
    assert default_dir.is_dir()

    nested = resolve_crucible_capture_dir(repo_root=tmp_path, output_dir=".ops/captures/custom_run")
    assert nested == (tmp_path / ".ops" / "captures" / "custom_run").resolve()

    with pytest.raises(PrivatePathViolationError):
        resolve_crucible_capture_dir(repo_root=tmp_path, output_dir="tracked_dir/captures")

    with pytest.raises(PrivatePathViolationError):
        resolve_crucible_capture_dir(repo_root=tmp_path, output_dir=".ops/captures/../../escape")


def test_prove_live_crucible_python_api_and_cli_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify prove_live(..., crucible=True) and CLI --crucible --json integration."""
    receipt = prove_live(
        repo_root=tmp_path,
        crucible=True,
        crucible_kwargs={
            "require_native": True,
            "cli_resolver": lambda: None,
            "display_probe": lambda: (False, "headless_test_env"),
        },
    )
    assert receipt["crucible"] is True
    assert receipt["ok"] is False
    assert receipt["verification_status"] == "UNAVAILABLE"
    assert receipt["error_code"] == "NATIVE_CLI_AND_DISPLAY_UNAVAILABLE"
    assert receipt["captures_dir"].startswith(".ops/captures/")
    assert (tmp_path / ".ops" / "ghost_hands_outcomes.jsonl").is_file()

    # Verify CLI --crucible --json emits valid JSON and exits non-zero when unavailable
    rc = prove_live_main(["--crucible", "--json", "--repo", str(tmp_path)])
    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert parsed["crucible"] is True
    assert parsed["captures_dir"].startswith(".ops/captures/")
    assert rc == (0 if parsed["ok"] else 1)

    # Also verify run_prove_live alias matches prove_live
    assert run_prove_live is prove_live


def test_closed_loop_agent_crucible_self_check_integration(tmp_path: Path) -> None:
    """Verify ClosedLoopAgent.run_crucible_self_check wires observe/act/verify cleanly."""
    state = {"color": (10, 20, 30), "text": "", "step": 0}
    surface = _build_generic_surface("agent-surface")

    def _observer() -> ObservationFrame:
        return ObservationFrame(
            hwnd=surface.hwnd,
            window_title=surface.window_title,
            menu_snapshot=surface.menu_snapshot,
            uia_snapshot={"step": state["step"], "text": state["text"]},
            frame_png=_make_png(state["color"]),
        )

    def _actuator(spec: InputActionSpec, target: dict[str, Any]) -> dict[str, Any]:
        state["step"] += 1
        if spec.text:
            state["text"] = spec.text
        c = (state["step"] * 45) % 255
        state["color"] = (c, (c + 60) % 255, (c + 120) % 255)
        return {"ok": True, "dispatched": True, "action_type": spec.action_type, "target": target}

    fake_cli = tmp_path / "ghost-hands-cli"
    fake_cli.write_text("", encoding="utf-8")

    agent = ClosedLoopAgent(observer=_observer, actuator=_actuator)
    report = agent.run_crucible_self_check(
        surfaces=[surface],
        repo_root=str(tmp_path),
        require_native=True,
        cli_resolver=lambda: fake_cli,
        display_probe=lambda: (True, None),
        focus_probe=_StaticFocusProbe(
            [ForegroundSnapshot(hwnd=777, desktop_name="Default", window_title="Host")]
        ),
        cursor_probe=lambda: (50, 50),
    )

    assert report.ok is True
    assert report.verification_status == "SYNTHETIC_VERIFIED"
    assert report.verification_status != "LIVE_VERIFIED"
    assert report.execution_provenance == "synthetic"
    assert report.isolation.focus_stolen is False
    assert report.isolation.cursor_stolen is False
    assert report.isolation.cursor_displacement_px == 0
    assert len(report.scenarios) == 5
