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

from fractalpus import release_train, worktree_ops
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
        json.dumps({"source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE"}) + "\n",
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
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", os.devnull)
    monkeypatch.delenv("FRACTALPUS_DISABLE_SHIFT_STALENESS_BLOCK", raising=False)

    payload = {
        "hookEventName": "PreInvocation",
        "conversationId": "11111111-2222-3333-4444-555555555555",
        "cwd": str(tmp_path),
        "artifactDirectoryPath": str(artifact_dir),
        "transcriptPath": str(transcript),
        "initialNumSteps": 1200,
    }
    resp = pre_invocation_dispatcher.dispatch_pre_invocation(payload, allow_native=True)
    rendered = json.dumps(resp)
    assert "SHIFT-STALENESS WATCHDOG: RED" in rendered
    assert "[FRACTAL-TOPOLOGY GUARD]" not in rendered


def test_release_train_preflight_fails_closed_when_audit_module_missing(tmp_path: Path) -> None:
    now = int(time.time()) - 3600
    repo = _init_repo(tmp_path, tag="v5.3.0", version="5.3.0", tag_epoch=now)
    res = release_train.run_organ_wiring_preflight(repo)
    assert res["ok"] is False
    assert res["ran"] is False
    assert res["reason"] == "organ_activation_audit_missing"


def test_release_train_preflight_audits_immutable_target_sha_isolated(tmp_path: Path) -> None:
    now = int(time.time()) - 3600
    repo = _init_repo(tmp_path, tag="v5.3.0", version="5.3.0", tag_epoch=now)
    pkg = repo / "fractalpus"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "organ_activation_audit.py").write_text(
        "import json\n"
        "from pathlib import Path\n"
        "if __name__ == '__main__':\n"
        "    print(json.dumps({'ok': True, 'failing_organs': [], 'summary': {'src': str(Path(__file__).resolve())}}))\n",
        encoding="utf-8",
    )
    _git(repo, "add", "fractalpus")
    _git(repo, "commit", "-m", "feat: add organ_activation_audit")
    good_sha = _git(repo, "rev-parse", "HEAD")

    # Mutate operator working tree to fail — auditing good_sha MUST still pass.
    (pkg / "organ_activation_audit.py").write_text(
        "import json, sys\n"
        "if __name__ == '__main__':\n"
        "    print(json.dumps({'ok': False, 'failing_organs': ['operator_dirty'], 'summary': {}}))\n"
        "    sys.exit(1)\n",
        encoding="utf-8",
    )
    res_good = release_train.run_organ_wiring_preflight(repo, target_sha=good_sha)
    assert res_good["ok"] is True
    assert res_good["ran"] is True
    assert res_good["target_sha"] == good_sha
    assert str(repo.resolve()) not in str(res_good["summary"]["src"])

    # Auditing the operator working tree directly MUST fail closed.
    res_bad = release_train.run_organ_wiring_preflight(repo)
    assert res_bad["ok"] is False
    assert res_bad["failing_organs"] == ["operator_dirty"]


def test_release_train_publish_tag_fails_fast_on_organ_wiring_preflight(
    tmp_path: Path,
) -> None:
    now = int(time.time()) - 3600
    repo = _init_repo(tmp_path, tag="v5.3.0", version="5.3.0", tag_epoch=now)
    dist = tmp_path / "dist"
    dist.mkdir()
    pkg = repo / "fractalpus"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "organ_activation_audit.py").write_text(
        "import json, sys\n"
        "if __name__ == '__main__':\n"
        "    print(json.dumps({'ok': False, 'failing_organs': ['unwired_organ'], 'summary': {}}))\n"
        "    sys.exit(1)\n",
        encoding="utf-8",
    )

    wheel = dist / "fractalpus-5.3.1-py3-none-any.whl"
    wheel.write_bytes(b"wheel-bytes")
    sha = release_train._sha256_file(wheel)
    (dist / "SHA256SUMS.txt").write_text(f"{sha}  {wheel.name}\n", encoding="utf-8")
    (dist / "fractalpus-5.3.1-provenance.json").write_text(
        json.dumps({"predicate": {"receipts": {"canary_passed": True}}}),
        encoding="utf-8",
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


def test_continuous_release_train_preflight_blocks_cut_and_catches_exceptions(
    tmp_path: Path,
) -> None:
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

    def _boom(_r: Path, *, target_sha: str | None = None) -> dict[str, Any]:
        raise RuntimeError(f"checker exploded for {target_sha}")

    res_exc = rt_sub.run_release_train_tick(
        repo,
        dry_run=False,
        clock=lambda: now + 10,
        ci_checker=_green_ci,
        release_executor=_exec,
        organ_wiring_checker=_boom,
    )
    assert res_exc["ok"] is False
    assert res_exc["action_taken"] == "preflight_failed"
    assert res_exc["skip_reason"] == "organ_wiring_failed"
    assert res_exc["status"] == "error"
    assert "RuntimeError: checker exploded" in str(res_exc["error"])
    assert called == []
    persisted = json.loads((repo / rt_sub.STATE_REL_PATH).read_text(encoding="utf-8"))
    assert persisted["action_taken"] == "preflight_failed"
    assert persisted["skip_reason"] == "organ_wiring_failed"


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

    # Tracked modification under .ops/ MUST still fail closed.
    _add_commit(repo, "chore: track ops file", epoch=now - 30, filename=".ops/tracked.json")
    (repo / ".ops" / "tracked.json").write_text('{"dirty": true}\n', encoding="utf-8")
    r_ops_mod = rt_sub.run_release_train_tick(
        repo,
        dry_run=True,
        force=True,
        clock=lambda: now,
        ci_checker=_green_ci,
    )
    assert r_ops_mod["action_taken"] == "none"
    assert r_ops_mod["skip_reason"] == "dirty_working_tree"
    _git(repo, "checkout", "--", ".ops/tracked.json")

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


def test_contrib_ship_cell_uses_worktree_ops_remove_worktree_safe_and_propagates_failure(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[tuple[str, str | None, bool]] = []

    def _fake_remove_ok(path: str | Path, **kwargs: Any) -> dict[str, Any]:
        calls.append((str(path), kwargs.get("base_ref"), bool(kwargs.get("dry_run"))))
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

    monkeypatch.setattr(worktree_ops, "remove_worktree_safe", _fake_remove_ok)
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
    assert calls == [("D:/tmp-wt-42", "origin/main", True)]

    def _fake_remove_fail(path: str | Path, **kwargs: Any) -> dict[str, Any]:
        calls.append((str(path), kwargs.get("base_ref"), bool(kwargs.get("dry_run"))))
        return {
            "ok": False,
            "removed": False,
            "reason_code": "unmerged",
            "error": "HEAD is not an ancestor of origin/main",
        }

    monkeypatch.setattr(worktree_ops, "remove_worktree_safe", _fake_remove_fail)
    rc_fail = contrib_ship_cell.cmd_ship(args)
    assert rc_fail == 0
    payload_fail = json.loads(capsys.readouterr().out)
    assert payload_fail["steps"]["worktree_cleanup"]["ok"] is False
    assert "HEAD is not an ancestor of origin/main" in payload_fail["steps"]["worktree_cleanup"]["error"]
    assert any("worktree cleanup failed:" in w for w in payload_fail["warnings"])


def test_release_train_build_and_attest_uses_strict_wiring_not_strict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ReleaseTrainController.build_and_attest() must use strict_wiring=True (matching preflight & release.yml)."""
    import zipfile
    from fractalpus import organ_activation_audit

    now = int(time.time()) - 3600
    repo = _init_repo(tmp_path, tag="v5.3.2", version="5.3.2", tag_epoch=now)
    dist = tmp_path / "dist"
    ops = tmp_path / "ops"
    dist.mkdir()
    ops.mkdir()

    # Sentinel file so ReleaseTrainController invokes the organ audit gate.
    pkg = repo / "fractalpus"
    pkg.mkdir()
    (pkg / "organ_activation_audit.py").write_text("# sentinel\n", encoding="utf-8")

    captured: list[dict[str, Any]] = []

    def _fake_audit(repo_root: Path | str | None = None, **kwargs: Any) -> dict[str, Any]:
        captured.append({"repo_root": repo_root, **kwargs})
        if kwargs.get("strict"):
            return {
                "ok": False,
                "failing_organs": ["auto_transmission"],
                "summary": {"strict_mode": True},
            }
        return {
            "ok": True,
            "failing_organs": [],
            "summary": {"strict_wiring": bool(kwargs.get("strict_wiring"))},
        }

    monkeypatch.setattr(organ_activation_audit, "run_organ_activation_audit", _fake_audit)

    def _fake_runner(cmd: list[str], cwd: str | None = None) -> release_train.CommandResult:
        if any("build" in str(part) for part in cmd):
            whl = dist / "fractalpus-5.3.3-py3-none-any.whl"
            with zipfile.ZipFile(whl, "w") as zf:
                zf.writestr(
                    "fractalpus-5.3.3.dist-info/METADATA",
                    "Metadata-Version: 2.1\nName: fractalpus\nVersion: 5.3.3\n",
                )
        return release_train.CommandResult(returncode=0, stdout="", stderr="")

    ctrl = release_train.ReleaseTrainController(
        release_train.ReleaseTrainConfig(
            version="5.3.3",
            repo_root=repo,
            dist_dir=dist,
            ops_dir=ops,
            dry_run=True,
            skip_canary=True,
        ),
        runner=_fake_runner,
    )
    ctrl.commit_sha = "a" * 40
    ctrl.build_and_attest()

    assert len(captured) == 1
    assert captured[0]["strict"] is False
    assert captured[0]["strict_wiring"] is True
    assert captured[0]["include_downstream_init"] is True


def test_release_train_canary_env_isolates_host_python_and_preserves_tools(
    tmp_path: Path,
) -> None:
    """canary_env must isolate VIRTUAL_ENV/PATH from host Python/conda while keeping git/gh dirs."""
    venv_dir = tmp_path / "canary-venv"
    bin_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
    canary_home = tmp_path / "canary-home"
    host_conda = tmp_path / "miniconda3"
    host_conda_scripts = host_conda / "Scripts"
    host_extra_py = tmp_path / "other-python"
    tool_dir = tmp_path / "tools-bin"
    os_dir = tmp_path / "system-bin"
    for d in (bin_dir, canary_home, host_conda, host_conda_scripts, host_extra_py, tool_dir, os_dir):
        d.mkdir(parents=True)

    py_name = "python.exe" if os.name == "nt" else "python3"
    git_name = "git.exe" if os.name == "nt" else "git"
    gh_name = "gh.exe" if os.name == "nt" else "gh"
    (host_conda / py_name).write_text("", encoding="utf-8")
    (host_extra_py / py_name).write_text("", encoding="utf-8")
    (tool_dir / git_name).write_text("", encoding="utf-8")
    (tool_dir / gh_name).write_text("", encoding="utf-8")

    # Even if a dir under CONDA_PREFIX happens to contain git, it must be stripped.
    (host_conda_scripts / git_name).write_text("", encoding="utf-8")

    base_env = {
        "PATH": os.pathsep.join(
            [str(host_conda), str(host_conda_scripts), str(host_extra_py), str(tool_dir), str(os_dir)]
        ),
        "CONDA_PREFIX": str(host_conda),
        "CONDA_PREFIX_1": str(host_conda / "envs" / "base"),
        "CONDA_DEFAULT_ENV": "base",
        "CONDA_PYTHON_EXE": str(host_conda / py_name),
        "CONDA_SHLVL": "1",
        "PYTHONPATH": str(tmp_path / "host-site"),
        "PYTHONHOME": str(host_conda),
        "VIRTUAL_ENV": str(tmp_path / "old-venv"),
    }
    env = release_train._build_canary_env(venv_dir, bin_dir, canary_home, base_env=base_env)

    assert env["VIRTUAL_ENV"] == str(venv_dir)
    assert env["HOME"] == str(canary_home)
    assert env["USERPROFILE"] == str(canary_home)
    assert env["FRACTALPUS_REGISTRY_PATH"] == str(canary_home / "registry.json")
    for stripped in (
        "CONDA_PREFIX",
        "CONDA_PREFIX_1",
        "CONDA_DEFAULT_ENV",
        "CONDA_PYTHON_EXE",
        "CONDA_SHLVL",
        "PYTHONPATH",
        "PYTHONHOME",
    ):
        assert stripped not in env

    parts = env["PATH"].split(os.pathsep)
    assert parts[0] == str(bin_dir)
    assert str(host_conda) not in parts
    assert str(host_conda_scripts) not in parts
    assert str(host_extra_py) not in parts
    assert str(tool_dir) in parts
    assert str(os_dir) in parts


def test_release_train_sync_versions_runs_living_docs_and_strict_hygiene_before_commit(
    tmp_path: Path,
) -> None:
    """VERSION_BUMP must run sync_living_docs.py --write and check_public_hygiene.py --strict, staging updated docs and failing closed on error."""
    now = int(time.time()) - 3600
    repo = _init_repo(tmp_path, tag="v5.3.3", version="5.3.3", tag_epoch=now)
    (repo / "plugin.json").write_text(json.dumps({"name": "demo", "version": "5.3.3"}) + "\n", encoding="utf-8")
    (repo / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [Unreleased]\n\n## [5.3.4] - 2026-12-27\n\n### Changed\n- fix\n",
        encoding="utf-8",
    )
    (repo / "llms.txt").write_text("# Demo (`5.3.3`)\n", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "AGENT-SETUP.md").write_text("# Setup (`v5.3.3`)\n", encoding="utf-8")
    scripts_dir = repo / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "sync_living_docs.py").write_text("# sentinel\n", encoding="utf-8")
    (scripts_dir / "check_public_hygiene.py").write_text("# sentinel\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "chore: seed living docs and scripts")

    calls: list[list[str]] = []

    def _ok_runner(cmd: list[str], cwd: str | None = None) -> release_train.CommandResult:
        calls.append(list(cmd))
        return release_train.CommandResult(returncode=0, stdout="", stderr="")

    ctrl = release_train.ReleaseTrainController(
        release_train.ReleaseTrainConfig(
            version="5.3.4",
            repo_root=repo,
            dry_run=False,
        ),
        runner=_ok_runner,
    )
    res = ctrl.sync_versions()
    assert res["living_docs_synced"] is True
    assert res["hygiene_checked"] is True
    assert ctrl.state == release_train.ReleaseState.VERSION_BUMP

    sync_idx = next(i for i, c in enumerate(calls) if any("sync_living_docs.py" in p for p in c))
    hygiene_idx = next(i for i, c in enumerate(calls) if any("check_public_hygiene.py" in p for p in c))
    stage_idx = next(i for i, c in enumerate(calls) if c[:2] == ["git", "add"])
    assert "--write" in calls[sync_idx]
    assert "--expected-version" in calls[sync_idx]
    assert "5.3.4" in calls[sync_idx]
    assert "--strict" in calls[hygiene_idx]
    assert sync_idx < hygiene_idx < stage_idx
    assert calls[stage_idx] == ["git", "add", "-u"]

    # Fail closed if sync_living_docs.py exits non-zero (must never stage/commit).
    fail_sync_calls: list[list[str]] = []

    def _fail_sync_runner(cmd: list[str], cwd: str | None = None) -> release_train.CommandResult:
        fail_sync_calls.append(list(cmd))
        if any("sync_living_docs.py" in p for p in cmd):
            return release_train.CommandResult(returncode=1, stdout="", stderr="doc drift")
        return release_train.CommandResult(returncode=0, stdout="", stderr="")

    ctrl_fail_sync = release_train.ReleaseTrainController(
        release_train.ReleaseTrainConfig(version="5.3.4", repo_root=repo, dry_run=False),
        runner=_fail_sync_runner,
    )
    with pytest.raises(RuntimeError, match="sync_living_docs.py --write failed"):
        ctrl_fail_sync.sync_versions()
    assert not any(c[:2] == ["git", "add"] for c in fail_sync_calls)
    assert not any(c[:2] == ["git", "commit"] for c in fail_sync_calls)

    # Fail closed if check_public_hygiene.py --strict exits non-zero (must never stage/commit).
    fail_hyg_calls: list[list[str]] = []

    def _fail_hyg_runner(cmd: list[str], cwd: str | None = None) -> release_train.CommandResult:
        fail_hyg_calls.append(list(cmd))
        if any("check_public_hygiene.py" in p for p in cmd):
            return release_train.CommandResult(returncode=1, stdout="doc_missing_version", stderr="")
        return release_train.CommandResult(returncode=0, stdout="", stderr="")

    ctrl_fail_hyg = release_train.ReleaseTrainController(
        release_train.ReleaseTrainConfig(version="5.3.4", repo_root=repo, dry_run=False),
        runner=_fail_hyg_runner,
    )
    with pytest.raises(RuntimeError, match="check_public_hygiene.py --strict failed"):
        ctrl_fail_hyg.sync_versions()
    assert not any(c[:2] == ["git", "add"] for c in fail_hyg_calls)
    assert not any(c[:2] == ["git", "commit"] for c in fail_hyg_calls)



