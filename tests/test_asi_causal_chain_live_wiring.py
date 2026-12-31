"""Behavioral tests for live scar -> patch -> merge -> verify causal-chain wiring (#6076)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.rsi.causal_chain_collector import (
    CAUSAL_CHAINS_REL_PATH,
    collect_real_scar_causal_chains,
    record_real_causal_chain_receipt,
)
from fractalpus.rsi.cli import main as rsi_cli_main
from fractalpus.rsi.proof_receipt import evaluate_proof_bundle


def _make_valid_receipt(
    evidence_id: str,
    root_cause: str,
    pr_number: int = 6076,
    commit_sha: str = "abc123def456",
) -> dict[str, Any]:
    return {
        "evidence_id": evidence_id,
        "normalized_root_cause": root_cause,
        "pre_fix_baseline": {
            "passed": False,
            "command": f"pytest -q tests/test_case_{pr_number}.py",
        },
        "disjoint_fix_pr": {
            "pr_number": pr_number,
            "commit_sha": commit_sha,
            "files": [f"fractalpus/mod_{pr_number}.py"],
            "permanent_gate_files": [f"tests/test_case_{pr_number}.py"],
        },
        "ci_green": True,
        "post_fix_replay": {
            "passed": True,
            "command": f"pytest -q tests/test_case_{pr_number}.py",
        },
        "independent_regression_check": {
            "passed": True,
            "command": "pytest -q tests/test_asi_causal_chain_live_wiring.py",
        },
    }


def test_record_and_collect_three_distinct_real_chains_passes_c2_and_c3(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    for idx, (ev_id, cause) in enumerate(
        [
            ("scar-real-1", "stale lockfile race on Windows"),
            ("scar-real-2", "missing retry-after header backoff"),
            ("scar-real-3", "unbounded jsonl read on empty stream"),
        ],
        start=1,
    ):
        rec = _make_valid_receipt(ev_id, cause, pr_number=7000 + idx, commit_sha=f"sha000{idx}")
        record_real_causal_chain_receipt(tmp_path, ops_dir=ops_dir, **rec)

    collected = collect_real_scar_causal_chains(tmp_path, ops_dir=ops_dir)
    assert len(collected["scars"]) == 3
    assert collected["excluded"] == []

    receipt = evaluate_proof_bundle(
        {
            "scars": collected["scars"],
            "previously_consumed_evidence_ids": collected["previously_consumed_evidence_ids"],
        }
    )
    c2 = receipt["conditions"]["condition_2_distinct_real_scars"]
    c3 = receipt["conditions"]["condition_3_causal_receipts"]
    assert c2["status"] == "PASS"
    assert c2["qualifying_count"] == 3
    assert c3["status"] == "PASS"
    assert c3["complete_chains"] == 3
    # Overall verdict must still be INCOMPLETE (fail-closed) when C1/C4/C5 are missing.
    assert receipt["verdict"] == "INCOMPLETE"
    assert receipt["proven"] is False


def test_record_rejects_synthetic_and_incomplete_receipts(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"

    synthetic = _make_valid_receipt("scar-synth-1", "fake root cause")
    synthetic["synthetic"] = True
    with pytest.raises(ValueError, match="synthetic"):
        record_real_causal_chain_receipt(tmp_path, ops_dir=ops_dir, **synthetic)

    incomplete = _make_valid_receipt("scar-inc-1", "missing ci green")
    incomplete["ci_green"] = False
    with pytest.raises(ValueError, match="ci_green"):
        record_real_causal_chain_receipt(tmp_path, ops_dir=ops_dir, **incomplete)

    assert not (tmp_path / CAUSAL_CHAINS_REL_PATH).exists()


def test_cli_record_chain_and_status_count(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ops_dir = tmp_path / ".ops"
    rec = _make_valid_receipt("scar-cli-1", "cli wiring regression", pr_number=7100)
    receipt_file = tmp_path / "receipt.json"
    receipt_file.write_text(json.dumps(rec), encoding="utf-8")

    rc = rsi_cli_main(
        [
            "record-chain",
            "--repo-root",
            str(tmp_path),
            "--ops-dir",
            str(ops_dir),
            "--receipt-file",
            str(receipt_file),
            "--json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["evidence_id"] == "scar-cli-1"

    rc_status = rsi_cli_main(
        [
            "status",
            "--repo-root",
            str(tmp_path),
            "--ops-dir",
            str(ops_dir),
            "--json",
        ]
    )
    assert rc_status == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["counts"]["causal_chains"] == 1


def test_mark_consumed_prevents_reuse_of_evidence_id(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    rec = _make_valid_receipt("scar-once-1", "one-shot root cause", pr_number=7200)
    record_real_causal_chain_receipt(tmp_path, ops_dir=ops_dir, **rec)

    first = collect_real_scar_causal_chains(
        tmp_path,
        ops_dir=ops_dir,
        mark_consumed=True,
        run_id="run-1",
    )
    assert len(first["scars"]) == 1

    second = collect_real_scar_causal_chains(tmp_path, ops_dir=ops_dir)
    assert second["scars"] == []
    assert any(e["reason"] == "previously_consumed_evidence_id" for e in second["excluded"])
