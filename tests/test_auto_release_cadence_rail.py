"""Behavioral tests for the Continuous Micro-Release Cadence Rail (#9896)."""

from __future__ import annotations

import ast
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.tick_organ_wiring import run_autopilot_tick_wiring
from fractalpus.release_train.ci_gate import CIStatus
from fractalpus.release_train.micro_release_cadence import (
    ALERT_TAG,
    DEFAULT_ALERT_LOG_REL,
    DEFAULT_ALERT_REL,
    DEFAULT_STATE_REL,
    CadenceEvaluation,
    evaluate_micro_release_cadence,
    load_release_cadence_config,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_BANNED_CAP_TOKENS = ("MAX_WORKERS", "HARD_CAP_", "MAX_TABS", "clamp_")


def _git(repo_root: Path, *args: str, env_extra: dict[str, str] | None = None) -> str:
    env = None
    if env_extra:
        import os

        env = {**os.environ, **env_extra}
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    return proc.stdout.strip()


def _init_repo_with_tag(
    repo_root: Path,
    *,
    tag: str = "v1.0.0",
    tag_utc: datetime | None = None,
) -> datetime:
    """Create a real git repo on branch ``main`` with an annotated semver tag."""
    base_dt = tag_utc or datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    iso = base_dt.isoformat()
    _git(repo_root, "init", "-b", "main")
    _git(repo_root, "config", "user.email", "test@fractalpus.local")
    _git(repo_root, "config", "user.name", "Fractalpus Test")
    (repo_root / ".gitignore").write_text(".ops/\n", encoding="utf-8")
    (repo_root / "README.md").write_text("# Cadence Test Repo\n", encoding="utf-8")
    _git(repo_root, "add", ".gitignore", "README.md")
    _git(
        repo_root,
        "commit",
        "-m",
        "chore: initial commit",
        env_extra={"GIT_AUTHOR_DATE": iso, "GIT_COMMITTER_DATE": iso},
    )
    _git(
        repo_root,
        "tag",
        "-a",
        tag,
        "-m",
        f"release {tag}",
        env_extra={"GIT_AUTHOR_DATE": iso, "GIT_COMMITTER_DATE": iso},
    )
    return base_dt


def _add_commits(repo_root: Path, count: int, *, base_dt: datetime) -> None:
    """Create *count* real commits on ``main``."""
    target = repo_root / "worklog.txt"
    for idx in range(1, count + 1):
        ts = (base_dt + timedelta(minutes=idx)).isoformat()
        with target.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(f"commit {idx}\n")
        _git(repo_root, "add", "worklog.txt")
        _git(
            repo_root,
            "commit",
            "-m",
            f"feat: change {idx}",
            env_extra={"GIT_AUTHOR_DATE": ts, "GIT_COMMITTER_DATE": ts},
        )


def _green_ci(_repo_root: Path, head_sha: str) -> CIStatus:
    return CIStatus(green=True, state="success", head_sha=head_sha, checks_total=3, checks_failed=0)


def _red_ci(_repo_root: Path, head_sha: str) -> CIStatus:
    return CIStatus(
        green=False,
        state="failure",
        head_sha=head_sha,
        checks_total=3,
        checks_failed=1,
        detail="1 of 3 check run(s) failed",
    )


def test_pr_count_threshold_triggers_when_ci_green(tmp_path: Path) -> None:
    tag_dt = _init_repo_with_tag(tmp_path, tag="v5.21.81")
    _add_commits(tmp_path, 10, base_dt=tag_dt)

    alerts: list[dict[str, Any]] = []
    triggers: list[CadenceEvaluation] = []

    ev = evaluate_micro_release_cadence(
        tmp_path,
        ci_provider=_green_ci,
        now_utc=tag_dt + timedelta(minutes=12),
        auto_trigger=lambda item: triggers.append(item) or {"ok": True, "tag": "v5.22.0"},
        alert_emitter=alerts.append,
    )

    assert ev.due is True
    assert ev.reason == "pr_count_threshold"
    assert ev.unreleased_commit_count == 10
    assert ev.latest_tag == "v5.21.81"
    assert ev.ci_green is True
    assert ev.tree_clean is True
    assert ev.alert_emitted is True
    assert ev.alert_tag == ALERT_TAG
    assert ev.triggered is True
    assert ev.deduplicated is False
    assert len(alerts) == 1
    assert alerts[0]["alert_tag"] == ALERT_TAG
    assert len(triggers) == 1

    alert_file = tmp_path / DEFAULT_ALERT_REL
    assert alert_file.is_file()
    persisted_alert = json.loads(alert_file.read_text(encoding="utf-8"))
    assert persisted_alert["alert_tag"] == ALERT_TAG
    assert persisted_alert["reason"] == "pr_count_threshold"
    assert (tmp_path / DEFAULT_ALERT_LOG_REL).is_file()


def test_age_threshold_triggers_with_one_commit_when_ci_green(tmp_path: Path) -> None:
    tag_dt = _init_repo_with_tag(tmp_path, tag="v5.21.81")
    _add_commits(tmp_path, 1, base_dt=tag_dt)

    triggered_calls: list[CadenceEvaluation] = []
    ev = evaluate_micro_release_cadence(
        tmp_path,
        ci_provider=_green_ci,
        now_utc=tag_dt + timedelta(minutes=31),
        auto_trigger=lambda item: triggered_calls.append(item) or {"ok": True},
    )

    assert ev.due is True
    assert ev.reason == "age_threshold"
    assert ev.unreleased_commit_count == 1
    assert ev.elapsed_minutes is not None and ev.elapsed_minutes >= 30.0
    assert ev.alert_emitted is True
    assert ev.triggered is True
    assert len(triggered_calls) == 1


def test_red_main_ci_blocks_release_fail_closed(tmp_path: Path) -> None:
    tag_dt = _init_repo_with_tag(tmp_path, tag="v5.21.81")
    _add_commits(tmp_path, 12, base_dt=tag_dt)

    triggered_calls: list[CadenceEvaluation] = []
    ev = evaluate_micro_release_cadence(
        tmp_path,
        ci_provider=_red_ci,
        now_utc=tag_dt + timedelta(minutes=60),
        auto_trigger=lambda item: triggered_calls.append(item) or {"ok": True},
    )

    assert ev.due is False
    assert ev.reason == "main_ci_not_green"
    assert ev.ci_green is False
    assert ev.ci_state == "failure"
    assert ev.unreleased_commit_count == 12
    assert ev.alert_emitted is False
    assert ev.triggered is False
    assert triggered_calls == []
    assert not (tmp_path / DEFAULT_STATE_REL).exists()


def test_zero_commits_since_tag_never_triggers(tmp_path: Path) -> None:
    tag_dt = _init_repo_with_tag(tmp_path, tag="v5.21.81")

    triggered_calls: list[CadenceEvaluation] = []
    ev = evaluate_micro_release_cadence(
        tmp_path,
        ci_provider=_green_ci,
        now_utc=tag_dt + timedelta(hours=6),
        auto_trigger=lambda item: triggered_calls.append(item) or {"ok": True},
    )

    assert ev.due is False
    assert ev.reason == "no_unreleased_commits"
    assert ev.unreleased_commit_count == 0
    assert ev.alert_emitted is False
    assert ev.triggered is False
    assert triggered_calls == []


def test_idempotent_deduplication_per_tag_and_head_sha(tmp_path: Path) -> None:
    tag_dt = _init_repo_with_tag(tmp_path, tag="v5.21.81")
    _add_commits(tmp_path, 10, base_dt=tag_dt)

    triggered_calls: list[str] = []
    first = evaluate_micro_release_cadence(
        tmp_path,
        ci_provider=_green_ci,
        now_utc=tag_dt + timedelta(minutes=15),
        auto_trigger=lambda item: triggered_calls.append(item.head_sha) or {"ok": True},
    )
    second = evaluate_micro_release_cadence(
        tmp_path,
        ci_provider=_green_ci,
        now_utc=tag_dt + timedelta(minutes=20),
        auto_trigger=lambda item: triggered_calls.append(item.head_sha) or {"ok": True},
    )

    assert first.due is True
    assert first.triggered is True
    assert first.deduplicated is False
    assert second.due is True
    assert second.triggered is False
    assert second.alert_emitted is False
    assert second.deduplicated is True
    assert len(triggered_calls) == 1

    # Adding a new commit changes head_sha -> should trigger once more.
    _add_commits(tmp_path, 1, base_dt=tag_dt + timedelta(minutes=25))
    third = evaluate_micro_release_cadence(
        tmp_path,
        ci_provider=_green_ci,
        now_utc=tag_dt + timedelta(minutes=30),
        auto_trigger=lambda item: triggered_calls.append(item.head_sha) or {"ok": True},
    )
    assert third.due is True
    assert third.triggered is True
    assert third.deduplicated is False
    assert len(triggered_calls) == 2


def test_dirty_working_tree_fails_closed(tmp_path: Path) -> None:
    tag_dt = _init_repo_with_tag(tmp_path, tag="v5.21.81")
    _add_commits(tmp_path, 11, base_dt=tag_dt)
    (tmp_path / "README.md").write_text("# Dirty edit\n", encoding="utf-8")

    triggered_calls: list[CadenceEvaluation] = []
    ev = evaluate_micro_release_cadence(
        tmp_path,
        ci_provider=_green_ci,
        now_utc=tag_dt + timedelta(minutes=45),
        auto_trigger=lambda item: triggered_calls.append(item) or {"ok": True},
    )

    assert ev.due is False
    assert ev.reason == "dirty_working_tree"
    assert ev.tree_clean is False
    assert ev.alert_emitted is False
    assert ev.triggered is False
    assert triggered_calls == []


def test_config_thresholds_loaded_from_repo_json(tmp_path: Path) -> None:
    tag_dt = _init_repo_with_tag(tmp_path, tag="v1.2.3")
    _add_commits(tmp_path, 3, base_dt=tag_dt)
    cfg_dir = tmp_path / ".ops"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "release_cadence": {
                    "max_prs_since_tag": 3,
                    "max_minutes_since_tag": 90,
                }
            }
        ),
        encoding="utf-8",
    )

    cfg = load_release_cadence_config(tmp_path)
    assert cfg.max_prs_since_tag == 3
    assert cfg.max_minutes_since_tag == 90.0

    ev = evaluate_micro_release_cadence(
        tmp_path,
        ci_provider=_green_ci,
        now_utc=tag_dt + timedelta(minutes=5),
    )
    assert ev.due is True
    assert ev.reason == "pr_count_threshold"


def test_autopilot_tick_wiring_runs_release_cadence_phase(tmp_path: Path) -> None:
    tag_dt = _init_repo_with_tag(tmp_path, tag="v5.21.81")
    _add_commits(tmp_path, 10, base_dt=tag_dt)

    triggered: list[str] = []
    receipt = run_autopilot_tick_wiring(
        tmp_path,
        worktree=tmp_path,
        now_utc=tag_dt + timedelta(minutes=15),
        release_cadence_ci_provider=_green_ci,
        release_cadence_auto_trigger=lambda ev: triggered.append(ev.head_sha) or {"ok": True},
    )

    assert receipt["ok"] is (receipt["hud_refresh"]["unavailable_count"] == 0)
    cadence = receipt["release_cadence"]
    assert cadence["ok"] is True
    assert cadence["due"] is True
    assert cadence["reason"] == "pr_count_threshold"
    assert cadence["triggered"] is True
    assert "release_cadence" in receipt["phases"]
    assert "release_cadence_ms" in receipt["proprioception_timings"]
    assert len(triggered) == 1


def test_autopilot_tick_wiring_fails_open_when_cadence_raises(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _init_repo_with_tag(tmp_path, tag="v5.21.81")

    def _boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("cadence boom")

    monkeypatch.setattr(
        "fractalpus.autopilot.tick_organ_wiring.run_micro_release_cadence_tick",
        _boom,
    )

    receipt = run_autopilot_tick_wiring(tmp_path, worktree=tmp_path)
    assert receipt["ok"] is (receipt["hud_refresh"]["unavailable_count"] == 0)
    cadence = receipt["release_cadence"]
    assert cadence["ok"] is False
    assert cadence["due"] is False
    assert cadence["reason"] == "cadence_tick_error"
    assert "cadence boom" in cadence["error"]


def test_zero_scripts_imports_and_zero_invented_caps() -> None:
    targets = [
        _REPO_ROOT / "fractalpus" / "release_train" / "micro_release_cadence.py",
        _REPO_ROOT / "fractalpus" / "autopilot" / "tick_organ_wiring.py",
    ]
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("scripts.")
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("scripts.")
            elif isinstance(node, ast.Name):
                for token in _BANNED_CAP_TOKENS:
                    assert token not in node.id
