"""Behavioral-delta tests for fractalpus.reopen_radar.trigger_evaluator."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.reopen_radar import (
    DEFAULT_STORE_REL,
    ReopenRadarRegistry,
    TriggerCondition,
)
from fractalpus.reopen_radar.trigger_evaluator import (
    ReopenUnlockReceipt,
    TriggerEvaluator,
    evaluate_wave_telemetry,
    normalize_wave_telemetry,
)


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".ops" / "rsi").mkdir(parents=True)
    return repo


def test_latency_drop_145ms_to_8ms_reopens_and_emits_unlock_receipt(
    tmp_path: Path,
) -> None:
    """Lowering hook_latency_ms from 145ms to 8ms reopens <= 10ms hypothesis with receipt."""
    repo = _init_repo(tmp_path)
    reg = ReopenRadarRegistry(repo_root=repo)
    reg.register(
        hypothesis_id="hyp-blood-hook-fast",
        title="Enable synchronous AST audit hook on every edit",
        conditions=(
            TriggerCondition("hook_latency_ms", "<=", 10, unit="ms"),
        ),
        proposed_wave_action="Launch trial wave for sync AST edit hook",
    )

    # First wave telemetry at 145ms: stays dormant, zero unlock receipts.
    before = evaluate_wave_telemetry(
        repo,
        wave_telemetry={"blood_hook": {"latency_ms": 145}},
        wave_id="wave-100",
        now_utc="2026-12-28T04:00:00Z",
    )
    assert before.reopened_count == 0
    assert before.unlock_receipts == ()
    assert before.dormant_checked == 1
    assert ReopenRadarRegistry(repo_root=repo).get("hyp-blood-hook-fast").status == "dormant"

    # Second wave telemetry at 8ms: transitions dormant -> reopened_for_trial.
    after = evaluate_wave_telemetry(
        repo,
        wave_telemetry={"blood_hook": {"latency_ms": 8}},
        wave_id="wave-101",
        now_utc="2026-12-28T04:10:00Z",
    )
    assert after.reopened_count == 1
    assert after.reopened_ids == ("hyp-blood-hook-fast",)
    assert len(after.unlock_receipts) == 1

    receipt = after.unlock_receipts[0]
    assert isinstance(receipt, ReopenUnlockReceipt)
    assert receipt.hypothesis_id == "hyp-blood-hook-fast"
    assert receipt.previous_status == "dormant"
    assert receipt.new_status == "reopened_for_trial"
    assert receipt.evaluated_at_utc == "2026-12-28T04:10:00Z"
    assert receipt.wave_id == "wave-101"
    assert receipt.measurements == {"hook_latency_ms": 8}
    assert any("8ms <= 10ms" in c for c in receipt.evidence_citations)
    assert "8ms" in receipt.summary and "10ms" in receipt.summary

    # Verify round-trip serialization and persisted status on disk.
    assert ReopenUnlockReceipt.from_dict(receipt.to_dict()) == receipt
    reloaded = ReopenRadarRegistry(repo_root=repo)
    hyp = reloaded.get("hyp-blood-hook-fast")
    assert hyp is not None
    assert hyp.status == "reopened_for_trial"
    assert hyp.last_receipt_id == receipt.receipt_id

    # Idempotency: re-running evaluation does not re-emit receipt for already reopened item.
    repeat = evaluate_wave_telemetry(
        repo,
        wave_telemetry={"blood_hook": {"latency_ms": 5}},
        wave_id="wave-102",
        now_utc="2026-12-28T04:20:00Z",
    )
    assert repeat.dormant_checked == 0
    assert repeat.reopened_count == 0
    assert repeat.unlock_receipts == ()


def test_unsatisfied_hypotheses_stay_dormant_with_zero_receipts(
    tmp_path: Path,
) -> None:
    """Only satisfied hypotheses reopen; others stay dormant."""
    repo = _init_repo(tmp_path)
    reg = ReopenRadarRegistry(repo_root=repo)
    reg.register(
        hypothesis_id="hyp-cost-too-high",
        title="Always-on S2 critique per file",
        conditions=(
            TriggerCondition("inference_cost_per_1m", "<=", 0.05, unit="usd"),
        ),
    )
    reg.register(
        hypothesis_id="hyp-missing-metric",
        title="Wait for unmeasured signal",
        conditions=(
            TriggerCondition("nonexistent_metric", ">=", 1),
        ),
    )

    result = evaluate_wave_telemetry(
        repo,
        wave_telemetry={"openrouter_floor": {"cost_per_1m": 0.25}},
        now_utc="2026-12-28T04:30:00Z",
    )
    assert result.dormant_checked == 2
    assert result.reopened_count == 0
    assert result.unlock_receipts == ()

    reloaded = ReopenRadarRegistry(repo_root=repo)
    assert reloaded.get("hyp-cost-too-high").status == "dormant"
    assert reloaded.get("hyp-missing-metric").status == "dormant"


def test_cost_capability_flag_and_throughput_delta_triggers(
    tmp_path: Path,
) -> None:
    """OpenRouter :floor cost, capability-ledger flag, and throughput delta triggers."""
    repo = _init_repo(tmp_path)
    reg = ReopenRadarRegistry(repo_root=repo)

    # Exact boundary equality: <= 0.05 with actual 0.05 triggers.
    reg.register(
        hypothesis_id="hyp-floor-cost",
        title="Enable floor-priced S2 verifier",
        conditions=(
            TriggerCondition("inference_cost_per_1m", "<=", 0.05, unit="usd"),
        ),
    )
    reg.register(
        hypothesis_id="hyp-cap-flag",
        title="Switch to mmap cache backend",
        conditions=(
            TriggerCondition("native_crate_live", "==", True),
        ),
    )
    reg.register(
        hypothesis_id="hyp-throughput",
        title="Enable wider parallel wave batching",
        conditions=(
            TriggerCondition("throughput_delta_pct", ">=", 20.0, unit="%"),
        ),
    )

    # Write a real capability ledger entry too so file ingestion is exercised.
    ledger = repo / ".ops" / "capability_ledger.jsonl"
    ledger.write_text(
        json.dumps({"name": "native_crate", "available": True, "enabled": True, "native_crate_live": True})
        + "\n",
        encoding="utf-8",
    )

    result = evaluate_wave_telemetry(
        repo,
        wave_telemetry={
            "openrouter_floor": {"cost_per_1m": 0.05},
            "throughput": {"delta_pct": 24.5},
        },
        now_utc="2026-12-28T04:40:00Z",
    )
    assert result.reopened_count == 3
    assert set(result.reopened_ids) == {"hyp-floor-cost", "hyp-cap-flag", "hyp-throughput"}
    assert ".ops/capability_ledger.jsonl" in result.telemetry_sources
    assert "wave_telemetry" in result.telemetry_sources

    by_id = {r.hypothesis_id: r for r in result.unlock_receipts}
    assert by_id["hyp-floor-cost"].measurements["inference_cost_per_1m"] == 0.05
    assert by_id["hyp-cap-flag"].measurements["native_crate_live"] is True
    assert by_id["hyp-throughput"].measurements["throughput_delta_pct"] == 24.5


def test_malformed_jsonl_row_quarantined_and_dry_run_non_mutating(
    tmp_path: Path,
) -> None:
    """Malformed JSONL rows are quarantined without crashing; dry_run does not persist."""
    repo = _init_repo(tmp_path)
    store = repo / DEFAULT_STORE_REL
    valid_row = {
        "event": "hypothesis",
        "record": {
            "hypothesis_id": "hyp-valid",
            "title": "Valid dormant hypothesis",
            "status": "dormant",
            "conditions": [
                {"metric_key": "hook_latency_ms", "operator": "<=", "threshold": 10, "unit": "ms"}
            ],
            "match_mode": "all",
        },
    }
    store.write_text(
        "{not valid json\n" + json.dumps(valid_row) + "\n\"bare_string\"\n",
        encoding="utf-8",
    )

    evaluator = TriggerEvaluator(repo)
    dry = evaluator.evaluate(
        wave_telemetry={"hook_latency_ms": 6},
        dry_run=True,
        now_utc="2026-12-28T04:50:00Z",
    )
    assert dry.quarantined_lines == 2
    assert dry.reopened_count == 1
    assert len(dry.unlock_receipts) == 1
    assert ReopenRadarRegistry(repo_root=repo).get("hyp-valid").status == "dormant"

    # Real run persists the transition.
    live = evaluator.evaluate(
        wave_telemetry={"hook_latency_ms": 6},
        dry_run=False,
        now_utc="2026-12-28T04:51:00Z",
    )
    assert live.quarantined_lines == 2
    assert live.reopened_count == 1
    assert ReopenRadarRegistry(repo_root=repo).get("hyp-valid").status == "reopened_for_trial"


def test_realistic_multi_row_jsonl_and_telemetry_file_smoke(
    tmp_path: Path,
) -> None:
    """Realistic multi-row JSONL fixture evaluated from a telemetry JSON file."""
    repo = _init_repo(tmp_path)
    reg = ReopenRadarRegistry(repo_root=repo)
    reg.register(
        hypothesis_id="blood-podcast-intel-hot-routing",
        title="Enable Blood hot routing for podcast crates",
        conditions=(TriggerCondition("blood_podcast_cli_us", "<", 5000, unit="us"),),
    )
    reg.register(
        hypothesis_id="downstream-auto-upgrade-default-on",
        title="Default-ON downstream auto-upgrade after 10 clean releases",
        conditions=(TriggerCondition("clean_micro_releases", ">=", 10),),
    )
    reg.register(
        hypothesis_id="todo-speculative-prefetch",
        title="Enable speculative prefetch",
        conditions=(
            TriggerCondition("p95_latency_ms", "<=", 25, unit="ms"),
            TriggerCondition("blocker_412_resolved", "==", True),
        ),
        match_mode="any",
    )

    telemetry_file = repo / ".ops" / "wave_telemetry.json"
    telemetry_file.write_text(
        json.dumps(
            {
                "blood_podcast_cli_us": 4200,
                "clean_micro_releases": 9,
                "subsystems": {"prefetch": {"p95_latency_ms": 30}},
                "capabilities": {"blocker_412_resolved": True},
            }
        ),
        encoding="utf-8",
    )

    result = evaluate_wave_telemetry(
        repo,
        telemetry_path=telemetry_file,
        wave_id="wave-smoke",
        now_utc="2026-12-28T05:00:00Z",
    )
    assert result.dormant_checked == 3
    assert result.reopened_count == 2
    assert set(result.reopened_ids) == {
        "blood-podcast-intel-hot-routing",
        "todo-speculative-prefetch",
    }
    assert ReopenRadarRegistry(repo_root=repo).get("downstream-auto-upgrade-default-on").status == "dormant"
    assert ".ops/wave_telemetry.json" in result.telemetry_sources


def test_normalize_wave_telemetry_flattens_nested_shapes() -> None:
    """Unit check for normalize_wave_telemetry helper."""
    flat = normalize_wave_telemetry(
        {
            "_internal": "ignored",
            "openrouter_floor": {"cost_per_1m": 0.04},
            "blood_hook": {"latency_ms": 7.5},
            "capabilities": {"fast_mode": True},
            "throughput": {"delta": 12, "delta_pct": 15.0},
            "subsystems": {"parser": {"latency_ms": 3.2}},
        }
    )
    assert "_internal" not in flat
    assert flat["inference_cost_per_1m"] == 0.04
    assert flat["hook_latency_ms"] == 7.5
    assert flat["fast_mode"] is True
    assert flat["capability_fast_mode_live"] is True
    assert flat["throughput_delta"] == 12
    assert flat["throughput_delta_pct"] == 15.0
    assert flat["parser_latency_ms"] == 3.2
