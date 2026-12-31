"""Real, non-theater pytest suite for causal_chain_collector and crucible wiring."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.crucibles.rsi_60m_compounding_proof import (
    _build_live_activation_evidence,
    evaluate_existing_proof,
    run_live_proof_crucible,
)
from fractalpus.rsi.causal_chain_collector import (
    CAUSAL_CHAINS_REL_PATH,
    PROOF_CONSUMED_SCARS_REL_PATH,
    RSI_EVENTS_REL_PATH,
    SCAR_COMPILATION_RECEIPTS_REL_PATH,
    SCARS_TRIAGED_REL_PATH,
    collect_real_scar_causal_chains,
    load_previously_consumed_evidence_ids,
    mark_evidence_ids_consumed,
    record_real_causal_chain_receipt,
)
from fractalpus.rsi.proof_receipt import evaluate_proof_bundle


def _valid_rungs(idx: int) -> dict[str, Any]:
    return {
        "evidence_id": f"ev-real-{idx}",
        "normalized_root_cause": f"root_cause_distinct_{idx}",
        "pre_fix_baseline": {
            "passed": False,
            "command": f"pytest tests/test_scar_{idx}.py",
            "receipt_id": f"rcpt-pre-{idx}",
        },
        "disjoint_fix_pr": {
            "pr_number": 200 + idx,
            "pr_url": f"https://github.com/example/repo/pull/{200 + idx}",
            "commit_sha": f"{idx:040x}",
            "files": [f"pkg/mod_{idx}.py"],
            "permanent_gate_added": True,
            "permanent_gate_files": [f"tests/test_gate_{idx}.py"],
            "gate_test": f"tests/test_gate_{idx}.py::test_gate_{idx}",
        },
        "ci_green": True,
        "post_fix_replay": {
            "passed": True,
            "command": f"pytest tests/test_scar_{idx}.py",
            "receipt_id": f"rcpt-post-{idx}",
        },
        "independent_regression_check": {
            "passed": True,
            "command": "pytest tests/test_regression.py",
        },
    }


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. 5-rung atomic receipt recording + fail-closed ValueError validations
# ---------------------------------------------------------------------------


def test_record_real_causal_chain_receipt_writes_atomically(tmp_path: Path) -> None:
    rungs = _valid_rungs(1)
    recorded = record_real_causal_chain_receipt(
        tmp_path,
        **rungs,
        recorded_utc="2026-12-30T10:00:00Z",
        extra={"subsystem": "router"},
    )
    assert recorded["evidence_id"] == "ev-real-1"
    assert recorded["normalized_root_cause"] == "root_cause_distinct_1"
    assert recorded["ci_green"] is True
    assert recorded["extra"] == {"subsystem": "router"}

    out_path = tmp_path / CAUSAL_CHAINS_REL_PATH
    assert out_path.is_file()
    lines = [ln for ln in out_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 1
    persisted = json.loads(lines[0])
    assert persisted["evidence_id"] == "ev-real-1"


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"evidence_id": "   "},
        {"normalized_root_cause": ""},
        {"synthetic": True},
        {"injected": True},
        {"resurrected_from_expired": True},
        {"source": "expired_resurrection"},
        {"rejected_only": True},
        {"graveyard_only": True},
        {"status": "rejected"},
        {"status": "graveyard"},
        {"status": "drift_rejected"},
        {"superseded_by": "ev-newer-99"},
        {"valid_to": "2020-01-01T00:00:00Z"},
        {"pre_fix_baseline": {"passed": True, "command": "pytest"}},
        {"pre_fix_baseline": {"passed": False}},
        {"disjoint_fix_pr": {"pr_number": 0, "commit_sha": "abc", "files": ["a.py"], "permanent_gate_added": True}},
        {"disjoint_fix_pr": {"pr_number": 5, "commit_sha": "abc", "files": [], "permanent_gate_added": True}},
        {"disjoint_fix_pr": {"pr_number": 5, "commit_sha": "abc", "files": ["a.py"]}},
        {"ci_green": False},
        {"post_fix_replay": {"passed": False, "command": "pytest"}},
        {"post_fix_replay": {"passed": True}},
        {"independent_regression_check": {"passed": False}},
    ],
)
def test_record_real_causal_chain_receipt_rejects_invalid_or_dishonest(
    tmp_path: Path,
    bad_kwargs: dict[str, Any],
) -> None:
    kwargs = _valid_rungs(1)
    kwargs.update(bad_kwargs)
    with pytest.raises(ValueError):
        record_real_causal_chain_receipt(tmp_path, **kwargs)
    assert not (tmp_path / CAUSAL_CHAINS_REL_PATH).exists()


# ---------------------------------------------------------------------------
# 2. Collection & cross-file correlation from real .ops/rsi/ files
# ---------------------------------------------------------------------------


def test_collect_correlates_metadata_without_fabricating_rungs(tmp_path: Path) -> None:
    record_real_causal_chain_receipt(tmp_path, **_valid_rungs(1))

    # Incomplete record in causal_chains.jsonl that MUST NOT be fabricated from other files
    _append_jsonl(
        tmp_path / CAUSAL_CHAINS_REL_PATH,
        {
            "evidence_id": "ev-incomplete-2",
            "normalized_root_cause": "root_cause_incomplete",
            "pre_fix_baseline": {"passed": False, "command": "pytest"},
        },
    )

    _write_json(
        tmp_path / SCARS_TRIAGED_REL_PATH,
        {
            "scars": [
                {"scar_id": "ev-real-1", "triage_tier": "p1", "subsystem": "memory"},
                {"scar_id": "ev-incomplete-2", "ci_green": True, "triage_tier": "p2"},
            ]
        },
    )
    _append_jsonl(
        tmp_path / RSI_EVENTS_REL_PATH,
        {"id": "ev-real-1", "event_type": "scar_verified", "severity": "high"},
    )
    _append_jsonl(
        tmp_path / SCAR_COMPILATION_RECEIPTS_REL_PATH,
        {"evidence_id": "ev-real-1", "compiler_receipt_id": "comp-001"},
    )

    result = collect_real_scar_causal_chains(tmp_path)
    scars = result["scars"]
    assert len(scars) == 1
    scar = scars[0]
    assert scar["evidence_id"] == "ev-real-1"
    assert scar["triage_tier"] == "p1"
    assert scar["subsystem"] == "memory"
    assert scar["event_type"] == "scar_verified"
    assert scar["compiler_receipt_id"] == "comp-001"

    excluded_ids = {item["evidence_id"]: item["reason"] for item in result["excluded"]}
    assert "ev-incomplete-2" in excluded_ids
    assert excluded_ids["ev-incomplete-2"].startswith("incomplete_causal_chain:")

    sources = result["sources_inspected"]
    assert sources["causal_chains"]["exists"] is True
    assert sources["scars_triaged"]["exists"] is True
    assert sources["events"]["exists"] is True
    assert sources["scar_compilation_receipts"]["exists"] is True


# ---------------------------------------------------------------------------
# 3. Persistent consumed-scar deduplication across runs
# ---------------------------------------------------------------------------


def test_consumed_scar_persistence_and_deduplication(tmp_path: Path) -> None:
    assert load_previously_consumed_evidence_ids(tmp_path) == []

    merged1 = mark_evidence_ids_consumed(
        tmp_path,
        ["ev-real-2", "ev-real-1", "ev-real-2", "  "],
        run_id="run-1",
    )
    assert merged1 == ["ev-real-1", "ev-real-2"]
    assert load_previously_consumed_evidence_ids(tmp_path) == ["ev-real-1", "ev-real-2"]

    merged2 = mark_evidence_ids_consumed(
        tmp_path,
        ["ev-real-3", "ev-real-1"],
        run_id="run-2",
    )
    assert merged2 == ["ev-real-1", "ev-real-2", "ev-real-3"]

    consumed_path = tmp_path / PROOF_CONSUMED_SCARS_REL_PATH
    payload = json.loads(consumed_path.read_text(encoding="utf-8"))
    assert payload["evidence_ids"] == ["ev-real-1", "ev-real-2", "ev-real-3"]
    assert len(payload["history"]) == 2
    assert payload["history"][0]["run_id"] == "run-1"
    assert payload["history"][1]["run_id"] == "run-2"
    assert payload["history"][1]["added_evidence_ids"] == ["ev-real-3"]


# ---------------------------------------------------------------------------
# 4. Fail-closed rejection of dishonest, duplicate, and empty artifacts
# ---------------------------------------------------------------------------


def test_collect_fail_closed_rejects_dishonest_and_duplicate_scars(tmp_path: Path) -> None:
    chains_path = tmp_path / CAUSAL_CHAINS_REL_PATH

    # Valid scar 1
    record_real_causal_chain_receipt(tmp_path, **_valid_rungs(1))

    # Duplicate root cause (case-insensitive)
    dup = _valid_rungs(2)
    dup["normalized_root_cause"] = "ROOT_CAUSE_DISTINCT_1"
    _append_jsonl(chains_path, dup)

    # Dishonest variants injected directly into causal_chains.jsonl
    for idx, patch in [
        (3, {"synthetic": True}),
        (4, {"injected": True}),
        (5, {"resurrected_from_expired": True}),
        (6, {"graveyard_only": True}),
        (7, {"status": "rejected"}),
        (8, {"valid_to": "2020-01-01T00:00:00Z"}),
        (9, {"superseded_by": "ev-real-99"}),
    ]:
        bad = _valid_rungs(idx)
        bad.update(patch)
        _append_jsonl(chains_path, bad)

    result = collect_real_scar_causal_chains(tmp_path)
    assert [s["evidence_id"] for s in result["scars"]] == ["ev-real-1"]
    excluded_by_id = {e["evidence_id"]: e["reason"] for e in result["excluded"]}
    assert excluded_by_id["ev-real-2"] == "duplicate_normalized_root_cause"
    assert "synthetic" in excluded_by_id["ev-real-3"]
    assert "injected" in excluded_by_id["ev-real-4"]
    assert "resurrected_from_expired" in excluded_by_id["ev-real-5"]
    assert "rejected_or_graveyard_only" in excluded_by_id["ev-real-6"]
    assert "rejected_or_graveyard_only" in excluded_by_id["ev-real-7"]
    assert "expired_valid_to" in excluded_by_id["ev-real-8"]
    assert "superseded" in excluded_by_id["ev-real-9"]


def test_collect_emits_zero_synthetic_scars_when_empty(tmp_path: Path) -> None:
    result = collect_real_scar_causal_chains(tmp_path)
    assert result["scars"] == []
    assert result["previously_consumed_evidence_ids"] == []
    assert result["excluded"] == []


# ---------------------------------------------------------------------------
# 5. End-to-end wiring into run_live_proof_crucible() and evaluate_existing_proof()
# ---------------------------------------------------------------------------


def test_end_to_end_crucible_and_evaluate_existing_proof(tmp_path: Path) -> None:
    for idx in (1, 2, 3):
        record_real_causal_chain_receipt(tmp_path, **_valid_rungs(idx))

    mono_values = iter([100.0, 110.0, 120.0, 130.0])

    def _fake_clock() -> float:
        return next(mono_values, 130.0)

    def _noop_sleep(_seconds: float) -> None:
        return None

    receipt_1 = run_live_proof_crucible(
        tmp_path,
        window_minutes=0.0,
        heartbeat_interval_s=0.01,
        write_receipts=True,
        monotonic_fn=_fake_clock,
        sleep_fn=_noop_sleep,
        run_tier1_fn=lambda _r: {"ok": True, "elapsed_ms": 100.0},
        run_tier2_fn=lambda _r: {"ok": True, "popup_count": 0},
    )

    c2 = receipt_1["conditions"]["condition_2_distinct_real_scars"]
    c3 = receipt_1["conditions"]["condition_3_causal_receipts"]
    assert c2["status"] == "PASS"
    assert c2["passed"] is True
    assert c2["qualifying_count"] == 3
    assert c3["status"] == "PASS"
    assert c3["passed"] is True

    # Scars must now be persisted in proof_consumed_scars.json
    consumed = load_previously_consumed_evidence_ids(tmp_path)
    assert consumed == ["ev-real-1", "ev-real-2", "ev-real-3"]

    # Re-evaluating with the same consumed scars must fail closed on Condition 2
    recheck = evaluate_existing_proof(
        tmp_path,
        window_minutes=0.0,
        run_canaries=False,
        write_receipts=False,
    )
    recheck_c2 = recheck["conditions"]["condition_2_distinct_real_scars"]
    assert recheck_c2["passed"] is False
    assert recheck_c2["qualifying_count"] == 0

    # Direct proof_receipt evaluation of re-collected bundle also returns 0 qualifying scars
    collected_after = collect_real_scar_causal_chains(tmp_path)
    assert collected_after["scars"] == []
    assert collected_after["previously_consumed_evidence_ids"] == [
        "ev-real-1",
        "ev-real-2",
        "ev-real-3",
    ]
    direct_eval = evaluate_proof_bundle(
        {
            "run_id": "rsi-e2e-run-2",
            "elapsed_seconds": 3600.0,
            "interruptions": [],
            "heartbeats": [
                {"run_id": "rsi-e2e-run-2", "monotonic_s": 0.0},
                {"run_id": "rsi-e2e-run-2", "monotonic_s": 3600.0},
            ],
            "scars": collected_after["scars"],
            "previously_consumed_evidence_ids": collected_after[
                "previously_consumed_evidence_ids"
            ],
        }
    )
    assert direct_eval["conditions"]["condition_2_distinct_real_scars"]["passed"] is False


# ---------------------------------------------------------------------------
# 6. Clean prior_generation_digest population in _build_live_activation_evidence
# ---------------------------------------------------------------------------


def test_build_live_activation_evidence_prior_generation_digest() -> None:
    # From upgrade_epoch.prior_upgrade_epoch_sha256
    act_epoch = _build_live_activation_evidence(
        mcp_live={"upgrade_epoch_sha256": "sha256:new", "serving_pid": 10},
        upgrade_epoch={
            "upgrade_epoch": 2,
            "upgrade_epoch_sha256": "sha256:new",
            "prior_upgrade_epoch_sha256": "sha256:prev-epoch",
        },
    )
    assert act_epoch["generation_digest"] == "sha256:new"
    assert act_epoch["prior_generation_digest"] == "sha256:prev-epoch"

    # From prior_upgrade_epoch (before_mcp_live snapshot)
    act_prior = _build_live_activation_evidence(
        mcp_live={"upgrade_epoch_sha256": "sha256:new", "serving_pid": 10},
        upgrade_epoch={"upgrade_epoch": 2, "upgrade_epoch_sha256": "sha256:new"},
        prior_upgrade_epoch={"upgrade_epoch_sha256": "sha256:before-live"},
    )
    assert act_prior["prior_generation_digest"] == "sha256:before-live"

    # From observed_upgrade_epoch_sha256 when distinct from current generation_digest
    act_observed = _build_live_activation_evidence(
        mcp_live={
            "upgrade_epoch_sha256": "sha256:new",
            "observed_upgrade_epoch_sha256": "sha256:old-observed",
        },
        upgrade_epoch={"upgrade_epoch": 2, "upgrade_epoch_sha256": "sha256:new"},
    )
    assert act_observed["prior_generation_digest"] == "sha256:old-observed"

    # Same digest must NOT masquerade as prior_generation_digest
    act_same = _build_live_activation_evidence(
        mcp_live={
            "upgrade_epoch_sha256": "sha256:same",
            "observed_upgrade_epoch_sha256": "sha256:same",
        },
        upgrade_epoch={"upgrade_epoch": 2, "upgrade_epoch_sha256": "sha256:same"},
    )
    assert act_same["prior_generation_digest"] == ""
