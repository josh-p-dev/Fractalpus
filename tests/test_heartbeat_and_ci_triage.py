"""Behavioral tests for DynamicResourceGovernor, HeartbeatSupervisorDaemon, and CITriageSniperV2."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from test_rsi_tighten_reaper_prgate_bloodgate import (
    _init_temp_git_repo_with_worktree,
    _set_git_index_mtime,
)

from fractalpus.autopilot.ci_triage_v2 import (
    CITriageSniperV2,
    classify_failure,
    extract_run_and_job_ids,
)
from fractalpus.autopilot.heartbeat_supervisor import (
    DynamicResourceGovernor,
    HeartbeatSupervisorDaemon,
)
from fractalpus.commands import discover_commands


def _completed(stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


class TestDynamicResourceGovernor:
    def test_allows_spawn_when_headroom_and_no_backoff(self, tmp_path: Path) -> None:
        now = 1_700_000_000.0
        gov = DynamicResourceGovernor(
            repo_root=tmp_path,
            min_ram_headroom_gb=10.0,
            ram_per_lane_gb=2.0,
            ram_probe=lambda: 26.0,
            cpu_probe=lambda: 35.0,
            worktree_probe=lambda: 4,
            clock=lambda: now,
        )
        res = gov.evaluate()
        assert res["can_spawn"] is True
        assert res["recommended_delta"] == 8
        assert res["free_ram_gb"] == 26.0
        assert res["min_ram_headroom_gb"] == 10.0
        assert res["retry_after_sec"] == 0.0

    def test_blocks_spawn_below_ram_headroom(self, tmp_path: Path) -> None:
        gov = DynamicResourceGovernor(
            repo_root=tmp_path,
            min_ram_headroom_gb=10.0,
            ram_probe=lambda: 4.0,
            cpu_probe=lambda: 20.0,
            worktree_probe=lambda: 2,
        )
        res = gov.evaluate()
        assert res["can_spawn"] is False
        assert res["recommended_delta"] == -1
        assert res["reason"] == "ram_below_headroom"

    def test_blocks_spawn_during_429_backoff_and_recovers(self, tmp_path: Path) -> None:
        clock_now = [1_700_000_000.0]
        gov = DynamicResourceGovernor(
            repo_root=tmp_path,
            min_ram_headroom_gb=10.0,
            ram_probe=lambda: 24.0,
            cpu_probe=lambda: 15.0,
            worktree_probe=lambda: 1,
            clock=lambda: clock_now[0],
        )
        gov.record_rate_limit(45.0)
        during = gov.evaluate()
        assert during["can_spawn"] is False
        assert during["retry_after_sec"] == pytest.approx(45.0)
        assert during["reason"] == "rate_limit_backoff_active"

        clock_now[0] += 50.0
        after = gov.evaluate()
        assert after["can_spawn"] is True
        assert after["retry_after_sec"] == 0.0

    def test_zero_invented_caps_in_source(self) -> None:
        src = Path("fractalpus/autopilot/heartbeat_supervisor.py").read_text(encoding="utf-8")
        for forbidden in ("HARD_CAP", "MAX_WORKERS", "MAX_TABS", "clamp_"):
            assert forbidden not in src


class TestHeartbeatSupervisorDaemon:
    def _seed_lane(
        self,
        tmp_path: Path,
        cid: str,
        *,
        silence_sec: float,
        now: float,
        status: str = "active",
    ) -> tuple[Path, Path, Path]:
        shifts_dir = tmp_path / "shifts"
        shifts_dir.mkdir(parents=True, exist_ok=True)
        brain_dir = tmp_path / "brain"
        log_file = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text('{"event": "turn"}\n', encoding="utf-8")
        mtime = now - silence_sec
        os.utime(log_file, (mtime, mtime))

        _, wt = _init_temp_git_repo_with_worktree(tmp_path / "wt" / cid)
        _set_git_index_mtime(wt, mtime)
        card = {
            "cid": cid,
            "status": status,
            "worktree": str(wt),
            "issue": 2121,
            "role": "sniper",
        }
        (shifts_dir / f"{cid}.json").write_text(json.dumps(card), encoding="utf-8")
        return shifts_dir, brain_dir, wt

    def test_120s_nudge_then_240s_rescue_and_archive(self, tmp_path: Path) -> None:
        clock_now = [1_700_000_500.0]
        cid = "lane-zombie-1"
        shifts_dir, brain_dir, wt = self._seed_lane(
            tmp_path, cid, silence_sec=130.0, now=clock_now[0]
        )
        invoked: list[list[str]] = []

        def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            invoked.append(cmd)
            return _completed()

        gov = DynamicResourceGovernor(
            repo_root=tmp_path,
            ram_probe=lambda: 24.0,
            cpu_probe=lambda: 20.0,
            worktree_probe=lambda: 1,
            clock=lambda: clock_now[0],
        )
        daemon = HeartbeatSupervisorDaemon(
            repo_root=tmp_path,
            shifts_dir=shifts_dir,
            brain_dir=brain_dir,
            nudge_sec=120,
            rescue_sec=240,
            dry_run=False,
            use_jev=False,
            governor=gov,
            subprocess_runner=fake_runner,
            active_process_checker=lambda _: False,
            live_state_checker=lambda _cid: "IDLE",
            clock=lambda: clock_now[0],
        )

        # Pass 1: 130s silence -> auto-nudge
        r1 = daemon.run_once()
        assert len(r1["actions"]) == 1
        assert r1["actions"][0]["action"] == "nudge"
        assert invoked[0][:7] == [
            "fractalpus",
            "bus",
            "send",
            "--to",
            cid,
            "--kind",
            "HEARTBEAT_ALERT",
        ]

        # Pass 2: advance 120s (total 250s silence) -> rescue sniper + retire --archive
        clock_now[0] += 120.0
        r2 = daemon.run_once()
        assert len(r2["actions"]) == 1
        assert r2["actions"][0]["action"] == "rescue_and_retire"
        assert invoked[1][:3] == ["fractalpus", "bus", "launch-sniper"]
        assert str(wt) in invoked[1]
        assert invoked[2] == [
            "fractalpus",
            "bus",
            "retire",
            "--cid",
            cid,
            "--no-recursive",
            "--archive",
        ]

        # Telemetry JSONL recorded both events
        events = [
            json.loads(line)
            for line in daemon.events_path.read_text(encoding="utf-8").splitlines()  # type: ignore[union-attr]
        ]
        assert [e["action"] for e in events] == ["nudge", "rescue_and_retire"]

    def test_active_subprocess_suppresses_nudge(self, tmp_path: Path) -> None:
        now = 1_700_000_500.0
        shifts_dir, brain_dir, _ = self._seed_lane(tmp_path, "lane-busy", silence_sec=200.0, now=now)
        invoked: list[list[str]] = []
        daemon = HeartbeatSupervisorDaemon(
            repo_root=tmp_path,
            shifts_dir=shifts_dir,
            brain_dir=brain_dir,
            use_jev=False,
            subprocess_runner=lambda cmd: (invoked.append(cmd), _completed())[1],
            active_process_checker=lambda _: True,
            clock=lambda: now,
        )
        res = daemon.run_once()
        assert res["actions"][0]["action"] == "skip_active_subprocess"
        assert invoked == []


class TestCITriageSniperV2:
    @pytest.mark.parametrize(
        ("log_text", "expected_family"),
        [
            ("CONFLICT (content): Merge conflict in foo.py", "merge_conflict"),
            ("RuntimeError: JEV_API_KEY not set in unkeyed CI", "missing_env_unkeyed_ci"),
            ("ruff check failed: F401 unused import", "static_lint_or_guard"),
            ("502 Bad Gateway: runner lost communication", "infra_flake"),
            ("FAILED tests/test_core.py::test_math - AssertionError", "isolated_test_failure"),
        ],
    )
    def test_classify_failure_families(self, log_text: str, expected_family: str) -> None:
        result = classify_failure(log_text, use_jev=False)
        assert result["family"] == expected_family

    def test_extract_run_and_job_ids(self) -> None:
        url = "https://github.com/josh-p-dev/Fractalpus/actions/runs/123456/job/987654"
        assert extract_run_and_job_ids(url) == ("123456", "987654")

    def test_sha_deduplication_dispatches_once_per_commit(self, tmp_path: Path) -> None:
        prs_payload = [
            {
                "number": 2199,
                "headRefName": "feat/demo",
                "headRefOid": "abc1234567890",
                "url": "https://github.com/josh-p-dev/Fractalpus/pull/2199",
                "title": "Demo PR",
                "statusCheckRollup": [
                    {
                        "name": "pytest",
                        "conclusion": "FAILURE",
                        "detailsUrl": "https://github.com/josh-p-dev/Fractalpus/actions/runs/111/job/222",
                    }
                ],
            }
        ]
        dispatched_cmds: list[list[str]] = []

        def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["gh", "pr", "list"]:
                return _completed(json.dumps(prs_payload))
            if cmd[:3] == ["gh", "run", "view"]:
                return _completed("FAILED tests/test_demo.py::test_x - AssertionError")
            if cmd[:1] == ["git"]:
                return _completed("worktree C:/wt/demo\nbranch refs/heads/feat/demo\n")
            dispatched_cmds.append(cmd)
            return _completed()

        sniper = CITriageSniperV2(
            repo_root=tmp_path,
            dry_run=False,
            use_jev=False,
            subprocess_runner=fake_runner,
        )
        first = sniper.run_once()
        assert len(first["actions"]) == 1
        assert first["actions"][0]["family"] == "isolated_test_failure"
        assert first["actions"][0]["worktree"] == "C:/wt/demo"
        assert len(dispatched_cmds) == 1

        # Second sweep on identical SHA must deduplicate (0 new dispatches)
        second = sniper.run_once()
        assert second["actions"] == []
        assert len(dispatched_cmds) == 1


def test_cli_cell_registers_both_commands() -> None:
    specs = discover_commands(reload=True)
    assert "supervisor-daemon" in specs
    assert "ci-triage" in specs
