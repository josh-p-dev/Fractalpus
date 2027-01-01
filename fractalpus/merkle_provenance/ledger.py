"""Zero-Trust Cryptographic Action-Provenance Merkle Ledger (SLSA-for-Agents).

Implements an append-only, tamper-evident SHA-256 hash chain combined with an
RFC 6962 domain-separated binary Merkle Tree, compact O(log N) inclusion and
consistency proofs, optional HMAC-SHA256 checkpoint signing, and SLSA-style
provenance attestation bundles.

Pure Python standard library only.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.jev_receipts import ReceiptPrivacyError, validate_receipt_privacy
from fractalpus.security.cnsa2_digest import (
    DEFAULT_DIGEST_ALG,
    empty_tree_root_for_alg,
    genesis_hash_for_alg,
    hash_raw_bytes,
    infer_digest_alg_from_hex,
    is_valid_digest_hex,
    normalize_digest_alg,
)

APPEND_ENTRY_EVENT = "provenance.ledger.append_entry"

LEAF_DOMAIN_PREFIX: bytes = b"\x00"
NODE_DOMAIN_PREFIX: bytes = b"\x01"
GENESIS_HASH: str = "0" * 64
EMPTY_TREE_ROOT: str = hashlib.sha256(b"").hexdigest()
CNSA2_GENESIS_HASH: str = genesis_hash_for_alg("sha384")
CNSA2_EMPTY_TREE_ROOT: str = empty_tree_root_for_alg("sha384")

SCHEMA_VERSION: str = "1.0"
SLSA_PREDICATE_TYPE: str = "https://fractalpus.dev/slsa-agent-provenance/v1"

VALID_ACTION_TYPES: frozenset[str] = frozenset(
    {
        "tool_call",
        "jev_receipt",
        "git_commit",
        "test_verdict",
        "pr_merge",
        "pr_gate_receipt",
        "s0_cutover_proof",
        "release_train_artifact",
        "custom",
    }
)

_EXTRA_SECRET_KEYS: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
        "secret",
        "secret_key",
        "private_key",
        "password",
        "passwd",
        "pwd",
        "client_secret",
        "signing_key",
        "session_token",
    }
)

_SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bs" + r"k-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh" + r"[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAK" + r"IA[0-9A-Z]{16}\b"),
    re.compile("---" + "--BE" + "GIN " + r"[A-Z0-9 ]*" + "PRIV" + "ATE " + "KEY" + "---" + "--"),
)

_PLACEHOLDER_USERS: frozenset[str] = frozenset(
    {
        "user",
        "username",
        "name",
        "you",
        "your-user",
        "your_user",
        "yourname",
        "runner",
        "runneradmin",
    }
)


def _is_placeholder_user(username: str) -> bool:
    stripped = username.rstrip(".,;:!?)")
    if stripped.startswith("<") and stripped.endswith(">") and len(stripped) > 2:
        return True
    return stripped.strip("<>").lower() in _PLACEHOLDER_USERS


# Patterns assembled via runtime string concatenation so public hygiene scans stay clean.
_PRIVACY_RAIL_CAPTURE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "capture_filename",
        re.compile(r"\.gh-" + "cap" + r"ture\.[a-z0-9]{2,5}\b", re.IGNORECASE),
    ),
    (
        "ops_captures_path",
        re.compile(r"\.o" + r"ps[/\\]cap" + r"tures(?:[/\\]|$)", re.IGNORECASE),
    ),
)

_PRIVACY_RAIL_USER_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "windows_user_path",
        re.compile(
            r"[A-Za-z]:(?:\\{1,2}|/)" + "Us" + r"ers(?:\\{1,2}|/)([A-Za-z0-9._<>-]+)",
            re.IGNORECASE,
        ),
    ),
    (
        "macos_user_path",
        re.compile(r"(?<![A-Za-z0-9_.-])" + "/Us" + r"ers/([A-Za-z0-9._<>-]+)"),
    ),
    (
        "linux_home_path",
        re.compile(r"(?<![A-Za-z0-9_.-])" + "/ho" + r"me/([A-Za-z0-9._<>-]+)"),
    ),
)

_PRIVACY_RAIL_UNC_PATH_RE: re.Pattern[str] = re.compile(
    r"(?<![A-Za-z0-9:])" + r"\\{2}" + r"[A-Za-z0-9._-]+" + r"\\" + r"[A-Za-z0-9._$-]+"
)

_PRIVACY_RAIL_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "api_key",
        re.compile(r"\bs" + r"k-(?:proj-|live-|test-)?[A-Za-z0-9_-]{16,}\b"),
    ),
    (
        "github_token",
        re.compile(
            r"\b(?:"
            + "gh" + "p|"
            + "gh" + "o|"
            + "gh" + "u|"
            + "gh" + "s|"
            + "gh" + "r"
            + r")_[A-Za-z0-9]{20,}\b"
        ),
    ),
    (
        "github_pat",
        re.compile(r"\bgit" + "hub_" + r"pat_[A-Za-z0-9_]{20,}\b"),
    ),
    (
        "aws_access_key",
        re.compile(r"\bAK" + r"IA[0-9A-Z]{16}\b"),
    ),
    (
        "google_api_key",
        re.compile(r"\bAI" + r"za[0-9A-Za-z_-]{30,}\b"),
    ),
    (
        "private_key_header",
        re.compile(
            "---" + "--BE" + "GIN " + r"[A-Z0-9 ]*" + "PRIV" + "ATE " + "KEY" + "---" + "--"
        ),
    ),
    (
        "bearer_credential",
        re.compile(r"\bBea" + r"rer\s+[A-Za-z0-9\-._~+/]{12,}=*", re.IGNORECASE),
    ),
)

_HOOK_REDACT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]{12,}=*", re.IGNORECASE),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9\-_]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z\-_]{30,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{16,}\b"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]{32,}"),
    re.compile(r"\biVBORw0KGgo[A-Za-z0-9+/=]{40,}"),
    re.compile(r"/9j/4AAQSkZJRg[A-Za-z0-9+/=]{40,}"),
)


def _redact_hook_text(text: str) -> str:
    """Redact secrets from hook text using sanitize_public_text when available."""
    if not text:
        return ""
    try:
        from fractalpus.stigmergic_board import sanitize_public_text  # type: ignore[attr-defined]

        return str(sanitize_public_text(text))
    except (ImportError, AttributeError, TypeError, ValueError):
        redacted = text
        for pat in _HOOK_REDACT_PATTERNS:
            redacted = pat.sub("[REDACTED]", redacted)
        return redacted


def canonical_json_bytes(obj: Any) -> bytes:
    """Serialize *obj* to deterministic canonical UTF-8 JSON bytes."""
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def hash_leaf_bytes(data: bytes, digest_alg: str = DEFAULT_DIGEST_ALG) -> bytes:
    """RFC 6962 §2.1 domain-separated leaf hash: H(0x00 || data)."""
    return hash_raw_bytes(LEAF_DOMAIN_PREFIX + data, alg=digest_alg)


def hash_node_bytes(
    left: bytes, right: bytes, digest_alg: str = DEFAULT_DIGEST_ALG
) -> bytes:
    """RFC 6962 §2.1 domain-separated internal node hash: H(0x01 || left || right)."""
    return hash_raw_bytes(NODE_DOMAIN_PREFIX + left + right, alg=digest_alg)


def hash_leaf(entry_core: Mapping[str, Any], digest_alg: str = DEFAULT_DIGEST_ALG) -> str:
    """Return hex-encoded RFC 6962 leaf hash of canonical *entry_core*."""
    return hash_leaf_bytes(canonical_json_bytes(entry_core), digest_alg=digest_alg).hex()


def hash_node(
    left_hex: str, right_hex: str, digest_alg: str = DEFAULT_DIGEST_ALG
) -> str:
    """Return hex-encoded RFC 6962 internal node hash of two child hashes."""
    return hash_node_bytes(
        bytes.fromhex(left_hex), bytes.fromhex(right_hex), digest_alg=digest_alg
    ).hex()


def compute_entry_hash(
    prev_entry_hash: str, leaf_hash: str, digest_alg: str = DEFAULT_DIGEST_ALG
) -> str:
    """Bind *prev_entry_hash* and *leaf_hash* into the append-only hash chain."""
    return hash_node(prev_entry_hash, leaf_hash, digest_alg=digest_alg)


def largest_power_of_two_less_than(n: int) -> int:
    """Return largest power of two strictly less than *n* (for n >= 2)."""
    if n < 2:
        raise ValueError(f"n must be >= 2, got {n}")
    return 1 << ((n - 1).bit_length() - 1)


def compute_merkle_root(
    leaf_hashes: Sequence[str], digest_alg: str = DEFAULT_DIGEST_ALG
) -> str:
    """Compute the RFC 6962 Merkle Tree Hash (MTH) over *leaf_hashes*."""
    alg = normalize_digest_alg(digest_alg)
    n = len(leaf_hashes)
    if n == 0:
        return empty_tree_root_for_alg(alg)
    if n == 1:
        return leaf_hashes[0]
    k = largest_power_of_two_less_than(n)
    left_root = compute_merkle_root(leaf_hashes[:k], digest_alg=alg)
    right_root = compute_merkle_root(leaf_hashes[k:], digest_alg=alg)
    return hash_node(left_root, right_root, digest_alg=alg)


class MerkleFrontier:
    """Streaming O(log N)-memory RFC 6962 Merkle Tree Hash accumulator.

    Maintains a stack of complete power-of-two subtree peaks ordered by
    strictly decreasing height. Producing the root is mathematically identical
    to ``compute_merkle_root(all_leaves)`` without retaining all leaves in RAM.
    """

    __slots__ = ("_digest_alg", "_peaks", "_size")

    def __init__(self, digest_alg: str = DEFAULT_DIGEST_ALG) -> None:
        self._digest_alg: str = normalize_digest_alg(digest_alg)
        self._peaks: list[tuple[int, str]] = []
        self._size: int = 0

    @property
    def digest_alg(self) -> str:
        return self._digest_alg

    @property
    def size(self) -> int:
        return self._size

    def append(self, leaf_hash: str) -> str:
        """Append *leaf_hash* and return the updated RFC 6962 Merkle root."""
        level = 0
        current = leaf_hash
        while self._peaks and self._peaks[-1][0] == level:
            _, left_hash = self._peaks.pop()
            current = hash_node(left_hash, current, digest_alg=self._digest_alg)
            level += 1
        self._peaks.append((level, current))
        self._size += 1
        return self.root()

    def root(self) -> str:
        """Return the current RFC 6962 Merkle root in O(log N) time."""
        if not self._peaks:
            return empty_tree_root_for_alg(self._digest_alg)
        acc = self._peaks[-1][1]
        for _, peak_hash in reversed(self._peaks[:-1]):
            acc = hash_node(peak_hash, acc, digest_alg=self._digest_alg)
        return acc


def _check_extra_secrets(value: Any, path: str) -> None:
    if isinstance(value, (bytes, bytearray)):
        raise ReceiptPrivacyError(f"Raw binary value forbidden in payload at {path}")
    if isinstance(value, str):
        for pat in _SECRET_VALUE_PATTERNS:
            if pat.search(value):
                raise ReceiptPrivacyError(
                    f"Secret/credential pattern forbidden in payload at {path}"
                )
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            key_str = str(k)
            child_path = f"{path}.{key_str}"
            if key_str.lower() in _EXTRA_SECRET_KEYS:
                raise ReceiptPrivacyError(
                    f"Forbidden secret key {key_str!r} in payload at {child_path}"
                )
            _check_extra_secrets(v, child_path)
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        for idx, item in enumerate(value):
            _check_extra_secrets(item, f"{path}[{idx}]")


def _scan_privacy_string(text: str, path: str, violations: list[str]) -> None:
    for rule, pat in _PRIVACY_RAIL_CAPTURE_PATTERNS:
        if pat.search(text):
            violations.append(f"Hard privacy rail violation ({rule}) at {path}")
    for rule, pat in _PRIVACY_RAIL_USER_PATH_PATTERNS:
        for match in pat.finditer(text):
            if not _is_placeholder_user(match.group(1)):
                violations.append(f"Hard privacy rail violation ({rule}) at {path}")
                break
    if _PRIVACY_RAIL_UNC_PATH_RE.search(text):
        violations.append(f"Hard privacy rail violation (unc_path) at {path}")
    for rule, pat in _PRIVACY_RAIL_SECRET_PATTERNS:
        if pat.search(text):
            violations.append(f"Hard privacy rail violation ({rule}) at {path}")


def _scan_privacy_value(value: Any, path: str, violations: list[str]) -> None:
    if isinstance(value, (bytes, bytearray)):
        violations.append(f"Hard privacy rail violation (raw_binary) at {path}")
        return
    if isinstance(value, str):
        _scan_privacy_string(value, path, violations)
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            key_str = str(k)
            child_path = f"{path}.{key_str}"
            _scan_privacy_string(key_str, f"{child_path}<key>", violations)
            _scan_privacy_value(v, child_path, violations)
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        for idx, item in enumerate(value):
            _scan_privacy_value(item, f"{path}[{idx}]", violations)


def scan_hard_privacy_rail(payload: Any) -> tuple[str, ...]:
    """Recursively scan *payload* for Hard Privacy Rail violations.

    Returns a tuple of violation descriptions (empty tuple iff clean).
    """
    violations: list[str] = []
    _scan_privacy_value(payload, "$", violations)
    return tuple(violations)


def validate_provenance_payload(payload: Mapping[str, Any]) -> None:
    """Fail-closed privacy and secret guard for provenance payloads."""
    validate_receipt_privacy(payload)
    _check_extra_secrets(payload, "$")
    violations = scan_hard_privacy_rail(payload)
    if violations:
        raise ReceiptPrivacyError("; ".join(violations))


def _require_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string, got {type(value).__name__}")
    return value


def _require_nonneg_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an integer, got {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{field_name} must be non-negative, got {value}")
    return value


def _require_digest_hex(
    value: Any, field_name: str, digest_alg: str | None = None
) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string, got {type(value).__name__}")
    if not is_valid_digest_hex(value, alg=digest_alg):
        if digest_alg is not None:
            raise ValueError(
                f"{field_name} must be valid {digest_alg} hexadecimal, got length {len(value)}"
            )
        raise ValueError(
            f"{field_name} must be a valid sha256/sha384/sha512 hex digest, got length {len(value)}"
        )
    return value


def _require_sha256_hex(value: Any, field_name: str) -> str:
    return _require_digest_hex(value, field_name, digest_alg="sha256")


def _infer_or_normalize_alg(data: Mapping[str, Any], hex_field: str) -> str:
    raw_alg = data.get("digest_alg")
    if raw_alg is not None:
        return normalize_digest_alg(str(raw_alg))
    raw_hex = data.get(hex_field)
    if isinstance(raw_hex, str) and is_valid_digest_hex(raw_hex):
        return infer_digest_alg_from_hex(raw_hex)
    return "sha256"


@dataclass(frozen=True)
class LedgerEntry:
    """A single cryptographically chained action-provenance record."""

    seq: int
    timestamp_utc: str
    action_type: str
    actor: str
    payload: dict[str, Any]
    prev_entry_hash: str
    leaf_hash: str
    entry_hash: str
    merkle_root: str
    digest_alg: str = DEFAULT_DIGEST_ALG

    def core_dict(self) -> dict[str, Any]:
        """Return the canonical pre-hash core fields bound by leaf_hash."""
        return {
            "seq": self.seq,
            "timestamp_utc": self.timestamp_utc,
            "action_type": self.action_type,
            "actor": self.actor,
            "payload": self.payload,
            "prev_entry_hash": self.prev_entry_hash,
        }

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LedgerEntry:
        if not isinstance(data, Mapping):
            raise TypeError(f"Expected mapping for LedgerEntry, got {type(data).__name__}")
        raw_payload = data["payload"]
        if not isinstance(raw_payload, Mapping):
            raise TypeError(f"payload must be a mapping, got {type(raw_payload).__name__}")
        digest_alg = _infer_or_normalize_alg(data, "merkle_root")
        return cls(
            seq=_require_nonneg_int(data["seq"], "seq"),
            timestamp_utc=_require_str(data["timestamp_utc"], "timestamp_utc"),
            action_type=_require_str(data["action_type"], "action_type"),
            actor=_require_str(data["actor"], "actor"),
            payload=dict(raw_payload),
            prev_entry_hash=_require_digest_hex(
                data["prev_entry_hash"], "prev_entry_hash", digest_alg
            ),
            leaf_hash=_require_digest_hex(data["leaf_hash"], "leaf_hash", digest_alg),
            entry_hash=_require_digest_hex(data["entry_hash"], "entry_hash", digest_alg),
            merkle_root=_require_digest_hex(data["merkle_root"], "merkle_root", digest_alg),
            digest_alg=digest_alg,
        )


@dataclass(frozen=True)
class InclusionProof:
    """Compact O(log N) RFC 6962 Merkle inclusion proof for a single entry."""

    seq: int
    tree_size: int
    leaf_hash: str
    merkle_root: str
    siblings: tuple[tuple[str, str], ...]
    digest_alg: str = DEFAULT_DIGEST_ALG

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "tree_size": self.tree_size,
            "leaf_hash": self.leaf_hash,
            "merkle_root": self.merkle_root,
            "siblings": [[side, h] for side, h in self.siblings],
            "digest_alg": self.digest_alg,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> InclusionProof:
        if not isinstance(data, Mapping):
            raise TypeError(f"Expected mapping for InclusionProof, got {type(data).__name__}")
        digest_alg = _infer_or_normalize_alg(data, "merkle_root")
        raw_siblings = data.get("siblings", [])
        if not isinstance(raw_siblings, (list, tuple)):
            raise TypeError(
                f"siblings must be a list or tuple, got {type(raw_siblings).__name__}"
            )
        siblings_list: list[tuple[str, str]] = []
        for idx, pair in enumerate(raw_siblings):
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                raise ValueError(f"siblings[{idx}] must be a 2-element list or tuple")
            side = pair[0]
            if side not in ("left", "right"):
                raise ValueError(f"siblings[{idx}][0] must be 'left' or 'right', got {side!r}")
            digest = _require_digest_hex(pair[1], f"siblings[{idx}][1]", digest_alg)
            siblings_list.append((side, digest))
        return cls(
            seq=_require_nonneg_int(data["seq"], "seq"),
            tree_size=_require_nonneg_int(data["tree_size"], "tree_size"),
            leaf_hash=_require_digest_hex(data["leaf_hash"], "leaf_hash", digest_alg),
            merkle_root=_require_digest_hex(data["merkle_root"], "merkle_root", digest_alg),
            siblings=tuple(siblings_list),
            digest_alg=digest_alg,
        )


@dataclass(frozen=True)
class ConsistencyProof:
    """RFC 6962 §2.1.2 append-only consistency proof between two tree sizes."""

    old_size: int
    new_size: int
    old_root: str
    new_root: str
    proof_hashes: tuple[str, ...]
    digest_alg: str = DEFAULT_DIGEST_ALG

    def to_dict(self) -> dict[str, Any]:
        return {
            "old_size": self.old_size,
            "new_size": self.new_size,
            "old_root": self.old_root,
            "new_root": self.new_root,
            "proof_hashes": list(self.proof_hashes),
            "digest_alg": self.digest_alg,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ConsistencyProof:
        if not isinstance(data, Mapping):
            raise TypeError(f"Expected mapping for ConsistencyProof, got {type(data).__name__}")
        digest_alg = _infer_or_normalize_alg(data, "new_root")
        raw_hashes = data.get("proof_hashes", [])
        if not isinstance(raw_hashes, (list, tuple)):
            raise TypeError(
                f"proof_hashes must be a list or tuple, got {type(raw_hashes).__name__}"
            )
        proof_hashes = tuple(
            _require_digest_hex(h, f"proof_hashes[{idx}]", digest_alg)
            for idx, h in enumerate(raw_hashes)
        )
        return cls(
            old_size=_require_nonneg_int(data["old_size"], "old_size"),
            new_size=_require_nonneg_int(data["new_size"], "new_size"),
            old_root=_require_digest_hex(data["old_root"], "old_root", digest_alg),
            new_root=_require_digest_hex(data["new_root"], "new_root", digest_alg),
            proof_hashes=proof_hashes,
            digest_alg=digest_alg,
        )


@dataclass(frozen=True)
class ChainCheckpoint:
    """Immutable snapshot of ledger chain state for incremental verification."""

    tree_size: int
    merkle_root: str
    last_entry_hash: str
    byte_offset: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ChainCheckpoint:
        if not isinstance(data, Mapping):
            raise TypeError(f"Expected mapping for ChainCheckpoint, got {type(data).__name__}")
        return cls(
            tree_size=_require_nonneg_int(data["tree_size"], "tree_size"),
            merkle_root=_require_digest_hex(data["merkle_root"], "merkle_root"),
            last_entry_hash=_require_digest_hex(data["last_entry_hash"], "last_entry_hash"),
            byte_offset=_require_nonneg_int(data["byte_offset"], "byte_offset"),
        )


@dataclass(frozen=True)
class CheckpointSignature:
    """Optional HMAC-SHA256 signature over a ledger checkpoint."""

    tree_size: int
    merkle_root: str
    last_entry_hash: str
    signed_at_utc: str
    algorithm: str
    signature_hex: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ReleaseMerkleBundle:
    """Self-contained RFC 6962 release attestation Merkle bundle."""

    schema_version: str
    leaf_order: tuple[str, ...]
    leaves: dict[str, dict[str, Any]]
    leaf_hashes: dict[str, str]
    inclusion_proofs: dict[str, InclusionProof]
    tree_size: int
    merkle_root: str
    digest_alg: str = DEFAULT_DIGEST_ALG

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "leaf_order": list(self.leaf_order),
            "leaves": {name: dict(self.leaves[name]) for name in self.leaf_order},
            "leaf_hashes": {name: self.leaf_hashes[name] for name in self.leaf_order},
            "inclusion_proofs": {
                name: self.inclusion_proofs[name].to_dict() for name in self.leaf_order
            },
            "tree_size": self.tree_size,
            "merkle_root": self.merkle_root,
            "digest_alg": self.digest_alg,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReleaseMerkleBundle:
        if not isinstance(data, Mapping):
            raise TypeError(f"Expected mapping for ReleaseMerkleBundle, got {type(data).__name__}")
        digest_alg = _infer_or_normalize_alg(data, "merkle_root")
        raw_order = data.get("leaf_order")
        if not isinstance(raw_order, (list, tuple)):
            raise TypeError("leaf_order must be a list or tuple of strings")
        leaf_order = tuple(str(name) for name in raw_order)

        raw_leaves = data.get("leaves")
        if not isinstance(raw_leaves, Mapping):
            raise TypeError("leaves must be a mapping")
        leaves: dict[str, dict[str, Any]] = {}
        for k, v in raw_leaves.items():
            if not isinstance(v, Mapping):
                raise TypeError(f"leaf payload for {k!r} must be a mapping")
            leaves[str(k)] = dict(v)

        raw_leaf_hashes = data.get("leaf_hashes")
        if not isinstance(raw_leaf_hashes, Mapping):
            raise TypeError("leaf_hashes must be a mapping")
        leaf_hashes = {str(k): str(v) for k, v in raw_leaf_hashes.items()}

        raw_proofs = data.get("inclusion_proofs")
        if not isinstance(raw_proofs, Mapping):
            raise TypeError("inclusion_proofs must be a mapping")
        inclusion_proofs: dict[str, InclusionProof] = {}
        for k, v in raw_proofs.items():
            if isinstance(v, InclusionProof):
                inclusion_proofs[str(k)] = v
            elif isinstance(v, Mapping):
                inclusion_proofs[str(k)] = InclusionProof.from_dict(v)
            else:
                raise TypeError(f"inclusion_proof for {k!r} must be an InclusionProof or mapping")

        raw_tree_size = data["tree_size"]
        if isinstance(raw_tree_size, bool) or not isinstance(raw_tree_size, int):
            raise TypeError("tree_size must be an integer")

        return cls(
            schema_version=str(data["schema_version"]),
            leaf_order=leaf_order,
            leaves=leaves,
            leaf_hashes=leaf_hashes,
            inclusion_proofs=inclusion_proofs,
            tree_size=raw_tree_size,
            merkle_root=str(data["merkle_root"]),
            digest_alg=digest_alg,
        )


def build_release_merkle_tree(
    leaves: Mapping[str, Mapping[str, Any]],
    *,
    digest_alg: str = DEFAULT_DIGEST_ALG,
) -> ReleaseMerkleBundle:
    """Build an RFC 6962 release Merkle bundle over named leaf mappings.

    Fails closed on empty/non-mapping inputs and Hard Privacy Rail violations.
    """
    alg = normalize_digest_alg(digest_alg)
    if not isinstance(leaves, Mapping) or not leaves:
        raise ValueError("leaves must be a non-empty mapping")

    clean_leaves: dict[str, dict[str, Any]] = {}
    for raw_name, raw_payload in leaves.items():
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValueError(f"Invalid leaf name: {raw_name!r}")
        if not isinstance(raw_payload, Mapping):
            raise TypeError(
                f"Leaf payload for {raw_name!r} must be a mapping, got {type(raw_payload).__name__}"
            )
        name_violations = scan_hard_privacy_rail(raw_name)
        if name_violations:
            raise ReceiptPrivacyError("; ".join(name_violations))
        payload_dict = dict(raw_payload)
        validate_provenance_payload(payload_dict)
        clean_leaves[raw_name] = payload_dict

    leaf_order = tuple(sorted(clean_leaves.keys()))
    leaf_hashes: dict[str, str] = {}
    ordered_hashes: list[str] = []
    for name in leaf_order:
        digest = hash_leaf({"name": name, "payload": clean_leaves[name]}, digest_alg=alg)
        leaf_hashes[name] = digest
        ordered_hashes.append(digest)

    merkle_root = compute_merkle_root(ordered_hashes, digest_alg=alg)
    tree_size = len(leaf_order)
    inclusion_proofs: dict[str, InclusionProof] = {}
    for seq, name in enumerate(leaf_order):
        siblings = tuple(_inclusion_siblings(seq, ordered_hashes, digest_alg=alg))
        inclusion_proofs[name] = InclusionProof(
            seq=seq,
            tree_size=tree_size,
            leaf_hash=ordered_hashes[seq],
            merkle_root=merkle_root,
            siblings=siblings,
            digest_alg=alg,
        )

    return ReleaseMerkleBundle(
        schema_version=SCHEMA_VERSION,
        leaf_order=leaf_order,
        leaves=clean_leaves,
        leaf_hashes=leaf_hashes,
        inclusion_proofs=inclusion_proofs,
        tree_size=tree_size,
        merkle_root=merkle_root,
        digest_alg=alg,
    )


def _inclusion_siblings(
    seq: int, leaf_hashes: Sequence[str], *, digest_alg: str = DEFAULT_DIGEST_ALG
) -> list[tuple[str, str]]:
    n = len(leaf_hashes)
    if n <= 1:
        return []
    k = largest_power_of_two_less_than(n)
    if seq < k:
        path = _inclusion_siblings(seq, leaf_hashes[:k], digest_alg=digest_alg)
        path.append(("right", compute_merkle_root(leaf_hashes[k:], digest_alg=digest_alg)))
        return path
    path = _inclusion_siblings(seq - k, leaf_hashes[k:], digest_alg=digest_alg)
    path.append(("left", compute_merkle_root(leaf_hashes[:k], digest_alg=digest_alg)))
    return path


def _consistency_subproof(
    m: int,
    leaf_hashes: Sequence[str],
    start_from_old_root: bool,
    *,
    digest_alg: str = DEFAULT_DIGEST_ALG,
) -> list[str]:
    n = len(leaf_hashes)
    if m == n:
        if start_from_old_root:
            return []
        return [compute_merkle_root(leaf_hashes, digest_alg=digest_alg)]
    k = largest_power_of_two_less_than(n)
    if m <= k:
        proof = _consistency_subproof(
            m, leaf_hashes[:k], start_from_old_root, digest_alg=digest_alg
        )
        proof.append(compute_merkle_root(leaf_hashes[k:], digest_alg=digest_alg))
        return proof
    proof = _consistency_subproof(m - k, leaf_hashes[k:], False, digest_alg=digest_alg)
    proof.append(compute_merkle_root(leaf_hashes[:k], digest_alg=digest_alg))
    return proof


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@contextmanager
def _cross_process_lock(lock_path: Path, timeout_s: float = 10.0) -> Iterator[None]:
    """Acquire an OS-level exclusive lock on *lock_path* across processes."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    deadline = time.monotonic() + timeout_s
    acquired = False
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out acquiring ledger lock {lock_path.name} after {timeout_s}s"
                    )
                time.sleep(0.01)
        yield
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def record_provenance_decision(
    organ: str,
    *,
    surface: str,
    event: str,
    consumer: str,
    before: str,
    after: str | None,
    ops_dir: Path | None = None,
    **evidence: Any,
) -> dict[str, Any] | None:
    """Record an observed transition. No decision means invocation only."""
    from fractalpus.effective_work import (
        DECISION_CONTRACT_SCHEMA,
        DECISION_EFFECT_SCHEMA,
    )
    from fractalpus.octopus_ledger import record_organ_activation

    contract = {
        "schema_version": DECISION_CONTRACT_SCHEMA,
        "producer_id": organ,
        "consumer_id": consumer,
        "activation_mechanism": event,
        "default_on": True,
    }
    effect = None
    if after is not None and before != after:
        effect = {
            "schema_version": DECISION_EFFECT_SCHEMA,
            "consumer_id": consumer,
            "behavioral_delta": {"before": before, "after": after},
        }
    return record_organ_activation(
        organ,
        phase=surface,
        ops_dir=ops_dir,
        invoked=True,
        effective=effect is not None,
        decision_contract=contract,
        decision_effect=effect,
        detail={"surface": surface, "event": event, **evidence},
    )


def _append_entry(path: Path, entry: LedgerEntry, *, fsync: bool) -> None:
    """Commit a complete entry while the caller holds the provenance lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = canonical_json_bytes(entry.to_dict()).decode("utf-8") + "\n"
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
        fh.flush()
        if fsync:
            os.fsync(fh.fileno())


def _record_append(path: Path, entry: LedgerEntry, *, consumer: str) -> None:
    # Hook callers resolve their own workspace, which can differ from cwd.
    ops_dir = path.parent if path.parent.name == ".ops" else None
    if os.environ.get("FRACTALPUS_OPS_DIR"):
        ops_dir = None
    from fractalpus.octopus_ledger import resolve_ledger_path

    if resolve_ledger_path(ops_dir) == path.absolute():
        return  # Never interleave capability records with the hash chain.
    record_provenance_decision(
        __name__,
        surface="post_tool_use",
        event=APPEND_ENTRY_EVENT,
        consumer=consumer,
        before=entry.prev_entry_hash,
        after=entry.entry_hash,
        ops_dir=ops_dir,
        merkle_root=entry.merkle_root,
        seq=entry.seq,
    )


def _idempotent_lock_path(path: Path | str) -> Path:
    """Return a sidecar `.lock` path without ever double-appending `.lock`."""
    target = Path(path)
    if target.name.lower().endswith(".lock"):
        return target
    return target.with_suffix(target.suffix + ".lock")


class MerkleProvenanceLedger:
    """Append-only tamper-evident JSONL action-provenance Merkle ledger."""

    def __init__(
        self, ledger_path: Path | str, digest_alg: str = DEFAULT_DIGEST_ALG
    ) -> None:
        self.path = Path(ledger_path)
        self._lock_path = _idempotent_lock_path(self.path)
        self._digest_alg: str = normalize_digest_alg(digest_alg)

    def _resolve_digest_alg(self, existing: Sequence[LedgerEntry]) -> str:
        if existing:
            return existing[0].digest_alg
        return self._digest_alg

    @property
    def digest_alg(self) -> str:
        return self._digest_alg

    def read_entries(self) -> list[LedgerEntry]:
        """Read all entries currently stored in the JSONL ledger."""
        if not self.path.exists():
            return []
        entries: list[LedgerEntry] = []
        raw_text = self.path.read_text(encoding="utf-8")
        for line_no, line in enumerate(raw_text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Corrupt JSON on line {line_no} of {self.path.name}: {exc}"
                ) from exc
            entries.append(LedgerEntry.from_dict(obj))
        return entries

    def merkle_root(self) -> str:
        """Return the current Merkle root of the ledger."""
        entries = self.read_entries()
        alg = self._resolve_digest_alg(entries)
        if not entries:
            return empty_tree_root_for_alg(alg)
        return compute_merkle_root([e.leaf_hash for e in entries], digest_alg=alg)

    def record_action(
        self,
        action_type: str,
        actor: str,
        payload: Mapping[str, Any],
        *,
        timestamp_utc: str | None = None,
        fsync: bool = True,
    ) -> LedgerEntry:
        """Append a cryptographically bound action record to the JSONL ledger."""
        if action_type not in VALID_ACTION_TYPES:
            raise ValueError(
                f"Invalid action_type {action_type!r}; expected one of {sorted(VALID_ACTION_TYPES)}"
            )
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("actor must be a non-empty string")
        if not isinstance(payload, Mapping):
            raise TypeError(f"payload must be a mapping, got {type(payload).__name__}")

        payload_dict = dict(payload)
        validate_provenance_payload(payload_dict)
        ts = timestamp_utc or _utc_now_iso()

        with _cross_process_lock(self._lock_path):
            existing = self.read_entries()
            alg = self._resolve_digest_alg(existing)
            seq = len(existing)
            prev_entry_hash = (
                existing[-1].entry_hash if existing else genesis_hash_for_alg(alg)
            )
            entry_core = {
                "seq": seq,
                "timestamp_utc": ts,
                "action_type": action_type,
                "actor": actor.strip(),
                "payload": payload_dict,
                "prev_entry_hash": prev_entry_hash,
            }
            leaf_hash = hash_leaf(entry_core, digest_alg=alg)
            entry_hash = compute_entry_hash(prev_entry_hash, leaf_hash, digest_alg=alg)
            all_leaves = [e.leaf_hash for e in existing]
            all_leaves.append(leaf_hash)
            root = compute_merkle_root(all_leaves, digest_alg=alg)

            entry = LedgerEntry(
                seq=seq,
                timestamp_utc=ts,
                action_type=action_type,
                actor=actor.strip(),
                payload=payload_dict,
                prev_entry_hash=prev_entry_hash,
                leaf_hash=leaf_hash,
                entry_hash=entry_hash,
                merkle_root=root,
                digest_alg=alg,
            )

            _append_entry(self.path, entry, fsync=fsync)
        _record_append(self.path, entry, consumer="MerkleProvenanceLedger.record_action")
        return entry

    def record_tool_call(
        self,
        actor: str,
        tool_name: str,
        arguments_summary: str,
        *,
        exit_code: int = 0,
        duration_ms: float | None = None,
        metadata: Mapping[str, Any] | None = None,
        fsync: bool = True,
    ) -> LedgerEntry:
        """Record an agent tool invocation."""
        payload: dict[str, Any] = {
            "tool_name": tool_name,
            "arguments_summary": arguments_summary,
            "exit_code": int(exit_code),
        }
        if duration_ms is not None:
            payload["duration_ms"] = float(duration_ms)
        if metadata:
            payload["metadata"] = dict(metadata)
        return self.record_action("tool_call", actor, payload, fsync=fsync)

    def record_jev_receipt(
        self,
        actor: str,
        call_id: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_hit: bool = False,
        status: str = "ok",
        model: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> LedgerEntry:
        """Record a hosted Jev System-1 call receipt using SSOT pricing."""
        from fractalpus.budget.ledger import (
            HOSTED_JEV_MODEL_ID,
            HOSTED_JEV_PRICING_BASIS,
            estimate_hosted_jev_cost_usd,
        )

        resolved_model = HOSTED_JEV_MODEL_ID if model is None else model
        estimated_cost = estimate_hosted_jev_cost_usd(
            input_tokens,
            output_tokens,
            cache_hit=cache_hit,
        )
        payload: dict[str, Any] = {
            "call_id": call_id,
            "model": resolved_model,
            "pricing_basis": HOSTED_JEV_PRICING_BASIS,
            "input_tokens": int(input_tokens),
            "output_tokens": int(output_tokens),
            "cache_hit": bool(cache_hit),
            "estimated_cost_usd": estimated_cost,
            "status": status,
        }
        if metadata:
            payload["metadata"] = dict(metadata)
        return self.record_action("jev_receipt", actor, payload)

    def record_git_commit(
        self,
        actor: str,
        commit_sha: str,
        branch: str,
        *,
        summary: str = "",
        files_changed: Sequence[str] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> LedgerEntry:
        """Record a git commit provenance event."""
        payload: dict[str, Any] = {
            "commit_sha": commit_sha,
            "branch": branch,
            "summary": summary,
            "files_changed": list(files_changed) if files_changed else [],
        }
        if metadata:
            payload["metadata"] = dict(metadata)
        return self.record_action("git_commit", actor, payload)

    def record_test_verdict(
        self,
        actor: str,
        test_suite: str,
        passed: bool,
        *,
        passed_count: int = 0,
        failed_count: int = 0,
        duration_ms: float | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> LedgerEntry:
        """Record a test suite execution verdict."""
        payload: dict[str, Any] = {
            "test_suite": test_suite,
            "passed": bool(passed),
            "passed_count": int(passed_count),
            "failed_count": int(failed_count),
        }
        if duration_ms is not None:
            payload["duration_ms"] = float(duration_ms)
        if metadata:
            payload["metadata"] = dict(metadata)
        return self.record_action("test_verdict", actor, payload)

    def record_pr_merge(
        self,
        actor: str,
        pr_number: int,
        merge_sha: str,
        *,
        branch: str = "",
        issue_number: int | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> LedgerEntry:
        """Record a PR merge decision."""
        payload: dict[str, Any] = {
            "pr_number": int(pr_number),
            "merge_sha": merge_sha,
            "branch": branch,
        }
        if issue_number is not None:
            payload["issue_number"] = int(issue_number)
        if metadata:
            payload["metadata"] = dict(metadata)
        return self.record_action("pr_merge", actor, payload)

    def record_pr_gate_receipt(
        self,
        actor: str,
        pr_number: int,
        head_sha: str,
        gate_name: str,
        passed: bool,
        *,
        checks: Sequence[Mapping[str, Any]] | None = None,
        metadata: Mapping[str, Any] | None = None,
        fsync: bool = True,
    ) -> LedgerEntry:
        """Record a PR gate verification receipt."""
        payload: dict[str, Any] = {
            "pr_number": int(pr_number),
            "head_sha": head_sha,
            "gate_name": gate_name,
            "passed": bool(passed),
        }
        if checks is not None:
            payload["checks"] = [dict(c) for c in checks]
        if metadata:
            payload["metadata"] = dict(metadata)
        return self.record_action("pr_gate_receipt", actor, payload, fsync=fsync)

    def record_s0_cutover_proof(
        self,
        actor: str,
        cutover_id: str,
        binary_sha256: str,
        status: str,
        *,
        contract_version: str = "1.0",
        metadata: Mapping[str, Any] | None = None,
        fsync: bool = True,
    ) -> LedgerEntry:
        """Record an S0 cutover proof attestation."""
        payload: dict[str, Any] = {
            "cutover_id": cutover_id,
            "binary_sha256": binary_sha256,
            "status": status,
            "contract_version": contract_version,
        }
        if metadata:
            payload["metadata"] = dict(metadata)
        return self.record_action("s0_cutover_proof", actor, payload, fsync=fsync)

    def record_release_train_artifact(
        self,
        actor: str,
        release_tag: str,
        artifact_name: str,
        artifact_sha256: str,
        *,
        pr_numbers: Sequence[int] | None = None,
        metadata: Mapping[str, Any] | None = None,
        fsync: bool = True,
    ) -> LedgerEntry:
        """Record a release train artifact digest."""
        payload: dict[str, Any] = {
            "release_tag": release_tag,
            "artifact_name": artifact_name,
            "artifact_sha256": artifact_sha256,
        }
        if pr_numbers is not None:
            payload["pr_numbers"] = [int(n) for n in pr_numbers]
        if metadata:
            payload["metadata"] = dict(metadata)
        return self.record_action("release_train_artifact", actor, payload, fsync=fsync)

    def snapshot_checkpoint(self) -> ChainCheckpoint:
        """Capture a consistent snapshot checkpoint under the cross-process lock."""
        with _cross_process_lock(self._lock_path):
            if not self.path.exists():
                return ChainCheckpoint(
                    tree_size=0,
                    merkle_root=empty_tree_root_for_alg(self._digest_alg),
                    last_entry_hash=genesis_hash_for_alg(self._digest_alg),
                    byte_offset=0,
                )
            byte_offset = self.path.stat().st_size
            entries = self.read_entries()
            alg = self._resolve_digest_alg(entries)
            tree_size = len(entries)
            merkle_root = (
                compute_merkle_root([e.leaf_hash for e in entries], digest_alg=alg)
                if entries
                else empty_tree_root_for_alg(alg)
            )
            last_entry_hash = (
                entries[-1].entry_hash if entries else genesis_hash_for_alg(alg)
            )
            return ChainCheckpoint(
                tree_size=tree_size,
                merkle_root=merkle_root,
                last_entry_hash=last_entry_hash,
                byte_offset=byte_offset,
            )

    def sign_checkpoint(self, key_bytes: bytes) -> CheckpointSignature:
        """Sign the current ledger checkpoint with HMAC-SHA256."""
        if not isinstance(key_bytes, (bytes, bytearray)) or not key_bytes:
            raise ValueError("key_bytes must be non-empty bytes")
        entries = self.read_entries()
        alg = self._resolve_digest_alg(entries)
        tree_size = len(entries)
        root = (
            compute_merkle_root([e.leaf_hash for e in entries], digest_alg=alg)
            if entries
            else empty_tree_root_for_alg(alg)
        )
        last_entry_hash = (
            entries[-1].entry_hash if entries else genesis_hash_for_alg(alg)
        )
        signed_at = _utc_now_iso()
        signing_payload = canonical_json_bytes(
            {
                "tree_size": tree_size,
                "merkle_root": root,
                "last_entry_hash": last_entry_hash,
                "signed_at_utc": signed_at,
            }
        )
        sig = hmac.new(bytes(key_bytes), signing_payload, hashlib.sha256).hexdigest()
        return CheckpointSignature(
            tree_size=tree_size,
            merkle_root=root,
            last_entry_hash=last_entry_hash,
            signed_at_utc=signed_at,
            algorithm="hmac-sha256",
            signature_hex=sig,
        )

    def generate_inclusion_proof(self, seq: int) -> InclusionProof:
        """Generate a compact O(log N) Merkle inclusion proof for entry *seq*."""
        entries = self.read_entries()
        alg = self._resolve_digest_alg(entries)
        n = len(entries)
        if seq < 0 or seq >= n:
            raise IndexError(f"seq {seq} out of range for ledger of size {n}")
        leaf_hashes = [e.leaf_hash for e in entries]
        root = compute_merkle_root(leaf_hashes, digest_alg=alg)
        siblings = tuple(_inclusion_siblings(seq, leaf_hashes, digest_alg=alg))
        return InclusionProof(
            seq=seq,
            tree_size=n,
            leaf_hash=leaf_hashes[seq],
            merkle_root=root,
            siblings=siblings,
            digest_alg=alg,
        )

    def generate_consistency_proof(
        self, old_size: int, new_size: int | None = None
    ) -> ConsistencyProof:
        """Generate an RFC 6962 consistency proof from *old_size* to *new_size*."""
        entries = self.read_entries()
        alg = self._resolve_digest_alg(entries)
        total = len(entries)
        target_new = total if new_size is None else new_size
        if old_size < 0 or target_new < 0 or old_size > target_new or target_new > total:
            raise ValueError(
                f"Invalid consistency proof bounds: old_size={old_size}, "
                f"new_size={target_new}, ledger_size={total}"
            )
        leaf_hashes = [e.leaf_hash for e in entries[:target_new]]
        old_root = compute_merkle_root(leaf_hashes[:old_size], digest_alg=alg)
        new_root = compute_merkle_root(leaf_hashes, digest_alg=alg)
        if old_size == 0 or old_size == target_new:
            proof_hashes: tuple[str, ...] = ()
        else:
            proof_hashes = tuple(
                _consistency_subproof(old_size, leaf_hashes, True, digest_alg=alg)
            )
        return ConsistencyProof(
            old_size=old_size,
            new_size=target_new,
            old_root=old_root,
            new_root=new_root,
            proof_hashes=proof_hashes,
            digest_alg=alg,
        )

    def export_slsa_bundle(self, seq: int | None = None) -> dict[str, Any]:
        """Export a self-contained SLSA-for-Agents provenance attestation bundle."""
        entries = self.read_entries()
        alg = self._resolve_digest_alg(entries)
        n = len(entries)
        leaf_hashes = [e.leaf_hash for e in entries]
        root = compute_merkle_root(leaf_hashes, digest_alg=alg)

        if seq is not None:
            if seq < 0 or seq >= n:
                raise IndexError(f"seq {seq} out of range for ledger of size {n}")
            selected = [entries[seq]]
        else:
            selected = entries

        subjects = [
            {
                "name": f"{e.action_type}:{e.seq}",
                "digest": {
                    f"{alg}_leaf": e.leaf_hash,
                    f"{alg}_entry": e.entry_hash,
                },
            }
            for e in selected
        ]
        proofs = [
            InclusionProof(
                seq=e.seq,
                tree_size=n,
                leaf_hash=e.leaf_hash,
                merkle_root=root,
                siblings=tuple(_inclusion_siblings(e.seq, leaf_hashes, digest_alg=alg)),
                digest_alg=alg,
            ).to_dict()
            for e in selected
        ]

        return {
            "schema_version": SCHEMA_VERSION,
            "predicate_type": SLSA_PREDICATE_TYPE,
            "generated_at_utc": _utc_now_iso(),
            "digest_alg": alg,
            "tree_size": n,
            "merkle_root": root,
            "subjects": subjects,
            "entries": [e.to_dict() for e in selected],
            "inclusion_proofs": proofs,
        }


def append_hook_provenance_receipt(
    ledger_path: Path | str,
    *,
    tool_name: str,
    target_sha256: str = "",
    summary: str = "",
    exit_code: int = 0,
    cid: str = "",
    utc: str | None = None,
    actor: str = "hook",
    fsync: bool = False,
    digest_alg: str = DEFAULT_DIGEST_ALG,
) -> LedgerEntry:
    """Append a lightweight, secret-redacted, RFC 6962 hash-chained hook receipt.

    Optimized for hook hot-paths (`fsync=False` by default). Preserves strict
    hash-chain and Merkle-root compatibility with `verify_ledger_file()`.
    """
    path = Path(ledger_path)
    lock_path = _idempotent_lock_path(path)
    safe_tool_name = _redact_hook_text(str(tool_name))
    safe_target_sha256 = _redact_hook_text(str(target_sha256))
    safe_summary = _redact_hook_text(str(summary))
    safe_cid = _redact_hook_text(str(cid))
    safe_actor = _redact_hook_text(str(actor)).strip() or "hook"
    ts = utc or _utc_now_iso()

    payload: dict[str, Any] = {
        "tool_name": safe_tool_name,
        "target_sha256": safe_target_sha256,
        "summary": safe_summary,
        "exit_code": int(exit_code),
    }
    if safe_cid:
        payload["cid"] = safe_cid

    with _cross_process_lock(lock_path):
        all_leaves: list[str] = []
        alg = normalize_digest_alg(digest_alg)
        prev_entry_hash: str | None = None
        if path.exists():
            raw_text = path.read_text(encoding="utf-8")
            for line_no, line in enumerate(raw_text.splitlines(), start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"Corrupt JSON on line {line_no} of {path.name}: {exc}"
                    ) from exc
                if not all_leaves:
                    alg = _infer_or_normalize_alg(obj, "merkle_root")
                all_leaves.append(str(obj["leaf_hash"]))
                prev_entry_hash = str(obj["entry_hash"])

        if prev_entry_hash is None:
            prev_entry_hash = genesis_hash_for_alg(alg)

        seq = len(all_leaves)
        entry_core = {
            "seq": seq,
            "timestamp_utc": ts,
            "action_type": "tool_call",
            "actor": safe_actor,
            "payload": payload,
            "prev_entry_hash": prev_entry_hash,
        }
        leaf_hash = hash_leaf(entry_core, digest_alg=alg)
        entry_hash = compute_entry_hash(prev_entry_hash, leaf_hash, digest_alg=alg)
        all_leaves.append(leaf_hash)
        root = compute_merkle_root(all_leaves, digest_alg=alg)

        entry = LedgerEntry(
            seq=seq,
            timestamp_utc=ts,
            action_type="tool_call",
            actor=safe_actor,
            payload=payload,
            prev_entry_hash=prev_entry_hash,
            leaf_hash=leaf_hash,
            entry_hash=entry_hash,
            merkle_root=root,
            digest_alg=alg,
        )

        _append_entry(path, entry, fsync=fsync)
    _record_append(path, entry, consumer="append_hook_provenance_receipt")
    return entry


def verify_checkpoint_signature(
    checkpoint: CheckpointSignature, key_bytes: bytes
) -> bool:
    """Verify an HMAC-SHA256 checkpoint signature in constant time."""
    if checkpoint.algorithm != "hmac-sha256" or not key_bytes:
        return False
    signing_payload = canonical_json_bytes(
        {
            "tree_size": checkpoint.tree_size,
            "merkle_root": checkpoint.merkle_root,
            "last_entry_hash": checkpoint.last_entry_hash,
            "signed_at_utc": checkpoint.signed_at_utc,
        }
    )
    expected = hmac.new(bytes(key_bytes), signing_payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, checkpoint.signature_hex)
