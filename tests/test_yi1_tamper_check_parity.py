"""Pure-Blood parity tests for receipt_hmac_s0 tamper_check."""

from __future__ import annotations

import hashlib
import hmac
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BLOOD_LOCATOR = REPO_ROOT / "fractalpus-native" / "toolchain" / "blood_locator.py"
RECEIPT_HMAC_DIR = REPO_ROOT / "fractalpus-native" / "receipt_hmac_s0"


def _locate_blood() -> str | None:
    """Locate the blood executable via blood_locator.py or PATH."""
    if BLOOD_LOCATOR.is_file():
        proc = subprocess.run(
            [sys.executable, "-B", str(BLOOD_LOCATOR), "--json", "--tool", "blood"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            try:
                data = json.loads(proc.stdout.strip())
                candidate = data.get("blood")
                if isinstance(candidate, str) and candidate and Path(candidate).is_file():
                    return candidate
            except json.JSONDecodeError:
                pass
    return shutil.which("blood")


def _hmac_sha256_hex(key: str, payload: str) -> str:
    return hmac.new(key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _flip_nibble(digest: str, index: int) -> str:
    ch = digest[index]
    replacement = f"{int(ch, 16) ^ 1:x}"
    return digest[:index] + replacement + digest[index + 1 :]


def _run_tamper_check(
    blood_bin: str,
    tmp_path: Path,
    request: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    iso_db = tmp_path / "blood_db"
    iso_db.mkdir(parents=True, exist_ok=True)
    input_file = tmp_path / "request.json"
    input_file.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")

    proc = subprocess.run(
        [blood_bin, "--db", str(iso_db), "run", "--", "--input", str(input_file)],
        cwd=str(RECEIPT_HMAC_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    stdout = proc.stdout.strip()
    assert stdout, f"blood returned empty stdout (rc={proc.returncode}, stderr={proc.stderr!r})"
    return proc.returncode, json.loads(stdout.splitlines()[-1])


@pytest.fixture(scope="module")
def blood_bin() -> str:
    located = _locate_blood()
    if not located:
        pytest.skip("blood toolchain is unavailable")
    return located


@pytest.mark.parametrize(
    ("key", "payload"),
    [
        ("ascii-secret-key", "receipt:seq=1:ok"),
        ("clé-unicode-🔑", "données-vérifiées-✓"),
        ("k" * 80, "payload-with-key-longer-than-64-byte-block-size"),
    ],
    ids=["ascii", "unicode", "long_key_gt64"],
)
def test_tamper_check_authentic_receipts(
    blood_bin: str,
    tmp_path: Path,
    key: str,
    payload: str,
) -> None:
    expected = _hmac_sha256_hex(key, payload)
    rc, resp = _run_tamper_check(
        blood_bin,
        tmp_path,
        {"op": "tamper_check", "key": key, "payload": payload, "expected_hmac": expected},
    )
    assert rc == 0
    assert resp["ok"] is True
    assert resp["authentic"] is True
    assert resp["valid"] is True
    assert resp["tamper_detected"] is False
    assert resp["error_code"] == ""
    assert resp["reason"] == "authentic"
    assert resp["engine"] == "receipt_hmac_s0"
    assert resp["backend"] == "native_blood_s0"
    assert resp["used_native"] is True


def test_tamper_check_single_bit_payload_tampering(blood_bin: str, tmp_path: Path) -> None:
    key = "receipt-signing-key"
    original_payload = "amount=100;status=ok"
    expected = _hmac_sha256_hex(key, original_payload)
    tampered_payload = "amount=101;status=ok"

    rc, resp = _run_tamper_check(
        blood_bin,
        tmp_path,
        {"op": "tamper_check", "key": key, "payload": tampered_payload, "expected_hmac": expected},
    )
    assert rc == 1
    assert resp["ok"] is True
    assert resp["authentic"] is False
    assert resp["valid"] is False
    assert resp["tamper_detected"] is True
    assert resp["error_code"] == "HMAC_MISMATCH"
    assert resp["reason"] == "hmac_mismatch"


@pytest.mark.parametrize("nibble_index", [0, 31, 63], ids=["first", "middle", "last"])
def test_tamper_check_single_bit_hmac_tampering(
    blood_bin: str,
    tmp_path: Path,
    nibble_index: int,
) -> None:
    key = "receipt-signing-key"
    payload = "receipt-body-integrity"
    tampered_hmac = _flip_nibble(_hmac_sha256_hex(key, payload), nibble_index)

    rc, resp = _run_tamper_check(
        blood_bin,
        tmp_path,
        {"op": "tamper_check", "key": key, "payload": payload, "expected_hmac": tampered_hmac},
    )
    assert rc == 1
    assert resp["ok"] is True
    assert resp["authentic"] is False
    assert resp["valid"] is False
    assert resp["tamper_detected"] is True
    assert resp["error_code"] == "HMAC_MISMATCH"
    assert resp["reason"] == "hmac_mismatch"


@pytest.mark.parametrize(
    "bad_hmac",
    [
        "not-a-hex-digest",
        "0" * 63,
        "a" * 65,
        "A" * 64,
        "",
    ],
    ids=["non_hex", "short_63", "long_65", "uppercase_64", "empty"],
)
def test_tamper_check_malformed_hmac(
    blood_bin: str,
    tmp_path: Path,
    bad_hmac: str,
) -> None:
    rc, resp = _run_tamper_check(
        blood_bin,
        tmp_path,
        {"op": "tamper_check", "key": "secret", "payload": "data", "expected_hmac": bad_hmac},
    )
    assert rc == 1
    assert resp["ok"] is True
    assert resp["authentic"] is False
    assert resp["valid"] is False
    assert resp["tamper_detected"] is True
    assert resp["error_code"] == "MALFORMED_HMAC"
    assert resp["reason"] == "malformed_hmac"


def test_tamper_check_empty_key(blood_bin: str, tmp_path: Path) -> None:
    expected = _hmac_sha256_hex("", "some-payload")
    rc, resp = _run_tamper_check(
        blood_bin,
        tmp_path,
        {"op": "tamper_check", "key": "", "payload": "some-payload", "expected_hmac": expected},
    )
    assert rc == 1
    assert resp["ok"] is True
    assert resp["authentic"] is False
    assert resp["valid"] is False
    assert resp["tamper_detected"] is True
    assert resp["error_code"] == "EMPTY_KEY"
    assert resp["reason"] == "empty_key"


@pytest.mark.parametrize("fallback_field", ["message", "text"])
def test_tamper_check_payload_fallback_fields(
    blood_bin: str,
    tmp_path: Path,
    fallback_field: str,
) -> None:
    key = "fallback-key"
    body = f"payload-via-{fallback_field}"
    expected = _hmac_sha256_hex(key, body)

    rc, resp = _run_tamper_check(
        blood_bin,
        tmp_path,
        {"op": "tamper_check", "key": key, fallback_field: body, "expected_hmac": expected},
    )
    assert rc == 0
    assert resp["ok"] is True
    assert resp["authentic"] is True
    assert resp["valid"] is True
    assert resp["tamper_detected"] is False
    assert resp["error_code"] == ""
    assert resp["reason"] == "authentic"
