"""Behavioral & falsification tests for EO-2 offline SHA-384/PQC pack lockfile resolver.

Pure Python stdlib + pytest only.
"""

from __future__ import annotations

import hashlib
import json
import socket
from pathlib import Path
from typing import Any

import pytest

from fractalpus.depot.lockfile_resolver import (
    resolve_offline_pqc_pack as depot_resolve_offline_pqc_pack,
)
from fractalpus.security.pqc_crypto import (
    DEFAULT_PQC_ALG,
    ML_DSA_87_ALG,
    generate_keypair,
    register_ml_dsa_87_backend,
    unregister_ml_dsa_87_backend,
)
from fractalpus.smartscripts_cells.pack_lockfile_resolver import (
    PackDigestMismatchError,
    PackLockfileError,
    PackPQCVerificationError,
    PackUnsignedDowngradeError,
    PackUnsupportedAlgorithmError,
    PinnedPackEntry,
    compute_sha384_hex,
    create_pinned_pack_entry,
    load_pack_lockfile,
    resolve_offline_pqc_pack,
)

PACK_URI = "depot://library/offline-demo@1.2.0"
PACK_BYTES = b'{"name":"offline-demo","version":"1.2.0","actions":["noop"]}\n'


@pytest.fixture(scope="module")
def slh_keypair() -> Any:
    """Deterministic SLH-DSA keypair cached per module for fast offline tests."""
    return generate_keypair(
        DEFAULT_PQC_ALG,
        sk_seed=bytes(range(32)),
        sk_prf=bytes(range(32, 64)),
        pk_seed=bytes(range(64, 96)),
    )


@pytest.fixture()
def block_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail immediately if any code attempts outbound socket creation."""

    def _forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Network socket access is forbidden in offline pack resolution")

    monkeypatch.setattr(socket, "create_connection", _forbidden)
    monkeypatch.setattr(socket, "socket", _forbidden)


def _write_pack(cache_dir: Path, payload: bytes = PACK_BYTES) -> Path:
    target = cache_dir / "library" / "offline-demo@1.2.0.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return target


def _write_lockfile(path: Path, entry: PinnedPackEntry) -> Path:
    data = {
        "schema_version": "smartscript.pack_lock.v1",
        "entries": {entry.pack_uri: entry.to_dict()},
    }
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def test_offline_valid_pinned_pack_direct_and_wired(
    tmp_path: Path,
    slh_keypair: Any,
    block_sockets: None,
) -> None:
    cache_dir = tmp_path / "cache"
    pack_path = _write_pack(cache_dir)
    entry = create_pinned_pack_entry(
        PACK_URI,
        PACK_BYTES,
        slh_keypair,
        signer="depot-release-signer",
        deterministic=True,
    )
    lockfile = _write_lockfile(tmp_path / "pack.lock.json", entry)

    loaded = load_pack_lockfile(lockfile)
    assert PACK_URI in loaded

    direct = resolve_offline_pqc_pack(
        PACK_URI,
        cache_dirs=[cache_dir],
        lockfile_path=lockfile,
        trusted_keys={slh_keypair.key_id: slh_keypair.public_key},
    )
    assert direct.verified_sha384 is True
    assert direct.pqc_ok is True
    assert direct.offline is True
    assert direct.sha384 == compute_sha384_hex(PACK_BYTES)
    assert direct.algorithm == DEFAULT_PQC_ALG
    assert direct.key_id == slh_keypair.key_id
    assert direct.signer == "depot-release-signer"
    assert direct.source_path == str(pack_path.resolve())
    assert direct.payload_bytes == PACK_BYTES
    assert direct.to_dict()["payload_size"] == len(PACK_BYTES)

    wired = depot_resolve_offline_pqc_pack(
        PACK_URI,
        cache_dirs=[cache_dir],
        lockfile_entry=entry,
        public_key=slh_keypair.public_key,
    )
    assert wired.verified_sha384 is True
    assert wired.pqc_ok is True
    assert wired.offline is True
    assert wired.sha384 == direct.sha384


def test_one_byte_tamper_fails_closed(
    tmp_path: Path,
    slh_keypair: Any,
    block_sockets: None,
) -> None:
    cache_dir = tmp_path / "cache"
    tampered = bytearray(PACK_BYTES)
    tampered[-2] ^= 0x01
    _write_pack(cache_dir, bytes(tampered))
    entry = create_pinned_pack_entry(PACK_URI, PACK_BYTES, slh_keypair, deterministic=True)

    with pytest.raises(PackDigestMismatchError, match="SHA-384 digest mismatch"):
        resolve_offline_pqc_pack(
            PACK_URI,
            cache_dirs=[cache_dir],
            lockfile_entry=entry,
            public_key=slh_keypair.public_key,
        )


def test_no_fallback_to_unverified_or_alternate_local_copy(
    tmp_path: Path,
    slh_keypair: Any,
    block_sockets: None,
) -> None:
    tampered_cache = tmp_path / "cache-primary"
    valid_cache = tmp_path / "cache-secondary"
    tampered = bytearray(PACK_BYTES)
    tampered[5] ^= 0x01
    _write_pack(tampered_cache, bytes(tampered))
    _write_pack(valid_cache, PACK_BYTES)

    entry = create_pinned_pack_entry(PACK_URI, PACK_BYTES, slh_keypair, deterministic=True)

    with pytest.raises(PackDigestMismatchError, match="SHA-384 digest mismatch"):
        resolve_offline_pqc_pack(
            PACK_URI,
            cache_dirs=[tampered_cache, valid_cache],
            lockfile_entry=entry,
            public_key=slh_keypair.public_key,
        )


def test_missing_or_invalid_pqc_envelope_metadata_fails_closed(
    tmp_path: Path,
    slh_keypair: Any,
    block_sockets: None,
) -> None:
    cache_dir = tmp_path / "cache"
    _write_pack(cache_dir)
    entry = create_pinned_pack_entry(PACK_URI, PACK_BYTES, slh_keypair, deterministic=True)

    # Missing signature field inside envelope
    bad_env = dict(entry.envelope)
    bad_env.pop("signature_b64")
    with pytest.raises(PackPQCVerificationError, match="signature_b64"):
        resolve_offline_pqc_pack(
            PACK_URI,
            cache_dirs=[cache_dir],
            expected_sha384=entry.sha384,
            envelope=bad_env,
            public_key=slh_keypair.public_key,
        )

    # Invalid base64 signature
    corrupt_sig_env = dict(entry.envelope)
    corrupt_sig_env["signature_b64"] = "!!!not-base64!!!"
    with pytest.raises(PackPQCVerificationError, match="base64"):
        resolve_offline_pqc_pack(
            PACK_URI,
            cache_dirs=[cache_dir],
            expected_sha384=entry.sha384,
            envelope=corrupt_sig_env,
            public_key=slh_keypair.public_key,
        )

    # Wrong trusted public key
    wrong_key = generate_keypair(
        DEFAULT_PQC_ALG,
        sk_seed=bytes(range(100, 132)),
        sk_prf=bytes(range(132, 164)),
        pk_seed=bytes(range(164, 196)),
    )
    with pytest.raises(PackPQCVerificationError, match="key ID mismatch"):
        resolve_offline_pqc_pack(
            PACK_URI,
            cache_dirs=[cache_dir],
            lockfile_entry=entry,
            public_key=wrong_key.public_key,
        )


def test_unsupported_and_deprecated_algorithms_fail_closed(
    tmp_path: Path,
    slh_keypair: Any,
    block_sockets: None,
) -> None:
    cache_dir = tmp_path / "cache"
    _write_pack(cache_dir)
    entry = create_pinned_pack_entry(PACK_URI, PACK_BYTES, slh_keypair, deterministic=True)

    for bad_alg in ("rsa-2048", "hmac-sha256", "fake-pqc"):
        bad_env = dict(entry.envelope)
        bad_env["alg"] = bad_alg
        with pytest.raises(PackUnsupportedAlgorithmError):
            resolve_offline_pqc_pack(
                PACK_URI,
                cache_dirs=[cache_dir],
                expected_sha384=entry.sha384,
                envelope=bad_env,
                public_key=slh_keypair.public_key,
            )

    legacy_env = dict(entry.envelope)
    legacy_env["alg"] = "ed25519"
    with pytest.raises(PackUnsignedDowngradeError, match="ed25519"):
        resolve_offline_pqc_pack(
            PACK_URI,
            cache_dirs=[cache_dir],
            expected_sha384=entry.sha384,
            envelope=legacy_env,
            public_key=slh_keypair.public_key,
        )


def test_unsigned_downgrade_attempt_fails_closed(
    tmp_path: Path,
    slh_keypair: Any,
    block_sockets: None,
) -> None:
    cache_dir = tmp_path / "cache"
    _write_pack(cache_dir)
    entry = create_pinned_pack_entry(PACK_URI, PACK_BYTES, slh_keypair, deterministic=True)

    # Explicit None envelope
    with pytest.raises(PackUnsignedDowngradeError, match="Unsigned downgrade"):
        resolve_offline_pqc_pack(
            PACK_URI,
            cache_dirs=[cache_dir],
            expected_sha384=entry.sha384,
            envelope=None,
            public_key=slh_keypair.public_key,
            require_pqc=True,
        )

    # Empty envelope dict overriding signed lockfile entry
    with pytest.raises(PackUnsignedDowngradeError, match="Unsigned downgrade"):
        resolve_offline_pqc_pack(
            PACK_URI,
            cache_dirs=[cache_dir],
            lockfile_entry=entry,
            envelope={},
            public_key=slh_keypair.public_key,
        )

    # Unsigned algorithm string inside envelope
    for unsigned_alg in ("", "none", "unsigned"):
        bad_env = dict(entry.envelope)
        bad_env["alg"] = unsigned_alg
        with pytest.raises(PackUnsignedDowngradeError):
            resolve_offline_pqc_pack(
                PACK_URI,
                cache_dirs=[cache_dir],
                expected_sha384=entry.sha384,
                envelope=bad_env,
                public_key=slh_keypair.public_key,
            )


def test_envelope_payload_binding_mismatch_fails_closed(
    tmp_path: Path,
    slh_keypair: Any,
    block_sockets: None,
) -> None:
    cache_dir = tmp_path / "cache"
    other_payload = b'{"name":"offline-demo","version":"1.2.0","actions":["other"]}\n'
    _write_pack(cache_dir, PACK_BYTES)

    # Envelope signed over other_payload, while SHA-384 matches PACK_BYTES
    other_entry = create_pinned_pack_entry(PACK_URI, other_payload, slh_keypair, deterministic=True)
    with pytest.raises(PackPQCVerificationError, match="Payload SHA-256 mismatch"):
        resolve_offline_pqc_pack(
            PACK_URI,
            cache_dirs=[cache_dir],
            expected_sha384=compute_sha384_hex(PACK_BYTES),
            envelope=other_entry.envelope,
            public_key=slh_keypair.public_key,
        )


def test_algorithm_swap_between_entry_and_envelope_fails_closed(
    tmp_path: Path,
    slh_keypair: Any,
    block_sockets: None,
) -> None:
    cache_dir = tmp_path / "cache"
    _write_pack(cache_dir)
    entry = create_pinned_pack_entry(PACK_URI, PACK_BYTES, slh_keypair, deterministic=True)

    swapped_entry = PinnedPackEntry(
        pack_uri=entry.pack_uri,
        pack_id=entry.pack_id,
        version=entry.version,
        sha384=entry.sha384,
        pqc_alg="slh-dsa-sha2-256f",
        key_id=entry.key_id,
        envelope=entry.envelope,
    )
    with pytest.raises(PackPQCVerificationError, match="algorithm mismatch"):
        resolve_offline_pqc_pack(
            PACK_URI,
            cache_dirs=[cache_dir],
            lockfile_entry=swapped_entry,
            public_key=slh_keypair.public_key,
        )


def test_ml_dsa_87_backend_hook_offline_and_unavailable_fail_closed(
    tmp_path: Path,
    block_sockets: None,
) -> None:
    cache_dir = tmp_path / "cache"
    _write_pack(cache_dir)

    def _keygen() -> tuple[bytes, bytes]:
        sk = b"test-ml-dsa-87-sk-seed"
        pk = hashlib.sha384(b"pk:" + sk).digest()
        return pk, sk

    def _sign(msg: bytes, sk: bytes) -> bytes:
        return hashlib.sha384(sk + b":" + msg).digest()

    def _verify(msg: bytes, sig: bytes, pk: bytes) -> bool:
        expected = hashlib.sha384(b"test-ml-dsa-87-sk-seed:" + msg).digest()
        return sig == expected and pk == hashlib.sha384(b"pk:test-ml-dsa-87-sk-seed").digest()

    register_ml_dsa_87_backend(name="test-mldsa", keygen=_keygen, sign=_sign, verify=_verify)
    try:
        kp = generate_keypair(ML_DSA_87_ALG)
        entry = create_pinned_pack_entry(PACK_URI, PACK_BYTES, kp, alg=ML_DSA_87_ALG)
        receipt = resolve_offline_pqc_pack(
            PACK_URI,
            cache_dirs=[cache_dir],
            lockfile_entry=entry,
            public_key=kp.public_key,
        )
        assert receipt.verified_sha384 is True
        assert receipt.pqc_ok is True
        assert receipt.algorithm == ML_DSA_87_ALG
    finally:
        unregister_ml_dsa_87_backend()

    # With backend unregistered, verification must fail closed.
    with pytest.raises(PackPQCVerificationError, match="BACKEND_UNAVAILABLE"):
        resolve_offline_pqc_pack(
            PACK_URI,
            cache_dirs=[cache_dir],
            lockfile_entry=entry,
            public_key=kp.public_key,
        )


def test_corrupt_lockfile_and_unsafe_uri_fail_closed(tmp_path: Path, block_sockets: None) -> None:
    lockfile = tmp_path / "bad.lock.json"
    lockfile.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(PackLockfileError, match="Corrupt pack lockfile"):
        load_pack_lockfile(lockfile)

    with pytest.raises(PackLockfileError, match="Unsafe version segment"):
        resolve_offline_pqc_pack(
            "depot://library/demo@../escape",
            cache_dirs=[tmp_path],
            expected_sha384=compute_sha384_hex(PACK_BYTES),
            envelope={"alg": DEFAULT_PQC_ALG},
        )
