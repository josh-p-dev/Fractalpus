"""Live behavioral & MCP integration tests for fractalpus.reopen_radar."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.commands import discover_commands
from fractalpus.mcp_server.octopus_unified_tools import (
    _handle_reopen_radar,
    register_octopus_unified_tools,
)
from fractalpus.mcp_server.tools import call_tool
import fractalpus.reopen_radar as reopen_radar
from fractalpus.reopen_radar import (
    DEFAULT_STORE_REL,
    ReopenRadarRegistry,
    TriggerCondition,
    collect_telemetry_snapshot,
)


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".ops" / "rsi").mkdir(parents=True)
    return repo


def test_mcp_reopen_radar_eliminates_module_unavailable_and_runs_actions(
    tmp_path: Path,
) -> None:
    """Real MCP handler in octopus_unified_tools invokes fractalpus.reopen_radar cleanly."""
    repo = _init_repo(tmp_path)
    register_octopus_unified_tools()

    # Empty store status via real MCP call_tool.
    st_empty = call_tool("reopen_radar", {"action": "status"}, repo_root=repo)
    assert st_empty["ok"] is True
    assert st_empty["available"] is True
    assert st_empty.get("reason") != "reopen_radar_module_unavailable"
    assert st_empty["organ"] == "reopen_radar"
    assert st_empty["status"] == "empty_store"

    # Direct handler invocation for register, list, evaluate, challenges, reopen.
    reg_res = _handle_reopen_radar(
        {
            "action": "status",
            "params": {
                "action": "register",
                "hypothesis_id": "hyp-mcp-live",
                "title": "Enable live parallel AST pass",
                "conditions": [
                    {"metric_key": "hook_latency_ms", "operator": "<=", "threshold": 10.0, "unit": "ms"}
                ],
                "proposed_wave_action": "Open trial wave for AST parallelizer",
            },
        },
        repo,
    )
    assert reg_res["ok"] is True
    assert reg_res["available"] is True
    assert reg_res["hypothesis"]["status"] == "dormant"

    # List via MCP handler.
    list_res = _handle_reopen_radar(
        {"action": "list", "params": {"action": "list"}},
        repo,
    )
    assert list_res["ok"] is True
    assert list_res["total_count"] == 1
    assert list_res["open_count"] == 1

    # Evaluate via MCP handler with metrics crossing threshold.
    eval_res = _handle_reopen_radar(
        {
            "action": "evaluate",
            "params": {"action": "evaluate", "metrics": {"hook_latency_ms": 4.2}},
        },
        repo,
    )
    assert eval_res["ok"] is True
    assert eval_res["reopened_count"] == 1
    assert "hyp-mcp-live" in eval_res["reopened_ids"]

    # Challenges via MCP handler.
    chal_res = _handle_reopen_radar(
        {"action": "challenges", "params": {"action": "challenges"}},
        repo,
    )
    assert chal_res["ok"] is True
    assert chal_res["challenge_count"] == 1
    assert chal_res["challenges"][0]["hypothesis_id"] == "hyp-mcp-live"


def test_autonomic_telemetry_shift_flips_dormant_to_reopened_for_trial(
    tmp_path: Path,
) -> None:
    """Lowering measured latency & cost in live .ops/ telemetry reopens dormant hypotheses."""
    repo = _init_repo(tmp_path)
    reg = ReopenRadarRegistry(repo_root=repo)
    assert reg.store_path == (repo / DEFAULT_STORE_REL).resolve()

    reg.register(
        hypothesis_id="hyp-10x-shift",
        title="Always-on semantic audit at wave boundaries",
        conditions=(
            TriggerCondition("hook_latency_ms", "<=", 10.0, unit="ms"),
            TriggerCondition("inference_cost_per_1m", "<=", 0.05, unit="usd"),
        ),
        match_mode="all",
        tags=("quality_gates",),
        affected_globs=("fractalpus/hooks/*.py",),
        reason_deferred="Too slow and costly before native hook and price-floor routing",
        proposed_wave_action="Launch E2 trial wave enabling always-on audit",
    )

    # Initial live telemetry: above thresholds -> remains dormant.
    (repo / ".ops" / "rsi" / "latest.json").write_text(
        json.dumps({"metrics": {"hook_latency_ms": 42.0}}),
        encoding="utf-8",
    )
    (repo / ".ops" / "jev_receipts.jsonl").write_text(
        json.dumps({"inference_cost_per_1m": 0.40, "jev_latency_ms": 35.0}) + "\n",
        encoding="utf-8",
    )

    first_eval = reg.evaluate(repo_root=repo)
    assert first_eval.dormant_checked == 1
    assert first_eval.reopened_count == 0
    assert reg.get("hyp-10x-shift").status == "dormant"

    # Simulate 10x improvement in live telemetry.
    (repo / ".ops" / "rsi" / "latest.json").write_text(
        json.dumps({"metrics": {"hook_latency_ms": 3.5}}),
        encoding="utf-8",
    )
    (repo / ".ops" / "jev_receipts.jsonl").write_text(
        json.dumps({"inference_cost_per_1m": 0.03, "jev_latency_ms": 9.0}) + "\n",
        encoding="utf-8",
    )

    # Dry-run should report trigger match without mutating persisted state.
    dry_eval = reg.evaluate(repo_root=repo, dry_run=True)
    assert dry_eval.reopened_count == 1
    assert reg.get("hyp-10x-shift").status == "dormant"

    # Live evaluation transitions dormant -> reopened_for_trial with receipt & alert.
    live_eval = reg.evaluate(repo_root=repo)
    assert live_eval.reopened_count == 1
    assert live_eval.reopened_ids == ("hyp-10x-shift",)
    assert len(live_eval.receipts) == 1
    assert len(live_eval.alerts) == 1
    assert ".ops/rsi/latest.json" in live_eval.telemetry_sources
    assert ".ops/jev_receipts.jsonl" in live_eval.telemetry_sources

    # Reload from disk to verify atomic persistence.
    reloaded = ReopenRadarRegistry(repo_root=repo)
    hyp = reloaded.get("hyp-10x-shift")
    assert hyp is not None
    assert hyp.status == "reopened_for_trial"
    assert hyp.reopened_at_utc is not None
    assert hyp.last_receipt_id == live_eval.receipts[0].receipt_id
    assert len(reloaded.list_receipts()) == 1
    assert len(reloaded.list_alerts()) == 1
    assert len(reloaded.list_challenges()) == 1


def test_bool_vs_int_strictness_and_match_modes_and_quarantine(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    reg = ReopenRadarRegistry(repo_root=repo)

    # Malformed line must be quarantined, not fatal.
    reg.store_path.parent.mkdir(parents=True, exist_ok=True)
    reg.store_path.write_text("{bad-json\n", encoding="utf-8")
    reg = ReopenRadarRegistry(repo_root=repo)
    assert reg.quarantined_lines == 1

    reg.register(
        hypothesis_id="hyp-bool-strict",
        title="Native crate live gate",
        conditions=(TriggerCondition("native_crate_live", "==", True),),
    )
    # Integer 1 must NOT satisfy boolean True.
    res_int = reg.evaluate(metrics={"native_crate_live": 1}, dry_run=True)
    assert res_int.reopened_count == 0
    res_bool = reg.evaluate(metrics={"native_crate_live": True}, dry_run=True)
    assert res_bool.reopened_count == 1

    # match_mode='any' triggers when at least one condition passes.
    reg.register(
        hypothesis_id="hyp-any",
        title="Any condition unlock",
        conditions=(
            TriggerCondition("context_window", ">=", 1_000_000),
            TriggerCondition("hook_latency_ms", "<=", 5.0),
        ),
        match_mode="any",
    )
    res_any = reg.evaluate(
        metrics={"context_window": 2_000_000, "hook_latency_ms": 99.0},
        repo_root=repo,
    )
    assert "hyp-any" in res_any.reopened_ids
    assert "hyp-bool-strict" not in res_any.reopened_ids


def test_store_path_escape_rejected(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    with pytest.raises(ValueError, match="escapes repository root"):
        ReopenRadarRegistry(store_path="../outside.jsonl", repo_root=repo)


def test_telemetry_collects_capability_ledger_and_config(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / ".ops" / "capability_ledger.jsonl").write_text(
        json.dumps({"available": True, "enabled": True, "invoked": True, "effective": True}) + "\n",
        encoding="utf-8",
    )
    (repo / "fractalpus.config.json").write_text(
        json.dumps({"models": {"context_window": 1_000_000, "peer_sniper_enabled": True}}),
        encoding="utf-8",
    )
    metrics, sources = collect_telemetry_snapshot(repo)
    assert metrics["capability_effective_count"] == 1
    assert metrics["context_window"] == 1_000_000
    assert metrics["peer_sniper_enabled"] is True
    assert ".ops/capability_ledger.jsonl" in sources
    assert "fractalpus.config.json" in sources


def test_cli_drop_in_cell_lifecycle(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _init_repo(tmp_path)
    commands = discover_commands()
    assert "reopen-radar" in commands
    dispatch = commands["reopen-radar"].dispatch
    assert callable(dispatch)

    assert (
        dispatch(
            [
                "register",
                "--repo-root",
                str(repo),
                "--id",
                "hyp-cli",
                "--title",
                "CLI hypothesis",
                "--condition",
                "hook_latency_ms:<=:10",
                "--json",
            ]
        )
        == 0
    )
    reg_out = json.loads(capsys.readouterr().out)
    assert reg_out["ok"] is True
    assert reg_out["hypothesis"]["hypothesis_id"] == "hyp-cli"

    assert (
        dispatch(
            [
                "evaluate",
                "--repo-root",
                str(repo),
                "--metrics-json",
                '{"hook_latency_ms": 6.5}',
                "--json",
            ]
        )
        == 0
    )
    eval_out = json.loads(capsys.readouterr().out)
    assert eval_out["reopened_count"] == 1

    assert dispatch(["challenges", "--repo-root", str(repo), "--json"]) == 0
    chal_out = json.loads(capsys.readouterr().out)
    assert chal_out["challenge_count"] == 1

    assert dispatch(["status", "--repo-root", str(repo), "--json"]) == 0
    st_out = json.loads(capsys.readouterr().out)
    assert st_out["reopened_count"] == 1

    # Also verify module-level helper exports exist and are callable.
    reopen_radar.reopen(repo, hypothesis_id="hyp-cli", reason="manual confirmation")
    proc = subprocess.run(
        [sys.executable, "-c", "import fractalpus.reopen_radar as m; print(hasattr(m, 'run_mcp_action'))"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "True"
