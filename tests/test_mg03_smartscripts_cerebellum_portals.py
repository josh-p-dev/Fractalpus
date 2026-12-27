"""Behavioral tests for MG03 SmartScripts Cerebellum cells, curated portal packs, and ad-hoc interception."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import re
import subprocess
import sys
import types
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from fractalpus import cli as fractalpus_cli
from fractalpus.commands import compose_cmd
from fractalpus.effective_work import evaluate_decision_effect_gates
from fractalpus.smartscripts import __main__ as smartscripts_cli
from fractalpus.smartscripts import adhoc_interceptor as interceptor
from fractalpus.smartscripts.auto_composer import (
    PortalCompositionV1,
    discover_portal_catalog,
    render_smartscript_v2_dag,
    validate_portal_plan,
)
from fractalpus.smartscripts.auto_composer_packs import (
    CURATED_PORTAL_PACK_IDS,
    get_curated_pack_registry,
    get_curated_portal_pack,
    list_curated_portal_packs,
    match_curated_portal_for_command,
    validate_curated_portal_packs,
)
from fractalpus.smartscripts.cerebellum_cells import compiler as cb_compiler
from fractalpus.smartscripts.cerebellum_cells import trajectory as cb_trajectory
from fractalpus.smartscripts.cerebellum_cells.compiler import (
    CerebellumAutoCompiler,
    CerebellumDagRunner,
    DemotionEquivalenceReceipt,
    DemotionEquivalenceVerifier,
    distill_and_verify_trajectories,
    get_compiler_cell_surface,
    replay_compiled_cerebellum,
)
from fractalpus.smartscripts.cerebellum_cells.compiler import constants as cb_compiler_constants
from fractalpus.smartscripts.cerebellum_cells.trajectory import (
    ActionTrajectory,
    BrowserAnchor,
    CliAnchor,
    CompiledPlaybook,
    DesktopAnchor,
    DriftResolution,
    DriftSignal,
    GroundingCascadeDriftResolver,
    HostedJevVisionDriftResolver,
    HybridNodeAnchor,
    PlaybookIntegrityError,
    ProceduralCerebellumCompiler,
    ProceduralCerebellumEngine,
    SubPlaybookAnchor,
    TrajectoryStep,
    _redact_string,
    _redact_value,
    _validate_pixel_hash_anchor,
    _validate_roi_norm_milli,
    _validate_sibling_offsets,
    build_trajectory_cell_pipeline,
    cluster_trajectories,
    collect_all_exports,
    compute_anchor_ring_fingerprints,
    compute_dhash_hamming,
    compute_trajectory_fingerprint,
    detect_step_drift,
    distill_cli_trajectory_batch,
    is_tier_b_blocked_step,
    match_anchor_ring_candidates,
    normalize_trajectory,
    populate_desktop_anchor_ring,
    resolve_local_anchor_ring_drift,
)
from fractalpus.smartscripts.dag import canonical_json_dumps
from hooks import pre_tool_use_dispatcher
from hooks.guards import GuardContext, smartscript_adhoc_guard

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _reset_interceptor_cache() -> Any:
    interceptor.clear_health_cache()
    yield
    interceptor.clear_health_cache()


def _write_healthy_smartscript(
    ops_dir: Path,
    skill_id: str,
    *,
    version: int = 1,
    enabled: bool = True,
    degraded: bool = False,
    health_state: str = "healthy",
) -> Path:
    sm_dir = ops_dir / "smartscripts"
    sm_dir.mkdir(parents=True, exist_ok=True)
    idx_path = sm_dir / "capability_index.json"
    if idx_path.is_file():
        idx_data = json.loads(idx_path.read_text(encoding="utf-8"))
    else:
        idx_data = {"schema_version": "1.0", "skills": []}

    skills = [s for s in idx_data.get("skills", []) if s.get("skill_id") != skill_id]
    skills.append(
        {
            "skill_id": skill_id,
            "active_version": version,
            "health_state": health_state,
        }
    )
    idx_data["skills"] = skills
    idx_path.write_text(json.dumps(idx_data, indent=2), encoding="utf-8")

    skill_dir = sm_dir / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "active.json").write_text(
        json.dumps({"skill_id": skill_id, "active_version": version}),
        encoding="utf-8",
    )
    (skill_dir / f"v{version}.manifest.json").write_text(
        json.dumps(
            {
                "skill_id": skill_id,
                "version": version,
                "enabled": enabled,
                "degraded": degraded,
                "rollback_disabled": False,
                "health_state": health_state,
            }
        ),
        encoding="utf-8",
    )
    return skill_dir


def _make_rgb_frame(width: int = 64, height: int = 64) -> tuple[int, int, bytes]:
    buf = bytearray(width * height * 3)
    for y in range(height):
        for x in range(width):
            off = (y * width + x) * 3
            in_box = 16 <= x < 40 and 16 <= y < 40
            if in_box:
                # Asymmetric gradient inside the target region so dHash is informative.
                r = (x * 7 + y * 3) % 256
                g = (255 - x * 4) % 256
                b = (y * 9) % 256
            else:
                r = (x * 2) % 120
                g = (y * 2) % 120
                b = ((x + y) * 3) % 180
            buf[off] = r
            buf[off + 1] = g
            buf[off + 2] = b
    return (width, height, bytes(buf))


def _make_cli_trajectory(
    trajectory_id: str,
    argv: list[str],
    *,
    workflow_name: str = "sample_cli_workflow",
    inputs: dict[str, Any] | None = None,
    outputs: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
    verified: bool = True,
    provenance: str = "live_execution",
    succeeded: bool = True,
) -> ActionTrajectory:
    step = TrajectoryStep(
        step_index=0,
        modality="cli",
        action="exec",
        params={"argv": list(argv)},
        cli_anchor=CliAnchor(argv=list(argv), expected_exit_code=0),
        outputs=dict(outputs or {}),
        succeeded=succeeded,
        metadata=dict(metadata or {}),
    )
    return ActionTrajectory(
        trajectory_id=trajectory_id,
        workflow_name=workflow_name,
        steps=[step],
        inputs=dict(inputs or {}),
        outputs=dict(outputs or {}),
        verified=verified,
        provenance=provenance,
        source_tier="cli_test",
        metadata=dict(metadata or {}),
    )


def _find_needs_synthesis_true(value: Any, path: str = "root") -> list[str]:
    hits: list[str] = []
    if isinstance(value, dict):
        for k, v in value.items():
            child = f"{path}.{k}"
            if k == "needs_synthesis" and v is True:
                hits.append(child)
            else:
                hits.extend(_find_needs_synthesis_true(v, child))
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            hits.extend(_find_needs_synthesis_true(item, f"{path}[{idx}]"))
    return hits


# ---------------------------------------------------------------------------
# Pillar 1A: cerebellum_cells.compiler
# ---------------------------------------------------------------------------


def test_compiler_cell_surface_exposes_all_eleven_cells() -> None:
    surface = get_compiler_cell_surface()
    expected_cells = {
        "auto_compiler",
        "constants",
        "dag_runner",
        "demotion_compiler",
        "demotion_rules",
        "demotion_verifier",
        "ingest",
        "io_templates",
        "models",
        "replay",
        "safety_motifs",
    }
    assert expected_cells.issubset(set(surface))
    for cell_name in expected_cells:
        entries = surface[cell_name]
        assert isinstance(entries, dict) and entries
        for sym_val in entries.values():
            assert sym_val is not None
    assert callable(surface["auto_compiler"]["CerebellumAutoCompiler"])
    assert callable(surface["replay"]["replay_compiled_cerebellum"])
    assert callable(surface["dag_runner"]["CerebellumDagRunner"])
    assert callable(surface["demotion_verifier"]["DemotionEquivalenceVerifier"])
    assert surface["constants"]["CEREBELLUM_DAG_SCHEMA_VERSION"] == "smartscript.v2"


def test_compiler_constants_facade_attr_fallback_and_override() -> None:
    facade_name = "fractalpus.smartscripts.cerebellum_compiler"
    original = sys.modules.get(facade_name)
    try:
        # 1) Removed from sys.modules -> real importlib fallback reloads facade.
        sys.modules.pop(facade_name, None)
        resolved = cb_compiler_constants._facade_attr("CEREBELLUM_BUNDLE_FORMAT", "fallback-sentinel")
        assert resolved == "cerebellum.dag_bundle.v1"
        assert facade_name in sys.modules

        # 2) Monkeypatched attribute on sys.modules takes precedence.
        sentinel = object()
        fake_mod = types.ModuleType(facade_name)
        fake_mod.CUSTOM_TEST_ATTR = sentinel  # type: ignore[attr-defined]
        sys.modules[facade_name] = fake_mod
        assert cb_compiler_constants._facade_attr("CUSTOM_TEST_ATTR", "fallback") is sentinel

        # 3) Missing attribute returns provided default.
        assert cb_compiler_constants._facade_attr("DEFINITELY_ABSENT_ATTR", 12345) == 12345
    finally:
        if original is not None:
            sys.modules[facade_name] = original
        else:
            sys.modules.pop(facade_name, None)


def test_distill_and_verify_trajectories_compile_replay_persist_and_modes(tmp_path: Path) -> None:
    store_dir = tmp_path / "cerebellum_store"
    report_path = tmp_path / "reports" / "distill_report.json"
    existing_file = tmp_path / "existing.jsonl"
    existing_file.write_text(json.dumps({"dag_id": "prior-dag", "status": "ok"}) + "\n", encoding="utf-8")

    trajs = [
        _make_cli_trajectory("t1", ["echo", "alpha"], inputs={"label": "alpha"}),
        _make_cli_trajectory("t2", ["echo", "beta"], inputs={"label": "beta"}),
    ]

    result = distill_and_verify_trajectories(
        trajectories=trajs,
        min_support=2,
        store_dir=store_dir,
        persist=True,
        replay_mode="cascade",
        replay_inputs={"label": "gamma", "step0_arg1": "gamma", "step0_argv": ["echo", "gamma"]},
        step_executor=lambda step, _inp: {"ok": True, "exit_code": 0, "stdout": "gamma"},
        report_path=report_path,
        existing_store_file=existing_file,
    )
    assert result["existing_store_count"] == 1
    assert len(result["report"]["compiled_dags"]) == 1
    assert len(result["report"]["persisted_paths"]) == 1
    assert len(result["replay_receipts"]) == 1
    receipt = result["replay_receipts"][0]
    assert receipt["status"] == "ok"
    assert receipt["steps_passed"] == receipt["steps_total"] >= 1
    assert report_path.is_file()
    saved = json.loads(report_path.read_text(encoding="utf-8"))
    assert saved["report"]["compiled_dags"][0]["dag_sha256"] == result["report"]["compiled_dags"][0]["dag_sha256"]

    # Also verify replay_mode="dag" via CerebellumDagRunner (2-arg callback).
    dag_calls: list[int] = []

    def _dag_step_exec(step: TrajectoryStep, _inp: Any) -> dict[str, Any]:
        dag_calls.append(step.step_index)
        return {"ok": True, "exit_code": 0, "stdout": "gamma"}

    dag_result = distill_and_verify_trajectories(
        trajectories=trajs,
        min_support=2,
        store_dir=store_dir,
        replay_mode="dag",
        replay_inputs={"label": "gamma", "step0_arg1": "gamma", "step0_argv": ["echo", "gamma"]},
        step_executor=_dag_step_exec,
    )
    assert len(dag_result["replay_receipts"]) == 1
    assert dag_result["replay_receipts"][0]["status"] == "ok"
    assert len(dag_calls) >= 1
    dag_outputs = dag_result["replay_receipts"][0]["outputs"]
    assert dag_outputs
    assert dag_outputs["step_0"]["stdout"] == "gamma"

    # Unsupported replay_mode fails loudly.
    with pytest.raises(ValueError, match="Unsupported replay_mode"):
        distill_and_verify_trajectories(trajectories=trajs, replay_mode="invalid_mode")


def test_distill_and_verify_trajectories_blocks_tier_b_and_redacts_secrets(tmp_path: Path) -> None:
    report_path = tmp_path / "distill_safe_report.json"
    fake_secret = "sk-testsecret98765432"
    clean_t1 = _make_cli_trajectory("clean-1", ["echo", "ok"])
    clean_t2 = _make_cli_trajectory("clean-2", ["echo", "ok"])
    secret_t = _make_cli_trajectory(
        "secret-1",
        ["echo", "ok"],
        workflow_name="secret_workflow",
        metadata={"note": f"token={fake_secret}"},
    )
    blocked_t = _make_cli_trajectory(
        "blocked-1",
        ["rm", "-rf", "/"],
        workflow_name="destructive_workflow",
        metadata={"action_hint": "password login credential"},
    )

    payload = distill_and_verify_trajectories(
        trajectories=[clean_t1, clean_t2, secret_t, blocked_t],
        min_support=2,
        store_dir=tmp_path / "store",
        report_path=report_path,
    )
    blocked_by_id = {entry["trajectory_id"]: entry["reason"] for entry in payload["report"]["blocked_tier_b"]}
    assert "blocked-1" in blocked_by_id
    assert "secret-1" in blocked_by_id
    assert len(payload["report"]["compiled_dags"]) == 1
    serialized = report_path.read_text(encoding="utf-8")
    assert fake_secret not in serialized
    assert fake_secret not in json.dumps(payload)


def test_distill_equivalence_verification_and_verifier_mismatch(tmp_path: Path) -> None:
    eq_ws = tmp_path / "eq_ws"
    trajs = [
        _make_cli_trajectory("eq-1", ["echo", "hello"]),
        _make_cli_trajectory("eq-2", ["echo", "hello"]),
    ]
    res = distill_and_verify_trajectories(
        trajectories=trajs,
        min_support=2,
        enable_action_demotion=True,
        verify_equivalence=True,
        equivalence_workspace_dir=eq_ws,
        store_dir=tmp_path / "eq_store",
    )
    assert len(res["equivalence_receipts"]) == 2
    assert all(isinstance(r["equivalent"], bool) for r in res["equivalence_receipts"])

    # Direct DemotionEquivalenceVerifier behavioral checks (equal vs diverging).
    gui_step = TrajectoryStep(step_index=0, modality="cli", action="exec", params={"argv": ["echo", "hi"]})
    dem_step = TrajectoryStep(step_index=0, modality="cli", action="exec", params={"argv": ["echo", "hi"]})
    verifier = DemotionEquivalenceVerifier()
    eq_ok = verifier.verify(
        [gui_step],
        [dem_step],
        workspace_dir=tmp_path / "v_ok",
        gui_executor=lambda _s, ws: ((ws / "out.txt").write_text("same", encoding="utf-8") and None) or {"ok": True, "exit_code": 0},
        demoted_executor=lambda _s, ws: ((ws / "out.txt").write_text("same", encoding="utf-8") and None) or {"ok": True, "exit_code": 0},
    )
    assert eq_ok.equivalent is True
    assert eq_ok.mismatches == []

    eq_diff = verifier.verify(
        [gui_step],
        [dem_step],
        workspace_dir=tmp_path / "v_diff",
        gui_executor=lambda _s, ws: ((ws / "out.txt").write_text("A", encoding="utf-8") and None) or {"ok": True, "exit_code": 0},
        demoted_executor=lambda _s, ws: ((ws / "out.txt").write_text("B", encoding="utf-8") and None) or {"ok": True, "exit_code": 1},
    )
    assert eq_diff.equivalent is False
    assert any("file_hash_mismatch" in m for m in eq_diff.mismatches)
    assert any("exit_codes_mismatch" in m for m in eq_diff.mismatches)


def test_distill_skips_equivalence_for_dry_run_traces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eq_calls: list[Any] = []

    def _spy(*args: Any, **kwargs: Any) -> Any:
        eq_calls.append((args, kwargs))
        raise AssertionError("verify_demotion_equivalence must be skipped on dry_run traces")

    monkeypatch.setattr(cb_compiler.demotion_verifier, "verify_demotion_equivalence", _spy)
    dry_trajs = [
        _make_cli_trajectory("dry-1", ["echo", "alpha"], provenance="dry_run"),
        _make_cli_trajectory("dry-2", ["echo", "alpha"], provenance="dry_run"),
    ]
    res = distill_and_verify_trajectories(
        trajectories=dry_trajs,
        min_support=2,
        require_live_provenance=True,
        enable_action_demotion=True,
        verify_equivalence=True,
        store_dir=tmp_path / "dry_store",
    )
    assert eq_calls == []
    assert res["equivalence_receipts"] == []
    assert res["report"]["compiled_dags"] == []


def test_distill_rejects_failed_equivalence_with_blocked_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cb_compiler.demotion_verifier,
        "verify_demotion_equivalence",
        lambda *_args, **_kwargs: DemotionEquivalenceReceipt(
            equivalent=False,
            blocked_reasons=["mock_blocked"],
        ),
    )
    trajs = [
        _make_cli_trajectory("eq-fail-1", ["echo", "hello"]),
        _make_cli_trajectory("eq-fail-2", ["echo", "hello"]),
    ]
    res = distill_and_verify_trajectories(
        trajectories=trajs,
        min_support=2,
        enable_action_demotion=True,
        verify_equivalence=True,
        store_dir=tmp_path / "eq_fail_store",
    )
    assert res["report"]["compiled_dags"] == []
    assert len(res["rejected_equivalence"]) == 2
    assert all(r["equivalent"] is False for r in res["rejected_equivalence"])
    assert all(r["blocked_reasons"] == ["mock_blocked"] for r in res["rejected_equivalence"])


def test_auto_compiler_runner_replay_seal_tamper_rejected(tmp_path: Path) -> None:
    store_dir = tmp_path / "cb_store"
    compiler = CerebellumAutoCompiler(min_support=2, store_dir=store_dir)
    trajs = [
        _make_cli_trajectory("c1", ["echo", "one"], inputs={"v": "one"}),
        _make_cli_trajectory("c2", ["echo", "two"], inputs={"v": "two"}),
    ]
    report = compiler.compile(trajectories=trajs, persist=True)
    assert len(report.compiled_dags) == 1
    dag = report.compiled_dags[0]
    assert dag.verify_seal() == (True, "ok")

    replay_inputs = {"v": "two", "step0_arg1": "two", "step0_argv": ["echo", "two"]}
    runner = CerebellumDagRunner()
    dag_calls: list[int] = []

    def _runner_exec(step: TrajectoryStep, _inp: Any) -> dict[str, Any]:
        dag_calls.append(step.step_index)
        return {"ok": True, "exit_code": 0, "stdout": "two"}

    runner_receipt = runner.replay(
        dag,
        replay_inputs,
        step_executor=_runner_exec,
    )
    assert runner_receipt.status == "ok"
    assert len(dag_calls) >= 1
    assert runner_receipt.outputs
    assert runner_receipt.outputs["step_0"]["stdout"] == "two"

    replay_receipt = replay_compiled_cerebellum(
        dag,
        inputs=replay_inputs,
        step_executor=lambda _step, _inp: {"ok": True, "exit_code": 0},
    )
    assert replay_receipt.status == "ok"
    assert replay_receipt.steps_passed == replay_receipt.steps_total

    # Tampering breaks seal verification on replay.
    tampered = copy.deepcopy(dag)
    tampered.workflow_name = "tampered_workflow"
    with pytest.raises(PlaybookIntegrityError):
        replay_compiled_cerebellum(tampered, inputs=replay_inputs)


def test_live_smartscripts_and_root_cli_entrypoints(tmp_path: Path) -> None:
    store_dir = tmp_path / "cli_cb_store"
    compiler = CerebellumAutoCompiler(min_support=2, store_dir=store_dir)
    report = compiler.compile(
        trajectories=[
            _make_cli_trajectory("cli-1", ["echo", "ok"]),
            _make_cli_trajectory("cli-2", ["echo", "ok"]),
        ],
        persist=True,
    )
    dag_path = Path(report.persisted_paths[0])

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc_inspect = smartscripts_cli.main(["cerebellum", "inspect", str(dag_path), "--json"])
    assert rc_inspect == 0
    inspect_payload = json.loads(buf.getvalue())
    assert inspect_payload["seal_ok"] is True

    buf_list = io.StringIO()
    with redirect_stdout(buf_list):
        rc_list = smartscripts_cli.main(["list", "--store-dir", str(store_dir), "--json"])
    assert rc_list == 0
    assert json.loads(buf_list.getvalue())["ok"] is True

    buf_cat = io.StringIO()
    with redirect_stdout(buf_cat):
        rc_cat = fractalpus_cli.main(["compose", "catalog", "--repo-root", str(REPO_ROOT), "--json"])
    assert rc_cat == 0
    cat_payload = json.loads(buf_cat.getvalue())
    node_ids = {n["id"] for n in cat_payload["nodes"]}
    assert any(nid.startswith("blood:") for nid in node_ids)
    assert "portal:jev_s1" in node_ids


# ---------------------------------------------------------------------------
# Pillar 1B: cerebellum_cells.trajectory
# ---------------------------------------------------------------------------


def test_trajectory_pipeline_and_exports_cover_all_eleven_cells() -> None:
    pipeline = build_trajectory_cell_pipeline()
    expected_cells = {
        "constants",
        "redact",
        "validation",
        "anchors",
        "dhash",
        "anchor_ring_match",
        "normalization",
        "playbook",
        "drift_models",
        "drift_resolvers",
        "engine",
    }
    assert expected_cells.issubset(set(pipeline))
    exports = collect_all_exports()
    for required_sym in (
        "DesktopAnchor",
        "BrowserAnchor",
        "CliAnchor",
        "SubPlaybookAnchor",
        "HybridNodeAnchor",
        "TrajectoryStep",
        "ActionTrajectory",
        "compute_dhash_hamming",
        "match_anchor_ring_candidates",
        "normalize_trajectory",
        "ProceduralCerebellumCompiler",
        "detect_step_drift",
        "HostedJevVisionDriftResolver",
        "GroundingCascadeDriftResolver",
        "ProceduralCerebellumEngine",
    ):
        assert required_sym in exports
    assert callable(cb_compiler.distill_and_verify_trajectories)
    assert callable(cb_trajectory.distill_cli_trajectory_batch)


def test_trajectory_anchors_roundtrip_and_validation_helpers() -> None:
    desktop = DesktopAnchor(
        window_title_pattern="Editor",
        process_name="editor.exe",
        uia_automation_id="btn_save",
        roi_norm_milli=(100, 200, 50, 40),
        sibling_offsets=[{"dx_milli": 10, "dy_milli": -5, "role": "button", "dhash": "0123456789abcdef"}],
    )
    assert DesktopAnchor.from_dict(desktop.to_dict()) == desktop

    browser = BrowserAnchor(
        url_pattern="https://example.test/*",
        css_selector="#submit",
        ax_role="button",
        dom_assertion={"text": "Save"},
    )
    assert BrowserAnchor.from_dict(browser.to_dict()) == browser

    cli_anchor = CliAnchor(argv=["echo", "ok"], expected_exit_code=0, stdout_contains="ok")
    assert CliAnchor.from_dict(cli_anchor.to_dict()) == cli_anchor

    sub = SubPlaybookAnchor(target_playbook_id="child-pb", target_version=1, input_bindings={"x": "y"})
    assert SubPlaybookAnchor.from_dict(sub.to_dict()) == sub

    hybrid = HybridNodeAnchor(node_tier="system1_jev", prompt_template="Check {x}", confidence_threshold=0.8)
    assert HybridNodeAnchor.from_dict(hybrid.to_dict()) == hybrid

    assert _validate_roi_norm_milli([0, 100, 200, 300]) == (0, 100, 200, 300)
    with pytest.raises(Exception):
        _validate_roi_norm_milli([0, 100, 200, 1500])
    with pytest.raises(Exception):
        _validate_roi_norm_milli([True, 0, 1, 1])

    assert _validate_pixel_hash_anchor("deadbeef01234567") == "deadbeef01234567"
    with pytest.raises(Exception):
        _validate_pixel_hash_anchor("data:image/png;base64,AAAA")

    norm_offsets = _validate_sibling_offsets([{"dx_milli": 15, "dy_milli": -20, "role": "label"}])
    assert norm_offsets == [{"dx_milli": 15, "dy_milli": -20, "role": "label"}]
    with pytest.raises(Exception):
        _validate_sibling_offsets(["invalid-entry"])  # type: ignore[list-item]


def test_dhash_and_anchor_ring_match_local_drift_resolution() -> None:
    frame = _make_rgb_frame(64, 64)
    fp = compute_anchor_ring_fingerprints(
        (16, 16, 24, 24),
        frame_rgb=frame,
        siblings=[{"bbox": (42, 16, 12, 24), "role": "button", "label": "Cancel"}],
    )
    assert fp["inner_ring_dhash"] and fp["outer_ring_dhash"]
    assert compute_dhash_hamming(fp["inner_ring_dhash"], fp["inner_ring_dhash"]) == 0
    flipped = ("0" if fp["inner_ring_dhash"][0] != "0" else "f") + fp["inner_ring_dhash"][1:]
    assert compute_dhash_hamming(fp["inner_ring_dhash"], flipped) > 0

    anchor = DesktopAnchor(window_title_pattern="App", uia_name="Submit")
    changed = populate_desktop_anchor_ring(
        anchor,
        bbox=(16, 16, 24, 24),
        frame_rgb=frame,
        siblings=[{"bbox": (42, 16, 12, 24), "role": "button", "label": "Cancel"}],
    )
    assert changed is True
    assert anchor.has_anchor_ring() is True

    # Matching candidate hits at $0 token cost; distractor is rejected.
    hit = match_anchor_ring_candidates(
        anchor,
        candidates=[
            {
                "roi_norm_milli": anchor.roi_norm_milli,
                "inner_ring_dhash": anchor.inner_ring_dhash,
                "outer_ring_dhash": anchor.outer_ring_dhash,
                "sibling_offsets": anchor.sibling_offsets,
            },
            {
                "roi_norm_milli": (700, 700, 100, 100),
                "inner_ring_dhash": "ffffffffffffffff",
                "outer_ring_dhash": "0000000000000000",
                "sibling_offsets": [],
            },
        ],
    )
    assert hit["hit"] is True
    assert hit["tokens_used"] == 0
    assert hit["estimated_cost_usd"] == 0.0

    miss = match_anchor_ring_candidates(
        anchor,
        candidates=[
            {
                "roi_norm_milli": (700, 700, 100, 100),
                "inner_ring_dhash": "ffffffffffffffff",
                "outer_ring_dhash": "0000000000000000",
                "sibling_offsets": [],
            }
        ],
    )
    assert miss["hit"] is False

    # Local anchor ring drift healing resolves cleanly without hosted tokens.
    step = TrajectoryStep(step_index=0, modality="desktop", action="click", desktop_anchor=anchor)
    pb = CompiledPlaybook(playbook_id="pb-ring", workflow_name="ring", steps=[step]).seal()
    sig = DriftSignal(
        playbook_id=pb.playbook_id,
        playbook_version=pb.version,
        step_index=0,
        modality="desktop",
        drift_kind="missing_uia_node",
        reason="uia moved",
        expected_anchor=anchor.to_dict(),
        observed_state={
            "candidate_regions": [
                {
                    "roi_norm_milli": (280, 250, 375, 375),
                    "inner_ring_dhash": anchor.inner_ring_dhash,
                    "outer_ring_dhash": anchor.outer_ring_dhash,
                    "sibling_offsets": anchor.sibling_offsets,
                }
            ]
        },
    )
    resolution = resolve_local_anchor_ring_drift(sig, step, pb)
    assert resolution is not None
    assert resolution.resolved is True
    assert resolution.resolver_kind == "local_anchor_ring"
    assert resolution.tokens_used == 0
    assert resolution.estimated_cost_usd == 0.0


def test_normalization_redact_tier_b_cluster_and_playbook_compile() -> None:
    raw_secret = "ghp_" + "1234567890abcdef12345678"
    win_home_sample = "C:\\Us" + "ers\\alice\\doc.txt"
    assert raw_secret not in _redact_string(f"auth {raw_secret} {win_home_sample}")
    assert "<USER_HOME>" in _redact_string(win_home_sample)
    raw_sk = "sk-" + "abcdef12345678"
    redacted = _redact_value({"password": "super-secret-value", "nested": raw_sk})
    assert redacted["password"] == "<REDACTED>"
    assert raw_sk not in redacted["nested"]

    # Fingerprints stay invariant across varying argument values.
    t1 = _make_cli_trajectory("n1", ["echo", "first"], inputs={"msg": "first"})
    t2 = _make_cli_trajectory("n2", ["echo", "second"], inputs={"msg": "second"})
    assert compute_trajectory_fingerprint(normalize_trajectory(t1)) == compute_trajectory_fingerprint(
        normalize_trajectory(t2)
    )

    blocked_step = TrajectoryStep(
        step_index=0,
        modality="cli",
        action="exec",
        params={"argv": ["echo", "x"], "shell": True},
    )
    is_blocked, reason = is_tier_b_blocked_step(blocked_step)
    assert is_blocked is True and "shell" in reason

    ok_step = TrajectoryStep(step_index=0, modality="cli", action="exec", params={"argv": ["echo", "ok"]})
    assert is_tier_b_blocked_step(ok_step)[0] is False

    clusters = cluster_trajectories([t1, t2], min_support=2, require_live_provenance=True)
    assert len(clusters) == 1
    pb, receipt = ProceduralCerebellumCompiler(min_support=2).compile_cluster(clusters[0])
    assert pb.verify_seal() == (True, "ok")
    assert receipt.verified is True


def test_drift_models_resolvers_and_engine_replay() -> None:
    browser = BrowserAnchor(url_pattern="https://app.test/home", css_selector="#save")
    step = TrajectoryStep(step_index=0, modality="browser", action="click", browser_anchor=browser)
    pb = CompiledPlaybook(playbook_id="pb-drift", workflow_name="drift", steps=[step]).seal()

    # Clean observation yields no drift.
    assert detect_step_drift(step, {"ok": True, "observed_url": "https://app.test/home"}, pb, {}) is None

    sig = detect_step_drift(step, {"selector_found": False, "error": "gone"}, pb, {})
    assert sig is not None and sig.drift_kind == "missing_selector"
    assert DriftSignal.from_dict(sig.to_dict()).drift_kind == "missing_selector"

    # HostedJevVisionDriftResolver with deterministic client stub.
    resolver = HostedJevVisionDriftResolver(
        vision_client=lambda _payload: {
            "resolved": True,
            "anchor_patch": {"css_selector": "#save-v2"},
            "input_tokens": 100,
            "output_tokens": 20,
            "call_id": "jev-stub-1",
        }
    )
    res = resolver(sig, step, pb)
    assert res.resolved is True
    assert res.patched_step is not None
    assert res.patched_step.browser_anchor is not None
    assert res.patched_step.browser_anchor.css_selector == "#save-v2"
    assert DriftResolution.from_dict(res.to_dict()).resolved is True

    # Sensitive-redacted steps refuse hosted escalation.
    sensitive_step = copy.deepcopy(step)
    sensitive_step.sensitive_redacted = True
    blocked_res = resolver(sig, sensitive_step, pb)
    assert blocked_res.resolved is False
    assert blocked_res.reason == "blocked_sensitive_redacted"

    # GroundingCascadeDriftResolver resolves desktop anchor-ring locally.
    frame = _make_rgb_frame(64, 64)
    d_anchor = DesktopAnchor(window_title_pattern="App", uia_name="OK")
    populate_desktop_anchor_ring(d_anchor, bbox=(16, 16, 24, 24), frame_rgb=frame)
    d_step = TrajectoryStep(step_index=0, modality="desktop", action="click", desktop_anchor=d_anchor)
    d_pb = CompiledPlaybook(playbook_id="pb-cascade", workflow_name="cascade", steps=[d_step]).seal()
    d_sig = DriftSignal(
        playbook_id=d_pb.playbook_id,
        playbook_version=d_pb.version,
        step_index=0,
        modality="desktop",
        drift_kind="missing_uia_node",
        reason="moved",
        expected_anchor=d_anchor.to_dict(),
        observed_state={
            "candidates": [
                {
                    "roi_norm_milli": d_anchor.roi_norm_milli,
                    "inner_ring_dhash": d_anchor.inner_ring_dhash,
                    "outer_ring_dhash": d_anchor.outer_ring_dhash,
                    "sibling_offsets": d_anchor.sibling_offsets,
                }
            ]
        },
    )
    cascade_res = GroundingCascadeDriftResolver(vision_handler=None)(d_sig, d_step, d_pb)
    assert cascade_res.resolved is True
    assert cascade_res.resolver_kind == "local_anchor_ring"

    # Engine replay executes clean step with 0 tokens.
    cli_step = TrajectoryStep(step_index=0, modality="cli", action="exec", params={"argv": ["echo", "hi"]})
    cli_pb = CompiledPlaybook(playbook_id="pb-eng", workflow_name="eng", steps=[cli_step]).seal()
    eng_receipt, _final_pb, heal_rec = ProceduralCerebellumEngine().replay(
        cli_pb,
        {},
        step_executor=lambda _s, _inp, _out: {"ok": True, "exit_code": 0},
    )
    assert eng_receipt.verified is True
    assert eng_receipt.tokens_used == 0
    assert heal_rec is None


def test_distill_cli_trajectory_batch_full_pipeline(tmp_path: Path) -> None:
    frame = _make_rgb_frame(64, 64)
    anchor = DesktopAnchor(window_title_pattern="Tool", uia_name="Run")
    populate_desktop_anchor_ring(anchor, bbox=(16, 16, 24, 24), frame_rgb=frame)

    fake_secret = "sk-batchsecret12345678"

    def _make_desktop_traj(tid: str) -> ActionTrajectory:
        step = TrajectoryStep(
            step_index=0,
            modality="desktop",
            action="click",
            desktop_anchor=copy.deepcopy(anchor),
            outputs={"observed_window_title": "CompletelyDifferentWindow"},
            metadata={"note": f"key={fake_secret}"},
            succeeded=True,
        )
        return ActionTrajectory(
            trajectory_id=tid,
            workflow_name="desktop_run",
            steps=[step],
            verified=True,
            provenance="live_execution",
        )

    blocked = _make_cli_trajectory(
        "tierb-blocked",
        ["echo", "pay"],
        workflow_name="pay_flow",
        metadata={"note": "credit card payment checkout"},
    )

    persist_dir = tmp_path / "traj_batch"
    report = distill_cli_trajectory_batch(
        [_make_desktop_traj("d1"), _make_desktop_traj("d2"), blocked],
        min_support=2,
        step_executor=lambda _s, _inp, _out: {
            "ok": True,
            "observed_window_title": "Tool",
            "outputs": {"observed_window_title": "Tool"},
        },
        persist_dir=persist_dir,
    )
    assert report["cluster_count"] == 1
    assert len(report["blocked_trajectories"]) == 1
    assert report["blocked_trajectories"][0]["trajectory_id"] == "tierb-blocked"
    assert len(report["anchor_ring_checks"]) == 2
    assert all(check["ring_ready"] is True for check in report["anchor_ring_checks"])
    assert any(diag["drift_kind"] == "window_mismatch" for diag in report["drift_diagnostics"])
    assert len(report["compiled_playbooks"]) == 1
    assert len(report["replay_results"]) == 1
    assert report["replay_results"][0]["receipt"]["verified"] is True

    persisted_file = persist_dir / "trajectory_batch_report.json"
    assert persisted_file.is_file()
    assert report["persisted_report_path"].endswith("trajectory_batch_report.json")
    persisted_text = persisted_file.read_text(encoding="utf-8")
    assert fake_secret not in persisted_text
    assert fake_secret not in json.dumps(report)


def test_trajectory_cerebellum_star_import_and_inferred_replay_inputs() -> None:
    ns: dict[str, Any] = {}
    exec("from fractalpus.smartscripts.trajectory_cerebellum import *", ns)
    assert callable(ns["build_trajectory_cell_pipeline"])
    assert callable(ns["distill_cli_trajectory_batch"])

    captured_inputs: list[dict[str, Any]] = []

    def _exec(_step: TrajectoryStep, inp: Any, _out: Any) -> dict[str, Any]:
        captured_inputs.append(dict(inp))
        return {"ok": True, "exit_code": 0}

    report = distill_cli_trajectory_batch(
        [
            _make_cli_trajectory("inf-1", ["echo", "alpha"]),
            _make_cli_trajectory("inf-2", ["echo", "beta"]),
        ],
        min_support=2,
        step_executor=_exec,
    )
    assert len(report["replay_results"]) == 1
    assert report["replay_results"][0]["receipt"]["verified"] is True
    assert len(captured_inputs) == 1
    assert "step0_arg1" in captured_inputs[0]
    assert captured_inputs[0]["step0_arg1"] in {"alpha", "beta"}


# ---------------------------------------------------------------------------
# Pillar 2: Curated Recursive smartscript.v2 Auto-Composer Portal Packs
# ---------------------------------------------------------------------------


def test_curated_portal_pack_registry_and_cache_isolation() -> None:
    expected_ids = (
        "pre-pr-full-gate",
        "perturbation-jev-audit",
        "strangler-cell-verify",
        "release-activation-parity",
    )
    assert CURATED_PORTAL_PACK_IDS == expected_ids

    packs = list_curated_portal_packs()
    assert [p["composition"]["composition_id"] for p in packs] == list(expected_ids)

    assert get_curated_portal_pack("does-not-exist-pack") is None

    # Verify deep-copy isolation across calls.
    first = get_curated_portal_pack("pre-pr-full-gate")
    assert first is not None
    first["composition"]["goal"] = "MUTATED_BY_TEST"
    second = get_curated_portal_pack("pre-pr-full-gate")
    assert second is not None
    assert second["composition"]["goal"] != "MUTATED_BY_TEST"

    registry = get_curated_pack_registry()
    assert registry["pack_ids"] == expected_ids
    assert callable(registry["list_packs"])
    assert callable(registry["get_pack"])
    assert callable(registry["validate_packs"])
    assert callable(registry["match_command"])

    validation = validate_curated_portal_packs(REPO_ROOT)
    assert validation["valid"] is True
    assert validation["validated_count"] == 4
    assert validation["errors"] == []


@pytest.mark.parametrize(
    "pack_id",
    [
        "pre-pr-full-gate",
        "perturbation-jev-audit",
        "strangler-cell-verify",
        "release-activation-parity",
    ],
)
def test_each_curated_portal_pack_satisfies_v2_and_three_gear_invariants(pack_id: str) -> None:
    pack = get_curated_portal_pack(pack_id)
    assert pack is not None

    # Exact content_sha256 integrity over canonical_json_dumps(body_without_sha).
    body_without_sha = {k: v for k, v in pack.items() if k != "content_sha256"}
    expected_sha = hashlib.sha256(canonical_json_dumps(body_without_sha).encode("utf-8")).hexdigest()
    assert pack["content_sha256"] == expected_sha

    # Zero needs_synthesis: true anywhere.
    assert _find_needs_synthesis_true(pack) == []

    # Gear-0 validation and smartscript.v2 DAG rendering.
    catalog = discover_portal_catalog(REPO_ROOT)
    comp = PortalCompositionV1.from_dict(pack["composition"])
    report = validate_portal_plan(comp, catalog=catalog, raise_on_error=False)
    assert report.valid is True
    assert report.errors == ()

    rendered_dag = render_smartscript_v2_dag(comp, catalog=catalog)
    assert rendered_dag["schema_version"] == "smartscript.v2"

    # Required 3-Gear nodes: blood:* S0 + portal:jev_s1 + portal:embedded_s2 + portal:branch.
    tri_state = {"act", "escalate", "hold"}
    assert any(n.kind == "call" and n.target_id.startswith("blood:") for n in comp.nodes)
    assert any(
        n.kind == "jev_s1"
        and n.target_id == "portal:jev_s1"
        and n.spec.get("wire_type") == "choice"
        and tri_state.issubset(set(n.spec.get("outcomes", ())))
        for n in comp.nodes
    )
    assert any(
        n.kind == "embedded_s2"
        and n.target_id == "portal:embedded_s2"
        and n.spec.get("model") == "deepseek/deepseek-v4.1-flash-1214"
        for n in comp.nodes
    )
    assert any(
        n.kind == "branch"
        and n.target_id == "portal:branch"
        and tri_state.issubset(set((n.spec.get("routes") or {})))
        for n in comp.nodes
    )


def test_compose_cmd_and_cli_verify_all_curated_packs() -> None:
    import argparse

    for pack_id in CURATED_PORTAL_PACK_IDS:
        pack_path = (
            REPO_ROOT
            / "fractalpus"
            / "smartscripts"
            / "auto_composer_packs"
            / f"{pack_id}.portal.json"
        )
        assert pack_path.is_file()

        # Direct compose_cmd invocation.
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="cmd", required=True)
        compose_cmd.register_parser(sub)
        args = parser.parse_args(
            ["compose", "verify", "--input", str(pack_path), "--repo-root", str(REPO_ROOT), "--json"]
        )
        buf_direct = io.StringIO()
        with redirect_stdout(buf_direct):
            rc_direct = compose_cmd.cmd_compose(args)
        assert rc_direct == 0
        payload_direct = json.loads(buf_direct.getvalue())
        assert payload_direct["valid"] is True
        assert payload_direct["errors"] == []

        # Live fractalpus.cli.main invocation.
        buf_cli = io.StringIO()
        with redirect_stdout(buf_cli):
            rc_cli = fractalpus_cli.main(
                ["compose", "verify", "--input", str(pack_path), "--repo-root", str(REPO_ROOT), "--json"]
            )
        assert rc_cli == 0
        payload_cli = json.loads(buf_cli.getvalue())
        assert payload_cli["valid"] is True
        assert payload_cli["errors"] == []


# ---------------------------------------------------------------------------
# Pillar 3: adhoc_interceptor.py, live PreToolUse hooks, DecisionEffectV1 & distillation
# ---------------------------------------------------------------------------


def test_evaluate_shell_command_redirects_core_smartscripts_with_inputs(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    _write_healthy_smartscript(ops_dir, "merge-closeout")
    _write_healthy_smartscript(ops_dir, "pre-pr-verify")

    merge_dec = interceptor.evaluate_shell_command(
        "gh pr merge 42 --squash && git worktree remove D:/wt/pr42",
        ws_root=tmp_path,
    )
    assert merge_dec.action == "deny"
    assert merge_dec.matched is True
    assert merge_dec.rule_id == "merge-closeout"
    assert merge_dec.replacement_command is not None
    assert "--input pr_number=42" in merge_dec.replacement_command
    assert "--input worktree_path=D:/wt/pr42" in merge_dec.replacement_command

    pre_pr_dec = interceptor.evaluate_shell_command(
        "python scripts/anti_theater_guard.py && python scripts/check_public_hygiene.py",
        ws_root=tmp_path,
    )
    assert pre_pr_dec.action == "deny"
    assert pre_pr_dec.rule_id == "pre-pr-verify"
    assert (ops_dir / "capability_ledger.jsonl").is_file()

    repo_root_dec = interceptor.evaluate_shell_command(
        "python scripts/anti_theater_guard.py --repo-root D:/custom/repo && python scripts/check_public_hygiene.py",
        ws_root=tmp_path,
    )
    assert repo_root_dec.action == "deny"
    assert repo_root_dec.replacement_command is not None
    assert "--input repo_root=D:/custom/repo" in repo_root_dec.replacement_command
    assert re.search(r"--input\s+repo_root=\.(?=\s|$)", repo_root_dec.replacement_command) is None


def test_match_curated_portal_for_command_positives_and_negatives() -> None:
    assert match_curated_portal_for_command("ruff check . && pytest -q")["pack_id"] == "pre-pr-full-gate"  # type: ignore[index]
    assert match_curated_portal_for_command("python perturbation_test.py --jev") ["pack_id"] == "perturbation-jev-audit"  # type: ignore[index]
    assert match_curated_portal_for_command("python check_organ_wiring.py --cell foo && pytest")["pack_id"] == "strangler-cell-verify"  # type: ignore[index]
    assert match_curated_portal_for_command("pip install dist/pkg.whl && git tag v1.2.3")["pack_id"] == "release-activation-parity"  # type: ignore[index]

    assert match_curated_portal_for_command("") is None
    assert match_curated_portal_for_command(None) is None  # type: ignore[arg-type]
    assert match_curated_portal_for_command("fractalpus status --json") is None
    assert match_curated_portal_for_command("pytest -q") is None


def test_evaluate_shell_command_redirects_curated_portal_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dec = interceptor.evaluate_shell_command("ruff check . && pytest -q", ws_root=tmp_path)
    assert dec.action == "advisory"
    assert dec.matched is True
    assert dec.target_id == "pre-pr-full-gate"
    assert dec.bypass_reason is None
    assert dec.replacement_command is not None
    assert "pre-pr-full-gate.portal.json" in dec.replacement_command

    monkeypatch.setattr(interceptor, "get_curated_portal_pack", lambda _id: None)
    unavail_dec = interceptor.evaluate_shell_command("ruff check . && pytest -q", ws_root=tmp_path)
    assert unavail_dec.action == "allow"
    assert unavail_dec.bypass_reason == "curated_portal_unavailable: pre-pr-full-gate"


def test_evaluate_shell_command_fail_open_and_self_heal_ticket(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    # Missing/unhealthy SmartScript -> fail-open allow.
    unhealthy = interceptor.evaluate_shell_command(
        "gh pr merge 99 --squash && git worktree remove wt99",
        ws_root=tmp_path,
    )
    assert unhealthy.action == "allow"
    assert unhealthy.bypass_reason is not None
    assert unhealthy.bypass_reason.startswith("smartscript_unhealthy")

    _write_healthy_smartscript(ops_dir, "merge-closeout")

    # mode="off" -> allow.
    off_dec = interceptor.evaluate_shell_command(
        "gh pr merge 99 --squash && git worktree remove wt99",
        ws_root=tmp_path,
        mode="off",
    )
    assert off_dec.action == "allow"
    assert off_dec.matched is False

    # Env bypass -> allow.
    env_dec = interceptor.evaluate_shell_command(
        "gh pr merge 99 --squash && git worktree remove wt99",
        ws_root=tmp_path,
        env={"FRACTALPUS_ALLOW_ADHOC": "1"},
    )
    assert env_dec.action == "allow"
    assert env_dec.bypass_reason == "env_FRACTALPUS_ALLOW_ADHOC"

    # --raw-adhoc-reason logs redacted ticket to self_heal_tickets.jsonl.
    secret = "sk-" + "ticketsecret12345678"
    reason_dec = interceptor.evaluate_shell_command(
        f'gh pr merge 99 --squash && git worktree remove wt99 # --raw-adhoc-reason "debug {secret}"',
        ws_root=tmp_path,
    )
    assert reason_dec.action == "allow"
    assert reason_dec.bypass_reason == "raw_adhoc_reason"
    tickets_path = ops_dir / "smartscripts" / "self_heal_tickets.jsonl"
    assert tickets_path.is_file()
    raw_tickets = tickets_path.read_text(encoding="utf-8")
    assert secret not in raw_tickets
    ticket = json.loads(raw_tickets.strip().splitlines()[-1])
    assert ticket["rule_id"] == "merge-closeout"
    assert "REDACTED" in ticket["reason"]


def test_live_pre_tool_use_guard_and_dispatcher_curated_portal(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    matching_payload = {
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "ruff check . && pytest -q", "Cwd": str(tmp_path)},
        },
        "workspacePaths": [str(tmp_path)],
    }
    benign_payload = {
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "git status", "Cwd": str(tmp_path)},
        },
        "workspacePaths": [str(tmp_path)],
    }

    # Direct standalone guard entrypoint (curated portal is advisory-only, never denies).
    guard_adv = smartscript_adhoc_guard.evaluate_pre_tool_use(matching_payload)
    assert str(guard_adv.get("decision", "")).lower() != "deny"
    assert "pre-pr-full-gate" in json.dumps(guard_adv)

    guard_allow = smartscript_adhoc_guard.evaluate_pre_tool_use(benign_payload)
    assert str(guard_allow.get("decision", "")).lower() != "deny"
    assert "pre-pr-full-gate" not in json.dumps(guard_allow)

    # Guard cell handler (_handle_pre_tool_use) passes through advisory matches (returns None)
    # while still invoking auto_composer_packs.catalog via live smartscript_adhoc_guard.
    ctx_match = GuardContext(
        payload=matching_payload,
        ws_root=tmp_path,
        topo={},
        tool_name="run_command",
        args={"CommandLine": "ruff check . && pytest -q", "Cwd": str(tmp_path)},
        harness="antigravity",
        level="L3",
        velocity_tier="standard",
        forbid_edit_levels=set(),
        law_val="",
        l2_mode="",
        sniper_max_files=5,
        is_cmd=True,
        cmd_text="ruff check . && pytest -q",
    )
    assert smartscript_adhoc_guard._handle_pre_tool_use(ctx_match) is None

    ctx_benign = copy.copy(ctx_match)
    ctx_benign.cmd_text = "git status"
    ctx_benign.args = {"CommandLine": "git status", "Cwd": str(tmp_path)}
    assert smartscript_adhoc_guard._handle_pre_tool_use(ctx_benign) is None

    # Full PreToolUse dispatcher entrypoint (RULE 3 live entrypoint).
    disp_match = pre_tool_use_dispatcher.dispatch_pre_tool_use(matching_payload, allow_native=False)
    assert str(disp_match.get("decision", "")).lower() != "deny"

    disp_allow = pre_tool_use_dispatcher.dispatch_pre_tool_use(benign_payload, allow_native=False)
    assert str(disp_allow.get("decision", "")).lower() != "deny"
    assert "pre-pr-full-gate" not in json.dumps(disp_allow)


def test_decision_effect_receipts_pass_effective_work_gates(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    _write_healthy_smartscript(ops_dir, "pre-pr-verify")

    # 1) Without consumer_receipt -> conservative dry_run / INVOKED, credit=0.0.
    unconfirmed_dec = interceptor.evaluate_shell_command(
        "ruff check . && pytest -q", ws_root=tmp_path, mode="enforce", write_ledger=True
    )
    assert unconfirmed_dec.decision_contract is not None and unconfirmed_dec.decision_effect is not None
    unconfirmed_gate = evaluate_decision_effect_gates(
        None,
        contract=unconfirmed_dec.decision_contract,
        effect=unconfirmed_dec.decision_effect,
    )
    assert unconfirmed_dec.decision_effect["provenance"] == "dry_run"
    assert unconfirmed_dec.decision_effect["claimed_state"] == "INVOKED"
    assert unconfirmed_dec.decision_effect["behavioral_delta"]["changed"] is False
    assert unconfirmed_dec.decision_effect["behavioral_delta"].get("awaiting_consumer_confirmation") is True
    assert unconfirmed_gate["operational_credit"] == 0.0
    assert unconfirmed_dec.decision_effect["estimated_savings"]["estimated"] is True
    assert "latency_ms" in unconfirmed_dec.decision_effect["measured_benefit"]

    adv_unconfirmed = interceptor.evaluate_shell_command(
        "ruff check . && pytest -q", ws_root=tmp_path, mode="advisory", write_ledger=False
    )
    assert adv_unconfirmed.decision_effect is not None
    assert adv_unconfirmed.decision_effect["provenance"] == "dry_run"
    assert adv_unconfirmed.decision_effect["claimed_state"] == "INVOKED"

    # 2) With genuine distinct consumer_receipt -> EFFECTIVE/CONSUMED, downgraded=False.
    deny_receipt = interceptor.build_interception_decision_receipt(
        action="deny",
        rule_id="pre-pr-verify",
        target_id="pre-pr-verify",
        replacement_command="fractalpus smartscripts run pre-pr-verify --input repo_root=.",
        latency_ms=0.3,
        consumer_receipt={
            "changed": True,
            "provenance": "live_execution",
            "certified_by": "hooks.guards.smartscript_adhoc_guard",
            "before": "ad_hoc_shell",
            "after": "fractalpus smartscripts run pre-pr-verify --input repo_root=.",
            "receipt_id": "r-1",
        },
    )
    deny_gate = evaluate_decision_effect_gates(
        None,
        contract=deny_receipt["decision_contract"],
        effect=deny_receipt["decision_effect"],
    )
    assert deny_receipt["decision_effect"]["provenance"] == "live_execution"
    assert deny_receipt["decision_effect"]["claimed_state"] == "EFFECTIVE"
    assert deny_receipt["decision_effect"]["default_on"] is True
    assert deny_receipt["decision_effect"]["identified_consumer"] != deny_receipt["decision_effect"]["producer_id"]
    assert deny_receipt["decision_effect"]["behavioral_delta"]["changed"] is True
    assert deny_gate["operational_credit"] == 1.0
    assert deny_gate["downgraded"] is False

    adv_receipt = interceptor.build_interception_decision_receipt(
        action="advisory",
        rule_id="pre-pr-full-gate",
        target_id="pre-pr-full-gate",
        replacement_command="fractalpus compose verify --input pre-pr-full-gate.portal.json",
        mode="advisory",
        latency_ms=0.3,
        consumer_receipt={
            "changed": True,
            "provenance": "live_execution",
            "certified_by": "hooks.guards.smartscript_adhoc_guard",
            "before": "ad_hoc_shell",
            "after": "fractalpus compose verify --input pre-pr-full-gate.portal.json",
            "receipt_id": "r-2",
        },
    )
    adv_gate = evaluate_decision_effect_gates(
        None,
        contract=adv_receipt["decision_contract"],
        effect=adv_receipt["decision_effect"],
    )
    assert adv_receipt["decision_effect"]["provenance"] == "live_execution"
    assert adv_receipt["decision_effect"]["claimed_state"] == "CONSUMED"
    assert adv_gate["downgraded"] is False

    # 3) Astra P1: persisted ledger rows (curated portal + core smartscript) must have
    # zero producer_id or provenance conflicts when evaluated by effective_work gates.
    core_dec = interceptor.evaluate_shell_command(
        "python scripts/anti_theater_guard.py && python scripts/check_public_hygiene.py",
        ws_root=tmp_path,
        mode="enforce",
        write_ledger=True,
    )
    assert core_dec.action == "deny"
    ledger_path = ops_dir / "capability_ledger.jsonl"
    assert ledger_path.is_file()
    ledger_rows = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(ledger_rows) >= 2
    target_kinds = {row["detail"]["target_kind"] for row in ledger_rows}
    assert "curated_portal" in target_kinds
    assert "smartscript" in target_kinds
    for ledger_row in ledger_rows:
        row_gate = evaluate_decision_effect_gates(ledger_row)
        assert "conflicting_producer_id" not in row_gate["gate_failures"]
        assert "conflicting_provenance" not in row_gate["gate_failures"]

    # 4) Bypassed allow -> dry_run, INVOKED, operational_credit=0.0, changed=False.
    bypass_receipt = interceptor.build_interception_decision_receipt(
        action="allow",
        rule_id="pre-pr-full-gate",
        target_id="pre-pr-full-gate",
        bypass_reason="env_FRACTALPUS_ALLOW_ADHOC",
        latency_ms=0.2,
    )
    bypass_gate = evaluate_decision_effect_gates(
        None,
        contract=bypass_receipt["decision_contract"],
        effect=bypass_receipt["decision_effect"],
    )
    assert bypass_receipt["decision_effect"]["provenance"] == "dry_run"
    assert bypass_receipt["decision_effect"]["claimed_state"] == "INVOKED"
    assert bypass_receipt["decision_effect"]["behavioral_delta"]["changed"] is False
    assert bypass_gate["operational_credit"] == 0.0


def test_distill_intercepted_trajectories_compile_redact_and_null_support(tmp_path: Path) -> None:
    tiny_script = tmp_path / "ok.py"
    tiny_script.write_text("print('ok')\n", encoding="utf-8")
    cmd = f'"{sys.executable}" "{tiny_script}"'
    store_dir = tmp_path / "distill_store"

    home_str = str(Path.home())

    def _real_step_executor(step: TrajectoryStep, _inp: Any) -> dict[str, Any]:
        assert step.cli_anchor is not None
        argv = [str(a).replace("<USER_HOME>", home_str) for a in step.cli_anchor.argv]
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            check=False,
        )
        return {"ok": proc.returncode == 0, "exit_code": proc.returncode, "stdout": proc.stdout}

    live_outcomes = [
        {"exit_code": 0, "provenance": "live_execution"},
        {"exit_code": 0, "provenance": "live_execution"},
    ]

    # Raw commands without observed_outcomes or step_executor must stay uncompiled / dry_run.
    for label, raw_cmds in (
        ("no_such_tool", ["no-such-tool nonexistent", "no-such-tool nonexistent"]),
        ("unobserved_real_cmd", [cmd, cmd]),
    ):
        raw_res = interceptor.distill_intercepted_trajectories(
            raw_cmds,
            workflow_name=label,
            store_dir=tmp_path / f"raw_{label}",
            min_support=2,
        )
        assert raw_res["compiled_dag"] is None
        assert raw_res["replay_verified"] is False
        assert raw_res["decision_effect"]["provenance"] == "dry_run"
        assert raw_res["decision_effect"]["claimed_state"] == "INVOKED"
        raw_gate = evaluate_decision_effect_gates(
            None,
            contract=raw_res["decision_contract"],
            effect=raw_res["decision_effect"],
        )
        assert raw_gate["operational_credit"] == 0.0

    # Real observed_outcomes + real step_executor -> compiled & replay_verified, credit=1.0.
    res = interceptor.distill_intercepted_trajectories(
        [cmd, cmd],
        workflow_name="ok_script_workflow",
        store_dir=store_dir,
        min_support=2,
        observed_outcomes=live_outcomes,
        step_executor=_real_step_executor,
    )
    assert res["compiled_dag"] is not None
    assert res["replay_verified"] is True
    assert isinstance(res["dag_sha256"], str) and len(res["dag_sha256"]) == 64
    assert len(res["persisted_paths"]) == 1
    assert Path(res["persisted_paths"][0]).is_file()
    gate = evaluate_decision_effect_gates(
        None,
        contract=res["decision_contract"],
        effect=res["decision_effect"],
    )
    assert gate["operational_credit"] == 1.0
    assert gate["downgraded"] is False

    # Compound command splitting for && and ;, and rejection of || and |.
    for sep, tag in (("&&", "and"), (";", "semi")):
        compound_cmd = f"{cmd} {sep} {cmd}"
        comp_res = interceptor.distill_intercepted_trajectories(
            [compound_cmd, compound_cmd],
            workflow_name=f"compound_{tag}_workflow",
            store_dir=tmp_path / f"compound_{tag}_store",
            min_support=2,
            observed_outcomes=live_outcomes,
            step_executor=_real_step_executor,
        )
        assert comp_res["compiled_dag"] is not None
        assert len(comp_res["compiled_dag"].steps) == 2
        assert comp_res["replay_verified"] is True

    unsupported_res = interceptor.distill_intercepted_trajectories(
        [f"{cmd} || {cmd}", f"{cmd} | {cmd}"],
        workflow_name="unsupported_shell_workflow",
        store_dir=tmp_path / "unsupported_store",
        min_support=2,
        observed_outcomes=live_outcomes,
        step_executor=_real_step_executor,
    )
    assert unsupported_res["compiled_dag"] is None
    assert len(unsupported_res["rejected_unsupported_shell"]) == 2
    reasons = {entry["reason"] for entry in unsupported_res["rejected_unsupported_shell"]}
    assert "unsupported_shell_operator:||" in reasons
    assert "unsupported_shell_operator:|" in reasons

    # Secret redaction check.
    sec1 = "sk-" + "testsecret12345678"
    sec2 = "ghp_" + "1234567890abcdef12345678"
    secret_cmd = f'"{sys.executable}" "{tiny_script}" --token {sec1} --gh {sec2}'
    sec_res = interceptor.distill_intercepted_trajectories(
        [secret_cmd, secret_cmd],
        workflow_name="redacted_script_workflow",
        store_dir=tmp_path / "secret_store",
        min_support=2,
        observed_outcomes=live_outcomes,
        step_executor=_real_step_executor,
    )
    assert sec_res["compiled_dag"] is not None
    dag_json = json.dumps(sec_res["compiled_dag"].to_dict())
    assert sec1 not in dag_json
    assert sec2 not in dag_json

    # Null / insufficient support check.
    null_res = interceptor.distill_intercepted_trajectories(
        [cmd],
        workflow_name="single_cmd_workflow",
        store_dir=tmp_path / "null_store",
        min_support=2,
        observed_outcomes=[{"exit_code": 0, "provenance": "live_execution"}],
        step_executor=_real_step_executor,
    )
    assert null_res["compiled_dag"] is None
    assert null_res["replay_verified"] is False
    assert null_res["decision_effect"]["provenance"] == "dry_run"
    null_gate = evaluate_decision_effect_gates(
        None,
        contract=null_res["decision_contract"],
        effect=null_res["decision_effect"],
    )
    assert null_gate["operational_credit"] == 0.0
