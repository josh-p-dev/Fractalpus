"""Tests for S2 :floor cost-arbitrage CLI activation and runtime invariants."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.commands import discover_commands
from fractalpus.routing.s2_floor_arbitrage import (
    AdaptiveConcurrencyGovernor,
    HeadroomSnapshot,
    S2FloorArbitrageActivator,
    compute_sha256_cache_key,
    route_workload,
)


def test_command_spec_registered_and_wheel_safe() -> None:
    specs = discover_commands()
    assert "s2-floor-activate" in specs
    spec = specs["s2-floor-activate"]
    assert spec.group == "routing"
    assert callable(spec.register_parser)
    assert callable(spec.handler)


@pytest.mark.parametrize(
    "workload",
    ["smartscript_summarization", "log_compression", "hook_triage"],
)
def test_cli_route_eligible_workloads(
    workload: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = cli_main(["s2-floor-activate", "route", "--workload", workload, "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "route"
    assert payload["eligible"] is True
    assert payload["workload"] == workload
    assert payload["model_slug"]
    assert str(payload["model_slug"]).endswith(":floor")
    assert payload["daily_budget_usd"] is None
    assert payload["max_tokens"] is None


def test_cli_route_ineligible_workload(capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli_main(["s2-floor-activate", "route", "--workload", "unrelated_billing_task", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "route"
    assert payload["eligible"] is False
    assert payload["model_slug"] is None
    assert payload["daily_budget_usd"] is None
    assert payload["max_tokens"] is None


def test_cli_dispatch_cache_hit_miss_and_scorecard(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cache_dir = tmp_path / "cache"
    receipts_path = tmp_path / "receipts.jsonl"
    prompt = "Summarize hook execution metrics cleanly."

    # First dispatch: cache miss, unit_verified
    rc1 = cli_main(
        [
            "s2-floor-activate",
            "dispatch",
            "--workload",
            "hook_triage",
            "--prompt",
            prompt,
            "--cache-dir",
            str(cache_dir),
            "--receipts-path",
            str(receipts_path),
            "--json",
        ]
    )
    assert rc1 == 0
    miss = json.loads(capsys.readouterr().out)
    assert miss["command"] == "dispatch"
    assert miss["routed"] is True
    assert miss["cache_hit"] is False
    assert miss["verification_tier"] == "unit_verified"
    assert miss["decision"]["daily_budget_usd"] is None
    assert miss["decision"]["max_tokens"] is None

    expected_key = compute_sha256_cache_key(
        model_slug=miss["decision"]["model_slug"],
        workload="hook_triage",
        prompt=prompt,
    )
    assert miss["cache_key"] == expected_key
    assert (cache_dir / f"{expected_key}.json").is_file()

    # Second dispatch: cache hit, cached tier
    rc2 = cli_main(
        [
            "s2-floor-activate",
            "dispatch",
            "--workload",
            "hook_triage",
            "--prompt",
            prompt,
            "--cache-dir",
            str(cache_dir),
            "--receipts-path",
            str(receipts_path),
            "--json",
        ]
    )
    assert rc2 == 0
    hit = json.loads(capsys.readouterr().out)
    assert hit["routed"] is True
    assert hit["cache_hit"] is True
    assert hit["cache_key"] == expected_key
    assert hit["verification_tier"] == "cached"
    assert hit["output"] == miss["output"]
    assert hit["receipt"]["cost_usd"] == 0.0
    assert hit["receipt"]["cache_savings_usd"] > 0.0

    # Scorecard reflects compounding telemetry
    rc3 = cli_main(
        [
            "s2-floor-activate",
            "scorecard",
            "--cache-dir",
            str(cache_dir),
            "--receipts-path",
            str(receipts_path),
            "--json",
        ]
    )
    assert rc3 == 0
    card = json.loads(capsys.readouterr().out)
    assert card["command"] == "scorecard"
    assert card["total_events"] == 2
    assert card["cache_hits"] == 1
    assert card["cache_misses"] == 1
    assert card["s2_deepseek_floor"] > 0
    assert card["estimated_cost_savings_usd"] > 0
    assert card["daily_budget_usd"] is None
    assert card["max_tokens"] is None


def test_honesty_ladder_live_verified_tier(tmp_path: Path) -> None:
    activator = S2FloorArbitrageActivator(
        repo_root=tmp_path,
        cache_dir=tmp_path / "cache",
        receipts_path=tmp_path / "receipts.jsonl",
    )
    res = activator.dispatch(
        "log_compression",
        "compress build logs",
        executor=lambda model, text: f"ok:{model}:{len(text)}",
        live=True,
    )
    assert res["routed"] is True
    assert res["cache_hit"] is False
    assert res["verification_tier"] == "live_verified"
    assert res["receipt"]["verification_tier"] == "live_verified"


def test_adaptive_concurrency_governor_retry_after_and_headroom() -> None:
    now = [100.0]
    governor = AdaptiveConcurrencyGovernor(clock=lambda: now[0])
    headroom = HeadroomSnapshot(available_ram_mb=4096.0, cpu_idle_pct=100.0, ram_per_dispatch_mb=256.0)

    baseline = governor.recommended_concurrency(headroom)
    assert baseline == 16

    cooldown = governor.record_rate_limit(retry_after_seconds=5.0)
    assert cooldown == 5.0
    assert governor.cooldown_remaining_seconds() == 5.0
    assert governor.recommended_concurrency(headroom) == 1

    now[0] += 6.0
    assert governor.cooldown_remaining_seconds() == 0.0
    assert governor.recommended_concurrency(headroom) == 8

    governor.record_success()
    assert governor.recommended_concurrency(headroom) == 16


def test_route_workload_no_budget_or_token_caps() -> None:
    decision = route_workload("smartscript_summarization")
    assert decision.eligible is True
    assert decision.daily_budget_usd is None
    assert decision.max_tokens is None
