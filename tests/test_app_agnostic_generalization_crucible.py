"""Behavioral tests for the Universal App-Agnostic Generalization Crucible & CLI."""

from __future__ import annotations

import inspect
import json
from dataclasses import replace
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands
from fractalpus.ghost_hands.aimd_governor import HostTelemetry
from fractalpus.ghost_hands.crucibles import (
    app_agnostic_generalization_crucible as crucible_mod,
)
from fractalpus.ghost_hands.crucibles.app_agnostic_generalization_crucible import (
    AppAgnosticCrucibleConfig,
    audit_source_for_overfitting,
    compute_dynamic_eval_concurrency,
    generate_unseen_gui_layouts,
    run_app_agnostic_generalization_crucible,
)


def test_unseen_gui_generalization_and_dynamic_coordinate_adaptation() -> None:
    """Randomized unseen GUIs across DPI, themes, and geometry generalize with 100% pass rate."""
    cfg = AppAgnosticCrucibleConfig(task_count=10, seed=4242, output_path=None)
    receipt = run_app_agnostic_generalization_crucible(cfg)

    assert receipt.passed is True
    assert receipt.tasks_evaluated == 10
    assert receipt.tasks_passed == 10
    assert receipt.generalization_pass_rate == 1.0
    assert receipt.landmark_graph_hits == 10
    assert receipt.canon_law_1_purity_passed is True
    assert receipt.anti_overfitting_gate.passed is True
    assert receipt.self_correction_recoveries > 0

    themes_seen = {r.theme for r in receipt.task_results}
    dpis_seen = {r.dpi_scale for r in receipt.task_results}
    assert len(themes_seen) >= 4
    assert len(dpis_seen) >= 4
    assert any(r.modal_recovered for r in receipt.task_results)
    assert any(r.drift_regrounded for r in receipt.task_results)

    # Verify dynamic coordinate adaptation when window geometry & DPI change on the same layout.
    base_layout = generate_unseen_gui_layouts(1, seed=777)[0]
    shifted_layout = replace(
        base_layout,
        dpi_scale=2.0 if base_layout.dpi_scale != 2.0 else 1.25,
        window_rect=(
            base_layout.window_rect[0] + 240,
            base_layout.window_rect[1] + 150,
            base_layout.window_rect[2] + 320,
            base_layout.window_rect[3] + 180,
        ),
        drifted_window_rect=None,
    )
    r_base = run_app_agnostic_generalization_crucible(
        AppAgnosticCrucibleConfig(task_count=1, output_path=None),
        layouts=[base_layout],
    )
    r_shifted = run_app_agnostic_generalization_crucible(
        AppAgnosticCrucibleConfig(task_count=1, output_path=None),
        layouts=[shifted_layout],
    )
    assert r_base.passed and r_shifted.passed
    assert r_base.task_results[0].actuated_center_px != r_shifted.task_results[0].actuated_center_px
    assert r_shifted.task_results[0].grounding_error_px <= 1.0


def test_static_anti_overfitting_gate_catches_violations_and_passes_crucible() -> None:
    """Static gate rejects coordinate tables, app branching, Canon Law 1 bypasses, and caps."""
    coord_table_src = 'COORDS = {"blender": (420, 180)}\n'
    rep_coords = audit_source_for_overfitting(coord_table_src, target="coords.py")
    assert rep_coords.passed is False
    assert any(f.code == "HARDCODED_COORDINATE_TABLE" for f in rep_coords.findings)

    branch_src = 'def act(app_name):\n    if app_name == "blender":\n        return True\n'
    rep_branch = audit_source_for_overfitting(branch_src, target="branch.py")
    assert rep_branch.passed is False
    assert any(f.code == "APP_NAME_BRANCHING_OVERFIT" for f in rep_branch.findings)

    canon_samples = [
        ("import bpy\n", "CANON_LAW_1_BPY"),
        ("msg = WM_SETTEXT\n", "CANON_LAW_1_WM_SETTEXT"),
        ('cdp.send("Runtime.evaluate", expr="1+1")\n', "CANON_LAW_1_CDP_EVAL"),
        ('cmd = "reaper -renderproject song.rpp"\n', "CANON_LAW_1_REAPER_RENDER"),
    ]
    for snippet, expected_code in canon_samples:
        rep = audit_source_for_overfitting(snippet, target="canon.py")
        assert rep.passed is False
        assert any(f.code == expected_code for f in rep.findings), (snippet, rep.findings)

    cap_src = "HARD_CAP_WORKERS = 4\n"
    rep_cap = audit_source_for_overfitting(cap_src, target="cap.py")
    assert rep_cap.passed is False
    assert any(f.code == "INVENTED_CAP" for f in rep_cap.findings)

    crucible_path = Path(inspect.getfile(crucible_mod))
    rep_self = audit_source_for_overfitting(
        crucible_path.read_text(encoding="utf-8"),
        target=crucible_path.name,
    )
    assert rep_self.passed is True
    assert rep_self.findings == ()


def test_dynamic_os_headroom_concurrency_scales_and_backs_off() -> None:
    """Concurrency scales with healthy OS headroom and backs off under CPU/RAM pressure."""
    healthy = HostTelemetry(
        timestamp=1000.0,
        free_ram_mb=16384.0,
        total_ram_mb=32768.0,
        cpu_percent=18.0,
        source="synthetic_healthy",
    )
    stressed_cpu = HostTelemetry(
        timestamp=1001.0,
        free_ram_mb=16384.0,
        total_ram_mb=32768.0,
        cpu_percent=96.5,
        source="synthetic_high_cpu",
    )
    stressed_ram = HostTelemetry(
        timestamp=1002.0,
        free_ram_mb=180.0,
        total_ram_mb=16384.0,
        cpu_percent=22.0,
        source="synthetic_low_ram",
    )

    plan_healthy = compute_dynamic_eval_concurrency(16, telemetry_probe=lambda: healthy)
    plan_cpu = compute_dynamic_eval_concurrency(16, telemetry_probe=lambda: stressed_cpu)
    plan_ram = compute_dynamic_eval_concurrency(16, telemetry_probe=lambda: stressed_ram)

    assert plan_healthy.backpressure_triggered is False
    assert plan_healthy.admitted_workers >= 1

    assert plan_cpu.backpressure_triggered is True
    assert plan_cpu.aimd_action == "backoff"
    assert plan_cpu.admitted_workers <= plan_healthy.admitted_workers

    assert plan_ram.backpressure_triggered is True
    assert plan_ram.aimd_action == "backoff"
    assert plan_ram.admitted_workers == 1


def test_cli_discovery_and_gh_app_agnostic_entrypoints(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Live fractalpus.commands discovery runs gh-app-agnostic crucible and --audit-file."""
    commands = discover_commands()
    assert "gh-app-agnostic" in commands
    spec = commands["gh-app-agnostic"]
    assert spec.dispatch is not None

    rc = spec.dispatch(["--tasks", "6", "--no-write", "--json"])
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out)
    assert payload["receipt_kind"] == "app_agnostic_generalization_crucible"
    assert payload["tasks_evaluated"] == 6
    assert payload["tasks_passed"] == 6
    assert payload["passed"] is True

    clean_file = tmp_path / "clean_agent.py"
    clean_file.write_text("def compute(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    rc_clean = spec.dispatch(["--audit-file", str(clean_file), "--json"])
    out_clean = json.loads(capsys.readouterr().out)
    assert rc_clean == 0
    assert out_clean["passed"] is True

    bad_file = tmp_path / "overfit_agent.py"
    bad_file.write_text('COORDS = {"blender": (420, 180)}\n', encoding="utf-8")
    rc_bad = spec.dispatch(["--audit-file", str(bad_file), "--json"])
    out_bad = json.loads(capsys.readouterr().out)
    assert rc_bad == 1
    assert out_bad["passed"] is False
    assert out_bad["finding_count"] >= 1
