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
    sanitize_and_parse_command,
    split_and_sanitize_shell_chain,
)
from fractalpus.smartscripts.canary import run_smartscript_canary
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    generate_script_source,
)
from fractalpus.smartscripts.healer import (
    StepFailureContext,
    propose_cli_flag_drift_repair,
)
from fractalpus.smartscripts.runtime import (
    DEFAULT_DEGRADE_AFTER,
    FAILURE_CLASS_POST_COMMIT_NONFATAL,
    FAILURE_CLASS_STRUCTURAL_DRIFT,
    FAILURE_CLASS_TRANSIENT,
    TRANSIENT_DEGRADE_THRESHOLD,
    SmartScriptRuntime,
    classify_execution_failure,
    is_half_open_probe_due,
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
    eff_rows = [r for r in ledger_rows if r.get("state") == "effective"]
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
