"""Behavioral tests for REV83-01 Continuous Micro-Release Train (#3509)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import time

import pytest

from fractalpus.autopilot.daemon_supervisor import (
    AutopilotDaemonSupervisor,
    discover_autopilot_subsystems,
)
from fractalpus.autopilot.subsystems import release_train as rt_sub
from fractalpus.commands import get_command_spec
from fractalpus.commands.release_train_cmd import _dispatch_release_train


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


def _init_repo(
    tmp_path: Path,
    *,
    tag: str = "v5.3.0",
    version: str = "5.3.0",
    tag_epoch: int | None = None,
    with_origin_main: bool = True,
) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "add", ".")
    ts = tag_epoch if tag_epoch is not None else int(time.time()) - 3600
    date_env = {
        "GIT_AUTHOR_DATE": f"{ts} +0000",
        "GIT_COMMITTER_DATE": f"{ts} +0000",
    }
    _git(repo, "commit", "-m", f"chore: initial {tag}", env=date_env)
    _git(repo, "tag", tag)
    if with_origin_main:
        _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return repo


def _add_commit(
    repo: Path,
    message: str,
    *,
    epoch: int,
    filename: str | None = None,
    advance_origin_main: bool = True,
) -> str:
    target = repo / (filename or f"f_{epoch}_{abs(hash(message)) % 10000}.txt")
    target.write_text(message + "\n", encoding="utf-8")
    _git(repo, "add", target.name)
    date_env = {
        "GIT_AUTHOR_DATE": f"{epoch} +0000",
        "GIT_COMMITTER_DATE": f"{epoch} +0000",
    }
    _git(repo, "commit", "-m", message, env=date_env)
    sha = _git(repo, "rev-parse", "HEAD")
    if advance_origin_main:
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


def _red_ci(_repo: Path, *, head_sha: str | None = None) -> dict[str, object]:
    return {
        "ok": False,
        "status": "completed",
        "conclusion": "failure",
        "head_sha": head_sha,
        "reason": "ci_not_green:failure",
    }


def _in_progress_ci(_repo: Path, *, head_sha: str | None = None) -> dict[str, object]:
    return {
        "ok": False,
        "status": "in_progress",
        "conclusion": None,
        "head_sha": head_sha,
        "reason": "ci_in_progress:in_progress",
    }


def test_discover_autopilot_subsystems_registers_release_train_and_custom_dropin(
    tmp_path: Path,
) -> None:
    discovered = discover_autopilot_subsystems()
    assert "release_train" in discovered
    spec = discovered["release_train"]
    assert callable(spec["run"])
    assert spec["cadence_sec"] > 0
    assert spec["timeout_sec"] > 0

    dropin_dir = tmp_path / "dropins"
    dropin_dir.mkdir()
    (dropin_dir / "_ignored.py").write_text(
        "SUBSYSTEM_SPEC = {'name': 'ignored', 'cadence_sec': 1.0, 'timeout_sec': 1.0, 'run': lambda r, c: {}}\n",
        encoding="utf-8",
    )
    (dropin_dir / "custom_probe.py").write_text(
        "def run_probe(repo_dir, ctx):\n"
        "    return {'status': 'ok', 'repo': str(repo_dir), 'dry_run': ctx.get('dry_run')}\n"
        "SUBSYSTEM_SPEC = {'name': 'custom_probe', 'cadence_sec': 42.0, 'timeout_sec': 7.5, 'run': run_probe}\n",
        encoding="utf-8",
    )
    (dropin_dir / "broken.py").write_text(
        "SUBSYSTEM_SPEC = {'name': 'broken', 'cadence_sec': -1, 'timeout_sec': 1.0, 'run': 'not-callable'}\n",
        encoding="utf-8",
    )

    with pytest.warns(RuntimeWarning):
        custom = discover_autopilot_subsystems(package_dir=dropin_dir, strict=False)
    assert "custom_probe" in custom
    assert "ignored" not in custom
    assert "broken" not in custom
    assert custom["custom_probe"]["cadence_sec"] == 42.0
    assert custom["custom_probe"]["timeout_sec"] == 7.5
    assert custom["custom_probe"]["run"](tmp_path, {"dry_run": True})["status"] == "ok"

    with pytest.warns(RuntimeWarning), pytest.raises(ValueError):
        discover_autopilot_subsystems(package_dir=dropin_dir, strict=True)


def test_daemon_supervisor_auto_registers_release_train_and_propagates_ok_false(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    sup = AutopilotDaemonSupervisor(
        repo_dir=repo,
        subsystems=["release_train"],
        shifts_dir=tmp_path / "shifts",
    )
    assert "release_train" in sup.active_subsystems
    assert "release_train" in sup._subsystem_handlers()
    res = sup.tick(dry_run=True, force_all=True)
    assert res["status"] == "running"
    rt_receipt = res["subsystems"]["release_train"]
    assert rt_receipt["ok"] is True
    assert rt_receipt["summary"]["skip_reason"] == "disabled"

    # P1 #6: explicit ok=False returned from subsystem must mark receipt failed & daemon degraded.
    (repo / rt_sub.CONFIG_REL_PATH).parent.mkdir(parents=True, exist_ok=True)
    (repo / rt_sub.CONFIG_REL_PATH).write_text(
        json.dumps({"release_train": {"enabled": "false"}}),
        encoding="utf-8",
    )
    res_fail = sup.tick(dry_run=True, force_all=True)
    assert res_fail["status"] == "degraded"
    assert res_fail["subsystems"]["release_train"]["ok"] is False
    assert any("release_train" in err for err in res_fail["last_errors"])


def test_compute_next_version_patch_only_and_conventional() -> None:
    breaking = [{"subject": "feat!: break something"}]
    normal = [{"subject": "feat: add widget"}]

    assert rt_sub.compute_next_version("v5.3.0", breaking, patch_only=True) == "5.3.1"
    assert (
        rt_sub.compute_next_version(
            "v5.3.0",
            breaking,
            auto_bump_strategy="conventional",
            patch_only=False,
        )
        == "5.4.0"
    )
    assert (
        rt_sub.compute_next_version(
            "v5.3.0",
            normal,
            auto_bump_strategy="conventional",
            patch_only=False,
        )
        == "5.3.1"
    )


def test_trigger_matrix_disabled_zero_commits_and_three_commits(tmp_path: Path) -> None:
    now = 1_700_000_000
    repo = _init_repo(tmp_path, tag="v5.3.0", version="5.3.0", tag_epoch=now - 3600)

    rt_sub.save_release_train_config(repo, {"enabled": True})
    r0 = rt_sub.run_release_train_tick(repo, dry_run=True, clock=lambda: now, ci_checker=_green_ci)
    assert r0["action_taken"] == "none"
    assert r0["skip_reason"] == "no_unreleased_commits"

    # P1 #5: dedicated state file used; train_state.py's shared path never touched.
    assert rt_sub.STATE_REL_PATH == ".ops/release_train_subsystem_state.json"
    assert (repo / rt_sub.STATE_REL_PATH).is_file()
    assert not (repo / ".ops" / "release_train_state.json").exists()

    for idx in range(3):
        _add_commit(repo, f"fix: change {idx}", epoch=now - 120 + idx * 10)

    rt_sub.save_release_train_config(repo, {"enabled": False})
    r_dis = rt_sub.run_release_train_tick(
        repo, dry_run=True, clock=lambda: now, ci_checker=_green_ci
    )
    assert r_dis["action_taken"] == "none"
    assert r_dis["skip_reason"] == "disabled"

    rt_sub.save_release_train_config(repo, {"enabled": True, "min_commits": 3})
    r3 = rt_sub.run_release_train_tick(repo, dry_run=True, clock=lambda: now, ci_checker=_green_ci)
    assert r3["action_taken"] == "dry_run_would_cut"
    assert r3["trigger_reason"] == "min_commits_reached"
    assert r3["next_version"] == "5.3.1"
    assert r3["next_tag"] == "v5.3.1"
    assert isinstance(r3["plan"], dict)
    assert r3["plan"]["mutates_state"] is False


def test_trigger_matrix_max_interval_elapsed_and_not_met(tmp_path: Path) -> None:
    now = 1_700_000_000
    repo = _init_repo(tmp_path, tag="v5.3.0", version="5.3.0", tag_epoch=now - 3600)
    rt_sub.save_release_train_config(
        repo, {"enabled": True, "min_commits": 3, "max_interval_minutes": 15, "cooldown_minutes": 10}
    )

    _add_commit(repo, "feat: fresh change", epoch=now - 300)
    r_wait = rt_sub.run_release_train_tick(
        repo, dry_run=True, clock=lambda: now, ci_checker=_green_ci
    )
    assert r_wait["action_taken"] == "none"
    assert r_wait["skip_reason"] == "threshold_not_met"

    r_age = rt_sub.run_release_train_tick(
        repo, dry_run=True, clock=lambda: now + 720, ci_checker=_green_ci
    )
    assert r_age["action_taken"] == "dry_run_would_cut"
    assert r_age["trigger_reason"] == "max_interval_elapsed"


def test_fail_closed_ci_cooldown_dirty_tree_lock_and_missing_origin_main(tmp_path: Path) -> None:
    now = 1_700_000_000
    # P1 #2: missing origin/main fails closed without falling back to local HEAD.
    no_remote = _init_repo(tmp_path / "noremote", with_origin_main=False)
    rt_sub.save_release_train_config(no_remote, {"enabled": True})
    r_noref = rt_sub.run_release_train_tick(
        no_remote, dry_run=True, clock=lambda: now, ci_checker=_green_ci
    )
    assert r_noref["ok"] is False
    assert r_noref["status"] == "error"
    assert r_noref["skip_reason"] == "ref_missing:origin/main"

    repo = _init_repo(tmp_path, tag="v5.3.0", version="5.3.0", tag_epoch=now - 120)
    rt_sub.save_release_train_config(
        repo, {"enabled": True, "min_commits": 1, "cooldown_minutes": 10}
    )
    sha1 = _add_commit(repo, "fix: patch", epoch=now - 60)

    r_cd = rt_sub.run_release_train_tick(
        repo, dry_run=True, clock=lambda: now, ci_checker=_green_ci
    )
    assert r_cd["skip_reason"] == "cooldown_active"

    r_red = rt_sub.run_release_train_tick(
        repo, dry_run=True, clock=lambda: now + 900, ci_checker=_red_ci
    )
    assert r_red["action_taken"] == "none"
    assert r_red["skip_reason"] == "ci_not_green:failure"

    r_prog = rt_sub.run_release_train_tick(
        repo, dry_run=True, clock=lambda: now + 900, ci_checker=_in_progress_ci
    )
    assert r_prog["action_taken"] == "none"
    assert r_prog["skip_reason"] == "ci_in_progress:in_progress"

    (repo / "dirty.txt").write_text("untracked\n", encoding="utf-8")
    r_dirty = rt_sub.run_release_train_tick(
        repo, dry_run=True, force=True, clock=lambda: now + 900, ci_checker=_green_ci
    )
    assert r_dirty["action_taken"] == "none"
    assert r_dirty["skip_reason"] == "dirty_working_tree"
    (repo / "dirty.txt").unlink()

    # Held lock by live PID skips; stale dead-PID lock is reclaimed atomically (P2 #7).
    lock_path = repo / rt_sub.LOCK_REL_PATH
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(
        json.dumps({"pid": os.getpid(), "owner_token": "other", "acquired_epoch": now}),
        encoding="utf-8",
    )
    r_lock = rt_sub.run_release_train_tick(
        repo, dry_run=True, clock=lambda: now + 900, ci_checker=_green_ci
    )
    assert r_lock["skip_reason"] == "lock_held"

    # Reclaim stale dead-PID lock atomically.
    lock_path.write_text(
        json.dumps({"pid": 99999999, "owner_token": "dead", "acquired_epoch": now - 999}),
        encoding="utf-8",
    )
    seen_ci_sha: list[str | None] = []
    seen_exec_calls: list[tuple[str, str]] = []

    def _pin_ci(_r: Path, *, head_sha: str | None = None) -> dict[str, object]:
        seen_ci_sha.append(head_sha)
        return _green_ci(_r, head_sha=head_sha)

    def _exec_pending(_r: Path, version: str, target_sha: str) -> dict[str, object]:
        seen_exec_calls.append((version, target_sha))
        return {"ok": True, "version": version, "publication_verified": False}

    # P1 #4: Without publication_verified=True, state stays publication_pending.
    r_pend = rt_sub.run_release_train_tick(
        repo,
        dry_run=False,
        clock=lambda: now + 900,
        ci_checker=_pin_ci,
        release_executor=_exec_pending,
        organ_wiring_checker=lambda _r, **_kw: {"ok": True, "reason": "ok"},
    )
    assert r_pend["action_taken"] == "publication_pending"
    assert r_pend["status"] == "pending"
    assert r_pend["publication_state"] == "pending"
    assert r_pend["last_released_sha"] is None
    assert seen_ci_sha == [sha1]
    assert seen_exec_calls == [("5.3.1", sha1)]

    # Subsequent tick confirms pending publication and records checkpoint (P1 #1 & #4).
    r_conf = rt_sub.run_release_train_tick(
        repo,
        dry_run=False,
        clock=lambda: now + 1800,
        ci_checker=_pin_ci,
        publication_checker=lambda _r, ver, sha: {"ok": True, "tag": f"v{ver}", "source_sha": sha},
    )
    assert r_conf["last_released_version"] == "5.3.1"
    assert r_conf["last_released_sha"] == sha1
    assert r_conf["publication_state"] == "published"
    assert r_conf["skip_reason"] == "no_unreleased_commits"

    # P1 #1: New commit after checkpoint advances cleanly to 5.3.2 (never re-cuts 5.3.1).
    sha2 = _add_commit(repo, "fix: second patch", epoch=now + 1900)
    r_next = rt_sub.run_release_train_tick(
        repo,
        dry_run=True,
        clock=lambda: now + 2700,
        ci_checker=_pin_ci,
    )
    assert r_next["action_taken"] == "dry_run_would_cut"
    assert r_next["next_version"] == "5.3.2"
    assert r_next["target_sha"] == sha2


def test_strict_config_validation_and_fail_closed_save(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    cfg_path = repo / rt_sub.CONFIG_REL_PATH
    cfg_path.parent.mkdir(parents=True, exist_ok=True)

    # P1 #3: string "false" and null require_green_ci are rejected fail-closed.
    cfg_path.write_text(
        json.dumps({"release_train": {"enabled": "false", "require_green_ci": None}}),
        encoding="utf-8",
    )
    r_bad = rt_sub.run_release_train_tick(repo, dry_run=True)
    assert r_bad["ok"] is False
    assert r_bad["skip_reason"] == "invalid_config"

    # P2 #8: save_release_train_config refuses to overwrite malformed or BOM JSON.
    bad_json = "{not valid json"
    cfg_path.write_text(bad_json, encoding="utf-8")
    with pytest.raises(ValueError, match="Refusing to overwrite"):
        rt_sub.save_release_train_config(repo, {"enabled": True})
    assert cfg_path.read_text(encoding="utf-8") == bad_json

    bom_bytes = b"\xef\xbb\xbf" + json.dumps({"keep": 1}).encode("utf-8")
    cfg_path.write_bytes(bom_bytes)
    with pytest.raises(ValueError, match="utf8_bom_not_allowed"):
        rt_sub.save_release_train_config(repo, {"enabled": True})
    assert cfg_path.read_bytes() == bom_bytes


def test_cli_release_train_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _init_repo(tmp_path, tag="v5.3.0", version="5.3.0")
    cfg_path = repo / rt_sub.CONFIG_REL_PATH
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps({"preserve_key": "keep_me"}), encoding="utf-8")

    spec = get_command_spec("release-train")
    assert spec is not None
    assert spec.passthrough is True

    rc = _dispatch_release_train(
        [
            "enable",
            "--repo-root",
            str(repo),
            "--min-commits",
            "4",
            "--max-interval-minutes",
            "20",
            "--json",
        ]
    )
    assert rc == 0
    en = json.loads(capsys.readouterr().out)
    assert en["config"]["enabled"] is True
    assert en["config"]["min_commits"] == 4
    assert en["config"]["max_interval_minutes"] == 20

    rc = _dispatch_release_train(["status", "--repo-root", str(repo), "--json"])
    assert rc == 0
    st = json.loads(capsys.readouterr().out)
    assert st["ok"] is True
    assert st["latest_tag"] == "v5.3.0"
    assert st["next_tag"] == "v5.3.1"

    rc = _dispatch_release_train(["tick", "--repo-root", str(repo), "--dry-run", "--json"])
    assert rc == 0
    tk = json.loads(capsys.readouterr().out)
    assert tk["skip_reason"] == "no_unreleased_commits"

    rc = _dispatch_release_train(["disable", "--repo-root", str(repo), "--json"])
    assert rc == 0
    dis = json.loads(capsys.readouterr().out)
    assert dis["config"]["enabled"] is False
    persisted = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert persisted["preserve_key"] == "keep_me"


def test_side_branch_immutable_semver_tag_skipped_in_status_and_tick(
    tmp_path: Path,
) -> None:
    now = 1_700_000_000
    repo = _init_repo(tmp_path, tag="v5.3.2", version="5.3.2", tag_epoch=now - 3600)
    base_sha = _git(repo, "rev-parse", "HEAD")
    main_sha = _add_commit(repo, "fix: main work", epoch=now - 1800)

    # Cut an immutable release tag on a side branch not merged into origin/main.
    _git(repo, "checkout", "-b", "release/v5.3.3", base_sha)
    _add_commit(
        repo,
        "chore(release): bump version to 5.3.3",
        epoch=now - 1200,
        filename="side_bump.txt",
        advance_origin_main=False,
    )
    _git(repo, "tag", "v5.3.3")
    _git(repo, "checkout", "main")

    rt_sub.save_release_train_config(repo, {"enabled": True, "min_commits": 1})
    st = rt_sub.get_release_train_status(repo, clock=lambda: now)
    assert st["ok"] is True
    assert st["latest_tag"] == "v5.3.2"
    assert st["unreleased_commits"] == 1
    assert st["next_version"] == "5.3.4"
    assert st["next_tag"] == "v5.3.4"

    tk = rt_sub.run_release_train_tick(
        repo,
        dry_run=True,
        clock=lambda: now,
        ci_checker=_green_ci,
    )
    assert tk["action_taken"] == "dry_run_would_cut"
    assert tk["target_sha"] == main_sha
    assert tk["next_version"] == "5.3.4"
    assert tk["next_tag"] == "v5.3.4"


def test_publication_pending_clears_on_terminal_failure_and_advances(
    tmp_path: Path,
) -> None:
    now = 1_700_000_000
    repo = _init_repo(tmp_path, tag="v5.3.2", version="5.3.2", tag_epoch=now - 7200)
    base_sha = _git(repo, "rev-parse", "HEAD")
    main_sha = _add_commit(repo, "fix: main change after v5.3.2", epoch=now - 3600)

    # Create immutable side-branch tag v5.3.3 whose release.yml failed.
    _git(repo, "checkout", "-b", "release/v5.3.3", base_sha)
    _add_commit(
        repo,
        "chore(release): bump version to 5.3.3",
        epoch=now - 2000,
        filename="side_bump.txt",
        advance_origin_main=False,
    )
    _git(repo, "tag", "v5.3.3")
    _git(repo, "checkout", "main")

    rt_sub.save_release_train_config(
        repo,
        {"enabled": True, "min_commits": 1, "cooldown_minutes": 10},
    )
    state_path = repo / rt_sub.STATE_REL_PATH
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "publication_state": "pending",
                "pending_version": "5.3.3",
                "pending_sha": main_sha,
                "last_released_version": "5.3.2",
                "last_released_sha": base_sha,
                "last_cut_epoch": now - 1800,
            }
        ),
        encoding="utf-8",
    )

    executed: list[tuple[str, str]] = []

    def _exec_cut(_r: Path, version: str, target_sha: str) -> dict[str, object]:
        executed.append((version, target_sha))
        return {"ok": True, "version": version, "publication_verified": True}

    res = rt_sub.run_release_train_tick(
        repo,
        dry_run=False,
        clock=lambda: now,
        ci_checker=_green_ci,
        publication_checker=lambda _r, _v, _s: {
            "ok": False,
            "terminal_failure": True,
            "conclusion": "failure",
            "reason": "publication_workflow_failure",
        },
        release_executor=_exec_cut,
        organ_wiring_checker=lambda _r, **_kw: {"ok": True, "reason": "ok"},
    )
    assert executed == [("5.3.4", main_sha)]
    assert res["action_taken"] == "release_cut"
    assert res["next_version"] == "5.3.4"
    assert res["last_failed_version"] == "5.3.3"
    assert res["last_failed_tag"] == "v5.3.3"
    assert res["last_released_version"] == "5.3.4"
    assert res["pending_version"] is None
    assert res["pending_sha"] is None

    # Verify failed state is persisted without advancing last_released_version when cut doesn't happen.
    state_path.write_text(
        json.dumps(
            {
                "publication_state": "pending",
                "pending_version": "5.3.3",
                "pending_sha": main_sha,
                "last_released_version": "5.3.2",
                "last_released_sha": base_sha,
                "last_cut_epoch": now - 60,
            }
        ),
        encoding="utf-8",
    )
    res_cd = rt_sub.run_release_train_tick(
        repo,
        dry_run=False,
        clock=lambda: now,
        ci_checker=_green_ci,
        publication_checker=lambda _r, _v, _s: {
            "ok": False,
            "terminal_failure": True,
            "conclusion": "cancelled",
            "reason": "publication_workflow_cancelled",
        },
        organ_wiring_checker=lambda _r, **_kw: {"ok": True, "reason": "ok"},
    )
    assert res_cd["publication_state"] == "failed"
    assert res_cd["last_failed_version"] == "5.3.3"
    assert res_cd["last_failed_tag"] == "v5.3.3"
    assert res_cd["last_released_version"] == "5.3.2"
    assert res_cd["last_released_sha"] == base_sha
    assert res_cd["pending_version"] is None
    assert res_cd["pending_sha"] is None
    assert res_cd["skip_reason"] == "cooldown_active"


def test_default_publication_checker_distinguishes_in_progress_failed_and_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake_runner(wf_result: object):
        def _run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["gh", "release", "view"]:
                return subprocess.CompletedProcess(cmd, 1, "", "release not found")
            if isinstance(wf_result, Exception):
                raise wf_result
            rc, stdout = wf_result  # type: ignore[misc]
            return subprocess.CompletedProcess(cmd, rc, stdout, "")

        return _run

    # Terminal failure -> terminal_failure=True
    monkeypatch.setattr(
        rt_sub.subprocess,
        "run",
        _fake_runner((0, json.dumps([{"status": "completed", "conclusion": "failure"}]))),
    )
    fail_res = rt_sub._default_publication_checker(tmp_path, "5.3.3", "a" * 40)
    assert fail_res["ok"] is False
    assert fail_res.get("terminal_failure") is True
    assert fail_res["conclusion"] == "failure"

    # Terminal cancelled -> terminal_failure=True
    monkeypatch.setattr(
        rt_sub.subprocess,
        "run",
        _fake_runner((0, json.dumps([{"status": "completed", "conclusion": "cancelled"}]))),
    )
    cancel_res = rt_sub._default_publication_checker(tmp_path, "5.3.3", "a" * 40)
    assert cancel_res["ok"] is False
    assert cancel_res.get("terminal_failure") is True
    assert cancel_res["conclusion"] == "cancelled"

    # In-progress -> stays pending (no terminal_failure)
    monkeypatch.setattr(
        rt_sub.subprocess,
        "run",
        _fake_runner((0, json.dumps([{"status": "in_progress", "conclusion": None}]))),
    )
    prog_res = rt_sub._default_publication_checker(tmp_path, "5.3.3", "a" * 40)
    assert prog_res["ok"] is False
    assert prog_res.get("terminal_failure") is not True

    # gh error -> stays pending (fail-open-safe)
    monkeypatch.setattr(rt_sub.subprocess, "run", _fake_runner((1, "")))
    err_res = rt_sub._default_publication_checker(tmp_path, "5.3.3", "a" * 40)
    assert err_res["ok"] is False
    assert err_res.get("terminal_failure") is not True

    # timeout -> stays pending (fail-open-safe)
    monkeypatch.setattr(
        rt_sub.subprocess,
        "run",
        _fake_runner(subprocess.TimeoutExpired(["gh"], 15)),
    )
    to_res = rt_sub._default_publication_checker(tmp_path, "5.3.3", "a" * 40)
    assert to_res["ok"] is False
    assert to_res.get("terminal_failure") is not True
