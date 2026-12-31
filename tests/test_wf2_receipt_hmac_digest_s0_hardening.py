"""Parity tests for Pure-Blood S0 receipt_hmac_s0 and receipt_digest_s0 crates."""

from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_DIR = REPO_ROOT / "fractalpus-native"
DIGEST_BIN = NATIVE_DIR / "receipt_digest_s0" / "target" / "release" / "receipt_digest_s0.exe"
HMAC_BIN = NATIVE_DIR / "receipt_hmac_s0" / "target" / "release" / "receipt_hmac_s0.exe"
GENESIS = "0" * 64


def _run_json(binary: Path, payload: dict[str, object]) -> tuple[int, dict[str, object]]:
    proc = subprocess.run(
        [str(binary)],
        input=json.dumps(payload),
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert proc.stdout.strip(), f"empty stdout from {binary} (stderr={proc.stderr!r})"
    return proc.returncode, json.loads(proc.stdout)


def _node_hash(left_hex: str, right_hex: str) -> str:
    return hashlib.sha256(b"\x01" + bytes.fromhex(left_hex) + bytes.fromhex(right_hex)).hexdigest()


@pytest.mark.parametrize(
    "text",
    [
        "",
        "abc",
        "héllo 世界 🚀",
        "a" * 55,
        "a" * 56,
        "a" * 63,
        "a" * 64,
        "a" * 65,
        "a" * 119,
        "a" * 120,
        "a" * 128,
    ],
)
def test_receipt_digest_s0_sha256_parity(text: str) -> None:
    if not DIGEST_BIN.is_file():
        pytest.skip(f"native binary not built: {DIGEST_BIN.name}")
    code, resp = _run_json(DIGEST_BIN, {"op": "digest", "text": text})
    assert code == 0
    assert resp["ok"] is True
    assert resp["sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.mark.parametrize(
    ("key", "message"),
    [
        ("", ""),
        ("key", "The quick brown fox jumps over the lazy dog"),
        ("ключ-🔑", "héllo 世界 🚀"),
        ("k" * 32, "a" * 55),
        ("k" * 32, "a" * 56),
        ("k" * 32, "a" * 64),
        ("k" * 32, "a" * 65),
        ("k" * 32, "a" * 120),
        ("k" * 63, ""),
        ("k" * 64, "a" * 64),
        ("k" * 65, "a" * 64),
        ("k" * 128, "a" * 64),
    ],
)
def test_receipt_hmac_s0_hmac_parity(key: str, message: str) -> None:
    if not HMAC_BIN.is_file():
        pytest.skip(f"native binary not built: {HMAC_BIN.name}")
    code, resp = _run_json(HMAC_BIN, {"op": "hmac", "key": key, "message": message})
    assert code == 0
    assert resp["ok"] is True
    expected = hmac.new(key.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()
    assert resp["hmac_sha256"] == expected


def test_receipt_hmac_s0_verify_chain_tamper_and_wrong_key() -> None:
    if not HMAC_BIN.is_file():
        pytest.skip(f"native binary not built: {HMAC_BIN.name}")
    key = "parity-key"
    leaf0 = hashlib.sha256(b"leaf0").hexdigest()
    e0 = _node_hash(GENESIS, leaf0)
    mac0 = hmac.new(key.encode("utf-8"), e0.encode("utf-8"), hashlib.sha256).hexdigest()
    line0 = json.dumps(
        {
            "seq": 0,
            "prev_entry_hash": GENESIS,
            "leaf_hash": leaf0,
            "entry_hash": e0,
            "hmac_sha256": mac0,
        },
        separators=(",", ":"),
    )

    code_ok, resp_ok = _run_json(HMAC_BIN, {"op": "verify_chain", "key": key, "jsonl": line0 + "\n"})
    assert code_ok == 0
    assert resp_ok["valid"] is True
    assert resp_ok["entry_count"] == 1

    code_wrong, resp_wrong = _run_json(
        HMAC_BIN, {"op": "verify_chain", "key": "wrong-key", "jsonl": line0 + "\n"}
    )
    assert code_wrong != 0
    assert resp_wrong["valid"] is False
    assert resp_wrong["error_code"] == "HMAC_MISMATCH"

    flipped = ("0" if mac0[-1] != "0" else "1")
    tampered_mac = mac0[:-1] + flipped
    tampered_line = line0.replace(mac0, tampered_mac)
    code_tamper, resp_tamper = _run_json(
        HMAC_BIN, {"op": "verify_chain", "key": key, "jsonl": tampered_line + "\n"}
    )
    assert code_tamper != 0
    assert resp_tamper["valid"] is False
    assert resp_tamper["error_code"] == "HMAC_MISMATCH"
