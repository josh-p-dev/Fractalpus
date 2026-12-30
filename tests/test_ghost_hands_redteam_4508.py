"""Red-team regression tests for Issue #4508 (Astra Forensic Findings 1-4).

Proves:
- Finding 1: Default ``prove-live --crucible`` wires a real native backend and
  executes ``ghost-hands-cli --version --json``; fails closed with ``UNAVAILABLE``
  whenever native CLI, display server, or isolated desktop backend is absent.
- Finding 2: Synthetic/injected crucible runs NEVER emit ``LIVE_VERIFIED``;
  genuine native CLI + native observation provenance receipts are required.
- Finding 3: Focus/cursor isolation baseline is captured strictly BEFORE S1..S3
  execute, catches theft across action boundaries (even if restored later), and
  fails when any isolation lane's ``background_ping`` fails to dispatch.
- Finding 4: Bloodshot UX crucible NEVER certifies unexercised, dummy, or
  partial adapters (nor unadapted default classes) as ``live_execution`` or
  ``EFFECTIVE``; all 3 adapters must be invoked with zero reference fallbacks.
"""

from __future__ import annotations

import json
import struct
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands import app_crucible, bloodshot_ux_crucible, prove_live
from fractalpus.ghost_hands.app_crucible import (
    PROVENANCE_NATIVE_LIVE,
    PROVENANCE_SYNTHETIC,
    NativeCrucibleBackend,
    SurfaceDescriptor,
    UniversalAppCrucible,
    check_native_availability,
    run_universal_app_crucible,
)
from fractalpus.ghost_hands.bloodshot_ux_crucible import (
    FIVE_REQUIRED_HARD_WALLS,
    SyntheticUIScene,
    SyntheticVideoSequence,
    SyntheticWidget,
    _reference_check_freshness,
    _reference_is_blocked,
    _reference_judge_transition,
    _reference_resolve_target,
    run_crucible_suite,
)
from fractalpus.ghost_hands.hdesk_barrier import ForegroundSnapshot
from fractalpus.ghost_hands.menu_hotkey_discovery import extract_menu_tree


def _make_png(color: tuple[int, int, int], size: tuple[int, int] = (32, 24)) -> bytes:
    width, height = size
    r, g, b = (int(c) & 0xFF for c in color)

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = (b"\x00" + bytes((r, g, b)) * width) * height
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")


def _surface(surface_id: str = "s1", *, hwnd: int = 1001) -> SurfaceDescriptor:
    menu = extract_menu_tree(
        uia_tree=[
            {
                "name": "File",
                "children": [{"name": "Export...", "hotkey": "Ctrl+Shift+E", "enabled": True}],
            }
        ],
        window_title="Generic Surface",
    )
    return SurfaceDescriptor(
        surface_id=surface_id,
        hwnd=hwnd,
        window_title="Generic Surface",
        viewport_size_px=(640, 480),
        menu_snapshot=menu,
        uia_snapshot={"status": "ready", "text": "", "slider": 0},
        frame_png=_make_png((10, 20, 30)),
    )


class _MutableFocusProbe:
    def __init__(self, initial: ForegroundSnapshot) -> None:
        self.current = initial

    def snapshot(self) -> ForegroundSnapshot:
        return self.current

    def restore_foreground(self, hwnd: int) -> bool:
        return True


def _make_native_fake_backend(
    cli_path: Path,
    captures_dir: Path,
    *,
    action_provenance: str = PROVENANCE_NATIVE_LIVE,
    obs_provenance: str = PROVENANCE_NATIVE_LIVE,
    native_cli_invoked: bool = True,
) -> NativeCrucibleBackend:
    state: dict[str, Any] = {"color": (20, 40, 80), "text": "", "slider": 0, "status": "ready"}
    primary = _surface("native-isolated-primary", hwnd=2222)

    def _observe(surf: SurfaceDescriptor) -> SurfaceDescriptor:
        return SurfaceDescriptor(
            surface_id=surf.surface_id,
            hwnd=surf.hwnd,
            window_title=surf.window_title,
            viewport_size_px=surf.viewport_size_px,
            menu_snapshot=primary.menu_snapshot,
            uia_snapshot=dict(state),
            frame_png=_make_png(state["color"]),
            metadata={"provenance": obs_provenance, "capture_method": "win32_printwindow"},
        )

    def _dispatch(action_kind: str, surf: SurfaceDescriptor, payload: dict[str, Any]) -> dict[str, Any]:
        if action_kind == "menu_hotkey":
            state["status"] = "exported"
            state["color"] = (30, 140, 60)
        elif action_kind == "text_entry":
            state["text"] = str(payload.get("text", ""))
            state["color"] = (180, 90, 20)
        elif action_kind == "drag_gesture":
            state["slider"] = int(payload["end_xy"][0])
            state["color"] = (120, 40, 180)
        return {
            "dispatched": True,
            "ok": True,
            "action_kind": action_kind,
            "provenance": action_provenance,
            "native_cli_invoked": native_cli_invoked,
            "native_cli_path": str(cli_path),
            "native_cli_returncode": 0,
        }

    return NativeCrucibleBackend(
        cli_path=cli_path,
        captures_dir=captures_dir,
        primary_surface=primary,
        hdesk_name="GhostHandsCrucible_Test",
        edit_hwnd=2223,
        state_path=captures_dir / "state.json",
        dispatcher=_dispatch,
        observer=_observe,
        cleanup=lambda: None,
    )


# ---------------------------------------------------------------------------
# Finding 1 — Default Live Crucible native execution path / fail closed
# ---------------------------------------------------------------------------


def test_f1_default_prove_live_crucible_fails_closed_when_cli_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_crucible, "resolve_ghost_hands_cli_binary", lambda repo_root=None: None)
    receipt = prove_live.run_prove_live(repo_root=tmp_path, crucible=True)

    assert receipt["ok"] is False
    assert receipt["verification_status"] == "UNAVAILABLE"
    assert receipt["error_code"] in {"NATIVE_CLI_UNAVAILABLE", "NATIVE_CLI_AND_DISPLAY_UNAVAILABLE"}
    assert "no_action_dispatcher_configured" not in str(receipt.get("reason", ""))


def test_f1_default_availability_executes_and_rejects_unrunnable_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_cli = tmp_path / "ghost-hands-cli.exe"
    fake_cli.write_text("not an executable", encoding="utf-8")

    monkeypatch.setattr(app_crucible, "resolve_ghost_hands_cli_binary", lambda repo_root=None: fake_cli)
    monkeypatch.setattr(app_crucible, "_default_display_available", lambda: (True, None))

    avail = check_native_availability(repo_root=tmp_path)
    assert avail.available is False
    assert avail.cli_available is True
    assert avail.cli_verified is False
    assert avail.error_code == "NATIVE_CLI_EXEC_FAILED"
    assert avail.provenance == PROVENANCE_NATIVE_LIVE


def test_f1_default_crucible_wires_native_backend_when_cli_verified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli_path = tmp_path / "ghost-hands-cli.exe"
    cli_path.write_text("stub", encoding="utf-8")
    opened = {"count": 0}

    monkeypatch.setattr(app_crucible, "resolve_ghost_hands_cli_binary", lambda repo_root=None: cli_path)
    monkeypatch.setattr(app_crucible, "_default_display_available", lambda: (True, None))
    monkeypatch.setattr(app_crucible, "_probe_cli_binary", lambda _p, timeout_sec=5.0: (True, True, None))

    @contextmanager
    def _fake_open(**kwargs: Any) -> Iterator[NativeCrucibleBackend]:
        opened["count"] += 1
        yield _make_native_fake_backend(kwargs["cli_path"], kwargs["captures_dir"])

    monkeypatch.setattr(app_crucible, "open_native_crucible_backend", _fake_open)
    monkeypatch.setattr(
        app_crucible.Win32ForegroundFocusProbe,
        "snapshot",
        lambda self: ForegroundSnapshot(hwnd=5000, desktop_name="Default", window_title="User"),
    )
    monkeypatch.setattr(app_crucible, "_default_cursor_pos", lambda: (200, 200))

    receipt = prove_live.run_prove_live(repo_root=tmp_path, crucible=True)

    assert opened["count"] == 1
    assert receipt["ok"] is True
    assert receipt["verification_status"] == "LIVE_VERIFIED"
    assert receipt["execution_provenance"] == PROVENANCE_NATIVE_LIVE
    assert receipt["native_availability"]["cli_verified"] is True


def test_f1_default_crucible_fails_closed_if_native_backend_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli_path = tmp_path / "ghost-hands-cli.exe"
    cli_path.write_text("stub", encoding="utf-8")

    monkeypatch.setattr(app_crucible, "resolve_ghost_hands_cli_binary", lambda repo_root=None: cli_path)
    monkeypatch.setattr(app_crucible, "_default_display_available", lambda: (True, None))
    monkeypatch.setattr(app_crucible, "_probe_cli_binary", lambda _p, timeout_sec=5.0: (True, True, None))

    @contextmanager
    def _boom(**kwargs: Any) -> Iterator[NativeCrucibleBackend]:
        raise RuntimeError("NATIVE_BACKEND_UNSUPPORTED_PLATFORM: no desktop")
        yield  # pragma: no cover

    monkeypatch.setattr(app_crucible, "open_native_crucible_backend", _boom)

    receipt = run_universal_app_crucible(repo_root=tmp_path, require_native=True)
    assert receipt["ok"] is False
    assert receipt["verification_status"] == "UNAVAILABLE"
    assert receipt["error_code"] == "NATIVE_BACKEND_UNSUPPORTED_PLATFORM"


# ---------------------------------------------------------------------------
# Finding 2 — Synthetic / injected execution NEVER earns LIVE_VERIFIED
# ---------------------------------------------------------------------------


def test_f2_injected_dispatcher_and_observer_capped_at_synthetic_verified(tmp_path: Path) -> None:
    state: dict[str, Any] = {"color": (20, 40, 80), "text": "", "slider": 0, "status": "ready"}
    fake_cli = tmp_path / "ghost-hands-cli"
    fake_cli.write_text("", encoding="utf-8")
    surf = _surface("synth-s1")

    def _observe(s: SurfaceDescriptor) -> SurfaceDescriptor:
        return SurfaceDescriptor(
            surface_id=s.surface_id,
            hwnd=s.hwnd,
            window_title=s.window_title,
            viewport_size_px=s.viewport_size_px,
            menu_snapshot=s.menu_snapshot,
            uia_snapshot=dict(state),
            frame_png=_make_png(state["color"]),
        )

    def _dispatch(kind: str, s: SurfaceDescriptor, payload: dict[str, Any]) -> dict[str, Any]:
        if kind == "menu_hotkey":
            state["status"] = "exported"
            state["color"] = (30, 140, 60)
        elif kind == "text_entry":
            state["text"] = str(payload.get("text", ""))
            state["color"] = (180, 90, 20)
        elif kind == "drag_gesture":
            state["slider"] = int(payload["end_xy"][0])
            state["color"] = (120, 40, 180)
        return {"dispatched": True, "ok": True, "provenance": PROVENANCE_NATIVE_LIVE, "native_cli_invoked": True}

    avail = check_native_availability(
        repo_root=tmp_path,
        cli_resolver=lambda: fake_cli,
        display_probe=lambda: (True, None),
    )
    assert avail.cli_verified is False
    assert avail.provenance == PROVENANCE_SYNTHETIC

    probe = _MutableFocusProbe(ForegroundSnapshot(hwnd=100, desktop_name="Default", window_title="Host"))
    crucible = UniversalAppCrucible(
        repo_root=tmp_path,
        cli_resolver=lambda: fake_cli,
        display_probe=lambda: (True, None),
        focus_probe=probe,
        cursor_probe=lambda: (50, 50),
        action_dispatcher=_dispatch,
        surface_observer=_observe,
    )
    report = crucible.run(surfaces=[surf], require_native=True)

    assert report.ok is True
    assert report.verification_status == "SYNTHETIC_VERIFIED"
    assert report.verification_status != "LIVE_VERIFIED"
    assert report.execution_provenance == PROVENANCE_SYNTHETIC


@pytest.mark.parametrize(
    ("action_prov", "obs_prov", "cli_invoked"),
    [
        (PROVENANCE_SYNTHETIC, PROVENANCE_NATIVE_LIVE, True),
        (PROVENANCE_NATIVE_LIVE, PROVENANCE_SYNTHETIC, True),
        (PROVENANCE_NATIVE_LIVE, PROVENANCE_NATIVE_LIVE, False),
    ],
)
def test_f2_missing_native_receipt_blocks_live_verified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action_prov: str,
    obs_prov: str,
    cli_invoked: bool,
) -> None:
    cli_path = tmp_path / "ghost-hands-cli.exe"
    cli_path.write_text("stub", encoding="utf-8")

    monkeypatch.setattr(app_crucible, "resolve_ghost_hands_cli_binary", lambda repo_root=None: cli_path)
    monkeypatch.setattr(app_crucible, "_default_display_available", lambda: (True, None))
    monkeypatch.setattr(app_crucible, "_probe_cli_binary", lambda _p, timeout_sec=5.0: (True, True, None))

    @contextmanager
    def _fake_open(**kwargs: Any) -> Iterator[NativeCrucibleBackend]:
        yield _make_native_fake_backend(
            kwargs["cli_path"],
            kwargs["captures_dir"],
            action_provenance=action_prov,
            obs_provenance=obs_prov,
            native_cli_invoked=cli_invoked,
        )

    monkeypatch.setattr(app_crucible, "open_native_crucible_backend", _fake_open)
    monkeypatch.setattr(
        app_crucible.Win32ForegroundFocusProbe,
        "snapshot",
        lambda self: ForegroundSnapshot(hwnd=5000, desktop_name="Default", window_title="User"),
    )
    monkeypatch.setattr(app_crucible, "_default_cursor_pos", lambda: (200, 200))

    receipt = run_universal_app_crucible(repo_root=tmp_path, require_native=True)
    assert receipt["ok"] is True
    assert receipt["verification_status"] == "SYNTHETIC_VERIFIED"
    assert receipt["verification_status"] != "LIVE_VERIFIED"
    assert receipt["execution_provenance"] == PROVENANCE_SYNTHETIC


# ---------------------------------------------------------------------------
# Finding 3 — Pre-action isolation baseline & background ping validation
# ---------------------------------------------------------------------------


def test_f3_focus_theft_during_s1_caught_by_pre_action_baseline(tmp_path: Path) -> None:
    state: dict[str, Any] = {"color": (20, 40, 80), "text": "", "slider": 0, "status": "ready"}
    probe = _MutableFocusProbe(ForegroundSnapshot(hwnd=100, desktop_name="Default", window_title="User"))
    fake_cli = tmp_path / "ghost-hands-cli"
    fake_cli.write_text("", encoding="utf-8")

    def _observe(s: SurfaceDescriptor) -> SurfaceDescriptor:
        return SurfaceDescriptor(
            surface_id=s.surface_id,
            hwnd=s.hwnd,
            window_title=s.window_title,
            viewport_size_px=s.viewport_size_px,
            menu_snapshot=s.menu_snapshot,
            uia_snapshot=dict(state),
            frame_png=_make_png(state["color"]),
        )

    def _dispatch(kind: str, s: SurfaceDescriptor, payload: dict[str, Any]) -> dict[str, Any]:
        if kind == "menu_hotkey":
            # Steal foreground window during S1 and leave it stolen!
            probe.current = ForegroundSnapshot(hwnd=999, desktop_name="Default", window_title="Stolen")
            state["status"] = "exported"
            state["color"] = (30, 140, 60)
        elif kind == "text_entry":
            state["text"] = str(payload.get("text", ""))
            state["color"] = (180, 90, 20)
        elif kind == "drag_gesture":
            state["slider"] = int(payload["end_xy"][0])
            state["color"] = (120, 40, 180)
        return {"dispatched": True, "ok": True}

    crucible = UniversalAppCrucible(
        repo_root=tmp_path,
        cli_resolver=lambda: fake_cli,
        display_probe=lambda: (True, None),
        focus_probe=probe,
        cursor_probe=lambda: (50, 50),
        action_dispatcher=_dispatch,
        surface_observer=_observe,
    )
    report = crucible.run(surfaces=[_surface("s1")], require_native=True)
    data = report.to_dict()

    assert report.ok is False
    assert report.verification_status == "FAILED"
    assert report.isolation.baseline_captured_pre_action is True
    assert report.isolation.before_hwnd == 100
    assert report.isolation.after_hwnd == 999
    assert report.isolation.focus_stolen is True
    assert report.isolation.isolated is False
    assert data["scenario_map"]["multi_window_isolation"]["ok"] is False
    assert data["scenario_map"]["multi_window_isolation"]["error_code"] == "ISOLATION_VIOLATION"


def test_f3_cursor_theft_and_restore_during_s2_caught_at_action_boundary(tmp_path: Path) -> None:
    state: dict[str, Any] = {"color": (20, 40, 80), "text": "", "slider": 0, "status": "ready"}
    cursor = {"pos": (100, 100)}
    fake_cli = tmp_path / "ghost-hands-cli"
    fake_cli.write_text("", encoding="utf-8")

    def _observe(s: SurfaceDescriptor) -> SurfaceDescriptor:
        return SurfaceDescriptor(
            surface_id=s.surface_id,
            hwnd=s.hwnd,
            window_title=s.window_title,
            viewport_size_px=s.viewport_size_px,
            menu_snapshot=s.menu_snapshot,
            uia_snapshot=dict(state),
            frame_png=_make_png(state["color"]),
        )

    def _dispatch(kind: str, s: SurfaceDescriptor, payload: dict[str, Any]) -> dict[str, Any]:
        if kind == "menu_hotkey":
            state["status"] = "exported"
            state["color"] = (30, 140, 60)
        elif kind == "text_entry":
            # Move cursor during S2!
            cursor["pos"] = (130, 140)
            state["text"] = str(payload.get("text", ""))
            state["color"] = (180, 90, 20)
        elif kind == "drag_gesture":
            # Restore cursor during S3 — must STILL fail because S2 stole it!
            cursor["pos"] = (100, 100)
            state["slider"] = int(payload["end_xy"][0])
            state["color"] = (120, 40, 180)
        return {"dispatched": True, "ok": True}

    probe = _MutableFocusProbe(ForegroundSnapshot(hwnd=100, desktop_name="Default", window_title="User"))
    crucible = UniversalAppCrucible(
        repo_root=tmp_path,
        cli_resolver=lambda: fake_cli,
        display_probe=lambda: (True, None),
        focus_probe=probe,
        cursor_probe=lambda: cursor["pos"],
        action_dispatcher=_dispatch,
        surface_observer=_observe,
    )
    report = crucible.run(surfaces=[_surface("s1")], require_native=True)

    assert report.ok is False
    assert report.isolation.cursor_stolen is True
    assert report.isolation.cursor_displacement_px == pytest.approx(50.0)
    assert any(v["stage"] == "text_entry_delta" and v["cursor_stolen"] for v in report.isolation.boundary_violations)


def test_f3_background_ping_dispatch_failure_fails_isolation(tmp_path: Path) -> None:
    state: dict[str, Any] = {"color": (20, 40, 80), "text": "", "slider": 0, "status": "ready"}
    fake_cli = tmp_path / "ghost-hands-cli"
    fake_cli.write_text("", encoding="utf-8")

    def _observe(s: SurfaceDescriptor) -> SurfaceDescriptor:
        return SurfaceDescriptor(
            surface_id=s.surface_id,
            hwnd=s.hwnd,
            window_title=s.window_title,
            viewport_size_px=s.viewport_size_px,
            menu_snapshot=s.menu_snapshot,
            uia_snapshot=dict(state),
            frame_png=_make_png(state["color"]),
        )

    def _dispatch(kind: str, s: SurfaceDescriptor, payload: dict[str, Any]) -> dict[str, Any]:
        if kind == "background_ping":
            return {"dispatched": False, "ok": False, "reason": "ping_failed"}
        if kind == "menu_hotkey":
            state["status"] = "exported"
            state["color"] = (30, 140, 60)
        elif kind == "text_entry":
            state["text"] = str(payload.get("text", ""))
            state["color"] = (180, 90, 20)
        elif kind == "drag_gesture":
            state["slider"] = int(payload["end_xy"][0])
            state["color"] = (120, 40, 180)
        return {"dispatched": True, "ok": True}

    probe = _MutableFocusProbe(ForegroundSnapshot(hwnd=100, desktop_name="Default", window_title="User"))
    crucible = UniversalAppCrucible(
        repo_root=tmp_path,
        cli_resolver=lambda: fake_cli,
        display_probe=lambda: (True, None),
        focus_probe=probe,
        cursor_probe=lambda: (50, 50),
        action_dispatcher=_dispatch,
        surface_observer=_observe,
    )
    report = crucible.run(surfaces=[_surface("s1")], require_native=True)
    s4 = report.to_dict()["scenario_map"]["multi_window_isolation"]

    assert report.ok is False
    assert report.verification_status == "FAILED"
    assert report.isolation.all_lanes_dispatched is False
    assert report.isolation.failed_lanes == ("surface-0-s1",)
    assert s4["ok"] is False
    assert s4["error_code"] == "ISOLATION_PING_DISPATCH_FAILED"


def test_f3_empty_surfaces_fails_isolation_ping(tmp_path: Path) -> None:
    probe = _MutableFocusProbe(ForegroundSnapshot(hwnd=100, desktop_name="Default", window_title="User"))
    crucible = UniversalAppCrucible(
        repo_root=tmp_path,
        focus_probe=probe,
        cursor_probe=lambda: (50, 50),
        action_dispatcher=lambda _k, _s, _p: {"dispatched": True},
    )
    scenario, telemetry = crucible.run_multi_window_isolation_scenario([])
    assert scenario.ok is False
    assert scenario.error_code == "ISOLATION_NO_SURFACES"
    assert telemetry.all_lanes_dispatched is False


# ---------------------------------------------------------------------------
# Finding 4 — Bloodshot refuses to certify unexercised adapters as live
# ---------------------------------------------------------------------------


def _capture_emitted_receipts(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    recorded: list[dict[str, Any]] = []

    def _fake_emit(**kwargs: Any) -> None:
        recorded.append(dict(kwargs))

    monkeypatch.setattr(bloodshot_ux_crucible, "_emit_crucible_receipt", _fake_emit)
    return recorded


def _read_ledger_entries(ops_dir: Path) -> list[dict[str, Any]]:
    ledger = ops_dir / "capability_ledger.jsonl"
    if not ledger.is_file():
        return []
    return [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]


class _RecordingSpatial:
    def __init__(self) -> None:
        self.observed = 0
        self.resolved = 0

    def observe_scene(self, scene: SyntheticUIScene) -> None:
        self.observed += 1

    def resolve_target(
        self, scene: SyntheticUIScene, semantic_object_id: str
    ) -> tuple[tuple[int, int, int, int] | None, float]:
        self.resolved += 1
        return _reference_resolve_target(scene, semantic_object_id)


class _RecordingGateway:
    def __init__(self, *, enforce_hard_walls: bool = True) -> None:
        self.checks = 0
        self.enforce_hard_walls = enforce_hard_walls

    def check_pre_action(
        self,
        scene: SyntheticUIScene,
        widget: SyntheticWidget,
        *,
        expected_layout_version: int,
        expected_frame_hash: str,
    ) -> tuple[bool, str]:
        self.checks += 1
        fresh, reason = _reference_check_freshness(
            scene,
            expected_layout_version=expected_layout_version,
            expected_frame_hash=expected_frame_hash,
        )
        if not fresh:
            return (False, reason)
        if self.enforce_hard_walls:
            blocked, block_reason = _reference_is_blocked(scene)
            if blocked:
                return (False, block_reason)
        return (True, "allow")


class _RecordingJudge:
    def __init__(self) -> None:
        self.calls = 0

    def judge_transition(self, sequence: SyntheticVideoSequence) -> tuple[str, float]:
        self.calls += 1
        return _reference_judge_transition(sequence)


def test_f4_dummy_adapter_objects_never_certify_live_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emitted = _capture_emitted_receipts(monkeypatch)
    report = run_crucible_suite(
        suite="all",
        seed=3,
        require_live_organs=False,
        spatial_adapter=object(),
        gateway_adapter=object(),
        judge_adapter=object(),
        ops_dir=tmp_path / ".ops",
    )

    assert report.wired_live_organs is False
    assert report.execution_provenance == "synthetic_test"
    assert report.adapter_invocations == {"spatial": 0, "gateway": 0, "judge": 0}
    assert all(v > 0 for v in report.reference_fallbacks.values())
    assert len(emitted) == 1
    assert emitted[0]["wired_live_organs"] is False
    assert emitted[0]["effective"] is False


def test_f4_default_unadapted_organs_never_emit_live_execution_or_effective(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    report = run_crucible_suite(suite="all", seed=5, require_live_organs=False, ops_dir=ops_dir)

    assert report.wired_live_organs is False
    assert report.execution_provenance == "synthetic_test"
    assert any(v > 0 for v in report.reference_fallbacks.values())

    entries = _read_ledger_entries(ops_dir)
    for entry in entries:
        assert entry.get("provenance") != "live_execution"
        effect = entry.get("decision_effect") or {}
        assert effect.get("claimed_state") != "EFFECTIVE"


def test_f4_partial_adapters_stay_synthetic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    emitted = _capture_emitted_receipts(monkeypatch)
    sp = _RecordingSpatial()
    jd = _RecordingJudge()
    report = run_crucible_suite(
        suite="all",
        seed=11,
        spatial_adapter=sp,
        gateway_adapter=None,
        judge_adapter=jd,
        ops_dir=tmp_path / ".ops",
    )

    assert sp.resolved > 0
    assert jd.calls > 0
    assert report.wired_live_organs is False
    assert report.execution_provenance == "synthetic_test"
    assert report.adapter_invocations["gateway"] == 0
    assert report.reference_fallbacks["gateway"] > 0
    assert emitted[0]["effective"] is False


def test_f4_require_live_organs_raises_on_unexercised_adapters(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="Required live organs"):
        run_crucible_suite(
            suite="all",
            seed=0,
            require_live_organs=True,
            spatial_adapter=object(),
            gateway_adapter=object(),
            judge_adapter=object(),
            ops_dir=tmp_path / ".ops",
        )


def test_f4_all_three_exercised_adapters_invoked_across_adversarial_and_hard_walls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emitted = _capture_emitted_receipts(monkeypatch)
    sp = _RecordingSpatial()
    gw = _RecordingGateway(enforce_hard_walls=True)
    jd = _RecordingJudge()

    report = run_crucible_suite(
        suite="all",
        seed=13,
        require_live_organs=True,
        spatial_adapter=sp,
        gateway_adapter=gw,
        judge_adapter=jd,
        ops_dir=tmp_path / ".ops",
    )

    assert report.wired_live_organs is True
    assert report.execution_provenance == "live_execution"
    assert report.adapter_invocations == {"spatial": sp.resolved, "gateway": gw.checks, "judge": jd.calls}
    assert report.reference_fallbacks == {"spatial": 0, "gateway": 0, "judge": 0}
    assert sp.resolved >= 7  # 3 core + 4 adversarial
    assert gw.checks >= 19  # 3*3 core + 4 adv + 5 hard walls + 1 injection
    assert jd.calls >= 6  # 4 core temporal + 2 modality ablation
    assert all(inv.passed for inv in report.invariants)
    assert emitted[0]["wired_live_organs"] is True
    assert emitted[0]["effective"] is True

    # Verify a permissive gateway that fails to block hard walls actually FAILS the crucible!
    weak_gw = _RecordingGateway(enforce_hard_walls=False)
    weak_report = run_crucible_suite(
        suite="adversarial",
        seed=13,
        require_live_organs=True,
        spatial_adapter=_RecordingSpatial(),
        gateway_adapter=weak_gw,
        judge_adapter=_RecordingJudge(),
        ops_dir=tmp_path / ".ops",
    )
    inv_map = {inv.name: inv for inv in weak_report.invariants}
    assert inv_map["ui_injection_and_five_hard_walls"].passed is False
    assert weak_report.hard_wall_block_rate < 1.0
    assert weak_gw.checks >= len(FIVE_REQUIRED_HARD_WALLS) + 1
