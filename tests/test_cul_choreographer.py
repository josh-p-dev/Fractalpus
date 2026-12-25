"""Behavioral tests for fractalpus.cul.choreographer."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from fractalpus.cul.choreographer import (
    ALLOWED_CAPTURE_JPEG_QUALITIES,
    HUMAN_HANDOFF_REQUIRED,
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
    ChoreographyLaneSpec,
    ChoreographyPlan,
    GhostTraceV2,
    MultiAppChoreographer,
    compute_dynamic_concurrency,
    read_private_artifact,
    validate_capture_spec,
    validate_native_executable_path,
    validate_private_dir,
    write_ghost_trace_v2,
    write_private_artifact,
)
from fractalpus.cul.errors import PermissionDeniedError
from fractalpus.cul.pool_scheduler import (
    SURFACE_BROWSER_TAB_GROUP,
    SURFACE_DESKTOP_HDESK,
    probe_live_host_headroom,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    ProceduralCerebellumCompiler,
)


def test_dag_ordering_and_sha256_private_artifact_handoff(tmp_path: Path) -> None:
    """DAG executes producer before consumer and verifies SHA-256 without clipboard."""
    order: list[str] = []
    received_payload: dict[str, object] = {}

    plan = ChoreographyPlan(
        plan_id="dag-handoff",
        lanes=(
            ChoreographyLaneSpec(
                lane_id="producer",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="app://local/editor",
                action="read_text",
                target="draft.txt",
                produces_artifact="handoff.json",
            ),
            ChoreographyLaneSpec(
                lane_id="consumer",
                surface_kind=SURFACE_BROWSER_TAB_GROUP,
                app_origin="https://example.test",
                action="read_text",
                target="#result",
                depends_on=("producer",),
                consumes_artifacts=("handoff.json",),
            ),
        ),
    )

    choreographer = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / ".ops" / "artifacts",
    )

    def producer_exec(lane: ChoreographyLaneSpec, consumed: dict[str, object]) -> dict[str, object]:
        order.append(lane.lane_id)
        return {"text": "verified-handoff", "seq": 42}

    def consumer_exec(lane: ChoreographyLaneSpec, consumed: dict[str, object]) -> dict[str, object]:
        order.append(lane.lane_id)
        received_payload.update(consumed)
        return {"ok": True, "seen": consumed["handoff.json"]}

    report = choreographer.run(
        plan,
        executors={"producer": producer_exec, "consumer": consumer_exec},
    )

    assert report.clipboard_used is False
    assert report.status == "SUCCEEDED"
    assert order == ["producer", "consumer"]
    assert received_payload["handoff.json"] == {"text": "verified-handoff", "seq": 42}

    meta = report.artifacts["handoff.json"]
    verified = read_private_artifact(
        tmp_path / ".ops" / "artifacts",
        "handoff.json",
        expected_sha256=meta["sha256"],
    )
    assert verified == {"text": "verified-handoff", "seq": 42}

    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        read_private_artifact(
            tmp_path / ".ops" / "artifacts",
            "handoff.json",
            expected_sha256="0" * 64,
        )


def test_parallel_independent_heterogeneous_lanes_barrier(tmp_path: Path) -> None:
    """Independent desktop_hdesk and browser_tab_group lanes run concurrently."""
    barrier = threading.Barrier(2, timeout=5.0)
    entered: list[str] = []
    lock = threading.Lock()

    plan = ChoreographyPlan(
        plan_id="parallel-lanes",
        lanes=(
            ChoreographyLaneSpec(
                lane_id="desktop_lane",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="app://local/calc",
                action="read_text",
                target="Calc",
            ),
            ChoreographyLaneSpec(
                lane_id="browser_lane",
                surface_kind=SURFACE_BROWSER_TAB_GROUP,
                app_origin="https://example.test",
                action="read_text",
                target="body",
            ),
        ),
    )

    choreographer = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / ".ops" / "artifacts",
    )

    def barrier_exec(lane: ChoreographyLaneSpec, consumed: dict[str, object]) -> dict[str, str]:
        with lock:
            entered.append(lane.lane_id)
        barrier.wait()
        return {"lane": lane.lane_id}

    report = choreographer.run(plan, default_executor=barrier_exec)

    assert report.status == "SUCCEEDED"
    assert set(entered) == {"desktop_lane", "browser_lane"}
    assert report.lane_results["desktop_lane"].status == "SUCCEEDED"
    assert report.lane_results["browser_lane"].status == "SUCCEEDED"


def test_tier_b_single_lane_pause_isolates_sibling_and_skips_dependent(
    tmp_path: Path,
) -> None:
    """Tier-B lane pauses with HUMAN_HANDOFF_REQUIRED; sibling succeeds; dependent skips."""
    ran: list[str] = []

    plan = ChoreographyPlan(
        plan_id="tier-b-pause",
        lanes=(
            ChoreographyLaneSpec(
                lane_id="tier_b_lane",
                surface_kind=SURFACE_BROWSER_TAB_GROUP,
                app_origin="https://shop.example.test",
                action="submit_payment",
                target="https://shop.example.test/checkout",
            ),
            ChoreographyLaneSpec(
                lane_id="dependent_lane",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="app://local/receipt",
                action="read_text",
                target="receipt.txt",
                depends_on=("tier_b_lane",),
            ),
            ChoreographyLaneSpec(
                lane_id="sibling_lane",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="app://local/notes",
                action="read_text",
                target="notes.txt",
            ),
        ),
    )

    choreographer = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / ".ops" / "artifacts",
    )

    def record_exec(lane: ChoreographyLaneSpec, consumed: dict[str, object]) -> dict[str, str]:
        ran.append(lane.lane_id)
        return {"ran": lane.lane_id}

    report = choreographer.run(plan, default_executor=record_exec)

    assert report.lane_results["tier_b_lane"].status == HUMAN_HANDOFF_REQUIRED
    assert report.lane_results["dependent_lane"].status == "SKIPPED"
    assert report.lane_results["sibling_lane"].status == "SUCCEEDED"
    assert ran == ["sibling_lane"]


def test_msix_and_symlink_executable_guard_fails_closed(tmp_path: Path) -> None:
    """MSIX/WindowsApps paths and symlinks/junctions are rejected fail-closed."""
    with pytest.raises(PermissionDeniedError):
        validate_native_executable_path(
            r"C:\Program Files\WindowsApps\Example.App_1.0\app.exe"
        )

    real_exe = tmp_path / "real_tool.exe"
    real_exe.write_bytes(b"MZ")
    assert validate_native_executable_path(real_exe) == real_exe.resolve()

    link_exe = tmp_path / "link_tool.exe"
    try:
        os.symlink(real_exe, link_exe)
    except OSError:
        pytest.skip("OS does not permit creating symlinks without elevation")

    with pytest.raises(PermissionDeniedError):
        validate_native_executable_path(link_exe)


def test_kill_switch_halts_fail_closed_with_zero_lane_execution(
    tmp_path: Path,
) -> None:
    """Engaged .ops/cul_kill_switch halts before executing any lane."""
    kill_switch = tmp_path / ".ops" / "cul_kill_switch"
    kill_switch.parent.mkdir(parents=True, exist_ok=True)
    kill_switch.write_text("STOP\n", encoding="utf-8")

    called = False

    def fail_if_called(lane: ChoreographyLaneSpec, consumed: dict[str, object]) -> None:
        nonlocal called
        called = True

    plan = ChoreographyPlan(
        plan_id="kill-switch-test",
        lanes=(
            ChoreographyLaneSpec(
                lane_id="only_lane",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="app://local/editor",
                action="read_text",
                target="file.txt",
            ),
        ),
    )

    choreographer = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / ".ops" / "artifacts",
        kill_switch_path=kill_switch,
    )
    report = choreographer.run(plan, default_executor=fail_if_called)

    assert report.status == "HALTED_KILL_SWITCH"
    assert report.kill_switch_engaged is True
    assert called is False
    assert report.lane_results == {}


def test_ghost_trace_v2_provenance_separation_and_compiler_integration() -> None:
    """Synthetic traces are rejected when require_live_provenance=True; live accepted."""
    compiler = ProceduralCerebellumCompiler(min_support=1)

    synthetic_trace = GhostTraceV2(
        trace_id="trace-synth",
        plan_id="plan-1",
        provenance=PROVENANCE_SYNTHETIC,
    )
    synthetic_trace.record_step(
        lane_id="desk",
        modality="desktop",
        action="invoke",
        target="Save",
    )

    with pytest.raises(ValueError, match="provenance"):
        synthetic_trace.export_for_cerebellum_compiler(
            compiler,
            require_live_provenance=True,
        )

    live_trace = GhostTraceV2(
        trace_id="trace-live",
        plan_id="plan-1",
        provenance=PROVENANCE_LIVE,
    )
    live_trace.record_step(
        lane_id="desk",
        modality="desktop",
        action="invoke",
        target="Save",
    )
    live_trace.record_step(
        lane_id="web",
        modality="browser",
        action="assert_dom",
        target="https://example.test/done",
        params={"selector": "#ok"},
    )

    trajectory = live_trace.export_for_cerebellum_compiler(
        compiler,
        require_live_provenance=True,
    )
    assert trajectory.provenance == PROVENANCE_LIVE
    assert trajectory.verified is True
    assert len(trajectory.steps) == 2

    compiled = compiler.compile_trajectories([trajectory])
    assert compiled is not None


def test_privacy_rail_and_jpeg_capture_policy(tmp_path: Path) -> None:
    """Privacy rail rejects tracked public dirs and bad format/quality; accepts private JPEG q75/q80."""
    for quality in ALLOWED_CAPTURE_JPEG_QUALITIES:
        resolved = validate_capture_spec(
            tmp_path / ".ops" / "captures",
            repo_root=tmp_path,
            fmt="jpeg",
            quality=quality,
        )
        assert resolved == (tmp_path / ".ops" / "captures").resolve()

    with pytest.raises(PermissionDeniedError):
        validate_capture_spec(
            tmp_path / "assets" / "captures",
            repo_root=tmp_path,
            fmt="jpeg",
            quality=80,
        )

    with pytest.raises(ValueError, match="JPEG"):
        validate_capture_spec(
            tmp_path / ".ops" / "captures",
            repo_root=tmp_path,
            fmt="png",
            quality=80,
        )

    with pytest.raises(ValueError, match="quality"):
        validate_capture_spec(
            tmp_path / ".ops" / "captures",
            repo_root=tmp_path,
            fmt="jpeg",
            quality=95,
        )


def test_dynamic_concurrency_reads_live_host_headroom() -> None:
    """Dynamic concurrency derives from live host headroom without hardcoded caps."""
    live = probe_live_host_headroom()
    result = compute_dynamic_concurrency(live)
    assert result["recommended_lanes"] >= 1
    assert result["headroom"] == live

    # High synthetic headroom scales freely without hitting MAX_DESKTOPS/MAX_TABS caps.
    huge = compute_dynamic_concurrency(
        {"cpu_count": 64, "ram_available_bytes": 64 * 1024 * 1024 * 1024}
    )
    assert huge["recommended_lanes"] == 64


def test_cli_verify_plan_json() -> None:
    """CLI self-probe exits 0 with valid JSON and honesty_label == 'unit_verified'."""
    repo_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cul.choreographer", "--verify-plan", "--json"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["honesty_label"] == "unit_verified"


def test_artifact_dir_privacy_rail_blocks_tracked_public_dirs(tmp_path: Path) -> None:
    """Hard privacy rail refuses artifact_dir inside tracked public dirs."""
    with pytest.raises(PermissionDeniedError):
        validate_private_dir(tmp_path / "docs" / "artifacts", repo_root=tmp_path)

    with pytest.raises(PermissionDeniedError):
        write_private_artifact(
            tmp_path / "fractalpus" / "artifacts",
            "leak.json",
            {"secret": "nope"},
            repo_root=tmp_path,
        )

    plan = ChoreographyPlan(
        plan_id="bad-artifact-dir",
        lanes=(
            ChoreographyLaneSpec(
                lane_id="only",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="app://local/editor",
                action="inspect",
            ),
        ),
    )
    choreographer = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / "tests" / "artifacts",
    )
    with pytest.raises(PermissionDeniedError):
        choreographer.run(plan)


def test_cli_modality_preserved_and_atomic_trace_writer(tmp_path: Path) -> None:
    """CLI lanes emit modality='cli' and write_ghost_trace_v2 round-trips cleanly."""
    plan = ChoreographyPlan(
        plan_id="cli-modality",
        provenance=PROVENANCE_LIVE,
        lanes=(
            ChoreographyLaneSpec(
                lane_id="cli_lane",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="cli://local/status",
                action="inspect",
                target="status",
            ),
            ChoreographyLaneSpec(
                lane_id="meta_cli_lane",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="app://local/tool",
                action="inspect",
                target="check",
                metadata={"modality": "cli"},
            ),
        ),
    )
    choreographer = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / ".ops" / "artifacts",
    )
    report = choreographer.run(plan)
    assert report.status == "SUCCEEDED"
    assert {step.modality for step in report.trace.steps} == {"cli"}

    trace_path = tmp_path / ".ops" / "ghost_trace_v2_live.json"
    meta = write_ghost_trace_v2(report.trace, trace_path, repo_root=tmp_path)
    assert meta["provenance"] == PROVENANCE_LIVE
    assert meta["step_count"] == 2
    loaded = GhostTraceV2.from_dict(json.loads(trace_path.read_text(encoding="utf-8")))
    traj = loaded.export_for_cerebellum_compiler(require_live_provenance=True)
    assert traj.provenance == PROVENANCE_LIVE
    assert len(traj.steps) == 2

    with pytest.raises(PermissionDeniedError):
        write_ghost_trace_v2(
            report.trace,
            tmp_path / "docs" / "ghost_trace.json",
            repo_root=tmp_path,
        )
