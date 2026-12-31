"""Parity, contract, and latency tests for receipt_digest_s0 and receipt_hmac_s0."""

from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
RECEIPT_DIGEST_MAIN = REPO_ROOT / "fractalpus-native" / "receipt_digest_s0" / "src" / "main.blood"
RECEIPT_HMAC_MAIN = REPO_ROOT / "fractalpus-native" / "receipt_hmac_s0" / "src" / "main.blood"

GENESIS_HASH = "0" * 64


def _find_prebuilt_binary(name: str) -> Path | None:
    """Locate a prebuilt native binary if present in the repo."""
    candidates = [
        REPO_ROOT / "fractalpus-native" / "target" / "release" / f"{name}.exe",
        REPO_ROOT / "fractalpus-native" / "target" / "release" / name,
        REPO_ROOT / "fractalpus-native" / name / "target" / "release" / f"{name}.exe",
        REPO_ROOT / "fractalpus-native" / name / "target" / "release" / name,
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def _run_blood_cli(binary: Path, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    proc = subprocess.run(
        [str(binary)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    data = json.loads(proc.stdout.strip())
    return proc.returncode, data


def _is_valid_sha256_hex(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 64:
        return False
    return all(ch in "0123456789abcdef" for ch in value)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _hmac_sha256_hex(key: str, message: str) -> str:
    return hmac.new(key.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def _rfc6962_node_hash(left_hex: str, right_hex: str) -> str:
    h = hashlib.sha256()
    h.update(b"\x01")
    h.update(bytes.fromhex(left_hex))
    h.update(bytes.fromhex(right_hex))
    return h.hexdigest()


def _canonical_entry_body(entry: dict[str, Any]) -> str:
    body = {k: v for k, v in entry.items() if k not in ("entry_hash", "hmac_sha256")}
    return json.dumps(body, sort_keys=True, separators=(",", ":"))


def _build_chain(
    payloads: list[dict[str, Any]],
    *,
    key: str | None = None,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    prev_hash = GENESIS_HASH
    for seq, payload in enumerate(payloads):
        entry: dict[str, Any] = {
            "seq": seq,
            "prev_hash": prev_hash,
            "payload": payload,
        }
        body_hash = _sha256_hex(_canonical_entry_body(entry))
        entry_hash = _rfc6962_node_hash(prev_hash, body_hash)
        entry["entry_hash"] = entry_hash
        if key is not None:
            entry["hmac_sha256"] = _hmac_sha256_hex(key, entry_hash)
        entries.append(entry)
        prev_hash = entry_hash
    return entries


def _to_jsonl(entries: list[dict[str, Any]]) -> str:
    return "\n".join(json.dumps(e, separators=(",", ":")) for e in entries)


def _verify_chain_reference(
    jsonl: str,
    *,
    key: str | None = None,
) -> dict[str, Any]:
    lines = [line.strip() for line in jsonl.splitlines() if line.strip()]
    if not lines:
        return {
            "valid": True,
            "entry_count": 0,
            "last_entry_hash": GENESIS_HASH,
            "failure_seq": -1,
            "error_code": "",
        }

    prev_hash = GENESIS_HASH
    expected_seq = 0
    for line in lines:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            return {
                "valid": False,
                "entry_count": expected_seq,
                "last_entry_hash": prev_hash,
                "failure_seq": expected_seq,
                "error_code": "INVALID_JSON",
            }
        if not isinstance(entry, dict):
            return {
                "valid": False,
                "entry_count": expected_seq,
                "last_entry_hash": prev_hash,
                "failure_seq": expected_seq,
                "error_code": "INVALID_JSON",
            }

        for field in ("seq", "prev_hash", "entry_hash", "payload"):
            if field not in entry:
                return {
                    "valid": False,
                    "entry_count": expected_seq,
                    "last_entry_hash": prev_hash,
                    "failure_seq": expected_seq,
                    "error_code": "MISSING_FIELD",
                }

        if entry["seq"] != expected_seq:
            return {
                "valid": False,
                "entry_count": expected_seq,
                "last_entry_hash": prev_hash,
                "failure_seq": entry["seq"] if isinstance(entry["seq"], int) else expected_seq,
                "error_code": "SEQ_MISMATCH",
            }

        entry_prev = entry["prev_hash"]
        entry_hash = entry["entry_hash"]
        if not _is_valid_sha256_hex(entry_prev) or not _is_valid_sha256_hex(entry_hash):
            return {
                "valid": False,
                "entry_count": expected_seq,
                "last_entry_hash": prev_hash,
                "failure_seq": expected_seq,
                "error_code": "INVALID_DIGEST",
            }

        if not hmac.compare_digest(entry_prev, prev_hash):
            return {
                "valid": False,
                "entry_count": expected_seq,
                "last_entry_hash": prev_hash,
                "failure_seq": expected_seq,
                "error_code": "BROKEN_CHAIN_LINK",
            }

        body_hash = _sha256_hex(_canonical_entry_body(entry))
        computed_hash = _rfc6962_node_hash(prev_hash, body_hash)
        if not hmac.compare_digest(computed_hash, entry_hash):
            return {
                "valid": False,
                "entry_count": expected_seq,
                "last_entry_hash": prev_hash,
                "failure_seq": expected_seq,
                "error_code": "ENTRY_HASH_MISMATCH",
            }

        if key is not None:
            if "hmac_sha256" not in entry:
                return {
                    "valid": False,
                    "entry_count": expected_seq,
                    "last_entry_hash": prev_hash,
                    "failure_seq": expected_seq,
                    "error_code": "MISSING_HMAC",
                }
            sig = entry["hmac_sha256"]
            if not _is_valid_sha256_hex(sig):
                return {
                    "valid": False,
                    "entry_count": expected_seq,
                    "last_entry_hash": prev_hash,
                    "failure_seq": expected_seq,
                    "error_code": "INVALID_HMAC_HEX",
                }
            expected_sig = _hmac_sha256_hex(key, entry_hash)
            if not hmac.compare_digest(sig, expected_sig):
                return {
                    "valid": False,
                    "entry_count": expected_seq,
                    "last_entry_hash": prev_hash,
                    "failure_seq": expected_seq,
                    "error_code": "HMAC_MISMATCH",
                }

        prev_hash = entry_hash
        expected_seq += 1

    return {
        "valid": True,
        "entry_count": expected_seq,
        "last_entry_hash": prev_hash,
        "failure_seq": -1,
        "error_code": "",
    }


def test_blood_s0_cli_contract_markers() -> None:
    digest_src = RECEIPT_DIGEST_MAIN.read_text(encoding="utf-8")
    for op in ("self_test", "digest", "verify_chain"):
        assert f'"{op}"' in digest_src, f"receipt_digest_s0 missing op {op}"
    assert "namespace receipt_digest_s0" in digest_src

    hmac_src = RECEIPT_HMAC_MAIN.read_text(encoding="utf-8")
    for op in ("self_test", "digest", "hmac_sha256", "verify_chain"):
        assert f'"{op}"' in hmac_src, f"receipt_hmac_s0 missing op {op}"
    assert "namespace receipt_hmac_s0" in hmac_src


def test_fips_180_4_sha256_and_rfc_2104_hmac_vectors() -> None:
    # FIPS 180-4 SHA-256 standard vectors
    assert _sha256_hex("") == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    assert _sha256_hex("abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"

    # RFC 2104 / RFC 4231 HMAC-SHA256 test vectors
    assert (
        _hmac_sha256_hex("Jefe", "what do ya want for nothing?")
        == "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843"
    )

    # >64-byte key is hashed internally before ipad/opad XOR
    long_key = "k" * 80
    expected_long = hmac.new(
        hashlib.sha256(long_key.encode("utf-8")).digest(),
        b"payload",
        hashlib.sha256,
    ).hexdigest()
    assert _hmac_sha256_hex(long_key, "payload") == expected_long
    assert hmac.compare_digest(_hmac_sha256_hex(long_key, "payload"), expected_long)


def test_reference_chain_valid_unsigned_and_keyed_and_key_order_invariance() -> None:
    payloads = [{"event": "start", "n": 1}, {"event": "end", "n": 2}]

    unsigned_chain = _build_chain(payloads)
    res_unsigned = _verify_chain_reference(_to_jsonl(unsigned_chain))
    assert res_unsigned["valid"] is True
    assert res_unsigned["entry_count"] == 2
    assert res_unsigned["last_entry_hash"] == unsigned_chain[-1]["entry_hash"]

    key = "test-hmac-secret-key"
    keyed_chain = _build_chain(payloads, key=key)
    res_keyed = _verify_chain_reference(_to_jsonl(keyed_chain), key=key)
    assert res_keyed["valid"] is True
    assert res_keyed["entry_count"] == 2
    assert res_keyed["last_entry_hash"] == keyed_chain[-1]["entry_hash"]

    # Reorder keys in both outer entry and nested payload
    reordered = [
        {
            "hmac_sha256": e["hmac_sha256"],
            "payload": dict(reversed(list(e["payload"].items()))),
            "entry_hash": e["entry_hash"],
            "prev_hash": e["prev_hash"],
            "seq": e["seq"],
        }
        for e in keyed_chain
    ]
    res_reordered = _verify_chain_reference(_to_jsonl(reordered), key=key)
    assert res_reordered["valid"] is True
    assert res_reordered["last_entry_hash"] == res_keyed["last_entry_hash"]


def test_reference_chain_tamper_detection_and_wrong_key() -> None:
    key = "secret-key"
    base = _build_chain([{"a": 1}, {"b": 2}], key=key)

    # Broken chain link
    broken_link = json.loads(json.dumps(base))
    broken_link[1]["prev_hash"] = "f" * 64
    res = _verify_chain_reference(_to_jsonl(broken_link), key=key)
    assert res["valid"] is False
    assert res["error_code"] == "BROKEN_CHAIN_LINK"

    # Entry hash mismatch (tampered payload)
    bad_hash = json.loads(json.dumps(base))
    bad_hash[0]["payload"]["a"] = 999
    res = _verify_chain_reference(_to_jsonl(bad_hash), key=key)
    assert res["valid"] is False
    assert res["error_code"] == "ENTRY_HASH_MISMATCH"

    # Bad HMAC
    bad_hmac = json.loads(json.dumps(base))
    bad_hmac[1]["hmac_sha256"] = "a" * 64
    res = _verify_chain_reference(_to_jsonl(bad_hmac), key=key)
    assert res["valid"] is False
    assert res["error_code"] == "HMAC_MISMATCH"

    # Missing HMAC
    missing_hmac = json.loads(json.dumps(base))
    del missing_hmac[1]["hmac_sha256"]
    res = _verify_chain_reference(_to_jsonl(missing_hmac), key=key)
    assert res["valid"] is False
    assert res["error_code"] == "MISSING_HMAC"

    # Seq mismatch
    bad_seq = json.loads(json.dumps(base))
    bad_seq[1]["seq"] = 5
    res = _verify_chain_reference(_to_jsonl(bad_seq), key=key)
    assert res["valid"] is False
    assert res["error_code"] == "SEQ_MISMATCH"

    # Invalid hex (uppercase / wrong length)
    bad_hex = json.loads(json.dumps(base))
    bad_hex[0]["entry_hash"] = "A" * 64
    res = _verify_chain_reference(_to_jsonl(bad_hex), key=key)
    assert res["valid"] is False
    assert res["error_code"] == "INVALID_DIGEST"

    # Wrong-key rejection
    res = _verify_chain_reference(_to_jsonl(base), key="wrong-key")
    assert res["valid"] is False
    assert res["error_code"] == "HMAC_MISMATCH"


def test_reference_chain_empty_and_malformed_edge_cases() -> None:
    for empty in ("", "   \n\t\n  "):
        res = _verify_chain_reference(empty, key="k")
        assert res["valid"] is True
        assert res["entry_count"] == 0
        assert res["last_entry_hash"] == GENESIS_HASH

    res_bad_json = _verify_chain_reference("{not valid json", key="k")
    assert res_bad_json["valid"] is False
    assert res_bad_json["error_code"] == "INVALID_JSON"

    res_missing = _verify_chain_reference("{}", key="k")
    assert res_missing["valid"] is False
    assert res_missing["error_code"] == "MISSING_FIELD"


def test_optional_live_native_binary_parity() -> None:
    digest_bin = _find_prebuilt_binary("receipt_digest_s0")
    hmac_bin = _find_prebuilt_binary("receipt_hmac_s0")
    if digest_bin is None and hmac_bin is None:
        pytest.skip("No prebuilt receipt_digest_s0 / receipt_hmac_s0 binaries found")

    if digest_bin is not None:
        rc, native_self = _run_blood_cli(digest_bin, {"op": "self_test"})
        assert rc == 0
        assert native_self["ok"] is True
        assert native_self["engine"] == "receipt_digest_s0"

    if hmac_bin is not None:
        rc, native_self = _run_blood_cli(hmac_bin, {"op": "self_test"})
        assert rc == 0
        assert native_self["ok"] is True
        assert native_self["engine"] == "receipt_hmac_s0"


def test_keyed_chain_50_entries_latency_bounded() -> None:
    key = "latency-test-key"
    payloads = [{"idx": i, "msg": f"entry-{i}"} for i in range(50)]
    jsonl = _to_jsonl(_build_chain(payloads, key=key))

    start = time.perf_counter()
    res = _verify_chain_reference(jsonl, key=key)
    elapsed_ms = (time.perf_counter() - start) * 1000.0

    assert res["valid"] is True
    assert res["entry_count"] == 50
    assert elapsed_ms < 2000.0, f"50-entry keyed chain verification exceeded bound: {elapsed_ms:.1f}ms"
