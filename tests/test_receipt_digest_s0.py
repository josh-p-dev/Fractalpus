"""Behavioral & parity tests for Pure-Blood S0 receipt_digest_s0 & Python bridge."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from fractalpus.merkle_provenance.native_digest_bridge import (
    GENESIS_HASH,
    digest_text,
    find_native_binary,
    verify_jsonl_chain,
    verify_jsonl_chain_python,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "receipt_digest_s0"


def _make_chain(payloads: list[str]) -> tuple[str, str]:
    prev = GENESIS_HASH
    lines: list[str] = []
    for seq, payload in enumerate(payloads):
        leaf = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        entry_hash = hashlib.sha256(
            b"\x01" + bytes.fromhex(prev) + bytes.fromhex(leaf)
        ).hexdigest()
        lines.append(
            json.dumps(
                {
                    "seq": seq,
                    "prev_entry_hash": prev,
                    "leaf_hash": leaf,
                    "entry_hash": entry_hash,
                    "payload": payload,
                },
                separators=(",", ":"),
            )
        )
        prev = entry_hash
    return "\n".join(lines) + ("\n" if lines else ""), prev


def test_blood_crate_layout_and_minimal_caps() -> None:
    assert (CRATE_DIR / "package.blood").is_file()
    assert (CRATE_DIR / "blood-lint.json").is_file()
    assert (CRATE_DIR / ".gitignore").is_file()
    assert (CRATE_DIR / "src" / "main.blood").is_file()
    assert (CRATE_DIR / "src" / "digest.blood").is_file()
    assert (CRATE_DIR / "tests" / "receipt_digest_s0_tests.blood").is_file()

    pkg = (CRATE_DIR / "package.blood").read_text(encoding="utf-8")
    assert "receipt_digest_s0" in pkg
    assert ".Random" not in pkg

    blood_tests = (CRATE_DIR / "tests" / "receipt_digest_s0_tests.blood").read_text(
        encoding="utf-8"
    )
    assert "test_cli_live_entrypoint" in blood_tests


def test_digest_text_matches_sha256_vectors() -> None:
    for sample in ("", "abc", "fractalpus-receipt-digest"):
        resp = digest_text(sample, use_native=False)
        assert resp["ok"] is True
        assert resp["sha256"] == hashlib.sha256(sample.encode("utf-8")).hexdigest()
        assert resp["engine"] == "receipt_digest_s0"


def test_verify_empty_and_valid_chain() -> None:
    empty = verify_jsonl_chain("", use_native=False)
    assert empty["ok"] is True
    assert empty["valid"] is True
    assert empty["entry_count"] == 0
    assert empty["last_entry_hash"] == GENESIS_HASH
    assert empty["failure_seq"] == -1

    jsonl, tip = _make_chain(["r0", "r1", "r2"])
    valid = verify_jsonl_chain(jsonl, use_native=False)
    assert valid["ok"] is True
    assert valid["valid"] is True
    assert valid["entry_count"] == 3
    assert valid["last_entry_hash"] == tip
    assert valid["failure_seq"] == -1


def test_verify_detects_tampering_broken_link_and_invalid_json() -> None:
    jsonl, _ = _make_chain(["a", "b"])
    lines = jsonl.strip().splitlines()

    # Broken chain link on entry 1
    obj1 = json.loads(lines[1])
    obj1["prev_entry_hash"] = "1" * 64
    broken = lines[0] + "\n" + json.dumps(obj1) + "\n"
    r_broken = verify_jsonl_chain_python(broken)
    assert r_broken["valid"] is False
    assert r_broken["failure_seq"] == 1
    assert r_broken["error_code"] == "BROKEN_CHAIN_LINK"

    # Tampered leaf_hash on entry 0
    obj0 = json.loads(lines[0])
    obj0["leaf_hash"] = "2" * 64
    tampered = json.dumps(obj0) + "\n" + lines[1] + "\n"
    r_tampered = verify_jsonl_chain_python(tampered)
    assert r_tampered["valid"] is False
    assert r_tampered["failure_seq"] == 0
    assert r_tampered["error_code"] == "ENTRY_HASH_MISMATCH"

    # Invalid JSON
    r_bad_json = verify_jsonl_chain_python("{not-json}\n")
    assert r_bad_json["valid"] is False
    assert r_bad_json["error_code"] == "INVALID_JSON"

    # Non-monotonic seq
    obj_seq = json.loads(lines[0])
    obj_seq["seq"] = 5
    r_seq = verify_jsonl_chain_python(json.dumps(obj_seq) + "\n")
    assert r_seq["valid"] is False
    assert r_seq["error_code"] == "NON_MONOTONIC_SEQ"


def test_native_vs_python_parity_when_binary_present() -> None:
    if find_native_binary() is None:
        pytest.skip("native receipt_digest_s0 binary not built in this environment")
    jsonl, _ = _make_chain(["alpha", "beta"])
    py_resp = verify_jsonl_chain_python(jsonl)
    nat_resp = verify_jsonl_chain(jsonl, use_native=True)
    assert nat_resp["valid"] == py_resp["valid"]
    assert nat_resp["entry_count"] == py_resp["entry_count"]
    assert nat_resp["last_entry_hash"] == py_resp["last_entry_hash"]
    assert nat_resp["used_native"] is True


def test_live_verify_ledger_file_entrypoint(tmp_path: Path) -> None:
    from fractalpus.merkle_provenance.verifier import verify_ledger_file

    empty_ledger = tmp_path / "empty.jsonl"
    empty_ledger.write_text("", encoding="utf-8")
    empty_res = verify_ledger_file(empty_ledger)
    assert empty_res.valid is True
    assert empty_res.entry_count == 0

    corrupt_ledger = tmp_path / "corrupt.jsonl"
    corrupt_ledger.write_text("{not-json}\n", encoding="utf-8")
    corrupt_res = verify_ledger_file(corrupt_ledger)
    assert corrupt_res.valid is False
    assert corrupt_res.failure_seq == 0

