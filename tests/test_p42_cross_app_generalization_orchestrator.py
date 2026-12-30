"""Tests for P42-4 (#5247) Unified Zero-Overfitting Cross-App Vision-Motor Orchestration."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.ghost_hands.choreographer import (
    CanonLawViolationError,
    ChoreographyLaneSpec,
    ChoreographyPlan,
    CrossAppHandoffArtifact,
    CrossAppStepReceipt,
    MultiAppChoreographer,
    UniversalControlLandmark,
    UniversalPerceptionResolver,
    VisualAssertionError,
    validate_canon_law_1,
)
from fractalpus.ghost_hands.pool_scheduler import (
    SURFACE_DESKTOP_HDESK,
)
from fractalpus.ghost_hands.tier_policy import TierPolicy
from fractalpus.ghost_hands.universal_apps import (
    DiscoveredApp,
    DiscoveryReceipt,
)
from fractalpus.smartscripts.cross_app_composer import (
    CrossAppHandoffSpec,
    CrossAppSmartScriptComposer,
    compose_cross_app_smartscript,
)

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _make_four_app_discovery() -> DiscoveryReceipt:
    return DiscoveryReceipt(
        apps=[
            DiscoveredApp(
                app_id="ide_workbench",
                display_name="IDE Workbench",
                executable_path="/opt/ide_workbench/bin/ide",
                domain="ide_code",
                channels=["uia", "isolated_hdesk"],
            ),
            DiscoveredApp(
                app_id="cad_studio_3d",
                display_name="CAD Studio 3D",
                executable_path="/opt/cad_studio_3d/bin/cad",
                domain="3d_render",
                channels=["uia", "isolated_hdesk", "wgc_dxgi_vision"],
            ),
            DiscoveredApp(
                app_id="daw_mixer",
                display_name="DAW Mixer",
                executable_path="/opt/daw_mixer/bin/daw",
                domain="daw_audio",
                channels=["uia", "isolated_hdesk", "wgc_dxgi_vision"],
            ),
            DiscoveredApp(
                app_id="private_chrome",
                display_name="Private Chrome",
                executable_path="/opt/private_chrome/chrome",
                domain="browser",
                channels=["cdp", "uia"],
            ),
        ],
        platform_os="windows",
        timestamp_utc="2026-12-30T00:00:00Z",
    )


def test_zero_overfitting_cross_app_ide_cad_daw_browser_orchestration(
    tmp_path: Path,
) -> None:
    discovery = _make_four_app_discovery()
    goal = (
        "Coordinate ide_workbench, cad_studio_3d, daw_mixer, and private_chrome "
        "to build a verified cross-app production artifact."
    )
    receipt = compose_cross_app_smartscript(
        goal,
        registry=discovery,
    )

    assert receipt.jev_model_slug == MODEL_SLUG_JEV_1_16_0
    assert len(receipt.handoffs) == 3
    assert all(isinstance(h, CrossAppHandoffSpec) for h in receipt.handoffs)

    # Verify chained stage 1 -> 2 -> 3 -> 4 handoffs.
    assert receipt.handoffs[0].from_app_id == "ide_workbench"
    assert receipt.handoffs[0].to_app_id == "cad_studio_3d"
    assert receipt.handoffs[1].from_app_id == "cad_studio_3d"
    assert receipt.handoffs[1].to_app_id == "daw_mixer"
    assert receipt.handoffs[2].from_app_id == "daw_mixer"
    assert receipt.handoffs[2].to_app_id == "private_chrome"

    act_nodes = [n for n in receipt.plan.nodes if n.kind == "ghost_hands_act"]
    assert len(act_nodes) == 4
    for node in act_nodes:
        assert node.spec["hardware_input_only"] is True
        assert node.spec["zero_hardcoded_coordinates"] is True
        assert node.spec["vision_landmark_model"] == MODEL_SLUG_JEV_1_16_0
        assert node.spec["execution_law"] == "canon_law_1_hybrid_read_hardware_write"

    a11y_snapshots: dict[str, list[dict[str, Any]]] = {
        "ide_workbench": [
            {"id": "ide-build", "name": "Build Project", "role": "button", "bbox": [10, 20, 120, 50]}
        ],
        "cad_studio_3d": [
            {"id": "cad-export", "name": "Export Mesh", "role": "button", "bbox": [30, 40, 160, 80]}
        ],
        "daw_mixer": [
            {"id": "daw-bounce", "name": "Bounce Master", "role": "button", "bbox": [50, 60, 180, 95]}
        ],
        "private_chrome": [],
    }

    vision_calls: list[tuple[str, str]] = []

    def _vision_landmark_fn(
        query: str,
        app_id: str,
        frame_context: Mapping[str, Any] | None,
    ) -> dict[str, Any] | None:
        vision_calls.append((query, app_id))
        return {
            "control_id": f"jev-{app_id}-upload",
            "label": "Upload Bundle",
            "bbox": [100, 200, 260, 240],
            "confidence": 0.94,
        }

    resolver = UniversalPerceptionResolver(vision_landmark_fn=_vision_landmark_fn)
    received_upstream: dict[str, dict[str, Any]] = {}

    def _make_stage_executor(stage_label: str):
        def _execute(
            action: str,
            inputs: dict[str, Any],
            landmark: UniversalControlLandmark | None,
        ) -> dict[str, Any]:
            received_upstream[stage_label] = dict(inputs)
            return {
                "stage": stage_label,
                "action": action,
                "landmark_id": landmark.control_id if landmark else None,
                "upstream_keys": sorted(inputs.keys()),
            }

        return _execute

    stage_executors = {
        "ide_workbench": _make_stage_executor("ide_workbench"),
        "cad_studio_3d": _make_stage_executor("cad_studio_3d"),
        "daw_mixer": _make_stage_executor("daw_mixer"),
        "private_chrome": _make_stage_executor("private_chrome"),
    }
    control_queries = {
        "ide_workbench": "Build Project",
        "cad_studio_3d": "Export Mesh",
        "daw_mixer": "Bounce Master",
        "private_chrome": "Upload Bundle",
    }

    choreo = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / ".ops" / "artifacts",
        tier_policy=TierPolicy(
            repo_root=tmp_path,
            allowlisted_origins=(
                "app://ide_workbench",
                "app://cad_studio_3d",
                "app://daw_mixer",
                "app://private_chrome",
                "https://private_chrome.local",
            ),
        ),
    )
    result = choreo.execute_composition(
        receipt,
        stage_executors=stage_executors,
        perception_resolver=resolver,
        a11y_snapshots=a11y_snapshots,
        control_queries=control_queries,
    )

    assert result["status"] == "SUCCEEDED"
    assert result["canon_law_1_enforced"] is True
    assert result["jev_model_slug"] == MODEL_SLUG_JEV_1_16_0

    step_receipts = result["step_receipts"]
    assert len(step_receipts) == 4
    for sr in step_receipts:
        assert isinstance(sr, CrossAppStepReceipt)
        assert sr.hardware_input_channel == "os_hardware_input"
        assert sr.canon_law_1_verified is True
        assert sr.jev_model_slug == MODEL_SLUG_JEV_1_16_0
        assert _HEX64_RE.match(sr.receipt_sha256)

    handoff_artifacts = result["handoff_artifacts"]
    assert len(handoff_artifacts) == 3
    for ha in handoff_artifacts:
        assert isinstance(ha, CrossAppHandoffArtifact)
        assert _HEX64_RE.match(ha.content_sha256)

    # Downstream stages must receive upstream artifact payloads.
    assert received_upstream["cad_studio_3d"]
    assert received_upstream["daw_mixer"]
    assert received_upstream["private_chrome"]
    assert any(app_id == "private_chrome" for _, app_id in vision_calls)


@pytest.mark.parametrize(
    "banned_shortcut",
    [
        "blender --background --python render.py",
        "import bpy; bpy.ops.render.render()",
        "fluidsynth -ni soundfont.sf2 track.mid",
        "reaper -renderproject session.rpp",
        "SendMessage(hwnd, WM_SETTEXT, 0, text)",
        "cdp.send('Runtime.evaluate', {'expression': 'click()'})",
        "urllib.request.urlretrieve('https://example.test/asset.zip', 'out.zip')",
        "curl -L https://example.test/asset.zip -o out.zip",
    ],
)
def test_canon_law_1_rejects_all_banned_hollowing_shortcuts(
    tmp_path: Path,
    banned_shortcut: str,
) -> None:
    with pytest.raises(CanonLawViolationError):
        validate_canon_law_1(banned_shortcut, context="unit_test")

    discovery = _make_four_app_discovery()

    # Rejected in compose_cross_app_smartscript goal.
    with pytest.raises(CanonLawViolationError):
        compose_cross_app_smartscript(banned_shortcut, registry=discovery)

    # Rejected in s2_planner_fn action.
    composer = CrossAppSmartScriptComposer(
        s2_planner_fn=lambda _goal, _apps: {
            "actions": {"ide_workbench": banned_shortcut}
        },
    )
    with pytest.raises(CanonLawViolationError):
        composer.compose(
            "Coordinate ide_workbench cleanly",
            registry=discovery,
        )

    # Rejected in MultiAppChoreographer.run on a ChoreographyLaneSpec.
    choreo = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / ".ops" / "artifacts",
        tier_policy=TierPolicy(
            repo_root=tmp_path,
            allowlisted_origins=(
                "app://ide_workbench",
                "app://cad_studio_3d",
                "app://daw_mixer",
                "app://private_chrome",
                "https://private_chrome.local",
            ),
        ),
    )
    plan = ChoreographyPlan(
        plan_id="plan-banned-shortcut",
        lanes=(
            ChoreographyLaneSpec(
                lane_id="lane_01",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="app://ide_workbench",
                action=banned_shortcut,
                target="ide_workbench",
            ),
        ),
    )
    with pytest.raises(CanonLawViolationError):
        choreo.run(plan)


def test_universal_perception_resolver_uia_x11_and_jev_vision_fallback() -> None:
    resolver_uia = UniversalPerceptionResolver()
    lm_uia = resolver_uia.resolve(
        "Export Mesh",
        app_id="cad_studio_3d",
        a11y_nodes=[
            {"id": "btn-1", "name": "Export Mesh", "role": "button", "bbox": [1, 2, 30, 40]}
        ],
        perception_backend="uia_readonly",
    )
    assert isinstance(lm_uia, UniversalControlLandmark)
    assert lm_uia.perception_source == "uia_readonly"
    assert lm_uia.hardware_input_channel == "os_hardware_input"
    assert lm_uia.zero_hardcoded_coords is True
    assert lm_uia.vision_model_slug == MODEL_SLUG_JEV_1_16_0

    lm_x11 = resolver_uia.resolve(
        "Mixer Fader",
        app_id="daw_mixer",
        a11y_nodes=[
            {"id": "fdr-1", "label": "Mixer Fader", "role": "slider", "bbox": [5, 6, 50, 90]}
        ],
        perception_backend="x11_readonly",
    )
    assert lm_x11.perception_source == "x11_readonly"
    assert lm_x11.hardware_input_channel == "os_hardware_input"
    assert lm_x11.zero_hardcoded_coords is True

    resolver_vision = UniversalPerceptionResolver(
        vision_landmark_fn=lambda q, app_id, _ctx: {
            "control_id": "jev-btn",
            "label": q,
            "bbox": [10, 10, 100, 50],
            "confidence": 0.91,
        }
    )
    lm_vision = resolver_vision.resolve(
        "Publish Button",
        app_id="private_chrome",
        a11y_nodes=[],
        perception_backend="uia_readonly",
    )
    assert lm_vision.perception_source == "jev_vision_landmark"
    assert lm_vision.vision_model_slug == MODEL_SLUG_JEV_1_16_0
    assert lm_vision.hardware_input_channel == "os_hardware_input"
    assert lm_vision.zero_hardcoded_coords is True

    # Fail-closed when neither UIA/X11 nor Vision resolves the control.
    resolver_empty = UniversalPerceptionResolver(
        vision_landmark_fn=lambda _q, _app_id, _ctx: None
    )
    with pytest.raises(VisualAssertionError):
        resolver_empty.resolve(
            "Nonexistent Control",
            app_id="private_chrome",
            a11y_nodes=[],
            perception_backend="uia_readonly",
        )
