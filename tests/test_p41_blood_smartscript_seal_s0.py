"""Behavioral tests for SmartScript System-0 sealing, verification, and replay envelopes."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from fractalpus.smartscripts.pack_loader import (
    canonicalize_pack_payload,
    discover_declarative_packs,
    dispatch_replay_envelope,
    load_declarative_pack,
    load_verified_declarative_pack,
    resolve_seal_s0_binary,
    seal_pack_manifest,
    verify_pack_manifest,
)
from fractalpus.smartscripts.runtime import SmartScriptRuntime


def _sample_manifest() -> dict[str, object]:
    return {
        "schema_version": "smartscript.v2",
        "id": "demo.seal.pack",
        "version": 1,
        "steps": [
            {"id": "step_a", "kind": "callable", "target": "echo", "params": {"msg": "hello"}},
            {"id": "step_b", "kind": "callable", "target": "echo", "params": {"msg": "world"}},
        ],
    }


def test_canonicalize_pack_payload_strips_seal_fields_and_is_order_independent() -> None:
    manifest_a = {
        "id": "order.test",
        "b": 2,
        "a": 1,
        "seal_sha256": "0" * 64,
        "sha256": "f" * 64,
    }
    manifest_b = {
        "a": 1,
        "b": 2,
        "id": "order.test",
    }
    canon_a = canonicalize_pack_payload(manifest_a)
    canon_b = canonicalize_pack_payload(manifest_b)
    assert canon_a == canon_b
    assert "seal_sha256" not in canon_a
    assert '"sha256"' not in canon_a


def test_seal_and_verify_roundtrip_python_fallback() -> None:
    manifest = _sample_manifest()
    sealed = seal_pack_manifest(manifest, prefer_native=False)
    assert sealed["ok"] is True
    assert sealed["verified"] is True
    assert sealed["backend"] == "python_fallback"
    assert sealed["action"] == "seal"
    assert sealed["pack_id"] == "demo.seal.pack"
    assert len(sealed["sha256"]) == 64

    verified = verify_pack_manifest(
        manifest,
        expected_sha256=sealed["sha256"],
        prefer_native=False,
    )
    assert verified["ok"] is True
    assert verified["verified"] is True
    assert verified["sha256"] == sealed["sha256"]
    assert verified["error_code"] == ""

    # Embedded seal_sha256 is stripped during canonicalization and verifies cleanly
    embedded = {**manifest, "seal_sha256": sealed["sha256"]}
    verified_embedded = verify_pack_manifest(embedded, prefer_native=False)
    assert verified_embedded["ok"] is True
    assert verified_embedded["verified"] is True


def test_verify_fail_closed_on_tamper_missing_and_malformed_digests() -> None:
    manifest = _sample_manifest()
    sealed = seal_pack_manifest(manifest, prefer_native=False)
    good_digest = sealed["sha256"]

    # Bit-flip in payload
    tampered = copy.deepcopy(manifest)
    tampered["version"] = 2
    res_tampered = verify_pack_manifest(tampered, expected_sha256=good_digest, prefer_native=False)
    assert res_tampered["ok"] is False
    assert res_tampered["verified"] is False
    assert res_tampered["error_code"] == "DIGEST_MISMATCH"

    # Bit-flip in expected digest
    flipped_char = "0" if good_digest[0] != "0" else "1"
    flipped_digest = flipped_char + good_digest[1:]
    res_flip = verify_pack_manifest(manifest, expected_sha256=flipped_digest, prefer_native=False)
    assert res_flip["ok"] is False
    assert res_flip["verified"] is False
    assert res_flip["error_code"] == "DIGEST_MISMATCH"

    # Missing digest (None and empty string)
    res_none = verify_pack_manifest(manifest, expected_sha256=None, prefer_native=False)
    assert res_none["ok"] is False
    assert res_none["verified"] is False
    assert res_none["error_code"] == "MISSING_DIGEST"

    res_empty = verify_pack_manifest(manifest, expected_sha256="", prefer_native=False)
    assert res_empty["ok"] is False
    assert res_empty["verified"] is False
    assert res_empty["error_code"] == "MISSING_DIGEST"

    # Malformed digests: short, non-hex, uppercase
    for bad_digest in ("abcd1234", "z" * 64, good_digest.upper()):
        res_bad = verify_pack_manifest(manifest, expected_sha256=bad_digest, prefer_native=False)
        assert res_bad["ok"] is False
        assert res_bad["verified"] is False
        assert res_bad["error_code"] == "MALFORMED_DIGEST"


def test_dispatch_replay_envelope_deterministic_and_fail_closed() -> None:
    manifest = _sample_manifest()
    sealed = seal_pack_manifest(manifest, prefer_native=False)
    digest = sealed["sha256"]

    env_1 = dispatch_replay_envelope(
        manifest,
        expected_sha256=digest,
        replay_nonce="nonce-42",
        prefer_native=False,
    )
    env_2 = dispatch_replay_envelope(
        manifest,
        expected_sha256=digest,
        replay_nonce="nonce-42",
        prefer_native=False,
    )
    env_3 = dispatch_replay_envelope(
        manifest,
        expected_sha256=digest,
        replay_nonce="nonce-99",
        prefer_native=False,
    )

    assert env_1["ok"] is True
    assert env_1["verified"] is True
    assert env_1["action"] == "replay"
    assert len(env_1["replay_digest"]) == 64
    assert env_1["replay_digest"] == env_2["replay_digest"]
    assert env_1["replay_digest"] != env_3["replay_digest"]

    # Tampered payload must fail closed and emit empty replay_digest
    tampered = copy.deepcopy(manifest)
    tampered["version"] = 999
    env_tampered = dispatch_replay_envelope(
        tampered,
        expected_sha256=digest,
        replay_nonce="nonce-42",
        prefer_native=False,
    )
    assert env_tampered["ok"] is False
    assert env_tampered["verified"] is False
    assert env_tampered["error_code"] == "DIGEST_MISMATCH"
    assert env_tampered["replay_digest"] == ""


def test_runtime_seal_verify_and_replay_methods(tmp_path: Path) -> None:
    runtime = SmartScriptRuntime(store_dir=tmp_path / "store", prefer_native=False)
    manifest = _sample_manifest()

    sealed = runtime.seal_pack(manifest)
    assert sealed["ok"] is True
    assert sealed["backend"] == "python_fallback"

    verified = runtime.verify_pack(manifest, expected_sha256=sealed["sha256"])
    assert verified["ok"] is True
    assert verified["verified"] is True

    replayed = runtime.dispatch_replay_envelope(
        manifest,
        expected_sha256=sealed["sha256"],
        replay_nonce="rt-nonce-1",
    )
    assert replayed["ok"] is True
    assert replayed["verified"] is True
    assert len(replayed["replay_digest"]) == 64


def test_load_verified_declarative_pack_real_discovered_pack() -> None:
    discovered = discover_declarative_packs()
    assert discovered, "Expected at least one declarative SmartScript pack in repo"
    pack_id = min(discovered)
    raw_manifest = load_declarative_pack(pack_id)
    sealed = seal_pack_manifest(raw_manifest, prefer_native=False)

    loaded = load_verified_declarative_pack(
        pack_id,
        expected_sha256=sealed["sha256"],
        prefer_native=False,
    )
    assert loaded == raw_manifest

    with pytest.raises(ValueError, match="failed seal verification"):
        load_verified_declarative_pack(
            pack_id,
            expected_sha256="0" * 64,
            prefer_native=False,
        )


def test_graceful_python_fallback_when_native_binary_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_SMARTSCRIPT_SEAL_S0_BIN", raising=False)
    missing_bin = tmp_path / "does_not_exist_seal_s0"
    manifest = _sample_manifest()

    # Passing a nonexistent explicit binary while also checking prefer_native=False fallback
    sealed = seal_pack_manifest(manifest, prefer_native=False, native_bin=missing_bin)
    assert sealed["ok"] is True
    assert sealed["backend"] == "python_fallback"


def test_native_binary_parity_when_available() -> None:
    binary = resolve_seal_s0_binary()
    if binary is None:
        pytest.skip("smartscript_seal_s0 native binary not built in this environment")

    manifest = _sample_manifest()
    py_seal = seal_pack_manifest(manifest, prefer_native=False)
    native_seal = seal_pack_manifest(manifest, prefer_native=True, native_bin=binary)
    assert native_seal["ok"] is True
    assert native_seal["sha256"] == py_seal["sha256"]

    native_verify = verify_pack_manifest(
        manifest,
        expected_sha256=native_seal["sha256"],
        prefer_native=True,
        native_bin=binary,
    )
    assert native_verify["ok"] is True
    assert native_verify["verified"] is True

    py_replay = dispatch_replay_envelope(
        manifest,
        expected_sha256=py_seal["sha256"],
        replay_nonce="parity-nonce",
        prefer_native=False,
    )
    native_replay = dispatch_replay_envelope(
        manifest,
        expected_sha256=native_seal["sha256"],
        replay_nonce="parity-nonce",
        prefer_native=True,
        native_bin=binary,
    )
    assert native_replay["ok"] is True
    assert native_replay["replay_digest"] == py_replay["replay_digest"]
