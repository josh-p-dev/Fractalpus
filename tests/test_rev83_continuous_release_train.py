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
) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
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
    return repo


def _add_commit(repo: Path, message: str, *, epoch: int, filename: str | None = None) -> None:
    target = repo / (filename or f"f_{epoch}_{abs(hash(message)) % 10000}.txt")
    target.write_text(message + "\n", encoding="utf-8")
    _git(repo, "add", target.name)
    date_env = {
        "GIT_AUTHOR_DATE": f"{epoch} +0000",
        "GIT_COMMITTER_DATE": f"{epoch} +0000",
    }
    _git(repo, "commit", "-m", message, env=date_env)


def _green_ci(_repo: Path) -> dict[str, object]:
    return {"ok": True, "status": "completed", "conclusion": "success", "reason": "ci_green"}


def _red_ci(_repo: Path) -> dict[str, object]:
    return {
        "ok": False,
        "status": "completed",
        "conclusion": "failure",
        "reason": "ci_not_green:failure",
    }


def _in_progress_ci(_repo: Path) -> dict[str, object]:
    return {
        "ok": False,
        "status": "in_progress",
        "conclusion": None,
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


def test_daemon_supervisor_auto_registers_release_train(tmp_path: Path) -> None:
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

    # 0 commits while enabled -> skip no_unreleased_commits
    rt_sub.save_release_train_config(repo, {"enabled": True})
    r0 = rt_sub.run_release_train_tick(repo, dry_run=True, clock=lambda: now, ci_checker=_green_ci)
    assert r0["action_taken"] == "none"
    assert r0["skip_reason"] == "no_unreleased_commits"

    # Add 3 commits -> disabled skips, enabled triggers min_commits_reached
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

    state = json.loads((repo / rt_sub.STATE_REL_PATH).read_text(encoding="utf-8"))
    assert state["last_tag"] == "v5.3.0"
    assert state["unreleased_commits"] == 3
    assert state["action_taken"] == "dry_run_would_cut"


def test_trigger_matrix_max_interval_elapsed_and_not_met(tmp_path: Path) -> None:
    now = 1_700_000_000
    repo = _init_repo(tmp_path, tag="v5.3.0", version="5.3.0", tag_epoch=now - 3600)
    rt_sub.save_release_train_config(
        repo, {"enabled": True, "min_commits": 3, "max_interval_minutes": 15, "cooldown_minutes": 10}
    )

    # 1 user-facing commit only 5 minutes old -> threshold_not_met
    _add_commit(repo, "feat: fresh change", epoch=now - 300)
    r_wait = rt_sub.run_release_train_tick(
        repo, dry_run=True, clock=lambda: now, ci_checker=_green_ci
    )
    assert r_wait["action_taken"] == "none"
    assert r_wait["skip_reason"] == "threshold_not_met"

    # Fast-forward clock by 12 minutes (commit age = 17m >= 15m) -> triggers
    r_age = rt_sub.run_release_train_tick(
        repo, dry_run=True, clock=lambda: now + 720, ci_checker=_green_ci
    )
    assert r_age["action_taken"] == "dry_run_would_cut"
    assert r_age["trigger_reason"] == "max_interval_elapsed"


def test_fail_closed_ci_cooldown_dirty_tree_and_lock(tmp_path: Path) -> None:
    now = 1_700_000_000
    repo = _init_repo(tmp_path, tag="v5.3.0", version="5.3.0", tag_epoch=now - 120)
    rt_sub.save_release_train_config(
        repo, {"enabled": True, "min_commits": 1, "cooldown_minutes": 10}
    )
    _add_commit(repo, "fix: patch", epoch=now - 60)

    # Cooldown active (tag is 2m old < 10m)
    r_cd = rt_sub.run_release_train_tick(
        repo, dry_run=True, clock=lambda: now, ci_checker=_green_ci
    )
    assert r_cd["skip_reason"] == "cooldown_active"

    # Past cooldown, red CI fails closed
    r_red = rt_sub.run_release_train_tick(
        repo, dry_run=True, clock=lambda: now + 900, ci_checker=_red_ci
    )
    assert r_red["action_taken"] == "none"
    assert r_red["skip_reason"] == "ci_not_green:failure"

    # In-progress CI fails closed
    r_prog = rt_sub.run_release_train_tick(
        repo, dry_run=True, clock=lambda: now + 900, ci_checker=_in_progress_ci
    )
    assert r_prog["action_taken"] == "none"
    assert r_prog["skip_reason"] == "ci_in_progress:in_progress"

    # Dirty tree fails closed even with force=True
    (repo / "dirty.txt").write_text("untracked\n", encoding="utf-8")
    r_dirty = rt_sub.run_release_train_tick(
        repo, dry_run=True, force=True, clock=lambda: now + 900, ci_checker=_green_ci
    )
    assert r_dirty["action_taken"] == "none"
    assert r_dirty["skip_reason"] == "dirty_working_tree"
    (repo / "dirty.txt").unlink()

    # Held lock by live PID skips
    lock_path = repo / rt_sub.LOCK_REL_PATH
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(json.dumps({"pid": os.getpid(), "acquired_epoch": now}), encoding="utf-8")
    r_lock = rt_sub.run_release_train_tick(
        repo, dry_run=True, clock=lambda: now + 900, ci_checker=_green_ci
    )
    assert r_lock["skip_reason"] == "lock_held"
    lock_path.unlink()

    # Live cut invokes executor and persists last_cut_epoch
    calls: list[tuple[str, str]] = []

    def _exec(_r: Path, version: str, base_ref: str) -> dict[str, object]:
        calls.append((version, base_ref))
        return {"ok": True, "version": version}

    r_live = rt_sub.run_release_train_tick(
        repo,
        dry_run=False,
        clock=lambda: now + 900,
        ci_checker=_green_ci,
        release_executor=_exec,
    )
    assert r_live["action_taken"] == "release_cut"
    assert r_live["status"] == "ok"
    assert calls == [("5.3.1", "main")]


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
