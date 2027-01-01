"""Behavioral tests for HL-3 #9328 convergence receipt-ledger SHA-384 chain verifier."""

from __future__ import annotations

import copy
import json
from pathlib import Path

from fractalpus.upgrade_cells.convergence_ledger_chain_verifier import (
    CHAIN_VERIFIER_SCHEMA_VERSION,
    verify_convergence_chain,
    verify_convergence_ledger_chain,
)
from fractalpus.upgrade_cells.convergence_receipt_ledger import (
    GENESIS_PREV_DIGEST_SHA384,
    append_convergence_receipt,
    build_convergence_receipt,
    compute_receipt_entry_digest_sha384,
)


def _make_receipt(target_version: str, receipt_id: str, *, converged: bool = True) -> dict:
    return build_convergence_receipt(
        target_version,
        [
            {
                "repo": "repo-a",
                "wheel_version": target_version,
                "plugin_version": target_version,
                "converged": converged,
            }
        ],
        receipt_id=receipt_id,
    )


def _build_chained_ledger(tmp_path: Path, count: int = 3) -> tuple[Path, dict]:
    ledger_path = tmp_path / "upgrade_convergence_ledger.json"
    ledger: dict = {}
    for idx in range(1, count + 1):
        receipt = _make_receipt(f"1.0.{idx}", f"r{idx}")
        ledger = append_convergence_receipt(ledger_path, receipt)
    return ledger_path, ledger


def test_clean_chain_verifies_and_root_digest_is_deterministic(tmp_path: Path) -> None:
    ledger_path, ledger = _build_chained_ledger(tmp_path, count=3)

    # Caller dict must not be mutated by append_convergence_receipt.
    caller_receipt = _make_receipt("1.0.4", "r4")
    assert "chain_epoch" not in caller_receipt
    append_convergence_receipt(ledger_path, caller_receipt)
    assert "chain_epoch" not in caller_receipt
    assert "prev_digest_sha384" not in caller_receipt
    assert "entry_digest_sha384" not in caller_receipt

    res1 = verify_convergence_ledger_chain(ledger_path, expected_entry_count=4)
    res2 = verify_convergence_ledger_chain(ledger_path, expected_entry_count=4)

    assert res1["ok"] is True
    assert res1["schema_version"] == CHAIN_VERIFIER_SCHEMA_VERSION
    assert res1["entry_count"] == 4
    assert res1["last_epoch"] == 4
    assert res1["violations"] == []
    assert res1["reasons"] == []
    assert len(res1["genesis_digest_sha384"]) == 96
    assert len(res1["head_digest_sha384"]) == 96
    assert len(res1["root_digest_sha384"]) == 96
    # Deterministic root digest independent of checked_at.
    assert res1["root_digest_sha384"] == res2["root_digest_sha384"]

    # Check raw linkage on the first 3 rows from append.
    h = ledger["history"]
    assert [row["chain_epoch"] for row in h] == [1, 2, 3]
    assert h[0]["prev_digest_sha384"] == GENESIS_PREV_DIGEST_SHA384
    assert h[1]["prev_digest_sha384"] == h[0]["entry_digest_sha384"]
    assert h[2]["prev_digest_sha384"] == h[1]["entry_digest_sha384"]


def test_historical_tampering_rejected_fail_closed(tmp_path: Path) -> None:
    _, ledger = _build_chained_ledger(tmp_path, count=3)
    base_history = ledger["history"]

    # Mutate target_version in middle row.
    mid_tampered = copy.deepcopy(base_history)
    mid_tampered[1]["target_version"] = "9.9.9"
    res = verify_convergence_chain(mid_tampered)
    assert res["ok"] is False
    assert any("row 1" in v and "tampered" in v for v in res["violations"])

    # Mutate repo status in genesis row.
    genesis_tampered = copy.deepcopy(base_history)
    genesis_tampered[0]["repos"][0]["converged"] = False
    res = verify_convergence_chain(genesis_tampered)
    assert res["ok"] is False
    assert any("row 0" in v and "tampered" in v for v in res["violations"])

    # Forged digest in middle row.
    forged = copy.deepcopy(base_history)
    forged[1]["entry_digest_sha384"] = "a" * 96
    res = verify_convergence_chain(forged)
    assert res["ok"] is False
    assert any("row 1" in v and "mismatch" in v for v in res["violations"])

    # Mutate version and re-sign middle row -> breaks downstream linkage on row 2.
    resigned_mid = copy.deepcopy(base_history)
    resigned_mid[1]["target_version"] = "2.0.0"
    resigned_mid[1]["entry_digest_sha384"] = compute_receipt_entry_digest_sha384(resigned_mid[1])
    res = verify_convergence_chain(resigned_mid)
    assert res["ok"] is False
    assert any("row 2" in v and "broken prev_digest_sha384" in v for v in res["violations"])


def test_epoch_replay_duplicate_out_of_order_and_bool_rejected(tmp_path: Path) -> None:
    _, ledger = _build_chained_ledger(tmp_path, count=3)
    base_history = ledger["history"]

    # Duplicate / replayed epoch.
    replayed = copy.deepcopy(base_history)
    replayed[1]["chain_epoch"] = 1
    res = verify_convergence_chain(replayed)
    assert res["ok"] is False
    assert any("row 1" in v and "out of order or replayed" in v for v in res["violations"])

    # Out-of-order / regressed epoch.
    regressed = copy.deepcopy(base_history)
    regressed[2]["chain_epoch"] = 2
    res = verify_convergence_chain(regressed)
    assert res["ok"] is False
    assert any("row 2" in v and "out of order or replayed" in v for v in res["violations"])

    # Bool epoch (True is subclass of int in Python).
    bool_epoch = copy.deepcopy(base_history)
    bool_epoch[0]["chain_epoch"] = True
    res = verify_convergence_chain(bool_epoch)
    assert res["ok"] is False
    assert any("row 0" in v and "strict int" in v for v in res["violations"])


def test_truncation_and_expected_count_mismatch_rejected(tmp_path: Path) -> None:
    _, ledger = _build_chained_ledger(tmp_path, count=3)
    base_history = ledger["history"]

    # Drop genesis row -> broken sentinel & epoch mismatch.
    drop_head = copy.deepcopy(base_history[1:])
    res = verify_convergence_chain(drop_head)
    assert res["ok"] is False
    assert any("row 0" in v for v in res["violations"])

    # Drop middle row -> gap in epoch & broken linkage.
    drop_mid = [copy.deepcopy(base_history[0]), copy.deepcopy(base_history[2])]
    res = verify_convergence_chain(drop_mid)
    assert res["ok"] is False
    assert any("row 1" in v and "out of order" in v for v in res["violations"])
    assert any("row 1" in v and "broken prev_digest_sha384" in v for v in res["violations"])

    # Tail truncation caught by expected_entry_count.
    drop_tail = copy.deepcopy(base_history[:-1])
    res = verify_convergence_chain(drop_tail, expected_entry_count=3)
    assert res["ok"] is False
    assert any("entry count mismatch" in v for v in res["violations"])


def test_malformed_rows_and_latest_mismatch_rejected(tmp_path: Path) -> None:
    # Non-dict row.
    res = verify_convergence_chain(["not-a-dict"])
    assert res["ok"] is False
    assert any("expected dict entry" in v for v in res["violations"])

    # Non-sequence input.
    res = verify_convergence_chain("not-a-list")
    assert res["ok"] is False

    # Missing required chain fields.
    raw_receipt = _make_receipt("1.0.0", "raw")
    res = verify_convergence_chain([raw_receipt])
    assert res["ok"] is False
    assert any("chain_epoch" in v for v in res["violations"])
    assert any("prev_digest_sha384" in v for v in res["violations"])
    assert any("entry_digest_sha384" in v for v in res["violations"])

    # Non-existent ledger file.
    missing = tmp_path / "does_not_exist.json"
    res = verify_convergence_ledger_chain(missing)
    assert res["ok"] is False
    assert res["violations"]

    # Corrupt JSON ledger file.
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{bad json", encoding="utf-8")
    res = verify_convergence_ledger_chain(corrupt)
    assert res["ok"] is False
    assert res["violations"]

    # latest != history[-1].
    ledger_path, ledger = _build_chained_ledger(tmp_path, count=2)
    tampered_ledger = copy.deepcopy(ledger)
    tampered_ledger["latest"] = tampered_ledger["history"][0]
    ledger_path.write_text(json.dumps(tampered_ledger), encoding="utf-8")
    res = verify_convergence_ledger_chain(ledger_path)
    assert res["ok"] is False
    assert any("latest receipt does not match history[-1]" in v for v in res["violations"])
