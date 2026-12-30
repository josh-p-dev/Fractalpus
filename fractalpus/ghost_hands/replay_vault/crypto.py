"""Authenticated local encryption at rest for Ghost Hands Replay Vault.

Pure-Python stdlib implementation (zero third-party dependencies):
- Key derivation: HKDF-SHA256 (RFC 5869) combining per-machine local key
  material stored outside git with machine-local context (zero hardcoded keys,
  zero external network calls).
- Authenticated encryption: Encrypt-then-MAC using SHA-256-CTR + HMAC-SHA256
  with constant-time ``hmac.compare_digest`` verification.
- Any modification to header, version, nonce, AAD, ciphertext, or MAC tag
  raises ``VaultTamperError``.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import platform
import socket
import struct
from pathlib import Path

from fractalpus.ghost_hands.replay_vault.errors import VaultTamperError
from fractalpus.ghost_hands.replay_vault.privacy import validate_vault_path

_MAGIC = b"FPRV"
_VERSION = 1
_ALG_SHA256_CTR_HMAC = 1
_NONCE_LEN = 16
_TAG_LEN = 32
_KEY_LEN = 32
_HEADER_FMT = ">4sBB16sI"  # magic(4), version(1), alg(1), nonce(16), aad_len(4)
_HEADER_LEN = struct.calcsize(_HEADER_FMT)


def _hkdf_extract(salt: bytes, ikm: bytes) -> bytes:
    if not salt:
        salt = b"\x00" * hashlib.sha256().digest_size
    return hmac.new(salt, ikm, hashlib.sha256).digest()


def _hkdf_expand(prk: bytes, info: bytes, length: int) -> bytes:
    hash_len = hashlib.sha256().digest_size
    if length > 255 * hash_len:
        raise ValueError("HKDF output length too large")
    blocks: list[bytes] = []
    prev = b""
    counter = 1
    while sum(len(b) for b in blocks) < length:
        prev = hmac.new(prk, prev + info + bytes([counter]), hashlib.sha256).digest()
        blocks.append(prev)
        counter += 1
    return b"".join(blocks)[:length]


def _machine_salt() -> bytes:
    """Deterministic per-machine local salt (zero network calls)."""
    parts = (
        "fractalpus-replay-vault-v1",
        platform.system(),
        platform.machine(),
        socket.gethostname(),
    )
    return hashlib.sha256("|".join(parts).encode("utf-8")).digest()


def derive_subkeys(master_key: bytes, *, context: str = "frame") -> tuple[bytes, bytes]:
    """Derive independent (enc_key, mac_key) 32-byte subkeys via HKDF-SHA256."""
    if not isinstance(master_key, (bytes, bytearray)) or len(master_key) < 16:
        raise ValueError("master_key must be at least 16 bytes")
    prk = _hkdf_extract(_machine_salt(), bytes(master_key))
    okm = _hkdf_expand(prk, f"fprv:{context}".encode(), _KEY_LEN * 2)
    return okm[:_KEY_LEN], okm[_KEY_LEN:]


def _sha256_ctr_xor(key: bytes, nonce: bytes, data: bytes) -> bytes:
    """Stream-cipher XOR using SHA-256 in counter mode."""
    out = bytearray(len(data))
    block_size = 32
    for counter, offset in enumerate(range(0, len(data), block_size)):
        ks = hashlib.sha256(key + nonce + struct.pack(">Q", counter)).digest()
        chunk = data[offset : offset + block_size]
        for i, b in enumerate(chunk):
            out[offset + i] = b ^ ks[i]
    return bytes(out)


def encrypt_envelope(
    plaintext: bytes,
    *,
    master_key: bytes,
    aad: bytes = b"",
    context: str = "frame",
    nonce: bytes | None = None,
) -> bytes:
    """Encrypt ``plaintext`` with authenticated Encrypt-then-MAC envelope."""
    enc_key, mac_key = derive_subkeys(master_key, context=context)
    iv = os.urandom(_NONCE_LEN) if nonce is None else bytes(nonce)
    if len(iv) != _NONCE_LEN:
        raise ValueError(f"nonce must be {_NONCE_LEN} bytes")

    header = struct.pack(_HEADER_FMT, _MAGIC, _VERSION, _ALG_SHA256_CTR_HMAC, iv, len(aad))
    ciphertext = _sha256_ctr_xor(enc_key, iv, plaintext)
    mac_input = header + aad + ciphertext
    tag = hmac.new(mac_key, mac_input, hashlib.sha256).digest()
    return mac_input + tag


def decrypt_envelope(
    blob: bytes,
    *,
    master_key: bytes,
    expected_aad: bytes | None = None,
    context: str = "frame",
) -> bytes:
    """Verify and decrypt an authenticated envelope; raise ``VaultTamperError`` on any tamper."""
    if not isinstance(blob, (bytes, bytearray)):
        raise VaultTamperError("Encrypted vault payload is not bytes")
    raw = bytes(blob)
    if len(raw) < _HEADER_LEN + _TAG_LEN:
        raise VaultTamperError("Encrypted vault payload is truncated")

    magic, version, alg, iv, aad_len = struct.unpack(_HEADER_FMT, raw[:_HEADER_LEN])
    if magic != _MAGIC:
        raise VaultTamperError("Invalid vault envelope magic header")
    if version != _VERSION:
        raise VaultTamperError(f"Unsupported vault envelope version: {version}")
    if alg != _ALG_SHA256_CTR_HMAC:
        raise VaultTamperError(f"Unsupported vault cipher algorithm: {alg}")

    body_end = len(raw) - _TAG_LEN
    aad_start = _HEADER_LEN
    aad_end = aad_start + aad_len
    if aad_end > body_end:
        raise VaultTamperError("Corrupted vault envelope AAD length")

    aad = raw[aad_start:aad_end]
    ciphertext = raw[aad_end:body_end]
    tag = raw[body_end:]

    enc_key, mac_key = derive_subkeys(master_key, context=context)
    expected_tag = hmac.new(mac_key, raw[:body_end], hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise VaultTamperError("Vault envelope authentication tag mismatch (tamper detected)")

    if expected_aad is not None and not hmac.compare_digest(aad, expected_aad):
        raise VaultTamperError("Vault envelope AAD mismatch (frame/context substitution detected)")

    return _sha256_ctr_xor(enc_key, iv, ciphertext)


class VaultKeyManager:
    """Manages per-machine local master key material outside git."""

    def __init__(self, key_path: str | Path) -> None:
        self.key_path = validate_vault_path(key_path)

    def load_or_create_key(self) -> bytes:
        """Load existing 32-byte local key or generate and persist a new one."""
        if self.key_path.exists():
            data = self.key_path.read_bytes()
            if len(data) != _KEY_LEN:
                raise VaultTamperError(
                    f"Vault key file has invalid length ({len(data)} bytes): {self.key_path}"
                )
            return data

        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        key = os.urandom(_KEY_LEN)
        tmp_path = self.key_path.with_suffix(self.key_path.suffix + ".tmp")
        tmp_path.write_bytes(key)
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, self.key_path)
        return key


__all__ = [
    "VaultKeyManager",
    "decrypt_envelope",
    "derive_subkeys",
    "encrypt_envelope",
]
