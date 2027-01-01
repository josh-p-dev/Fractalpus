"""Tests for live loopback Federated Depot PQC + KRL + Mirror-Quorum crucible."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.crucibles.federated_depot_pqc_crucible import (
    RECEIPT_SCHEMA_VERSION,
    main,
    run_federated_depot_pqc_crucible,
)


def test_federated_depot_pqc_crucible_all_checks_and_receipt(tmp_path: Path) -> None:
    receipt_file = tmp_path / "crucible_receipt.json"
    receipt = run_federated_depot_pqc_crucible(receipt_path=receipt_file)

    assert receipt["schema_version"] == RECEIPT_SCHEMA_VERSION
    assert receipt["ok"] is True
    assert receipt["failover_ok"] is True
    assert receipt["etag_304_hit"] is True
    assert receipt["tamper_blocked"] is True
    assert receipt["revoked_key_blocked"] is True
    assert receipt["pqc_verified"] is True
    assert receipt["revoked_reason"] == "revoked_key_id"
    assert receipt["tamper_error"] == "DigestMismatchError"
    assert len(receipt["failover_attempts"]) == 2
    assert receipt["failover_attempts"][0]["status_code"] == 503
    assert receipt["failover_attempts"][1]["status_code"] == 200
    assert receipt["etag_attempts"][0]["status_code"] == 304
    assert receipt["etag_attempts"][0]["from_cache"] is True

    # Ephemeral ports must be positive integers
    for meta in receipt["mirrors"].values():
        assert isinstance(meta["port"], int) and meta["port"] > 0
        assert meta["requests"] >= 1

    assert receipt_file.is_file()
    persisted = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert persisted["schema_version"] == RECEIPT_SCHEMA_VERSION
    assert persisted["ok"] is True


def test_federated_depot_pqc_crucible_cli_json(tmp_path: Path, capsys) -> None:
    receipt_file = tmp_path / "cli_receipt.json"
    exit_code = main(["--receipt", str(receipt_file), "--json"])
    assert exit_code == 0
    captured = json.loads(capsys.readouterr().out)
    assert captured["schema_version"] == RECEIPT_SCHEMA_VERSION
    assert captured["ok"] is True
    assert receipt_file.is_file()
