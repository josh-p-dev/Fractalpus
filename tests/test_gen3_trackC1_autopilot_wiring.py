"""Behavioral tests for Track C-1 Lane 3: autopilot/ticks/ & daemon_supervisor wiring."""

from __future__ import annotations

import json
import os
from pathlib import Path
import time

import pytest

from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
from fractalpus.autopilot.heartbeat_supervisor import DynamicResourceGovernor
from fractalpus.autopilot.ticks import (
    DEFAULT_CELL_BUDGET_SEC,
    DEFAULT_PACK_BUDGET_SEC,
    discover_autopilot_ticks,
    run_autopilot_ticks,
    validate_tick_spec,
)
from fractalpus.autopilot.ticks.cerebellum_tick import run_cerebellum_tick
from fractalpus.autopilot.ticks.rsi_cockpit_tick import run_rsi_cockpit_tick
from fractalpus.autopilot.ticks.speculative_tick import run_speculative_tick
from fractalpus.cerebellum import EvolutionLedger
from fractalpus.rsi_cockpit import append_wave_delta_jsonl, compute_wave_delta


def _healthy_governor(repo_dir: Path) -> DynamicResourceGovernor:
    return DynamicResourceGovernor(
        repo_root=repo_dir,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 10.0,
        worktree_probe=lambda: 1,
        clock=lambda: 1000.0,
    )


def test_discover_builtin_ticks() -> None:
    discovered = discover_autopilot_ticks()
    assert {"cerebellum", "rsi_cockpit", "speculative"}.issubset(discovered.keys())
    for name in ("cerebellum", "rsi_cockpit", "speculative"):
        spec = discovered[name]
        assert spec["name"] == name
        assert spec["cadence_sec"] > 0
        assert 0 < spec["budget_sec"] <= DEFAULT_CELL_BUDGET_SEC
        assert callable(spec["run"])


def test_discover_custom_dropin_tick(tmp_path: Path) -> None:
    tick_file = tmp_path / "alpha_custom_tick.py"
    tick_file.write_text(
        """
def run_alpha(repo_dir, context):
    return {"alpha": True, "repo": str(repo_dir.name)}

TICK_SPEC = {
    "name": "alpha_custom",
    "cadence_sec": 10.0,
    "budget_sec": 1.0,
    "run": run_alpha,
}
""",
        encoding="utf-8",
    )
    # Underscore modules must be ignored.
    (tmp_path / "_ignored.py").write_text(
        "TICK_SPEC = {'name': 'ignored', 'cadence_sec': 1.0, 'budget_sec': 1.0, 'run': lambda r, c: {}}\n",
        encoding="utf-8",
    )

    discovered = discover_autopilot_ticks(package_dir=tmp_path)
    assert "alpha_custom" in discovered
    assert "ignored" not in discovered

    result = run_autopilot_ticks(tmp_path, package_dir=tmp_path, force=True)
    assert result["status"] == "ok"
    assert result["ran_count"] == 1
    assert result["cells"]["alpha_custom"]["status"] == "ok"
    assert result["cells"]["alpha_custom"]["summary"]["alpha"] is True
    assert result["cells"]["alpha_custom"]["summary"]["repo"] == tmp_path.name


def test_validate_tick_spec_rejects_invalid_inputs() -> None:
    with pytest.raises(TypeError):
        validate_tick_spec("not-a-mapping")
    with pytest.raises(ValueError, match="missing required key"):
        validate_tick_spec({"name": "x"})
    with pytest.raises(ValueError, match="budget_sec"):
        validate_tick_spec(
            {"name": "x", "cadence_sec": 1.0, "budget_sec": 0.0, "run": lambda r, c: {}}
        )
    with pytest.raises(ValueError, match="cadence_sec"):
        validate_tick_spec(
            {"name": "x", "cadence_sec": True, "budget_sec": 1.0, "run": lambda r, c: {}}
        )
    with pytest.raises(ValueError, match="callable"):
        validate_tick_spec(
            {"name": "x", "cadence_sec": 1.0, "budget_sec": 1.0, "run": "nope"}
        )


def test_cerebellum_tick_uninitialized_and_seeded(tmp_path: Path) -> None:
    # Uninitialized repo: zero writes, no .ledger_key created.
    empty_res = run_cerebellum_tick(tmp_path, {"dry_run": False})
    assert empty_res["ledger_exists"] is False
    assert empty_res["status"] == "uninitialized"
    assert empty_res["entry_count"] == 0
    assert not (tmp_path / ".ops" / "cerebellum" / ".ledger_key").exists()

    # Seed ledger WITH key.
    ledger_path = tmp_path / ".ops" / "cerebellum" / "evolution_ledger.jsonl"
    key_path = tmp_path / ".ops" / "cerebellum" / ".ledger_key"
    ledger = EvolutionLedger(ledger_path, key_path=key_path)
    ledger.record("distilled", "pack-1", "1.0.0", {"note": "test"}, {"saved_ms": 25.0, "runs": 2})

    seeded_res = run_cerebellum_tick(tmp_path, {"dry_run": False})
    assert seeded_res["ledger_exists"] is True
    assert seeded_res["status"] == "active"
    assert seeded_res["entry_count"] == 1
    assert seeded_res["hmac_key_present"] is True
    assert seeded_res["chain_verified"] is True
    assert seeded_res["total_roi_saved_ms"] == 25.0

    # Removing .ledger_key must NOT cause run_cerebellum_tick to recreate it.
    key_path.unlink()
    no_key_res = run_cerebellum_tick(tmp_path, {"dry_run": False})
    assert no_key_res["ledger_exists"] is True
    assert no_key_res["status"] == "active"
    assert no_key_res["entry_count"] == 1
    assert no_key_res["hmac_key_present"] is False
    assert not key_path.exists()


def test_rsi_cockpit_tick_uninitialized_and_seeded(tmp_path: Path) -> None:
    empty_res = run_rsi_cockpit_tick(tmp_path, {"dry_run": False})
    assert empty_res["wave_deltas_exists"] is False
    assert empty_res["status"] == "uninitialized"
    assert empty_res["wave_count"] == 0

    wave_deltas_path = tmp_path / ".ops" / "rsi_cockpit" / "wave_deltas.jsonl"
    snapshot = {
        "wave_label": "wave-1",
        "metrics": {
            "pr_ci_p95_seconds": {"value": 95.0, "unit": "s", "status": "ok"},
            "autopilot_status": {"value": "ok", "unit": "", "status": "ok"},
        },
    }
    receipt = compute_wave_delta(snapshot, signing_key=b"test-secret-key")
    append_wave_delta_jsonl(receipt, wave_deltas_path)

    seeded_res = run_rsi_cockpit_tick(tmp_path, {"dry_run": False})
    assert seeded_res["wave_deltas_exists"] is True
    assert seeded_res["status"] == "active"
    assert seeded_res["wave_count"] == 1
    assert seeded_res["latest_wave_label"] == "wave-1"
    assert seeded_res["alarm_count"] >= 1
    assert "pr_ci_p95_seconds" in seeded_res["alarm_metrics"]


def test_speculative_tick_uninitialized_and_seeded(tmp_path: Path) -> None:
    empty_res = run_speculative_tick(tmp_path, {"dry_run": False})
    assert empty_res["lessons_exists"] is False
    assert empty_res["recent_lessons_count"] == 0
    assert empty_res["status"] == "uninitialized"

    lessons_path = tmp_path / ".ops" / "speculative" / "lessons.jsonl"
    lessons_path.parent.mkdir(parents=True, exist_ok=True)
    lessons_path.write_text(
        json.dumps({"lesson_type": "failure_scar", "summary": "avoid race"}) + "\n"
        + json.dumps({"lesson_type": "runner_up_insight", "summary": "smaller diff"}) + "\n",
        encoding="utf-8",
    )

    seeded_res = run_speculative_tick(tmp_path, {"dry_run": False})
    assert seeded_res["lessons_exists"] is True
    assert seeded_res["recent_lessons_count"] == 2
    assert seeded_res["status"] == "active"
    assert seeded_res["lessons_path"] == str(lessons_path)


def test_tick_runner_enforces_timeout_error_isolation_and_budget(tmp_path: Path) -> None:
    (tmp_path / "01_faulty.py").write_text(
        """
def run_faulty(repo_dir, context):
    raise RuntimeError("boom")

TICK_SPEC = {
    "name": "faulty",
    "cadence_sec": 0.0,
    "budget_sec": 1.0,
    "run": run_faulty,
}
""",
        encoding="utf-8",
    )
    (tmp_path / "02_slow.py").write_text(
        """
import time

def run_slow(repo_dir, context):
    time.sleep(2.5)
    return {"finished": True}

TICK_SPEC = {
    "name": "slow",
    "cadence_sec": 0.0,
    "budget_sec": 0.15,
    "run": run_slow,
}
""",
        encoding="utf-8",
    )
    (tmp_path / "03_healthy.py").write_text(
        """
def run_healthy(repo_dir, context):
    return {"healthy": True}

TICK_SPEC = {
    "name": "healthy",
    "cadence_sec": 0.0,
    "budget_sec": 1.0,
    "run": run_healthy,
}
""",
        encoding="utf-8",
    )

    t0 = time.perf_counter()
    res = run_autopilot_ticks(
        tmp_path,
        package_dir=tmp_path,
        cell_budget_sec=0.5,
        pack_budget_sec=DEFAULT_PACK_BUDGET_SEC,
        force=True,
    )
    wall_sec = time.perf_counter() - t0

    assert wall_sec < 5.0
    assert res["status"] == "degraded"
    assert res["ran_count"] == 3
    assert res["error_count"] == 1
    assert res["timeout_count"] == 1

    required_receipt_keys = {"cell", "status", "elapsed_ms", "summary", "error"}
    for receipt in res["receipts"]:
        assert required_receipt_keys <= set(receipt)

    assert res["cells"]["faulty"]["status"] == "error"
    assert "RuntimeError: boom" in str(res["cells"]["faulty"]["error"])
    assert res["cells"]["slow"]["status"] == "timeout"
    assert res["cells"]["healthy"]["status"] == "ok"
    assert res["cells"]["healthy"]["summary"]["healthy"] is True


def test_tick_runner_skips_when_pack_budget_exhausted_and_respects_cadence(tmp_path: Path) -> None:
    (tmp_path / "01_first.py").write_text(
        """
import time

def run_first(repo_dir, context):
    time.sleep(0.12)
    return {"ok": True}

TICK_SPEC = {
    "name": "first",
    "cadence_sec": 60.0,
    "budget_sec": 1.0,
    "run": run_first,
}
""",
        encoding="utf-8",
    )
    (tmp_path / "02_second.py").write_text(
        """
def run_second(repo_dir, context):
    return {"ok": True}

TICK_SPEC = {
    "name": "second",
    "cadence_sec": 60.0,
    "budget_sec": 1.0,
    "run": run_second,
}
""",
        encoding="utf-8",
    )

    budget_res = run_autopilot_ticks(
        tmp_path,
        package_dir=tmp_path,
        cell_budget_sec=0.5,
        pack_budget_sec=0.05,
        force=True,
    )
    assert budget_res["cells"]["first"]["status"] == "timeout"
    assert budget_res["cells"]["second"]["status"] == "skipped_budget"
    assert budget_res["cells"]["second"]["error"] is None
    assert budget_res["skipped_count"] == 1

    cadence_res = run_autopilot_ticks(
        tmp_path,
        package_dir=tmp_path,
        last_run_ts={"first": 100.0, "second": 100.0},
        now_ts=110.0,
        force=False,
    )
    assert cadence_res["status"] == "ok"
    assert cadence_res["ran_count"] == 0
    assert cadence_res["skipped_count"] == 2
    assert cadence_res["cells"]["first"]["status"] == "skipped"
    assert cadence_res["cells"]["second"]["status"] == "skipped"


def test_daemon_supervisor_wires_tick_cells_into_tick_status_and_file(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=("heartbeat",),
        shifts_dir=shifts_dir,
        governor=_healthy_governor(tmp_path),
        pid_alive_checker=lambda pid: pid == os.getpid(),
        clock=lambda: 1000.0,
    )
    sup.acquire_pid_lock()
    try:
        tick = sup.tick(dry_run=True, force_all=True)
        assert "tick_cells" in tick
        tc = tick["tick_cells"]
        assert tc["status"] == "ok"
        assert tc["elapsed_ms"] < 5000.0
        assert {"cerebellum", "rsi_cockpit", "speculative"}.issubset(tc["cells"].keys())

        persisted = json.loads(sup.status_path.read_text(encoding="utf-8"))
        assert "tick_cells" in persisted
        assert persisted["tick_cells"]["status"] == "ok"

        st = sup.status()
        assert "tick_cells" in st
        assert st["tick_cells"]["cells"]["cerebellum"]["status"] == "ok"
        assert st["tick_cells"]["cells"]["rsi_cockpit"]["status"] == "ok"
        assert st["tick_cells"]["cells"]["speculative"]["status"] == "ok"
    finally:
        sup.release_pid_lock()
