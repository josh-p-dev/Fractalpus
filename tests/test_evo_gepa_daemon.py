"""Behavioral tests for the GEPA + DGM production evolution daemon (#2096)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.arena.frontier_tasks import (
    FrontierAxisResult,
    FrontierSuiteReceipt,
    SCHEMA_VERSION as FRONTIER_SCHEMA_VERSION,
)
from fractalpus.commands import discover_commands
from fractalpus.commands.evo_daemon_cmd import COMMAND_SPEC, cmd_evo_daemon, register_parser
from fractalpus.evolution.gepa_dgm_daemon import (
    DEFAULT_E_VALUE_THRESHOLD,
    EvolutionDaemonConfig,
    EvolutionLedgerReceipt,
    ingest_production_traces,
    run_evolution_daemon,
    trigger_auto_revert,
    verify_immutable_rails_gate,
)
from fractalpus.rsi._io import read_jsonl_safe, utc_now_iso


def _make_receipt(score: float, *, latency: float = 80.0, cost: float = 0.0) -> FrontierSuiteReceipt:
    axes = [
        FrontierAxisResult(
            axis_id=aid,
            axis_name=name,
            passed=score >= 0.5,
            score=score,
            latency_ms=latency,
            cost_usd=cost,
            critical_ok=score >= 0.3,
            metrics={"test": True},
        )
        for aid, name in (
            (1, "polyglot_swe"),
            (2, "ghost_hands_smartscripts"),
            (3, "anti_fossilization_cellular"),
        )
    ]
    return FrontierSuiteReceipt(
        schema_version=FRONTIER_SCHEMA_VERSION,
        target_root=".",
        evaluated_utc=utc_now_iso(),
        axes=axes,
        composite_pareto_score=score * 10.0,
        all_critical_ok=all(a.critical_ok for a in axes),
        total_latency_ms=sum(a.latency_ms for a in axes),
        total_cost_usd=sum(a.cost_usd for a in axes),
    )


def test_ingest_production_traces_handles_missing_and_present_sources(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()

    missing = ingest_production_traces(ops_dir)
    assert missing.degraded is True
    assert "cognitive_traces" in missing.missing_sources
    assert "role_outcomes.jsonl" in missing.missing_sources
    assert missing.cognitive_trace_records == 0
    assert missing.role_outcome_records == 0

    cog_dir = ops_dir / "cognitive_traces"
    cog_dir.mkdir()
    (cog_dir / "trace_001.jsonl").write_text(
        json.dumps({"trace_id": "t1", "status": "ok"}) + "\n",
        encoding="utf-8",
    )
    (ops_dir / "role_outcomes.jsonl").write_text(
        json.dumps({"role": "builder", "outcome": "pass"}) + "\n"
        + json.dumps({"role": "verifier", "outcome": "pass"}) + "\n",
        encoding="utf-8",
    )

    present = ingest_production_traces(ops_dir)
    assert present.degraded is False
    assert present.missing_sources == ()
    assert present.cognitive_trace_files == 1
    assert present.cognitive_trace_records == 1
    assert present.role_outcome_records == 2


def test_daemon_dry_run_appends_ledger_and_fallback_when_unkeyed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JEV_API_KEY", "")
    ops_dir = tmp_path / ".ops"
    state_dir = ops_dir / "evolution_daemon"
    ledger_path = ops_dir / "evolution_daemon_ledger.jsonl"

    report = run_evolution_daemon(
        EvolutionDaemonConfig(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            state_dir=state_dir,
            ledger_path=ledger_path,
            generations=2,
            dry_run=True,
            live_jev=True,
        )
    )
    assert report.generations_completed == 2
    assert report.immutable_rails.ok is True
    assert report.immutable_rails.passed == report.immutable_rails.total
    assert report.immutable_rails.total > 0
    assert len(report.receipts) == 2
    for rec in report.receipts:
        assert rec.jev_evidence_class == "deterministic_fallback"
        assert rec.receipt_sha256

    rows = read_jsonl_safe(ledger_path)
    assert len(rows) == 2


def test_daemon_promotes_and_opens_pr_when_e_value_and_rails_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JEV_API_KEY", "")
    ops_dir = tmp_path / ".ops"
    state_dir = ops_dir / "evolution_daemon"
    ledger_path = ops_dir / "evolution_daemon_ledger.jsonl"

    baseline = _make_receipt(0.60, latency=120.0)
    opened_calls: list[tuple[str, Path]] = []

    def _strong_evaluator(proposal: Any, *, generation: int) -> FrontierSuiteReceipt:
        return _make_receipt(0.95, latency=60.0)

    def _fake_pr_opener(receipt: EvolutionLedgerReceipt, packet_path: Path) -> str:
        opened_calls.append((receipt.candidate_id, packet_path))
        return "https://github.com/josh-p-dev/Fractalpus/pull/99999"

    report = run_evolution_daemon(
        EvolutionDaemonConfig(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            state_dir=state_dir,
            ledger_path=ledger_path,
            generations=1,
            e_value_threshold=1.0,
            dry_run=False,
            open_pr=True,
            no_jev=True,
            baseline_receipt=baseline,
            evaluator=_strong_evaluator,
            pr_opener=_fake_pr_opener,
            candidate_after_texts=("Concise pareto guidance for latency and anti-fossilization.\n",),
        )
    )
    assert report.promoted_count == 1
    assert len(opened_calls) == 1
    rec = report.receipts[0]
    assert rec.verdict == "PROMOTE"
    assert rec.pr_action == "opened"
    assert rec.pr_url == "https://github.com/josh-p-dev/Fractalpus/pull/99999"
    assert rec.staged_packet_path is not None
    assert Path(rec.staged_packet_path).is_file()


def test_daemon_fails_closed_when_immutable_rails_fail_or_target_forbidden(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JEV_API_KEY", "")
    ops_dir = tmp_path / ".ops"

    def _failing_rails() -> dict[str, Any]:
        return {"ok": False, "passed": 31, "total": 32, "probes": [{"probe": "nc_rail_01", "ok": False}]}

    report = run_evolution_daemon(
        EvolutionDaemonConfig(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            generations=1,
            dry_run=True,
            rails_checker=_failing_rails,
            candidate_after_texts=("Concise pareto guidance.\n",),
        )
    )
    assert report.immutable_rails.ok is False
    assert report.promoted_count == 0
    assert report.rejected_count == 1
    assert report.receipts[0].verdict == "REJECT"


def test_trigger_auto_revert_records_ledger_negative_ledger_and_calls_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JEV_API_KEY", "")
    ops_dir = tmp_path / ".ops"
    state_dir = ops_dir / "evolution_daemon"
    ledger_path = ops_dir / "evolution_daemon_ledger.jsonl"
    neg_path = state_dir / "negative_ledger.jsonl"

    report = run_evolution_daemon(
        EvolutionDaemonConfig(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            state_dir=state_dir,
            ledger_path=ledger_path,
            generations=1,
            dry_run=True,
        )
    )
    original = report.receipts[0]
    hook_calls: list[str] = []

    reverted = trigger_auto_revert(
        original,
        ledger_path=ledger_path,
        negative_ledger_path=neg_path,
        reason="post_deploy_latency_regression",
        auto_revert_hook=lambda r: hook_calls.append(r.verdict),
    )
    assert reverted.verdict == "AUTO_REVERT"
    assert hook_calls == ["AUTO_REVERT"]
    ledger_rows = read_jsonl_safe(ledger_path)
    assert any(r.get("verdict") == "AUTO_REVERT" for r in ledger_rows)
    neg_rows = read_jsonl_safe(neg_path)
    assert any(r.get("patch_sha256") == original.patch_sha256 for r in neg_rows)


def test_cli_evo_daemon_command_discovery_and_json_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JEV_API_KEY", "")
    registry = discover_commands()
    assert "evo-daemon" in registry
    assert COMMAND_SPEC.name == "evo-daemon"

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_parser(sub)
    args = parser.parse_args(
        [
            "evo-daemon",
            "--repo",
            str(tmp_path),
            "--generations",
            "1",
            "--dry-run",
            "--json",
        ]
    )
    rc = cmd_evo_daemon(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["generations_completed"] == 1
    assert payload["dry_run"] is True
    assert payload["e_value_threshold"] == DEFAULT_E_VALUE_THRESHOLD
    assert verify_immutable_rails_gate().ok is True
