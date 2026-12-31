"""Behavioral tests for VV-2 (#7069): RSI Scorecard, Telemetry Miner & Mutator FOOM Cutover."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.rsi.compounding_scorecard import (
    _read_jsonl_tail,
    clear_jsonl_tail_cache,
    digest_scorecard_receipt,
    get_jsonl_tail_cache_stats,
)
from fractalpus.rsi.policy_mutator import (
    confirm_fix_from_audit,
    execute_persisted_rollback,
    policy_digest_receipt,
    validate_mutator_repo_path,
)
from fractalpus.rsi.reflective_mutator import (
    ReflectiveCandidate,
    dedup_reflective_scars,
    pareto_candidate_digest,
)
from fractalpus.rsi.telemetry_miner import TelemetryMiner


def test_telemetry_miner_incremental_cursor_skips_unchanged_leaves(tmp_path: Path) -> None:
    run_dir = tmp_path / "wave_001"
    leaf_a = run_dir / "slot_a"
    leaf_b = run_dir / "slot_b"
    leaf_a.mkdir(parents=True)
    leaf_b.mkdir(parents=True)

    done_payload = {
        "slot": "slot_a",
        "level": "L3",
        "role": "builder",
        "status": "completed",
        "steps": 5,
        "ci_passed": 1,
        "ci_failed": 0,
        "pr_merged": True,
    }
    (leaf_a / "DONE.json").write_text(json.dumps(done_payload), encoding="utf-8")
    (leaf_b / "DONE.json").write_text(
        json.dumps({**done_payload, "slot": "slot_b", "ci_failed": 1}),
        encoding="utf-8",
    )

    cursor_file = tmp_path / "miner_cursor.json"
    miner = TelemetryMiner(repo_root=tmp_path)

    first = miner.mine_run_dirs([run_dir], cursor_path=cursor_file, use_native_s0=False)
    assert len(first.records) == 2
    assert miner.last_mine_receipt["cursor_hits"] == 0
    assert miner.last_mine_receipt["cursor_misses"] == 2
    assert miner.last_mine_receipt["s0_fallback_reason"] == "native_skipped"
    assert cursor_file.is_file()

    second = miner.mine_run_dirs([run_dir], cursor_path=cursor_file, use_native_s0=False)
    assert second.bundle_id == first.bundle_id
    assert len(second.records) == 2
    assert miner.last_mine_receipt["cursor_hits"] == 2
    assert miner.last_mine_receipt["cursor_misses"] == 0
    assert miner.last_mine_receipt["elapsed_ms"] >= 0.0


def test_compounding_scorecard_jsonl_tail_cache_and_digest_receipt(tmp_path: Path) -> None:
    clear_jsonl_tail_cache()
    ledger = tmp_path / "capability_ledger.jsonl"
    ledger.write_text(
        '{"system":"s0_blood","count":1}\n{"system":"s1_jev","count":2}\n',
        encoding="utf-8",
    )

    rows_1 = _read_jsonl_tail(ledger, tail_bytes=4096)
    rows_2 = _read_jsonl_tail(ledger, tail_bytes=4096)
    assert len(rows_1) == 2
    assert rows_1 == rows_2

    stats = get_jsonl_tail_cache_stats()
    assert stats["misses"] == 1
    assert stats["hits"] == 1
    assert stats["entries"] == 1

    receipt = digest_scorecard_receipt({"total_events": 2}, use_native=False)
    assert len(receipt["sha256"]) == 64
    assert receipt["used_native"] is False
    assert receipt["fallback_reason"] == "native_skipped"


def test_policy_mutator_rollback_audit_and_repo_invariants(tmp_path: Path) -> None:
    # scar-7280952e58dc: never replay completed compensation or touch never-executed lanes
    called: list[str] = []
    steps = [
        {"step_id": "s1", "lane": "lane_a"},
        {"step_id": "s2", "lane": "lane_b"},
        {"step_id": "s3", "lane": "lane_unexecuted"},
    ]
    res = execute_persisted_rollback(
        steps,
        executed_lanes={"lane_a", "lane_b"},
        completed_compensations={"s1"},
        compensate_fn=lambda s: called.append(str(s["step_id"])),
    )
    assert res["ok"] is True
    assert res["replayed"] == ["s2"]
    assert res["skipped_completed"] == ["s1"]
    assert res["skipped_unexecuted"] == ["s3"]
    assert called == ["s2"]

    # scar-1b7282b02121: timed-out audits cannot falsely confirm fixes
    assert confirm_fix_from_audit({"ok": True, "fixed": True, "timed_out": True}) == {
        "confirmed": False,
        "reason": "audit_timed_out",
    }
    assert confirm_fix_from_audit({"ok": True, "fixed": True, "status": "timeout"}) == {
        "confirmed": False,
        "reason": "audit_timed_out",
    }
    assert confirm_fix_from_audit({"ok": True, "fixed": True}) == {
        "confirmed": True,
        "reason": "audit_confirmed_fix",
    }

    # scar-1fc5ef37e4d7: never bypass explicit repo validation
    assert validate_mutator_repo_path(None)["valid"] is False
    assert validate_mutator_repo_path(tmp_path / "nonexistent")["valid"] is False
    assert validate_mutator_repo_path(tmp_path, require_git=True)["valid"] is False
    (tmp_path / ".git").mkdir()
    assert validate_mutator_repo_path(tmp_path, require_git=True)["valid"] is True

    digest = policy_digest_receipt("def policy(x): return x", use_native=False)
    assert len(digest["sha256"]) == 64
    assert digest["fallback_reason"] == "native_skipped"


def test_reflective_mutator_digest_and_scar_dedup_fallback() -> None:
    cand = ReflectiveCandidate(
        candidate_id="cand-1",
        parent_ids=(),
        target_path="pcp/base.md",
        content="keep rails",
        metrics={"verified_pass_rate": 0.9, "coordinator_steps": 5.0},
        diff_text="",
        rationale="test",
        mast_codes=("FM-1.1",),
    )
    digest = pareto_candidate_digest(cand, use_native=False)
    assert len(digest["sha256"]) == 64
    assert digest["used_native"] is False
    assert digest["fallback_reason"] == "native_skipped"

    dedup = dedup_reflective_scars(
        [{"file": "a.py", "symbol": "f", "error_signature": "boom", "mast_category": "ci_failure"}],
        use_native=False,
    )
    assert isinstance(dedup, dict)
    assert dedup["fallback_reason"] == "native_skipped"
