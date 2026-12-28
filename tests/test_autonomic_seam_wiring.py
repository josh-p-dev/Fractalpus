"""Behavioral tests for W1-C autonomic seam wiring and CLI-only shelfware gate."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import types
from typing import Any

from fractalpus.autopilot.daemon_supervisor import (
    DEFAULT_SUBSYSTEM_CADENCES,
    SUBSYSTEM_NAMES,
    AutopilotDaemonSupervisor,
)
from fractalpus.autopilot.heartbeat_supervisor import DynamicResourceGovernor
from fractalpus.eval.faculty_registry import FacultyRegistry
from fractalpus.reopen_radar import register as register_reopen_hypothesis


def _load_wiring_gate() -> types.ModuleType:
    gate_path = Path(__file__).resolve().parent.parent / "scripts" / "check_organ_wiring.py"
    spec = importlib.util.spec_from_file_location("check_organ_wiring_mod", gate_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


wiring_gate = _load_wiring_gate()

NEW_AUTONOMIC_SUBSYSTEMS = (
    "reopen_radar",
    "blind_witness",
    "faculty_formation",
    "smartscripts_hunter",
)


def _healthy_governor(repo_dir: Path) -> DynamicResourceGovernor:
    return DynamicResourceGovernor(
        repo_root=repo_dir,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 10.0,
        worktree_probe=lambda: 1,
        clock=lambda: 1000.0,
    )


def _git(repo_dir: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    )


def _init_temp_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    (repo / "fractalpus" / "commands").mkdir(parents=True)
    (repo / "fractalpus" / "commands" / "__init__.py").write_text(
        "def register_command(name):\n"
        "    def _dec(fn):\n"
        "        return fn\n"
        "    return _dec\n",
        encoding="utf-8",
    )
    (repo / "fractalpus" / "autopilot").mkdir(parents=True)
    (repo / "fractalpus" / "autopilot" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "fractalpus" / "autopilot" / "daemon_supervisor.py").write_text(
        "def run_supervisor():\n    return {'ok': True}\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


def test_supervisor_registers_four_autonomic_subsystems_with_cadences() -> None:
    for name in NEW_AUTONOMIC_SUBSYSTEMS:
        assert name in SUBSYSTEM_NAMES
    assert DEFAULT_SUBSYSTEM_CADENCES["reopen_radar"] == 300.0
    assert DEFAULT_SUBSYSTEM_CADENCES["blind_witness"] == 600.0
    assert DEFAULT_SUBSYSTEM_CADENCES["faculty_formation"] == 900.0
    assert DEFAULT_SUBSYSTEM_CADENCES["smartscripts_hunter"] == 600.0


def test_supervisor_dry_run_tick_for_autonomic_subsystems(tmp_path: Path) -> None:
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=NEW_AUTONOMIC_SUBSYSTEMS,
        governor=_healthy_governor(tmp_path),
        clock=lambda: 1000.0,
    )
    tick = sup.tick(dry_run=True, force_all=True)

    assert tick["status"] == "running"
    assert tick["last_errors"] == []
    assert tick["active_subsystems"] == list(NEW_AUTONOMIC_SUBSYSTEMS)
    for name in NEW_AUTONOMIC_SUBSYSTEMS:
        receipt = tick["subsystems"][name]
        assert receipt["ok"] is True
        assert receipt["status"] == "dry_run"
        assert isinstance(receipt["summary"], dict)
        assert receipt["summary"]["organ"] == name
    assert tick["subsystems"]["smartscripts_hunter"]["summary"]["status"] in {
        "skipped",
        "dry_run_fast_path",
    }


def test_supervisor_live_temp_repo_executes_all_four_subsystems(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # Seed real reopen_radar hypothesis in temp repo.
    register_reopen_hypothesis(
        tmp_path,
        hypothesis_id="hyp_autonomic_seam",
        title="Seam test hypothesis",
        conditions=[{"metric_key": "test_metric", "operator": ">=", "threshold": 999}],
    )

    # Seed real blind_witness contested failure queue.
    contested_file = tmp_path / ".ops" / "eval" / "contested_failures.jsonl"
    contested_file.parent.mkdir(parents=True, exist_ok=True)
    contested_file.write_text(
        json.dumps(
            {
                "original_spec": {
                    "spec_id": "spec-1",
                    "requirements": ["Must return exit code 0"],
                },
                "raw_observed_evidence": {
                    "test_outputs": ["FAILED test_x.py"],
                    "exit_codes": {"pytest": 1},
                },
                "failing_builder_cid": "cid-builder-1",
                "test_targets": ["tests/test_x.py"],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # Seed real faculty_registry.jsonl with an active entry.
    reg_path = tmp_path / ".ops" / "eval" / "faculty_registry.jsonl"
    reg = FacultyRegistry(path=reg_path)
    reg.register(
        {
            "faculty_id": "fac_test_1",
            "family": "seam_check",
            "status": "active",
            "nouls": [],
        },
        event_type="activate",
        status="active",
    )

    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=NEW_AUTONOMIC_SUBSYSTEMS,
        governor=_healthy_governor(tmp_path),
        clock=lambda: 1000.0,
    )
    tick = sup.tick(dry_run=False, force_all=True)

    assert tick["status"] == "running"
    assert tick["last_errors"] == []

    rr = tick["subsystems"]["reopen_radar"]["summary"]
    assert rr["ok"] is True
    assert rr["organ"] == "reopen_radar"
    assert rr["action"] == "evaluate"

    bw = tick["subsystems"]["blind_witness"]["summary"]
    assert bw["organ"] == "blind_witness"
    assert bw["status"] == "ok"
    assert bw["contested_checked"] == 1
    assert len(bw["verdicts"]) == 1
    assert bw["ledger_error"] is None

    ff = tick["subsystems"]["faculty_formation"]["summary"]
    assert ff["organ"] == "faculty_formation"
    assert ff["status"] == "ok"
    assert ff["chain_ok"] is True
    assert ff["entries"] == 1
    assert ff["active_families"] == ["seam_check"]

    sh = tick["subsystems"]["smartscripts_hunter"]["summary"]
    assert sh["organ"] == "smartscripts_hunter"
    assert sh["status"] in {"skipped", "unavailable", "ok"}
    if sh["status"] == "skipped":
        assert sh["reason"] == "organ_not_yet_installed"

    # Now verify smartscripts_hunter runs when installed.
    fake_mod = types.ModuleType("fractalpus.smartscripts_hunter")

    def _run_hunt_cycle(*, repo_root: Path, dry_run: bool = False) -> dict[str, Any]:
        return {
            "status": "ok",
            "organ": "smartscripts_hunter",
            "repo_root": str(repo_root),
            "dry_run": dry_run,
            "hunted": 2,
        }

    fake_mod.run_hunt_cycle = _run_hunt_cycle  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.smartscripts_hunter", fake_mod)
    live_sh = sup._run_smartscripts_hunter(dry_run=False)
    assert live_sh["status"] == "ok"
    assert live_sh["hunted"] == 2
    assert live_sh["repo_root"] == str(tmp_path.resolve())


def test_blind_witness_reports_degraded_on_corrupted_quarantine_ledger(tmp_path: Path) -> None:
    quarantine_path = tmp_path / ".ops" / "eval" / "grader_quarantine.jsonl"
    quarantine_path.parent.mkdir(parents=True, exist_ok=True)
    quarantine_path.write_text("{corrupt-json\n", encoding="utf-8")

    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=("blind_witness",),
        governor=_healthy_governor(tmp_path),
    )
    res = sup._run_blind_witness(dry_run=False)
    assert res["status"] == "degraded"
    assert res["ledger_error"] is not None


def test_entrypoint_partition_is_disjoint_and_covers_autonomic_prefixes() -> None:
    assert wiring_gate._RUNTIME_AUTONOMIC_ENTRYPOINTS.isdisjoint(
        wiring_gate._CLI_PASSIVE_ENTRYPOINTS
    )
    assert "fractalpus/autopilot/daemon_supervisor.py" in wiring_gate._RUNTIME_AUTONOMIC_ENTRYPOINTS
    assert "fractalpus/bus/launch.py" in wiring_gate._RUNTIME_AUTONOMIC_ENTRYPOINTS
    assert "fractalpus/bus/retire.py" in wiring_gate._RUNTIME_AUTONOMIC_ENTRYPOINTS
    assert "fractalpus/cli.py" in wiring_gate._CLI_PASSIVE_ENTRYPOINTS
    assert "fractalpus/commands/__init__.py" in wiring_gate._CLI_PASSIVE_ENTRYPOINTS
    for expected in (
        "fractalpus/metacognition/",
        "fractalpus/reopen_radar/",
        "fractalpus/eval/",
        "fractalpus/evals/",
        "fractalpus/faculty_formation/",
        "fractalpus/smartscripts_hunter/",
    ):
        assert expected in wiring_gate._AUTONOMIC_ORGAN_PREFIXES


def test_wiring_gate_rejects_cli_only_autonomic_shelfware_and_passes_when_runtime_wired(
    tmp_path: Path,
) -> None:
    repo = _init_temp_git_repo(tmp_path)

    # Add a new autonomic organ wired ONLY to a passive CLI command.
    meta_dir = repo / "fractalpus" / "metacognition"
    meta_dir.mkdir(parents=True)
    (meta_dir / "__init__.py").write_text("", encoding="utf-8")
    (meta_dir / "dummy_shelfware.py").write_text(
        "def run_check(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    (repo / "fractalpus" / "commands" / "dummy_cmd.py").write_text(
        "from fractalpus.commands import register_command\n"
        "from fractalpus.metacognition.dummy_shelfware import run_check\n\n"
        "@register_command('dummy')\n"
        "def cmd_dummy():\n"
        "    return run_check(41)\n",
        encoding="utf-8",
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_dummy.py").write_text(
        "from fractalpus.commands import dummy_cmd\n\n"
        "def test_dummy():\n"
        "    assert dummy_cmd.cmd_dummy() == 42\n",
        encoding="utf-8",
    )

    report_cli_only = wiring_gate.audit_organ_wiring(
        repo,
        diff_base="main",
        emit_ledger=False,
    )
    assert report_cli_only["passed"] is False
    shelfware_findings = [
        f
        for f in report_cli_only["findings"]
        if f["rule"] == "autonomic_cli_only_shelfware"
        and f["file"] == "fractalpus/metacognition/dummy_shelfware.py"
    ]
    assert len(shelfware_findings) == 1

    # Now wire it into fractalpus/autopilot/daemon_supervisor.py with real consumption.
    (repo / "fractalpus" / "autopilot" / "daemon_supervisor.py").write_text(
        "from fractalpus.metacognition.dummy_shelfware import run_check\n\n"
        "def run_supervisor():\n"
        "    return {'ok': True, 'val': run_check(41)}\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_dummy.py").write_text(
        "from fractalpus.autopilot import daemon_supervisor\n"
        "from fractalpus.commands import dummy_cmd\n\n"
        "def test_dummy():\n"
        "    assert daemon_supervisor.run_supervisor()['val'] == 42\n"
        "    assert dummy_cmd.cmd_dummy() == 42\n",
        encoding="utf-8",
    )
    report_runtime = wiring_gate.audit_organ_wiring(
        repo,
        diff_base="main",
        emit_ledger=False,
    )
    shelfware_after = [
        f for f in report_runtime["findings"] if f["rule"] == "autonomic_cli_only_shelfware"
    ]
    assert shelfware_after == []
    assert report_runtime["passed"] is True, report_runtime["findings"]
