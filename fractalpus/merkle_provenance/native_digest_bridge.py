"""Pure-stdlib bridge to the Pure-Blood S0 ``receipt_digest_s0`` binary.

Provides sub-5ms canonical JSONL receipt hash-chain verification and SHA-256
digesting via the native Blood binary when available, with a deterministic
pure-Python fallback that preserves identical output schema and exit semantics.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

GENESIS_HASH: str = "0" * 64
NODE_DOMAIN_PREFIX: bytes = b"\x01"
ENGINE_NAME: str = "receipt_digest_s0"
NATIVE_BACKEND: str = "native_blood_s0"
PYTHON_BACKEND: str = "python_fallback"

_WIN_CREATE_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _is_valid_sha256_hex(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 64:
        return False
    return all(ch in "0123456789abcdef" for ch in value)


def _hash_node_hex(left_hex: str, right_hex: str) -> str:
    left = bytes.fromhex(left_hex)
    right = bytes.fromhex(right_hex)
    return hashlib.sha256(NODE_DOMAIN_PREFIX + left + right).hexdigest()


def find_native_binary() -> Path | None:
    """Locate the compiled ``receipt_digest_s0`` executable, if installed."""
    exe_name = "receipt_digest_s0.exe" if os.name == "nt" else "receipt_digest_s0"
    env_override = os.environ.get("FRACTALPUS_RECEIPT_DIGEST_BIN", "").strip()
    if env_override:
        candidate = Path(env_override)
        if candidate.is_file():
            return candidate

    repo_root = Path(__file__).resolve().parents[2]
    local_candidates = (
        repo_root / "fractalpus-native" / "receipt_digest_s0" / "build" / exe_name,
        repo_root / "fractalpus-native" / "receipt_digest_s0" / "target" / "release" / exe_name,
        repo_root / "fractalpus-native" / "receipt_digest_s0" / exe_name,
    )
    for candidate in local_candidates:
        if candidate.is_file():
            return candidate

    on_path = shutil.which(exe_name)
    return Path(on_path) if on_path else None


def _invoke_native(payload: dict[str, Any], *, timeout_s: float = 10.0) -> dict[str, Any] | None:
    binary = find_native_binary()
    if binary is None:
        return None
    raw_input = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    try:
        proc = subprocess.run(
            [str(binary)],
            input=raw_input,
            capture_output=True,
            timeout=timeout_s,
            check=False,
            creationflags=_WIN_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    stdout_text = proc.stdout.decode("utf-8", errors="replace").strip()
    if not stdout_text:
        return None
    try:
        decoded = json.loads(stdout_text)
    except json.JSONDecodeError:
        return None
    if not isinstance(decoded, dict) or "ok" not in decoded:
        return None
    return decoded


def digest_text(text: str, *, use_native: bool = True) -> dict[str, Any]:
    """Compute SHA-256 hex digest of UTF-8 *text* using native S0 or fallback."""
    if use_native:
        native_resp = _invoke_native({"op": "digest", "text": text})
        if native_resp is not None and native_resp.get("ok") is True:
            return native_resp
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return {
        "ok": True,
        "sha256": digest,
        "engine": ENGINE_NAME,
        "backend": PYTHON_BACKEND,
        "used_native": False,
    }


def _fail_chain(
    entry_count: int,
    last_entry_hash: str,
    failure_seq: int,
    error_code: str,
    reason: str,
) -> dict[str, Any]:
    return {
        "ok": True,
        "valid": False,
        "entry_count": entry_count,
        "last_entry_hash": last_entry_hash,
        "failure_seq": failure_seq,
        "error_code": error_code,
        "reason": reason,
        "engine": ENGINE_NAME,
        "backend": PYTHON_BACKEND,
        "used_native": False,
    }


def verify_jsonl_chain_python(jsonl: str) -> dict[str, Any]:
    """Pure-Python verifier matching ``receipt_digest_s0`` wire semantics."""
    prev_hash = GENESIS_HASH
    count = 0

    for raw_line in jsonl.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            return _fail_chain(count, prev_hash, count, "INVALID_JSON", "line is not valid JSON")
        if not isinstance(obj, dict):
            return _fail_chain(count, prev_hash, count, "INVALID_JSON", "line is not a JSON object")
        if not obj:
            return _fail_chain(count, prev_hash, count, "MISSING_FIELD", "empty JSON object in chain")
        if "seq" not in obj:
            return _fail_chain(count, prev_hash, count, "MISSING_FIELD", "missing seq field")
        seq = obj["seq"]
        if isinstance(seq, bool) or not isinstance(seq, int):
            return _fail_chain(count, prev_hash, count, "INVALID_JSON", "invalid seq integer")
        if seq != count:
            return _fail_chain(
                count,
                prev_hash,
                count,
                "NON_MONOTONIC_SEQ",
                f"seq mismatch: expected {count}, got {seq}",
            )
        prev_entry_hash = obj.get("prev_entry_hash", "")
        if not _is_valid_sha256_hex(prev_entry_hash):
            return _fail_chain(
                count, prev_hash, count, "INVALID_DIGEST", "invalid prev_entry_hash hex digest"
            )
        if prev_entry_hash != prev_hash:
            return _fail_chain(
                count, prev_hash, count, "BROKEN_CHAIN_LINK", f"hash-chain break at seq {count}"
            )
        leaf_hash = obj.get("leaf_hash", "")
        if not _is_valid_sha256_hex(leaf_hash):
            return _fail_chain(
                count, prev_hash, count, "INVALID_DIGEST", "invalid leaf_hash hex digest"
            )
        entry_hash = obj.get("entry_hash", "")
        if not _is_valid_sha256_hex(entry_hash):
            return _fail_chain(
                count, prev_hash, count, "INVALID_DIGEST", "invalid entry_hash hex digest"
            )
        computed = _hash_node_hex(prev_entry_hash, leaf_hash)
        if computed != entry_hash:
            return _fail_chain(
                count,
                prev_hash,
                count,
                "ENTRY_HASH_MISMATCH",
                f"entry_hash mismatch at seq {count}",
            )
        prev_hash = computed
        count += 1

    return {
        "ok": True,
        "valid": True,
        "entry_count": count,
        "last_entry_hash": prev_hash,
        "failure_seq": -1,
        "error_code": "",
        "reason": "ok (empty ledger)" if count == 0 else "ok",
        "engine": ENGINE_NAME,
        "backend": PYTHON_BACKEND,
        "used_native": False,
    }


def verify_jsonl_chain(jsonl: str, *, use_native: bool = True) -> dict[str, Any]:
    """Verify a canonical JSONL receipt hash chain using native S0 or fallback."""
    if use_native:
        native_resp = _invoke_native({"op": "verify_chain", "jsonl": jsonl})
        if native_resp is not None and native_resp.get("ok") is True:
            return native_resp
    return verify_jsonl_chain_python(jsonl)
