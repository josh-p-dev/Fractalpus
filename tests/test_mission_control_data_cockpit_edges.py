"""Behavioral fail-closed edge tests for mission_control data and multi_repo_cockpit."""

from __future__ import annotations

import json
import math
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.mission_control import data as mc_data
from fractalpus.mission_control import multi_repo_cockpit as cockpit


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    "bad_timeout",
    [float("nan"), float("inf"), float("-inf"), 0.0, -3.5, True, False],
)
def test_resolve_gh_timeout_rejects_nonfinite_and_invalid(
    monkeypatch: pytest.MonkeyPatch, bad_timeout: float | bool
) -> None:
    monkeypatch.delenv("FRACTALPUS_MC_GH_TIMEOUT_S", raising=False)
    assert mc_data._resolve_gh_timeout_s(bad_timeout) == mc_data._DEFAULT_SUBPROCESS_TIMEOUT_S


@pytest.mark.parametrize("env_val", ["nan", "inf", "-inf", "0", "-10", "not-a-number"])
def test_resolve_gh_timeout_env_rejects_invalid(
    monkeypatch: pytest.MonkeyPatch, env_val: str
) -> None:
    monkeypatch.setenv("FRACTALPUS_MC_GH_TIMEOUT_S", env_val)
    assert mc_data._resolve_gh_timeout_s() == mc_data._DEFAULT_SUBPROCESS_TIMEOUT_S


def test_resolve_gh_timeout_accepts_valid_positive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_MC_GH_TIMEOUT_S", "7.5")
    assert mc_data._resolve_gh_timeout_s() == 7.5
    assert mc_data._resolve_gh_timeout_s(4.25) == 4.25


def test_collect_autopilot_health_fail_closed_on_nonfinite_and_corrupt(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    daemon_path = ops_dir / "autopilot_daemon.json"

    # Empty file
    _write_text(daemon_path, "")
    empty = mc_data.collect_autopilot_health(tmp_path)
    assert empty["observed"] is False
    assert empty["status"] == "idle"

    # Corrupt JSON
    _write_text(daemon_path, "{broken json")
    corrupt = mc_data.collect_autopilot_health(tmp_path)
    assert corrupt["observed"] is False
    assert corrupt["status"] == "idle"

    # Non-finite latency and bool tick_count
    _write_text(
        daemon_path,
        '{"status": "healthy", "tick_latency_ms": NaN, "tick_count": true, "last_errors": "nope"}',
    )
    bad = mc_data.collect_autopilot_health(tmp_path)
    assert bad["observed"] is True
    assert bad["tick_latency_ms"] is None
    assert bad["tick_count"] == 0
    assert bad["error_count"] == 0

    # Negative and Inf latency
    _write_text(daemon_path, '{"status": "running", "tick_latency_ms": Infinity, "tick_count": -4}')
    inf_case = mc_data.collect_autopilot_health(tmp_path)
    assert inf_case["tick_latency_ms"] is None
    assert inf_case["tick_count"] == 0

    # Valid finite metrics remain intact
    _write_text(
        daemon_path,
        json.dumps({"status": "healthy", "tick_latency_ms": 12.34, "tick_count": 9}),
    )
    valid = mc_data.collect_autopilot_health(tmp_path)
    assert valid["tick_latency_ms"] == 12.3
    assert valid["tick_count"] == 9


def test_collect_backlog_runway_handles_malformed_metrics(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    _write_text(
        ops_dir / "board_audit_cache.json",
        '{"total_findings": "bad", "stale_in_progress": true, "starved_mega_epics": NaN}',
    )
    res = mc_data.collect_backlog_runway(tmp_path)
    assert res["observed"] is True
    assert res["total_items"] == 0
    assert res["stale_in_progress"] == 0
    assert res["starved_epics"] == 0
    assert res["status"] == "empty"


def test_collect_cost_savings_roi_ignores_nonfinite_and_bool_money(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ledger = ops_dir / "openrouter" / "receipts.jsonl"
    lines = [
        '{"cost_usd": NaN, "cache_savings_usd": Infinity}',
        '{"cost_usd": true, "cache_savings_usd": false}',
        '{"cost_usd": 0.0125, "cache_savings_usd": 0.005}',
        "{corrupt line",
        "",
    ]
    _write_text(ledger, "\n".join(lines) + "\n")

    roi = mc_data.collect_cost_savings_roi(tmp_path)
    assert roi["observed"] is True
    assert roi["deep_reasoning_runs"] == 3
    assert math.isfinite(roi["realized_spend_usd"])
    assert math.isfinite(roi["cache_savings_usd"])
    assert roi["realized_spend_usd"] == 0.0125
    assert roi["cache_savings_usd"] == 0.005


def test_collect_substrates_status_ignores_nonfinite_openrouter_metrics(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    _write_text(
        ops_dir / "openrouter" / "runs.jsonl",
        '{"run_id": "r1", "model": "m1", "cost_usd": NaN, "cache_hit_rate": Infinity, "mind_count": true}\n'
        '{"run_id": "r2", "model": "m2", "cost_usd": 0.25, "cache_hit_rate": 0.5, "mind_count": 3}\n',
    )

    sub = mc_data.collect_substrates_status(tmp_path)
    or_squad = sub["openrouter_squad"]
    assert or_squad["observed"] is True
    assert math.isfinite(or_squad["spend_usd"])
    assert or_squad["spend_usd"] == 0.25
    assert math.isfinite(or_squad["cache_hit_rate"])
    assert or_squad["cache_hit_rate"] == 0.5
    assert or_squad["mind_count"] == 3


def test_format_plain_english_event_handles_nonfinite_and_malformed_fields() -> None:
    s0_nan = mc_data.format_plain_english_event(
        "s0_speedup",
        {"name": "py-lint", "duration_ms": float("nan")},
    )
    assert "nan" not in s0_nan.lower()
    assert "py-lint" in s0_nan

    s0_inf = mc_data.format_plain_english_event(
        "s0_speedup",
        {"name": "py-test", "duration_ms": float("inf")},
    )
    assert "inf" not in s0_inf.lower()

    summary = mc_data.format_plain_english_event(
        "summary",
        {"agents": "bad", "epics": True, "s0_speedups": float("nan"), "ghost_hands_seats": -2},
    )
    assert "0 active agent(s)" in summary
    assert "0 goal area(s)" in summary


def test_live_mission_feed_survives_malformed_board_audit(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    _write_text(
        ops_dir / "board_audit_cache.json",
        '{"stale_in_progress": "oops", "starved_mega_epics": NaN, "total_findings": true}',
    )
    _write_text(ops_dir / "capability_ledger.jsonl", "")

    feed = mc_data.LiveMissionFeed(tmp_path)
    delta = feed.poll_delta()
    assert delta["counts"]["epics"] == 1
    assert delta["events"][0]["details"]["stale_in_progress"] == 0
    assert delta["events"][0]["details"]["starved_mega_epics"] == 0
    assert delta["events"][0]["details"]["total_findings"] == 0


def test_discover_cockpit_workspaces_skips_malformed_hub_entries() -> None:
    with patch.object(
        cockpit,
        "list_enrolled_repos",
        return_value=["not-a-dict", None, {"repo_dir": ""}, {"repo_dir": "   "}],
    ):
        entries, source = cockpit.discover_cockpit_workspaces()
    assert source == "autopilot_hub"
    assert entries == []


def test_collect_multi_repo_cockpit_missing_repo_and_corrupt_json(tmp_path: Path) -> None:
    missing_repo = tmp_path / "does-not-exist"
    corrupt_repo = tmp_path / "corrupt-repo"
    ops_dir = corrupt_repo / ".ops"
    _write_text(ops_dir / "autopilot_daemon.json", "{not valid json")
    _write_text(ops_dir / "organs_health.json", "")

    snap = cockpit.collect_multi_repo_cockpit(
        workspace_roots=[missing_repo, corrupt_repo],
        include_prs=False,
    )
    assert snap["totals"]["enrolled_repos"] == 2
    assert snap["totals"]["degraded_repos"] == 2
    assert snap["totals"]["healthy_repos"] == 0
    assert snap["totals"]["max_tick_latency_ms"] is None
    assert snap["totals"]["max_tick_age_s"] is None

    by_name = {r["repo_name"]: r for r in snap["repos"]}
    assert by_name["does-not-exist"]["exists"] is False
    assert by_name["does-not-exist"]["status"] == "degraded"
    assert any(a["organ"] == "workspace" for a in by_name["does-not-exist"]["degraded_organ_alerts"])

    corrupt_alerts = by_name["corrupt-repo"]["degraded_organ_alerts"]
    assert any(a["organ"] == "autopilot_daemon" for a in corrupt_alerts)
    assert any(a["organ"] == "organs_health" for a in corrupt_alerts)


def test_collect_multi_repo_cockpit_filters_nonfinite_totals(tmp_path: Path) -> None:
    repo = tmp_path / "repo-a"
    ops_dir = repo / ".ops"
    _write_text(ops_dir / "autopilot_daemon.json", json.dumps({"status": "healthy", "tick_latency_ms": 20.0}))

    with patch.object(
        cockpit,
        "collect_autopilot_health",
        return_value={
            "observed": True,
            "status": "healthy",
            "tick_latency_ms": float("nan"),
            "tick_count": True,
            "last_tick_utc": "",
        },
    ):
        snap = cockpit.collect_multi_repo_cockpit(workspace_roots=[repo], include_prs=False)

    assert snap["totals"]["max_tick_latency_ms"] is None
    assert snap["repos"][0]["tick_count"] == 0
