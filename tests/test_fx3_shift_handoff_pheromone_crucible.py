"""Tests for FX-3 (#9062): Live Distributed Shift-Handoff Context Integrity & Pheromone Replay Crucible.

Exercises real FIPS 205 SLH-DSA + CNSA 2.0 SHA-384 envelope sealing and verification
with zero mocking of cryptographic primitives.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import pytest

from fractalpus.bus_cells.pqc_handoff_envelope import register_subparser
from fractalpus.crucibles.shift_handoff_pheromone_crucible import (
    ERR_DEPRECATED_ALG_BLOCKED,
    ERR_EPIC_STATE_DRIFT,
    ERR_HANDOFF_TAMPER_DETECTED,
    ERR_PHEROMONE_DROPPED,
    run_shift_handoff_pheromone_crucible,
)
from fractalpus.security.pqc_crypto import DEFAULT_PQC_ALG, generate_keypair


@pytest.fixture(scope="module")
def shared_pqc_keypair():
    """Generate one real SLH-DSA keypair reused across tests for speed."""
    return generate_keypair(DEFAULT_PQC_ALG)


def test_clean_five_hop_replay_passes_and_writes_bomless_receipt(
    tmp_path: Path,
    shared_pqc_keypair,
) -> None:
    receipt_path = tmp_path / "receipt.json"
    receipt = run_shift_handoff_pheromone_crucible(
        hops=5,
        keypair=shared_pqc_keypair,
        work_dir=tmp_path / "chain",
        receipt_out=receipt_path,
    )

    assert receipt.all_hops_verified is True
    assert receipt.hops_completed == 5
    assert receipt.hops_expected == 5
    assert receipt.pheromones_lost == 0
    assert receipt.pheromones_final == receipt.pheromones_initial
    assert receipt.context_digest_preserved is True
    assert receipt.initial_context_sha384 == receipt.final_context_sha384
    assert len(receipt.initial_context_sha384) == len(hashlib.sha384(b"").hexdigest())
    assert receipt.active_epic_preserved is True
    assert receipt.error_code is None
    assert receipt.failed_hop is None
    assert receipt.exit_code == 0
    assert len(receipt.hop_results) == receipt.hops_expected

    raw_bytes = receipt_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    parsed = json.loads(raw_bytes.decode("utf-8"))
    assert parsed["all_hops_verified"] is True
    assert parsed["hops_completed"] == 5
    assert parsed["pheromones_lost"] == 0


def test_single_byte_tamper_in_hop_3_fails_closed(
    tmp_path: Path,
    shared_pqc_keypair,
) -> None:
    receipt = run_shift_handoff_pheromone_crucible(
        hops=5,
        keypair=shared_pqc_keypair,
        work_dir=tmp_path / "chain",
        tamper_hop=3,
    )

    assert receipt.all_hops_verified is False
    assert receipt.error_code == ERR_HANDOFF_TAMPER_DETECTED
    assert receipt.failed_hop == 3
    assert receipt.hops_completed == 2
    assert receipt.exit_code != 0


def test_legacy_ed25519_downgrade_blocked_under_pqc_strict(tmp_path: Path) -> None:
    receipt = run_shift_handoff_pheromone_crucible(
        hops=5,
        alg="ed25519",
        pqc_strict=True,
        work_dir=tmp_path / "chain",
    )

    assert receipt.all_hops_verified is False
    assert receipt.error_code == ERR_DEPRECATED_ALG_BLOCKED
    assert receipt.exit_code != 0


def test_dropped_pheromone_in_mid_chain_hop_fails_closed(
    tmp_path: Path,
    shared_pqc_keypair,
) -> None:
    receipt = run_shift_handoff_pheromone_crucible(
        hops=5,
        keypair=shared_pqc_keypair,
        work_dir=tmp_path / "chain",
        drop_pheromone_hop=2,
    )

    assert receipt.all_hops_verified is False
    assert receipt.error_code == ERR_PHEROMONE_DROPPED
    assert receipt.pheromones_lost >= 1
    assert receipt.failed_hop == 2
    assert receipt.exit_code != 0


def test_active_epic_state_drift_fails_closed(
    tmp_path: Path,
    shared_pqc_keypair,
) -> None:
    receipt = run_shift_handoff_pheromone_crucible(
        hops=5,
        keypair=shared_pqc_keypair,
        work_dir=tmp_path / "chain",
        drift_epic_hop=4,
    )

    assert receipt.all_hops_verified is False
    assert receipt.active_epic_preserved is False
    assert receipt.error_code == ERR_EPIC_STATE_DRIFT
    assert receipt.failed_hop == 4
    assert receipt.exit_code != 0


def test_cli_pqc_handoff_crucible_wiring(tmp_path: Path, capsys) -> None:
    receipt_path = tmp_path / "cli_receipt.json"
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_subparser(subparsers)

    args = parser.parse_args(
        [
            "pqc-handoff",
            "crucible",
            "--hops",
            "5",
            "--receipt-out",
            str(receipt_path),
        ]
    )
    rc = args.func(args)
    captured = capsys.readouterr()

    assert rc == 0
    payload = json.loads(captured.out)
    assert payload["all_hops_verified"] is True
    assert payload["hops_completed"] == 5
    assert payload["pheromones_lost"] == 0
    assert receipt_path.exists()
    assert not receipt_path.read_bytes().startswith(b"\xef\xbb\xbf")
