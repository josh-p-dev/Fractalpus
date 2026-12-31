"""Edge-case behavioral tests for multi-repo autopilot hub and playbooks."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from fractalpus.autopilot.multi_repo_hub import (
    MultiRepoAutopilotHub,
    _load_registry,
    enroll_repo,
    list_enrolled_repos,
    prune_stale_repos,
    start_hub_daemon,
    stop_hub,
    unenroll_repo,
    write_hub_repo_heartbeat,
)
from fractalpus.autopilot.multi_repo_playbooks import (
    FleetConcurrencyGovernor,
    run_repo_playbooks,
    triage_repo_prs,
)

NON_FINITE_FLOATS = (math.nan, math.inf, -math.inf)


class TestEnrollAndUnenrollValidation:
    @pytest.mark.parametrize("bad_repo", ["", "   ", "\t\n"])
    def test_enroll_repo_rejects_empty_repo_dir(self, tmp_path: Path, bad_repo: str) -> None:
        with pytest.raises(ValueError, match="repo_dir"):
            enroll_repo(bad_repo, hub_dir=tmp_path)

    @pytest.mark.parametrize("bad_interval", NON_FINITE_FLOATS)
    def test_enroll_repo_rejects_non_finite_interval(self, tmp_path: Path, bad_interval: float) -> None:
        repo = tmp_path / "repo_a"
        repo.mkdir()
        with pytest.raises(ValueError, match="interval"):
            enroll_repo(repo, interval=bad_interval, hub_dir=tmp_path)

    @pytest.mark.parametrize("bad_repo", ["", "   ", "\t\n"])
    def test_unenroll_repo_rejects_empty_repo_dir(self, tmp_path: Path, bad_repo: str) -> None:
        with pytest.raises(ValueError, match="repo_dir"):
            unenroll_repo(bad_repo, hub_dir=tmp_path)


class TestHubLifecycleValidation:
    @pytest.mark.parametrize("bad_timeout", NON_FINITE_FLOATS)
    def test_stop_hub_rejects_non_finite_timeout(self, tmp_path: Path, bad_timeout: float) -> None:
        with pytest.raises(ValueError, match="timeout"):
            stop_hub(timeout=bad_timeout, hub_dir=tmp_path)

    @pytest.mark.parametrize("bad_val", NON_FINITE_FLOATS)
    def test_start_hub_daemon_rejects_non_finite_poll_interval(self, tmp_path: Path, bad_val: float) -> None:
        with pytest.raises(ValueError, match="poll_interval"):
            start_hub_daemon(hub_dir=tmp_path, poll_interval=bad_val)

    @pytest.mark.parametrize("bad_val", NON_FINITE_FLOATS)
    def test_start_hub_daemon_rejects_non_finite_wait_timeout(self, tmp_path: Path, bad_val: float) -> None:
        with pytest.raises(ValueError, match="wait_timeout"):
            start_hub_daemon(hub_dir=tmp_path, wait_timeout=bad_val)

    @pytest.mark.parametrize("bad_duration", NON_FINITE_FLOATS)
    def test_write_hub_repo_heartbeat_rejects_non_finite_duration_ms(
        self, tmp_path: Path, bad_duration: float
    ) -> None:
        with pytest.raises(ValueError, match="duration_ms"):
            write_hub_repo_heartbeat(
                tmp_path,
                hub_pid=1234,
                status="running",
                tick_count=1,
                last_tick_utc="2026-01-01T00:00:00Z",
                duration_ms=bad_duration,
            )


class TestMultiRepoAutopilotHubInit:
    @pytest.mark.parametrize("bad_val", NON_FINITE_FLOATS)
    def test_init_rejects_non_finite_poll_interval(self, tmp_path: Path, bad_val: float) -> None:
        with pytest.raises(ValueError, match="poll_interval"):
            MultiRepoAutopilotHub(hub_dir=tmp_path, poll_interval=bad_val)

    @pytest.mark.parametrize("bad_val", NON_FINITE_FLOATS)
    def test_init_rejects_non_finite_repo_tick_timeout(self, tmp_path: Path, bad_val: float) -> None:
        with pytest.raises(ValueError, match="repo_tick_timeout"):
            MultiRepoAutopilotHub(hub_dir=tmp_path, repo_tick_timeout=bad_val)

    @pytest.mark.parametrize("env_val", ["nan", "inf", "-inf", "NaN", "Infinity"])
    def test_default_repo_tick_timeout_falls_back_on_non_finite_env(
        self, monkeypatch: pytest.MonkeyPatch, env_val: str
    ) -> None:
        monkeypatch.setenv("FRACTALPUS_HUB_REPO_TICK_TIMEOUT_S", env_val)
        assert MultiRepoAutopilotHub._default_repo_tick_timeout() == 30.0


class TestFleetConcurrencyGovernorEdges:
    @pytest.mark.parametrize("bad_val", NON_FINITE_FLOATS)
    @pytest.mark.parametrize(
        "kwarg",
        ["ram_per_worker_mb", "min_free_ram_mb", "cpu_high_watermark_pct"],
    )
    def test_init_rejects_non_finite_parameters(self, kwarg: str, bad_val: float) -> None:
        with pytest.raises(ValueError, match=kwarg):
            FleetConcurrencyGovernor(**{kwarg: bad_val})

    @pytest.mark.parametrize("bad_val", NON_FINITE_FLOATS)
    def test_record_rate_limit_rejects_non_finite_retry_after(self, bad_val: float) -> None:
        gov = FleetConcurrencyGovernor()
        with pytest.raises(ValueError, match="retry_after_sec"):
            gov.record_rate_limit(bad_val)

    @pytest.mark.parametrize("bad_probe_val", NON_FINITE_FLOATS)
    def test_snapshot_handles_non_finite_ram_and_cpu_probes(self, bad_probe_val: float) -> None:
        gov = FleetConcurrencyGovernor(
            ram_probe=lambda: bad_probe_val,
            cpu_probe=lambda: bad_probe_val,
        )
        snap = gov.snapshot(pending_repos=4)
        assert snap.available_ram_mb is None
        assert snap.cpu_percent is None
        assert snap.recommended_concurrency == 4
        assert snap.reason == "unconstrained_headroom"


class TestTriageRepoPrsEdges:
    @pytest.mark.parametrize("bad_stale", NON_FINITE_FLOATS)
    def test_rejects_non_finite_stale_hours(self, tmp_path: Path, bad_stale: float) -> None:
        with pytest.raises(ValueError, match="stale_hours"):
            triage_repo_prs(tmp_path, pr_records=[], stale_hours=bad_stale)

    @pytest.mark.parametrize("bad_age", NON_FINITE_FLOATS)
    def test_non_finite_age_hours_does_not_mark_stale_or_crash(
        self, tmp_path: Path, bad_age: float
    ) -> None:
        result = triage_repo_prs(
            tmp_path,
            pr_records=[{"number": 7, "title": "PR edge", "age_hours": bad_age}],
            stale_hours=24.0,
        )
        assert result["stale"] == []
        assert len(result["needs_review"]) == 1
        assert result["needs_review"][0]["number"] == 7


class TestRunRepoPlaybooksEdges:
    def test_rejects_duplicate_playbooks(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="Duplicate playbooks"):
            run_repo_playbooks(tmp_path, playbooks=["pr_triage", "pr_triage"])

    @pytest.mark.parametrize("bad_repo", ["", "   "])
    def test_rejects_empty_repo_dir(self, bad_repo: str) -> None:
        with pytest.raises(ValueError, match="repo_dir"):
            run_repo_playbooks(bad_repo, playbooks=[])

    def test_rejects_non_mapping_playbook_spec(self, tmp_path: Path) -> None:
        res = run_repo_playbooks(
            tmp_path,
            playbooks=[],
            context={"playbook_spec": ["not", "a", "mapping"]},
        )
        assert res["ok"] is False
        assert "playbook_spec" in res["errors"]
        assert "mapping" in res["errors"]["playbook_spec"]

    def test_rejects_cross_repo_playbook_spec(self, tmp_path: Path) -> None:
        repo_a = tmp_path / "repo_a"
        repo_b = tmp_path / "repo_b"
        repo_a.mkdir()
        repo_b.mkdir()
        res = run_repo_playbooks(
            repo_a,
            playbooks=[],
            context={"playbook_spec": {"repo_dir": str(repo_b)}},
        )
        assert res["ok"] is False
        assert "cross-repo" in res["errors"]["playbook_spec"]


class TestRegistryRoundTripAndCorruptRecovery:
    def test_enroll_list_unenroll_prune_round_trip(self, tmp_path: Path) -> None:
        hub_dir = tmp_path / "hub"
        repo_live = tmp_path / "repo_live"
        repo_ephemeral = tmp_path / "repo_ephemeral"
        repo_live.mkdir()
        repo_ephemeral.mkdir()

        enroll_repo(repo_live, interval=2.5, hub_dir=hub_dir)
        enroll_repo(repo_ephemeral, interval=3.0, hub_dir=hub_dir)
        listed = list_enrolled_repos(hub_dir=hub_dir)
        assert len(listed) == 2

        unenroll_res = unenroll_repo(repo_live, hub_dir=hub_dir)
        assert unenroll_res["ok"] is True
        assert unenroll_res["removed"] is True
        assert unenroll_res["remaining_count"] == 1

        # Remove repo_ephemeral from disk and verify prune_stale_repos drops it.
        repo_ephemeral.rmdir()
        prune_res = prune_stale_repos(hub_dir=hub_dir)
        assert prune_res["ok"] is True
        assert prune_res["pruned_count"] == 1
        assert prune_res["remaining_count"] == 0
        assert list_enrolled_repos(hub_dir=hub_dir) == []

    def test_load_registry_recovers_from_corrupt_json(self, tmp_path: Path) -> None:
        state_path = tmp_path / "autopilot_hub.json"
        state_path.write_text("{not valid json!!!", encoding="utf-8")
        reg = _load_registry(state_path)
        assert reg["schema_version"] == 1
        assert reg["repos"] == {}
