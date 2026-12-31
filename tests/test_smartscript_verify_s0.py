"""Behavioral tests for PB-3 native SmartScript v2 SHA-256 verifier (smartscript_verify_s0)."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

from fractalpus.smartscripts.native_verify_bridge import (
    SMARTSCRIPT_VERIFY_S0_DISABLE_ENV,
    canonicalize_smartscript_v2_pack,
    resolve_smartscript_verify_s0_binary,
    verify_smartscript_v2_file,
    verify_smartscript_v2_pack,
)
from fractalpus.smartscripts.pack_loader import (
    discover_declarative_packs,
    load_declarative_pack,
    load_verified_declarative_pack,
    seal_pack_manifest,
    verify_pack_manifest,
)


def _sample_v2_pack() -> dict[str, object]:
    return {
        "schema_version": "smartscript.v2",
        "id": "pb3.verify.demo",
        "version": 1,
        "steps": [
            {"id": "step_1", "kind": "callable", "target": "echo", "params": {"text": "alpha"}},
            {"id": "step_2", "kind": "callable", "target": "echo", "params": {"text": "beta"}},
        ],
    }


def _digest_of(pack: dict[str, object]) -> str:
    return hashlib.sha256(canonicalize_smartscript_v2_pack(pack).encode("utf-8")).hexdigest()


def test_canonicalize_excludes_seal_fields_and_is_deterministic() -> None:
    base = _sample_v2_pack()
    with_seals = {**base, "seal_sha256": "a" * 64, "sha256": "b" * 64}
    canon_a = canonicalize_smartscript_v2_pack(base)
    canon_b = canonicalize_smartscript_v2_pack(with_seals)
    assert canon_a == canon_b
    assert '"seal_sha256"' not in canon_a
    assert '"sha256"' not in canon_a


def test_verify_valid_v2_pack_and_embedded_seal_python_fallback() -> None:
    pack = _sample_v2_pack()
    expected = _digest_of(pack)

    res = verify_smartscript_v2_pack(pack, expected_sha256=expected, prefer_native=False)
    assert res["ok"] is True
    assert res["verified"] is True
    assert res["backend"] == "python_fallback"
    assert res["used_native"] is False
    assert res["reason"] == "verified"
    assert res["pack_id"] == "pb3.verify.demo"
    assert res["expected_sha256"] == expected
    assert res["actual_sha256"] == expected
    assert res["schema_errors"] == []
    assert isinstance(res["elapsed_ms"], float)

    embedded = {**pack, "seal_sha256": expected}
    res_embedded = verify_smartscript_v2_pack(embedded, prefer_native=False)
    assert res_embedded["ok"] is True
    assert res_embedded["verified"] is True
    assert res_embedded["actual_sha256"] == expected


def test_verify_rejects_tampered_step_and_field() -> None:
    pack = _sample_v2_pack()
    expected = _digest_of(pack)

    tampered = copy.deepcopy(pack)
    tampered["steps"][0]["params"]["text"] = "TAMPERED"  # type: ignore[index]

    res = verify_smartscript_v2_pack(tampered, expected_sha256=expected, prefer_native=False)
    assert res["ok"] is False
    assert res["verified"] is False
    assert res["reason"] == "SHA256_MISMATCH"
    assert res["expected_sha256"] == expected
    assert res["actual_sha256"] != expected
    assert len(res["actual_sha256"]) == 64


def test_verify_rejects_schema_invalid_and_non_mapping() -> None:
    good_digest = _digest_of(_sample_v2_pack())

    # Wrong schema_version
    bad_schema = _sample_v2_pack()
    bad_schema["schema_version"] = "smartscript.v1"
    res_schema = verify_smartscript_v2_pack(
        bad_schema, expected_sha256=good_digest, prefer_native=False
    )
    assert res_schema["ok"] is False
    assert res_schema["verified"] is False
    assert res_schema["reason"] == "SCHEMA_INVALID"
    assert res_schema["schema_errors"]

    # Missing identifier
    no_id = _sample_v2_pack()
    del no_id["id"]
    res_no_id = verify_smartscript_v2_pack(no_id, expected_sha256=good_digest, prefer_native=False)
    assert res_no_id["ok"] is False
    assert res_no_id["reason"] == "SCHEMA_INVALID"

    # Empty steps and no nodes
    empty_steps = _sample_v2_pack()
    empty_steps["steps"] = []
    res_empty = verify_smartscript_v2_pack(
        empty_steps, expected_sha256=good_digest, prefer_native=False
    )
    assert res_empty["ok"] is False
    assert res_empty["reason"] == "SCHEMA_INVALID"

    # Non-mapping input fails closed with INVALID_JSON
    res_non_map = verify_smartscript_v2_pack(
        ["not", "a", "dict"],  # type: ignore[arg-type]
        expected_sha256=good_digest,
        prefer_native=False,
    )
    assert res_non_map["ok"] is False
    assert res_non_map["verified"] is False
    assert res_non_map["reason"] == "INVALID_JSON"


def test_verify_rejects_missing_and_malformed_digests() -> None:
    pack = _sample_v2_pack()

    res_missing = verify_smartscript_v2_pack(pack, expected_sha256=None, prefer_native=False)
    assert res_missing["ok"] is False
    assert res_missing["verified"] is False
    assert res_missing["reason"] == "MISSING_DIGEST"

    res_empty = verify_smartscript_v2_pack(pack, expected_sha256="", prefer_native=False)
    assert res_empty["ok"] is False
    assert res_empty["reason"] == "MISSING_DIGEST"

    for bad_digest in ("deadbeef", "g" * 64, _digest_of(pack).upper()):
        res_bad = verify_smartscript_v2_pack(
            pack, expected_sha256=bad_digest, prefer_native=False
        )
        assert res_bad["ok"] is False
        assert res_bad["verified"] is False
        assert res_bad["reason"] == "MALFORMED_DIGEST"


def test_verify_file_bom_and_malformed_json(tmp_path: Path) -> None:
    pack = _sample_v2_pack()
    expected = _digest_of(pack)

    # BOM-prefixed UTF-8 valid JSON file
    bom_file = tmp_path / "bom_pack.smartscript.json"
    bom_file.write_bytes(b"\xef\xbb\xbf" + json.dumps(pack).encode("utf-8"))
    res_bom = verify_smartscript_v2_file(
        bom_file, expected_sha256=expected, prefer_native=False
    )
    assert res_bom["ok"] is True
    assert res_bom["verified"] is True
    assert res_bom["actual_sha256"] == expected

    # Malformed JSON file fails closed
    bad_json = tmp_path / "broken.smartscript.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    res_bad = verify_smartscript_v2_file(bad_json, expected_sha256=expected, prefer_native=False)
    assert res_bad["ok"] is False
    assert res_bad["verified"] is False
    assert res_bad["reason"] == "INVALID_JSON"

    # Non-object JSON file fails closed
    array_json = tmp_path / "array.smartscript.json"
    array_json.write_text("[1, 2, 3]", encoding="utf-8")
    res_arr = verify_smartscript_v2_file(array_json, expected_sha256=expected, prefer_native=False)
    assert res_arr["ok"] is False
    assert res_arr["verified"] is False
    assert res_arr["reason"] == "INVALID_JSON"

    # Missing file fails closed
    res_missing = verify_smartscript_v2_file(
        tmp_path / "does_not_exist.json", expected_sha256=expected, prefer_native=False
    )
    assert res_missing["ok"] is False
    assert res_missing["verified"] is False
    assert res_missing["reason"] == "INVALID_JSON"


def test_verify_pack_manifest_live_wiring_and_legacy_envelope() -> None:
    pack = _sample_v2_pack()
    expected = _digest_of(pack)

    ok_res = verify_pack_manifest(pack, expected_sha256=expected, prefer_native=False)
    assert ok_res["ok"] is True
    assert ok_res["verified"] is True
    assert ok_res["action"] == "verify"
    assert ok_res["sha256"] == expected
    assert ok_res["error_code"] == ""

    tampered = copy.deepcopy(pack)
    tampered["version"] = 99
    bad_res = verify_pack_manifest(tampered, expected_sha256=expected, prefer_native=False)
    assert bad_res["ok"] is False
    assert bad_res["verified"] is False
    assert bad_res["error_code"] == "DIGEST_MISMATCH"
    assert bad_res["sha256"] != expected


def test_real_repo_declarative_packs_seal_and_verify() -> None:
    discovered = discover_declarative_packs()
    assert discovered
    sample_ids = sorted(discovered)[:3]
    for pack_id in sample_ids:
        manifest = load_declarative_pack(pack_id)
        sealed = seal_pack_manifest(manifest, prefer_native=False)
        loaded = load_verified_declarative_pack(
            pack_id,
            expected_sha256=sealed["sha256"],
            prefer_native=False,
        )
        assert loaded == manifest


def test_disable_env_forces_python_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SMARTSCRIPT_VERIFY_S0_DISABLE_ENV, "1")
    pack = _sample_v2_pack()
    expected = _digest_of(pack)
    res = verify_smartscript_v2_pack(pack, expected_sha256=expected, prefer_native=True)
    assert res["ok"] is True
    assert res["backend"] == "python_fallback"
    assert res["used_native"] is False
    assert res["fallback_reason"] == "native_disabled"


def test_native_binary_parity_when_available() -> None:
    binary = resolve_smartscript_verify_s0_binary()
    if binary is None:
        pytest.skip("smartscript_verify_s0 native binary not built yet")

    pack = _sample_v2_pack()
    expected = _digest_of(pack)

    py_ok = verify_smartscript_v2_pack(pack, expected_sha256=expected, prefer_native=False)
    nat_ok = verify_smartscript_v2_pack(
        pack, expected_sha256=expected, prefer_native=True, native_bin=binary
    )
    assert nat_ok["ok"] is True
    assert nat_ok["verified"] is True
    assert nat_ok["used_native"] is True
    assert nat_ok["backend"] == "blood_s0"
    assert nat_ok["actual_sha256"] == py_ok["actual_sha256"]
    assert nat_ok["reason"] == py_ok["reason"]

    tampered = copy.deepcopy(pack)
    tampered["steps"][0]["params"]["text"] = "DRIFT"  # type: ignore[index]
    py_bad = verify_smartscript_v2_pack(tampered, expected_sha256=expected, prefer_native=False)
    nat_bad = verify_smartscript_v2_pack(
        tampered, expected_sha256=expected, prefer_native=True, native_bin=binary
    )
    assert nat_bad["ok"] is False
    assert nat_bad["verified"] is False
    assert nat_bad["used_native"] is True
    assert nat_bad["reason"] == py_bad["reason"] == "SHA256_MISMATCH"
    assert nat_bad["actual_sha256"] == py_bad["actual_sha256"]
