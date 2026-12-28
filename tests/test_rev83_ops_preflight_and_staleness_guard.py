"""Behavioral tests for PreInvocation shift_staleness_guard parity, release train preflight, dirty-tree handling, and contrib_ship_cell worktree cleanup."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import time
from typing import Any

import pytest

from fractalpus import organ_activation_audit, release_train, worktree_ops
from fractalpus.autopilot.subsystems import release_train as rt_sub
from fractalpus.commands.cli_cells import contrib_ship_cell
from hooks import native_cutover, pre_invocation_dispatcher


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    full_env = dict(os.environ)
    full_env.setdefault("GIT_AUTHOR_NAME", "Test User")
    full_env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    full_env.setdefault("GIT_COMMITTER_NAME", "Test User")
    full_env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    if env:
        full_env.update(env)
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=full_env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path, *, tag: str = "v5.3.0", version: str = "5.3.0", tag_epoch: int) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "add", ".")
    date_env = {
        "GIT_AUTHOR_DATE": f"{tag_epoch} +0000",
        "GIT_COMMITTER_DATE": f"{tag_epoch} +0000",
    }
    _git(repo, "commit", "-m", f"chore: initial {tag}", env=date_env)
    _git(repo, "tag", tag)
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return repo


def _add_commit(repo: Path, message: str, *, epoch: int, filename: str) -> str:
    target = repo / filename
    target.write_text(message + "\n", encoding="utf-8")
    _git(repo, "add", filename)
    date_env = {
        "GIT_AUTHOR_DATE": f"{epoch} +0000",
        "GIT_COMMITTER_DATE": f"{epoch} +0000",
    }
    _git(repo, "commit", "-m", message, env=date_env)
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", sha)
    return sha


def _green_ci(_repo: Path, *, head_sha: str | None = None) -> dict[str, object]:
    return {
        "ok": True,
        "status": "completed",
        "conclusion": "success",
        "head_sha": head_sha,
        "reason": "ci_green",
    }


def test_pre_invocation_runs_shift_staleness_guard_even_when_native_certified_s0(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps({"role": "SYSTEM", "type": "CHECKPOINT", "status": "DONE"}) + "\n",
        encoding="utf-8",
    )

    def _fake_native_phase(
        phase: str,
        payload: dict[str, Any],
        **_kwargs: Any,
    ) -> native_cutover.NativeHookResult:
        return native_cutover.NativeHookResult(
            ok=True,
            phase=phase,
            response={},
            certified_s0=True,
            reason="certified",
        )

    monkeypatch.setattr(native_cutover, "try_native_hook_phase", _fake_native_phase)
    monkeypatch.setattr(native_cutover, "is_double_check_s0_enabled", lambda: False)
    monkeypatch.delenv("FRACTALPUS_DISABLE_SHIFT_STALENESS_BLOCK", raising=False)

    payload = {
        "hookEventName": "PreInvocation",
        "conversationId": "11111111-2222-3333-4444-555555555555",
        "cwd": str(tmp_path),
        "artifactDirectoryPath": str(artifact_dir),
        "transcriptPath": str(transcript),
        "initialNumSteps": 320,
    }
    resp = pre_invocation_dispatcher.dispatch_pre_invocation(payload, allow_native=True)
    rendered = json.dumps(resp)
    assert "SHIFT-STALENESS WATCHDOG: RED" in rendered
    assert "[FRACTAL-TOPOLOGY GUARD]" not in rendered


def test_release_train_publish_tag_fails_fast_on_organ_wiring_preflight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = int(time.time()) - 3600
    repo = _init_repo(tmp_path, tag="v5.3.0", version="5.3.0", tag_epoch=now)
    dist = tmp_path / "dist"
    dist.mkdir()
    (repo / "fractalpus").mkdir()
    (repo / "fractalpus" / "organ_activation_audit.py").write_text("# stub\n", encoding="utf-8")

    wheel = dist / "fractalpus-5.3.1-py3-none-any.whl"
    wheel.write_bytes(b"wheel-bytes")
    sha = release_train._sha256_file(wheel)
    (dist / "SHA256SUMS.txt").write_text(f"{sha}  {wheel.name}\n", encoding="utf-8")
    (dist / "fractalpus-5.3.1-provenance.json").write_text(
        json.dumps({"predicate": {"receipts": {"canary_passed": True}}}),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        organ_activation_audit,
        "run_organ_activation_audit",
        lambda *_a, **_kw: {"ok": False, "failing_organs": ["unwired_organ"], "summary": {}},
    )

    git_calls: list[list[str]] = []

    def _runner(cmd: list[str], cwd: str | None = None) -> release_train.CommandResult:
        git_calls.append(list(cmd))
        return release_train.CommandResult(returncode=0, stdout="", stderr="")

    ctrl = release_train.ReleaseTrainController(
        release_train.ReleaseTrainConfig(
            version="5.3.1",
            repo_root=repo,
            dist_dir=dist,
            dry_run=False,
        ),
        runner=_runner,
    )
    with pytest.raises(RuntimeError, match="Organ wiring preflight"):
        ctrl.publish_tag()
    assert not any(cmd[:2] == ["git", "tag"] for cmd in git_calls)


def test_continuous_release_train_preflight_blocks_cut_before_executor(tmp_path: Path) -> None:
    now = 1_700_000_000
    repo = _init_repo(tmp_path, tag="v5.3.0", version="5.3.0", tag_epoch=now - 3600)
    rt_sub.save_release_train_config(repo, {"enabled": True, "min_commits": 1, "cooldown_minutes": 0})
    _add_commit(repo, "fix: patch", epoch=now - 60, filename="patch.txt")

    called: list[str] = []

    def _exec(_r: Path, ver: str, _sha: str) -> dict[str, Any]:
        called.append(ver)
        return {"ok": True, "version": ver, "publication_verified": True}

    res = rt_sub.run_release_train_tick(
        repo,
        dry_run=False,
        clock=lambda: now,
        ci_checker=_green_ci,
        release_executor=_exec,
        organ_wiring_checker=lambda _r: {
            "ok": False,
            "reason": "organ_wiring_failed:['demo_organ']",
        },
    )
    assert res["ok"] is False
    assert res["action_taken"] == "preflight_failed"
    assert res["skip_reason"] == "organ_wiring_failed"
    assert res["status"] == "error"
    assert called == []


def test_continuous_release_train_dirty_tree_allows_local_untracked_but_blocks_tracked_changes(
    tmp_path: Path,
) -> None:
    now = 1_700_000_000
    repo = _init_repo(tmp_path, tag="v5.3.0", version="5.3.0", tag_epoch=now - 3600)
    rt_sub.save_release_train_config(repo, {"enabled": True, "min_commits": 1, "cooldown_minutes": 0})
    _add_commit(repo, "fix: patch", epoch=now - 60, filename="patch.txt")

    # Local untracked AGENTS.md and .ops/ state must NOT stall the release train.
    (repo / "AGENTS.md").write_text("# Local cartridge\n", encoding="utf-8")
    (repo / ".ops" / "local.json").write_text("{}", encoding="utf-8")

    r_ok = rt_sub.run_release_train_tick(
        repo,
        dry_run=True,
        clock=lambda: now,
        ci_checker=_green_ci,
    )
    assert r_ok["action_taken"] == "dry_run_would_cut"
    assert r_ok["skip_reason"] is None

    # Tracked modification (M) MUST still fail closed.
    (repo / "README.md").write_text("# Modified\n", encoding="utf-8")
    r_mod = rt_sub.run_release_train_tick(
        repo,
        dry_run=True,
        force=True,
        clock=lambda: now,
        ci_checker=_green_ci,
    )
    assert r_mod["action_taken"] == "none"
    assert r_mod["skip_reason"] == "dirty_working_tree"
    _git(repo, "checkout", "--", "README.md")

    # Staged deletion (D) MUST still fail closed.
    _git(repo, "rm", "README.md")
    r_del = rt_sub.run_release_train_tick(
        repo,
        dry_run=True,
        force=True,
        clock=lambda: now,
        ci_checker=_green_ci,
    )
    assert r_del["action_taken"] == "none"
    assert r_del["skip_reason"] == "dirty_working_tree"


def test_contrib_ship_cell_uses_worktree_ops_remove_worktree_safe_directly(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[tuple[str, bool]] = []

    def _fake_remove(path: str | Path, **kwargs: Any) -> dict[str, Any]:
        calls.append((str(path), bool(kwargs.get("dry_run"))))
        return {"ok": True, "removed": False, "dry_run": bool(kwargs.get("dry_run"))}

    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "merge-tree"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="tree\n", stderr="")
        if cmd[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "state": "OPEN",
                        "mergeable": "MERGEABLE",
                        "headRefName": "fix/demo",
                        "headRefOid": "abc123",
                        "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                    }
                ),
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(worktree_ops, "remove_worktree_safe", _fake_remove)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    args = argparse.Namespace(
        pr="42",
        base="main",
        repo=None,
        dry_run=True,
        json=True,
        allow_offline_checks=False,
        check_receipt=None,
        close_issue=[],
        worktree="D:/tmp-wt-42",
        post_sha_issue=None,
    )
    rc = contrib_ship_cell.cmd_ship(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["steps"]["worktree_cleanup"]["ok"] is True
    assert payload["warnings"] == []
    assert calls == [("D:/tmp-wt-42", True)]
