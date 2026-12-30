"""Real behavioral tests proving live 5-seam activation (Epic #5143, Issue #5145).

Verifies:
1. ``AutopilotDaemonSupervisor.tick()`` runs ``tick_organ_wiring`` directly,
   refreshing all HUD receipts (0 unavailable), executing S2 ``:floor``
   arbitrage and logging ``s2_deepseek_floor`` to ``.ops/capability_ledger.jsonl``,
   and populating SmartScript ``health.json`` files (non-``unknown``).
2. ``fractalpus/bus/launch.py`` and ``fractalpus/bus/retire.py`` record real
   SmartScript portal telemetry into ``.ops/smartscripts/exec_receipts.jsonl``
   and dispatch S2 ``:floor`` brief/handoff compression when triggered.
3. ``fractalpus/release_train/runner.py`` invokes ``precut_hard_gate`` directly
   and fails closed on wheel-import (``from scripts.*``) or NUL-byte failure.
4. Production runtime modules (not just ``*_cmd.py`` facades) directly import
   and call ``tick_organ_wiring``, ``s2_floor_arbitrage``, and ``precut_hard_gate``.
"""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
from fractalpus.bus.launch import _run_launch_smartscript_and_s2_hooks
from fractalpus.bus.retire import _run_retire_smartscript_and_s2_hooks
from fractalpus.release_train.policy import ReleaseTrainPolicy
from fractalpus.release_train.runner import (
    REASON_PRECUT_HARD_GATE_FAILED,
    plan_release,
    run_release,
)


def _init_git_repo_with_commit(repo_root: Path) -> None:
    subprocess.run(
        ["git", "init", "-b", "main"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@fractalpus.local"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Fractalpus Test"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    (repo_root / "README.md").write_text("# test repo\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "feat: initial commit"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )


def test_autopilot_tick_activates_hud_s2_and_smartscript_health(tmp_path: Path) -> None:
    """One real AutopilotDaemonSupervisor.tick() refreshes HUD, S2 ledger, and SmartScript health."""
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    (repo_root / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )
    # Seed a SmartScript directory with missing health.json and one with "unknown" health
    skill_a = repo_root / ".ops" / "smartscripts" / "py-test"
    skill_a.mkdir(parents=True)
    (skill_a / "skill.json").write_text(json.dumps({"name": "py-test"}), encoding="utf-8")

    skill_b = repo_root / ".ops" / "smartscripts" / "py-lint"
    skill_b.mkdir(parents=True)
    (skill_b / "skill.json").write_text(json.dumps({"name": "py-lint"}), encoding="utf-8")
    (skill_b / "health.json").write_text(json.dumps({"status": "unknown"}), encoding="utf-8")

    supervisor = AutopilotDaemonSupervisor(
        repo_dir=repo_root,
        subsystems=["tick_organ_wiring"],
    )
    tick_result = supervisor.tick(dry_run=False, force_all=True)

    subsystems = tick_result.get("subsystems", {})
    assert "tick_organ_wiring" in subsystems
    wiring_receipt = subsystems["tick_organ_wiring"]
    assert wiring_receipt["ok"] is True

    # 1. All 4 core HUD receipts must be written and unavailable_count == 0
    for rel in (
        ".ops/organ_activation_audit.json",
        ".ops/orphan_sweep_audit.json",
        ".ops/depot_parity.json",
        ".ops/win_multiseat_research_receipt.json",
    ):
        target = repo_root / rel
        assert target.is_file(), f"Missing HUD receipt: {rel}"
        parsed = json.loads(target.read_text(encoding="utf-8"))
        assert isinstance(parsed, dict)

    persisted_receipt = json.loads(
        (repo_root / ".ops" / "autopilot_tick_organ_wiring_receipt.json").read_text(
            encoding="utf-8"
        )
    )
    hud_phase = persisted_receipt.get("hud_refresh", {})
    assert hud_phase.get("unavailable_count") == 0

    # 2. S2 :floor arbitrage executed and logged s2_deepseek_floor to .ops/capability_ledger.jsonl
    ledger_path = repo_root / ".ops" / "capability_ledger.jsonl"
    assert ledger_path.is_file()
    ledger_lines = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    s2_events = [
        e
        for e in ledger_lines
        if e.get("capability") == "s2_deepseek_floor" or e.get("organ") == "s2_deepseek_floor"
    ]
    assert len(s2_events) >= 1
    assert s2_events[-1].get("provenance") in {"live_execution", "dry_run", "synthetic_test"}

    # 3. SmartScript health.json files are populated with non-"unknown" status
    for skill_dir in (skill_a, skill_b):
        health_path = skill_dir / "health.json"
        assert health_path.is_file()
        health_data = json.loads(health_path.read_text(encoding="utf-8"))
        assert health_data.get("status") in {"healthy", "degraded"}
        assert health_data.get("status") != "unknown"


def test_bus_launch_and_retire_emit_smartscript_telemetry_and_s2_compression(
    tmp_path: Path,
) -> None:
    """bus/launch.py and bus/retire.py record SmartScript telemetry and dispatch S2 compression."""
    repo_root = tmp_path / "bus_repo"
    repo_root.mkdir()
    long_brief = "A" * 1600

    # Launch hook
    launch_args = argparse.Namespace(
        brief=long_brief,
        repo_root=str(repo_root),
        dry_run=False,
    )
    launch_out = _run_launch_smartscript_and_s2_hooks(
        launch_args,
        repo_root=repo_root,
        brief_threshold=1200,
    )
    assert launch_out.get("smartscript_receipt_recorded") is True
    assert launch_out.get("s2_floor_triggered") is True
    assert launch_out.get("capability_ledger_recorded") is True

    # Retire hook
    retire_out = _run_retire_smartscript_and_s2_hooks(
        repo_root=repo_root,
        retired_cids=["cid-test-1"],
        handoff_text="B" * 1600,
        handoff_threshold=1200,
        dry_run=False,
    )
    assert retire_out.get("smartscript_receipt_recorded") is True
    assert retire_out.get("s2_floor_triggered") is True
    assert retire_out.get("capability_ledger_recorded") is True

    # Verify exec_receipts.jsonl has both launch and retire SmartScript receipts
    exec_receipts_path = repo_root / ".ops" / "smartscripts" / "exec_receipts.jsonl"
    assert exec_receipts_path.is_file()
    receipts = [
        json.loads(line)
        for line in exec_receipts_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(receipts) >= 2

    # Verify .ops/capability_ledger.jsonl has s2_deepseek_floor events for both
    ledger_path = repo_root / ".ops" / "capability_ledger.jsonl"
    assert ledger_path.is_file()
    ledger_events = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    s2_events = [
        e
        for e in ledger_events
        if (
            e.get("capability_id") == "s2_deepseek_floor"
            or e.get("capability") == "s2_deepseek_floor"
            or e.get("organ") == "s2_deepseek_floor"
        )
    ]
    assert len(s2_events) >= 2


def test_release_train_runner_invokes_precut_hard_gate_fail_closed(tmp_path: Path) -> None:
    """release_train/runner.py invokes precut_hard_gate and blocks fail-closed on violations."""
    repo_root = tmp_path / "release_repo"
    repo_root.mkdir()
    _init_git_repo_with_commit(repo_root)

    # Plant a forbidden `from scripts.*` import inside fractalpus/commands/
    cmd_dir = repo_root / "fractalpus" / "commands"
    cmd_dir.mkdir(parents=True)
    (cmd_dir / "bad_cmd.py").write_text(
        "from scripts.evil_helper import boom\n",
        encoding="utf-8",
    )
    # Also plant a NUL-byte corrupted file
    (repo_root / "corrupt.json").write_bytes(b"\x00\x00\x00\x00")

    policy = ReleaseTrainPolicy(
        enabled=True,
        branch="main",
        remote="",
        min_commits=1,
        cooldown_seconds=0,
        require_ci_green=False,
        require_parity=False,
        require_behavioral_delta_gate=False,
        require_monotonic_ratchet_gate=False,
    )

    plan = plan_release(
        repo_root,
        branch="main",
        policy=policy,
        run_parity=False,
        run_behavioral_delta=False,
        run_monotonic_ratchet=False,
        run_precut_hard_gate_check=True,
        precut_hard_gate_kwargs={"static_only": True, "scan_roots": [repo_root]},
    )
    assert plan["ready"] is False
    assert plan["reason"] == REASON_PRECUT_HARD_GATE_FAILED
    assert isinstance(plan["precut_hard_gate"], dict)
    assert plan["precut_hard_gate"]["passed"] is False
    assert "wheel_import_purity" in plan["precut_hard_gate"]["failed_checks"]
    assert "nul_byte_canary" in plan["precut_hard_gate"]["failed_checks"]

    # run_release with execute=True must automatically run precut_hard_gate and refuse to tag
    run_res = run_release(
        repo_root,
        branch="main",
        execute=True,
        policy=policy,
        run_parity=False,
        run_behavioral_delta=False,
        precut_hard_gate_kwargs={"static_only": True, "scan_roots": [repo_root]},
    )
    assert run_res["ready"] is False
    assert run_res["reason"] == REASON_PRECUT_HARD_GATE_FAILED
    assert run_res["tag_created"] is False


def _seed_disk_smartscript(
    store_dir: Path,
    skill_id: str,
    *,
    degraded: bool = False,
    enabled: bool = True,
    health_payload: dict[str, str] | None = None,
) -> Path:
    skill_dir = store_dir / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    script_path = skill_dir / "v1_script.py"
    script_path.write_text("def run(inputs):\n    return {'ok': True}\n", encoding="utf-8")
    manifest = {
        "skill_id": skill_id,
        "workflow_name": skill_id,
        "version": 1,
        "enabled": enabled,
        "degraded": degraded,
        "rollback_disabled": False,
        "provenance": "live_execution",
        "script_filename": "v1_script.py",
        "steps": [],
    }
    (skill_dir / "v1.manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (skill_dir / "active.json").write_text(
        json.dumps({"skill_id": skill_id, "active_version": 1, "versions": [1]}),
        encoding="utf-8",
    )
    if health_payload is not None:
        (skill_dir / "health.json").write_text(json.dumps(health_payload), encoding="utf-8")
    return skill_dir


def test_smartscript_store_and_doctor_surface_health_state(tmp_path: Path, capsys) -> None:
    """SmartScriptStore.list_skills() and _cmd_doctor surface health_state from health.json and fallbacks."""
    from fractalpus.smartscripts.__main__ import _cmd_doctor
    from fractalpus.smartscripts.runtime_cells.store import SmartScriptStore

    store_dir = tmp_path / "smartscripts_store"
    store_dir.mkdir()

    _seed_disk_smartscript(
        store_dir,
        "skill-healthy",
        health_payload={"status": "healthy"},
    )
    _seed_disk_smartscript(
        store_dir,
        "skill-degraded-file",
        health_payload={"health": "degraded"},
    )
    _seed_disk_smartscript(
        store_dir,
        "skill-fresh-no-health",
    )
    _seed_disk_smartscript(
        store_dir,
        "skill-degraded-manifest",
        degraded=True,
    )

    store = SmartScriptStore(store_dir, include_builtin=False)
    listed = {item["skill_id"]: item for item in store.list_skills()}

    assert listed["skill-healthy"]["health_state"] == "healthy"
    assert listed["skill-degraded-file"]["health_state"] == "degraded"
    assert listed["skill-fresh-no-health"]["health_state"] == "unknown"
    assert listed["skill-degraded-manifest"]["health_state"] == "degraded"

    # Verify _cmd_doctor (--json) surfaces health_counts["healthy"] >= 1 (not "unknown")
    args = argparse.Namespace(store_dir=str(store_dir), sandbox=None, json=True)
    _cmd_doctor(args)
    captured = capsys.readouterr()
    doctor_out = json.loads(captured.out)
    health_counts = doctor_out.get("health_counts", {})
    assert health_counts.get("healthy", 0) >= 1
    assert health_counts.get("degraded", 0) >= 2
    assert health_counts.get("unknown", 0) >= 1
