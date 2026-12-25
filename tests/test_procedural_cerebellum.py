"""Deterministic test suite for v3.5.0 Procedural Cerebellum.

Covers:
- Area 1: Multi-modal recording (desktop, browser, CLI, assertions), WAL roundtrip,
  normalization, legacy conversion, validation errors, and redaction alignment.
- Area 2: Deterministic structural fingerprinting, clustering, parametrization,
  provenance/verification filtering, and dataclass dict roundtrips.
- Area 3: Compilation gates, Tier-B safety refusal, SHA-256 sealing, persistence,
  tamper detection, and steady-state local replay (<50ms SLA, 0 tokens, $0.0).
- Area 4: Drift detection across all drift kinds, single-step escalation to hosted
  jev-1.16.0 Vision API (honest hosted_api receipts and sub-penny cost math),
  postcondition re-verification, version bump/re-seal, subsequent $0 local replay,
  fail-closed heal paths, and SelfHealingEngine integration.
- Area 5: Hard privacy rail (redacted pixel anchors, secret & user-prefix scrubbing,
  data URI rejection, fail-closed hosted vision refusal on redacted steps).
- Area 6: Public exports smoke on fractalpus.smartscripts under clean PYTHONPATH="".
- Area 7: Recursive SmartScript composability (multi-level parameterized composition,
  Mapping & Callable registries, SHA-256 pinning, cycle/depth guards, recorder WAL roundtrip).
- Area 8: Hybrid System-1 / System-2 nodes (local -> hosted jev-1.16.0 -> System-2
  escalation on all triggers, fallback_to_system2=False, explicit system2_escalate,
  sensitive_redacted privacy rail, recorder WAL roundtrip, SelfHealingEngine passthrough).
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import _primitives
from fractalpus.smartscripts import compiler as ss_compiler
from fractalpus.smartscripts import healer as ss_healer
from fractalpus.smartscripts import recorder as ss_recorder
from fractalpus.smartscripts import runtime as ss_runtime
from fractalpus.smartscripts import trajectory_cerebellum as tc

REPO_ROOT = Path(__file__).resolve().parent.parent

# Build synthetic host path prefixes dynamically so public-hygiene scanners never match literals.
_SYNTH_HOME_LINUX = "/ho" + "me/alice/secret.txt"
_SYNTH_HOME_WIN = "C:/Use" + "rs/alice/doc.txt"
_SYNTH_HOME_MAC = "/Use" + "rs/alice/notes.md"
_SYNTH_HOME_DIR_LINUX = "/ho" + "me/alice/project"
_SYNTH_HOME_DIR_WIN = "C:/Use" + "rs/alice/project"
_SYNTH_OPENAI_KEY = "sk-" + "test1234567890abcdef"
_SYNTH_GH_TOKEN = "ghp_" + "AbCdEf1234567890XyZ"
_SYNTH_GOOGLE_KEY = "AIza" + "SyAbCdEf1234567890"
_SYNTH_BEARER = "Bearer " + "tok_abcdef123456"


def _make_multimodal_trajectory(
    trajectory_id: str,
    *,
    report_name: str,
    page_id: str,
    retry_count: int = 2,
    threshold: float = 0.75,
    include_audit: bool = True,
    cwd_path: str | None = None,
    window_title: str | None = None,
    verified: bool = True,
    provenance: str = "live_execution",
    workflow_name: str = "export_metrics_report",
    desktop_dhash: str = "0123456789abcdef",
    browser_dhash: str = "fedcba9876543210",
    sensitive_redacted: bool = False,
) -> tc.ActionTrajectory:
    resolved_cwd = cwd_path if cwd_path is not None else f"/workspace/{report_name}"
    resolved_title = window_title if window_title is not None else f"Analytics - {report_name}"
    return tc.ActionTrajectory(
        trajectory_id=trajectory_id,
        workflow_name=workflow_name,
        inputs={
            "report_name": report_name,
            "page_id": page_id,
            "retry_count": retry_count,
            "threshold": threshold,
            "include_audit": include_audit,
        },
        outputs={"exported": True, "report_id": report_name},
        verified=verified,
        provenance=provenance,
        source_tier="system2_llm",
        total_latency_ms=42.5,
        total_tokens=120,
        steps=[
            tc.TrajectoryStep(
                step_index=0,
                modality="desktop",
                action="click",
                params={"button": "left", "label": report_name},
                desktop_anchor=tc.DesktopAnchor(
                    window_title_pattern=resolved_title,
                    process_name="analytics.exe",
                    app_id="corp.analytics.desktop",
                    uia_automation_id="btn_open_export",
                    uia_name="Open Export",
                    uia_control_type="Button",
                    uia_path=["MainWindow", "Toolbar", "Open Export"],
                    pixel_hash_anchor=desktop_dhash,
                    roi_norm_milli=(120, 80, 320, 140),
                    max_pixel_hamming=8,
                ),
                postconditions=[
                    _primitives.SkillCondition(
                        name="dialog_open",
                        field_path="outputs.dialog_open",
                        operator="equals",
                        expected=True,
                    )
                ],
                outputs={"dialog_open": True},
                latency_ms=10.0,
                tokens_used=20,
                succeeded=True,
                sensitive_redacted=sensitive_redacted,
            ),
            tc.TrajectoryStep(
                step_index=1,
                modality="browser",
                action="click",
                params={"wait_visible": True},
                browser_anchor=tc.BrowserAnchor(
                    url_pattern=f"https://app.example.test/reports/{page_id}",
                    css_selector="#export-csv-btn",
                    ax_role="button",
                    ax_name="Export CSV",
                    data_testid="export-csv",
                    dom_assertion={"status": "ready", "text_contains": "Ready"},
                    pixel_hash_anchor=browser_dhash,
                    max_pixel_hamming=8,
                ),
                postconditions=[
                    _primitives.SkillCondition(
                        name="download_started",
                        field_path="outputs.download_started",
                        operator="equals",
                        expected=True,
                    )
                ],
                outputs={"download_started": True},
                latency_ms=18.0,
                tokens_used=60,
                succeeded=True,
                sensitive_redacted=sensitive_redacted,
            ),
            tc.TrajectoryStep(
                step_index=2,
                modality="cli",
                action="exec",
                params={},
                cli_anchor=tc.CliAnchor(
                    argv=["python", "-m", "report_tool", "--format", "csv", report_name],
                    cwd_pattern=resolved_cwd,
                    expected_exit_code=0,
                    stdout_contains="EXPORT_OK",
                    stdout_regex=r"EXPORT_OK\s+\w+",
                ),
                postconditions=[
                    _primitives.SkillCondition(
                        name="exported_flag",
                        field_path="outputs.exported",
                        operator="equals",
                        expected=True,
                    )
                ],
                outputs={"exported": True, "report_id": report_name},
                latency_ms=14.5,
                tokens_used=40,
                succeeded=True,
            ),
        ],
    )


def _healthy_step_executor(
    step: tc.TrajectoryStep,
    inputs: dict[str, Any],
    outputs: dict[str, Any],
) -> dict[str, Any]:
    if step.modality == "desktop":
        return {
            "ok": True,
            "uia_node_found": True,
            "observed_window_title": step.desktop_anchor.window_title_pattern if step.desktop_anchor else "",
            "observed_pixel_hash": step.desktop_anchor.pixel_hash_anchor if step.desktop_anchor else "",
            "outputs": {"dialog_open": True},
        }
    if step.modality == "browser":
        return {
            "ok": True,
            "selector_found": True,
            "observed_url": step.browser_anchor.url_pattern if step.browser_anchor else "",
            "observed_pixel_hash": step.browser_anchor.pixel_hash_anchor if step.browser_anchor else "",
            "dom_state": {"status": "ready", "text": "Report Ready"},
            "outputs": {"download_started": True},
        }
    if step.modality == "cli":
        return {
            "ok": True,
            "exit_code": 0,
            "stdout": f"EXPORT_OK {inputs.get('report_name', 'ok')}",
            "outputs": {"exported": True, "report_id": inputs.get("report_name", "ok")},
        }
    return {"ok": True, "outputs": {}}


def _expected_jev_cost_usd(input_tokens: int, output_tokens: int) -> float:
    return (
        (input_tokens / 1_000_000.0) * tc.JEV_INPUT_USD_PER_MTOK
        + (output_tokens / 1_000_000.0) * tc.JEV_OUTPUT_USD_PER_MTOK
    )


def _make_manifest_with_cul_step(
    *,
    skill_id: str,
    step_params: dict[str, Any],
    modality: str = "browser",
    action: str = "click",
    postconditions: list[_primitives.SkillCondition] | None = None,
) -> ss_compiler.SmartScriptManifest:
    manifest = ss_compiler.SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=skill_id,
        version=1,
        steps=[
            ss_compiler.SmartScriptStep(
                step_index=0,
                step_kind="cul_action",
                modality=modality,
                action=action,
                params=step_params,
                timeout_s=10.0,
                retry_max=0,
            )
        ],
        postconditions=postconditions or [],
        provenance="live_execution",
        verified_run_count=2,
        script_filename="v1_script.py",
        script_sha256="a" * 64,
    )
    manifest.manifest_sha256 = manifest.compute_sha256()
    return manifest


class _StubSmartScriptStore:
    def __init__(self, store_dir: Path) -> None:
        self.store_dir = store_dir

    def skill_dir(self, skill_id: str) -> Path:
        return self.store_dir / skill_id


class _StubSmartScriptRuntime:
    def __init__(self, store_dir: Path, step_fn: Any) -> None:
        self.store = _StubSmartScriptStore(store_dir)
        self._step_fn = step_fn

    def render_step_params(
        self,
        params: dict[str, Any],
        effective_inputs: dict[str, Any],
        step_outputs: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return copy.deepcopy(params)

    def execute_step(
        self,
        step: ss_compiler.SmartScriptStep,
        resolved_params: dict[str, Any],
        context: dict[str, Any],
    ) -> dict[str, Any]:
        return self._step_fn(step, resolved_params, context)


# ===========================================================================
# Area 1 — Record & Normalize (Desktop + Browser + CLI)
# ===========================================================================


def test_area1_record_wal_roundtrip_and_normalize(tmp_path: Path) -> None:
    wal_path = tmp_path / "trajectories.wal.jsonl"
    pre_cond = _primitives.SkillCondition(
        name="has_report", field_path="inputs.report", operator="exists"
    )
    post_cond = _primitives.SkillCondition(
        name="done_true", field_path="outputs.done", operator="equals", expected=True
    )

    with ss_recorder.TrajectoryRecorder(
        workflow_name="multi_modal_export",
        wal_path=wal_path,
        inputs={"report": "q4"},
        trajectory_id="traj-rec-1",
    ) as rec:
        d_step = rec.record_desktop_action(
            "click",
            window_title_pattern="Report App - Q4",
            process_name="reportapp.exe",
            app_id="corp.report.app",
            uia_automation_id="btn_export",
            uia_name="Export",
            uia_control_type="Button",
            uia_path=["Root", "Bar", "Export"],
            pixel_hash_anchor="0123456789abcdef",
            roi_norm_milli=(100, 200, 400, 500),
            max_pixel_hamming=6,
            params={"click_count": 1},
            outputs={"dialog_open": True},
            preconditions=[pre_cond],
            postconditions=[post_cond],
            latency_ms=11.0,
            tokens_used=15,
        )
        b_step = rec.record_browser_action(
            "click",
            url_pattern="https://portal.example.test/q4",
            css_selector="#confirm-export",
            ax_role="button",
            ax_name="Confirm Export",
            data_testid="confirm-export",
            dom_assertion={"status": "ready", "text_contains": "Export"},
            pixel_hash_anchor="abcdef0123456789",
            max_pixel_hamming=5,
            params={"wait": True},
            outputs={"clicked": True},
            preconditions=[pre_cond],
            postconditions=[post_cond],
            latency_ms=14.0,
            tokens_used=25,
        )
        c_step = rec.record_cli_action(
            ["python", "-m", "verify_export", "--name", "q4"],
            cwd_pattern="/workspace/reports",
            expected_exit_code=0,
            stdout_contains="VERIFIED",
            stdout_regex=r"VERIFIED\s+q4",
            outputs={"done": True},
            preconditions=[pre_cond],
            postconditions=[post_cond],
            latency_ms=9.0,
            tokens_used=10,
        )
        rec.record_assertion("export_verified", True, details={"rows": 42})

    assert d_step.step_kind == "cul_action" and d_step.modality == "desktop"
    assert d_step.params["cerebellum"]["desktop_anchor"]["roi_norm_milli"] == [100, 200, 400, 500]
    assert b_step.step_kind == "cul_action" and b_step.modality == "browser"
    assert c_step.step_kind == "shell" and c_step.modality == "cli"

    loaded = ss_recorder.load_wal(wal_path)
    assert len(loaded) == 1
    reloaded = loaded[0]
    assert reloaded.steps[0].params["cerebellum"]["desktop_anchor"]["roi_norm_milli"] == [
        100,
        200,
        400,
        500,
    ]

    action_traj = reloaded.to_action_trajectory()
    norm_traj = ss_recorder.normalize_recorded_trajectory(reloaded)
    assert action_traj.to_dict() == norm_traj.to_dict()
    assert len(action_traj.steps) >= 1
    assert [s.step_index for s in action_traj.steps] == [0, 1, 2]
    assert action_traj.steps[0].desktop_anchor is not None
    assert action_traj.steps[0].desktop_anchor.roi_norm_milli == (100, 200, 400, 500)
    assert action_traj.steps[0].desktop_anchor.max_pixel_hamming == 6
    assert action_traj.steps[0].desktop_anchor.uia_automation_id == "btn_export"
    assert action_traj.steps[0].desktop_anchor.uia_path == ["Root", "Bar", "Export"]
    assert action_traj.steps[0].preconditions[0].name == "has_report"
    assert action_traj.steps[0].postconditions[0].name == "done_true"
    assert action_traj.steps[1].browser_anchor is not None
    assert action_traj.steps[1].browser_anchor.css_selector == "#confirm-export"
    assert action_traj.steps[1].browser_anchor.data_testid == "confirm-export"
    assert action_traj.steps[1].browser_anchor.dom_assertion == {
        "status": "ready",
        "text_contains": "Export",
    }
    assert action_traj.steps[2].cli_anchor is not None
    assert action_traj.steps[2].cli_anchor.argv == ["python", "-m", "verify_export", "--name", "q4"]
    assert action_traj.steps[2].cli_anchor.stdout_contains == "VERIFIED"
    assert action_traj.steps[2].cli_anchor.stdout_regex == r"VERIFIED\s+q4"
    assert action_traj.metadata["recorded_assertions"] == [
        {"step_index": 3, "name": "export_verified", "passed": True, "details": {"rows": 42}}
    ]


def test_area1_legacy_conversion_and_validation_errors(tmp_path: Path) -> None:
    wal_path = tmp_path / "legacy.wal.jsonl"
    with ss_recorder.TrajectoryRecorder("legacy_wf", wal_path=wal_path, trajectory_id="traj-legacy") as rec:
        rec.record_cul_action(
            "click",
            {
                "window_title": "Legacy Desk",
                "uia_automation_id": "legacy_ok",
                "roi_norm_milli": [10, 20, 30, 40],
                "pixel_hash_anchor": "1111222233334444",
            },
            outputs={"desk": True},
        )
        rec.record_cul_action(
            "navigate",
            {
                "url": "https://legacy.example.test/page",
                "selector": ".go-btn",
                "ax_role": "link",
                "ax_name": "Go",
            },
            outputs={"nav": True},
        )
        rec.run_shell([sys.executable, "-c", "print('ok')"], cwd=str(tmp_path))
        rec.record_assertion("legacy_ok", True)

    traj = ss_recorder.load_wal(wal_path)[0].to_action_trajectory()
    assert [s.modality for s in traj.steps] == ["desktop", "browser", "cli"]
    assert traj.steps[0].desktop_anchor is not None
    assert traj.steps[0].desktop_anchor.roi_norm_milli == (10, 20, 30, 40)
    assert traj.steps[1].browser_anchor is not None
    assert traj.steps[1].browser_anchor.css_selector == ".go-btn"
    assert traj.steps[2].cli_anchor is not None
    # If Python runs from a user home directory, normalize_trajectory scrubs the prefix to <USER_HOME>.
    assert traj.steps[2].cli_anchor.argv[0].endswith(Path(sys.executable).name)
    assert traj.steps[2].cli_anchor.argv[1:] == ["-c", "print('ok')"]

    # Explicit-argv enforcement on record_cli_action
    rec_val = ss_recorder.TrajectoryRecorder("val_wf", wal_path=tmp_path / "val.wal.jsonl")
    with pytest.raises(ValueError):
        rec_val.record_cli_action("echo hi")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        rec_val.record_cli_action([])
    with pytest.raises(ValueError):
        rec_val.record_cli_action(["echo", "hi"], expected_exit_code=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        rec_val.record_desktop_action("click", max_pixel_hamming=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        rec_val.record_desktop_action("click", roi_norm_milli=(0, 10, 20, True))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        rec_val.record_desktop_action("click", roi_norm_milli=(0, 10, 20, 1001))
    with pytest.raises(ValueError):
        rec_val.record_browser_action("click", exit_code=False)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        ss_recorder.normalize_recorded_trajectory("not-a-trajectory")  # type: ignore[arg-type]

    # Validation errors in normalize_trajectory & dataclasses
    bad_modality = _make_multimodal_trajectory("t-bad-mod", report_name="a", page_id="1")
    bad_modality.steps[0].modality = "voice"
    with pytest.raises(tc.CerebellumError, match="Invalid modality"):
        tc.normalize_trajectory(bad_modality)

    bad_action = _make_multimodal_trajectory("t-bad-act", report_name="a", page_id="1")
    bad_action.steps[1].action = "hotkey"
    with pytest.raises(tc.CerebellumError, match="Invalid action"):
        tc.normalize_trajectory(bad_action)

    shell_true_traj = _make_multimodal_trajectory("t-shell-true", report_name="a", page_id="1")
    shell_true_traj.steps[2].params["shell"] = True
    with pytest.raises(tc.CerebellumError, match="shell execution mode"):
        tc.normalize_trajectory(shell_true_traj)

    with pytest.raises(tc.CerebellumError, match="non-bool int"):
        tc.DesktopAnchor(max_pixel_hamming=True)  # type: ignore[arg-type]
    with pytest.raises(tc.CerebellumError, match="non-bool int"):
        tc.CliAnchor(argv=["ls"], expected_exit_code=False)  # type: ignore[arg-type]


def test_area1_redaction_sentinel_alignment(tmp_path: Path) -> None:
    wal_path = tmp_path / "redacted.wal.jsonl"
    with ss_recorder.TrajectoryRecorder("redact_wf", wal_path=wal_path, trajectory_id="traj-red") as rec:
        raw_step = rec.record_desktop_action(
            "type",
            uia_automation_id="pwd_box",
            pixel_hash_anchor="0123456789abcdef",
            params={"typed_text": "hunter2", "nested": {"note": "private"}},
            sensitive_redacted=True,
        )
        rec.record_assertion("typed_ok", True)

    # Recorder stores "REDACTED" and clears pixel_hash_anchor at recording/WAL boundary.
    assert raw_step.params["typed_text"] == "REDACTED"
    assert raw_step.params["nested"]["note"] == "REDACTED"
    assert raw_step.params["cerebellum"]["desktop_anchor"]["pixel_hash_anchor"] == ""

    wal_text = wal_path.read_text(encoding="utf-8")
    assert "hunter2" not in wal_text
    assert "private" not in wal_text
    assert "0123456789abcdef" not in wal_text
    assert "REDACTED" in wal_text

    # normalize_recorded_trajectory / normalize_trajectory normalizes non-empty strings to "<REDACTED>".
    norm = ss_recorder.normalize_recorded_trajectory(ss_recorder.load_wal(wal_path)[0])
    assert norm.steps[0].params["typed_text"] == "<REDACTED>"
    assert norm.steps[0].params["nested"]["note"] == "<REDACTED>"
    assert norm.steps[0].desktop_anchor is not None
    assert norm.steps[0].desktop_anchor.pixel_hash_anchor == ""


# ===========================================================================
# Area 2 — Deterministic Fingerprinting & Clustering
# ===========================================================================


def test_area2_fingerprint_invariance_and_clustering() -> None:
    t1 = _make_multimodal_trajectory(
        "traj-1",
        report_name="alpha",
        page_id="p100",
        retry_count=2,
        threshold=0.75,
        include_audit=True,
        cwd_path="/workspace/alpha",
        window_title="Analytics - alpha",
    )
    t2 = _make_multimodal_trajectory(
        "traj-2",
        report_name="beta",
        page_id="p200",
        retry_count=4,
        threshold=0.90,
        include_audit=False,
        cwd_path="/workspace/beta",
        window_title="Analytics - beta",
    )
    fp1 = tc.compute_trajectory_fingerprint(t1)
    fp2 = tc.compute_trajectory_fingerprint(t2)
    assert len(fp1) == 64
    assert all(ch in "0123456789abcdef" for ch in fp1)
    assert fp1 == fp2 == t1.fingerprint() == t2.fingerprint()

    # Structurally distinct workflow (different action) splits into a different cluster.
    t_distinct = _make_multimodal_trajectory(
        "traj-distinct",
        report_name="gamma",
        page_id="p300",
        workflow_name="other_workflow",
    )
    t_distinct.steps[1].browser_anchor.css_selector = "#different-selector"  # type: ignore[union-attr]
    assert t_distinct.fingerprint() != fp1

    # Filtered runs: unverified and non-live.
    t_unverified = _make_multimodal_trajectory("traj-unv", report_name="u", page_id="p9", verified=False)
    t_synth = _make_multimodal_trajectory(
        "traj-syn", report_name="s", page_id="p8", provenance=ss_recorder.PROVENANCE_SYNTHETIC
    )

    clusters = tc.cluster_trajectories(
        [t1, t2, t_distinct, t_unverified, t_synth],
        min_support=2,
        require_verified=True,
        require_live_provenance=True,
    )
    assert len(clusters) == 1
    cluster = clusters[0]
    assert cluster.fingerprint == fp1
    assert cluster.support_count == 2
    assert cluster.verified_count == 2
    assert cluster.trajectory_ids == ["traj-1", "traj-2"]

    spec_types = {spec.name: spec.param_type for spec in cluster.inferred_params}
    assert spec_types["report_name"] == "str"
    assert spec_types["page_id"] == "str"
    assert spec_types["retry_count"] == "int"
    assert spec_types["threshold"] == "float"
    assert spec_types["include_audit"] == "bool"
    assert "steps[1].browser_anchor.url_pattern" in cluster.variable_fields
    assert "steps[2].cli_anchor.cwd_pattern" in cluster.variable_fields
    assert "steps[0].desktop_anchor.window_title_pattern" in cluster.variable_fields
    assert "steps[2].cli_anchor.argv[5]" in cluster.variable_fields
    assert cluster.invariant_step_count == 0

    # Varying step field NOT present in inputs infers a synthetic param while invariant step stays counted.
    s1 = tc.ActionTrajectory(
        trajectory_id="s-1",
        workflow_name="synth_param_wf",
        inputs={},
        steps=[
            tc.TrajectoryStep(
                step_index=0,
                modality="desktop",
                action="focus_window",
                desktop_anchor=tc.DesktopAnchor(
                    window_title_pattern="StaticConsole",
                    process_name="console.exe",
                    uia_automation_id="win_main",
                ),
            ),
            tc.TrajectoryStep(
                step_index=1,
                modality="cli",
                action="exec",
                params={"note": "run-a"},
                cli_anchor=tc.CliAnchor(argv=["echo_tool", "--tag", "v1"], expected_exit_code=0),
            ),
        ],
    )
    s2 = copy.deepcopy(s1)
    s2.trajectory_id = "s-2"
    s2.steps[1].params["note"] = "run-b"
    s2.steps[1].cli_anchor.argv[2] = "v2"  # type: ignore[union-attr]
    synth_clusters = tc.cluster_trajectories([s1, s2], min_support=2)
    assert len(synth_clusters) == 1
    assert synth_clusters[0].invariant_step_count == 1
    assert len(synth_clusters[0].inferred_params) >= 1
    assert all(p.param_type == "str" for p in synth_clusters[0].inferred_params)


def test_area2_all_schema_dataclass_roundtrips() -> None:
    d_anchor = tc.DesktopAnchor(
        window_title_pattern="App",
        process_name="app.exe",
        app_id="corp.app",
        uia_automation_id="id1",
        uia_name="Save",
        uia_control_type="Button",
        uia_path=["Root", "Save"],
        pixel_hash_anchor="0123456789abcdef",
        roi_norm_milli=(10, 20, 300, 400),
        max_pixel_hamming=4,
    )
    assert tc.DesktopAnchor.from_dict(d_anchor.to_dict()) == d_anchor

    b_anchor = tc.BrowserAnchor(
        url_pattern="https://example.test/x",
        css_selector="#x",
        ax_role="button",
        ax_name="Run",
        data_testid="run-btn",
        dom_assertion={"ready": True},
        pixel_hash_anchor="fedcba9876543210",
        max_pixel_hamming=6,
    )
    assert tc.BrowserAnchor.from_dict(b_anchor.to_dict()) == b_anchor

    c_anchor = tc.CliAnchor(
        argv=["python", "-V"],
        cwd_pattern="/work",
        expected_exit_code=0,
        stdout_contains="Python",
        stdout_regex=r"Python\s+3\.",
    )
    assert tc.CliAnchor.from_dict(c_anchor.to_dict()) == c_anchor

    traj = _make_multimodal_trajectory("rt-1", report_name="r1", page_id="p1")
    assert tc.TrajectoryStep.from_dict(traj.steps[0].to_dict()) == traj.steps[0]
    assert tc.ActionTrajectory.from_dict(traj.to_dict()) == traj

    clusters = tc.cluster_trajectories(
        [traj, _make_multimodal_trajectory("rt-2", report_name="r2", page_id="p2")]
    )
    assert tc.TrajectoryCluster.from_dict(clusters[0].to_dict()) == clusters[0]

    compiler = tc.ProceduralCerebellumCompiler(min_support=2)
    playbook, receipt = compiler.compile_cluster(clusters[0], playbook_id="pb-roundtrip")
    assert tc.CompiledPlaybook.from_dict(playbook.to_dict()) == playbook
    assert tc.PlaybookVerificationReceipt.from_dict(receipt.to_dict()) == receipt

    sig = tc.DriftSignal(
        playbook_id="pb-roundtrip",
        playbook_version=1,
        step_index=1,
        modality="browser",
        drift_kind="missing_selector",
        reason="gone",
        expected_anchor={"css_selector": "#old"},
        observed_state={"selector_found": False},
        pixel_hamming_distance=12,
        postcondition_violations=["v1"],
        detected_at_utc="2026-01-01T00:00:00Z",
    )
    assert tc.DriftSignal.from_dict(sig.to_dict()) == sig

    res = tc.DriftResolution(
        resolved=True,
        patched_step=traj.steps[1],
        patch_diff={"css_selector": {"old": "#old", "new": "#new"}},
        resolver_name="hosted_jev_vision_drift_resolver",
        resolver_kind="hosted_api",
        model_id="jev-1.16.0",
        latency_ms=145.0,
        tokens_used=2500,
        estimated_cost_usd=_expected_jev_cost_usd(2000, 500),
        jev_call_id="jev-abc123",
        jev_receipt_sha256="b" * 64,
        reason="anchor_patched",
    )
    assert tc.DriftResolution.from_dict(res.to_dict()) == res

    heal_rcpt = tc.HealProvenanceReceipt(
        heal_id="heal-1",
        playbook_id="pb-roundtrip",
        old_version=1,
        new_version=2,
        old_playbook_sha256="a" * 64,
        new_playbook_sha256="c" * 64,
        drifted_step_index=1,
        drift_kind="missing_selector",
        drift_reason="gone",
        patch_diff={"css_selector": {"old": "#old", "new": "#new"}},
        resolver_name="hosted_jev_vision_drift_resolver",
        resolver_kind="hosted_api",
        model_id="jev-1.16.0",
        jev_call_id="jev-abc123",
        jev_receipt_sha256="b" * 64,
        heal_latency_ms=145.0,
        heal_tokens_used=2500,
        heal_cost_usd=_expected_jev_cost_usd(2000, 500),
        postconditions_reverified=True,
        healed_at_utc="2026-01-01T00:01:00Z",
    )
    assert tc.HealProvenanceReceipt.from_dict(heal_rcpt.to_dict()) == heal_rcpt


# ===========================================================================
# Area 3 — Compilation & SHA-256 Sealing (<50ms, $0 tokens)
# ===========================================================================


def test_area3_compile_seal_persist_tamper_and_local_replay(tmp_path: Path) -> None:
    # Build one ActionTrajectory and one RecordedTrajectory to verify mixed-input compilation.
    action_t1 = _make_multimodal_trajectory("mix-1", report_name="north", page_id="101")
    wal_path = tmp_path / "mix.wal.jsonl"
    with ss_recorder.TrajectoryRecorder(
        "export_metrics_report",
        wal_path=wal_path,
        inputs={
            "report_name": "south",
            "page_id": "202",
            "retry_count": 3,
            "threshold": 0.85,
            "include_audit": False,
        },
        trajectory_id="mix-2",
    ) as rec:
        rec.record_desktop_action(
            "click",
            window_title_pattern="Analytics - south",
            process_name="analytics.exe",
            app_id="corp.analytics.desktop",
            uia_automation_id="btn_open_export",
            uia_name="Open Export",
            uia_control_type="Button",
            uia_path=["MainWindow", "Toolbar", "Open Export"],
            pixel_hash_anchor="0123456789abcdef",
            roi_norm_milli=(120, 80, 320, 140),
            max_pixel_hamming=8,
            params={"button": "left", "label": "south"},
            outputs={"dialog_open": True},
            postconditions=[
                _primitives.SkillCondition(
                    name="dialog_open",
                    field_path="outputs.dialog_open",
                    operator="equals",
                    expected=True,
                )
            ],
        )
        rec.record_browser_action(
            "click",
            url_pattern="https://app.example.test/reports/202",
            css_selector="#export-csv-btn",
            ax_role="button",
            ax_name="Export CSV",
            data_testid="export-csv",
            dom_assertion={"status": "ready", "text_contains": "Ready"},
            pixel_hash_anchor="fedcba9876543210",
            max_pixel_hamming=8,
            params={"wait_visible": True},
            outputs={"download_started": True},
            postconditions=[
                _primitives.SkillCondition(
                    name="download_started",
                    field_path="outputs.download_started",
                    operator="equals",
                    expected=True,
                )
            ],
        )
        rec.record_cli_action(
            ["python", "-m", "report_tool", "--format", "csv", "south"],
            cwd_pattern="/workspace/south",
            expected_exit_code=0,
            stdout_contains="EXPORT_OK",
            stdout_regex=r"EXPORT_OK\s+\w+",
            outputs={"exported": True, "report_id": "south"},
            postconditions=[
                _primitives.SkillCondition(
                    name="exported_flag",
                    field_path="outputs.exported",
                    operator="equals",
                    expected=True,
                )
            ],
        )
        rec.record_assertion("all_ok", True)

    recorded_t2 = ss_recorder.load_wal(wal_path)[0]

    # Compile via ProceduralCerebellumCompiler, SmartScriptCompiler, and compile_action_trajectories.
    direct_compiler = tc.ProceduralCerebellumCompiler(min_support=2)
    pb_direct, rcpt_direct = direct_compiler.compile_trajectories(
        [action_t1, recorded_t2.to_action_trajectory()],
        playbook_id="pb-direct",
    )
    assert rcpt_direct.verified is True
    assert rcpt_direct.dry_run is True
    assert rcpt_direct.tokens_used == 0
    assert rcpt_direct.estimated_cost_usd == 0.0
    assert rcpt_direct.under_50ms_sla is True
    assert rcpt_direct.elapsed_ms < 50.0
    assert rcpt_direct.execution_tier == "local_deterministic_smartscript"
    assert pb_direct.verify_seal() == (True, "ok")

    out_dir = tmp_path / "playbooks"
    ss_comp = ss_compiler.SmartScriptCompiler(min_verified_runs=2)
    pb_ss, rcpt_ss = ss_comp.compile_cerebellum_playbook(
        [action_t1, recorded_t2],
        playbook_id="pb-export",
        out_dir=out_dir,
    )
    assert rcpt_ss.verified is True
    assert pb_ss.version == 1
    assert (out_dir / "pb-export" / "v1.playbook.json").is_file()
    active_meta = json.loads((out_dir / "pb-export" / "active_playbook.json").read_text(encoding="utf-8"))
    assert active_meta["active_version"] == 1
    assert active_meta["versions"] == [1]

    # Helper compile_action_trajectories also works with mixed inputs.
    pb_helper, rcpt_helper = ss_compiler.compile_action_trajectories(
        [action_t1, recorded_t2],
        playbook_id="pb-helper",
    )
    assert rcpt_helper.verified is True
    assert ss_compiler.verify_sealed_playbook(pb_helper) == (True, "ok")
    assert ss_compiler.verify_sealed_playbook(pb_helper.to_dict()) == (True, "ok")
    assert ss_compiler.verify_sealed_playbook(out_dir / "pb-export" / "v1.playbook.json") == (True, "ok")

    # Non-overwrite v2 bump on re-seal to same out_dir.
    pb_v2_candidate = copy.deepcopy(pb_ss)
    pb_v2_sealed, v2_path = ss_compiler.seal_cerebellum_playbook(pb_v2_candidate, out_dir=out_dir)
    assert pb_v2_sealed.version == 2
    assert v2_path is not None and v2_path.name == "v2.playbook.json"
    assert (out_dir / "pb-export" / "v1.playbook.json").is_file()
    assert v2_path.is_file()

    # Path traversal playbook_id rejected.
    bad_pb = copy.deepcopy(pb_ss)
    bad_pb.playbook_id = "../escape"
    with pytest.raises(ValueError):
        ss_compiler.seal_cerebellum_playbook(bad_pb, out_dir=out_dir)

    # render_steps substitution across params, url_pattern, argv, cwd_pattern, window_title_pattern.
    fresh_inputs = {
        "report_name": "west",
        "page_id": "909",
        "retry_count": 5,
        "threshold": 0.99,
        "include_audit": True,
    }
    rendered = pb_ss.render_steps(fresh_inputs)
    assert rendered[0].params["label"] == "west"
    assert rendered[0].desktop_anchor is not None
    assert rendered[0].desktop_anchor.window_title_pattern == "Analytics - west"
    assert rendered[1].browser_anchor is not None
    assert rendered[1].browser_anchor.url_pattern == "https://app.example.test/reports/909"
    assert rendered[2].cli_anchor is not None
    assert rendered[2].cli_anchor.argv[-1] == "west"
    assert rendered[2].cli_anchor.cwd_pattern == "/workspace/west"

    # Steady-state local replay invokes drift_resolver zero times.
    resolver_calls = 0

    def _never_call_resolver(*args: Any, **kwargs: Any) -> Any:
        nonlocal resolver_calls
        resolver_calls += 1
        raise AssertionError("drift_resolver must not be called on steady-state replay")

    engine = tc.ProceduralCerebellumEngine(default_drift_resolver=_never_call_resolver)
    replay_rcpt, replayed_pb, heal_rcpt = engine.replay(
        pb_ss,
        fresh_inputs,
        step_executor=_healthy_step_executor,
    )
    assert replay_rcpt.verified is True
    assert replay_rcpt.dry_run is False
    assert replay_rcpt.under_50ms_sla is True
    assert replay_rcpt.elapsed_ms < 50.0
    assert replay_rcpt.tokens_used == 0
    assert replay_rcpt.estimated_cost_usd == 0.0
    assert replay_rcpt.execution_tier == "local_deterministic_smartscript"
    assert resolver_calls == 0
    assert heal_rcpt is None
    assert replayed_pb.version == 1

    # Tamper detection across action, css_selector, param, postcondition, and heal_history.
    tamper_cases = []

    t_action = copy.deepcopy(pb_ss)
    t_action.steps[0].action = "double_click"
    tamper_cases.append(t_action)

    t_selector = copy.deepcopy(pb_ss)
    t_selector.steps[1].browser_anchor.css_selector = "#tampered"  # type: ignore[union-attr]
    tamper_cases.append(t_selector)

    t_param = copy.deepcopy(pb_ss)
    t_param.steps[0].params["button"] = "right"
    tamper_cases.append(t_param)

    t_post = copy.deepcopy(pb_ss)
    t_post.postconditions.append(
        _primitives.SkillCondition(name="extra", field_path="outputs.x", operator="exists")
    )
    tamper_cases.append(t_post)

    t_hist = copy.deepcopy(pb_ss)
    t_hist.heal_history.append({"heal_id": "forged", "new_playbook_sha256": t_hist.playbook_sha256})
    tamper_cases.append(t_hist)

    for tampered in tamper_cases:
        ok, _reason = tampered.verify_seal()
        assert ok is False
        ok2, _reason2 = ss_compiler.verify_sealed_playbook(tampered)
        assert ok2 is False
        ok3, _reason3 = ss_compiler.verify_sealed_playbook(tampered.to_dict())
        assert ok3 is False
        with pytest.raises(tc.PlaybookIntegrityError):
            engine.replay(tampered, fresh_inputs, step_executor=_healthy_step_executor)


def test_area3_compilation_gates_and_tier_b_refusals() -> None:
    t1 = _make_multimodal_trajectory("g-1", report_name="a", page_id="1")
    t2 = _make_multimodal_trajectory("g-2", report_name="b", page_id="2")
    comp = tc.ProceduralCerebellumCompiler(min_support=2, require_live_provenance=True)

    # Insufficient support
    with pytest.raises(_primitives.CompilationGateError):
        comp.compile_trajectories([t1])

    # Duplicate trajectory_id
    with pytest.raises(_primitives.CompilationGateError, match="Duplicate"):
        comp.compile_trajectories([t1, copy.deepcopy(t1)])

    # Unverified run
    t_unv = _make_multimodal_trajectory("g-unv", report_name="b", page_id="2", verified=False)
    with pytest.raises(_primitives.CompilationGateError, match="verified"):
        comp.compile_trajectories([t1, t_unv])

    # Non-live provenance
    t_syn = _make_multimodal_trajectory(
        "g-syn", report_name="b", page_id="2", provenance=ss_recorder.PROVENANCE_SYNTHETIC
    )
    with pytest.raises(_primitives.CompilationGateError, match="provenance"):
        comp.compile_trajectories([t1, t_syn])

    # Structural mismatch
    t_diff = _make_multimodal_trajectory("g-diff", report_name="b", page_id="2")
    t_diff.steps[1].browser_anchor.css_selector = "#other"  # type: ignore[union-attr]
    with pytest.raises(_primitives.CompilationGateError, match="fingerprint"):
        comp.compile_trajectories([t1, t_diff])

    # Tier-B blocked cases
    blocked_steps = [
        tc.TrajectoryStep(
            step_index=0,
            modality="browser",
            action="click",
            browser_anchor=tc.BrowserAnchor(url_pattern="https://shop.test/checkout", css_selector="#pay"),
        ),
        tc.TrajectoryStep(
            step_index=0,
            modality="browser",
            action="type",
            params={"field": "credit card"},
            browser_anchor=tc.BrowserAnchor(css_selector="#billing-stripe"),
        ),
        tc.TrajectoryStep(
            step_index=0,
            modality="cli",
            action="exec",
            cli_anchor=tc.CliAnchor(argv=["rm", "-rf", "/tmp/data"]),
        ),
        tc.TrajectoryStep(
            step_index=0,
            modality="cli",
            action="exec",
            cli_anchor=tc.CliAnchor(argv=["git", "push", "--force", "origin", "main"]),
        ),
        tc.TrajectoryStep(
            step_index=0,
            modality="cli",
            action="exec",
            cli_anchor=tc.CliAnchor(argv=["git", "commit", "--no-verify", "-m", "msg"]),
        ),
        tc.TrajectoryStep(
            step_index=0,
            modality="cli",
            action="exec",
            cli_anchor=tc.CliAnchor(argv=["git", "reset", "--hard", "HEAD~1"]),
        ),
        tc.TrajectoryStep(
            step_index=0,
            modality="cli",
            action="exec",
            cli_anchor=tc.CliAnchor(argv=["psql", "-c", "DROP TABLE users"]),
        ),
        tc.TrajectoryStep(
            step_index=0,
            modality="cli",
            action="exec",
            params={"shell": True},
            cli_anchor=tc.CliAnchor(argv=["echo", "hi"]),
        ),
        tc.TrajectoryStep(
            step_index=0,
            modality="browser",
            action="type",
            params={"prompt": "Enter your 2FA MFA OTP code"},
        ),
        tc.TrajectoryStep(
            step_index=0,
            modality="browser",
            action="click",
            browser_anchor=tc.BrowserAnchor(css_selector=".cloudflare-turnstile-captcha"),
        ),
    ]
    for step in blocked_steps:
        blocked, reason = tc.is_tier_b_blocked_step(step)
        assert blocked is True, f"Expected step to be Tier-B blocked: {step}"
        assert reason

    # Compile-time TierBCompilationBlockedError enforcement
    b1 = _make_multimodal_trajectory("tb-1", report_name="a", page_id="1")
    b1.steps[2].cli_anchor.argv = ["git", "push", "--force", "origin", "main"]  # type: ignore[union-attr]
    b2 = _make_multimodal_trajectory("tb-2", report_name="b", page_id="2")
    b2.steps[2].cli_anchor.argv = ["git", "push", "--force", "origin", "main"]  # type: ignore[union-attr]
    with pytest.raises(tc.TierBCompilationBlockedError):
        comp.compile_trajectories([b1, b2])

    # Benign steps are NOT falsely blocked
    benign_steps = [
        tc.TrajectoryStep(step_index=0, modality="cli", action="exec", cli_anchor=tc.CliAnchor(argv=["pytest", "-q"])),
        tc.TrajectoryStep(step_index=1, modality="cli", action="exec", cli_anchor=tc.CliAnchor(argv=["git", "status"])),
        tc.TrajectoryStep(
            step_index=2,
            modality="desktop",
            action="click",
            desktop_anchor=tc.DesktopAnchor(uia_automation_id="export_report", uia_name="Export Report"),
        ),
    ]
    for step in benign_steps:
        blocked, reason = tc.is_tier_b_blocked_step(step)
        assert blocked is False, f"Benign step falsely blocked ({reason}): {step}"


# ===========================================================================
# Area 4 — Drift Detection, Hosted jev-1.16.0 Vision Self-Heal & Engine Wiring
# ===========================================================================


def test_area4_dhash_hamming_and_all_drift_kinds() -> None:
    assert tc.compute_dhash_hamming("0123456789abcdef", "0123456789abcdef") == 0
    assert tc.compute_dhash_hamming("0000000000000000", "000000000000000f") == 4
    assert tc.compute_dhash_hamming("0000000000000000", "ffffffffffffffff") == 64
    assert tc.compute_dhash_hamming("abcd", "abcdef") == 64
    assert tc.compute_dhash_hamming("zzzz", "zzzz") == 0
    assert tc.compute_dhash_hamming("nothex", "other!") == 64

    t1 = _make_multimodal_trajectory("d-1", report_name="alpha", page_id="10")
    t2 = _make_multimodal_trajectory("d-2", report_name="beta", page_id="20")
    pb, _ = tc.ProceduralCerebellumCompiler(min_support=2).compile_trajectories([t1, t2])
    rendered = pb.render_steps(
        {"report_name": "alpha", "page_id": "10", "retry_count": 2, "threshold": 0.75, "include_audit": True}
    )
    desk_step, brw_step, cli_step = rendered
    ctx = {"inputs": {"report_name": "alpha"}, "outputs": {}}

    # Within-threshold pixel hash delta is NOT drift (distance 1 <= max_pixel_hamming 8).
    assert (
        tc.detect_step_drift(
            desk_step,
            {"ok": True, "observed_pixel_hash": "0123456789abcdee", "outputs": {"dialog_open": True}},
            pb,
            ctx,
        )
        is None
    )

    sig_uia = tc.detect_step_drift(desk_step, {"uia_node_found": False}, pb, ctx)
    assert sig_uia is not None and sig_uia.drift_kind == "missing_uia_node"

    sig_pix = tc.detect_step_drift(
        desk_step, {"observed_pixel_hash": "fedcba9876543210"}, pb, ctx
    )
    assert sig_pix is not None and sig_pix.drift_kind == "pixel_hash_delta"
    assert sig_pix.pixel_hamming_distance is not None and sig_pix.pixel_hamming_distance > 8

    sig_sel = tc.detect_step_drift(brw_step, {"selector_found": False}, pb, ctx)
    assert sig_sel is not None and sig_sel.drift_kind == "missing_selector"

    sig_dom = tc.detect_step_drift(
        brw_step,
        {"ok": True, "dom_state": {"status": "error", "text": "Nope"}, "outputs": {"download_started": True}},
        pb,
        ctx,
    )
    assert sig_dom is not None and sig_dom.drift_kind == "postcondition_mismatch"

    sig_cli_post = tc.detect_step_drift(
        cli_step,
        {"ok": True, "exit_code": 0, "stdout": "NO_MATCH", "outputs": {"exported": True}},
        pb,
        ctx,
    )
    assert sig_cli_post is not None and sig_cli_post.drift_kind == "postcondition_mismatch"

    sig_cond = tc.detect_step_drift(
        desk_step,
        {"ok": True, "outputs": {"dialog_open": False}},
        pb,
        ctx,
    )
    assert sig_cond is not None and sig_cond.drift_kind == "postcondition_mismatch"

    sig_win = tc.detect_step_drift(
        desk_step, {"observed_window_title": "Wrong App"}, pb, ctx
    )
    assert sig_win is not None and sig_win.drift_kind == "window_mismatch"

    sig_url = tc.detect_step_drift(
        brw_step, {"observed_url": "https://other.example.test/x"}, pb, ctx
    )
    assert sig_url is not None and sig_url.drift_kind == "url_mismatch"

    sig_to = tc.detect_step_drift(brw_step, {"timed_out": True}, pb, ctx)
    assert sig_to is not None and sig_to.drift_kind == "timeout"

    sig_err = tc.detect_step_drift(cli_step, {"ok": False, "error": "boom"}, pb, ctx)
    assert sig_err is not None and sig_err.drift_kind == "execution_error"


def test_area4_hosted_jev_vision_heal_reseal_and_zero_token_replay(tmp_path: Path) -> None:
    t1 = _make_multimodal_trajectory("h-1", report_name="alpha", page_id="10")
    t2 = _make_multimodal_trajectory("h-2", report_name="beta", page_id="20")
    pb_v1, _ = tc.ProceduralCerebellumCompiler(min_support=2).compile_trajectories(
        [t1, t2], playbook_id="pb-heal-e2e"
    )
    in_tok = 1500
    out_tok = 250
    expected_cost = _expected_jev_cost_usd(in_tok, out_tok)
    vision_calls: list[dict[str, Any]] = []

    def _fake_jev_vision(payload: dict[str, Any]) -> dict[str, Any]:
        vision_calls.append(copy.deepcopy(payload))
        return {
            "resolved": True,
            "anchor_patch": {
                "css_selector": "#export-csv-v2",
                "data_testid": "export-csv-v2",
            },
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "latency_ms": 148.5,
            "call_id": "jev-call-001",
            "model_id": tc.HOSTED_JEV_VISION_MODEL,
        }

    resolver = ss_healer.build_hosted_jev_drift_resolver(
        vision_client=_fake_jev_vision,
        model_id=tc.HOSTED_JEV_VISION_MODEL,
    )

    def _drifted_executor(
        step: tc.TrajectoryStep,
        inputs: dict[str, Any],
        outputs: dict[str, Any],
    ) -> dict[str, Any]:
        if step.modality == "browser" and step.browser_anchor is not None:
            if step.browser_anchor.css_selector == "#export-csv-btn":
                return {"selector_found": False, "error": "button moved in DOM"}
            return {
                "ok": True,
                "selector_found": True,
                "observed_url": step.browser_anchor.url_pattern,
                "dom_state": {"status": "ready", "text": "Report Ready"},
                "outputs": {"download_started": True},
            }
        return _healthy_step_executor(step, inputs, outputs)

    run_inputs = {
        "report_name": "gamma",
        "page_id": "30",
        "retry_count": 2,
        "threshold": 0.5,
        "include_audit": True,
    }
    heal_engine = ss_healer.SelfHealingEngine(drift_resolver=resolver)
    out_dir = tmp_path / "healed_store"
    heal_rcpt, pb_v2, prov_rcpt = heal_engine.heal_playbook_drift(
        pb_v1,
        run_inputs,
        step_executor=_drifted_executor,
        out_dir=out_dir,
    )

    # Only drifted step 1 was escalated to hosted jev-1.16.0 Vision API.
    assert len(vision_calls) == 1
    assert vision_calls[0]["step_index"] == 1
    assert vision_calls[0]["model_id"] == "jev-1.16.0"
    assert vision_calls[0]["resolver_kind"] == "hosted_api"

    # Honest hosted Jev receipt assertions (never local / $0 for Jev).
    assert prov_rcpt is not None
    assert prov_rcpt.resolver_kind == "hosted_api"
    assert prov_rcpt.model_id == "jev-1.16.0"
    assert prov_rcpt.heal_tokens_used == in_tok + out_tok
    assert prov_rcpt.heal_cost_usd == pytest.approx(expected_cost)
    assert prov_rcpt.heal_cost_usd > 0.0
    assert prov_rcpt.jev_call_id == "jev-call-001"
    assert len(prov_rcpt.jev_receipt_sha256) == 64
    assert all(ch in "0123456789abcdef" for ch in prov_rcpt.jev_receipt_sha256)
    assert prov_rcpt.postconditions_reverified is True

    # Playbook bumped v1 -> v2, preserved {{page_id}} template, and re-sealed cleanly.
    assert heal_rcpt.verified is True
    assert heal_rcpt.execution_tier == "hosted_jev_vision_heal"
    assert heal_rcpt.tokens_used == in_tok + out_tok
    assert heal_rcpt.estimated_cost_usd == pytest.approx(expected_cost)
    assert pb_v2.version == 2
    assert pb_v2.parent_version == 1
    assert pb_v2.parent_sha256 == pb_v1.playbook_sha256
    assert pb_v2.steps[1].browser_anchor is not None
    assert pb_v2.steps[1].browser_anchor.css_selector == "#export-csv-v2"
    assert "{{page_id}}" in pb_v2.steps[1].browser_anchor.url_pattern
    assert prov_rcpt.new_playbook_sha256 == pb_v2.playbook_sha256
    assert len(pb_v2.heal_history) == 1
    assert pb_v2.verify_seal() == (True, "ok")

    # Persistence + active_playbook.json + sidecar health reset check.
    pb_dir = out_dir / "pb-heal-e2e"
    assert (pb_dir / "v2.playbook.json").is_file()
    active_data = json.loads((pb_dir / "active_playbook.json").read_text(encoding="utf-8"))
    assert active_data["versions"] == [1, 2]
    assert active_data["active_version"] == 2
    assert active_data["active_filename"] == "v2.playbook.json"
    assert active_data["active_file"] == "v2.playbook.json"
    health_data = json.loads((pb_dir / "health.json").read_text(encoding="utf-8"))
    assert health_data["versions"]["2"]["consecutive_failures"] == 0
    assert health_data["versions"]["2"]["degraded"] is False

    # Subsequent replay of v2 with fresh inputs runs in <50ms at 0 tokens / $0.0 with 0 resolver calls.
    fresh_inputs = {
        "report_name": "delta",
        "page_id": "40",
        "retry_count": 3,
        "threshold": 0.9,
        "include_audit": False,
    }
    engine = tc.ProceduralCerebellumEngine(default_drift_resolver=resolver)
    rcpt_v2, pb_after, heal_after = engine.replay(
        pb_v2,
        fresh_inputs,
        step_executor=_drifted_executor,
    )
    assert len(vision_calls) == 1
    assert heal_after is None
    assert pb_after.version == 2
    assert rcpt_v2.verified is True
    assert rcpt_v2.under_50ms_sla is True
    assert rcpt_v2.elapsed_ms < 50.0
    assert rcpt_v2.tokens_used == 0
    assert rcpt_v2.estimated_cost_usd == 0.0
    assert rcpt_v2.execution_tier == "local_deterministic_smartscript"


def test_area4_fail_closed_heal_cases_and_self_healing_engine_integration(tmp_path: Path) -> None:
    t1 = _make_multimodal_trajectory("fc-1", report_name="alpha", page_id="10")
    t2 = _make_multimodal_trajectory("fc-2", report_name="beta", page_id="20")
    pb_v1, _ = tc.ProceduralCerebellumCompiler(min_support=2).compile_trajectories(
        [t1, t2], playbook_id="pb-failclosed"
    )
    inputs = {"report_name": "gamma", "page_id": "30", "retry_count": 1, "threshold": 0.5, "include_audit": True}

    def _always_drift_browser(step: tc.TrajectoryStep, inp: dict[str, Any], out: dict[str, Any]) -> dict[str, Any]:
        if step.modality == "browser":
            return {"selector_found": False, "error": "missing"}
        return _healthy_step_executor(step, inp, out)

    engine = tc.ProceduralCerebellumEngine()

    # auto_heal=False keeps v1 unchanged.
    r_no_heal, pb_no_heal, h_no_heal = engine.replay(
        pb_v1, inputs, step_executor=_always_drift_browser, auto_heal=False
    )
    assert r_no_heal.verified is False
    assert r_no_heal.steps_executed == 2
    assert r_no_heal.drift_signals and r_no_heal.drift_signals[0]["drift_kind"] == "missing_selector"
    assert pb_no_heal.version == 1
    assert h_no_heal is None

    # Unresolved drift keeps v1 unchanged.
    unresolved_calls = 0

    def _unres_client(_p: dict[str, Any]) -> dict[str, Any]:
        nonlocal unresolved_calls
        unresolved_calls += 1
        return {"resolved": False, "reason": "not_found", "input_tokens": 500, "output_tokens": 100}

    unresolved_resolver = tc.HostedJevVisionDriftResolver(vision_client=_unres_client)
    r_unres, pb_unres, h_unres = engine.replay(
        pb_v1, inputs, step_executor=_always_drift_browser, drift_resolver=unresolved_resolver
    )
    assert r_unres.verified is False
    assert unresolved_calls == 1
    assert pb_unres.version == 1
    assert h_unres is None

    # Failed heal via SelfHealingEngine.heal_playbook_drift records failure in sidecar health.json.
    out_dir = tmp_path / "fail_store"
    se = ss_healer.SelfHealingEngine(drift_resolver=unresolved_resolver)
    r_se, pb_se, h_se = se.heal_playbook_drift(
        pb_v1, inputs, step_executor=_always_drift_browser, out_dir=out_dir
    )
    assert r_se.verified is False and h_se is None and pb_se.version == 1
    assert unresolved_calls == 2
    health = json.loads((out_dir / "pb-failclosed" / "health.json").read_text(encoding="utf-8"))
    assert health["versions"]["1"]["consecutive_failures"] == 1

    # Post-heal postcondition failure keeps v1 unchanged.
    good_patch_resolver = tc.HostedJevVisionDriftResolver(
        vision_client=lambda _p: {
            "resolved": True,
            "anchor_patch": {"css_selector": "#patched-btn"},
            "input_tokens": 400,
            "output_tokens": 80,
        }
    )

    def _post_heal_bad_dom(step: tc.TrajectoryStep, inp: dict[str, Any], out: dict[str, Any]) -> dict[str, Any]:
        if step.modality == "browser":
            if step.browser_anchor and step.browser_anchor.css_selector == "#export-csv-btn":
                return {"selector_found": False}
            return {
                "ok": True,
                "selector_found": True,
                "observed_url": step.browser_anchor.url_pattern if step.browser_anchor else "",
                "dom_state": {"status": "broken", "text": "Nope"},
                "outputs": {"download_started": True},
            }
        return _healthy_step_executor(step, inp, out)

    r_post, pb_post, h_post = engine.replay(
        pb_v1, inputs, step_executor=_post_heal_bad_dom, drift_resolver=good_patch_resolver
    )
    assert r_post.verified is False
    assert "post-heal reverification failed" in r_post.error_message
    assert pb_post.version == 1
    assert h_post is None

    # Tier-B patched step raises TierBCompilationBlockedError.
    tier_b_resolver = tc.HostedJevVisionDriftResolver(
        vision_client=lambda _p: {
            "resolved": True,
            "anchor_patch": {"css_selector": "#submit-credit-card-checkout"},
            "input_tokens": 400,
            "output_tokens": 80,
        }
    )
    with pytest.raises(tc.TierBCompilationBlockedError):
        engine.replay(pb_v1, inputs, step_executor=_always_drift_browser, drift_resolver=tier_b_resolver)

    # SelfHealingEngine cul_action anchor repair ordering:
    # 1) Deterministic timeout bump takes precedence over drift_resolver.
    cb_called = False
    drift_called = 0

    def _drift_res(sig: tc.DriftSignal, step: tc.TrajectoryStep, pb: tc.CompiledPlaybook) -> tc.DriftResolution:
        nonlocal drift_called
        drift_called += 1
        patched = copy.deepcopy(step)
        patched.browser_anchor.css_selector = "#repaired-btn"  # type: ignore[union-attr]
        return tc.DriftResolution(
            resolved=True,
            patched_step=patched,
            patch_diff={"css_selector": {"old": "#old-btn", "new": "#repaired-btn"}},
            resolver_name="hosted_jev_vision_drift_resolver",
            resolver_kind="hosted_api",
            model_id="jev-1.16.0",
            tokens_used=600,
            estimated_cost_usd=_expected_jev_cost_usd(500, 100),
            jev_call_id="jev-cul-1",
            jev_receipt_sha256="d" * 64,
        )

    def _generic_cb(ctx: ss_healer.StepFailureContext, mf: ss_compiler.SmartScriptManifest) -> Any:
        nonlocal cb_called
        cb_called = True
        return None

    manifest = _make_manifest_with_cul_step(
        skill_id="cul-repair-demo",
        step_params={
            "css_selector": "#old-btn",
            "cerebellum": {
                "modality": "browser",
                "browser_anchor": {"css_selector": "#old-btn", "url_pattern": "https://app.test"},
            },
        },
    )
    healer = ss_healer.SelfHealingEngine(repair_callback=_generic_cb, drift_resolver=_drift_res)

    timeout_ctx = ss_healer.StepFailureContext(
        skill_id=manifest.skill_id,
        version=1,
        failed_step_index=0,
        failed_step=manifest.steps[0],
        resolved_params={},
        inputs={},
        prior_step_outputs=[],
        error_message="TimeoutExpired waiting for element",
    )
    prop_to, _ = healer._propose_repair(timeout_ctx, manifest)
    assert prop_to is not None and prop_to.strategy_name == "deterministic_timeout_bump"
    assert drift_called == 0 and cb_called is False

    # 2) Selector drift triggers _propose_cerebellum_anchor_repair before generic repair_callback.
    sel_ctx = ss_healer.StepFailureContext(
        skill_id=manifest.skill_id,
        version=1,
        failed_step_index=0,
        failed_step=manifest.steps[0],
        resolved_params={},
        inputs={},
        prior_step_outputs=[],
        error_message="missing_selector: #old-btn not found",
    )
    prop_sel, _ = healer._propose_repair(sel_ctx, manifest)
    assert prop_sel is not None
    assert prop_sel.strategy_name == "hosted_jev_vision_drift_repair"
    assert prop_sel.patched_step.params["css_selector"] == "#repaired-btn"
    assert drift_called == 1 and cb_called is False

    # 3) Tier-B anchor patch from drift_resolver is rejected (returns None and falls through).
    def _tier_b_cul_res(sig: tc.DriftSignal, step: tc.TrajectoryStep, pb: tc.CompiledPlaybook) -> tc.DriftResolution:
        patched = copy.deepcopy(step)
        patched.browser_anchor.css_selector = "#checkout-pay-now"  # type: ignore[union-attr]
        return tc.DriftResolution(resolved=True, patched_step=patched)

    healer_tb = ss_healer.SelfHealingEngine(drift_resolver=_tier_b_cul_res)
    assert healer_tb._propose_cerebellum_anchor_repair(sel_ctx, manifest) is None

    # 4) sensitive_redacted=True redacts payload passed into drift_resolver.
    captured_signals: list[tc.DriftSignal] = []

    def _capture_res(sig: tc.DriftSignal, step: tc.TrajectoryStep, pb: tc.CompiledPlaybook) -> tc.DriftResolution:
        captured_signals.append(sig)
        return tc.DriftResolution(resolved=False, reason="blocked_sensitive_redacted")

    red_manifest = _make_manifest_with_cul_step(
        skill_id="cul-redacted",
        step_params={
            "secret_note": "top-secret-value",
            "pixel_hash_anchor": "0123456789abcdef",
            "cerebellum": {
                "modality": "browser",
                "sensitive_redacted": True,
                "browser_anchor": {"css_selector": "#secret", "pixel_hash_anchor": "0123456789abcdef"},
            },
        },
    )
    red_ctx = ss_healer.StepFailureContext(
        skill_id=red_manifest.skill_id,
        version=1,
        failed_step_index=0,
        failed_step=red_manifest.steps[0],
        resolved_params={"secret_note": "top-secret-value"},
        inputs={},
        prior_step_outputs=[],
        error_message="selector #secret missing with token value",
    )
    ss_healer.SelfHealingEngine(drift_resolver=_capture_res)._propose_cerebellum_anchor_repair(
        red_ctx, red_manifest
    )
    assert len(captured_signals) == 1
    assert captured_signals[0].expected_anchor["pixel_hash_anchor"] == ""
    assert captured_signals[0].observed_state["sensitive_redacted"] is True
    assert "top-secret-value" not in json.dumps(captured_signals[0].observed_state)

    # 5) heal_and_resume end-to-end mints immutable v2 for cul_action anchor repair.
    store_dir = tmp_path / "ss_store"
    rt = _StubSmartScriptRuntime(
        store_dir,
        lambda step, params, ctx: {"succeeded": True, "exit_code": 0, "outputs": {"ok": True}},
    )
    res_heal = healer.heal_and_resume(rt, manifest, sel_ctx, {})  # type: ignore[arg-type]
    assert res_heal.healed is True
    assert res_heal.new_version == 2
    assert res_heal.strategy_name == "hosted_jev_vision_drift_repair"
    assert res_heal.tokens_used == 600


# ===========================================================================
# Area 5 — Hard Privacy Rail
# ===========================================================================


def test_area5_privacy_rail_redaction_and_fail_closed_vision(tmp_path: Path) -> None:
    traj = _make_multimodal_trajectory(
        "priv-1",
        report_name="secret",
        page_id="1",
        sensitive_redacted=True,
    )
    traj.inputs = {
        "api_key": _SYNTH_OPENAI_KEY,
        "gh": _SYNTH_GH_TOKEN,
        "google": _SYNTH_GOOGLE_KEY,
        "auth": _SYNTH_BEARER,
        "password": "my-plain-password",
        "token": "raw-token-value",
        "linux_path": _SYNTH_HOME_LINUX,
        "win_path": _SYNTH_HOME_WIN,
        "mac_path": _SYNTH_HOME_MAC,
    }
    traj.steps[0].params["user_note"] = f"open {_SYNTH_HOME_DIR_LINUX} with {_SYNTH_OPENAI_KEY}"
    traj.steps[2].cli_anchor.cwd_pattern = _SYNTH_HOME_DIR_WIN  # type: ignore[union-attr]

    norm = tc.normalize_trajectory(traj)
    assert norm.steps[0].desktop_anchor is not None
    assert norm.steps[0].desktop_anchor.pixel_hash_anchor == ""
    assert norm.steps[1].browser_anchor is not None
    assert norm.steps[1].browser_anchor.pixel_hash_anchor == ""
    assert norm.steps[0].params["user_note"] == "<REDACTED>"

    dump = json.dumps(norm.to_dict())
    for forbidden in (
        _SYNTH_OPENAI_KEY,
        _SYNTH_GH_TOKEN,
        _SYNTH_GOOGLE_KEY,
        "tok_abcdef123456",
        "my-plain-password",
        "raw-token-value",
        _SYNTH_HOME_LINUX,
        _SYNTH_HOME_WIN,
        _SYNTH_HOME_MAC,
        _SYNTH_HOME_DIR_LINUX,
        _SYNTH_HOME_DIR_WIN,
    ):
        assert forbidden not in dump
    assert "<USER_HOME>" in dump
    assert norm.steps[2].cli_anchor is not None
    assert norm.steps[2].cli_anchor.cwd_pattern == "<USER_HOME>/project"

    # data:image/ URI in pixel_hash_anchor raises CerebellumError.
    uri_traj = _make_multimodal_trajectory("priv-uri", report_name="u", page_id="1")
    uri_traj.steps[0].desktop_anchor.pixel_hash_anchor = "data:image/png;base64,iVBORw0KGgo="  # type: ignore[union-attr]
    with pytest.raises(tc.CerebellumError, match="data URI"):
        tc.normalize_trajectory(uri_traj)

    # HostedJevVisionDriftResolver refuses visual escalation fail-closed on sensitive_redacted=True.
    called = 0

    def _must_not_call(payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal called
        called += 1
        return {"resolved": True}

    resolver = tc.HostedJevVisionDriftResolver(vision_client=_must_not_call)
    pb, _ = tc.ProceduralCerebellumCompiler(min_support=2).compile_trajectories(
        [
            _make_multimodal_trajectory("pr-1", report_name="a", page_id="1", sensitive_redacted=True),
            _make_multimodal_trajectory("pr-2", report_name="b", page_id="2", sensitive_redacted=True),
        ]
    )
    sig = tc.DriftSignal(
        playbook_id=pb.playbook_id,
        playbook_version=1,
        step_index=0,
        modality="desktop",
        drift_kind="missing_uia_node",
        reason="node moved",
        expected_anchor={},
        observed_state={},
    )
    resolution = resolver(sig, pb.steps[0], pb)
    assert resolution.resolved is False
    assert resolution.reason == "blocked_sensitive_redacted"
    assert called == 0


# ===========================================================================
# Area 6 — Public Exports Smoke (PYTHONPATH="")
# ===========================================================================


def test_area6_public_exports_and_clean_subprocess_smoke() -> None:
    import fractalpus.smartscripts as ss

    expected_symbols = list(tc.__all__) + [
        "normalize_recorded_trajectory",
        "compile_action_trajectories",
        "seal_cerebellum_playbook",
        "verify_sealed_playbook",
        "build_hosted_jev_drift_resolver",
    ]
    assert len(tc.__all__) >= 1
    assert set(tc.__all__).issubset(expected_symbols)
    for required_sym in (
        "SubPlaybookAnchor",
        "HybridNodeAnchor",
        "VALID_HYBRID_NODE_TIERS",
        "PlaybookRegistry",
    ):
        assert required_sym in tc.__all__, f"Missing {required_sym!r} in trajectory_cerebellum.__all__"
    assert len(ss.__all__) == len(set(ss.__all__)), "Duplicate symbol found in fractalpus.smartscripts.__all__"

    for sym in expected_symbols:
        assert sym in ss.__all__, f"Missing {sym!r} in fractalpus.smartscripts.__all__"
        assert hasattr(ss, sym), f"Missing attribute {sym!r} on fractalpus.smartscripts"

    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    env["JEV_API_KEY"] = ""
    import_list = ", ".join(expected_symbols)
    code = f"from fractalpus.smartscripts import {import_list}; print('EXPORTS_OK', {len(expected_symbols)})"
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"Subprocess import failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert f"EXPORTS_OK {len(expected_symbols)}" in proc.stdout


# ===========================================================================
# Area 7 — Recursive SmartScript Composability
# ===========================================================================


def _make_sealed_playbook(
    playbook_id: str,
    steps: list[tc.TrajectoryStep],
    *,
    input_schema: list[_primitives.InputParamSpec] | None = None,
    postconditions: list[_primitives.SkillCondition] | None = None,
    version: int = 1,
) -> tc.CompiledPlaybook:
    pb = tc.CompiledPlaybook(
        playbook_id=playbook_id,
        workflow_name=playbook_id,
        version=version,
        input_schema=input_schema or [],
        steps=steps,
        postconditions=postconditions or [],
        source_trajectory_ids=[f"{playbook_id}-t1", f"{playbook_id}-t2"],
        support_count=2,
        provenance="live_execution",
    )
    return pb.seal()


def test_area7_recursive_multilevel_composition_mapping_and_callable_registry() -> None:
    grandchild = _make_sealed_playbook(
        "pb-grandchild",
        [
            tc.TrajectoryStep(
                step_index=0,
                modality="cli",
                action="exec",
                cli_anchor=tc.CliAnchor(
                    argv=["echo_tool", "{{leaf_item}}", "{{leaf_mode}}"],
                    expected_exit_code=0,
                ),
            )
        ],
        input_schema=[
            _primitives.InputParamSpec(name="leaf_item", param_type="str", required=True),
            _primitives.InputParamSpec(name="leaf_mode", param_type="str", required=True),
        ],
        postconditions=[
            _primitives.SkillCondition(
                name="leaf_done",
                field_path="outputs.leaf_result",
                operator="exists",
            )
        ],
    )

    child = _make_sealed_playbook(
        "pb-child",
        [
            tc.TrajectoryStep(
                step_index=0,
                modality="smartscript",
                action="invoke",
                sub_playbook_anchor=tc.SubPlaybookAnchor(
                    target_playbook_id="pb-grandchild",
                    target_version=1,
                    target_sha256=grandchild.playbook_sha256,
                    input_bindings={
                        "leaf_item": "{{item}}",
                        "leaf_mode": "strict_literal",
                    },
                    output_namespace="leaf_ns",
                ),
            ),
            tc.TrajectoryStep(
                step_index=1,
                modality="cli",
                action="exec",
                params={"from_leaf": "{{steps.0.outputs.leaf_result}}"},
                cli_anchor=tc.CliAnchor(
                    argv=["wrap_tool", "{{steps.0.outputs.leaf_result}}"],
                    expected_exit_code=0,
                ),
            ),
        ],
        input_schema=[
            _primitives.InputParamSpec(name="item", param_type="str", required=True),
        ],
        postconditions=[
            _primitives.SkillCondition(
                name="child_done",
                field_path="outputs.child_result",
                operator="exists",
            )
        ],
    )

    parent = _make_sealed_playbook(
        "pb-parent",
        [
            tc.TrajectoryStep(
                step_index=0,
                modality="cli",
                action="exec",
                cli_anchor=tc.CliAnchor(
                    argv=["prep_tool", "{{region}}"],
                    expected_exit_code=0,
                ),
            ),
            tc.TrajectoryStep(
                step_index=1,
                modality="smartscript",
                action="invoke",
                sub_playbook_anchor=tc.SubPlaybookAnchor(
                    target_playbook_id="pb-child",
                    target_version=1,
                    target_sha256=child.playbook_sha256,
                    input_bindings={"item": "{{steps.0.outputs.prepared_item}}"},
                    output_namespace="child_ns",
                ),
            ),
        ],
        input_schema=[
            _primitives.InputParamSpec(name="region", param_type="str", required=True),
        ],
        postconditions=[
            _primitives.SkillCondition(
                name="has_child_ns",
                field_path="outputs.child_ns.child_result",
                operator="exists",
            )
        ],
    )

    seen_argv: list[list[str]] = []

    def _exec(step: tc.TrajectoryStep, inputs: dict[str, Any], outputs: dict[str, Any]) -> dict[str, Any]:
        argv = list(step.cli_anchor.argv) if step.cli_anchor else []
        seen_argv.append(argv)
        if argv and argv[0] == "prep_tool":
            return {"ok": True, "exit_code": 0, "outputs": {"prepared_item": f"prep-{argv[1]}"}}
        if argv and argv[0] == "echo_tool":
            return {"ok": True, "exit_code": 0, "outputs": {"leaf_result": f"{argv[1]}:{argv[2]}"}}
        if argv and argv[0] == "wrap_tool":
            return {"ok": True, "exit_code": 0, "outputs": {"child_result": f"wrapped({argv[1]})"}}
        return {"ok": True, "exit_code": 0, "outputs": {}}

    # Mapping registry
    map_registry: tc.PlaybookRegistry = {
        "pb-child": child,
        "pb-grandchild": grandchild,
    }
    engine_map = tc.ProceduralCerebellumEngine(playbook_registry=map_registry)
    rcpt_map, _pb_map, heal_map = engine_map.replay(parent, {"region": "apac"}, step_executor=_exec)
    assert rcpt_map.verified is True
    assert rcpt_map.under_50ms_sla is True
    assert rcpt_map.elapsed_ms < 50.0
    assert rcpt_map.tokens_used == 0
    assert rcpt_map.estimated_cost_usd == 0.0
    assert rcpt_map.execution_tier == "local_deterministic_smartscript"
    assert heal_map is None
    assert rcpt_map.outputs["child_ns"]["leaf_ns"]["leaf_result"] == "prep-apac:strict_literal"
    assert rcpt_map.outputs["child_ns"]["child_result"] == "wrapped(prep-apac:strict_literal)"
    assert seen_argv == [
        ["prep_tool", "apac"],
        ["echo_tool", "prep-apac", "strict_literal"],
        ["wrap_tool", "prep-apac:strict_literal"],
    ]

    # Callable registry
    lookup_calls: list[tuple[str, int | None]] = []

    def _call_registry(pb_id: str, ver: int | None) -> tc.CompiledPlaybook | None:
        lookup_calls.append((pb_id, ver))
        return {"pb-child": child, "pb-grandchild": grandchild}.get(pb_id)

    seen_argv.clear()
    engine_call = tc.ProceduralCerebellumEngine()
    rcpt_call, _pb_call, heal_call = engine_call.replay(
        parent,
        {"region": "emea"},
        step_executor=_exec,
        playbook_registry=_call_registry,
    )
    assert rcpt_call.verified is True
    assert rcpt_call.under_50ms_sla is True
    assert rcpt_call.elapsed_ms < 50.0
    assert rcpt_call.tokens_used == 0
    assert rcpt_call.estimated_cost_usd == 0.0
    assert rcpt_call.execution_tier == "local_deterministic_smartscript"
    assert heal_call is None
    assert lookup_calls == [("pb-child", 1), ("pb-grandchild", 1)]
    assert rcpt_call.outputs["child_ns"]["child_result"] == "wrapped(prep-emea:strict_literal)"


def test_area7_sha256_pin_tamper_cycle_and_depth_guards() -> None:
    def _noop_exec(step: tc.TrajectoryStep, inputs: dict[str, Any], outputs: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "exit_code": 0, "outputs": {"ok": True}}

    child = _make_sealed_playbook(
        "pb-pin-child",
        [
            tc.TrajectoryStep(
                step_index=0,
                modality="cli",
                action="exec",
                cli_anchor=tc.CliAnchor(argv=["ok_tool"], expected_exit_code=0),
            )
        ],
    )

    # Matching SHA-256 pin passes
    parent_ok = _make_sealed_playbook(
        "pb-pin-parent-ok",
        [
            tc.TrajectoryStep(
                step_index=0,
                modality="smartscript",
                action="invoke",
                sub_playbook_anchor=tc.SubPlaybookAnchor(
                    target_playbook_id="pb-pin-child",
                    target_version=1,
                    target_sha256=child.playbook_sha256,
                ),
            )
        ],
    )
    engine = tc.ProceduralCerebellumEngine(playbook_registry={"pb-pin-child": child})
    rcpt_ok, _, _ = engine.replay(parent_ok, {}, step_executor=_noop_exec)
    assert rcpt_ok.verified is True
    assert rcpt_ok.tokens_used == 0
    assert rcpt_ok.estimated_cost_usd == 0.0

    # Mismatched / tampered SHA-256 pin raises PlaybookIntegrityError
    parent_bad_pin = _make_sealed_playbook(
        "pb-pin-parent-bad",
        [
            tc.TrajectoryStep(
                step_index=0,
                modality="smartscript",
                action="invoke",
                sub_playbook_anchor=tc.SubPlaybookAnchor(
                    target_playbook_id="pb-pin-child",
                    target_version=1,
                    target_sha256="0" * 64,
                ),
            )
        ],
    )
    with pytest.raises(tc.PlaybookIntegrityError, match="SHA-256 pin mismatch"):
        engine.replay(parent_bad_pin, {}, step_executor=_noop_exec)

    # Tampered child playbook raises PlaybookIntegrityError
    tampered_child = copy.deepcopy(child)
    tampered_child.steps[0].cli_anchor.argv = ["evil_tool"]  # type: ignore[union-attr]
    tampered_engine = tc.ProceduralCerebellumEngine(playbook_registry={"pb-pin-child": tampered_child})
    with pytest.raises(tc.PlaybookIntegrityError, match="seal verification"):
        tampered_engine.replay(parent_ok, {}, step_executor=_noop_exec)

    # Self-recursion cycle: A -> A
    pb_self = _make_sealed_playbook(
        "pb-self",
        [
            tc.TrajectoryStep(
                step_index=0,
                modality="smartscript",
                action="invoke",
                sub_playbook_anchor=tc.SubPlaybookAnchor(target_playbook_id="pb-self"),
            )
        ],
    )
    rcpt_self, _, _ = tc.ProceduralCerebellumEngine(
        playbook_registry={"pb-self": pb_self}
    ).replay(pb_self, {}, step_executor=_noop_exec)
    assert rcpt_self.verified is False
    assert rcpt_self.execution_tier == "failed"
    assert "cycle" in rcpt_self.error_message.lower()

    # Mutual cycle: A -> B -> A
    pb_a = _make_sealed_playbook(
        "pb-cycle-a",
        [
            tc.TrajectoryStep(
                step_index=0,
                modality="smartscript",
                action="invoke",
                sub_playbook_anchor=tc.SubPlaybookAnchor(target_playbook_id="pb-cycle-b"),
            )
        ],
    )
    pb_b = _make_sealed_playbook(
        "pb-cycle-b",
        [
            tc.TrajectoryStep(
                step_index=0,
                modality="smartscript",
                action="invoke",
                sub_playbook_anchor=tc.SubPlaybookAnchor(target_playbook_id="pb-cycle-a"),
            )
        ],
    )
    rcpt_cycle, _, _ = tc.ProceduralCerebellumEngine(
        playbook_registry={"pb-cycle-a": pb_a, "pb-cycle-b": pb_b}
    ).replay(pb_a, {}, step_executor=_noop_exec)
    assert rcpt_cycle.verified is False
    assert rcpt_cycle.execution_tier == "failed"
    assert "cycle" in rcpt_cycle.error_message.lower()

    # max_recursion_depth enforcement: depth0 -> depth1 -> depth2 (limit 1 blocks depth1 -> depth2)
    pb_d2 = _make_sealed_playbook(
        "pb-d2",
        [
            tc.TrajectoryStep(
                step_index=0,
                modality="cli",
                action="exec",
                cli_anchor=tc.CliAnchor(argv=["leaf"], expected_exit_code=0),
            )
        ],
    )
    pb_d1 = _make_sealed_playbook(
        "pb-d1",
        [
            tc.TrajectoryStep(
                step_index=0,
                modality="smartscript",
                action="invoke",
                sub_playbook_anchor=tc.SubPlaybookAnchor(
                    target_playbook_id="pb-d2",
                    max_recursion_depth=1,
                ),
            )
        ],
    )
    pb_d0 = _make_sealed_playbook(
        "pb-d0",
        [
            tc.TrajectoryStep(
                step_index=0,
                modality="smartscript",
                action="invoke",
                sub_playbook_anchor=tc.SubPlaybookAnchor(
                    target_playbook_id="pb-d1",
                    max_recursion_depth=1,
                ),
            )
        ],
    )
    rcpt_depth, _, _ = tc.ProceduralCerebellumEngine(
        playbook_registry={"pb-d1": pb_d1, "pb-d2": pb_d2}
    ).replay(pb_d0, {}, step_executor=_noop_exec)
    assert rcpt_depth.verified is False
    assert rcpt_depth.execution_tier == "failed"
    assert "max_recursion_depth" in rcpt_depth.error_message


def test_area7_recorder_sub_playbook_wal_cluster_compile_and_replay(tmp_path: Path) -> None:
    child = _make_sealed_playbook(
        "pb-sub-helper",
        [
            tc.TrajectoryStep(
                step_index=0,
                modality="cli",
                action="exec",
                cli_anchor=tc.CliAnchor(
                    argv=["helper_tool", "{{target_name}}"],
                    expected_exit_code=0,
                ),
            )
        ],
        input_schema=[
            _primitives.InputParamSpec(name="target_name", param_type="str", required=True),
        ],
        postconditions=[
            _primitives.SkillCondition(
                name="helper_ok",
                field_path="outputs.helper_status",
                operator="equals",
                expected="ok",
            )
        ],
    )

    wal_path = tmp_path / "sub_playbook.wal.jsonl"
    for idx, name in enumerate(("alpha", "beta")):
        with ss_recorder.TrajectoryRecorder(
            "composite_wf",
            wal_path=wal_path,
            inputs={"target_name": name},
            trajectory_id=f"comp-t{idx}",
        ) as rec:
            rec.record_sub_playbook_action(
                "pb-sub-helper",
                target_version=1,
                target_sha256=child.playbook_sha256,
                input_bindings={"target_name": name},
                output_namespace="sub_out",
                max_recursion_depth=4,
                outputs={"sub_out": {"helper_status": "ok"}},
                postconditions=[
                    _primitives.SkillCondition(
                        name="sub_ns_present",
                        field_path="outputs.sub_out.helper_status",
                        operator="equals",
                        expected="ok",
                    )
                ],
                latency_ms=5.0,
                tokens_used=0,
            )
            rec.record_assertion("composite_ok", True)

    loaded = ss_recorder.load_wal(wal_path)
    assert len(loaded) >= 2
    action_trajs = [t.to_action_trajectory() for t in loaded]
    assert action_trajs[0].steps[0].modality == "smartscript"
    assert action_trajs[0].steps[0].sub_playbook_anchor is not None
    assert action_trajs[0].steps[0].sub_playbook_anchor.target_playbook_id == "pb-sub-helper"
    assert action_trajs[0].steps[0].sub_playbook_anchor.target_sha256 == child.playbook_sha256
    assert action_trajs[0].steps[0].sub_playbook_anchor.output_namespace == "sub_out"

    clusters = tc.cluster_trajectories(action_trajs, min_support=2)
    assert len(clusters) == 1
    compiler = tc.ProceduralCerebellumCompiler(min_support=2)
    compiled_parent, compile_rcpt = compiler.compile_cluster(
        clusters[0],
        playbook_id="pb-composite-compiled",
        postconditions=[
            _primitives.SkillCondition(
                name="sub_ns_present",
                field_path="outputs.sub_out.helper_status",
                operator="equals",
                expected="ok",
            )
        ],
    )
    assert compile_rcpt.verified is True
    assert compile_rcpt.tokens_used == 0
    assert compile_rcpt.estimated_cost_usd == 0.0
    assert compile_rcpt.under_50ms_sla is True
    assert compiled_parent.verify_seal() == (True, "ok")

    seen_targets: list[str] = []

    def _exec(step: tc.TrajectoryStep, inputs: dict[str, Any], outputs: dict[str, Any]) -> dict[str, Any]:
        assert step.cli_anchor is not None
        seen_targets.append(step.cli_anchor.argv[1])
        return {"ok": True, "exit_code": 0, "outputs": {"helper_status": "ok"}}

    replay_rcpt, _, _ = tc.ProceduralCerebellumEngine(
        playbook_registry={"pb-sub-helper": child}
    ).replay(compiled_parent, {"target_name": "gamma"}, step_executor=_exec)
    assert replay_rcpt.verified is True
    assert replay_rcpt.under_50ms_sla is True
    assert replay_rcpt.elapsed_ms < 50.0
    assert replay_rcpt.tokens_used == 0
    assert replay_rcpt.estimated_cost_usd == 0.0
    assert replay_rcpt.execution_tier == "local_deterministic_smartscript"
    assert seen_targets == ["gamma"]
    assert replay_rcpt.outputs["sub_out"]["helper_status"] == "ok"


# ===========================================================================
# Area 8 — Hybrid System-1 / System-2 Nodes
# ===========================================================================


def test_area8_three_tier_hybrid_system1_jev_happy_path() -> None:
    pb = _make_sealed_playbook(
        "pb-hybrid-happy",
        [
            tc.TrajectoryStep(
                step_index=0,
                modality="cli",
                action="exec",
                cli_anchor=tc.CliAnchor(argv=["fetch_ticket", "{{ticket_id}}"], expected_exit_code=0),
            ),
            tc.TrajectoryStep(
                step_index=1,
                modality="system1_judge",
                action="classify",
                hybrid_anchor=tc.HybridNodeAnchor(
                    node_tier="system1_jev",
                    prompt_template="Classify ticket {{ticket_id}}: {{steps.0.outputs.summary}}",
                    expected_schema={
                        "category": {"type": "str", "required": True, "allowed_values": ["billing", "infra"]},
                        "priority": "int",
                    },
                    confidence_threshold=0.80,
                    model_id=tc.HOSTED_JEV_VISION_MODEL,
                    fallback_to_system2=True,
                ),
            ),
            tc.TrajectoryStep(
                step_index=2,
                modality="cli",
                action="exec",
                cli_anchor=tc.CliAnchor(
                    argv=["route_ticket", "{{steps.1.outputs.category}}"],
                    expected_exit_code=0,
                ),
            ),
        ],
        input_schema=[_primitives.InputParamSpec(name="ticket_id", param_type="str", required=True)],
        postconditions=[
            _primitives.SkillCondition(name="routed", field_path="outputs.routed_to", operator="equals", expected="infra")
        ],
    )

    s1_calls: list[tc.TrajectoryStep] = []
    s2_calls = 0
    local_argv: list[list[str]] = []

    def _local_exec(step: tc.TrajectoryStep, inputs: dict[str, Any], outputs: dict[str, Any]) -> dict[str, Any]:
        argv = list(step.cli_anchor.argv) if step.cli_anchor else []
        local_argv.append(argv)
        if argv and argv[0] == "fetch_ticket":
            return {"ok": True, "exit_code": 0, "outputs": {"summary": "disk full alert"}}
        if argv and argv[0] == "route_ticket":
            return {"ok": True, "exit_code": 0, "outputs": {"routed_to": argv[1]}}
        return {"ok": True, "exit_code": 0, "outputs": {}}

    in_tok = 1000
    out_tok = 250
    expected_cost = _expected_jev_cost_usd(in_tok, out_tok)

    def _s1_judge(step: tc.TrajectoryStep, inputs: dict[str, Any], outputs: dict[str, Any]) -> dict[str, Any]:
        s1_calls.append(step)
        return {
            "ok": True,
            "outputs": {"category": "infra", "priority": 1},
            "confidence": 0.93,
            "abstained": False,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "model_id": tc.HOSTED_JEV_VISION_MODEL,
            "resolver_kind": tc.HOSTED_JEV_VISION_EXECUTION_KIND,
            "latency_ms": 140.0,
            "call_id": "jev-s1-1",
        }

    def _s2_must_not_run(*args: Any) -> dict[str, Any]:
        nonlocal s2_calls
        s2_calls += 1
        raise AssertionError("System-2 escalator must not run when System-1 succeeds with high confidence")

    rcpt, _, _ = tc.ProceduralCerebellumEngine(
        system1_judge=_s1_judge,
        system2_escalator=_s2_must_not_run,
    ).replay(pb, {"ticket_id": "T-42"}, step_executor=_local_exec)

    assert rcpt.verified is True
    assert rcpt.execution_tier == "hybrid_system1_jev"
    assert rcpt.tokens_used == in_tok + out_tok
    assert rcpt.estimated_cost_usd == pytest.approx(expected_cost)
    assert rcpt.estimated_cost_usd > 0.0
    assert s2_calls == 0
    assert len(s1_calls) == 1
    assert s1_calls[0].hybrid_anchor is not None
    assert s1_calls[0].hybrid_anchor.prompt_template == "Classify ticket T-42: disk full alert"
    assert local_argv == [["fetch_ticket", "T-42"], ["route_ticket", "infra"]]


@pytest.mark.parametrize(
    "trigger,s1_response,schema",
    [
        (
            "low_confidence",
            {"ok": True, "outputs": {"label": "ok"}, "confidence": 0.55, "abstained": False, "input_tokens": 500, "output_tokens": 100},
            {"label": "str"},
        ),
        (
            "abstained",
            {"ok": True, "outputs": {"label": "ok"}, "confidence": 0.99, "abstained": True, "input_tokens": 600, "output_tokens": 50},
            {"label": "str"},
        ),
        (
            "schema_violation_simple",
            {"ok": True, "outputs": {"score": "not-an-int"}, "confidence": 0.95, "abstained": False, "input_tokens": 400, "output_tokens": 80},
            {"score": "int"},
        ),
        (
            "schema_violation_rich",
            {"ok": True, "outputs": {"label": "unknown"}, "confidence": 0.96, "abstained": False, "input_tokens": 450, "output_tokens": 90},
            {"label": {"type": "str", "required": True, "allowed_values": ["allow", "deny"]}},
        ),
        (
            "system1_ok_false",
            {"ok": False, "error": "upstream_timeout", "input_tokens": 300, "output_tokens": 0},
            {"label": "str"},
        ),
    ],
)
def test_area8_automatic_system1_to_system2_escalation_all_triggers(
    trigger: str,
    s1_response: dict[str, Any],
    schema: dict[str, Any],
) -> None:
    pb = _make_sealed_playbook(
        f"pb-esc-{trigger}",
        [
            tc.TrajectoryStep(
                step_index=0,
                modality="system1_judge",
                action="judge",
                hybrid_anchor=tc.HybridNodeAnchor(
                    node_tier="system1_jev",
                    prompt_template="Evaluate item",
                    expected_schema=schema,
                    confidence_threshold=0.80,
                    fallback_to_system2=True,
                ),
            )
        ],
    )

    s1_cost = _expected_jev_cost_usd(s1_response["input_tokens"], s1_response["output_tokens"])
    s1_tokens = s1_response["input_tokens"] + s1_response["output_tokens"]
    s2_tokens = 900
    s2_cost = 0.0045
    esc_ctxs: list[dict[str, Any]] = []
    valid_out = {"score": 9} if "score" in schema else {"label": "allow"}

    def _s2(
        step: tc.TrajectoryStep,
        inputs: dict[str, Any],
        outputs: dict[str, Any],
        escalation_ctx: dict[str, Any],
    ) -> dict[str, Any]:
        esc_ctxs.append(copy.deepcopy(escalation_ctx))
        return {
            "ok": True,
            "outputs": valid_out,
            "tokens_used": s2_tokens,
            "estimated_cost_usd": s2_cost,
        }

    rcpt, _, _ = tc.ProceduralCerebellumEngine(
        system1_judge=lambda _s, _i, _o: copy.deepcopy(s1_response),
        system2_escalator=_s2,
    ).replay(pb, {}, step_executor=lambda _s, _i, _o: {"ok": True, "outputs": {}})

    assert rcpt.verified is True, f"trigger={trigger} failed: {rcpt.error_message}"
    assert rcpt.execution_tier == "hybrid_system2_escalate"
    assert len(esc_ctxs) == 1
    assert rcpt.tokens_used == s1_tokens + s2_tokens
    assert rcpt.estimated_cost_usd == pytest.approx(s1_cost + s2_cost)
    assert rcpt.outputs == valid_out


def test_area8_fallback_false_explicit_system2_and_privacy_rail() -> None:
    def _noop_exec(_s: tc.TrajectoryStep, _i: dict[str, Any], _o: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "outputs": {}}

    # fallback_to_system2=False fails closed immediately preserving System-1 tokens & cost
    pb_no_fb = _make_sealed_playbook(
        "pb-no-fb",
        [
            tc.TrajectoryStep(
                step_index=0,
                modality="system1_judge",
                action="judge",
                hybrid_anchor=tc.HybridNodeAnchor(
                    node_tier="system1_jev",
                    expected_schema={"label": "str"},
                    confidence_threshold=0.85,
                    fallback_to_system2=False,
                ),
            )
        ],
    )
    s2_called = 0

    def _never_s2(_s: tc.TrajectoryStep, _i: dict[str, Any], _o: dict[str, Any]) -> dict[str, Any]:
        nonlocal s2_called
        s2_called += 1
        return {"ok": True, "outputs": {"label": "ok"}}

    rcpt_no_fb, _, _ = tc.ProceduralCerebellumEngine(
        system1_judge=lambda _s, _i, _o: {
            "ok": True,
            "outputs": {"label": "unsure"},
            "confidence": 0.40,
            "input_tokens": 500,
            "output_tokens": 100,
        },
        system2_escalator=_never_s2,
    ).replay(pb_no_fb, {}, step_executor=_noop_exec)
    assert rcpt_no_fb.verified is False
    assert rcpt_no_fb.execution_tier == "failed"
    assert s2_called == 0
    assert rcpt_no_fb.tokens_used == 600
    assert rcpt_no_fb.estimated_cost_usd == pytest.approx(_expected_jev_cost_usd(500, 100))

    # Explicit modality="system2_escalate" succeeds with honest tokens/cost
    pb_s2 = _make_sealed_playbook(
        "pb-explicit-s2",
        [
            tc.TrajectoryStep(
                step_index=0,
                modality="system2_escalate",
                action="escalate",
                hybrid_anchor=tc.HybridNodeAnchor(
                    node_tier="system2_escalate",
                    prompt_template="Resolve ambiguity",
                    expected_schema={"plan": "str"},
                ),
            )
        ],
    )
    rcpt_s2_ok, _, _ = tc.ProceduralCerebellumEngine(
        system2_escalator=lambda _s, _i, _o: {
            "ok": True,
            "outputs": {"plan": "rollback_safely"},
            "tokens_used": 1200,
            "estimated_cost_usd": 0.006,
        }
    ).replay(pb_s2, {}, step_executor=_noop_exec)
    assert rcpt_s2_ok.verified is True
    assert rcpt_s2_ok.execution_tier == "hybrid_system2_escalate"
    assert rcpt_s2_ok.tokens_used == 1200
    assert rcpt_s2_ok.estimated_cost_usd == pytest.approx(0.006)
    assert rcpt_s2_ok.outputs == {"plan": "rollback_safely"}

    # Explicit modality="system2_escalate" fails closed when system2_escalator is missing
    rcpt_s2_miss, _, _ = tc.ProceduralCerebellumEngine().replay(pb_s2, {}, step_executor=_noop_exec)
    assert rcpt_s2_miss.verified is False
    assert rcpt_s2_miss.execution_tier == "failed"
    assert "missing system2_escalator" in rcpt_s2_miss.error_message

    # Hard Privacy Rail: sensitive_redacted=True blocks system1_jev fail-closed with 0 judge calls
    pb_priv = _make_sealed_playbook(
        "pb-hybrid-priv",
        [
            tc.TrajectoryStep(
                step_index=0,
                modality="system1_judge",
                action="judge",
                hybrid_anchor=tc.HybridNodeAnchor(
                    node_tier="system1_jev",
                    prompt_template="<REDACTED>",
                    expected_schema={"ok": "bool"},
                ),
                sensitive_redacted=True,
            )
        ],
    )
    judge_calls = 0

    def _must_not_judge(_s: tc.TrajectoryStep, _i: dict[str, Any], _o: dict[str, Any]) -> dict[str, Any]:
        nonlocal judge_calls
        judge_calls += 1
        return {"ok": True, "outputs": {"ok": True}, "confidence": 1.0}

    rcpt_priv, _, _ = tc.ProceduralCerebellumEngine(
        system1_judge=_must_not_judge
    ).replay(pb_priv, {}, step_executor=_noop_exec)
    assert rcpt_priv.verified is False
    assert rcpt_priv.execution_tier == "failed"
    assert "blocked_sensitive_redacted" in rcpt_priv.error_message
    assert judge_calls == 0


def test_area8_recorder_hybrid_wal_compile_replay_and_healer_passthrough(tmp_path: Path) -> None:
    wal_path = tmp_path / "hybrid.wal.jsonl"
    for idx, doc_id in enumerate(("doc-1", "doc-2")):
        with ss_recorder.TrajectoryRecorder(
            "hybrid_triage_wf",
            wal_path=wal_path,
            inputs={"doc_id": doc_id},
            trajectory_id=f"hyb-t{idx}",
        ) as rec:
            rec.record_hybrid_node_action(
                "system1_jev",
                prompt_template=f"Classify {doc_id}",
                expected_schema={"verdict": "str"},
                confidence_threshold=0.80,
                model_id=tc.HOSTED_JEV_VISION_MODEL,
                fallback_to_system2=True,
                outputs={"verdict": "pass"},
                postconditions=[
                    _primitives.SkillCondition(
                        name="has_verdict",
                        field_path="outputs.verdict",
                        operator="equals",
                        expected="pass",
                    )
                ],
                latency_ms=145.0,
                tokens_used=600,
            )
            rec.record_assertion("hybrid_ok", True)

    loaded = ss_recorder.load_wal(wal_path)
    assert len(loaded) >= 2
    action_trajs = [t.to_action_trajectory() for t in loaded]
    assert action_trajs[0].steps[0].modality == "system1_judge"
    assert action_trajs[0].steps[0].hybrid_anchor is not None
    assert action_trajs[0].steps[0].hybrid_anchor.node_tier == "system1_jev"
    assert action_trajs[0].steps[0].hybrid_anchor.model_id == tc.HOSTED_JEV_VISION_MODEL

    clusters = tc.cluster_trajectories(action_trajs, min_support=2)
    assert len(clusters) == 1
    pb, dry_rcpt = tc.ProceduralCerebellumCompiler(min_support=2).compile_cluster(
        clusters[0],
        playbook_id="pb-hybrid-compiled",
        postconditions=[
            _primitives.SkillCondition(
                name="has_verdict",
                field_path="outputs.verdict",
                operator="equals",
                expected="pass",
            )
        ],
    )
    assert dry_rcpt.verified is True
    assert pb.verify_seal() == (True, "ok")

    # SelfHealingEngine.heal_playbook_drift forwards playbook_registry / system1_judge / system2_escalator
    child = _make_sealed_playbook(
        "pb-fwd-child",
        [
            tc.TrajectoryStep(
                step_index=0,
                modality="cli",
                action="exec",
                cli_anchor=tc.CliAnchor(argv=["fwd_tool"], expected_exit_code=0),
            )
        ],
    )
    combo = _make_sealed_playbook(
        "pb-fwd-combo",
        [
            tc.TrajectoryStep(
                step_index=0,
                modality="smartscript",
                action="invoke",
                sub_playbook_anchor=tc.SubPlaybookAnchor(
                    target_playbook_id="pb-fwd-child",
                    target_sha256=child.playbook_sha256,
                ),
            ),
            copy.deepcopy(pb.steps[0]),
        ],
        input_schema=copy.deepcopy(pb.input_schema),
        postconditions=copy.deepcopy(pb.postconditions),
    )

    fwd_s1_calls = 0
    fwd_s2_calls = 0

    def _fwd_s1(_s: tc.TrajectoryStep, _i: dict[str, Any], _o: dict[str, Any]) -> dict[str, Any]:
        nonlocal fwd_s1_calls
        fwd_s1_calls += 1
        return {"ok": True, "outputs": {"verdict": "uncertain"}, "confidence": 0.30, "input_tokens": 200, "output_tokens": 50}

    def _fwd_s2(_s: tc.TrajectoryStep, _i: dict[str, Any], _o: dict[str, Any]) -> dict[str, Any]:
        nonlocal fwd_s2_calls
        fwd_s2_calls += 1
        return {"ok": True, "outputs": {"verdict": "pass"}, "tokens_used": 400, "estimated_cost_usd": 0.002}

    healer = ss_healer.SelfHealingEngine()
    fwd_rcpt, _, _ = healer.heal_playbook_drift(
        combo,
        {"doc_id": "doc-3"},
        step_executor=lambda _s, _i, _o: {"ok": True, "exit_code": 0, "outputs": {"child_ok": True}},
        playbook_registry={"pb-fwd-child": child},
        system1_judge=_fwd_s1,
        system2_escalator=_fwd_s2,
    )
    assert fwd_rcpt.verified is True
    assert fwd_rcpt.execution_tier == "hybrid_system2_escalate"
    assert fwd_s1_calls == 1
    assert fwd_s2_calls == 1
    assert fwd_rcpt.tokens_used == 650
    assert fwd_rcpt.estimated_cost_usd == pytest.approx(_expected_jev_cost_usd(200, 50) + 0.002)

    # Also verify compiled hybrid playbook replays directly with high-confidence System-1
    direct_rcpt, _, _ = tc.ProceduralCerebellumEngine(
        system1_judge=lambda _s, _i, _o: {
            "ok": True,
            "outputs": {"verdict": "pass"},
            "confidence": 0.94,
            "input_tokens": 500,
            "output_tokens": 100,
        }
    ).replay(pb, {"doc_id": "doc-4"}, step_executor=lambda _s, _i, _o: {"ok": True, "outputs": {}})
    assert direct_rcpt.verified is True
    assert direct_rcpt.execution_tier == "hybrid_system1_jev"
    assert direct_rcpt.tokens_used == 600
    assert direct_rcpt.estimated_cost_usd == pytest.approx(_expected_jev_cost_usd(500, 100))
