"""Parity and contract tests for YK3 smartscript_seal_s0 seal_expiry_check."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "smartscript_seal_s0"
SEAL_EXPIRY_BLOOD = CRATE_DIR / "seal_expiry_check.blood"
MAIN_BLOOD = CRATE_DIR / "main.blood"
TESTS_BLOOD = CRATE_DIR / "seal_tests.blood"

DEFAULT_SCHEMA = "smartscript.seal.expiry.v1"
ABC_SHA256 = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"

REQUIRED_SYMBOLS = (
    "namespace smartscript_seal_s0",
    "SealExpiryRequest",
    "SealExpiryResponse",
    "check_seal_expiry",
    "make_expiry_error_response",
)

REQUIRED_REASON_CODES = (
    "EMPTY_PAYLOAD",
    "MISSING_DIGEST",
    "MALFORMED_DIGEST",
    "DIGEST_MISMATCH",
    "MISSING_TIMESTAMP",
    "INVALID_WINDOW",
    "TTL_EXCEEDED",
    "NOT_YET_VALID",
    "SEAL_EXPIRED",
    "SEAL_VALID",
)

FORBIDDEN_TOKENS = (
    "std.crypto",
    "std.Unsafe",
    "#[test]",
    "@test",
    "pub mod",
)


def _find_smartscript_seal_s0_binary() -> Path | None:
    binary_names = ("smartscript_seal_s0.exe", "smartscript_seal_s0")
    for name in binary_names:
        direct = CRATE_DIR / name
        if direct.is_file():
            return direct
    search_roots = (
        CRATE_DIR / "target",
        REPO_ROOT / "fractalpus-native" / "target",
        CRATE_DIR / "build",
    )
    for root in search_roots:
        if not root.is_dir():
            continue
        for name in binary_names:
            for candidate in sorted(root.rglob(name)):
                if candidate.is_file():
                    return candidate
    return None


def _is_valid_sha256_hex(value: str) -> bool:
    return len(value) == 64 and all(ch in "0123456789abcdef" for ch in value)


def _ref_check_seal_expiry(req: dict[str, Any]) -> dict[str, Any]:
    """Pure-Python reference implementation of check_seal_expiry policy."""
    schema_version = req["schema_version"] or DEFAULT_SCHEMA
    pack_id = req["pack_id"]
    payload = req["canonical_payload"]
    expected = req["expected_sha256"]
    issued = int(req["issued_at_epoch"])
    expires = int(req["expires_at_epoch"])
    now = int(req["now_epoch"])
    max_skew = int(req["max_skew_secs"])
    max_ttl = int(req["max_ttl_secs"])

    def _resp(
        *,
        ok: bool,
        valid: bool,
        expired: bool,
        tampered: bool,
        remaining_secs: int,
        sha256: str,
        reason_code: str,
    ) -> dict[str, Any]:
        return {
            "schema_version": schema_version,
            "ok": ok,
            "backend": "blood_native",
            "action": "check-expiry",
            "pack_id": pack_id,
            "sha256": sha256,
            "valid": valid,
            "expired": expired,
            "tampered": tampered,
            "remaining_secs": remaining_secs,
            "reason_code": reason_code,
        }

    if not payload:
        return _resp(
            ok=False,
            valid=False,
            expired=False,
            tampered=False,
            remaining_secs=0,
            sha256="",
            reason_code="EMPTY_PAYLOAD",
        )
    if not expected:
        return _resp(
            ok=False,
            valid=False,
            expired=False,
            tampered=True,
            remaining_secs=0,
            sha256="",
            reason_code="MISSING_DIGEST",
        )
    if not _is_valid_sha256_hex(expected):
        return _resp(
            ok=False,
            valid=False,
            expired=False,
            tampered=True,
            remaining_secs=0,
            sha256="",
            reason_code="MALFORMED_DIGEST",
        )

    actual = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    if actual != expected:
        return _resp(
            ok=False,
            valid=False,
            expired=False,
            tampered=True,
            remaining_secs=0,
            sha256=actual,
            reason_code="DIGEST_MISMATCH",
        )
    if expires == 0 or issued == 0:
        return _resp(
            ok=False,
            valid=False,
            expired=False,
            tampered=False,
            remaining_secs=0,
            sha256=actual,
            reason_code="MISSING_TIMESTAMP",
        )
    if expires <= issued:
        return _resp(
            ok=False,
            valid=False,
            expired=False,
            tampered=False,
            remaining_secs=0,
            sha256=actual,
            reason_code="INVALID_WINDOW",
        )
    if max_ttl > 0 and (expires - issued) > max_ttl:
        return _resp(
            ok=False,
            valid=False,
            expired=False,
            tampered=False,
            remaining_secs=0,
            sha256=actual,
            reason_code="TTL_EXCEEDED",
        )
    if issued > now and (issued - now) > max_skew:
        return _resp(
            ok=False,
            valid=False,
            expired=False,
            tampered=False,
            remaining_secs=0,
            sha256=actual,
            reason_code="NOT_YET_VALID",
        )
    if now >= expires:
        return _resp(
            ok=False,
            valid=False,
            expired=True,
            tampered=False,
            remaining_secs=0,
            sha256=actual,
            reason_code="SEAL_EXPIRED",
        )
    return _resp(
        ok=True,
        valid=True,
        expired=False,
        tampered=False,
        remaining_secs=expires - now,
        sha256=actual,
        reason_code="SEAL_VALID",
    )


def _run_expiry_check(
    binary: Path,
    payload: str,
    *,
    command: str = "check-expiry",
    input_file: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    args = [str(binary), command]
    if input_file is not None:
        args.extend(["--input", str(input_file)])
        proc = subprocess.run(
            args,
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
    else:
        proc = subprocess.run(
            args,
            input=payload,
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
    data = json.loads(proc.stdout.strip())
    assert isinstance(data, dict)
    return proc.returncode, data


def test_seal_expiry_root_layout() -> None:
    """Verify seal_expiry_check.blood sits at the crate root, not under src/."""
    assert SEAL_EXPIRY_BLOOD.is_file(), f"Missing {SEAL_EXPIRY_BLOOD}"
    assert not (CRATE_DIR / "src" / "seal_expiry_check.blood").exists()


def test_seal_expiry_source_contract() -> None:
    """Verify required symbols, reason codes, and forbidden constructs."""
    assert SEAL_EXPIRY_BLOOD.is_file(), f"Missing {SEAL_EXPIRY_BLOOD}"
    src = SEAL_EXPIRY_BLOOD.read_text(encoding="utf-8")

    for symbol in REQUIRED_SYMBOLS:
        assert symbol in src, f"Missing symbol declaration: {symbol}"

    for code in REQUIRED_REASON_CODES:
        assert code in src, f"Missing reason code: {code}"

    for token in FORBIDDEN_TOKENS:
        assert token not in src, f"Forbidden token found in {SEAL_EXPIRY_BLOOD}: {token}"


def test_main_blood_expiry_check_wiring_contract() -> None:
    """Verify main.blood wires check-expiry, alias, and CLI error codes."""
    assert MAIN_BLOOD.is_file(), f"Missing {MAIN_BLOOD}"
    src = MAIN_BLOOD.read_text(encoding="utf-8")

    for token in ("check-expiry", "expiry-check", "INVALID_JSON", "IO_ERROR"):
        assert token in src, f"Missing main.blood wiring token: {token}"


def test_seal_tests_blood_expiry_contract() -> None:
    """Verify seal_tests.blood exposes Blood expiry test functions without forbidden attrs."""
    assert TESTS_BLOOD.is_file(), f"Missing {TESTS_BLOOD}"
    src = TESTS_BLOOD.read_text(encoding="utf-8")

    matches = re.findall(r"pub\s+fn\s+test_seal_expiry_[a-zA-Z0-9_]+\s*\(\s*\)\s*->\s*u8", src)
    assert matches, "Expected at least one pub fn test_seal_expiry_*() -> u8 test function"
    assert "#[test]" not in src, "Rust #[test] attribute is forbidden in .blood tests"
    assert "@test" not in src, "@test attribute is forbidden in .blood tests"


def test_seal_expiry_binary_parity(tmp_path: Path) -> None:
    """Compare compiled smartscript_seal_s0 binary against Python SHA-256 reference policy."""
    binary = _find_smartscript_seal_s0_binary()
    if binary is None:
        pytest.skip("Compiled smartscript_seal_s0 binary not found in target/build directories")

    base_req: dict[str, Any] = {
        "schema_version": DEFAULT_SCHEMA,
        "pack_id": "yk3-parity",
        "canonical_payload": "abc",
        "expected_sha256": ABC_SHA256,
        "issued_at_epoch": 1000,
        "expires_at_epoch": 2000,
        "now_epoch": 1250,
        "max_skew_secs": 60,
        "max_ttl_secs": 3600,
    }

    cases: list[tuple[str, dict[str, Any]]] = [
        ("valid", dict(base_req)),
        ("default_schema", {**base_req, "schema_version": ""}),
        ("expired", {**base_req, "now_epoch": 2500}),
        ("boundary_expired", {**base_req, "now_epoch": 2000}),
        (
            "tampered_digest",
            {
                **base_req,
                "expected_sha256": "ca7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            },
        ),
        ("missing_digest", {**base_req, "expected_sha256": ""}),
        ("malformed_digest", {**base_req, "expected_sha256": "not-a-digest"}),
        ("empty_payload", {**base_req, "canonical_payload": ""}),
        ("missing_issued_ts", {**base_req, "issued_at_epoch": 0}),
        ("missing_expires_ts", {**base_req, "expires_at_epoch": 0}),
        ("inverted_window_lt", {**base_req, "issued_at_epoch": 2000, "expires_at_epoch": 1000}),
        ("inverted_window_eq", {**base_req, "issued_at_epoch": 1500, "expires_at_epoch": 1500}),
        ("ttl_exceeded", {**base_req, "expires_at_epoch": 5000, "max_ttl_secs": 3600}),
        ("not_yet_valid", {**base_req, "issued_at_epoch": 1100, "now_epoch": 1000, "max_skew_secs": 60}),
        ("allowed_clock_skew", {**base_req, "issued_at_epoch": 1060, "expires_at_epoch": 2060, "now_epoch": 1000, "max_skew_secs": 60}),
    ]

    for label, req in cases:
        expected = _ref_check_seal_expiry(req)
        rc, actual = _run_expiry_check(binary, json.dumps(req))
        expected_rc = 0 if expected["ok"] else 1
        assert rc == expected_rc, f"{label}: exit code {rc} != {expected_rc}"
        for key, value in expected.items():
            assert actual[key] == value, f"{label}: field {key!r} mismatch: {actual[key]!r} != {value!r}"
        if expected["ok"]:
            assert actual["error"] == "", f"{label}: expected empty error on ok response"

    # Malformed JSON fails closed with INVALID_JSON.
    rc, bad = _run_expiry_check(binary, "{not valid json")
    assert rc == 1
    assert bad["ok"] is False
    assert bad["valid"] is False
    assert bad["reason_code"] == "INVALID_JSON"

    # --input <file> support and expiry-check alias.
    input_file = tmp_path / "expiry_req.json"
    input_file.write_text(json.dumps(base_req), encoding="utf-8")
    expected_valid = _ref_check_seal_expiry(base_req)
    rc, via_file = _run_expiry_check(binary, "", command="expiry-check", input_file=input_file)
    assert rc == 0
    for key, value in expected_valid.items():
        assert via_file[key] == value
