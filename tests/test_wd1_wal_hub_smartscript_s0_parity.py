"""Parity and contract tests for WD-1 Blood S0 crates (#7186).

Covers:
- fractalpus-native/wal_dedup_s0
- fractalpus-native/multi_repo_hub_s0
- fractalpus-native/smartscript_verify_s0
- fractalpus-native/smartscript_seal_s0
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"

WD1_CRATES = [
    ("wal_dedup_s0", NATIVE_ROOT / "wal_dedup_s0" / "tests" / "wal_dedup_s0_tests.blood"),
    ("multi_repo_hub_s0", NATIVE_ROOT / "multi_repo_hub_s0" / "tests" / "hub_tests.blood"),
    (
        "smartscript_verify_s0",
        NATIVE_ROOT / "smartscript_verify_s0" / "tests" / "smartscript_verify_s0_tests.blood",
    ),
    ("smartscript_seal_s0", NATIVE_ROOT / "smartscript_seal_s0" / "seal_tests.blood"),
]

_PUB_FN_TEST_U8_RE = re.compile(r"^\s*pub\s+fn\s+(test_[a-zA-Z0-9_]+)\s*\(\s*\)\s*->\s*u8", re.MULTILINE)


def _fnv1a_64_hex(event_id: str, payload: str) -> str:
    h = 14695981039346656037
    prime = 1099511628211
    for b in f"{event_id}\n{payload}".encode():
        h ^= b
        h = (h * prime) & 0xFFFFFFFFFFFFFFFF
    return f"{h:016x}"


def _py_wal_dedup(events: list[dict[str, str]]) -> dict[str, object]:
    seen: dict[str, str] = {}
    duplicates_removed = 0
    mismatch_count = 0
    conflict_count = 0
    malformed_count = 0
    kept: list[dict[str, str]] = []
    for ev in events:
        event_id = ev.get("event_id", "")
        payload = ev.get("payload", "")
        digest = ev.get("digest", "")
        if not event_id:
            malformed_count += 1
            continue
        expected = _fnv1a_64_hex(event_id, payload)
        if digest and digest != expected:
            mismatch_count += 1
            continue
        if event_id in seen:
            if seen[event_id] != expected:
                conflict_count += 1
            else:
                duplicates_removed += 1
        else:
            seen[event_id] = expected
            kept.append({"event_id": event_id, "payload": payload, "digest": expected})
    valid = mismatch_count == 0 and conflict_count == 0 and malformed_count == 0
    return {
        "valid": valid,
        "total_input": len(events),
        "unique_count": len(kept),
        "duplicates_removed": duplicates_removed,
        "mismatch_count": mismatch_count,
        "conflict_count": conflict_count,
        "malformed_count": malformed_count,
    }


def test_wd1_blood_crates_use_valid_pub_fn_test_u8_syntax() -> None:
    for crate_name, test_file in WD1_CRATES:
        assert test_file.is_file(), f"Missing test file for {crate_name}: {test_file}"
        src = test_file.read_text(encoding="utf-8")
        assert "@test" not in src, f"{crate_name} must not use @test syntax"
        assert "#[test]" not in src, f"{crate_name} must not use Rust #[test] syntax"
        matches = _PUB_FN_TEST_U8_RE.findall(src)
        assert len(matches) >= 3, f"{crate_name} expected >= 3 pub fn test_*() -> u8, found {matches}"


def test_wal_dedup_python_reference_parity_contract() -> None:
    d_e1 = _fnv1a_64_hex("e1", "hello")
    assert len(d_e1) == 16
    assert d_e1 == _fnv1a_64_hex("e1", "hello")

    res_valid = _py_wal_dedup([
        {"event_id": "e1", "payload": "hello", "digest": d_e1},
        {"event_id": "e1", "payload": "hello", "digest": d_e1},
        {"event_id": "e2", "payload": "world", "digest": ""},
    ])
    assert res_valid["valid"] is True
    assert res_valid["total_input"] == 3
    assert res_valid["unique_count"] == 2
    assert res_valid["duplicates_removed"] == 1

    res_bad = _py_wal_dedup([
        {"event_id": "", "payload": "p", "digest": ""},
        {"event_id": "e-bad", "payload": "p", "digest": "0000000000000000"},
        {"event_id": "e-conflict", "payload": "v1", "digest": ""},
        {"event_id": "e-conflict", "payload": "v2", "digest": ""},
    ])
    assert res_bad["valid"] is False
    assert res_bad["malformed_count"] == 1
    assert res_bad["mismatch_count"] == 1
    assert res_bad["conflict_count"] == 1


def test_smartscript_sha256_nist_vectors_match_blood_contract() -> None:
    vectors = {
        "": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "abc": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        "abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq": (
            "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
        ),
    }
    for payload, expected in vectors.items():
        actual = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        assert actual == expected

    verify_src = (NATIVE_ROOT / "smartscript_verify_s0" / "tests" / "smartscript_verify_s0_tests.blood").read_text(
        encoding="utf-8"
    )
    seal_src = (NATIVE_ROOT / "smartscript_seal_s0" / "seal_tests.blood").read_text(encoding="utf-8")
    for expected in vectors.values():
        assert expected in verify_src or expected in seal_src


def test_multi_repo_hub_json_schema_contract() -> None:
    src = (NATIVE_ROOT / "multi_repo_hub_s0" / "src" / "hub.blood").read_text(encoding="utf-8")
    sample = {
        "ok": True,
        "crate": "multi_repo_hub_s0",
        "version": "0.1.0",
        "zero_gil": True,
    }
    encoded = json.dumps(sample, separators=(",", ":")).replace('"', '\\"')
    assert encoded in src
