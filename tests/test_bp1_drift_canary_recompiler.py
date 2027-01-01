"""Behavioral tests for BP-1 #8202: SmartScript Drift Canary Recompiler Gate.

Covers:
1. Divergent Candidate Block: non-zero candidate exit code and diverging required
   output keys both reject promotion with ``rollback_required=True``.
2. Clean Parity Promotion: matching successful baseline and shadow-canary runs
   promote with ``parity_score=1.0`` and persist an atomic JSON audit receipt.
3. Adversarial Fail-Closed: corrupt/empty candidate manifest and missing baseline
   receipt both fail closed with ``promoted=False``, ``rollback_required=True``,
   and ``parity_score=0.0``.
4. Live Wiring Integration: ``drift_recompiler.recompile_drifted_pack`` routes
   through ``evaluate_drift_canary_promotion`` and leaves the active pack
   untouched on canary rejection.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fractalpus.smartscripts import drift_recompiler
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    _sha256_hex,
    generate_script_source,
)
from fractalpus.smartscripts.drift_canary_recompiler import (
    DriftCanaryDecision,
    evaluate_drift_canary_promotion,
)


def _valid_manifest(skill_id: str = "sample_skill", version: int = 2) -> dict[str, object]:
    return {
        "skill_id": skill_id,
        "version": version,
        "schema_version": "2.1",
        "steps": [],
    }


def _write_minimal_pack(store_dir: Path, skill_id: str) -> Path:
    pack_dir = store_dir / skill_id
    pack_dir.mkdir(parents=True, exist_ok=True)
    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=f"wf-{skill_id}",
        version=1,
        schema_version="2.1",
        manifest_schema_version="2.1",
        compiler_abi=drift_recompiler.DEFAULT_COMPILER_ABI,
        steps=[
            SmartScriptStep(
                step_index=0,
                step_kind="shell",
                modality="cli",
                action="noop",
                params={"argv": [sys.executable, "-c", "pass"]},
                expected_exit_code=0,
                timeout_s=15.0,
            )
        ],
        provenance=drift_recompiler.PROVENANCE_SYNTHETIC,
        script_filename="v1.py",
        degraded=False,
        enabled=True,
    )
    source = generate_script_source(manifest, store_dir=store_dir)
    (pack_dir / "v1.py").write_text(source, encoding="utf-8")
    manifest.script_sha256 = _sha256_hex(source)
    manifest.manifest_sha256 = manifest.compute_sha256()
    (pack_dir / "v1.manifest.json").write_text(
        json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (pack_dir / "active.json").write_text(
        json.dumps(
            {
                "skill_id": skill_id,
                "active_version": 1,
                "versions": [1],
                "script_sha256": manifest.script_sha256,
                "manifest_sha256": manifest.manifest_sha256,
                "health_state": "healthy",
                "status": "active",
                "degraded": False,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    return pack_dir


def test_divergent_candidate_nonzero_exit_code_blocks_promotion(tmp_path: Path) -> None:
    baseline = {"exit_code": 0, "output": {"status": "ok", "count": 3}}
    candidate = {"exit_code": 2, "output": {"status": "ok", "count": 3}}
    receipt_file = tmp_path / "rejected_exit.json"

    decision = evaluate_drift_canary_promotion(
        baseline,
        candidate,
        _valid_manifest(),
        receipt_path=receipt_file,
    )

    assert isinstance(decision, DriftCanaryDecision)
    assert decision.promoted is False
    assert decision.rollback_required is True
    assert decision.parity_score == 0.0
    assert any("nonzero_exit_code" in r for r in decision.divergence_reasons)
    assert receipt_file.is_file()
    persisted = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert persisted["promoted"] is False
    assert persisted["rollback_required"] is True
    assert persisted["candidate_exit_code"] == 2


def test_divergent_candidate_output_keys_blocks_promotion(tmp_path: Path) -> None:
    baseline = {"exit_code": 0, "output": {"status": "ok", "artifact_sha": "abc", "rows": 5}}
    candidate = {"exit_code": 0, "output": {"status": "ok"}}
    receipt_file = tmp_path / "rejected_keys.json"

    decision = evaluate_drift_canary_promotion(
        baseline,
        candidate,
        _valid_manifest(),
        receipt_path=receipt_file,
    )

    assert decision.promoted is False
    assert decision.rollback_required is True
    assert decision.parity_score < 1.0
    assert any("missing_output_keys" in r for r in decision.divergence_reasons)
    assert any("artifact_sha" in r and "rows" in r for r in decision.divergence_reasons)
    assert receipt_file.is_file()


def test_clean_parity_promotion_writes_atomic_receipt(tmp_path: Path) -> None:
    baseline = {"exit_code": 0, "schema_version": "2.1", "output": {"status": "ok", "items": []}}
    candidate = {"exit_code": 0, "schema_version": "2.1", "output": {"status": "ok", "items": []}}

    decision = evaluate_drift_canary_promotion(
        baseline,
        candidate,
        _valid_manifest(skill_id="clean_skill"),
        receipt_dir=tmp_path / "canary_receipts",
    )

    assert decision.promoted is True
    assert decision.rollback_required is False
    assert decision.parity_score == 1.0
    assert decision.divergence_reasons == ()
    assert decision.receipt_path is not None
    receipt_path = Path(decision.receipt_path)
    assert receipt_path.is_file()
    data = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert data["promoted"] is True
    assert data["parity_score"] == 1.0
    assert data["rollback_required"] is False
    assert data["divergence_reasons"] == []
    assert data["skill_id"] == "clean_skill"


def test_adversarial_corrupt_or_empty_manifest_fails_closed(tmp_path: Path) -> None:
    baseline = {"exit_code": 0, "output": {"ok": True}}
    candidate = {"exit_code": 0, "output": {"ok": True}}

    corrupt_path = tmp_path / "corrupt.manifest.json"
    corrupt_path.write_text("{not valid json", encoding="utf-8")

    empty_path = tmp_path / "empty.manifest.json"
    empty_path.write_text("", encoding="utf-8")

    corrupt_decision = evaluate_drift_canary_promotion(
        baseline,
        candidate,
        corrupt_path,
        receipt_path=tmp_path / "corrupt_receipt.json",
    )
    empty_decision = evaluate_drift_canary_promotion(
        baseline,
        candidate,
        empty_path,
    )
    empty_dict_decision = evaluate_drift_canary_promotion(
        baseline,
        candidate,
        {},
    )

    for dec in (corrupt_decision, empty_decision, empty_dict_decision):
        assert dec.promoted is False
        assert dec.rollback_required is True
        assert dec.parity_score == 0.0
        assert len(dec.divergence_reasons) >= 1
    assert (tmp_path / "corrupt_receipt.json").is_file()


def test_adversarial_missing_baseline_receipt_fails_closed(tmp_path: Path) -> None:
    candidate = {"exit_code": 0, "output": {"ok": True}}
    missing_path = tmp_path / "does_not_exist.json"

    none_decision = evaluate_drift_canary_promotion(
        None,
        candidate,
        _valid_manifest(),
    )
    missing_file_decision = evaluate_drift_canary_promotion(
        missing_path,
        candidate,
        _valid_manifest(),
    )

    for dec in (none_decision, missing_file_decision):
        assert dec.promoted is False
        assert dec.rollback_required is True
        assert dec.parity_score == 0.0
        assert any("missing_baseline_receipt" in r for r in dec.divergence_reasons)


def test_drift_recompiler_wiring_blocks_divergent_candidate_and_preserves_active_pack(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / "store"
    pack_dir = _write_minimal_pack(store_dir, "wired_skill")
    active_before = (pack_dir / "active.json").read_text(encoding="utf-8")

    def divergent_contract_runner(_candidate: object) -> dict[str, object]:
        return {
            "passed": True,
            "exit_code": 0,
            "baseline_output_keys": ["status", "artifact_sha"],
            "output_keys": ["status"],
        }

    outcome = drift_recompiler.recompile_drifted_pack(
        store_dir,
        "wired_skill",
        provenance=drift_recompiler.PROVENANCE_SYNTHETIC,
        contract_runner=divergent_contract_runner,
    )

    assert outcome.promoted is False
    assert (pack_dir / "active.json").read_text(encoding="utf-8") == active_before
    assert "missing_output_keys:artifact_sha" in outcome.error
    canary_receipt = store_dir / ".canary_receipts" / "drift_canary_wired_skill.receipt.json"
    assert canary_receipt.is_file()
    persisted = json.loads(canary_receipt.read_text(encoding="utf-8"))
    assert persisted["promoted"] is False
    assert persisted["rollback_required"] is True
