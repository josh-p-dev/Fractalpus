"""GQ-3 #9165 (Epic #9159) strangler-fig extraction tests for:
- ``fractalpus/smartscripts/dag_executor.py`` -> ``fractalpus/strangler_cells/dag_executor_runtime_helpers.py``
- ``fractalpus/chaos/live_bus_fault_suite.py`` -> ``fractalpus/strangler_cells/bus_fault_suite_helpers.py``
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from fractalpus.chaos import live_bus_fault_suite as fault_suite
from fractalpus.smartscripts import dag_executor
from fractalpus.smartscripts._primitives import InputParamSpec
from fractalpus.strangler_cells import (
    bus_fault_suite_helpers,
    dag_executor_runtime_helpers,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _line_count(rel_path: str) -> int:
    return len((REPO_ROOT / rel_path).read_text(encoding="utf-8").splitlines())


def test_helper_cells_exist_and_under_800_loc() -> None:
    dag_cell_loc = _line_count("fractalpus/strangler_cells/dag_executor_runtime_helpers.py")
    bus_cell_loc = _line_count("fractalpus/strangler_cells/bus_fault_suite_helpers.py")
    assert 200 <= dag_cell_loc < 800, f"dag_executor_runtime_helpers.py LOC={dag_cell_loc}"
    assert 200 <= bus_cell_loc < 800, f"bus_fault_suite_helpers.py LOC={bus_cell_loc}"


def test_monoliths_measurably_shrank() -> None:
    dag_loc = _line_count("fractalpus/smartscripts/dag_executor.py")
    bus_loc = _line_count("fractalpus/chaos/live_bus_fault_suite.py")
    assert dag_loc <= 3692 - 250, f"dag_executor.py did not shrink enough: {dag_loc} (pre=3692)"
    assert bus_loc <= 2179 - 250, f"live_bus_fault_suite.py did not shrink enough: {bus_loc} (pre=2179)"


def test_helper_cells_have_no_circular_imports_in_fresh_process() -> None:
    code = (
        "import sys; "
        "import fractalpus.strangler_cells.dag_executor_runtime_helpers as d; "
        "import fractalpus.strangler_cells.bus_fault_suite_helpers as b; "
        "assert 'fractalpus.smartscripts.dag_executor' not in sys.modules; "
        "assert 'fractalpus.chaos.live_bus_fault_suite' not in sys.modules; "
        "assert hasattr(d, 'execute_step') and hasattr(b, 'ChaosHttpTransport')"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"


def test_strangler_cells_init_unmodified_vs_origin_main() -> None:
    proc = subprocess.run(
        ["git", "diff", "--name-only", "origin/main", "--", "fractalpus/strangler_cells/__init__.py"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == ""


def test_dag_executor_delegates_and_preserves_parity(tmp_path: Path) -> None:
    assert dag_executor.render_step_params is dag_executor_runtime_helpers.render_step_params
    assert dag_executor.execute_step is dag_executor_runtime_helpers.execute_step
    assert dag_executor.execute_step_once is dag_executor_runtime_helpers.execute_step_once
    assert dag_executor.validate_inputs is dag_executor_runtime_helpers.validate_inputs
    assert dag_executor.get_stats is dag_executor_runtime_helpers.get_stats
    assert dag_executor.shadow_verify_skill is dag_executor_runtime_helpers.shadow_verify_skill
    assert dag_executor.retire_skill is dag_executor_runtime_helpers.retire_skill
    assert dag_executor.get_skill_status is dag_executor_runtime_helpers.get_skill_status
    assert (
        dag_executor.verify_deterministic_replay
        is dag_executor_runtime_helpers.verify_deterministic_replay
    )
    assert (
        dag_executor.ensure_default_smartscript_packs_seeded
        is dag_executor_runtime_helpers.ensure_default_smartscript_packs_seeded
    )

    rendered = dag_executor.render_step_params(
        {"msg": "hello {{name}}", "deferred": "{{steps.0.outputs.val}}"},
        {"name": "world"},
        [],
        defer_unresolved_steps=True,
    )
    assert rendered == {"msg": "hello world", "deferred": "{{steps.0.outputs.val}}"}

    manifest = SimpleNamespace(
        input_schema=(InputParamSpec(name="name", param_type="str", required=True),),
        input_patterns={"name": r"^[a-z]+$"},
    )
    ok, effective, err = dag_executor.validate_inputs(manifest, {"name": "alpha"})
    assert ok is True
    assert effective == {"name": "alpha"}
    assert err == ""

    bad_ok, _, bad_err = dag_executor.validate_inputs(manifest, {"name": "123"})
    assert bad_ok is False
    assert "did not match pattern" in bad_err

    log_path = tmp_path / "receipts.jsonl"
    log_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "success": True,
                        "hit_or_miss": "hit",
                        "healed": False,
                        "fallback_to_system2": False,
                        "latency_ms": 10.0,
                        "tokens_used": 5,
                        "baseline_tokens_saved": 100,
                    }
                ),
                json.dumps({"execution_mode": "dry_run", "success": True}),
                "{corrupt-line",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    stats = dag_executor.get_stats(log_path)
    assert stats["total_runs"] == 1
    assert stats["system1_hits"] == 1
    assert stats["corrupt_lines"] == 1


def test_bus_fault_suite_delegates_and_preserves_parity(tmp_path: Path) -> None:
    assert fault_suite.ChaosScenarioReceipt is bus_fault_suite_helpers.ChaosScenarioReceipt
    assert fault_suite.ChaosSuiteReport is bus_fault_suite_helpers.ChaosSuiteReport
    assert fault_suite.ChaosHttpTransport is bus_fault_suite_helpers.ChaosHttpTransport
    assert fault_suite.verify_report_chain is bus_fault_suite_helpers.verify_report_chain
    assert fault_suite.render_markdown_report is bus_fault_suite_helpers.render_markdown_report
    assert fault_suite.heal_stale_git_index_lock is bus_fault_suite_helpers.heal_stale_git_index_lock
    assert fault_suite._is_pid_alive is bus_fault_suite_helpers.is_pid_alive

    receipt = fault_suite.ChaosScenarioReceipt(
        scenario_id="s1",
        fault_type="unit",
        injected_fault="none",
        recovery_action="noop",
        recovered=True,
        recovery_ms=1.5,
        invariants_preserved=["inv_a"],
        evidence_class="unit_test",
    ).with_hash()
    chain = bus_fault_suite_helpers.compute_chain_hash([receipt.to_dict()])
    report = fault_suite.ChaosSuiteReport(
        schema_version=fault_suite.SCHEMA_VERSION,
        timestamp_utc=bus_fault_suite_helpers.utc_now_iso(),
        sandbox_dir=str(tmp_path),
        passed=True,
        total_scenarios=1,
        recovered_count=1,
        failed_count=0,
        total_recovery_ms=1.5,
        receipts=[receipt],
        chain_sha256=chain,
    )
    assert fault_suite.verify_report_chain(report) is True
    md = fault_suite.render_markdown_report(report)
    assert "Axis D Live Chaos Fault-Injection Report" in md
    assert "`s1`" in md

    assert fault_suite._is_pid_alive(os.getpid()) is True
    assert fault_suite._is_pid_alive(-1) is False

    lock_path = tmp_path / "index.lock"
    lock_path.write_text(json.dumps({"pid": 99999999}), encoding="utf-8")
    old_mtime = time.time() - 3600
    os.utime(lock_path, (old_mtime, old_mtime))
    heal = fault_suite.heal_stale_git_index_lock(lock_path, stale_after_s=30.0)
    assert heal["healed"] is True
    assert heal["action"] == "reclaimed_stale_lock"
    assert not lock_path.exists()
