"""Behavioral tests for ``fractalpus.ghost_hands.live_cross_app_runner`` and
``fractalpus.commands.gh_cross_app_run_cmd``.

Covers all 6 required areas:
1. Multi-step workflow DAG spanning parallel isolated Chrome profile seats +
   arbitrary desktop HWNDs with dependency ordering, concurrent wave execution,
   and cycle / missing-dep rejection.
2. Headroom-governed seat scaling across varying OS RAM/CPU/GPU telemetry.
3. Zero app-specific coordinate tables: normalized [0.0, 1.0] landmark + live
   WindowBounds projection across positions/sizes/DPI scales, rejecting
   hardcoded pixel tables.
4. Fail-closed Canon Law 1 rejection of banned backends, banned shortcuts, and
   teleporting/non-monotonic trajectories (exit code 3), plus valid SHA-256
   receipt chains verified by ``audit_capture_bundle(..., strict=True)``.
5. Honesty Ladder (``unit_verified`` vs ``live_verified``) and Hard Privacy Rail
   (rejects tracked repo paths, allows ``.ops/captures/`` and external ``tmp_path``).
6. Live CLI command cell invocation (``register_parser`` + ``cmd_gh_cross_app_run``)
   with ``--workflow``, ``--plan-only``, ``--json``, and purity-violation exit code 3.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import threading
import time
from pathlib import Path

import pytest

from fractalpus.commands.gh_cross_app_run_cmd import (
    COMMAND_SPEC,
    cmd_gh_cross_app_run,
    register_parser,
)
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityViolation,
)
from fractalpus.ghost_hands.live_cross_app_runner import (
    CrossAppStep,
    CrossAppWorkflow,
    HardwareActionSpec,
    SemanticTargetDescriptor,
    StepExecutionResult,
    WindowBounds,
    load_workflow_from_json,
    plan_cross_app_seats,
    resolve_target_point,
    run_cross_app_workflow,
    validate_receipt_output_dir,
    validate_step_purity,
    validate_workflow_dag,
    verify_cross_app_receipt_chain,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError
from fractalpus.ghost_hands.purity_auditor import audit_capture_bundle
from fractalpus.ghost_hands.seat_autoscaler import GpuTelemetry, SeatHostTelemetry


def _make_step(
    step_id: str,
    *,
    kind: str = "chrome_profile",
    seat_id: str | None = None,
    depends_on: tuple[str, ...] = (),
    backend: str = "win32_sendinput",
    action: str = "mouse_click",
    params: dict | None = None,
    trajectory: tuple[dict, ...] = (),
    metadata: dict | None = None,
    norm_x: float = 0.5,
    norm_y: float = 0.5,
    norm_w: float = 0.0,
    norm_h: float = 0.0,
    window_bounds: WindowBounds | None = None,
) -> CrossAppStep:
    return CrossAppStep(
        step_id=step_id,
        kind=kind,
        seat_id=seat_id or f"seat-{step_id}",
        target=SemanticTargetDescriptor(
            role="button",
            name=f"target-{step_id}",
            norm_x=norm_x,
            norm_y=norm_y,
            norm_w=norm_w,
            norm_h=norm_h,
        ),
        action=HardwareActionSpec(
            action=action,
            backend=backend,
            params=dict(params or {}),
            trajectory=trajectory,
        ),
        depends_on=depends_on,
        profile_id=f"profile-{step_id}" if kind == "chrome_profile" else None,
        hwnd=0x1001 if kind == "desktop_hwnd" else None,
        window_bounds=window_bounds or WindowBounds(x=100, y=50, width=1280, height=720, dpi_scale=1.0),
        metadata=dict(metadata or {}),
    )


def _telemetry(
    *,
    available_ram_gb: float,
    total_ram_gb: float,
    cpu_count: int,
    cpu_util_pct: float,
    vram_free_mb: float,
    vram_total_mb: float,
    gpu_util_pct: float,
) -> SeatHostTelemetry:
    return SeatHostTelemetry(
        free_ram_mb=available_ram_gb * 1024.0,
        total_ram_mb=total_ram_gb * 1024.0,
        cpu_cores=cpu_count,
        cpu_percent=cpu_util_pct,
        gpu=GpuTelemetry(
            cuda_available=True,
            gpu_probe_status="ok",
            free_vram_mb=vram_free_mb,
            total_vram_mb=vram_total_mb,
            gpu_temp_c=55.0,
            gpu_count=1,
        ),
        timestamp=time.time(),
        source="unit_test",
    )


def _valid_trajectory(start_x: float = 100.0, start_y: float = 100.0) -> list[dict]:
    return [
        {"x": start_x, "y": start_y, "timestamp_ms": 0.0, "action": "mouse_move", "backend": "win32_sendinput"},
        {"x": start_x + 10.0, "y": start_y + 5.0, "timestamp_ms": 20.0, "action": "mouse_move", "backend": "win32_sendinput"},
        {"x": start_x + 20.0, "y": start_y + 10.0, "timestamp_ms": 40.0, "action": "mouse_click", "backend": "win32_sendinput"},
    ]


# ---------------------------------------------------------------------------
# 1. Multi-step DAG: parallel Chrome + desktop HWND waves, cycles & missing deps
# ---------------------------------------------------------------------------

def test_dag_waves_mixed_chrome_and_desktop_hwnd() -> None:
    wf = CrossAppWorkflow(
        workflow_id="wf-mixed",
        steps=(
            _make_step("chrome-a", kind="chrome_profile"),
            _make_step("chrome-b", kind="chrome_profile"),
            _make_step("hwnd-1", kind="desktop_hwnd", depends_on=("chrome-a", "chrome-b")),
            _make_step("hwnd-2", kind="desktop_hwnd", depends_on=("hwnd-1",)),
        ),
    )
    waves = validate_workflow_dag(wf)
    assert len(waves) == 3
    assert set(waves[0]) == {"chrome-a", "chrome-b"}
    assert waves[1] == ("hwnd-1",)
    assert waves[2] == ("hwnd-2",)


def test_dag_rejects_cycle_and_missing_dependency() -> None:
    cycle_wf = CrossAppWorkflow(
        workflow_id="wf-cycle",
        steps=(
            _make_step("a", depends_on=("b",)),
            _make_step("b", depends_on=("a",)),
        ),
    )
    with pytest.raises(ValueError, match="(?i)cycle"):
        validate_workflow_dag(cycle_wf)

    missing_wf = CrossAppWorkflow(
        workflow_id="wf-missing",
        steps=(_make_step("a", depends_on=("does-not-exist",)),),
    )
    with pytest.raises(ValueError, match="(?i)missing|unknown|depend"):
        validate_workflow_dag(missing_wf)


def test_concurrent_wave_execution_respects_dependencies(tmp_path: Path) -> None:
    wf = CrossAppWorkflow(
        workflow_id="wf-concurrent",
        steps=(
            _make_step("c1", kind="chrome_profile"),
            _make_step("c2", kind="chrome_profile"),
            _make_step("d1", kind="desktop_hwnd", depends_on=("c1", "c2")),
        ),
    )
    order_lock = threading.Lock()
    events: list[tuple[str, str, float]] = []

    def executor(step: CrossAppStep, point: tuple[float, float]) -> dict:
        with order_lock:
            events.append((step.step_id, "start", time.monotonic()))
        if step.step_id in ("c1", "c2"):
            time.sleep(0.03)
        with order_lock:
            events.append((step.step_id, "end", time.monotonic()))
        pre = hashlib.sha256(f"pre-{step.step_id}".encode()).hexdigest()
        post = hashlib.sha256(f"post-{step.step_id}".encode()).hexdigest()
        return StepExecutionResult(
            step_id=step.step_id,
            seat_id=step.seat_id,
            kind=step.kind,
            ok=True,
            resolved_point=point,
            hardware_events=_valid_trajectory(point[0], point[1]),
            pixel_delta=12.5,
            pre_capture_sha256=pre,
            post_capture_sha256=post,
            shortcut_bypass_detected=False,
        )

    high_headroom = _telemetry(
        available_ram_gb=64.0,
        total_ram_gb=96.0,
        cpu_count=16,
        cpu_util_pct=10.0,
        vram_free_mb=16000.0,
        vram_total_mb=24000.0,
        gpu_util_pct=10.0,
    )
    result = run_cross_app_workflow(
        wf,
        captures_dir=tmp_path,
        telemetry_probe=lambda: high_headroom,
        executor=executor,
        live_os_evidence=False,
    )
    assert result.ok is True
    assert result.exit_code == 0
    end_c1 = next(t for s, k, t in events if s == "c1" and k == "end")
    end_c2 = next(t for s, k, t in events if s == "c2" and k == "end")
    start_d1 = next(t for s, k, t in events if s == "d1" and k == "start")
    assert start_d1 >= max(end_c1, end_c2)


# ---------------------------------------------------------------------------
# 2. Headroom-governed seat scaling across varying OS RAM/CPU/GPU telemetry
# ---------------------------------------------------------------------------

def test_headroom_governed_seat_scaling_no_artificial_ceiling() -> None:
    wf = CrossAppWorkflow(
        workflow_id="wf-scale",
        steps=(_make_step("s1"), _make_step("s2")),
    )
    tight = _telemetry(
        available_ram_gb=1.5,
        total_ram_gb=16.0,
        cpu_count=4,
        cpu_util_pct=92.0,
        vram_free_mb=512.0,
        vram_total_mb=8192.0,
        gpu_util_pct=95.0,
    )
    medium = _telemetry(
        available_ram_gb=16.0,
        total_ram_gb=32.0,
        cpu_count=8,
        cpu_util_pct=25.0,
        vram_free_mb=6000.0,
        vram_total_mb=8192.0,
        gpu_util_pct=20.0,
    )
    massive = _telemetry(
        available_ram_gb=256.0,
        total_ram_gb=512.0,
        cpu_count=64,
        cpu_util_pct=5.0,
        vram_free_mb=48000.0,
        vram_total_mb=80000.0,
        gpu_util_pct=5.0,
    )

    plan_tight = plan_cross_app_seats(wf, telemetry_probe=lambda: tight, seat_profile="mixed")
    plan_medium = plan_cross_app_seats(wf, telemetry_probe=lambda: medium, seat_profile="mixed")
    plan_massive = plan_cross_app_seats(wf, telemetry_probe=lambda: massive, seat_profile="mixed")

    assert plan_tight.allowed_concurrent_seats <= plan_medium.allowed_concurrent_seats
    assert plan_medium.allowed_concurrent_seats < plan_massive.allowed_concurrent_seats
    assert plan_massive.allowed_concurrent_seats > 16
    assert plan_tight.canon_law_1_valid is True


# ---------------------------------------------------------------------------
# 3. Zero app-specific coordinate tables & DPI-aware normalized projection
# ---------------------------------------------------------------------------

def test_normalized_projection_adapts_to_bounds_and_dpi() -> None:
    target = SemanticTargetDescriptor(role="button", name="Submit", norm_x=0.25, norm_y=0.5)
    p1 = resolve_target_point(target, WindowBounds(x=0, y=0, width=1000, height=800, dpi_scale=1.0))
    p2 = resolve_target_point(target, WindowBounds(x=200, y=100, width=1000, height=800, dpi_scale=1.0))
    p3 = resolve_target_point(target, WindowBounds(x=0, y=0, width=1000, height=800, dpi_scale=2.0))

    assert p1 == (250.0, 400.0)
    assert p2 == (450.0, 500.0)
    assert p3 == (500.0, 800.0)


@pytest.mark.parametrize("bad_key", ["pixel_table", "hardcoded_coords"])
def test_rejects_hardcoded_pixel_table_keys(bad_key: str) -> None:
    step = _make_step("bad-coords", metadata={bad_key: {"btn": [100, 200]}})
    with pytest.raises(InputPurityViolation) as exc_info:
        validate_step_purity(step)
    assert exc_info.value.verdict.exit_code == INPUT_PURITY_EXIT_CODE


# ---------------------------------------------------------------------------
# 4. Fail-closed Canon Law 1 rejection & SHA-256 receipt chain verification
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("banned_backend", ["cdp", "wm_settext", "bpy", "osc", "rpc", "mock", "synthetic"])
def test_rejects_banned_backends(banned_backend: str) -> None:
    step = _make_step("bad-backend", backend=banned_backend)
    with pytest.raises(InputPurityViolation):
        validate_step_purity(step)


@pytest.mark.parametrize("shortcut", ["curl", "urllib", "Runtime.evaluate", "WM_SETTEXT"])
def test_rejects_banned_shortcut_strings(shortcut: str) -> None:
    step = _make_step("bad-shortcut", params={"note": f"use {shortcut} here"})
    with pytest.raises(InputPurityViolation):
        validate_step_purity(step)


def test_rejects_teleporting_and_non_monotonic_trajectories() -> None:
    teleport = _make_step(
        "teleport",
        trajectory=(
            {"x": 0, "y": 0, "timestamp_ms": 0},
            {"x": 1500, "y": 1500, "timestamp_ms": 10},
        ),
    )
    with pytest.raises(InputPurityViolation):
        validate_step_purity(teleport)

    non_mono = _make_step(
        "non-mono",
        trajectory=(
            {"x": 10, "y": 10, "timestamp_ms": 50},
            {"x": 12, "y": 12, "timestamp_ms": 40},
        ),
    )
    with pytest.raises(InputPurityViolation):
        validate_step_purity(non_mono)


def test_receipt_chain_passes_strict_audit_capture_bundle(tmp_path: Path) -> None:
    wf = CrossAppWorkflow(
        workflow_id="wf-receipts",
        steps=(
            _make_step("r1", kind="chrome_profile"),
            _make_step("r2", kind="desktop_hwnd", depends_on=("r1",)),
        ),
    )
    result = run_cross_app_workflow(wf, captures_dir=tmp_path)
    assert result.ok is True
    assert result.chain_verified is True
    assert result.receipt_path is not None
    receipt_path = Path(result.receipt_path)
    assert receipt_path.is_file()

    assert verify_cross_app_receipt_chain(result.receipt_chain, receipt_path=receipt_path) is True
    audit = audit_capture_bundle(receipt_path, strict=True)
    assert audit.ok is True


# ---------------------------------------------------------------------------
# 5. Honesty Ladder & Hard Privacy Rail
# ---------------------------------------------------------------------------

def test_honesty_ladder_never_falsely_live_verified(tmp_path: Path) -> None:
    wf = CrossAppWorkflow(workflow_id="wf-honesty", steps=(_make_step("h1"),))
    unit_res = run_cross_app_workflow(wf, captures_dir=tmp_path, live_os_evidence=False)
    assert unit_res.verification_level == "unit_verified"

    # Even if live_os_evidence=True, without a live executor it stays unit_verified
    no_exec_res = run_cross_app_workflow(wf, captures_dir=tmp_path, live_os_evidence=True, executor=None)
    assert no_exec_res.verification_level == "unit_verified"


def test_privacy_rail_rejects_tracked_repo_path_and_allows_ops_captures_and_tmp(tmp_path: Path) -> None:
    # External tmp_path outside git repo is allowed
    assert validate_receipt_output_dir(tmp_path).resolve() == tmp_path.resolve()

    repo_root = Path(__file__).resolve().parent.parent
    # .ops/captures inside repo is allowed
    ops_captures = repo_root / ".ops" / "captures"
    assert validate_receipt_output_dir(ops_captures).resolve() == ops_captures.resolve()

    # Tracked repo path outside .ops/captures is rejected
    with pytest.raises(PrivatePathViolationError):
        validate_receipt_output_dir(repo_root / "docs")


# ---------------------------------------------------------------------------
# 6. Live CLI command cell invocation (ORGAN_WIRING_GATE Rule 3)
# ---------------------------------------------------------------------------

def test_cli_command_cell_plan_only_and_purity_exit_code_3(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert COMMAND_SPEC.name == "gh-cross-app-run"
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_parser(subparsers)

    valid_wf_path = tmp_path / "valid_wf.json"
    valid_wf = CrossAppWorkflow(workflow_id="wf-cli-ok", steps=(_make_step("s1"),))
    valid_wf_path.write_text(json.dumps(valid_wf.to_dict()), encoding="utf-8")
    loaded = load_workflow_from_json(valid_wf_path)
    assert loaded.workflow_id == "wf-cli-ok"

    args = parser.parse_args(["gh-cross-app-run", "--workflow", str(valid_wf_path), "--plan-only", "--json"])
    rc = cmd_gh_cross_app_run(args)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["workflow_id"] == "wf-cli-ok"
    assert out["canon_law_1_valid"] is True

    bad_wf_path = tmp_path / "bad_wf.json"
    bad_wf = CrossAppWorkflow(workflow_id="wf-cli-bad", steps=(_make_step("b1", backend="cdp"),))
    bad_wf_path.write_text(json.dumps(bad_wf.to_dict()), encoding="utf-8")
    bad_args = parser.parse_args(["gh-cross-app-run", "--workflow", str(bad_wf_path), "--plan-only", "--json"])
    bad_rc = cmd_gh_cross_app_run(bad_args)
    assert bad_rc == INPUT_PURITY_EXIT_CODE
    bad_out = json.loads(capsys.readouterr().out)
    assert bad_out["ok"] is False
    assert bad_out["exit_code"] == INPUT_PURITY_EXIT_CODE


def test_live_commands_registry_discovers_and_executes_gh_cross_app_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from fractalpus.commands import discover_commands, register_all_commands

    discovered = discover_commands()
    assert "gh-cross-app-run" in discovered

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    registered = register_all_commands(subparsers)
    assert "gh-cross-app-run" in registered

    wf_path = tmp_path / "registry_wf.json"
    wf = CrossAppWorkflow(workflow_id="wf-registry-live", steps=(_make_step("s1"),))
    wf_path.write_text(json.dumps(wf.to_dict()), encoding="utf-8")

    args = parser.parse_args(["gh-cross-app-run", "--workflow", str(wf_path), "--plan-only", "--json"])
    rc = args.func(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["workflow_id"] == "wf-registry-live"
    assert payload["canon_law_1_valid"] is True
    assert payload["allowed_concurrent_seats"] >= 1
    assert payload["wave_count"] == 1
