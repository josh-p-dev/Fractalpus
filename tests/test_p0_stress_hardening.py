"""Behavioral tests for P0 Live Stress-Test Hardening (#4305, Part of #4301)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import zipfile
from pathlib import Path
from typing import Any

from fractalpus.autopilot.ci_triage_v2 import CITriageSniperV2, classify_failure
from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
from fractalpus.autopilot.subsystems.downstream_auto_upgrade import (
    run_downstream_auto_upgrade_tick,
)
from fractalpus.upgrade_cells.downstream_auto_upgrade import (
    acquire_lock,
    count_active_shifts,
    resolve_lock_path,
    run_downstream_auto_upgrade,
    save_auto_upgrade_config,
    verify_staged_wheel_canary,
)
from hooks import shift_staleness_guard
from hooks.guards import GuardContext
from hooks.guards.l2_delegation import check_edits_swarm_and_l2_delegation


def _make_fetch_ok(version: str = "1.2.3") -> Any:
    def _fetch(*, github_repo: str = "", etag: str = "", timeout: float = 10.0) -> dict[str, Any]:
        del github_repo, etag, timeout
        return {
            "ok": True,
            "status": 200,
            "not_modified": False,
            "tag": f"v{version}",
            "version": version,
            "etag": '"etag-test-1"',
            "wheel_sha256_verified": True,
            "error": "",
        }

    return _fetch


# ---------------------------------------------------------------------------
# 1. Shift-safe atomic auto-upgrade + pre-swap canary + lock contention
# ---------------------------------------------------------------------------
def test_auto_upgrade_defers_when_bus_shifts_active(tmp_path: Path) -> None:
    repo = tmp_path / "downstream-repo"
    (repo / ".ops" / "shifts").mkdir(parents=True)
    save_auto_upgrade_config(enabled=True, repo_root=repo, defer_on_active_shifts=True)

    # One active shift card + one retired card + one staleness file (ignored).
    (repo / ".ops" / "shifts" / "l1-active.json").write_text(
        json.dumps({"cid": "cid-active-1", "level": "L1", "status": "active"}),
        encoding="utf-8",
    )
    (repo / ".ops" / "shifts" / "l2-retired.json").write_text(
        json.dumps({"cid": "cid-retired-2", "level": "L2", "status": "retired"}),
        encoding="utf-8",
    )
    (repo / ".ops" / "shifts" / "l1-active.staleness.json").write_text(
        json.dumps({"cid": "cid-staleness", "status": "active"}),
        encoding="utf-8",
    )

    count, ids = count_active_shifts(repo)
    assert count == 1
    assert ids == ["cid-active-1"]

    runner_called = False

    def _runner(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal runner_called
        runner_called = True
        return {"ok": True, "changed": True, "installed_version": "1.2.3", "canary_ok": True, "wheel_sha256_verified": True}

    res = run_downstream_auto_upgrade(
        repo,
        installed_version="1.2.0",
        fetch_fn=_make_fetch_ok("1.2.3"),
        upgrade_runner=_runner,
    )
    assert res["ok"] is True
    assert res["action"] == "deferred_active_shifts"
    assert res["status"] == "deferred_active_shifts"
    assert res["skipped_reason"] == "active_shifts"
    assert res["active_shifts"] == 1
    assert res["active_shift_ids"] == ["cid-active-1"]
    assert runner_called is False

    # Subsystem wrapper forwards shifts_dir and surfaces action/active_shifts/reason.
    ext_shifts = tmp_path / "central-shifts"
    ext_shifts.mkdir()
    (ext_shifts / "l0.json").write_text(
        json.dumps({"conversation_id": "cid-central-l0", "status": "running"}),
        encoding="utf-8",
    )
    tick_res = run_downstream_auto_upgrade_tick(
        repo,
        {"repo_dir": str(repo), "shifts_dir": str(ext_shifts), "dry_run": False},
    )
    assert tick_res["ok"] is True
    assert tick_res["action"] == "deferred_active_shifts"
    assert tick_res["active_shifts"] == 2
    assert "Deferred auto-upgrade" in tick_res["reason"]


def test_auto_upgrade_pre_swap_canary_and_lock_contention(tmp_path: Path) -> None:
    repo = tmp_path / "downstream-repo"
    (repo / ".ops" / "shifts").mkdir(parents=True)
    save_auto_upgrade_config(enabled=True, repo_root=repo)

    # Only retired shift -> 0 active shifts.
    (repo / ".ops" / "shifts" / "old.json").write_text(
        json.dumps({"cid": "cid-old", "status": "completed"}),
        encoding="utf-8",
    )
    assert count_active_shifts(repo) == (0, [])

    # Build a broken staged wheel that fails import canary.
    broken_whl = tmp_path / "fractalpus-9.9.9-py3-none-any.whl"
    with zipfile.ZipFile(broken_whl, "w") as zf:
        zf.writestr("fractalpus/__init__.py", "raise RuntimeError('broken staged wheel')\n")
        zf.writestr("fractalpus/_paths.py", "")

    canary_probe = verify_staged_wheel_canary(broken_whl)
    assert canary_probe["ok"] is False
    assert canary_probe["canary_ok"] is False
    assert "broken staged wheel" in canary_probe["error"]

    runner_called = False

    def _runner(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal runner_called
        runner_called = True
        return {"ok": True, "changed": True, "installed_version": "1.2.3", "canary_ok": True, "wheel_sha256_verified": True}

    failed_res = run_downstream_auto_upgrade(
        repo,
        installed_version="1.2.0",
        fetch_fn=_make_fetch_ok("1.2.3"),
        upgrade_runner=_runner,
        staged_wheel_path=broken_whl,
        expected_wheel_sha256=hashlib.sha256(broken_whl.read_bytes()).hexdigest(),
    )
    assert failed_res["status"] == "failed"
    assert failed_res["canary_ok"] is False
    assert failed_res["rolled_back"] is True
    assert failed_res["error"].startswith("pre_swap_canary_failed:")
    assert runner_called is False

    # Concurrent lock contention skips cleanly.
    lock_path = resolve_lock_path(repo)
    with acquire_lock(lock_path) as acquired:
        assert acquired is True
        locked_res = run_downstream_auto_upgrade(
            repo,
            force=True,
            installed_version="1.2.0",
            fetch_fn=_make_fetch_ok("1.2.3"),
            upgrade_runner=_runner,
        )
        assert locked_res["status"] == "skipped"
        assert locked_res["skipped_reason"] == "lock_held"
        assert runner_called is False


# ---------------------------------------------------------------------------
# 2. RED-mode self-repair escape hatch & chained allowlisted commands
# ---------------------------------------------------------------------------
def test_red_mode_self_repair_and_chained_commands() -> None:
    # Self-repair commands allowed in RED mode.
    assert shift_staleness_guard._is_allowed_command("fractalpus doctor --fix") is True
    assert shift_staleness_guard._is_allowed_command("python -m fractalpus doctor --fix") is True
    assert shift_staleness_guard._is_allowed_command("fractalpus upgrade --repair") is True
    assert shift_staleness_guard._is_allowed_command("fractalpus upgrade --local-main") is True
    assert shift_staleness_guard._is_allowed_command("python -m fractalpus upgrade --local-main") is True

    # Chained allowlisted commands allowed.
    assert (
        shift_staleness_guard._is_allowed_command(
            "Write-Output hi; fractalpus bus validate --help; fractalpus bus status"
        )
        is True
    )
    assert (
        shift_staleness_guard._is_allowed_command("echo ok && fractalpus doctor --fix")
        is True
    )

    # Disallowed segments STILL hard-blocked even when chained after allowlisted commands.
    assert shift_staleness_guard._is_allowed_command("fractalpus bus status; git commit") is False
    assert shift_staleness_guard._is_allowed_command("fractalpus bus status; git push") is False
    assert shift_staleness_guard._is_allowed_command("fractalpus bus status; rm -rf x") is False
    assert shift_staleness_guard._is_allowed_command("echo hi > stolen.txt") is False
    assert shift_staleness_guard._is_allowed_handoff_file("src/app.py") is False


# ---------------------------------------------------------------------------
# 3. ci_triage_v2 pre-job infra/billing guard
# ---------------------------------------------------------------------------
def test_ci_triage_v2_pre_job_infra_block_and_real_pytest_failure(tmp_path: Path) -> None:
    # runner_id=0 / steps=[] / billing annotation -> EXTERNAL_INFRA_BLOCK, spawn_sniper=False.
    res_runner0 = classify_failure(
        "",
        check_name="tests",
        use_jev=False,
        check={"runner_id": 0, "steps": [{"name": "Set up job"}]},
    )
    assert res_runner0["classification"] == "EXTERNAL_INFRA_BLOCK"
    assert res_runner0["spawn_sniper"] is False
    assert res_runner0["family"] == "infra_billing_or_quota"

    res_steps0 = classify_failure(
        "",
        check_name="tests",
        use_jev=False,
        check={"runner_id": 42, "steps": []},
    )
    assert res_steps0["classification"] == "EXTERNAL_INFRA_BLOCK"
    assert res_steps0["spawn_sniper"] is False

    res_billing_ann = classify_failure(
        "",
        check_name="tests",
        use_jev=False,
        check={
            "runner_id": 42,
            "steps": [{"name": "Run"}],
            "annotations": [
                {"message": "The job was not started because recent account payments have failed."}
            ],
        },
    )
    assert res_billing_ann["classification"] == "EXTERNAL_INFRA_BLOCK"
    assert res_billing_ann["spawn_sniper"] is False

    # Genuine pytest failure with real steps -> spawn_sniper=True, isolated_test_failure.
    res_real = classify_failure(
        "FAILED tests/test_math.py::test_add - AssertionError: assert 1 == 2",
        check_name="pytest",
        use_jev=False,
        check={"runner_id": 99, "steps": [{"name": "Run pytest", "conclusion": "failure"}]},
    )
    assert res_real["spawn_sniper"] is True
    assert res_real["family"] == "isolated_test_failure"

    # End-to-end CITriageSniperV2.run_once() spawns 0 snipers on runner_id=0 / steps=[].
    sniper_cmds: list[list[str]] = []

    def _fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "list"]:
            prs = [
                {
                    "number": 4305,
                    "headRefName": "fix/demo",
                    "headRefOid": "abc123def456",
                    "isDraft": False,
                    "statusCheckRollup": [
                        {
                            "name": "ci-pytest",
                            "conclusion": "FAILURE",
                            "runner_id": 0,
                            "steps": [],
                            "detailsUrl": "https://github.com/org/repo/actions/runs/111/job/222",
                        }
                    ],
                }
            ]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(prs), stderr="")
        if cmd[:3] == ["gh", "run", "view"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:3] == ["fractalpus", "bus", "launch-sniper"]:
            sniper_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        use_jev=False,
        subprocess_runner=_fake_runner,
        comms_emitter=lambda *a, **k: {"ok": True},
    )
    out = sniper.run_once()
    assert sniper_cmds == []
    assert any(
        a.get("classification") == "EXTERNAL_INFRA_BLOCK" and a.get("spawn_sniper") is False
        for a in out.get("actions", [])
    )


# ---------------------------------------------------------------------------
# 4. Sniper output_dir closeout exemption in hooks/guards/l2_delegation.py
# ---------------------------------------------------------------------------
def test_sniper_closeout_artifacts_exempt_but_product_files_blocked(tmp_path: Path) -> None:
    ws_root = tmp_path / "repo"
    out_dir = tmp_path / "sniper-out"
    ws_root.mkdir()
    out_dir.mkdir()
    shifts_dir = ws_root / ".ops" / "shifts"
    (shifts_dir / "slot-1").mkdir(parents=True)
    (shifts_dir / "conv-sniper-test.json").write_text(
        json.dumps(
            {
                "conversation_id": "conv-sniper-test",
                "level": "L2",
                "is_sniper": True,
                "sniper": True,
                "sniper_files": ["README.md"],
                "output_dir": str(out_dir),
                "status": "active",
            }
        ),
        encoding="utf-8",
    )

    def _run_guard(target: str) -> dict[str, Any] | None:
        payload = {
            "cwd": str(ws_root),
            "level": "L2",
            "conversation_id": "conv-sniper-test",
        }
        ctx = GuardContext(
            tool_name="write_file",
            args={"Path": target},
            payload=payload,
            ws_root=ws_root,
            topo={"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0},
            harness="antigravity",
            level="L2",
            law_val="strict",
            l2_mode="strict",
            forbid_edit_levels={"L0", "L1", "L2"},
            velocity_tier="B",
            is_direct_edit=True,
            extracted_targets=[target],
            sniper_max_files=1,
            active_leases=[],
            lease_error=None,
        )
        return check_edits_swarm_and_l2_delegation(ctx)

    for allowed_target in (
        str(out_dir / "DONE.json"),
        str(out_dir / "deliverable.md"),
        str(out_dir / "pcp_card.json"),
        str(ws_root / ".ops" / "shifts" / "slot-1" / "DONE.json"),
    ):
        resp = _run_guard(allowed_target)
        assert resp is not None
        assert resp.get("decision") != "deny", f"Expected allow for {allowed_target}, got {resp}"

    denied = _run_guard(str(ws_root / "src" / "other.py"))
    assert denied is not None
    assert denied.get("decision") == "deny" or "HARD BLOCK" in json.dumps(denied)


# ---------------------------------------------------------------------------
# 5. Per-tick .ops/fractalpus.json hot-reload in AutopilotDaemonSupervisor
# ---------------------------------------------------------------------------
def test_daemon_supervisor_hot_reloads_fractalpus_json_per_tick(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".ops").mkdir(parents=True)
    cfg_path = repo / ".ops" / "fractalpus.json"
    cfg_path.write_text(json.dumps({"autopilot": {"ci_triage_v2": True}}), encoding="utf-8")

    sup = AutopilotDaemonSupervisor(
        repo_dir=repo,
        subsystems=("ci_triage",),
    )
    calls: list[int] = []
    sup._run_ci_triage = lambda *, dry_run=False: (calls.append(1) or {"ok": True, "dispatched": []})  # type: ignore[method-assign]

    # Tick 1: enabled -> handler runs.
    t1 = sup.tick(dry_run=True, force_all=True)
    assert len(calls) == 1
    assert t1["subsystems"]["ci_triage"]["status"] == "dry_run"

    # Flip ci_triage_v2 -> false without restarting supervisor.
    cfg_path.write_text(json.dumps({"autopilot": {"ci_triage_v2": False}}), encoding="utf-8")
    t2 = sup.tick(dry_run=True, force_all=True)
    assert len(calls) == 1
    assert t2["subsystems"]["ci_triage"]["status"] == "disabled_by_config"
    assert t2["subsystems"]["ci_triage"]["ok"] is True
    assert t2["subsystems"]["ci_triage"]["summary"]["hot_reloaded"] is True

    # Flip back -> true -> re-enables immediately on tick 3.
    cfg_path.write_text(json.dumps({"autopilot": {"ci_triage_v2": True}}), encoding="utf-8")
    t3 = sup.tick(dry_run=True, force_all=True)
    assert len(calls) == 2
    assert t3["subsystems"]["ci_triage"]["status"] == "dry_run"
