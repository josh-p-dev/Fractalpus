"""Behavioral tests for Rev-57 Batch 2A (#2589): SmartScripts self-healing,
3 degraded fleet skill fixes, SmartScriptCanary auto-healer, and Windows PS 5.1
Autonomic JIT Distiller unclogging.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import fleet_ops
from fractalpus.smartscripts.autonomic_jit_distiller import (
    process_post_tool_use,
    resolve_user_home_in_argv,
    sanitize_and_parse_command,
    split_and_sanitize_shell_chain,
)
from fractalpus.smartscripts.canary import SmartScriptCanary, run_smartscript_canary
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    generate_script_source,
)
from fractalpus.smartscripts.healer import (
    SelfHealingEngine,
    StepFailureContext,
    propose_cli_flag_drift_repair,
)
from fractalpus.smartscripts.runtime import (
    DEFAULT_DEGRADE_AFTER,
    FAILURE_CLASS_EXECUTION,
    FAILURE_CLASS_POST_COMMIT_NONFATAL,
    FAILURE_CLASS_STRUCTURAL_DRIFT,
    FAILURE_CLASS_TRANSIENT,
    TRANSIENT_DEGRADE_THRESHOLD,
    SmartScriptRuntime,
    classify_execution_failure,
    is_half_open_probe_due,
    retire_skill,
    shadow_verify_skill,
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc


def _init_git_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "rev57@example.invalid")
    _git(repo, "config", "user.name", "Rev57 Test")
    (repo / "README.md").write_text("# Rev57 test repo\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "chore: init")
    return repo


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _write_sealed_skill(
    store_dir: Path,
    skill_id: str,
    steps: list[SmartScriptStep],
    *,
    degraded: bool = False,
    health_state: str = "healthy",
    last_failure_reason: str = "",
    last_failure_utc: str = "",
    deopt_policy: dict[str, Any] | None = None,
) -> Path:
    sdir = store_dir / skill_id
    sdir.mkdir(parents=True, exist_ok=True)
    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=f"Workflow {skill_id}",
        version=1,
        steps=steps,
        provenance="live_execution",
        enabled=True,
        degraded=degraded,
        script_filename="v1_script.py",
    )
    if deopt_policy is not None:
        manifest.deopt_policy = dict(deopt_policy)
    script_src = generate_script_source(manifest)
    (sdir / "v1_script.py").write_text(script_src, encoding="utf-8", newline="\n")
    manifest.script_sha256 = hashlib.sha256(script_src.encode("utf-8")).hexdigest()
    manifest.manifest_sha256 = manifest.compute_sha256()
    manifest.save(sdir / "v1.manifest.json")
    (sdir / "active.json").write_text(
        json.dumps(
            {
                "skill_id": skill_id,
                "active_version": 1,
                "versions": [1],
                "health_state": health_state,
                "degraded": degraded,
                "consecutive_failures": 1 if degraded else 0,
            }
        ),
        encoding="utf-8",
        newline="\n",
    )
    if degraded or last_failure_reason or last_failure_utc:
        (sdir / "health.json").write_text(
            json.dumps(
                {
                    "skill_id": skill_id,
                    "version": 1,
                    "health_state": health_state,
                    "degraded": degraded,
                    "consecutive_failures": 1 if degraded else 0,
                    "last_failure_reason": last_failure_reason,
                    "last_failure_utc": last_failure_utc or "2026-12-26T03:00:00Z",
                }
            ),
            encoding="utf-8",
            newline="\n",
        )
    return sdir


# ---------------------------------------------------------------------------
# 1. Sticky fails=1 Fix: TRANSIENT, STRUCTURAL_DRIFT, Half-Open Recovery
# ---------------------------------------------------------------------------


def test_transient_timeout_124_does_not_degrade_pre_pr_verify(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """fails=1 transient timeout (124) puts pre-pr-verify in COOLING, NOT degraded."""
    repo = _init_git_repo(tmp_path / "repo")
    store_dir = repo / ".ops" / "smartscripts"
    fleet_ops.materialize_fleet_scripts(store_dir)

    def _timeout_pre_pr(**_: Any) -> dict[str, Any]:
        return {
            "exit_code": 124,
            "checks_passed": False,
            "all_passed": False,
            "stderr": "command timed out after 180.0s",
            "dry_run": False,
        }

    rt = SmartScriptRuntime(
        store_dir=store_dir,
        callable_registry={"fleet.pre_pr.run_checks": _timeout_pre_pr},
    )

    assert DEFAULT_DEGRADE_AFTER == 3
    assert classify_execution_failure(exit_code=124, stderr="TimeoutExpired") == FAILURE_CLASS_TRANSIENT
    assert classify_execution_failure(exit_code=2, stderr="unrecognized arguments: --bad") == FAILURE_CLASS_STRUCTURAL_DRIFT
    assert (
        classify_execution_failure(
            exit_code=1,
            stderr="cannot delete branch 'feat/x' used by worktree",
            skill_id="merge-closeout",
            failed_step_index=2,
            commit_point_index=1,
            outputs={"already_merged": True},
        )
        == FAILURE_CLASS_POST_COMMIT_NONFATAL
    )

    # First transient timeout MUST NOT flip pre-pr-verify to degraded.
    rec1 = rt.run("pre-pr-verify", {"repo_root": str(repo), "base_ref": "HEAD"})
    assert rec1.success is False
    health1 = json.loads((store_dir / "pre-pr-verify" / "health.json").read_text(encoding="utf-8"))
    assert health1["health_state"] == "cooling"
    assert health1["degraded"] is False
    assert health1["transient_failures"] == 1
    assert health1["last_failure_class"] == FAILURE_CLASS_TRANSIENT
    assert float(health1["recommended_timeout_s"]) >= 180.0
    assert health1["cooling_until_utc"]

    # Skill stays visible in capability_index.json while cooling (never permanently hidden on fails=1).
    index_data = json.loads((store_dir / "capability_index.json").read_text(encoding="utf-8"))
    indexed_ids = {s["skill_id"] for s in index_data.get("skills", [])}
    assert "pre-pr-verify" in indexed_ids

    # Repeated transient timeouts require >= TRANSIENT_DEGRADE_THRESHOLD (5) to degrade.
    for expected_count in range(2, TRANSIENT_DEGRADE_THRESHOLD):
        rt.run("pre-pr-verify", {"repo_root": str(repo), "base_ref": "HEAD"})
        h = json.loads((store_dir / "pre-pr-verify" / "health.json").read_text(encoding="utf-8"))
        assert h["transient_failures"] == expected_count
        assert h["health_state"] == "cooling"
        assert h["degraded"] is False

    rt.run("pre-pr-verify", {"repo_root": str(repo), "base_ref": "HEAD"})
    h5 = json.loads((store_dir / "pre-pr-verify" / "health.json").read_text(encoding="utf-8"))
    assert h5["transient_failures"] == TRANSIENT_DEGRADE_THRESHOLD
    assert h5["health_state"] == "degraded"
    assert h5["degraded"] is True


def test_structural_drift_requires_three_failures_enqueues_canary_and_half_open_probe(
    tmp_path: Path,
) -> None:
    """exit_code=2 structural drift enqueues canary, requires >=3 fails, and half-open probes after 30m."""
    store_dir = tmp_path / ".ops" / "smartscripts"
    step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="run_python",
        params={"argv": [sys.executable, "-B", "-c", "import sys; sys.stderr.write('usage: cli\\nunrecognized arguments: --bogus\\n'); sys.exit(2)"]},
    )
    sdir = _write_sealed_skill(store_dir, "drift-skill", [step])
    rt = SmartScriptRuntime(store_dir=store_dir)

    # Fails 1 and 2 must NOT degrade yet, and must enqueue skill in canary_queue.json.
    for count in (1, 2):
        rec = rt.run("drift-skill", {})
        assert rec.success is False
        health = json.loads((sdir / "health.json").read_text(encoding="utf-8"))
        assert health["structural_failures"] == count
        assert health["health_state"] == "healthy"
        assert health["degraded"] is False

    queue = json.loads((store_dir / "canary_queue.json").read_text(encoding="utf-8"))
    assert "drift-skill" in queue["skills"]

    # 3rd consecutive structural failure degrades.
    rt.run("drift-skill", {})
    health3 = json.loads((sdir / "health.json").read_text(encoding="utf-8"))
    assert health3["structural_failures"] == 3
    assert health3["health_state"] == "degraded"
    assert health3["degraded"] is True

    # Half-open auto-recovery probe triggers after >= 30 min since last failure.
    now = datetime.now(timezone.utc)
    recent_health = {**health3, "last_failure_utc": (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    stale_health = {**health3, "last_failure_utc": (now - timedelta(minutes=35)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    assert is_half_open_probe_due(recent_health, now_utc=now) is False
    assert is_half_open_probe_due(stale_health, now_utc=now) is True


# ---------------------------------------------------------------------------
# 2. merge-closeout: Already-Merged PR + Linked Worktree Handling
# ---------------------------------------------------------------------------


def test_merge_closeout_already_merged_pr_with_linked_worktree_exits_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """merge-closeout detaches/removes linked worktree for already-merged PR and returns exit_code=0."""
    origin_bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", str(origin_bare))
    repo = _init_git_repo(tmp_path / "main_repo")
    _git(repo, "remote", "add", "origin", str(origin_bare))
    _git(repo, "push", "-u", "origin", "main")

    # Create a real feature branch checked out in a real linked worktree.
    branch_name = "feat/already-merged-branch"
    wt_dir = tmp_path / "linked_wt"
    _git(repo, "worktree", "add", "-b", branch_name, str(wt_dir), "main")
    (wt_dir / "feature.txt").write_text("shipped\n", encoding="utf-8")
    _git(wt_dir, "add", "feature.txt")
    _git(wt_dir, "commit", "-m", "feat: shipped work")
    head_sha = _git(wt_dir, "rev-parse", "HEAD").stdout.strip()
    assert wt_dir.is_dir()

    real_run = subprocess.run
    gh_calls: list[list[str]] = []

    def _patched_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmd = [str(a) for a in argv]
        if cmd and cmd[0] == "gh":
            gh_calls.append(cmd)
            if cmd[:3] == ["gh", "pr", "view"]:
                return subprocess.CompletedProcess(
                    args=cmd,
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "state": "MERGED",
                            "headRefName": branch_name,
                            "headRefOid": head_sha,
                            "statusCheckRollup": [],
                        }
                    ),
                    stderr="",
                )
            if cmd[:3] == ["gh", "pr", "merge"]:
                raise AssertionError("Should not call gh pr merge when PR is already MERGED")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(fleet_ops.subprocess, "run", _patched_run)

    store_dir = repo / ".ops" / "smartscripts"
    fleet_ops.materialize_fleet_scripts(store_dir)
    rt = SmartScriptRuntime(store_dir=store_dir)
    receipt = rt.run(
        "merge-closeout",
        {
            "repo_root": str(repo),
            "pr_number": 2589,
            "base_branch": "main",
            "worktree_path": str(wt_dir),
            "dry_run": False,
        },
    )

    assert receipt.success is True, f"merge-closeout failed: {receipt.error_details}"
    assert receipt.outputs.get("exit_code") == 0
    assert receipt.outputs.get("already_merged") is True
    assert receipt.deopt_payload is None
    assert not wt_dir.exists(), "Linked worktree should be removed cleanly"
    assert any(cmd[:3] == ["gh", "pr", "view"] for cmd in gh_calls)


def test_merge_closeout_open_pr_with_linked_worktree_omits_delete_branch_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a linked worktree holds headRefName, merge-closeout omits --delete-branch and cleans worktree."""
    origin_bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", str(origin_bare))
    repo = _init_git_repo(tmp_path / "main_repo")
    _git(repo, "remote", "add", "origin", str(origin_bare))
    _git(repo, "push", "-u", "origin", "main")

    branch_name = "feat/open-linked-wt"
    wt_dir = tmp_path / "open_wt"
    _git(repo, "worktree", "add", "-b", branch_name, str(wt_dir), "main")
    head_sha = _git(wt_dir, "rev-parse", "HEAD").stdout.strip()

    real_run = subprocess.run
    merge_cmds: list[list[str]] = []

    def _patched_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmd = [str(a) for a in argv]
        if cmd[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=json.dumps(
                    {
                        "state": "OPEN",
                        "headRefName": branch_name,
                        "headRefOid": head_sha,
                        "statusCheckRollup": [
                            {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}
                        ],
                    }
                ),
                stderr="",
            )
        if cmd[:3] == ["gh", "pr", "merge"]:
            merge_cmds.append(cmd)
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="merged\n", stderr="")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(fleet_ops.subprocess, "run", _patched_run)

    res = fleet_ops._fleet_merge_squash_and_pull(
        repo_root=str(repo),
        pr_number=2590,
        base_branch="main",
        dry_run=False,
    )
    assert res["exit_code"] == 0
    assert len(merge_cmds) == 1
    assert "--squash" in merge_cmds[0]
    assert "--delete-branch" not in merge_cmds[0]
    assert not wt_dir.exists()


# ---------------------------------------------------------------------------
# 3. SmartScriptCanary Auto-Healer & CLI Flag-Drift Repair
# ---------------------------------------------------------------------------


def test_smartscript_canary_auto_heals_degraded_retire_and_prune_and_refreshes_index(
    tmp_path: Path,
) -> None:
    """SmartScriptCanary repairs bare positional UUID -> --conversation-id, mints v2, resets healthy."""
    repo = _init_git_repo(tmp_path / "repo")
    store_dir = repo / ".ops" / "smartscripts"
    lane_uuid = "11111111-2222-4333-8444-555555555555"

    # Build a degraded retire-and-prune skill with the broken bare positional UUID bug.
    broken_step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="fractalpus",
        params={
            "argv": [
                "fractalpus",
                "bus",
                "retire",
                lane_uuid,
                "--archive",
                "--no-recursive",
                "--no-reap-orphans",
            ]
        },
    )
    sdir = _write_sealed_skill(
        store_dir,
        "retire-and-prune",
        [broken_step],
        degraded=True,
        health_state="degraded",
        last_failure_reason="exit_code 2 != expected 0: unrecognized arguments",
    )

    # Also prove `bus send --cid` -> `--to` deterministic CLI drift repair.
    send_step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="fractalpus",
        params={"argv": ["fractalpus", "bus", "send", "--cid", lane_uuid, "--message", "hi"]},
    )
    send_proposal = propose_cli_flag_drift_repair(
        StepFailureContext(
            skill_id="bus-send-test",
            version=1,
            failed_step_index=0,
            failed_step=send_step,
            resolved_params=send_step.params,
            inputs={},
            prior_step_outputs=[],
            exit_code=2,
            stderr="unrecognized arguments: --cid",
        )
    )
    assert send_proposal is not None
    assert send_proposal.patched_step.params["argv"] == [
        "fractalpus",
        "bus",
        "send",
        "--to",
        lane_uuid,
        "--message",
        "hi",
        "--kind",
        "STATUS",
    ]

    report = run_smartscript_canary(repo, store_dir=store_dir, heal=True)
    assert report["scanned"] == 1
    assert "retire-and-prune" in report["healed"]
    assert "retire-and-prune" in report["recovered"]
    assert report["still_degraded"] == []
    assert report["capability_index_refreshed"] is True

    # Minted v2 has `--conversation-id <uuid>` and passes integrity.
    active = json.loads((sdir / "active.json").read_text(encoding="utf-8"))
    assert active["active_version"] == 2
    assert active["health_state"] == "healthy"
    v2_manifest = SmartScriptManifest.load(sdir / "v2.manifest.json")
    assert v2_manifest.steps[0].params["argv"] == [
        "fractalpus",
        "bus",
        "retire",
        "--conversation-id",
        lane_uuid,
        "--archive",
        "--no-recursive",
        "--no-reap-orphans",
    ]
    ok_int, _ = v2_manifest.verify_integrity(sdir / "v2_script.py")
    assert ok_int is True

    # health.json is reset to healthy and capability_index.json includes retire-and-prune.
    health = json.loads((sdir / "health.json").read_text(encoding="utf-8"))
    assert health["health_state"] == "healthy"
    assert health["degraded"] is False
    assert health["consecutive_failures"] == 0

    cap_index = json.loads((store_dir / "capability_index.json").read_text(encoding="utf-8"))
    cap_ids = {entry["skill_id"]: entry for entry in cap_index["skills"]}
    assert "retire-and-prune" in cap_ids
    assert cap_ids["retire-and-prune"]["active_version"] == 2
    assert cap_ids["retire-and-prune"]["health_state"] == "healthy"


# ---------------------------------------------------------------------------
# 4. pre-pr-verify: .blood Routing, Python Scan Skipping, Timeout & Benefit
# ---------------------------------------------------------------------------


def test_pre_pr_verify_blood_pr_skips_python_scans_scales_timeout_and_emits_measured_benefit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blood-only PR runs blood check/test, skips Python scans, uses >=180s timeout, logs benefit."""
    repo = _init_git_repo(tmp_path / "blood_repo")
    # Create fake Python scripts dir to verify Python scans are SKIPPED when zero .py files changed.
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    (repo / "scripts" / "borax_stub_audit.py").write_text("raise SystemExit(99)\n", encoding="utf-8")
    (repo / "scripts" / "anti_theater_guard.py").write_text("raise SystemExit(99)\n", encoding="utf-8")
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "test_unrelated.py").write_text("def test_never_called(): assert False\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "chore: baseline")

    # Feature branch changes ONLY a .blood file.
    _git(repo, "checkout", "-b", "feat/blood-only")
    crate_dir = repo / "crates" / "demo"
    (crate_dir / "src").mkdir(parents=True, exist_ok=True)
    (crate_dir / "package.blood").write_text('name = "demo"\n', encoding="utf-8")
    (crate_dir / "src" / "lib.blood").write_text("fn main() -> i32 { 0 }\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feat: add blood crate")

    # Provide a tiny real executable shim for `blood` on PATH.
    bin_dir = tmp_path / "fake_blood_bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        blood_shim = bin_dir / "blood.cmd"
        blood_shim.write_text("@echo off\r\necho blood ok %*\r\nexit /b 0\r\n", encoding="utf-8")
    else:
        blood_shim = bin_dir / "blood"
        blood_shim.write_text("#!/bin/sh\necho blood ok \"$@\"\nexit 0\n", encoding="utf-8")
        blood_shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    store_dir = repo / ".ops" / "smartscripts"
    ledger_path = repo / ".ops" / "capability_ledger.jsonl"
    fleet_ops.materialize_fleet_scripts(store_dir)
    rt = SmartScriptRuntime(store_dir=store_dir, ledger_path=ledger_path)

    # Dry-run MUST NOT write capability ledger events.
    dry_rec = rt.run("pre-pr-verify", {"repo_root": str(repo), "base_ref": "main", "dry_run": True})
    assert dry_rec.success is True
    assert _read_jsonl(ledger_path) == []

    # Live run executes blood check/test, skips Python scans, scales timeout >= 180s, emits measured_benefit.
    live_rec = rt.run("pre-pr-verify", {"repo_root": str(repo), "base_ref": "main", "dry_run": False})
    assert live_rec.success is True, f"Blood pre-pr-verify failed: {live_rec.outputs}"
    assert live_rec.outputs["skipped_python_scans"] is True
    assert float(live_rec.outputs["timeout_s"]) >= 180.0
    check_names = [r["name"] for r in live_rec.outputs["results"]]
    assert any(n.startswith("blood_check_") for n in check_names)
    assert any(n.startswith("blood_test_") for n in check_names)
    assert "pytest" not in check_names
    assert "borax_stub_audit" not in check_names
    assert "anti_theater_guard" not in check_names

    mb = live_rec.outputs.get("measured_benefit")
    assert isinstance(mb, dict)
    assert float(mb["saved_ms"]) > 0.0
    assert int(mb["tokens_saved_est"]) > 0

    ledger_rows = _read_jsonl(ledger_path)
    eff_rows = [
        r
        for r in ledger_rows
        if r.get("state") == "effective" and r.get("capability_id") == "pre-pr-verify"
    ]
    assert len(eff_rows) == 1
    assert eff_rows[0]["detail"]["measured_benefit"]["saved_ms"] > 0.0
    assert eff_rows[0]["detail"]["measured_benefit"]["tokens_saved_est"] > 0


# ---------------------------------------------------------------------------
# 5. Autonomic JIT Distiller: PS 5.1 `;`/`&&` Chains, <USER_HOME>, Plain-Text Exit
# ---------------------------------------------------------------------------


def test_autonomic_jit_distiller_ps51_chains_user_home_scrub_and_secret_rejection(
    tmp_path: Path,
) -> None:
    """Distiller splits PS 5.1 `;` chains, scrubs C:\\Users\\<user> -> <USER_HOME>, parses plain-text exit, rejects secrets."""
    repo = _init_git_repo(tmp_path / "jit_repo")

    # 1. Windows PS 5.1 `;`-chained command with allowlisted tools + host user path + plain-text toolResult.
    fake_home = "C:" + r"\Users" + r"\alice"
    ps_chain = (
        f"git -C {fake_home}" + r"\work\demo status --short; "
        f"python {fake_home}" + r"\tools\check.py --version"
    )
    ok_chain, steps, reason = split_and_sanitize_shell_chain(ps_chain, repo_root=repo)
    assert ok_chain is True, f"Expected safe PS 5.1 chain, got reason={reason!r}"
    assert len(steps) == 2
    assert steps[0] == ["git", "-C", r"<USER_HOME>\work\demo", "status", "--short"]
    assert steps[1] == ["python", r"<USER_HOME>\tools\check.py", "--version"]

    # Feed plain-text toolResult ("Command exited with code 0") without structured exit_code JSON.
    plain_payload = {
        "conversationId": "sess-ps51-1",
        "cwd": str(repo),
        "toolCall": {
            "name": "run_command",
            "arguments": {"CommandLine": ps_chain},
        },
        "toolResult": "Duration: 1s\nCommand exited with code 0\n\nCommand output:\nM README.md\n",
    }
    res1 = process_post_tool_use(plain_payload, repo_root=repo)
    assert res1["status"] == "recorded"
    assert res1["steps_recorded"] == 2

    wal_path = repo / ".ops" / "trajectories.wal.jsonl"
    wal_text = wal_path.read_text(encoding="utf-8")
    assert "alice" not in wal_text, "Username MUST NEVER leak into WAL!"
    assert "<USER_HOME>" in wal_text
    wal_rows = _read_jsonl(wal_path)
    assert len(wal_rows) == 2
    assert wal_rows[0]["argv"] == ["git", "-C", r"<USER_HOME>\work\demo", "status", "--short"]
    assert wal_rows[1]["argv"] == ["python", r"<USER_HOME>\tools\check.py", "--version"]

    # Second run of the same PS 5.1 chain compiles a $0 JIT SmartScript automatically.
    res2 = process_post_tool_use(plain_payload, repo_root=repo)
    assert res2["status"] == "compiled"
    assert res2["compiled"] is True
    assert res2["activated"] is True

    # 2. Plain-text non-zero exit code MUST be skipped (never recorded).
    fail_plain_payload = {
        **plain_payload,
        "toolResult": "Duration: 1s\nCommand exited with code 1\n\nError: failed\n",
    }
    res_fail = process_post_tool_use(fail_plain_payload, repo_root=repo)
    assert res_fail["status"] == "skipped"
    assert res_fail["reason"] == "command_failed"

    # 3. Secret-bearing and forbidden-path commands MUST STILL BE REJECTED (even in chains or allowlisted tools!).
    for unsafe_cmd in (
        "git status; git commit -m " + "sk-" + "test-secret12345678",
        "git status && python script.py --token tok_xyz12345",
        f"git -C {fake_home}" + r"\.ssh status",
        f"python {fake_home}" + r"\.env",
        "git status; rm -rf /",
    ):
        safe_u, _, why_u = split_and_sanitize_shell_chain(unsafe_cmd, repo_root=repo)
        assert safe_u is False, f"Expected reject for {unsafe_cmd!r}"
        assert why_u
        res_u = process_post_tool_use(
            {
                "conversationId": "sess-sec",
                "cwd": str(repo),
                "toolCall": {"name": "run_command", "arguments": {"CommandLine": unsafe_cmd}},
                "toolResult": "Command exited with code 0\n",
            },
            repo_root=repo,
        )
        assert res_u["status"] == "rejected"

    # 4. Non-allowlisted tool referencing host user path outside repo MUST STILL BE REJECTED.
    safe_non_allow, _, why_non_allow = sanitize_and_parse_command(
        f"type {fake_home}" + r"\notes.txt",
        repo_root=repo,
    )
    assert safe_non_allow is False
    assert why_non_allow == "host_user_path_outside_repo"


# ---------------------------------------------------------------------------
# 6. Pass-1 Astra P0 #1 + P1 #2-#11 Regressions
# ---------------------------------------------------------------------------


def test_p0_1_dirty_and_head_mismatched_worktrees_preserved_no_force_remove(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0 #1: Never run `git worktree remove --force`; preserve dirty or HEAD-mismatched worktrees & branch."""
    origin_bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", str(origin_bare))
    repo = _init_git_repo(tmp_path / "main_repo")
    _git(repo, "remote", "add", "origin", str(origin_bare))
    _git(repo, "push", "-u", "origin", "main")

    # Case A: Dirty worktree with untracked file at matching HEAD.
    dirty_branch = "feat/dirty-wt"
    dirty_wt = tmp_path / "dirty_wt"
    _git(repo, "worktree", "add", "-b", dirty_branch, str(dirty_wt), "main")
    dirty_head = _git(dirty_wt, "rev-parse", "HEAD").stdout.strip()
    (dirty_wt / "uncommitted.txt").write_text("do not lose me\n", encoding="utf-8")

    # Case B: Clean worktree whose HEAD moved ahead of the old PR headRefOid.
    stale_branch = "feat/reused-wt"
    stale_wt = tmp_path / "stale_wt"
    _git(repo, "worktree", "add", "-b", stale_branch, str(stale_wt), "main")
    old_pr_sha = _git(stale_wt, "rev-parse", "HEAD").stdout.strip()
    (stale_wt / "new_work.txt").write_text("reused branch commit\n", encoding="utf-8")
    _git(stale_wt, "add", "new_work.txt")
    _git(stale_wt, "commit", "-m", "feat: new local work")

    real_run = subprocess.run
    seen_cmds: list[list[str]] = []

    def _make_patched_run(branch: str, pr_sha: str):
        def _patched(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            cmd = [str(a) for a in argv]
            seen_cmds.append(cmd)
            if cmd[:3] == ["gh", "pr", "view"]:
                return subprocess.CompletedProcess(
                    args=cmd,
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "state": "MERGED",
                            "headRefName": branch,
                            "headRefOid": pr_sha,
                            "statusCheckRollup": [],
                        }
                    ),
                    stderr="",
                )
            return real_run(argv, **kwargs)

        return _patched

    monkeypatch.setattr(fleet_ops.subprocess, "run", _make_patched_run(dirty_branch, dirty_head))
    res_dirty = fleet_ops._fleet_merge_squash_and_pull(
        repo_root=str(repo),
        pr_number=3001,
        base_branch="main",
        dry_run=False,
    )
    assert res_dirty["exit_code"] == 0
    assert dirty_wt.is_dir() and (dirty_wt / "uncommitted.txt").is_file()
    assert "worktree_dirty_preserved" in str(res_dirty.get("partial_cleanup_warning", ""))
    # Branch MUST NOT be deleted when warnings occurred.
    branches_after_dirty = _git(repo, "branch", "--list", dirty_branch).stdout.strip()
    assert dirty_branch in branches_after_dirty

    monkeypatch.setattr(fleet_ops.subprocess, "run", _make_patched_run(stale_branch, old_pr_sha))
    res_stale = fleet_ops._fleet_merge_squash_and_pull(
        repo_root=str(repo),
        pr_number=3002,
        base_branch="main",
        dry_run=False,
    )
    assert res_stale["exit_code"] == 0
    assert stale_wt.is_dir() and (stale_wt / "new_work.txt").is_file()
    assert "worktree_head_mismatch" in str(res_stale.get("partial_cleanup_warning", ""))
    branches_after_stale = _git(repo, "branch", "--list", stale_branch).stdout.strip()
    assert stale_branch in branches_after_stale

    assert not any(
        cmd[:3] == ["git", "worktree", "remove"] and "--force" in cmd for cmd in seen_cmds
    ), "git worktree remove --force must never be invoked"


def test_p1_2_pinned_and_auto_heal_false_never_heal_or_mint_and_shadow_verify_fails(
    tmp_path: Path,
) -> None:
    """P1 #2: Pinned version or auto_heal=False never invokes SelfHealingEngine; shadow_verify rejects broken v1."""
    store_dir = tmp_path / ".ops" / "smartscripts"
    lane_uuid = "11111111-2222-4333-8444-555555555555"
    step0 = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="python",
        params={
            "argv": [
                sys.executable,
                "-B",
                "-c",
                "import sys; sys.stderr.write('unrecognized arguments: --bad\\n'); sys.exit(2)",
            ]
        },
    )
    step1 = SmartScriptStep(
        step_index=1,
        step_kind="shell",
        modality="cli",
        action="python",
        params={"argv": [sys.executable, "-B", "-c", "print('ok')"]},
    )
    sdir = _write_sealed_skill(store_dir, "pinned-broken", [step0, step1])
    # Add pre/postconditions so shadow_verify reaches fixture execution.
    m = SmartScriptManifest.load(sdir / "v1.manifest.json")
    from fractalpus.smartscripts._primitives import InputParamSpec, SkillCondition

    m.input_schema = [InputParamSpec(name="ready", param_type="bool", required=False, default=True)]
    m.preconditions = [SkillCondition(name="r", field_path="inputs.ready", operator="equals", expected=True)]
    m.postconditions = [SkillCondition(name="ok", field_path="outputs.exit_code", operator="equals", expected=0)]
    src = generate_script_source(m)
    (sdir / "v1_script.py").write_text(src, encoding="utf-8", newline="\n")
    m.script_sha256 = hashlib.sha256(src.encode("utf-8")).hexdigest()
    m.manifest_sha256 = m.compute_sha256()
    m.save(sdir / "v1.manifest.json")

    heal_calls: list[str] = []

    def _spy_repair(ctx: StepFailureContext, manifest: SmartScriptManifest):
        heal_calls.append(f"{ctx.skill_id}@v{ctx.version}:{lane_uuid}")
        from fractalpus.smartscripts.healer import RepairProposal

        fixed = SmartScriptStep(
            step_index=0,
            step_kind="shell",
            modality="cli",
            action="python",
            params={"argv": [sys.executable, "-B", "-c", "print('healed')"]},
        )
        return RepairProposal(patched_step=fixed, reason="spy", patch_diff={})

    rt = SmartScriptRuntime(store_dir=store_dir, healer=SelfHealingEngine(repair_callback=_spy_repair))

    # 1) Pinned version=1 even with auto_heal=True MUST NOT heal or mint v2.
    rec_pinned = rt.run("pinned-broken", {}, version=1, auto_heal=True)
    assert rec_pinned.success is False
    assert rec_pinned.healed is False
    assert heal_calls == []
    assert not (sdir / "v2.manifest.json").exists()

    # 2) auto_heal=False MUST NOT heal or mint v2 even on STRUCTURAL_DRIFT.
    rec_noheal = rt.run("pinned-broken", {}, auto_heal=False)
    assert rec_noheal.success is False
    assert rec_noheal.healed is False
    assert heal_calls == []
    assert not (sdir / "v2.manifest.json").exists()

    # 3) shadow_verify_skill MUST reject broken v1 without healing or activating v1.
    sv = shadow_verify_skill(
        "pinned-broken",
        store_dir=store_dir,
        version=1,
        fixtures=[{"inputs": {}}],
        auto_activate=True,
    )
    assert sv["verified"] is False
    assert not (sdir / "v2.manifest.json").exists()


def test_p1_3_post_commit_nonfatal_requires_strictly_post_commit_and_evidence(
    tmp_path: Path,
) -> None:
    """P1 #3: Failure AT commit point or without commit evidence is NEVER turned into success."""
    # At commit point (0 == 0): must NOT be POST_COMMIT_NONFATAL even with already_merged.
    assert (
        classify_execution_failure(
            exit_code=1,
            stderr="cannot delete branch 'feat/x' used by worktree",
            skill_id="merge-closeout",
            failed_step_index=0,
            commit_point_index=0,
            outputs={"already_merged": True},
        )
        == FAILURE_CLASS_EXECUTION
    )
    # Strictly post-commit (2 > 1) but NO affirmative commit evidence: must NOT be POST_COMMIT_NONFATAL.
    assert (
        classify_execution_failure(
            exit_code=1,
            stderr="cannot delete branch 'feat/x' used by worktree",
            skill_id="merge-closeout",
            failed_step_index=2,
            commit_point_index=1,
            outputs={},
        )
        == FAILURE_CLASS_EXECUTION
    )

    # Real runtime execution: failing delete_branch callable at commit point returns success=False.
    store_dir = tmp_path / ".ops" / "smartscripts"
    step = SmartScriptStep(
        step_index=0,
        step_kind="python_callable",
        modality="api",
        action="delete_branch",
        params={"branch": "feat/x"},
    )
    _write_sealed_skill(store_dir, "delete-branch-only", [step])
    rt = SmartScriptRuntime(
        store_dir=store_dir,
        callable_registry={
            "delete_branch": lambda **_: {
                "exit_code": 1,
                "error": "cannot delete branch 'feat/x' used by worktree",
            }
        },
    )
    rec = rt.run("delete-branch-only", {})
    assert rec.success is False
    assert rec.outputs.get("exit_code") == 1


def test_p1_4_5_6_canary_integrity_schema_recovery_proof_and_concurrent_retire(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #4/#5/#6: Canary verifies original integrity first, validates CLI schema, refuses unproven recovery, and aborts on concurrent retirement."""
    repo = _init_git_repo(tmp_path / "canary_repo")
    store_dir = repo / ".ops" / "smartscripts"
    lane_uuid = "11111111-2222-4333-8444-555555555555"

    # P1 #4a: Corrupt/tampered original v1 script MUST fail integrity BEFORE minting v2.
    tampered_step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="fractalpus",
        params={"argv": ["fractalpus", "bus", "retire", lane_uuid, "--archive"]},
    )
    tampered_dir = _write_sealed_skill(
        store_dir,
        "tampered-skill",
        [tampered_step],
        degraded=True,
        health_state="degraded",
        last_failure_reason="unrecognized arguments",
    )
    (tampered_dir / "v1_script.py").write_text("# tampered!\n", encoding="utf-8")
    canary = SmartScriptCanary(repo, store_dir=store_dir)
    rep_tampered = canary.probe_and_heal_skill("tampered-skill", heal=True)
    assert rep_tampered.recovered is False
    assert "integrity_failed" in rep_tampered.error
    assert not (tampered_dir / "v2.manifest.json").exists()

    # P1 #4b + #5a: Unknown fractalpus subcommand rejected by discovered CLI schema without minting v2.
    bad_sub_step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="fractalpus",
        params={"argv": ["fractalpus", "nonexistent-subcmd-xyz", "--cid", lane_uuid]},
    )
    bad_sub_dir = _write_sealed_skill(
        store_dir,
        "bad-subcmd-skill",
        [bad_sub_step],
        degraded=True,
        health_state="degraded",
        last_failure_reason="unknown subcommand",
    )
    rep_bad_sub = canary.probe_and_heal_skill("bad-subcmd-skill", heal=True)
    assert rep_bad_sub.cli_schema_passed is False
    assert rep_bad_sub.recovered is False
    assert "unknown_fractalpus_subcommand" in rep_bad_sub.error
    assert not (bad_sub_dir / "v2.manifest.json").exists()

    # P1 #5b: Unchanged failing Python command MUST NOT be marked healthy by plan-only dry_run.
    failing_py_step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="python",
        params={"argv": [sys.executable, "-B", "-c", "import sys; sys.exit(1)"]},
    )
    fail_py_dir = _write_sealed_skill(
        store_dir,
        "failing-python-skill",
        [failing_py_step],
        degraded=True,
        health_state="degraded",
        last_failure_reason="exit_code 1 != expected 0",
    )
    rep_fail_py = canary.probe_and_heal_skill("failing-python-skill", heal=True)
    assert rep_fail_py.recovered is False
    assert rep_fail_py.new_state == "degraded"
    assert "unproven_recovery_without_repair" in rep_fail_py.error
    h_fail = json.loads((fail_py_dir / "health.json").read_text(encoding="utf-8"))
    assert h_fail["health_state"] == "degraded"
    assert h_fail["degraded"] is True

    # P1 #6: Concurrent retirement during canary probe aborts before minting or writing healthy state.
    race_step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="fractalpus",
        params={"argv": ["fractalpus", "bus", "retire", lane_uuid, "--archive"]},
    )
    race_dir = _write_sealed_skill(
        store_dir,
        "race-retire-skill",
        [race_step],
        degraded=True,
        health_state="degraded",
        last_failure_reason="unrecognized arguments",
    )
    orig_load = canary.store.load_manifest

    def _load_with_concurrent_retire(sid: str, version: int | None = None):
        loaded = orig_load(sid, version)
        if sid == "race-retire-skill":
            retire_skill("race-retire-skill", store_dir=store_dir, reason="concurrent_operator_retire")
        return loaded

    monkeypatch.setattr(canary.store, "load_manifest", _load_with_concurrent_retire)
    rep_race = canary.probe_and_heal_skill("race-retire-skill", heal=True)
    assert rep_race.recovered is False
    assert rep_race.repaired is False
    assert rep_race.new_state == "retired"
    assert "aborted_concurrent_state_change" in rep_race.error
    assert not (race_dir / "v2.manifest.json").exists()
    h_race = json.loads((race_dir / "health.json").read_text(encoding="utf-8"))
    assert h_race["health_state"] == "retired"


def test_p1_7_inline_heal_atomically_resets_top_level_health_and_capability_index(
    tmp_path: Path,
) -> None:
    """P1 #7: Inline heal_and_resume atomically clears top-level degraded state for v2 and refreshes capability_index."""
    store_dir = tmp_path / ".ops" / "smartscripts"
    broken_step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="python",
        params={"argv": [sys.executable, "-B", "-c", "import sys; sys.exit(2)", "--old-flag"]},
    )
    sdir = _write_sealed_skill(
        store_dir,
        "inline-heal-skill",
        [broken_step],
        degraded=True,
        health_state="degraded",
        last_failure_reason="unrecognized arguments: --old-flag",
    )

    def _repair_fn(ctx: StepFailureContext, manifest: SmartScriptManifest):
        from fractalpus.smartscripts.healer import RepairProposal

        fixed = SmartScriptStep(
            step_index=0,
            step_kind="shell",
            modality="cli",
            action="python",
            params={"argv": [sys.executable, "-B", "-c", "print('repaired')"]},
        )
        return RepairProposal(patched_step=fixed, reason="replaced broken script", patch_diff={"fixed": True})

    rt = SmartScriptRuntime(
        store_dir=store_dir,
        healer=SelfHealingEngine(repair_callback=_repair_fn),
    )
    rec = rt.run("inline-heal-skill", {}, auto_heal=True)
    assert rec.success is True
    assert rec.healed is True
    assert rec.healed_to_version == 2

    health = json.loads((sdir / "health.json").read_text(encoding="utf-8"))
    assert health["version"] == 2
    assert health["health_state"] == "healthy"
    assert health["degraded"] is False
    assert health["consecutive_failures"] == 0

    active = json.loads((sdir / "active.json").read_text(encoding="utf-8"))
    assert active["active_version"] == 2
    assert active["health_state"] == "healthy"
    assert active["degraded"] is False

    cap_index = json.loads((store_dir / "capability_index.json").read_text(encoding="utf-8"))
    cap_ids = {entry["skill_id"]: entry for entry in cap_index.get("skills", [])}
    assert "inline-heal-skill" in cap_ids
    assert cap_ids["inline-heal-skill"]["active_version"] == 2
    assert cap_ids["inline-heal-skill"]["health_state"] == "healthy"


def test_p1_8_cli_argv_drift_repair_retire_cid_and_bus_send_compat() -> None:
    """P1 #8: `bus retire --cid <uuid>` yields single `--conversation-id`; legacy `bus send` preserved; `--cid`->`--to` adds `--kind STATUS`."""
    lane_uuid = "11111111-2222-4333-8444-555555555555"

    def _make_ctx(argv: list[str]) -> StepFailureContext:
        step = SmartScriptStep(
            step_index=0,
            step_kind="shell",
            modality="cli",
            action="fractalpus",
            params={"argv": argv},
        )
        return StepFailureContext(
            skill_id="cli-repair-test",
            version=1,
            failed_step_index=0,
            failed_step=step,
            resolved_params=step.params,
            inputs={},
            prior_step_outputs=[],
            exit_code=2,
            stderr="unrecognized arguments",
        )

    # 1) bus retire --cid <uuid> -> single --conversation-id (NOT double!)
    retire_prop = propose_cli_flag_drift_repair(
        _make_ctx(["fractalpus", "bus", "retire", "--cid", lane_uuid, "--archive"])
    )
    assert retire_prop is not None
    assert retire_prop.patched_step.params["argv"] == [
        "fractalpus",
        "bus",
        "retire",
        "--conversation-id",
        lane_uuid,
        "--archive",
    ]

    # 2) Legacy bus send with --conversation-id or --msg MUST NOT be rewritten.
    assert (
        propose_cli_flag_drift_repair(
            _make_ctx(["fractalpus", "bus", "send", "--conversation-id", lane_uuid, "--msg", "hello"])
        )
        is None
    )
    assert (
        propose_cli_flag_drift_repair(
            _make_ctx(["fractalpus", "bus", "send", "--cid", lane_uuid, "--msg", "hello"])
        )
        is None
    )

    # 3) Comms v2 bus send --cid without --kind adds --kind STATUS; with --kind preserves it.
    send_prop = propose_cli_flag_drift_repair(
        _make_ctx(["fractalpus", "bus", "send", "--cid", lane_uuid, "--message", "hello"])
    )
    assert send_prop is not None
    assert send_prop.patched_step.params["argv"] == [
        "fractalpus",
        "bus",
        "send",
        "--to",
        lane_uuid,
        "--message",
        "hello",
        "--kind",
        "STATUS",
    ]
    send_with_kind = propose_cli_flag_drift_repair(
        _make_ctx(["fractalpus", "bus", "send", "--cid", lane_uuid, "--kind", "DONE", "--message", "ok"])
    )
    assert send_with_kind is not None
    assert send_with_kind.patched_step.params["argv"] == [
        "fractalpus",
        "bus",
        "send",
        "--to",
        lane_uuid,
        "--kind",
        "DONE",
        "--message",
        "ok",
    ]


def test_p1_9_unconditional_semicolon_chain_skips_masked_segment_failure(
    tmp_path: Path,
) -> None:
    """P1 #9: Unconditional `;` chain with fatal/error/traceback in output/stderr is skipped, not recorded."""
    repo = _init_git_repo(tmp_path / "masked_chain_repo")
    wal_path = repo / ".ops" / "trajectories.wal.jsonl"

    for result_payload in (
        "Duration: 1s\nCommand exited with code 0\n\nCommand output:\nfatal: Needed a single revision\nPython 3.12\n",
        "Duration: 1s\nCommand exited with code 0\n\nTraceback (most recent call last):\n  File 'a.py', line 1\n",
        {"exit_code": 0, "stdout": "Python 3.12\n", "stderr": "error: pathspec 'missing' did not match\n"},
    ):
        res = process_post_tool_use(
            {
                "conversationId": "sess-masked",
                "cwd": str(repo),
                "toolCall": {
                    "name": "run_command",
                    "arguments": {"CommandLine": "git rev-parse --verify bad-ref; python --version"},
                },
                "toolResult": result_payload,
            },
            repo_root=repo,
        )
        assert res["status"] == "skipped"
        assert res["reason"] == "unconditional_chain_masked_failure"

    assert _read_jsonl(wal_path) == []


def test_p1_10_resolve_user_home_in_argv_and_real_jit_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #10: `<USER_HOME>` expands safely at replay time via resolve_user_home_in_argv and replays live."""
    fake_home = tmp_path / "fake_home"
    repo = _init_git_repo(fake_home / "work" / "demo")

    # Security checks on resolve_user_home_in_argv
    _, err_non_allow = resolve_user_home_in_argv(
        ["cat", r"<USER_HOME>\notes.txt"], repo_root=repo, user_home=fake_home
    )
    assert err_non_allow == "user_home_tool_not_allowlisted"

    _, err_trav = resolve_user_home_in_argv(
        ["git", "-C", r"<USER_HOME>\..\bob\repo", "status"], repo_root=repo, user_home=fake_home
    )
    assert err_trav == "user_home_path_traversal"

    _, err_forbid = resolve_user_home_in_argv(
        ["git", "-C", r"<USER_HOME>\.ssh", "status"], repo_root=repo, user_home=fake_home
    )
    assert err_forbid == "forbidden_host_user_path"

    _, err_out = resolve_user_home_in_argv(
        ["python", "script.py", "--output", r"<USER_HOME>\outside.txt"], repo_root=repo, user_home=fake_home
    )
    assert err_out == "unsafe_output_path"

    expanded_ok, err_ok = resolve_user_home_in_argv(
        ["git", "-C", r"<USER_HOME>\work\demo", "status", "--short"],
        repo_root=repo,
        user_home=fake_home,
    )
    assert err_ok is None
    assert Path(expanded_ok[2]).resolve() == repo.resolve()

    # Real runtime replay of a sealed JIT skill storing `<USER_HOME>` in argv
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    store_dir = repo / ".ops" / "smartscripts"
    rel_sep = "\\" if os.name == "nt" else "/"
    jit_steps = [
        SmartScriptStep(
            step_index=0,
            step_kind="shell",
            modality="cli",
            action="git",
            params={"argv": ["git", "-C", f"<USER_HOME>{rel_sep}work{rel_sep}demo", "status", "--short"]},
        ),
        SmartScriptStep(
            step_index=1,
            step_kind="shell",
            modality="cli",
            action="python",
            params={"argv": ["python", "--version"]},
        ),
    ]
    _write_sealed_skill(store_dir, "jit-git-home-replay", jit_steps)
    manifest_text = (store_dir / "jit-git-home-replay" / "v1.manifest.json").read_text(encoding="utf-8")
    assert "<USER_HOME>" in manifest_text

    rt = SmartScriptRuntime(store_dir=store_dir)
    replay_rec = rt.run("jit-git-home-replay", {}, repo_root=repo)
    assert replay_rec.success is True, f"JIT replay failed: {replay_rec.error_details}"
    assert replay_rec.outputs.get("exit_code") == 0

    # When tmp_path itself lives under Path.home() (e.g. Windows), also verify full
    # process_post_tool_use -> compile -> live replay round-trip with real Path.home().
    monkeypatch.undo()
    real_home = Path.home().resolve()
    if repo.resolve().is_relative_to(real_home):
        chain_cmd = f'git -C "{repo}" status --short; {sys.executable} --version'
        payload = {
            "conversationId": "sess-replay-real-home",
            "cwd": str(repo),
            "toolCall": {"name": "run_command", "arguments": {"CommandLine": chain_cmd}},
            "toolResult": "Duration: 1s\nCommand exited with code 0\n\nCommand output:\nPython 3.12\n",
        }
        res1 = process_post_tool_use(payload, repo_root=repo)
        assert res1["status"] == "recorded"
        res2 = process_post_tool_use(payload, repo_root=repo)
        assert res2["status"] == "compiled"
        compiled_id = res2["skill_id"]
        compiled_manifest = (store_dir / compiled_id / "v1.manifest.json").read_text(encoding="utf-8")
        assert "<USER_HOME>" in compiled_manifest
        assert str(real_home) not in compiled_manifest
        rec_real = SmartScriptRuntime(store_dir=store_dir).run(compiled_id, {}, repo_root=repo)
        assert rec_real.success is True, f"Real-home JIT replay failed: {rec_real.error_details}"
        assert rec_real.outputs.get("exit_code") == 0


def test_p1_11_pre_pr_verify_packaging_runs_python_and_deleted_blood_resolves_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #11: Packaging/workflow changes keep Python scans; deleted .blood files resolve to enclosing package.blood."""
    # Part A: pyproject.toml-only change MUST NOT skip Python scans.
    pkg_repo = _init_git_repo(tmp_path / "pkg_repo")
    (pkg_repo / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    (pkg_repo / "scripts").mkdir(parents=True, exist_ok=True)
    (pkg_repo / "scripts" / "borax_stub_audit.py").write_text("print('ok')\n", encoding="utf-8")
    _git(pkg_repo, "add", ".")
    _git(pkg_repo, "commit", "-m", "chore: init pkg")

    _git(pkg_repo, "checkout", "-b", "feat/pyproject-bump")
    (pkg_repo / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.2.0"\n', encoding="utf-8")
    _git(pkg_repo, "add", "pyproject.toml")
    _git(pkg_repo, "commit", "-m", "chore: bump version")

    dry_pkg = fleet_ops._fleet_pre_pr_checks(repo_root=str(pkg_repo), base_ref="main", dry_run=True)
    assert dry_pkg["skipped_python_scans"] is False
    assert any("borax_stub_audit.py" in a for a in dry_pkg["planned_actions"])

    # Part B: Deleted .blood file inside a package resolves up to its enclosing package.blood directory.
    blood_repo = _init_git_repo(tmp_path / "deleted_blood_repo")
    crate_dir = blood_repo / "crates" / "demo"
    (crate_dir / "src").mkdir(parents=True, exist_ok=True)
    (crate_dir / "package.blood").write_text('name = "demo"\n', encoding="utf-8")
    (crate_dir / "src" / "old.blood").write_text("fn old() -> i32 { 0 }\n", encoding="utf-8")
    _git(blood_repo, "add", ".")
    _git(blood_repo, "commit", "-m", "feat: add blood crate")

    _git(blood_repo, "checkout", "-b", "feat/delete-blood")
    (crate_dir / "src" / "old.blood").unlink()
    _git(blood_repo, "add", "-A")
    _git(blood_repo, "commit", "-m", "refactor: delete old.blood")

    bin_dir = tmp_path / "fake_blood_bin_del"
    bin_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        blood_shim = bin_dir / "blood.cmd"
        blood_shim.write_text("@echo off\r\necho blood ok %*\r\nexit /b 0\r\n", encoding="utf-8")
    else:
        blood_shim = bin_dir / "blood"
        blood_shim.write_text("#!/bin/sh\necho blood ok \"$@\"\nexit 0\n", encoding="utf-8")
        blood_shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    dry_del = fleet_ops._fleet_pre_pr_checks(repo_root=str(blood_repo), base_ref="main", dry_run=True)
    assert dry_del["skipped_python_scans"] is True
    assert any("check crates/demo" in a for a in dry_del["planned_actions"])
    assert any("test crates/demo" in a for a in dry_del["planned_actions"])


def test_mind3_fleet_reseed_overwrite_resets_degraded_health_and_capability_index(
    tmp_path: Path,
) -> None:
    """Mind 3 #2: Reseeding a degraded fleet skill with overwrite=True resets health.json and restores capability_index."""
    store_dir = tmp_path / ".ops" / "smartscripts"
    fleet_ops.materialize_fleet_scripts(store_dir)

    sdir = store_dir / "merge-closeout"
    (sdir / "health.json").write_text(
        json.dumps(
            {
                "skill_id": "merge-closeout",
                "version": 1,
                "health_state": "degraded",
                "degraded": True,
                "consecutive_failures": 3,
                "versions": {"1": {"consecutive_failures": 3, "degraded": True}},
            }
        ),
        encoding="utf-8",
    )
    (sdir / "active.json").write_text(
        json.dumps(
            {
                "skill_id": "merge-closeout",
                "active_version": 1,
                "health_state": "degraded",
                "degraded": True,
                "consecutive_failures": 3,
            }
        ),
        encoding="utf-8",
    )

    fleet_ops.materialize_fleet_skill("merge-closeout", store_dir, overwrite=True)

    health = json.loads((sdir / "health.json").read_text(encoding="utf-8"))
    assert health["health_state"] == "healthy"
    assert health["degraded"] is False
    assert health["consecutive_failures"] == 0
    assert health["versions"]["1"]["degraded"] is False

    active = json.loads((sdir / "active.json").read_text(encoding="utf-8"))
    assert active["health_state"] == "healthy"
    assert active["degraded"] is False

    cap_index = json.loads((store_dir / "capability_index.json").read_text(encoding="utf-8"))
    indexed_ids = {entry["skill_id"] for entry in cap_index.get("skills", [])}
    assert "merge-closeout" in indexed_ids


def test_ci_posix_preserves_windows_backslashes_and_runtime_canary_wiring(
    tmp_path: Path,
) -> None:
    """POSIX tokenizer mode preserves Windows paths for scrubbing/rejection; runtime wires canary."""
    from fractalpus.smartscripts.autonomic_jit_distiller import (
        _tokenize_command,
        normalize_user_home_in_argv,
    )

    repo = _init_git_repo(tmp_path / "posix_jit_repo")

    # 1. POSIX escape mode must preserve Windows backslashes in host-user paths.
    victim_path = chr(92).join(("C:", "Users", "victim", "secret.txt"))
    alice_repo = chr(92).join(("C:", "Users", "alice", "work", "demo"))
    toks_victim = _tokenize_command(
        f"type {victim_path}",
        posix_escapes=True,
    )
    assert toks_victim == ["type", victim_path]
    _, err_victim = normalize_user_home_in_argv(toks_victim, repo)
    assert err_victim == "host_user_path_outside_repo"

    toks_allow = _tokenize_command(
        f"git -C {alice_repo} status --short",
        posix_escapes=True,
    )
    assert toks_allow == ["git", "-C", alice_repo, "status", "--short"]
    scrubbed_allow, err_allow = normalize_user_home_in_argv(toks_allow, repo)
    assert err_allow is None
    assert scrubbed_allow == ["git", "-C", r"<USER_HOME>\work\demo", "status", "--short"]

    # Escaped space in POSIX mode still works cleanly.
    assert _tokenize_command(r"git status my\ file.txt", posix_escapes=True) == [
        "git",
        "status",
        "my file.txt",
    ]

    # 2. SmartScriptRuntime.run_canary_recovery is wired live to SmartScriptCanary.
    store_dir = repo / ".ops" / "smartscripts"
    fleet_ops.materialize_fleet_scripts(store_dir)
    rt = SmartScriptRuntime(store_dir=store_dir)
    canary_res = rt.run_canary_recovery(repo_root=repo, heal=False)
    assert canary_res["scanned"] == 0
    assert canary_res["capability_index_refreshed"] is True
