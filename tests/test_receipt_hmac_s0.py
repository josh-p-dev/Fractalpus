"""Behavioral & parity tests for Pure-Blood S0 receipt_hmac_s0 and its Python bridge."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

from fractalpus.rsi.native_receipt_hmac_bridge import (
    digest_text,
    hmac_sha256_text,
    resolve_receipt_hmac_s0_binary,
    verify_receipt_chain,
)
from fractalpus.rsi.proof_receipt import compute_proof_receipt_sha256

_GENESIS = "0" * 64


def _node_hash(prev_hex: str, leaf_hex: str) -> str:
    return hashlib.sha256(
        b"\x01" + bytes.fromhex(prev_hex) + bytes.fromhex(leaf_hex)
    ).hexdigest()


def _make_chain_lines(count: int, *, key: str = "") -> tuple[str, str]:
    prev = _GENESIS
    lines: list[str] = []
    for seq in range(count):
        leaf = hashlib.sha256(f"leaf{seq}".encode()).hexdigest()
        entry = _node_hash(prev, leaf)
        row: dict[str, object] = {
            "seq": seq,
            "prev_entry_hash": prev,
            "leaf_hash": leaf,
            "entry_hash": entry,
        }
        if key:
            row["hmac_sha256"] = hmac.new(
                key.encode("utf-8"),
                entry.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
        lines.append(json.dumps(row, separators=(",", ":")))
        prev = entry
    return "\n".join(lines) + "\n", prev


def test_sha256_standard_vectors_python_fallback() -> None:
    empty = digest_text("", force_python=True)
    assert empty["ok"] is True
    assert empty["used_native"] is False
    assert empty["backend"] == "python_fallback"
    assert (
        empty["sha256"]
        == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    )

    abc = digest_text("abc", force_python=True)
    assert abc["ok"] is True
    assert (
        abc["sha256"]
        == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )


def test_hmac_sha256_standard_vectors_python_fallback() -> None:
    fox = hmac_sha256_text(
        "key",
        "The quick brown fox jumps over the lazy dog",
        force_python=True,
    )
    assert fox["ok"] is True
    assert fox["used_native"] is False
    assert (
        fox["hmac_sha256"]
        == "f7bc83f430538424b13298e6aa6fb143ef4d59a14946175997479dbc2d1a3cd8"
    )

    empty = hmac_sha256_text("", "", force_python=True)
    assert empty["ok"] is True
    assert (
        empty["hmac_sha256"]
        == "b613679a0814d9ec772f95d778c35fc5ff1697c493715653c6c712144292c5ad"
    )


def test_verify_chain_valid_unkeyed_and_keyed() -> None:
    empty = verify_receipt_chain("", force_python=True)
    assert empty["ok"] is True
    assert empty["valid"] is True
    assert empty["entry_count"] == 0
    assert empty["last_entry_hash"] == _GENESIS
    assert empty["failure_seq"] == -1

    jsonl, last = _make_chain_lines(3)
    res = verify_receipt_chain(jsonl, force_python=True)
    assert res["ok"] is True
    assert res["valid"] is True
    assert res["entry_count"] == 3
    assert res["last_entry_hash"] == last

    key = "test-hmac-key"
    keyed_jsonl, keyed_last = _make_chain_lines(2, key=key)
    keyed_res = verify_receipt_chain(keyed_jsonl, key=key, force_python=True)
    assert keyed_res["ok"] is True
    assert keyed_res["valid"] is True
    assert keyed_res["entry_count"] == 2
    assert keyed_res["last_entry_hash"] == keyed_last


def test_verify_chain_rejects_broken_link_bad_hmac_and_invalid_json() -> None:
    leaf0 = hashlib.sha256(b"leaf0").hexdigest()
    bad_prev = "1" * 64
    broken = json.dumps(
        {
            "seq": 0,
            "prev_entry_hash": bad_prev,
            "leaf_hash": leaf0,
            "entry_hash": _GENESIS,
        }
    )
    r_broken = verify_receipt_chain(broken, force_python=True)
    assert r_broken["ok"] is True
    assert r_broken["valid"] is False
    assert r_broken["error_code"] == "BROKEN_CHAIN_LINK"

    e0 = _node_hash(_GENESIS, leaf0)
    bad_hmac = json.dumps(
        {
            "seq": 0,
            "prev_entry_hash": _GENESIS,
            "leaf_hash": leaf0,
            "entry_hash": e0,
            "hmac_sha256": bad_prev,
        }
    )
    r_hmac = verify_receipt_chain(bad_hmac, key="secret", force_python=True)
    assert r_hmac["ok"] is True
    assert r_hmac["valid"] is False
    assert r_hmac["error_code"] == "HMAC_MISMATCH"

    r_missing_hmac = verify_receipt_chain(
        json.dumps(
            {
                "seq": 0,
                "prev_entry_hash": _GENESIS,
                "leaf_hash": leaf0,
                "entry_hash": e0,
            }
        ),
        key="secret",
        force_python=True,
    )
    assert r_missing_hmac["ok"] is True
    assert r_missing_hmac["valid"] is False
    assert r_missing_hmac["error_code"] == "MISSING_HMAC"

    r_json = verify_receipt_chain("{not-json}\n", force_python=True)
    assert r_json["ok"] is True
    assert r_json["valid"] is False
    assert r_json["error_code"] == "INVALID_JSON"


def test_resolve_binary_missing_returns_none(tmp_path: Path) -> None:
    assert resolve_receipt_hmac_s0_binary(binary_path=tmp_path / "missing") is None
    assert resolve_receipt_hmac_s0_binary(repo_root=tmp_path) is None


def test_proof_receipt_live_caller_wiring() -> None:
    receipt = {"schema_version": "rsi_proof_receipt.v1", "verdict": "PROVEN", "run_id": "r1"}
    digest = compute_proof_receipt_sha256(receipt)
    assert len(digest) == 64
    assert all(ch in "0123456789abcdef" for ch in digest)
