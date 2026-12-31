"""Behavioral tests for VU-1 (#7068): universal zero-overfit creative studio motor primitives.

Covers:
- Universal declarative SmartScript v2 pack harness with unseen synthetic app contracts
- Strict Canon Law 1 anti-hollowing walls across harness, pack library, and motor nodes
- Zero invented concurrency caps and idempotent SHA-256-sealed pack materialization
- Pure OS hardware motor nodes, mandatory DeoptPolicy, and structured Honesty Ladder receipts
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.creative_packs.universal_pack_harness import (
    CANON_LAW_1_MODE,
    REQUIRED_SCHEMA_VERSION,
    UNIVERSAL_PACK_ENTRYPOINT,
    compute_pack_canonical_sha256,
    dry_run_universal_pack,
    validate_universal_pack,
)
from fractalpus.smartscripts.ghost_hands_motor_nodes import (
    DeoptPolicy,
    DeoptPolicyRequiredError,
    InputPurityViolationError,
    execute_motor_node,
    hw_click,
    hw_drag,
    hw_hotkey,
    hw_move,
    hw_scroll,
    hw_type,
    input_purity_gate,
)
from fractalpus.smartscripts.real_computer_pack_library import (
    REAL_COMPUTER_PACK_IDS,
    REAL_COMPUTER_PACK_SPECS,
    build_real_computer_pack_manifest,
    materialize_real_computer_packs,
    validate_canon_law_1_step_purity,
    verify_sealed_pack_manifest,
)


def _make_unseen_synthetic_pack(
    *,
    pack_id: str = "universal-synth-node-graph",
    stages: list[dict[str, Any]] | None = None,
    canon_law_1: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a valid SmartScript v2 manifest for a completely unseen synthetic app contract."""
    payload: dict[str, Any] = {
        "schema": REQUIRED_SCHEMA_VERSION,
        "schema_version": REQUIRED_SCHEMA_VERSION,
        "id": pack_id,
        "name": "Universal Synthetic Node Graph Workflow",
        "version": "1.0.0",
        "category": "creative-universal",
        "entrypoint": UNIVERSAL_PACK_ENTRYPOINT,
        "enabled": True,
        "input_schema": {
            "type": "object",
            "required": ["workspace_label"],
            "properties": {
                "workspace_label": {"type": "string"},
            },
        },
        "safety_walls": {
            "tier_b_pause_on_sensitive_action": True,
            "zero_secrets": True,
        },
        "canon_law_1": canon_law_1
        if canon_law_1 is not None
        else {
            "mode": CANON_LAW_1_MODE,
            "hardware_input_only_writes": True,
            "read_only_uia_ax": True,
        },
        "stages": stages
        if stages is not None
        else [
            {
                "id": "open_canvas",
                "tier": "S0",
                "kind": "ghost_hands_act",
                "depends_on": [],
            },
            {
                "id": "wire_nodes",
                "tier": "S1",
                "kind": "ghost_hands_act",
                "depends_on": ["open_canvas"],
            },
            {
                "id": "verify_pixels",
                "tier": "S2",
                "kind": "vision_verify",
                "depends_on": ["wire_nodes"],
            },
        ],
    }
    if extra:
        payload.update(extra)
    payload["canonical_sha256"] = compute_pack_canonical_sha256(payload)
    return payload


class _RecordingHardwareDriver:
    """In-memory hardware driver stub recording dispatched OS input calls."""

    def __init__(self, *, tier_b_paused: bool = False) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.tier_b_paused = tier_b_paused

    def dispatch(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((action, dict(params)))
        if self.tier_b_paused:
            return {
                "driver": "recording_os_hardware",
                "status": "tier_b_paused",
                "tier_b_paused": True,
                "action": action,
            }
        return {
            "driver": "recording_os_hardware",
            "status": "dispatched",
            "dispatched": True,
            "action": action,
        }


# ---------------------------------------------------------------------------
# 1. Universal Pack Harness: unseen synthetic contract, DAG, anti-hollowing
# ---------------------------------------------------------------------------


def test_unseen_synthetic_pack_validates_and_dry_runs_in_topo_order() -> None:
    pack = _make_unseen_synthetic_pack()
    validation = validate_universal_pack(pack)
    assert validation["ok"] is True
    assert validation["violations"] == []
    assert validation["stage_order"] == ["open_canvas", "wire_nodes", "verify_pixels"]

    receipt = dry_run_universal_pack(pack, inputs={"workspace_label": "synth-alpha"})
    assert receipt["ok"] is True
    assert receipt["provenance"] == "dry_run"
    assert receipt["resolved_stage_order"] == ["open_canvas", "wire_nodes", "verify_pixels"]
    assert len(receipt["stage_trace"]) == 3


def test_universal_pack_rejects_missing_required_input_on_dry_run() -> None:
    pack = _make_unseen_synthetic_pack()
    receipt = dry_run_universal_pack(pack, inputs={})
    assert receipt["ok"] is False
    assert receipt["missing_inputs"] == ["workspace_label"]


def test_universal_pack_rejects_tampered_canonical_sha256() -> None:
    pack = _make_unseen_synthetic_pack()
    pack["name"] = "Tampered Name"
    result = validate_universal_pack(pack)
    assert result["ok"] is False
    rules = {v["rule"] for v in result["violations"]}
    assert "canonical_sha256_mismatch" in rules


@pytest.mark.parametrize(
    "marker",
    [
        "background_script",
        "headless_bypass",
        "cli_render_bypass",
        "cdp_js_injection",
        "raw_http_download_bypass",
        "wm_settext",
        "private_rpc_bypass",
        "private_osc_bypass",
        "runtime_evaluate_inject",
    ],
)
def test_universal_pack_rejects_hollowing_markers(marker: str) -> None:
    pack = _make_unseen_synthetic_pack(
        stages=[
            {
                "id": "hollow_stage",
                "kind": marker,
                "depends_on": [],
            }
        ]
    )
    result = validate_universal_pack(pack)
    assert result["ok"] is False
    assert any(v["rule"] == "canon_law_1_hollowing_mode" for v in result["violations"])


@pytest.mark.parametrize("app_token", ["blender", "reaper", "photoshop"])
def test_universal_pack_rejects_hardcoded_app_names(app_token: str) -> None:
    pack = _make_unseen_synthetic_pack(extra={"notes": f"Targets {app_token} UI"})
    result = validate_universal_pack(pack)
    assert result["ok"] is False
    assert any(v["rule"] == "forbidden_app_name" for v in result["violations"])


def test_universal_pack_rejects_dag_cycle_and_missing_dep() -> None:
    cycled = _make_unseen_synthetic_pack(
        stages=[
            {"id": "a", "kind": "ghost_hands_act", "depends_on": ["b"]},
            {"id": "b", "kind": "ghost_hands_act", "depends_on": ["a"]},
        ]
    )
    cycle_res = validate_universal_pack(cycled)
    assert cycle_res["ok"] is False
    assert any(v["rule"] == "stage_dag_cycle" for v in cycle_res["violations"])

    missing = _make_unseen_synthetic_pack(
        stages=[
            {"id": "a", "kind": "ghost_hands_act", "depends_on": ["does_not_exist"]},
        ]
    )
    missing_res = validate_universal_pack(missing)
    assert missing_res["ok"] is False
    assert any(v["rule"] == "missing_stage_dependency" for v in missing_res["violations"])


def test_universal_pack_rejects_machine_local_paths() -> None:
    win_drive = "C" + ":\\Users\\example\\file.txt"
    pack = _make_unseen_synthetic_pack(extra={"asset_ref": win_drive})
    result = validate_universal_pack(pack)
    assert result["ok"] is False
    assert any(v["rule"] == "machine_local_path" for v in result["violations"])


# ---------------------------------------------------------------------------
# 2. Real-Computer Pack Library: purity, unbounded parallelism, sealing
# ---------------------------------------------------------------------------


def test_builtin_real_computer_packs_pass_canon_law_1_and_have_unbounded_parallelism() -> None:
    for skill_id in REAL_COMPUTER_PACK_IDS:
        spec = REAL_COMPUTER_PACK_SPECS[skill_id]
        ok, violations = validate_canon_law_1_step_purity(spec.steps)
        assert ok is True, f"{skill_id} failed purity: {violations}"

    parallel_spec = REAL_COMPUTER_PACK_SPECS["real-computer-parallel-browser-research"]
    assert any(
        step.params.get("parallelism_policy") == "resource_governed_unbounded"
        for step in parallel_spec.steps
    )


@pytest.mark.parametrize(
    "bad_step",
    [
        {
            "step_index": 0,
            "step_kind": "desktop",
            "modality": "desktop",
            "action": "run_cmd",
            "params": {"input_mode": "hardware_input", "cmd": "blender --background --python build.py"},
        },
        {
            "step_index": 0,
            "step_kind": "desktop",
            "modality": "desktop",
            "action": "script",
            "params": {"input_mode": "hardware_input", "code": "import bpy; bpy.ops.render.render()"},
        },
        {
            "step_index": 0,
            "step_kind": "desktop",
            "modality": "desktop",
            "action": "render_audio",
            "params": {"input_mode": "hardware_input", "cmd": "fluidsynth soundfont.sf2"},
        },
        {
            "step_index": 0,
            "step_kind": "desktop",
            "modality": "desktop",
            "action": "render_daw",
            "params": {"input_mode": "hardware_input", "cmd": "reaper -renderproject score.rpp"},
        },
        {
            "step_index": 0,
            "step_kind": "browser",
            "modality": "browser",
            "action": "fetch",
            "params": {"input_mode": "hardware_input", "code": "urllib.request.urlopen('https://example.com')"},
        },
        {
            "step_index": 0,
            "step_kind": "browser",
            "modality": "browser",
            "action": "fetch",
            "params": {"input_mode": "hardware_input", "cmd": "curl https://example.com/asset.zip"},
        },
        {
            "step_index": 0,
            "step_kind": "browser",
            "modality": "browser",
            "action": "inject",
            "params": {"input_mode": "hardware_input", "method": "Runtime.evaluate"},
        },
        {
            "step_index": 0,
            "step_kind": "desktop",
            "modality": "desktop",
            "action": "set_text",
            "params": {"input_mode": "hardware_input", "win32": "WM_SETTEXT"},
        },
        {
            "step_index": 0,
            "step_kind": "desktop",
            "modality": "desktop",
            "action": "osc",
            "params": {"input_mode": "hardware_input", "target": "osc://127.0.0.1:8000/track"},
        },
        {
            "step_index": 0,
            "step_kind": "browser",
            "modality": "browser",
            "action": "click",
            "params": {"control": "save_button"},
        },
        {
            "step_index": 0,
            "step_kind": "desktop",
            "modality": "desktop",
            "action": "move",
            "params": {"input_mode": "hardware_input", "x": math.nan},
        },
    ],
)
def test_real_computer_pack_library_rejects_hollowing_and_invalid_steps(
    bad_step: dict[str, Any],
) -> None:
    ok, violations = validate_canon_law_1_step_purity([bad_step])
    assert ok is False
    assert violations


def test_materialize_real_computer_packs_is_idempotent_and_tamper_evident(
    tmp_path: Path,
) -> None:
    first = materialize_real_computer_packs(tmp_path)
    assert set(first["materialized"]) == set(REAL_COMPUTER_PACK_IDS)
    assert first["skipped"] == []

    for skill_id in REAL_COMPUTER_PACK_IDS:
        manifest_path = tmp_path / skill_id / "v1.manifest.json"
        script_path = tmp_path / skill_id / "v1_script.py"
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        ok, reason = verify_sealed_pack_manifest(payload, script_path=script_path)
        assert ok is True, f"{skill_id} failed seal verification: {reason}"

    second = materialize_real_computer_packs(tmp_path)
    assert second["materialized"] == []
    assert set(second["skipped"]) == set(REAL_COMPUTER_PACK_IDS)

    # Tamper with one manifest and verify fail-closed rejection.
    tampered_path = tmp_path / "real-computer-creative-studio" / "v1.manifest.json"
    tampered = json.loads(tampered_path.read_text(encoding="utf-8"))
    tampered["workflow_name"] = "Tampered Workflow"
    ok, reason = verify_sealed_pack_manifest(tampered)
    assert ok is False
    assert "mismatch" in reason


def test_build_real_computer_pack_manifest_produces_sha256_digests() -> None:
    manifest, source = build_real_computer_pack_manifest("real-computer-creative-studio")
    assert manifest.skill_id == "real-computer-creative-studio"
    assert len(manifest.script_sha256) == 64
    assert len(manifest.manifest_sha256) == 64
    assert "real-computer-creative-studio" in source


# ---------------------------------------------------------------------------
# 3. Ghost Hands Motor Nodes: purity gate, DeoptPolicy, cross-app execution
# ---------------------------------------------------------------------------


def test_all_six_hardware_motor_nodes_convert_to_dag_nodes() -> None:
    policy = DeoptPolicy()
    nodes = [
        hw_move(100, 200, deopt_policy=policy),
        hw_click(100, 200, deopt_policy=policy),
        hw_drag(100, 200, 300, 400, deopt_policy=policy),
        hw_scroll(300, 400, dy=-5, deopt_policy=policy),
        hw_type("hello", deopt_policy=policy),
        hw_hotkey(["ctrl", "s"], deopt_policy=policy),
    ]
    for node in nodes:
        assert input_purity_gate(node) == node.action
        dag_node = node.to_dag_node()
        assert dag_node.kind == "ghost_hands_act"
        assert dag_node.spec["deopt_policy"]["enabled"] is True


def test_motor_nodes_require_enabled_deopt_policy() -> None:
    with pytest.raises(DeoptPolicyRequiredError):
        hw_click(10, 20, deopt_policy=None)
    with pytest.raises(DeoptPolicyRequiredError):
        DeoptPolicy(enabled=False)
    with pytest.raises(DeoptPolicyRequiredError):
        DeoptPolicy(vision_confidence_threshold=1.5)


@pytest.mark.parametrize(
    "bad_spec",
    [
        {"action": "hw_click", "bpy": "bpy.ops.mesh.primitive_cube_add()"},
        {"action": "hw_click", "params": {"cmd": "subprocess.run(['ls'])"}},
        {"action": "hw_click", "params": {"cmd": "reaper -renderproject demo.rpp"}},
        {"action": "hw_click", "params": {"cmd": "fluidsynth piano.sf2"}},
        {"action": "hw_click", "params": {"cmd": "blender --background"}},
        {"action": "hw_click", "params": {"msg": "WM_SETTEXT"}},
        {"action": "hw_click", "params": {"url": "curl https://example.com"}},
        {"action": "hw_click", "params": {"js": "Runtime.evaluate"}},
        {"action": "hw_click", "params": {"osc": "osc://127.0.0.1:9000"}},
        {"action": "dom_click", "params": {"selector": "#submit"}},
    ],
)
def test_input_purity_gate_rejects_bypass_specs(bad_spec: dict[str, Any]) -> None:
    with pytest.raises(InputPurityViolationError):
        input_purity_gate(bad_spec)


def test_execute_motor_node_cross_app_and_deopt_paths() -> None:
    policy = DeoptPolicy(min_pixel_delta=0.05, vision_confidence_threshold=0.8)
    driver = _RecordingHardwareDriver()

    # Cross-app sequence using app-agnostic motor nodes (3D app, DAW, browser, unseen synth app).
    sequence = [
        hw_click(50, 60, deopt_policy=policy, metadata={"surface_role": "viewport_3d"}),
        hw_drag(100, 120, 260, 120, deopt_policy=policy, metadata={"surface_role": "timeline_daw"}),
        hw_hotkey(["ctrl", "t"], deopt_policy=policy, metadata={"surface_role": "parallel_browser"}),
        hw_type("synth-node", deopt_policy=policy, metadata={"surface_role": "unseen_synth_canvas"}),
    ]
    for node in sequence:
        receipt = execute_motor_node(
            node,
            driver=driver,
            post_check=lambda _n, _r: {"pixel_delta": 0.25, "vision_confidence": 0.95},
        )
        assert receipt.ok is True
        assert receipt.status == "ok"
        assert receipt.driver_receipt is not None
    assert len(driver.calls) == 4

    # Pre-dispatch human preemption must abort before calling driver.
    preempt_driver = _RecordingHardwareDriver()
    preempt_receipt = execute_motor_node(
        hw_click(1, 2, deopt_policy=policy),
        driver=preempt_driver,
        preemption_check=lambda: True,
    )
    assert preempt_receipt.ok is False
    assert preempt_receipt.deoptimized is True
    assert preempt_receipt.deopt_reason == "human_preemption"
    assert preempt_driver.calls == []

    # Modal interruption escalates cleanly.
    modal_receipt = execute_motor_node(
        hw_click(1, 2, deopt_policy=policy),
        driver=_RecordingHardwareDriver(),
        post_check=lambda _n, _r: {"modal_detected": True},
    )
    assert modal_receipt.ok is False
    assert modal_receipt.deopt_reason == "modal_interruption"
    assert modal_receipt.escalation_target == "vision_s2"

    # Insufficient pixel delta triggers visual_mismatch deopt.
    mismatch_receipt = execute_motor_node(
        hw_click(1, 2, deopt_policy=policy),
        driver=_RecordingHardwareDriver(),
        post_check=lambda _n, _r: {"pixel_delta": 0.001, "vision_confidence": 0.95},
    )
    assert mismatch_receipt.ok is False
    assert mismatch_receipt.deopt_reason == "visual_mismatch"

    # Tier B pause from driver propagates cleanly.
    tier_b_receipt = execute_motor_node(
        hw_click(1, 2, deopt_policy=policy),
        driver=_RecordingHardwareDriver(tier_b_paused=True),
    )
    assert tier_b_receipt.ok is False
    assert tier_b_receipt.status == "tier_b_paused"
    assert tier_b_receipt.tier_b_paused is True
