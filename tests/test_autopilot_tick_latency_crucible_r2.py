"""Regression tests for Crucible R2 Cure A — Autopilot <1s Tick Latency."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fractalpus.autopilot.daemon_supervisor import (
    ASYNC_BACKGROUND_SUBSYSTEMS,
    AutopilotDaemonSupervisor,
)
from fractalpus.autopilot.subsystems.release_train import (
    STATE_REL_PATH,
    get_release_train_status,
    run_release_train_tick,
)
from fractalpus.release_train.runner import plan_release


def _init_git_repo_with_origin_main(tmp_path: Path) -> tuple[Path, str]:
    """Create a local repo + bare origin remote with origin/main ahead of local main."""
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "ci@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "CI"], check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "feat: initial"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "tag", "v1.0.0"], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True, capture_output=True)

    # Add a second commit and push to origin/main, then reset local main back 1 commit
    (repo / "README.md").write_text("hello v2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "fix: second"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "push", "origin", "main"], check=True, capture_output=True)
    origin_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "origin/main"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(["git", "-C", str(repo), "reset", "--hard", "HEAD~1"], check=True, capture_output=True)
    return repo, origin_sha


def test_disabled_release_train_fast_returns_with_zero_subprocesses_and_clears_stale_state(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"release_train": {"enabled": False}}),
        encoding="utf-8",
    )
    # Seed stale state from an older version (like v5.4.5 in Crucible R2)
    (tmp_path / STATE_REL_PATH).write_text(
        json.dumps(
            {
                "enabled": True,
                "last_tag": "v5.4.5",
                "next_version": "5.4.6",
                "next_tag": "v5.4.6",
                "target_sha": "a" * 40,
                "unreleased_commits": 12,
                "last_released_version": "5.4.5",
            }
        ),
        encoding="utf-8",
    )

    with (
        patch("subprocess.run", side_effect=AssertionError("subprocess.run must not be called")),
        patch("subprocess.Popen", side_effect=AssertionError("subprocess.Popen must not be called")),
    ):
        t0 = time.perf_counter()
        receipt = run_release_train_tick(tmp_path, dry_run=False, force=False)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < 50.0, f"Disabled release_train took {elapsed_ms:.1f} ms"
    assert receipt["ok"] is True
    assert receipt["enabled"] is False
    assert receipt["skip_reason"] == "disabled"
    assert receipt["status"] == "skipped"
    assert "last_tag" not in receipt
    assert "next_version" not in receipt
    assert "next_tag" not in receipt
    assert receipt["last_released_version"] == "5.4.5"

    # Also verify AutopilotDaemonSupervisor does NOT spawn a subprocess when disabled
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=["release_train"],
        cadences={"release_train": 0.0},
    )
    with (
        patch("subprocess.run", side_effect=AssertionError("subprocess.run must not be called")),
        patch("subprocess.Popen", side_effect=AssertionError("subprocess.Popen must not be called")),
    ):
        t1 = time.perf_counter()
        tick_res = sup.tick(dry_run=False)
        sup_elapsed_ms = (time.perf_counter() - t1) * 1000.0

    assert sup_elapsed_ms < 100.0, f"Supervisor disabled release_train tick took {sup_elapsed_ms:.1f} ms"
    rt_receipt = tick_res["subsystems"]["release_train"]
    assert rt_receipt["ok"] is True
    assert rt_receipt["summary"]["skip_reason"] == "disabled"


def test_proprioception_slow_s2_does_not_block_main_tick_loop(tmp_path: Path) -> None:
    assert "proprioception" in ASYNC_BACKGROUND_SUBSYSTEMS

    def _slow_critic(snapshot: Any, config: Any = None) -> dict[str, Any]:
        time.sleep(0.8)
        return {
            "health_state": "healthy",
            "signals_count": 1,
            "model_s2": "deepseek-v4.1-flash-1214",
        }

    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=["proprioception"],
        cadences={"proprioception": 0.0},
    )

    with (
        patch(
            "fractalpus.autopilot.proprioception.probes.collect_proprioception_snapshot",
            return_value={"metrics": {"active_shifts": 1}},
        ),
        patch(
            "fractalpus.autopilot.proprioception.critic.evaluate_snapshot",
            side_effect=_slow_critic,
        ),
        patch(
            "fractalpus.autopilot.proprioception.reflexes.apply_reflexes",
            return_value={"actions_taken": []},
        ),
    ):
        t0 = time.perf_counter()
        tick_res = sup.tick(dry_run=False)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        assert elapsed_ms < 300.0, f"Proprioception blocked main tick for {elapsed_ms:.1f} ms"
        prop_receipt = tick_res["subsystems"]["proprioception"]
        assert prop_receipt["ok"] is True
        assert prop_receipt["status"] == "running_async"

        # Wait for background S2 to finish and persist .ops/proprioception_latest.json
        deadline = time.monotonic() + 3.0
        latest_path = tmp_path / ".ops" / "proprioception_latest.json"
        while time.monotonic() < deadline and not latest_path.is_file():
            time.sleep(0.05)

        assert latest_path.is_file(), "Background proprioception worker did not persist receipt"
        persisted = json.loads(latest_path.read_text(encoding="utf-8"))
        assert persisted["status"] == "ok"
        assert persisted["classification"] == "healthy"


def test_release_train_status_and_plan_agree_on_origin_main_ref(tmp_path: Path) -> None:
    repo, origin_sha = _init_git_repo_with_origin_main(tmp_path)

    status_payload = get_release_train_status(repo)
    plan_payload = plan_release(repo, run_parity=False)

    assert status_payload["ok"] is True
    assert status_payload["base_ref"] == "origin/main"
    assert status_payload["target_sha"] == origin_sha
    assert plan_payload["branch"] == "origin/main"
    assert plan_payload["head_sha"] == origin_sha
