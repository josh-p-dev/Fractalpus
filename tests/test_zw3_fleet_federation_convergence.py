"""Behavioral tests for ZW-3 fleet-wide convergence and tenant isolation verifier."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from fractalpus.federation_v2.cross_repo_compounding_hub import (
    CrossRepoCompoundingHub,
)
from fractalpus.federation_v2.fleet_convergence_verifier import (
    SCHEMA_VERSION,
    FleetConvergenceError,
    verify_fleet_convergence,
    verify_fleet_receipt_digest,
)
from fractalpus.upgrade_cells.convergence_receipt_ledger import (
    append_convergence_receipt,
    build_convergence_receipt,
)


def _repo_hash(name: str) -> str:
    return hashlib.sha256(name.encode("utf-8")).hexdigest()


def _write_converged_ledger(
    ledger_path: Path,
    version: str = "1.2.3",
) -> Path:
    receipt = build_convergence_receipt(
        target_version=version,
        repos=[
            {
                "repo": "repo-alpha",
                "wheel_version": version,
                "plugin_version": version,
                "converged": True,
            },
            {
                "repo": "repo-beta",
                "wheel_version": version,
                "plugin_version": version,
                "converged": True,
            },
        ],
    )
    append_convergence_receipt(ledger_path, receipt)
    return ledger_path


def test_converged_isolated_two_repo_fleet_passes_via_hub(tmp_path: Path) -> None:
    hub = CrossRepoCompoundingHub(hub_dir=tmp_path / "hub")
    ledger = _write_converged_ledger(tmp_path / "ledger.json", version="1.2.3")
    hash_a = _repo_hash("repo-alpha")
    hash_b = _repo_hash("repo-beta")

    receipt = hub.verify_fleet_convergence(
        [
            {
                "repo_id": "repo-alpha",
                "repo_hash": hash_a,
                "payload": {"summary": "Clean operational heuristic"},
            },
            {
                "repo_id": "repo-beta",
                "repo_hash": hash_b,
                "payload": {"summary": "Verified cross-repo scar"},
            },
        ],
        ledger_path=ledger,
        expected_version="1.2.3",
        allowed_tenant_hashes={hash_a, hash_b},
    )

    assert receipt.schema_version == SCHEMA_VERSION
    assert receipt.passed is True
    assert receipt.isolated is True
    assert receipt.converged is True
    assert receipt.expected_version == "1.2.3"
    assert len(receipt.repos) == 2
    assert receipt.violations == ()
    assert verify_fleet_receipt_digest(receipt) is True

    # Receipt must be JSON-serializable and remain digest-valid after roundtrip
    serialized = json.dumps(receipt.to_dict(), sort_keys=True)
    roundtripped = json.loads(serialized)
    assert verify_fleet_receipt_digest(roundtripped) is True


def test_cross_tenant_metadata_leak_fails_closed(tmp_path: Path) -> None:
    hub = CrossRepoCompoundingHub(hub_dir=tmp_path / "hub")
    ledger = _write_converged_ledger(tmp_path / "ledger.json", version="1.2.3")
    hash_a = _repo_hash("repo-alpha")
    synthetic_local_path = "C:\\" + "Users\\" + "alice\\private\\repo"

    receipt = hub.verify_fleet_convergence(
        [
            {
                "repo_id": "repo-alpha",
                "repo_hash": hash_a,
                "payload": {
                    "tenant_id": "acme-internal",
                    "note": f"seen at {synthetic_local_path}",
                },
            }
        ],
        ledger_path=ledger,
        expected_version="1.2.3",
    )

    assert receipt.passed is False
    assert receipt.isolated is False
    assert receipt.converged is True
    codes = {v["code"] for v in receipt.violations}
    assert "cross_tenant_metadata_leak" in codes

    with pytest.raises(FleetConvergenceError) as exc_info:
        hub.verify_fleet_convergence(
            [
                {
                    "repo_id": "repo-alpha",
                    "repo_hash": hash_a,
                    "payload": {"tenant_id": "acme-internal"},
                }
            ],
            ledger_path=ledger,
            expected_version="1.2.3",
            raise_on_failure=True,
        )
    assert exc_info.value.receipt.passed is False
    assert exc_info.value.receipt.isolated is False


def test_split_brain_upgrade_versions_fail_closed(tmp_path: Path) -> None:
    ledger = tmp_path / "split_ledger.json"
    bad_receipt = build_convergence_receipt(
        target_version="2.0.0",
        repos=[
            {
                "repo": "repo-alpha",
                "wheel_version": "1.0.0",
                "plugin_version": "1.0.0",
                "converged": True,
            },
            {
                "repo": "repo-beta",
                "wheel_version": "2.0.0",
                "plugin_version": "2.0.0",
                "converged": True,
            },
        ],
    )
    append_convergence_receipt(ledger, bad_receipt)

    receipt = verify_fleet_convergence(
        [
            {"repo_id": "repo-alpha", "repo_hash": _repo_hash("repo-alpha"), "payload": {}},
            {"repo_id": "repo-beta", "repo_hash": _repo_hash("repo-beta"), "payload": {}},
        ],
        ledger_path=ledger,
        expected_version="2.0.0",
    )

    assert receipt.passed is False
    assert receipt.converged is False
    codes = {v["code"] for v in receipt.violations}
    assert "split_brain_version_skew" in codes


def test_missing_convergence_ledger_fails_closed(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.json"
    receipt = verify_fleet_convergence(
        [{"repo_id": "repo-alpha", "repo_hash": _repo_hash("repo-alpha"), "payload": {}}],
        ledger_path=missing,
    )

    assert receipt.passed is False
    assert receipt.converged is False
    codes = {v["code"] for v in receipt.violations}
    assert "missing_convergence_receipt" in codes


def test_malformed_convergence_ledger_fails_closed(tmp_path: Path) -> None:
    bad_ledger = tmp_path / "corrupt.json"
    bad_ledger.write_text("{not valid json", encoding="utf-8")

    receipt = verify_fleet_convergence(
        [{"repo_id": "repo-alpha", "repo_hash": _repo_hash("repo-alpha"), "payload": {}}],
        ledger_path=bad_ledger,
    )

    assert receipt.passed is False
    assert receipt.converged is False
    codes = {v["code"] for v in receipt.violations}
    assert "convergence_ledger_invalid" in codes


def test_tampered_fleet_receipt_digest_fails_verification(tmp_path: Path) -> None:
    ledger = _write_converged_ledger(tmp_path / "ledger.json", version="1.2.3")
    receipt = verify_fleet_convergence(
        [{"repo_id": "repo-alpha", "repo_hash": _repo_hash("repo-alpha"), "payload": {}}],
        ledger_path=ledger,
        expected_version="1.2.3",
    )
    assert verify_fleet_receipt_digest(receipt) is True

    tampered = receipt.to_dict()
    tampered["expected_version"] = "9.9.9"
    assert verify_fleet_receipt_digest(tampered) is False


def test_empty_fleet_fails_closed() -> None:
    receipt = verify_fleet_convergence([])
    assert receipt.passed is False
    assert receipt.isolated is False
    assert receipt.converged is False
    assert {v["code"] for v in receipt.violations} == {"empty_fleet"}
