"""Tests for P36 collaborative scene assembly, disjoint layer locks, atomic handoff receipts, and Canon Law 1."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.ghost_hands import swarm_choreographer
from fractalpus.ghost_hands.collaborative_scene_graph import (
    CANONICAL_SCENE_LAYERS,
    CanonLawViolationError,
    CollaborativeSceneGraph,
    LayerLockConflictError,
    SceneHandoffIntegrityError,
    validate_hardware_input_purity,
)
from fractalpus.ghost_hands.swarm_choreographer import (
    CollaborativeSceneAssembler,
    CollaborativeSceneTask,
    SwarmChoreographer,
    assemble_collaborative_scene,
)

# ---------------------------------------------------------------------------
# 1. Existing re-exports & live entrypoint sanity
# ---------------------------------------------------------------------------


def test_swarm_choreographer_preserves_existing_reexports() -> None:
    """Verify SwarmChoreographer and new P36 symbols are exposed without exact __all__ equality."""
    assert SwarmChoreographer is not None
    assert "SwarmChoreographer" in swarm_choreographer.__all__
    for symbol in (
        "CANONICAL_SCENE_LAYERS",
        "CanonLawViolationError",
        "CollaborativeSceneError",
        "CollaborativeSceneGraph",
        "LayerLease",
        "LayerLockConflictError",
        "SceneHandoffIntegrityError",
        "SceneHandoffReceipt",
        "SceneLayerContribution",
        "validate_hardware_input_purity",
        "CollaborativeSceneTask",
        "CollaborativeSceneAssembler",
        "assemble_collaborative_scene",
    ):
        assert hasattr(swarm_choreographer, symbol), f"Missing symbol: {symbol}"
        assert symbol in swarm_choreographer.__all__, f"Missing from __all__: {symbol}"


def test_live_entrypoint_assemble_collaborative_scene(tmp_path: Path) -> None:
    """Exercise real runtime dispatch through swarm_choreographer.assemble_collaborative_scene."""
    geo_asset = tmp_path / "assets" / "hero_mesh.blend"
    mat_asset = tmp_path / "assets" / "hero_materials.json"
    geo_asset.parent.mkdir(parents=True, exist_ok=True)
    geo_asset.write_bytes(b"BLENDER-v306-real-geometry-payload")
    mat_asset.write_text('{"shader": "principled_bsdf", "roughness": 0.35}', encoding="utf-8")

    state_dir = tmp_path / "scene_state"
    tasks = [
        CollaborativeSceneTask(
            layer="geometry",
            seat_id="seat-1",
            owner_id="artist-geo",
            hardware_actions=(
                "mouse_move(640, 480)",
                "mouse_click(left)",
                "keyboard_hotkey(Shift+A)",
            ),
            asset_files=(str(geo_asset),),
            metadata={"pass": "blocking"},
        ),
        CollaborativeSceneTask(
            layer="materials",
            seat_id="seat-2",
            owner_id="artist-mat",
            hardware_actions=(
                "mouse_move(820, 310)",
                "mouse_click(left)",
            ),
            asset_files=(str(mat_asset),),
            metadata={"pass": "lookdev"},
        ),
    ]

    receipt = assemble_collaborative_scene(
        scene_id="studio-shot-01",
        state_dir=state_dir,
        tasks=tasks,
        release_locks_on_complete=True,
    )

    assert receipt.scene_id == "studio-shot-01"
    assert receipt.version >= 1
    assert set(receipt.contributions.keys()) >= {"geometry", "materials"}
    assert receipt.scene_manifest_sha256
    assert receipt.receipt_sha256

    # Verify locks were released on completion
    graph = CollaborativeSceneGraph(scene_id="studio-shot-01", state_dir=state_dir)
    assert graph.list_active_leases() == {}


# ---------------------------------------------------------------------------
# 2. Disjoint multi-seat layer lock acquisition, renewal, release, conflicts
# ---------------------------------------------------------------------------


def test_disjoint_canonical_and_custom_sublayer_locks(tmp_path: Path) -> None:
    """Acquire canonical layers and custom sub-layers across disjoint seats."""
    graph = CollaborativeSceneGraph(scene_id="multi-seat-scene", state_dir=tmp_path / "state")

    assert set(CANONICAL_SCENE_LAYERS) == {"geometry", "materials", "lighting", "camera"}

    # Canonical layers on separate seats
    l_mat = graph.acquire_layer_lock("materials", "seat-2", "owner-mat")
    l_light = graph.acquire_layer_lock("lighting", "seat-3", "owner-light")
    l_cam = graph.acquire_layer_lock("camera", "seat-4", "owner-cam")

    # Disjoint custom sub-layers under geometry + custom fx sub-layer
    l_hero = graph.acquire_layer_lock("geometry/hero", "seat-1a", "owner-hero")
    l_props = graph.acquire_layer_lock("geometry/props", "seat-1b", "owner-props")
    l_fx = graph.acquire_layer_lock("fx/volumetrics", "seat-5", "owner-fx")

    active = graph.list_active_leases()
    for layer_name in (
        "materials",
        "lighting",
        "camera",
        "geometry/hero",
        "geometry/props",
        "fx/volumetrics",
    ):
        assert layer_name in active
    assert l_mat.seat_id == "seat-2"
    assert l_light.seat_id == "seat-3"
    assert l_cam.seat_id == "seat-4"
    assert l_hero.seat_id == "seat-1a"
    assert l_props.seat_id == "seat-1b"
    assert l_fx.seat_id == "seat-5"
    assert graph.verify_disjoint_ownership() is True


def test_layer_lock_renewal_and_release(tmp_path: Path) -> None:
    """Same owner can re-acquire/renew; releasing frees the layer for another seat."""
    graph = CollaborativeSceneGraph(scene_id="lease-lifecycle", state_dir=tmp_path / "state")

    lease_1 = graph.acquire_layer_lock("geometry", "seat-1", "owner-a", ttl_seconds=60.0)
    # Re-acquiring by same (seat_id, owner_id) renews
    lease_2 = graph.acquire_layer_lock("geometry", "seat-1", "owner-a", ttl_seconds=120.0)
    assert lease_2.seat_id == "seat-1"
    assert lease_2.owner_id == "owner-a"
    assert lease_2.expires_utc >= lease_1.expires_utc

    # Explicit renew_layer_lock updates manifest digest and TTL
    lease_3 = graph.renew_layer_lock(
        "geometry",
        "seat-1",
        "owner-a",
        ttl_seconds=300.0,
        asset_manifest_sha256="a" * 64,
    )
    assert lease_3.asset_manifest_sha256 == "a" * 64
    assert lease_3.expires_utc >= lease_2.expires_utc

    # Release by wrong owner raises LayerLockConflictError and does not release
    with pytest.raises(LayerLockConflictError):
        graph.release_layer_lock("geometry", "seat-2", "owner-b")
    assert "geometry" in graph.list_active_leases()

    # Release by actual owner succeeds; releasing again returns False
    assert graph.release_layer_lock("geometry", "seat-1", "owner-a") is True
    assert graph.release_layer_lock("geometry", "seat-1", "owner-a") is False
    assert "geometry" not in graph.list_active_leases()

    # Now another seat can acquire it
    lease_other = graph.acquire_layer_lock("geometry", "seat-2", "owner-b")
    assert lease_other.seat_id == "seat-2"


def test_layer_lock_conflict_exact_and_ancestor_descendant(tmp_path: Path) -> None:
    """Exact overlap and ancestor/descendant overlap must raise LayerLockConflictError."""
    graph = CollaborativeSceneGraph(scene_id="conflict-scene", state_dir=tmp_path / "state")

    graph.acquire_layer_lock("geometry", "seat-1", "owner-a")

    # Exact overlap by another seat/owner
    with pytest.raises(LayerLockConflictError):
        graph.acquire_layer_lock("geometry", "seat-2", "owner-b")

    # Descendant overlap: geometry is held, so geometry/hero must conflict
    with pytest.raises(LayerLockConflictError):
        graph.acquire_layer_lock("geometry/hero", "seat-2", "owner-b")

    # Release geometry, acquire geometry/hero, then attempt ancestor geometry
    assert graph.release_layer_lock("geometry", "seat-1", "owner-a") is True
    graph.acquire_layer_lock("geometry/hero", "seat-2", "owner-b")

    with pytest.raises(LayerLockConflictError):
        graph.acquire_layer_lock("geometry", "seat-1", "owner-a")

    # Disjoint sibling geometry/props is allowed
    sibling = graph.acquire_layer_lock("geometry/props", "seat-3", "owner-c")
    assert sibling.layer == "geometry/props"
    assert graph.verify_disjoint_ownership() is True


# ---------------------------------------------------------------------------
# 3. Crash-safe atomic handoff receipt & SHA-256 tamper detection
# ---------------------------------------------------------------------------


def test_atomic_handoff_receipt_verification_and_tamper_detection(tmp_path: Path) -> None:
    """Verify real asset SHA-256 hashing and SceneHandoffIntegrityError on tampered receipt or asset."""
    asset_file = tmp_path / "lighting_rig.exr"
    asset_file.write_bytes(b"EXR-HDRI-studio-keylight-v1")

    state_dir = tmp_path / "state"
    receipt_path = state_dir / "shot-02.handoff.json"
    graph = CollaborativeSceneGraph(scene_id="shot-02", state_dir=state_dir)

    graph.acquire_layer_lock("lighting", "seat-3", "owner-light")
    contrib = graph.record_layer_contribution(
        "lighting",
        "seat-3",
        "owner-light",
        asset_files=(str(asset_file),),
        hardware_actions=("mouse_move(500, 300)", "mouse_click(left)"),
        metadata={"rig": "three-point"},
    )
    assert contrib.manifest_sha256
    assert str(asset_file) in contrib.asset_digests or asset_file.name in str(contrib.asset_digests)

    written = graph.write_handoff_receipt(receipt_path=receipt_path)
    assert receipt_path.exists()

    # Clean reload with verify_asset_files=True succeeds
    verified = CollaborativeSceneGraph.load_and_verify_handoff_receipt(
        receipt_path,
        verify_asset_files=True,
    )
    assert verified.receipt_sha256 == written.receipt_sha256
    assert verified.scene_manifest_sha256 == written.scene_manifest_sha256

    # Tamper with the asset file on disk -> verify_asset_files=True must fail
    asset_file.write_bytes(b"EXR-HDRI-TAMPERED-BYTES")
    with pytest.raises(SceneHandoffIntegrityError):
        CollaborativeSceneGraph.load_and_verify_handoff_receipt(
            receipt_path,
            verify_asset_files=True,
        )

    # Restore asset file, then tamper with the JSON receipt itself
    asset_file.write_bytes(b"EXR-HDRI-studio-keylight-v1")
    payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    payload["version"] = payload["version"] + 99
    receipt_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(SceneHandoffIntegrityError):
        CollaborativeSceneGraph.load_and_verify_handoff_receipt(
            receipt_path,
            verify_asset_files=False,
        )


# ---------------------------------------------------------------------------
# 4. Canon Law 1 hollowing-shortcut rejection vs genuine hardware input
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "forbidden_action",
    [
        "blender --background --python render_scene.py",
        "import bpy; bpy.ops.mesh.primitive_cube_add()",
        "bpy.context.scene.render.filepath = '/tmp/out.png'",
        "fluidsynth -ni soundfont.sf2 score.mid -F out.wav",
        "reaper -renderproject studio.rpp",
        "WM_SETTEXT hwnd 'injected'",
        "Runtime.evaluate('document.title = 1')",
        "urllib.request.urlopen('https://example.invalid/asset')",
        "curl -s https://example.invalid/render",
        "tkinter.Tk() stand-in window",
    ],
)
def test_canon_law_1_rejects_hollowing_shortcuts(forbidden_action: str) -> None:
    """Every hollowing shortcut must raise CanonLawViolationError."""
    with pytest.raises(CanonLawViolationError):
        validate_hardware_input_purity(forbidden_action)


@pytest.mark.parametrize(
    "genuine_action",
    [
        "mouse_move(640, 480)",
        "mouse_click(left)",
        "keyboard_hotkey(Shift+A)",
    ],
)
def test_canon_law_1_allows_genuine_hardware_input(genuine_action: str) -> None:
    """Genuine OS hardware-input actions must pass Canon Law 1 validation."""
    validate_hardware_input_purity(genuine_action)


# ---------------------------------------------------------------------------
# 5. End-to-end assembly, handoff, crash-resume, and failure rollback
# ---------------------------------------------------------------------------


def test_end_to_end_assembler_handoff_and_crash_resume(tmp_path: Path) -> None:
    """End-to-end assembly -> crash -> new assembler instance resume_and_verify."""
    state_dir = tmp_path / "e2e_state"
    cam_file = tmp_path / "camera_rig.json"
    fx_file = tmp_path / "volumetrics.vdb"
    cam_file.write_text('{"focal_length_mm": 50}', encoding="utf-8")
    fx_file.write_bytes(b"VDB-FOG-VOLUME-DATA")

    assembler = CollaborativeSceneAssembler(scene_id="e2e-shot-09", state_dir=state_dir)
    tasks = [
        CollaborativeSceneTask(
            layer="camera",
            seat_id="seat-cam",
            owner_id="dp-agent",
            hardware_actions=("mouse_move(640, 480)", "keyboard_hotkey(Shift+A)"),
            asset_files=(str(cam_file),),
        ),
        CollaborativeSceneTask(
            layer="fx/volumetrics",
            seat_id="seat-fx",
            owner_id="fx-agent",
            hardware_actions=("mouse_move(900, 520)", "mouse_click(left)"),
            asset_files=(str(fx_file),),
        ),
    ]

    receipt = assembler.assemble(tasks, release_locks_on_complete=True)
    assert receipt.scene_id == "e2e-shot-09"
    assert set(receipt.contributions.keys()) >= {"camera", "fx/volumetrics"}

    # Simulate crash & fresh process resuming from persisted handoff receipt
    recovered_assembler = CollaborativeSceneAssembler(scene_id="e2e-shot-09", state_dir=state_dir)
    resumed = recovered_assembler.resume_and_verify(verify_asset_files=True)
    assert resumed.receipt_sha256 == receipt.receipt_sha256
    assert resumed.scene_manifest_sha256 == receipt.scene_manifest_sha256
    assert set(resumed.contributions.keys()) >= {"camera", "fx/volumetrics"}


def test_assembler_rolls_back_locks_on_conflict_or_canon_violation(tmp_path: Path) -> None:
    """Failed assembly must not leak partial layer locks."""
    state_dir = tmp_path / "rollback_state"
    assembler = CollaborativeSceneAssembler(scene_id="rollback-shot", state_dir=state_dir)

    # Overlap conflict between geometry and geometry/hero
    conflicting_tasks = [
        CollaborativeSceneTask(
            layer="geometry",
            seat_id="seat-1",
            owner_id="owner-1",
            hardware_actions=("mouse_move(100, 100)",),
        ),
        CollaborativeSceneTask(
            layer="geometry/hero",
            seat_id="seat-2",
            owner_id="owner-2",
            hardware_actions=("mouse_click(left)",),
        ),
    ]
    with pytest.raises(LayerLockConflictError):
        assembler.assemble(conflicting_tasks)

    assert assembler.graph.list_active_leases() == {}

    # Canon Law 1 violation must also leave zero leaked leases
    hollow_tasks = [
        CollaborativeSceneTask(
            layer="lighting",
            seat_id="seat-3",
            owner_id="owner-3",
            hardware_actions=("blender --background --python bake.py",),
        ),
    ]
    with pytest.raises(CanonLawViolationError):
        assembler.assemble(hollow_tasks)

    assert assembler.graph.list_active_leases() == {}
