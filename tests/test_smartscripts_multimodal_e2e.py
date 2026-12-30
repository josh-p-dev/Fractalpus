"""Wave 12F Integrated Multimodal E2E Test Suite (#4625, Epic #4600).

Exercises the integrated Wave 12F stack across all four merged lanes:
1. Unified Visual+Motor ``smartscript.v2`` DAG & ``deopt_policy`` (GATE-05 / GATE-08)
2. Active S2 Compilation & Custom Jev Pack Synthesis (``auto_composer``, ``nl_creator``)
3. Honest Replay Verification (GH-INT-012) & Compiled Spatial-Visual Atlas
4. Heavy-App Native Drivers, Creative Packs & Anti-Theater Crucible (GATE-01 / GATE-02)
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from fractalpus.creative_packs.hands import (
    discover_registered_heavy_app_packs,
    get_heavy_app_pack,
    list_heavy_app_packs,
)
from fractalpus.ghost_hands.app_crucible import (
    EXECUTION_MODE_PROTOCOL_LOOPBACK,
    run_heavy_app_crucible,
)
from fractalpus.ghost_hands.cerebellum_playbook_compiler import (
    CerebellumPlaybookV1,
    PlaybookStep,
    compile_to_smartscript_v2,
)
from fractalpus.ghost_hands.heavy_app_drivers import (
    BlenderBpyDriver,
    BrowserIdeWorkflowDriver,
    DeoptPolicy,
    beat_ms_to_frame,
    beat_sync_error_ms,
    decode_osc_message,
    encode_osc_message,
    generate_bpy_scene_script,
    generate_reascript_lua,
    generate_reascript_python,
    generate_smf_bytes,
    parse_smf_header,
    probe_blender_capability,
    validate_remote_target_url,
    verify_osc_udp_loopback,
)
from fractalpus.ghost_hands.spatial_ui_memory import (
    ATLAS_DESCRIPTOR_LEN,
    AtlasAnchor,
    SpatialVisualAtlas,
    heal_atlas_anchor,
    match_atlas_anchor,
    stress_test_atlas_decoys,
    verify_atlas_anchor_seal,
)
from fractalpus.ghost_hands.trajectory_cells.base import CellContext
from fractalpus.ghost_hands.trajectory_cells.loop_synthesizer import _extract_condition
from fractalpus.ghost_hands.trajectory_cells.replay_verifier import ReplayVerifierCell
from fractalpus.ghost_hands.trajectory_compiler_v2 import TrajectoryCompilerV2
from fractalpus.smartscripts.auto_composer import (
    compose_multimodal_s0_s1_s2_dag,
    synthesize_jev_question_pack,
)
from fractalpus.smartscripts.dag import (
    PLAN_SCHEMA_VERSION,
    DagValidationError,
    lift_plan,
)
from fractalpus.smartscripts.dag_executor import HybridDagExecutor
from fractalpus.smartscripts.nl_creator import (
    compile_nl_to_smartscript_v2,
    run_safety_checks,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _sample_atlas_descriptor(offset: float = 0.0) -> tuple[float, ...]:
    return tuple(round(((i % 8) + 1) / 8.0 + offset, 4) for i in range(ATLAS_DESCRIPTOR_LEN))


def _sample_playbook() -> CerebellumPlaybookV1:
    return CerebellumPlaybookV1(
        schema_version="CerebellumPlaybookV1",
        playbook_id="w12f-demo-playbook",
        source_trace_count=3,
        source_trace_digests=("a" * 64, "b" * 64, "c" * 64),
        parameter_names=("query",),
        expected_ui_fingerprint="fp_w12f_demo",
        steps=(
            PlaybookStep(
                index=0,
                action="click",
                selector="#render-btn",
                roi_anchor=(0.1, 0.1, 0.3, 0.2),
                expected_post_state={"render_started": True},
            ),
        ),
        replay_cost_usd=0.0,
        provenance_sha256="d" * 64,
        created_at_utc="2026-12-30T00:00:00Z",
    )


# ---------------------------------------------------------------------------
# 1. Unified Visual+Motor smartscript.v2 DAG & deopt_policy
# ---------------------------------------------------------------------------


def test_unified_visual_motor_dag_executes_with_default_s2_and_packed_jev() -> None:
    """Lift & execute ghost_hands_act -> packed jev_s1 -> multimodal_s2."""
    dag_dict: dict[str, Any] = {
        "schema_version": PLAN_SCHEMA_VERSION,
        "plan_id": "w12f-unified-visual-motor",
        "nodes": [
            {
                "id": "act_click_export",
                "kind": "ghost_hands_act",
                "depends_on": [],
                "spec": {
                    "action": "click",
                    "channel": "uia",
                    "target": "#export-btn",
                    "expected_post_state": {"dialog_open": True},
                    "deopt_policy": {
                        "on_selector_drift": "escalate_jev_s1",
                        "fallback_vision": True,
                        "emit_deopt_bailout": True,
                    },
                },
            },
            {
                "id": "verify_export_s1",
                "kind": "jev_s1",
                "depends_on": ["act_click_export"],
                "spec": {
                    "trigger": "on_post_action",
                    "debias_choice": True,
                    "questions": [
                        {
                            "id": "dialog_visible",
                            "wire_type": "noul",
                            "prompt": "Is the export dialog visible?",
                        },
                        {
                            "id": "next_step",
                            "wire_type": "choice",
                            "prompt": "Choose next step",
                            "choices": ["proceed", "hold"],
                        },
                    ],
                },
            },
            {
                "id": "critique_export_s2",
                "kind": "multimodal_s2",
                "depends_on": ["verify_export_s1"],
                "spec": {
                    "prompt_template": "Critique export workflow for {plan_label}",
                    "s2_role": "temporal_critic",
                    "output_schema": "json_object",
                    "attachments": [".ops/captures/export_clip.mp4"],
                },
            },
        ],
    }

    plan = lift_plan(dag_dict)
    assert plan.topo_order == ("act_click_export", "verify_export_s1", "critique_export_s2")

    # Verify s2_handler=None dead-end is gone: default handler resolves via registry
    default_executor = HybridDagExecutor()
    assert default_executor._get_effective_s2_handler() is not None

    def _motor_ok(node: Any, _ctx: Any) -> dict[str, Any]:
        return {"status": "ok", "action": node.spec["action"], "dialog_open": True}

    def _ask_pack(_state: Any, questions: Any, **_kwargs: Any) -> dict[str, Any]:
        answers = {q["id"]: ("yes" if q.get("type") == "noul" else "proceed") for q in questions}
        return {
            "status": "ok",
            "answer": "proceed",
            "answers": answers,
            "answered_model": "jev-1.16.0",
            "input_tokens": 32,
            "output_tokens": 8,
        }

    def _s2_ok(node: Any, _ctx: Any, _route: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "provider_id": "test_s2_provider",
            "model": "deepseek/deepseek-v4.1-flash-1214",
            "payload": {"g8_verdict": "proceed", "prompt_seen": node.spec["prompt"]},
            "archived": True,
        }

    executor = HybridDagExecutor(
        motor_handler=_motor_ok,
        ask_pack_fn=_ask_pack,
        s2_handler=_s2_ok,
    )
    receipt = executor.execute(plan, context={"plan_label": "w12f-demo"})
    by_id = {r.node_id: r for r in receipt.node_receipts}

    assert by_id["act_click_export"].status == "ok"
    assert by_id["act_click_export"].output["deopt_bailout"] is False
    assert by_id["verify_export_s1"].status == "ok"
    assert by_id["verify_export_s1"].output["debiasing"]["enabled"] is True
    assert by_id["critique_export_s2"].status == "ok"
    assert by_id["critique_export_s2"].output["g8_verdict"] == "proceed"


def test_ghost_hands_act_selector_drift_emits_deopt_bailout_receipt() -> None:
    """Selector drift on ghost_hands_act triggers deopt_policy and emits deopt_bailout (GATE-05)."""
    plan = lift_plan(
        {
            "schema_version": PLAN_SCHEMA_VERSION,
            "plan_id": "w12f-drift-bailout",
            "nodes": [
                {
                    "id": "click_missing",
                    "kind": "ghost_hands_act",
                    "depends_on": [],
                    "spec": {
                        "action": "click",
                        "channel": "uia",
                        "target": "#moved-button",
                        "deopt_policy": {
                            "on_selector_drift": "abort_fail_closed",
                            "fallback_vision": False,
                            "emit_deopt_bailout": True,
                        },
                    },
                }
            ],
        }
    )

    executor = HybridDagExecutor(
        motor_handler=lambda _n, _c: {
            "status": "selector_drift",
            "selector_drift": True,
            "reason": "uia_selector_not_found",
        }
    )
    receipt = executor.execute(plan)
    node_rec = receipt.node_receipts[0]
    assert node_rec.status == "blocked"
    assert node_rec.output["deopt_bailout"] is True
    assert node_rec.output["fallback_tier"] == "abort_fail_closed"
    assert "uia_selector_not_found" in node_rec.output["reason"]


def test_dag_rejects_regex_deopt_policy_and_json_jev_wire_type() -> None:
    """Fail closed on regex semantic verdicts in deopt_policy and 'json' wire_type in jev_s1."""
    with pytest.raises(DagValidationError):
        lift_plan(
            {
                "schema_version": PLAN_SCHEMA_VERSION,
                "plan_id": "bad-regex-deopt",
                "nodes": [
                    {
                        "id": "act_bad",
                        "kind": "ghost_hands_act",
                        "depends_on": [],
                        "spec": {
                            "action": "click",
                            "deopt_policy": {
                                "on_selector_drift": "abort_fail_closed",
                                "regex_verdict": "ok|pass",
                            },
                        },
                    }
                ],
            }
        )

    with pytest.raises(DagValidationError):
        lift_plan(
            {
                "schema_version": PLAN_SCHEMA_VERSION,
                "plan_id": "bad-jev-json-wire",
                "nodes": [
                    {
                        "id": "s1_bad",
                        "kind": "jev_s1",
                        "depends_on": [],
                        "spec": {
                            "wire_type": "json",
                            "trigger": "on_artifact_ready",
                            "prompt": "Return JSON",
                        },
                    }
                ],
            }
        )


def test_cerebellum_and_trajectory_compiler_emit_valid_smartscript_v2() -> None:
    """CerebellumPlaybookV1 & TrajectoryCompilerV2 emit smartscript.v2 DAGs passing lift_plan."""
    playbook = _sample_playbook()
    dag_from_method = playbook.to_smartscript_v2_dag(
        include_jev_s1_verify=True,
        include_multimodal_s2_heal=True,
        validate=True,
    )
    lifted_pb = lift_plan(dag_from_method)
    assert lifted_pb.schema_version == PLAN_SCHEMA_VERSION
    assert any(n.kind == "ghost_hands_act" for n in lifted_pb.nodes)

    dag_from_helper = compile_to_smartscript_v2(playbook, validate=True)
    assert lift_plan(dag_from_helper).schema_version == PLAN_SCHEMA_VERSION

    trajectory = {
        "session_id": "traj-w12f-001",
        "goal": "Click export and verify",
        "steps": [
            {
                "index": 0,
                "phase": "act",
                "action": "click",
                "selector": "#export-btn",
                "expected_post_state": {"exported": True},
            }
        ],
    }
    compiled = TrajectoryCompilerV2().compile(
        trajectory,
        pack_name="w12f-traj-pack",
        emit_ghost_hands_act=True,
        include_jev_s1=True,
        include_multimodal_s2=True,
    )
    lifted_traj = lift_plan(compiled.pack)
    kinds = {n.kind for n in lifted_traj.nodes}
    assert {"ghost_hands_act", "jev_s1", "multimodal_s2"}.issubset(kinds)


def test_multimodal_s2_attachment_privacy_gate_08() -> None:
    """Bucket-A attachment validation allows .ops/captures/*.mp4 and blocks secrets/traversal."""
    valid_plan = lift_plan(
        {
            "schema_version": PLAN_SCHEMA_VERSION,
            "plan_id": "valid-attachment",
            "nodes": [
                {
                    "id": "s2_ok",
                    "kind": "multimodal_s2",
                    "depends_on": [],
                    "spec": {
                        "prompt": "Analyze local capture",
                        "attachments": [".ops/captures/session_01.mp4"],
                    },
                }
            ],
        }
    )
    assert valid_plan.plan_id == "valid-attachment"

    for bad_path in (".env", "secrets.json", "../.ssh/id_rsa", "../../outside.mp4"):
        with pytest.raises(DagValidationError):
            lift_plan(
                {
                    "schema_version": PLAN_SCHEMA_VERSION,
                    "plan_id": "bad-attachment",
                    "nodes": [
                        {
                            "id": "s2_bad",
                            "kind": "multimodal_s2",
                            "depends_on": [],
                            "spec": {
                                "prompt": "Analyze forbidden file",
                                "attachments": [bad_path],
                            },
                        }
                    ],
                }
            )


# ---------------------------------------------------------------------------
# 2. Active S2 Compilation & Custom Jev Pack Synthesis
# ---------------------------------------------------------------------------


def test_compose_multimodal_s0_s1_s2_dag_emits_native_nodes_and_passes_validation() -> None:
    """compose_multimodal_s0_s1_s2_dag emits ghost_hands_act + multimodal_s2 and passes lift_plan."""
    result = compose_multimodal_s0_s1_s2_dag(
        "Export timeline render and verify frame sync",
        ui_snapshot={"window": "Blender", "active_panel": "Render"},
        offline=True,
    )
    manifest = result["manifest"]
    kinds = {n["kind"] for n in manifest["nodes"]}
    assert "ghost_hands_act" in kinds
    assert "multimodal_s2" in kinds

    motor_nodes = [n for n in manifest["nodes"] if n["kind"] == "ghost_hands_act"]
    assert all(isinstance(n["spec"].get("deopt_policy"), dict) and n["spec"]["deopt_policy"] for n in motor_nodes)

    # Must pass lift_plan and safety checks cleanly
    lifted = lift_plan(manifest)
    assert lifted.schema_version == PLAN_SCHEMA_VERSION
    assert result["validation"]["dag_valid"] is True
    checks = run_safety_checks(manifest)
    assert all(c["status"] != "fail" for c in checks)


def test_synthesize_jev_question_pack_debiasing_mad_and_ecoc_gating() -> None:
    """Verify wire types, reversed-order choice pairs, MAD min >= 0.25, and ECOC < 0.05 gating."""
    custom_questions = [
        {"id": "q_noul", "type": "noul", "prompt": "Is frame aligned?"},
        {"id": "q_choice", "type": "choice", "prompt": "Pick action", "choices": ["proceed", "hold"]},
        {"id": "q_score", "type": "score", "prompt": "Rate sync", "scale": [0, 1, 2, 3, 4]},
        {"id": "q_box", "type": "box", "prompt": "Locate render button"},
    ]

    rare_pack = synthesize_jev_question_pack(
        "Detect rare audio desync artifact",
        questions=custom_questions,
        pilot_prevalence=0.02,
        ecoc_codebook="PG(2,3)",
        mad_confidence_min=0.30,
        reverse_choices=True,
        offline=True,
    )
    wire_ids = [q["id"] for q in rare_pack["wire_questions"]]
    assert any(qid.endswith("__fwd") for qid in wire_ids)
    assert any(qid.endswith("__rev") for qid in wire_ids)
    assert rare_pack["mad_confidence_min"] >= 0.25
    assert rare_pack["ecoc"]["enabled"] is True
    assert rare_pack["ecoc"]["codebook"] == "PG(2,3)"

    common_pack = synthesize_jev_question_pack(
        "Detect common UI dialog",
        questions=custom_questions,
        pilot_prevalence=0.10,
        ecoc_codebook="PG(2,2)",
        offline=True,
    )
    assert common_pack["ecoc"]["enabled"] is False
    assert common_pack["ecoc"]["codebook"] is None

    with pytest.raises(ValueError):
        synthesize_jev_question_pack("Too low MAD", mad_confidence_min=0.10, offline=True)


def test_compile_nl_to_smartscript_v2_end_to_end_and_rejects_banned_models() -> None:
    """compile_nl_to_smartscript_v2 compiles valid DAGs and fails closed on banned models."""
    compiled = compile_nl_to_smartscript_v2(
        "Run pytest on changed files and summarize failures",
        offline=True,
    )
    manifest = compiled["manifest"]
    assert lift_plan(manifest).schema_version == PLAN_SCHEMA_VERSION
    assert compiled["validation"]["dag_valid"] is True
    assert compiled["validation"]["safety_passed"] is True

    with pytest.raises(ValueError):
        compile_nl_to_smartscript_v2(
            "Run pytest on changed files",
            model="claude-3-5-sonnet",
            offline=True,
        )


# ---------------------------------------------------------------------------
# 3. Honest Replay Verification (GH-INT-012) & Compiled Spatial-Visual Atlas
# ---------------------------------------------------------------------------


def test_replay_verification_fails_closed_without_post_state_and_passes_with_it() -> None:
    """_extract_condition & ReplayVerifierCell.apply fail closed on missing post-state."""
    cond_missing, key_missing = _extract_condition({"index": 0, "action": "wait"})
    assert cond_missing["ready"] is False
    assert cond_missing["unverified_post_state"] is True
    assert key_missing == "unverified_post_state"

    cond_present, key_present = _extract_condition(
        {"index": 0, "action": "wait", "expected_post_state": {"render_done": True}}
    )
    assert cond_present == {"render_done": True}
    assert key_present == "render_done"

    cell = ReplayVerifierCell()
    ctx_missing = CellContext(
        trajectory={"steps": []},
        pack_name="w12f-replay-missing",
        steps=[{"index": 0, "action": "click", "selector": "#go"}],
    )
    cell.apply(ctx_missing)
    meta_missing = ctx_missing.metadata["replay_verifier"]
    assert meta_missing["ready"] is False
    assert meta_missing["reason"] == "missing_expected_post_state"
    assert meta_missing["unverified_step_indices"] == [0]

    ctx_ok = CellContext(
        trajectory={"steps": []},
        pack_name="w12f-replay-ok",
        steps=[
            {
                "index": 0,
                "action": "click",
                "selector": "#go",
                "expected_post_state": {"submitted": True},
            }
        ],
    )
    cell.apply(ctx_ok)
    meta_ok = ctx_ok.metadata["replay_verifier"]
    assert meta_ok["ready"] is True
    assert meta_ok["reason"] == "ok"


def test_spatial_visual_atlas_match_drift_decoys_and_heal_reseal(tmp_path: Path) -> None:
    """SpatialVisualAtlas exact match, drift detection, decoy hardening, and S2 re-sealing."""
    anchor = AtlasAnchor(
        control_id="blender_render_btn",
        uia_runtime_id="42.1001",
        relative_anchor_norm_milli=(500, 300),
        integral_8x8_descriptor=_sample_atlas_descriptor(0.0),
        dhash_64="0123456789abcdef",
        hotkey_or_api_shortcut="Ctrl+F12",
        dpi_scale_pct=100,
        theme="dark",
    )
    assert verify_atlas_anchor_seal(anchor) is True

    atlas = SpatialVisualAtlas(app_id="blender")
    atlas.register(anchor)
    assert atlas.all_seals_valid() is True

    # Exact match succeeds
    exact = atlas.match_anchor("blender_render_btn", anchor)
    assert exact.matched is True
    assert exact.drift_detected is False

    # Drifted candidate fails closed
    drifted = AtlasAnchor(
        control_id="blender_render_btn",
        uia_runtime_id="42.1001",
        relative_anchor_norm_milli=(750, 750),
        integral_8x8_descriptor=_sample_atlas_descriptor(0.5),
        dhash_64="fedcba9876543210",
        hotkey_or_api_shortcut="Ctrl+F12",
        dpi_scale_pct=100,
        theme="dark",
    )
    drift_res = match_atlas_anchor(anchor, drifted)
    assert drift_res.matched is False
    assert drift_res.drift_detected is True

    # Hard-negative decoy stress test
    decoy_res = stress_test_atlas_decoys(anchor)
    assert decoy_res.false_accepts == 0
    assert decoy_res.hardened is True

    # S2 heal mints a fresh valid SHA-256 seal
    captures_dir = tmp_path / ".ops" / "captures"
    captures_dir.mkdir(parents=True)
    before_png = captures_dir / "before.png"
    after_png = captures_dir / "after.png"
    before_png.write_bytes(b"before")
    after_png.write_bytes(b"after")

    healed_desc = _sample_atlas_descriptor(0.05)
    heal_res = heal_atlas_anchor(
        anchor,
        before_capture_path=before_png,
        after_capture_path=after_png,
        s2_handler=lambda _payload: {
            "healed_anchor": {
                "control_id": anchor.control_id,
                "relative_anchor_norm_milli": [510, 305],
                "integral_8x8_descriptor": list(healed_desc),
                "dhash_64": "0123456789abcdee",
                "dpi_scale_pct": 100,
                "theme": "dark",
            }
        },
    )
    assert heal_res.healed is True
    assert heal_res.new_seal != heal_res.previous_seal
    assert verify_atlas_anchor_seal(heal_res.anchor) is True


# ---------------------------------------------------------------------------
# 4. Heavy-App Native Drivers, Creative Packs & Anti-Theater Crucible
# ---------------------------------------------------------------------------


def test_blender_bpy_driver_beat_math_script_and_probe() -> None:
    """Blender driver beat-locked frame math <= 8.34 ms at 60 fps, valid bpy script, honest probe."""
    fps = 60.0
    beats = (0.0, 123.4, 333.33, 500.0, 1000.0)
    driver = BlenderBpyDriver()
    keyframes = driver.build_beat_keyframes(beats, fps=fps)
    for kf in keyframes:
        assert kf["frame"] == beat_ms_to_frame(kf["t_beat_ms"], fps=fps)
        assert beat_sync_error_ms(kf["t_beat_ms"], kf["frame"], fps=fps) <= 8.34

    script = generate_bpy_scene_script(scene_name="W12FBeat", fps=fps, beat_timestamps_ms=beats)
    ast.parse(script)
    assert "import bpy" in script

    probe = probe_blender_capability()
    assert isinstance(probe, dict)
    assert "installed" in probe


def test_daw_osc_udp_loopback_smf_headers_and_reascript() -> None:
    """DAW driver real UDP loopback OSC 1.0 round-trip, SMF Type 0/1 headers, ReaScript."""
    raw = encode_osc_message("/fractalpus/bpm", 128, 0.75, "ready")
    addr, args = decode_osc_message(raw)
    assert addr == "/fractalpus/bpm"
    assert args[0] == 128
    assert args[2] == "ready"

    loopback = verify_osc_udp_loopback()
    assert loopback["ok"] is True
    assert loopback["message_roundtrip_ok"] is True
    assert loopback["bundle_roundtrip_ok"] is True

    for smf_type in (0, 1):
        smf_bytes = generate_smf_bytes(
            notes=[{"pitch": 60, "velocity": 100, "start_tick": 0, "duration_tick": 480}],
            smf_type=smf_type,
        )
        assert smf_bytes.startswith(b"MThd")
        assert b"MTrk" in smf_bytes
        parsed = parse_smf_header(smf_bytes)
        assert parsed["valid"] is True

    assert "reaper" in generate_reascript_lua().lower()
    assert "rpr_" in generate_reascript_python().lower()


def test_browser_ide_driver_deopt_ssrf_and_zero_invented_caps() -> None:
    """Browser/IDE driver enforces deopt_policy, blocks file:///RFC1918 SSRF, no invented caps."""
    with pytest.raises(ValueError):
        DeoptPolicy(allow_regex_semantic_verdicts=True)
    with pytest.raises(ValueError):
        DeoptPolicy(emit_deopt_bailout=False)

    rfc1918_a = ".".join(map(str, (10, 0, 0, 1)))
    rfc1918_c = ".".join(map(str, (192, 168, 1, 1)))
    for bad_url in (
        "file:///etc/passwd",
        "http://169.254.169.254/latest/meta-data/",
        f"http://{rfc1918_a}/admin",
        f"http://{rfc1918_c}/status",
    ):
        with pytest.raises(ValueError):
            validate_remote_target_url(bad_url)

    driver = BrowserIdeWorkflowDriver(DeoptPolicy())
    many_steps = [{"id": f"tab_{i}", "url": f"https://example.com/{i}"} for i in range(64)]
    planned = driver.plan_workflow(many_steps)
    assert planned["count"] == 64
    assert planned["deopt_policy"]["emit_deopt_bailout"] is True


def test_creative_packs_hands_registers_all_three_heavy_app_packs() -> None:
    """All 3 heavy-app packs are registered and discoverable via creative_packs.hands."""
    packs = list_heavy_app_packs()
    pack_ids = {p["pack_id"] for p in packs}
    assert {
        "blender_3d_beat_locked",
        "daw_osc_midi_production",
        "browser_ide_os_workflow",
    }.issubset(pack_ids)
    assert get_heavy_app_pack("blender_3d_beat_locked") is not None
    assert get_heavy_app_pack("daw_osc_midi_production") is not None
    assert get_heavy_app_pack("browser_ide_os_workflow") is not None

    discovered = discover_registered_heavy_app_packs()
    assert discovered["pack_count"] >= 3


def test_app_crucible_honesty_ladder_never_claims_live_verified_on_loopback() -> None:
    """run_heavy_app_crucible protocol_loopback never sets live_verified=True and fails closed (GATE-01)."""
    report = run_heavy_app_crucible()
    assert report["ok"] is True
    assert report["execution_mode"] == EXECUTION_MODE_PROTOCOL_LOOPBACK
    assert report["live_verified"] is False
    assert report["os_app_state_delta"] is False

    with pytest.raises(ValueError):
        run_heavy_app_crucible(claim_live_verified=True)
