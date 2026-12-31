"""Fail-closed behavioral edge tests for adaptive_scheduler and ci_triage_v2 (TI-2 #6604)."""

from __future__ import annotations

import math
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.adaptive_scheduler import (
    AdaptiveScheduler,
    AdaptiveSchedulerConfig,
    get_process_rss_mb,
)
from fractalpus.autopilot.ci_triage_v2 import (
    CITriageSniperV2,
    _extract_jev_family_choice,
    _is_accepted_dispatch_entry,
    classify_failure,
    compute_mttg_metrics,
    extract_suspect_files,
)


class TestAdaptiveSchedulerFailClosed:
    """Validate pure-stdlib fail-closed numeric/type checks in adaptive_scheduler."""

    def test_valid_config_baseline(self) -> None:
        cfg = AdaptiveSchedulerConfig(
            backoff_schedule=(1.0, 2.5, 5.0),
            jitter_ratio=0.1,
            cpu_budget_pct=3.5,
            rss_soft_limit_mb=256.0,
            max_throttle_factor=2.0,
            watch_poll_interval=0.05,
        )
        assert cfg.backoff_schedule == (1.0, 2.5, 5.0)
        assert cfg.jitter_ratio == 0.1
        assert cfg.cpu_budget_pct == 3.5

    @pytest.mark.parametrize(
        "bad_schedule",
        [
            (),
            (0.0,),
            (-1.0,),
            (math.nan,),
            (math.inf,),
            (-math.inf,),
            (True,),
            (1.0, False),
            ("12",),
            (b"12",),
            ("bad",),
        ],
    )
    def test_config_rejects_invalid_backoff_schedule(self, bad_schedule: Any) -> None:
        with pytest.raises(ValueError, match="backoff_schedule"):
            AdaptiveSchedulerConfig(backoff_schedule=bad_schedule)

    @pytest.mark.parametrize("bad_val", [True, False, math.nan, math.inf, -math.inf, "0.2"])
    def test_config_rejects_invalid_jitter_ratio(self, bad_val: Any) -> None:
        with pytest.raises(ValueError, match="jitter_ratio"):
            AdaptiveSchedulerConfig(jitter_ratio=bad_val)

    @pytest.mark.parametrize("bad_val", [True, False, 0.0, -1.0, math.nan, math.inf, "2.0"])
    def test_config_rejects_invalid_cpu_budget_pct(self, bad_val: Any) -> None:
        with pytest.raises(ValueError, match="cpu_budget_pct"):
            AdaptiveSchedulerConfig(cpu_budget_pct=bad_val)

    @pytest.mark.parametrize("bad_val", [True, False, 0.0, -10.0, math.nan, math.inf, "512"])
    def test_config_rejects_invalid_rss_soft_limit_mb(self, bad_val: Any) -> None:
        with pytest.raises(ValueError, match="rss_soft_limit_mb"):
            AdaptiveSchedulerConfig(rss_soft_limit_mb=bad_val)

    @pytest.mark.parametrize("bad_val", [True, False, 0.5, 0.0, -1.0, math.nan, math.inf, "2"])
    def test_config_rejects_invalid_max_throttle_factor(self, bad_val: Any) -> None:
        with pytest.raises(ValueError, match="max_throttle_factor"):
            AdaptiveSchedulerConfig(max_throttle_factor=bad_val)

    @pytest.mark.parametrize("bad_val", [True, False, 0.0, -0.1, math.nan, math.inf, "0.05"])
    def test_config_rejects_invalid_watch_poll_interval(self, bad_val: Any) -> None:
        with pytest.raises(ValueError, match="watch_poll_interval"):
            AdaptiveSchedulerConfig(watch_poll_interval=bad_val)

    @pytest.mark.parametrize("bad_pid", [True, False, -1, 0, 1.5, math.nan, "123"])
    def test_get_process_rss_mb_rejects_invalid_pid(self, bad_pid: Any) -> None:
        assert get_process_rss_mb(bad_pid) is None

    @pytest.mark.parametrize("bad_timeout", [True, False, math.nan, math.inf, -math.inf, "1.0"])
    def test_wait_rejects_invalid_timeout(self, bad_timeout: Any) -> None:
        sched = AdaptiveScheduler(AdaptiveSchedulerConfig(backoff_schedule=(0.05,)))
        with pytest.raises(ValueError, match="timeout"):
            sched.wait(timeout=bad_timeout)

    @pytest.mark.parametrize("bad_rss", [True, False, math.nan, math.inf, -math.inf, -5.0, "bad"])
    def test_sample_resources_ignores_corrupt_rss(self, bad_rss: Any) -> None:
        sched = AdaptiveScheduler(
            AdaptiveSchedulerConfig(backoff_schedule=(0.05,)),
            rss_sampler=lambda: bad_rss,
        )
        telemetry = sched.sample_resources()
        assert telemetry["rss_mb"] is None
        assert math.isfinite(telemetry["effective_interval"])


class TestCITriageV2FailClosed:
    """Validate pure-stdlib fail-closed checks in ci_triage_v2."""

    @pytest.mark.parametrize("bad_max", [True, False, -1, 1.5, math.nan, "3"])
    def test_extract_suspect_files_rejects_invalid_max_files(self, bad_max: Any) -> None:
        with pytest.raises(ValueError, match="max_files"):
            extract_suspect_files("FAILED tests/test_a.py::test_x", max_files=bad_max)

    def test_compute_mttg_metrics_skips_corrupt_entries(self) -> None:
        history: list[Any] = [
            "not-a-dict",
            {"time_to_green_sec": True, "deterministic_category": "lint"},
            {"time_to_green_sec": math.nan, "deterministic_category": "lint"},
            {"time_to_green_sec": math.inf, "deterministic_category": "lint"},
            {"time_to_green_sec": -12.0, "deterministic_category": "lint"},
            {"time_to_green_sec": "42", "deterministic_category": "lint"},
            {"time_to_green_sec": 10.0, "deterministic_category": "lint"},
            {"time_to_green_sec": 30.0, "deterministic_category": "type"},
        ]
        metrics = compute_mttg_metrics(history, {"1": {}})
        assert metrics["resolved_count"] == 2
        assert metrics["open_incidents_count"] == 1
        assert metrics["mean_time_to_green_sec"] == 20.0
        assert "lint" in metrics["by_category"]
        assert "type" in metrics["by_category"]

    def test_extract_jev_family_choice_rejects_non_finite_and_unknown_probs(self) -> None:
        bad_payload = {
            "answers": {
                "family": {
                    "probabilities": {
                        "infra_flake": math.nan,
                        "merge_conflict": math.inf,
                        "not_a_real_family": 0.99,
                        "static_lint_or_guard": -0.5,
                        "isolated_test_failure": 0.7,
                    }
                }
            }
        }
        assert _extract_jev_family_choice(bad_payload) == "isolated_test_failure"

        all_bad_payload = {
            "answers": {
                "family": {
                    "probabilities": {
                        "infra_flake": math.nan,
                        "merge_conflict": math.inf,
                        "bogus": 1.0,
                    }
                }
            }
        }
        assert _extract_jev_family_choice(all_bad_payload) is None

    @pytest.mark.parametrize(
        "entry",
        [
            None,
            "bad",
            {},
            {"returncode": True, "launch_accepted": True},
            {"returncode": 1, "launch_accepted": True},
            {"returncode": 0, "launch_accepted": False},
            {"returncode": 0, "launch_accepted": "yes"},
        ],
    )
    def test_is_accepted_dispatch_entry_fails_closed(self, entry: Any) -> None:
        assert _is_accepted_dispatch_entry(entry) is False

    def test_is_accepted_dispatch_entry_accepts_valid(self) -> None:
        assert _is_accepted_dispatch_entry({"returncode": 0, "launch_accepted": True}) is True

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"interval": 0},
            {"interval": -5},
            {"interval": True},
            {"log_tail_chars": 0},
            {"log_tail_chars": False},
            {"deadline_sec": 0.0},
            {"deadline_sec": -1.0},
            {"deadline_sec": math.nan},
            {"deadline_sec": math.inf},
            {"deadline_sec": True},
            {"billing_alert_cooldown_sec": -1.0},
            {"billing_alert_cooldown_sec": math.nan},
            {"billing_alert_cooldown_sec": math.inf},
            {"billing_alert_cooldown_sec": False},
        ],
    )
    def test_sniper_config_rejects_invalid_numeric_params(
        self, tmp_path: Path, kwargs: dict[str, Any]
    ) -> None:
        with pytest.raises(ValueError):
            CITriageSniperV2(repo_root=tmp_path, **kwargs)

    @pytest.mark.parametrize("bad_deadline", [0.0, -2.0, math.nan, math.inf, True, "5"])
    def test_run_once_rejects_invalid_deadline_override(
        self, tmp_path: Path, bad_deadline: Any
    ) -> None:
        sniper = CITriageSniperV2(
            repo_root=tmp_path,
            dry_run=True,
            use_jev=False,
            subprocess_runner=lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr=""),
        )
        with pytest.raises(ValueError, match="deadline_sec"):
            sniper.run_once(deadline_sec=bad_deadline)

    def test_classify_failure_billing_short_circuits_sniper(self) -> None:
        result = classify_failure(
            "The job was not started because recent account payments have failed or your spending limit needs to be increased.",
            check_name="pytest",
            use_jev=False,
        )
        assert result["classification"] == "EXTERNAL_INFRA_BLOCK"
        assert result["spawn_sniper"] is False
        assert result["family"] == "infra_billing_or_quota"
