"""Behavioral & structural tests for SING-33C #9888 strangler-fig extraction.

Verifies the decomposition of ``fractalpus.self_host_dogfood`` into cohesive
cells under ``fractalpus.dogfood_cells``:
  - Facade LOC <= 900
  - 100% public & internal re-export identity parity
  - Zero circular imports (clean subprocess import of every cell + facade)
  - Real behavioral execution of extracted cells in unit-safe mode
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus import self_host_dogfood as shd
from fractalpus.dogfood_cells import (
    downstream_stages,
    gh_pool_and_rsi_stages,
    graveyard_and_cognitive,
    modality_skill_stage,
    tablets_and_evolution_stages,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FACADE_PATH = REPO_ROOT / "fractalpus" / "self_host_dogfood.py"

CELL_MODULES = (
    "fractalpus.dogfood_cells",
    "fractalpus.dogfood_cells.graveyard_and_cognitive",
    "fractalpus.dogfood_cells.modality_skill_stage",
    "fractalpus.dogfood_cells.tablets_and_evolution_stages",
    "fractalpus.dogfood_cells.gh_pool_and_rsi_stages",
    "fractalpus.dogfood_cells.downstream_stages",
)


def test_facade_loc_under_ceiling() -> None:
    line_count = len(FACADE_PATH.read_text(encoding="utf-8").splitlines())
    assert line_count <= 900, f"self_host_dogfood.py has {line_count} LOC (expected <= 900)"


def test_reexport_identity_parity() -> None:
    assert shd.seed_causal_graveyard is graveyard_and_cognitive.seed_causal_graveyard
    assert shd._parse_trace_line_to_record is graveyard_and_cognitive._parse_trace_line_to_record
    assert (
        shd._run_stage_cognitive_profiler_and_jit
        is graveyard_and_cognitive._run_stage_cognitive_profiler_and_jit
    )
    assert shd._run_stage_blackboard_graveyard is graveyard_and_cognitive._run_stage_blackboard_graveyard
    assert (
        shd._run_stage_modality_and_skill_compiler
        is modality_skill_stage._run_stage_modality_and_skill_compiler
    )
    assert shd._run_stage_federated_tablets is tablets_and_evolution_stages._run_stage_federated_tablets
    assert shd._run_stage_shadow_evolution is tablets_and_evolution_stages._run_stage_shadow_evolution
    assert shd._run_stage_gh_pool is gh_pool_and_rsi_stages._run_stage_gh_pool
    assert shd._run_stage_rsi_empirical_checks is gh_pool_and_rsi_stages._run_stage_rsi_empirical_checks
    assert shd._seed_onboarding_consumer_repo is downstream_stages._seed_onboarding_consumer_repo
    assert shd._evaluate_onboarding_payload is downstream_stages._evaluate_onboarding_payload
    assert shd._run_onboarding_probe_subprocess is downstream_stages._run_onboarding_probe_subprocess
    assert (
        shd.verify_downstream_onboarding_defaults
        is downstream_stages.verify_downstream_onboarding_defaults
    )
    assert shd._run_git_cmd is downstream_stages._run_git_cmd
    assert shd._create_sterile_dogfood_repo is downstream_stages._create_sterile_dogfood_repo
    assert (
        shd.verify_downstream_repo_mission_dogfood
        is downstream_stages.verify_downstream_repo_mission_dogfood
    )
    assert shd.run_dogfood is shd.run_self_host_dogfood_cycle


@pytest.mark.parametrize("module_name", CELL_MODULES)
def test_cell_imports_without_circular_facade_dependency(module_name: str) -> None:
    code = (
        "import importlib, sys; "
        f"mod = importlib.import_module({module_name!r}); "
        "assert mod is not None; "
        "assert 'fractalpus.self_host_dogfood' not in sys.modules, "
        f"'{module_name} imported fractalpus.self_host_dogfood at import time'"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_facade_imports_cleanly_in_fresh_subprocess() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            (
                "import fractalpus.self_host_dogfood as shd; "
                "assert callable(shd.run_self_host_dogfood_cycle); "
                "assert callable(shd.seed_causal_graveyard); "
                "assert callable(shd.verify_downstream_onboarding_defaults); "
                "assert callable(shd.verify_downstream_repo_mission_dogfood); "
                "assert callable(shd.main)"
            ),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_seed_graveyard_and_cognitive_stage_behavior(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops_cog"
    seed = graveyard_and_cognitive.seed_causal_graveyard(ops_dir)
    assert seed["active_scar_count"] >= seed["total_seed_scars"]
    assert Path(seed["index_path"]).is_file()

    # Re-seeding is idempotent (no new scars added)
    seed_again = graveyard_and_cognitive.seed_causal_graveyard(ops_dir)
    assert seed_again["newly_seeded_scars"] == 0

    parsed_hook = graveyard_and_cognitive._parse_trace_line_to_record(
        {
            "event_type": "tool_call",
            "tool_name": "pytest",
            "signature": "pytest:unit",
            "status": "ok",
            "duration_ms": 12.5,
        }
    )
    assert parsed_hook is not None
    assert parsed_hook.guard_result == "pass"
    assert graveyard_and_cognitive._parse_trace_line_to_record({"unrelated": 1}) is None

    cog_receipt = graveyard_and_cognitive._run_stage_cognitive_profiler_and_jit(
        REPO_ROOT, ops_dir, live_mode=False
    )
    assert cog_receipt.status == "ok"
    assert cog_receipt.unit_verified is True

    bb_receipt = graveyard_and_cognitive._run_stage_blackboard_graveyard(ops_dir, live_mode=False)
    assert bb_receipt.status == "ok"
    assert bb_receipt.unit_verified is True


def test_modality_tablets_evolution_gh_pool_and_rsi_stages_behavior(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops_stages"
    ops_dir.mkdir(parents=True, exist_ok=True)

    mod_receipt = modality_skill_stage._run_stage_modality_and_skill_compiler(
        REPO_ROOT, ops_dir, live_mode=False
    )
    assert mod_receipt.status == "ok"
    assert mod_receipt.metrics["compiled_skill_count"] >= 1

    tab_receipt = tablets_and_evolution_stages._run_stage_federated_tablets(
        ops_dir, live_mode=False
    )
    assert tab_receipt.status == "ok"
    assert tab_receipt.metrics["admitted_count"] == 3

    evo_receipt = tablets_and_evolution_stages._run_stage_shadow_evolution(
        ops_dir, live_mode=False
    )
    assert evo_receipt.status == "ok"
    assert evo_receipt.metrics["candidate_a_verdict"] == "promote"
    assert evo_receipt.metrics["candidate_b_verdict"] == "reject"

    gh_receipt = gh_pool_and_rsi_stages._run_stage_gh_pool(ops_dir, live_mode=False)
    assert gh_receipt.status == "ok"
    assert gh_receipt.metrics["fencing_check_passed"] is True
    assert gh_receipt.metrics["exclusive_contention_passed"] is True

    rsi_receipt = gh_pool_and_rsi_stages._run_stage_rsi_empirical_checks(
        REPO_ROOT, ops_dir, live_mode=False
    )
    assert rsi_receipt.status == "ok"
    assert rsi_receipt.metrics["warmup_fail_closed_ok"] is True
    assert rsi_receipt.metrics["ast_validation_ok"] is True


def test_downstream_onboarding_defaults_unit_mode(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops_onboard"
    receipt = downstream_stages.verify_downstream_onboarding_defaults(
        ops_dir,
        live_mode=False,
        repo_root=REPO_ROOT,
    )
    assert receipt.status == "ok", receipt.error
    assert receipt.unit_verified is True
    assert receipt.metrics["all_6_concurrency_keys_unlimited"] is True


def test_full_dogfood_cycle_and_cli_query_mode(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops_full"
    report = shd.run_self_host_dogfood_cycle(REPO_ROOT, ops_dir, live_mode=False)
    assert report.overall_status == "ok"
    assert report.unit_verified is True
    stage_ids = {s.engine_id for s in report.stages}
    assert {
        "cognitive_profiler_trace_jit",
        "blackboard_causal_graveyard",
        "modality_router_skill_compiler",
        "federated_tablets_verifier",
        "shadow_evolution_cycle",
        "gh_pool_host_verification",
    }.issubset(stage_ids)
    assert all(s.status == "ok" for s in report.stages)

    out_json = tmp_path / "advisories.json"
    exit_code = shd.main(
        [
            "--ops-dir",
            str(ops_dir),
            "--query-globs",
            "docs/**",
            "--query-tags",
            "pytest,docs",
            "--json-out",
            str(out_json),
        ]
    )
    assert exit_code == 0
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert "advisories" in payload
    assert len(payload["advisories"]) >= 1
