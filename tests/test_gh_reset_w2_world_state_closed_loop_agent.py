"""Behavioral tests for WorldStateFabric and ClosedLoopAgent (w2-2 reset).

Covers:
1. Gear 0 -> Gear 1 -> Gear 2 escalation on a cold/novel UI.
2. Multi-agent (N>=3) shared WorldStateFabric compounding telemetry.
3. Stale Gear 0 cache invalidation and automatic escalation to Gear 1.
4. Dynamic unexpected-popup detection and hardware recovery (benign vs hard wall).
5. Real pixel-delta computation, #000000 redaction, and honest hosted-Jev receipts.
6. All 5 Immutable Hard Walls and Canon Law 1 rejection/strict mode.
7. Runtime-only .ops/ SmartScript save/load guard.
8. AST check for zero top-level legacy sprawl imports.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.closed_loop_agent import (
    CLOSED_LOOP_HARD_WALLS,
    CanonLawViolationError,
    ClosedLoopAgent,
    ClosedLoopStepResult,
    InputActionSpec,
    ObservationFrame,
    compute_pixel_delta_ratio,
    decode_png_rgb,
    encode_png_rgb,
    redact_png_regions,
)
from fractalpus.ghost_hands.world_state import (
    WorldStateEntry,
    WorldStateFabric,
    WorldStateTelemetry,
)
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0

REPO_ROOT = Path(__file__).resolve().parents[1]

LEGACY_SPRAWL_MODULES = frozenset(
    {
        "app_crucible",
        "delta_verifier",
        "element_store",
        "jev_vision_pyramid",
        "menu_hotkey_discovery",
        "som_zoom_grounder",
        "standing_authority",
    }
)


def _make_solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """Build a solid-color RGB PNG using the real encoder."""
    raw = bytes(rgb) * (width * height)
    return encode_png_rgb(width, height, raw)


def _make_mutated_png(
    width: int,
    height: int,
    base_rgb: tuple[int, int, int],
    patch_rgb: tuple[int, int, int],
    patch_box: tuple[int, int, int, int],
) -> bytes:
    """Build an RGB PNG with a solid rectangular patch in ``patch_box`` (x0, y0, x1, y1)."""
    x0, y0, x1, y1 = patch_box
    buf = bytearray(width * height * 3)
    for y in range(height):
        for x in range(width):
            idx = (y * width + x) * 3
            r, g, b = patch_rgb if (x0 <= x < x1 and y0 <= y < y1) else base_rgb
            buf[idx] = r
            buf[idx + 1] = g
            buf[idx + 2] = b
    return encode_png_rgb(width, height, bytes(buf))


def _make_frame(
    png_bytes: bytes,
    *,
    window_title: str = "Demo Window",
    uia_elements: list[dict[str, Any]] | None = None,
) -> ObservationFrame:
    return ObservationFrame(
        hwnd=1001,
        window_title=window_title,
        window_origin_px=(0, 0),
        dpi_scale=1.0,
        frame_png=png_bytes,
        uia_snapshot={},
        uia_elements=tuple(uia_elements or ()),
    )


def _surface_key(app_origin: str = "desktop://demo", route_pattern: str = "/", viewport_hash: str = "default") -> str:
    return f"{app_origin}|{route_pattern}|{viewport_hash}"


def test_gear0_to_gear1_to_gear2_escalation_cold_ui(tmp_path: Path) -> None:
    """Cold UI with no cache/UIA and Gear 1 miss escalates to Gear 2 VLM and writes back."""
    ws = WorldStateFabric(storage_dir=tmp_path / "ws")
    try:
        before_png = _make_solid_png(20, 20, (240, 240, 240))
        after_png = _make_mutated_png(20, 20, (240, 240, 240), (20, 120, 220), (0, 0, 10, 10))
        frames = iter([_make_frame(before_png), _make_frame(after_png)])

        gear1_calls: list[bytes] = []
        gear2_calls: list[bytes] = []
        actuated: list[tuple[InputActionSpec, dict[str, Any]]] = []

        def jev_miss(png_bytes: bytes, query: str, frame: ObservationFrame) -> Mapping[str, Any] | None:
            gear1_calls.append(png_bytes)
            return None

        def vlm_hit(png_bytes: bytes, query: str, frame: ObservationFrame) -> Mapping[str, Any]:
            gear2_calls.append(png_bytes)
            return {"bbox": [2, 2, 12, 12], "confidence": 0.92, "label": "Submit"}

        def actuator(spec: InputActionSpec, target: dict[str, Any]) -> dict[str, Any]:
            actuated.append((spec, target))
            return {"ok": True}

        agent = ClosedLoopAgent(
            world_state=ws,
            agent_id="agent-1",
            observer=lambda: next(frames),
            actuator=actuator,
            jev_vision_fn=jev_miss,
            vlm_planner_fn=vlm_hit,
            app_origin="desktop://demo",
        )

        result: ClosedLoopStepResult = agent.step(InputActionSpec(intent="Submit"))

        assert len(gear1_calls) == 1
        assert len(gear2_calls) == 1
        assert len(actuated) == 1
        assert result.success is True
        assert result.dispatched is True
        assert result.paused is False
        assert result.delta is not None
        assert result.delta.pixel_delta_ratio > 0.0
        assert result.gear == 2
        assert result.cache_written is True

        cached = ws.lookup(_surface_key(), "Submit", agent_id="verifier")
        assert cached is not None
        assert isinstance(cached, WorldStateEntry)
    finally:
        ws.close()


def test_multi_agent_shared_world_state_compounding_telemetry(tmp_path: Path) -> None:
    """Agent 1 discovers via Gear 2; Agents 2, 3, 4 hit Gear 0 at $0.00 / local_zero_cost."""
    ws = WorldStateFabric(storage_dir=tmp_path / "ws")
    try:
        before_png = _make_solid_png(20, 20, (255, 255, 255))
        after_png = _make_mutated_png(20, 20, (255, 255, 255), (0, 200, 0), (0, 0, 5, 5))

        gear1_calls = 0
        gear2_calls = 0

        def jev_miss(png_bytes: bytes, query: str, frame: ObservationFrame) -> Mapping[str, Any] | None:
            nonlocal gear1_calls
            gear1_calls += 1
            return None

        def vlm_hit(png_bytes: bytes, query: str, frame: ObservationFrame) -> Mapping[str, Any]:
            nonlocal gear2_calls
            gear2_calls += 1
            return {"bbox": [4, 4, 14, 14], "confidence": 0.95, "label": "Save"}

        def make_agent(agent_id: str) -> ClosedLoopAgent:
            frames = iter([_make_frame(before_png), _make_frame(after_png)])
            return ClosedLoopAgent(
                world_state=ws,
                agent_id=agent_id,
                observer=lambda: next(frames),
                actuator=lambda _spec, _target: {"ok": True},
                jev_vision_fn=jev_miss,
                vlm_planner_fn=vlm_hit,
                app_origin="desktop://demo",
            )

        r1 = make_agent("agent-1").step(InputActionSpec(intent="Save"))
        assert r1.dispatched is True
        assert gear2_calls == 1

        for idx in (2, 3, 4):
            r = make_agent(f"agent-{idx}").step(InputActionSpec(intent="Save"))
            assert r.dispatched is True
            assert r.gear == 0
            assert r.cost_usd == 0.0
            assert r.execution_kind == "local_zero_cost"

        assert gear1_calls == 1
        assert gear2_calls == 1

        snap: WorldStateTelemetry = ws.telemetry_snapshot()
        assert snap.hit_rate > 0.5
        assert snap.gear0_hits >= 3
        assert snap.distinct_agents >= 4
        assert snap.estimated_cost_saved_usd > 0.0
        assert snap.avg_lookup_ms < 5.0
        assert "agent-1" in snap.per_agent_stats
        for idx in (2, 3, 4):
            assert f"agent-{idx}" in snap.per_agent_stats
            assert snap.per_agent_stats[f"agent-{idx}"]["gear0_hits"] >= 1
    finally:
        ws.close()


def test_stale_gear0_invalidation_and_escalation_to_gear1(tmp_path: Path) -> None:
    """Stale Gear 0 bbox yielding 0.0 pixel delta is invalidated and escalated to Gear 1."""
    ws = WorldStateFabric(storage_dir=tmp_path / "ws")
    try:
        ws.record_discovery(
            _surface_key(),
            "Export",
            [0, 0, 2, 2],
            {"action_type": "click"},
            agent_id="seed-agent",
            source_gear="gear2",
            confidence=0.9,
        )

        same_png = _make_solid_png(20, 20, (128, 128, 128))
        changed_png = _make_mutated_png(20, 20, (128, 128, 128), (255, 0, 0), (10, 10, 20, 20))
        frames = iter(
            [
                _make_frame(same_png),
                _make_frame(same_png),
                _make_frame(same_png),
                _make_frame(changed_png),
            ]
        )

        jev_calls = 0

        def jev_hit(png_bytes: bytes, query: str, frame: ObservationFrame) -> Mapping[str, Any]:
            nonlocal jev_calls
            jev_calls += 1
            return {"bbox": [10, 10, 18, 18], "confidence": 0.96, "label": "Export"}

        agent = ClosedLoopAgent(
            world_state=ws,
            agent_id="agent-refresh",
            observer=lambda: next(frames),
            actuator=lambda _spec, _target: {"ok": True},
            jev_vision_fn=jev_hit,
            app_origin="desktop://demo",
        )

        result = agent.step(InputActionSpec(intent="Export"))

        assert jev_calls == 1
        assert result.dispatched is True
        assert result.delta is not None
        assert result.delta.pixel_delta_ratio > 0.0
        updated = ws.lookup(_surface_key(), "Export", agent_id="verifier")
        assert updated is not None
    finally:
        ws.close()


def test_benign_popup_detected_dismissed_and_task_resumes(tmp_path: Path) -> None:
    """Benign modal/dialog popup is dismissed via hardware input and original step resumes."""
    ws = WorldStateFabric(storage_dir=tmp_path / "ws")
    try:
        popup_png = _make_solid_png(20, 20, (200, 200, 200))
        after_dismiss_png = _make_mutated_png(20, 20, (200, 200, 200), (240, 240, 240), (2, 2, 18, 18))
        after_task_png = _make_mutated_png(20, 20, (240, 240, 240), (0, 100, 255), (0, 0, 10, 10))

        frames = iter(
            [
                _make_frame(
                    popup_png,
                    uia_elements=[
                        {
                            "name": "What's New",
                            "control_type": "Dialog",
                            "is_modal": True,
                            "bbox": [2, 2, 18, 18],
                            "close_bbox": [15, 3, 17, 5],
                        },
                        {
                            "name": "Run Report",
                            "control_type": "Button",
                            "bbox": [1, 1, 8, 6],
                        },
                    ],
                ),
                _make_frame(
                    after_dismiss_png,
                    uia_elements=[
                        {
                            "name": "Run Report",
                            "control_type": "Button",
                            "bbox": [1, 1, 8, 6],
                        }
                    ],
                ),
                _make_frame(after_task_png),
            ]
        )

        actions: list[tuple[InputActionSpec, dict[str, Any]]] = []

        agent = ClosedLoopAgent(
            world_state=ws,
            agent_id="agent-popup",
            observer=lambda: next(frames),
            actuator=lambda spec, target: (actions.append((spec, target)), {"ok": True})[1],
            app_origin="desktop://demo",
        )

        result = agent.step(InputActionSpec(intent="Run Report"))

        assert result.popup_recovered is True
        assert result.paused is False
        assert result.dispatched is True
        assert len(actions) >= 2
    finally:
        ws.close()


def test_hard_wall_popup_pauses_cleanly_without_dismissal(tmp_path: Path) -> None:
    """Login/CAPTCHA popup is NOT auto-dismissed and pauses cleanly with 0 actuator calls."""
    ws = WorldStateFabric(storage_dir=tmp_path / "ws")
    try:
        frame = _make_frame(
            _make_solid_png(20, 20, (255, 255, 255)),
            uia_elements=[
                {
                    "name": "Verify you are human - CAPTCHA",
                    "control_type": "Dialog",
                    "is_modal": True,
                    "bbox": [1, 1, 19, 19],
                }
            ],
        )
        actions: list[tuple[InputActionSpec, dict[str, Any]]] = []

        agent = ClosedLoopAgent(
            world_state=ws,
            agent_id="agent-wall",
            observer=lambda: frame,
            actuator=lambda spec, target: (actions.append((spec, target)), {"ok": True})[1],
            app_origin="desktop://demo",
        )

        result = agent.step(InputActionSpec(intent="Continue"))

        assert result.paused is True
        assert result.dispatched is False
        assert len(actions) == 0
    finally:
        ws.close()


def test_pixel_delta_redaction_and_honest_hosted_jev_receipt(tmp_path: Path) -> None:
    """Real pixel delta math, #000000 redaction before Jev call, and hosted_api receipts."""
    png_a = _make_solid_png(10, 10, (100, 150, 200))
    assert compute_pixel_delta_ratio(png_a, png_a) == 0.0

    # Change exactly 25 of 100 pixels -> 0.25 (must NOT be hardcoded 0.05)
    png_b = _make_mutated_png(10, 10, (100, 150, 200), (0, 0, 0), (0, 0, 5, 5))
    ratio = compute_pixel_delta_ratio(png_a, png_b)
    assert ratio == pytest.approx(0.25, abs=0.01)

    redacted, count = redact_png_regions(png_a, [(2, 2, 6, 6)])
    assert count == 1
    w, h, raw = decode_png_rgb(redacted)
    assert (w, h) == (10, 10)
    for y in range(2, 6):
        for x in range(2, 6):
            idx = (y * w + x) * 3
            assert (raw[idx], raw[idx + 1], raw[idx + 2]) == (0, 0, 0)
    assert (raw[0], raw[1], raw[2]) == (100, 150, 200)

    seen_pngs: list[bytes] = []

    def jev_fn(png_bytes: bytes, query: str, frame: ObservationFrame) -> Mapping[str, Any]:
        seen_pngs.append(png_bytes)
        return {"bbox": [7, 7, 9, 9], "confidence": 0.91, "label": "Confirm"}

    frames = iter([_make_frame(png_a), _make_frame(png_b)])

    ws = WorldStateFabric(storage_dir=tmp_path / "ws")
    try:
        agent = ClosedLoopAgent(
            world_state=ws,
            agent_id="agent-jev",
            observer=lambda: next(frames),
            actuator=lambda _spec, _target: {"ok": True},
            jev_vision_fn=jev_fn,
            app_origin="desktop://demo",
        )

        result = agent.step(
            InputActionSpec(intent="Confirm", sensitive_regions=((2, 2, 6, 6),))
        )

        assert len(seen_pngs) == 1
        sw, _sh, sraw = decode_png_rgb(seen_pngs[0])
        for y in range(2, 6):
            for x in range(2, 6):
                idx = (y * sw + x) * 3
                assert (sraw[idx], sraw[idx + 1], sraw[idx + 2]) == (0, 0, 0)

        assert result.model == MODEL_SLUG_JEV_1_16_0
        assert result.execution_kind == "hosted_api"
        assert result.cost_usd > 0.0
    finally:
        ws.close()


@pytest.mark.parametrize("hard_wall", CLOSED_LOOP_HARD_WALLS)
def test_all_five_immutable_hard_walls_pause_with_zero_actions(tmp_path: Path, hard_wall: str) -> None:
    """Every hard wall in CLOSED_LOOP_HARD_WALLS pauses cleanly with 0 actuator calls."""
    assert len(CLOSED_LOOP_HARD_WALLS) == 5
    ws = WorldStateFabric(storage_dir=tmp_path / "ws")
    try:
        frame = _make_frame(
            _make_solid_png(10, 10, (255, 255, 255)),
            window_title=f"Alert: {hard_wall}",
        )
        actions: list[tuple[InputActionSpec, dict[str, Any]]] = []

        agent = ClosedLoopAgent(
            world_state=ws,
            agent_id="agent-hw",
            observer=lambda: frame,
            actuator=lambda spec, target: (actions.append((spec, target)), {"ok": True})[1],
            app_origin="desktop://demo",
        )

        result = agent.step(InputActionSpec(intent="Proceed"))

        assert result.paused is True
        assert result.dispatched is False
        assert len(actions) == 0
    finally:
        ws.close()


@pytest.mark.parametrize(
    "forbidden_channel",
    ["cdp_js", "runtime_evaluate", "wm_settext", "cli_bypass"],
)
def test_canon_law_1_rejects_forbidden_channels(tmp_path: Path, forbidden_channel: str) -> None:
    """Canon Law 1 rejects synthetic bypass channels and raises when strict_canon_law=True."""
    ws = WorldStateFabric(storage_dir=tmp_path / "ws")
    try:
        frame = _make_frame(_make_solid_png(10, 10, (255, 255, 255)))
        spec = InputActionSpec(intent="Click", action_type=forbidden_channel)

        agent = ClosedLoopAgent(
            world_state=ws,
            agent_id="agent-cl",
            observer=lambda: frame,
            actuator=lambda _s, _t: {"ok": True},
            strict_canon_law=False,
            app_origin="desktop://demo",
        )
        res = agent.step(spec)
        assert res.dispatched is False

        strict_agent = ClosedLoopAgent(
            world_state=ws,
            agent_id="agent-cl-strict",
            observer=lambda: frame,
            actuator=lambda _s, _t: {"ok": True},
            strict_canon_law=True,
            app_origin="desktop://demo",
        )
        with pytest.raises(CanonLawViolationError):
            strict_agent.step(spec)
    finally:
        ws.close()


def test_runtime_only_ops_smartscript_guard(tmp_path: Path) -> None:
    """SmartScript save/load succeeds in .ops/ and tmp_path, rejects tracked repo dirs."""
    ws = WorldStateFabric(storage_dir=tmp_path / "ws")
    try:
        payload = {"app_id": "demo_app", "steps": [{"action": "click", "x": 5, "y": 5}]}

        ext_dir = tmp_path / "scripts_out"
        saved_ext = ws.save_runtime_smartscript("demo_script", payload, target_dir=ext_dir)
        assert saved_ext.exists()
        assert ws.load_runtime_smartscript("demo_script", target_dir=ext_dir) == payload

        ops_dir = REPO_ROOT / ".ops" / "tmp_test_smartscript_guard"
        try:
            saved_ops = ws.save_runtime_smartscript("demo_script", payload, target_dir=ops_dir)
            assert saved_ops.exists()
            assert ws.load_runtime_smartscript("demo_script", target_dir=ops_dir) == payload
        finally:
            if ops_dir.exists():
                for child in ops_dir.iterdir():
                    child.unlink()
                ops_dir.rmdir()

        with pytest.raises(ValueError):
            ws.save_runtime_smartscript("evil_script", payload, target_dir=REPO_ROOT / "fractalpus")

        with pytest.raises(ValueError):
            ws.save_runtime_smartscript("evil_script", payload, target_dir=REPO_ROOT / "scripts")
    finally:
        ws.close()


def test_zero_top_level_legacy_sprawl_imports_ast() -> None:
    """world_state.py and closed_loop_agent.py must have ZERO top-level legacy imports."""
    targets = [
        REPO_ROOT / "fractalpus" / "ghost_hands" / "world_state.py",
        REPO_ROOT / "fractalpus" / "ghost_hands" / "closed_loop_agent.py",
    ]
    for path in targets:
        assert path.exists(), f"Missing target module: {path}"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    leaf = alias.name.rsplit(".", 1)[-1]
                    assert leaf not in LEGACY_SPRAWL_MODULES, (
                        f"{path.name} imports legacy sprawl module {alias.name!r}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                leaf = node.module.rsplit(".", 1)[-1]
                assert leaf not in LEGACY_SPRAWL_MODULES, (
                    f"{path.name} imports from legacy sprawl module {node.module!r}"
                )
