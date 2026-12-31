"""Behavioral tests for WJ-1 replayable hash-chained audit bundles."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.jev_receipts import ReceiptPrivacyError
from fractalpus.merkle_provenance.audit_bundle_exporter import (
    COST_LEDGER_FILENAME,
    INTERVENTION_LOG_FILENAME,
    MANIFEST_FILENAME,
    REQUIRED_BUNDLE_FILES,
    TRAJECTORY_GRAPH_FILENAME,
    export_audit_bundle,
)
from fractalpus.merkle_provenance.verifier import verify_audit_bundle


def _sample_inputs() -> tuple[list[dict], list[dict], dict]:
    interventions = [
        {"event_id": "e1", "actor_type": "agent", "event_type": "tool_call", "status": "ok"},
        {"event_id": "e2", "actor_type": "smartscript", "event_type": "verify", "status": "ok"},
    ]
    trajectory = [
        {"node_id": "n1", "parent_ids": [], "action": "plan"},
        {"node_id": "n2", "parent_ids": ["n1"], "action": "execute"},
    ]
    cost_summary = {
        "total_cost_usd": 0.25,
        "paid_cost_usd": 0.25,
        "native_smartscript_count": 3,
        "paid_call_count": 1,
        "total_calls": 4,
        "breakdown": {"smartscript": 0.0, "llm": 0.25},
    }
    return interventions, trajectory, cost_summary


def test_deterministic_export_is_byte_identical(tmp_path: Path) -> None:
    interventions, trajectory, cost_summary = _sample_inputs()
    dir_a = tmp_path / "bundle_a"
    dir_b = tmp_path / "bundle_b"

    res_a = export_audit_bundle(
        dir_a,
        interventions=interventions,
        trajectory_nodes=trajectory,
        cost_summary=cost_summary,
        metadata={"run_id": "run-001"},
    )
    res_b = export_audit_bundle(
        dir_b,
        interventions=interventions,
        trajectory_nodes=trajectory,
        cost_summary=cost_summary,
        metadata={"run_id": "run-001"},
    )

    assert res_a.bundle_merkle_root == res_b.bundle_merkle_root
    for name in REQUIRED_BUNDLE_FILES:
        assert (dir_a / name).read_bytes() == (dir_b / name).read_bytes()


def test_verify_audit_bundle_passes_clean_zero_intervention(tmp_path: Path) -> None:
    interventions, trajectory, cost_summary = _sample_inputs()
    bundle_dir = tmp_path / "clean"
    result = export_audit_bundle(
        bundle_dir,
        interventions=interventions,
        trajectory_nodes=trajectory,
        cost_summary=cost_summary,
    )

    assert result.human_interventions_during_trial == 0
    assert result.zero_intervention_proof is True

    verdict = verify_audit_bundle(bundle_dir)
    assert verdict.valid is True
    assert verdict.details["zero_intervention_proof"] is True
    assert verdict.details["human_interventions_during_trial"] == 0
    assert verdict.details["bundle_merkle_root"] == result.bundle_merkle_root


@pytest.mark.parametrize(
    "filename",
    [
        MANIFEST_FILENAME,
        INTERVENTION_LOG_FILENAME,
        TRAJECTORY_GRAPH_FILENAME,
        COST_LEDGER_FILENAME,
    ],
)
def test_tamper_detection_across_all_bundle_files(tmp_path: Path, filename: str) -> None:
    interventions, trajectory, cost_summary = _sample_inputs()
    bundle_dir = tmp_path / f"tamper_{filename}"
    export_audit_bundle(
        bundle_dir,
        interventions=interventions,
        trajectory_nodes=trajectory,
        cost_summary=cost_summary,
    )

    target = bundle_dir / filename
    data = bytearray(target.read_bytes())
    idx = len(data) // 2
    data[idx] = ord("X") if data[idx] != ord("X") else ord("Y")
    target.write_bytes(bytes(data))

    verdict = verify_audit_bundle(bundle_dir)
    assert verdict.valid is False
    assert verdict.reason


def test_nonzero_human_interventions_and_mismatch_rejection(tmp_path: Path) -> None:
    interventions = [
        {"event_id": "e1", "actor_type": "human", "event_type": "manual_override"},
    ]
    bundle_dir = tmp_path / "human"
    result = export_audit_bundle(bundle_dir, interventions=interventions)

    assert result.human_interventions_during_trial == 1
    assert result.zero_intervention_proof is False
    assert verify_audit_bundle(bundle_dir).valid is True

    manifest_path = bundle_dir / MANIFEST_FILENAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["human_interventions_during_trial"] = 0
    manifest["zero_intervention_proof"] = True
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    verdict = verify_audit_bundle(bundle_dir)
    assert verdict.valid is False
    assert "human_interventions_during_trial" in verdict.reason


def test_cost_ledger_zero_cost_share_math(tmp_path: Path) -> None:
    _, _, cost_summary = _sample_inputs()
    bundle_dir = tmp_path / "cost"
    export_audit_bundle(bundle_dir, cost_summary=cost_summary)

    ledger = json.loads((bundle_dir / COST_LEDGER_FILENAME).read_text(encoding="utf-8"))
    assert ledger["native_smartscript_count"] == 3
    assert ledger["paid_call_count"] == 1
    assert ledger["total_calls"] == 4
    assert ledger["zero_cost_share"] == pytest.approx(0.75)


def test_privacy_rail_rejects_secret_and_local_path(tmp_path: Path) -> None:
    fake_secret = "s" + "k-proj-" + ("A" * 24)
    with pytest.raises(ReceiptPrivacyError):
        export_audit_bundle(
            tmp_path / "secret",
            interventions=[{"note": fake_secret}],
        )

    fake_local_path = "C:\\" + "Us" + "ers\\" + "alice_example\\secret.txt"
    with pytest.raises(ReceiptPrivacyError):
        export_audit_bundle(
            tmp_path / "path",
            trajectory_nodes=[{"path": fake_local_path}],
        )
