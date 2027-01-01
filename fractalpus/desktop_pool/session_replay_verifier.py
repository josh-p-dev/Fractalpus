"""CNSA 2.0 SHA-384 multi-seat session replay & frame/UIA digest determinism verifier.

Pure Python 3.10+ standard library module. Uses ``hashlib.sha384`` exclusively
for frame digests, UIA tree digests, and chained replay verification with zero
invented concurrency caps.
"""

from __future__ import annotations

import hashlib
import json
import string
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

REPLAY_STEP_SCHEMA = "MultiSeatReplayStepV1"
REPLAY_CHAIN_SCHEMA = "MultiSeatReplayDigestChainV1"
GENESIS_CHAIN_SHA384 = "0" * 96
_SHA384_HEX_LEN = 96
_HEX_DIGITS = frozenset(string.hexdigits)

__all__ = [
    "GENESIS_CHAIN_SHA384",
    "REPLAY_CHAIN_SCHEMA",
    "REPLAY_STEP_SCHEMA",
    "ChainedReplayStepDigest",
    "ReplayStepSnapshot",
    "ReplayVerificationResult",
    "build_replay_digest_chain",
    "compute_bytes_sha384",
    "compute_canonical_sha384",
    "compute_step_chain_sha384",
    "verify_digest_chains",
    "verify_replay_determinism",
]


def _validate_sha384_hex(value: str, *, field_name: str) -> bool:
    """Return True iff ``value`` is a valid 96-character lowercase hex SHA-384 digest."""
    if not isinstance(value, str) or len(value) != _SHA384_HEX_LEN:
        return False
    if value != value.lower():
        return False
    return bool(field_name) and all(ch in _HEX_DIGITS for ch in value)


def compute_bytes_sha384(data: bytes) -> str:
    """Return the lowercase SHA-384 hex digest of raw ``data`` bytes."""
    return hashlib.sha384(data).hexdigest()


def compute_canonical_sha384(payload: Any) -> str:
    """Return the lowercase SHA-384 hex digest of canonical UTF-8 JSON for ``payload``."""
    raw = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return compute_bytes_sha384(raw)


def _is_valid_step_index(value: Any) -> bool:
    """Return True iff ``value`` is a non-negative integer (excluding bool)."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_valid_seat_id(value: Any) -> bool:
    """Return True iff ``value`` is a non-empty string after stripping whitespace."""
    return isinstance(value, str) and bool(value.strip())


@dataclass(frozen=True)
class ReplayStepSnapshot:
    """Single-step frame and UIA tree digest snapshot for one seat."""

    seat_id: str
    step_index: int
    frame_sha384: str
    uia_tree_sha384: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return {
            "schema": REPLAY_STEP_SCHEMA,
            "seat_id": self.seat_id,
            "step_index": self.step_index,
            "frame_sha384": self.frame_sha384,
            "uia_tree_sha384": self.uia_tree_sha384,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ReplayStepSnapshot:
        """Construct a ``ReplayStepSnapshot`` from a mapping."""
        raw_meta = raw.get("metadata")
        metadata = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        raw_index = raw.get("step_index", -1)
        step_index = raw_index if isinstance(raw_index, int) and not isinstance(raw_index, bool) else -1
        return cls(
            seat_id=str(raw.get("seat_id", "")),
            step_index=step_index,
            frame_sha384=str(raw.get("frame_sha384", "")),
            uia_tree_sha384=str(raw.get("uia_tree_sha384", "")),
            metadata=metadata,
        )


@dataclass(frozen=True)
class ChainedReplayStepDigest:
    """Hash-chained SHA-384 replay digest entry."""

    seat_id: str
    step_index: int
    frame_sha384: str
    uia_tree_sha384: str
    prev_chain_sha384: str
    chain_sha384: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return {
            "schema": REPLAY_CHAIN_SCHEMA,
            "seat_id": self.seat_id,
            "step_index": self.step_index,
            "frame_sha384": self.frame_sha384,
            "uia_tree_sha384": self.uia_tree_sha384,
            "prev_chain_sha384": self.prev_chain_sha384,
            "chain_sha384": self.chain_sha384,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ChainedReplayStepDigest:
        """Construct a ``ChainedReplayStepDigest`` from a mapping."""
        raw_index = raw.get("step_index", -1)
        step_index = raw_index if isinstance(raw_index, int) and not isinstance(raw_index, bool) else -1
        return cls(
            seat_id=str(raw.get("seat_id", "")),
            step_index=step_index,
            frame_sha384=str(raw.get("frame_sha384", "")),
            uia_tree_sha384=str(raw.get("uia_tree_sha384", "")),
            prev_chain_sha384=str(raw.get("prev_chain_sha384", "")),
            chain_sha384=str(raw.get("chain_sha384", "")),
        )


@dataclass(frozen=True)
class ReplayVerificationResult:
    """Structured result of deterministic multi-seat replay verification."""

    deterministic: bool
    reason: str
    checked_steps: int
    golden_length: int
    candidate_length: int
    golden_head_sha384: str
    candidate_head_sha384: str
    first_divergence_step: int | None = None
    first_divergence_seat_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return {
            "deterministic": self.deterministic,
            "reason": self.reason,
            "checked_steps": self.checked_steps,
            "golden_length": self.golden_length,
            "candidate_length": self.candidate_length,
            "golden_head_sha384": self.golden_head_sha384,
            "candidate_head_sha384": self.candidate_head_sha384,
            "first_divergence_step": self.first_divergence_step,
            "first_divergence_seat_id": self.first_divergence_seat_id,
        }


def compute_step_chain_sha384(step: ReplayStepSnapshot, *, prev_chain_sha384: str) -> str:
    """Compute the chained SHA-384 digest for ``step`` linked to ``prev_chain_sha384``."""
    if not _is_valid_seat_id(step.seat_id):
        raise ValueError("seat_id must be a non-empty string")
    if not _is_valid_step_index(step.step_index):
        raise ValueError("step_index must be a non-negative integer")
    if not _validate_sha384_hex(step.frame_sha384, field_name="frame_sha384"):
        raise ValueError("frame_sha384 must be a 96-character lowercase hex SHA-384 digest")
    if not _validate_sha384_hex(step.uia_tree_sha384, field_name="uia_tree_sha384"):
        raise ValueError("uia_tree_sha384 must be a 96-character lowercase hex SHA-384 digest")
    if not _validate_sha384_hex(prev_chain_sha384, field_name="prev_chain_sha384"):
        raise ValueError("prev_chain_sha384 must be a 96-character lowercase hex SHA-384 digest")

    payload = {
        "schema": REPLAY_CHAIN_SCHEMA,
        "seat_id": step.seat_id,
        "step_index": step.step_index,
        "frame_sha384": step.frame_sha384,
        "uia_tree_sha384": step.uia_tree_sha384,
        "prev_chain_sha384": prev_chain_sha384,
    }
    return compute_canonical_sha384(payload)


def build_replay_digest_chain(steps: Sequence[ReplayStepSnapshot]) -> list[ChainedReplayStepDigest]:
    """Validate ``steps`` and build a SHA-384 hash-chained replay digest sequence."""
    chain: list[ChainedReplayStepDigest] = []
    prev_hash = GENESIS_CHAIN_SHA384
    for step in steps:
        chain_hash = compute_step_chain_sha384(step, prev_chain_sha384=prev_hash)
        entry = ChainedReplayStepDigest(
            seat_id=step.seat_id,
            step_index=step.step_index,
            frame_sha384=step.frame_sha384,
            uia_tree_sha384=step.uia_tree_sha384,
            prev_chain_sha384=prev_hash,
            chain_sha384=chain_hash,
        )
        chain.append(entry)
        prev_hash = chain_hash
    return chain


def _is_valid_chained_entry(entry: ChainedReplayStepDigest) -> bool:
    """Return True iff ``entry`` has valid identifiers and 96-hex SHA-384 fields."""
    return (
        _is_valid_seat_id(entry.seat_id)
        and _is_valid_step_index(entry.step_index)
        and _validate_sha384_hex(entry.frame_sha384, field_name="frame_sha384")
        and _validate_sha384_hex(entry.uia_tree_sha384, field_name="uia_tree_sha384")
        and _validate_sha384_hex(entry.prev_chain_sha384, field_name="prev_chain_sha384")
        and _validate_sha384_hex(entry.chain_sha384, field_name="chain_sha384")
    )


def _expected_chain_hash(entry: ChainedReplayStepDigest) -> str:
    payload = {
        "schema": REPLAY_CHAIN_SCHEMA,
        "seat_id": entry.seat_id,
        "step_index": entry.step_index,
        "frame_sha384": entry.frame_sha384,
        "uia_tree_sha384": entry.uia_tree_sha384,
        "prev_chain_sha384": entry.prev_chain_sha384,
    }
    return compute_canonical_sha384(payload)


def _head_sha384(chain: Sequence[ChainedReplayStepDigest]) -> str:
    if not chain:
        return ""
    return chain[-1].chain_sha384


def verify_digest_chains(
    golden_chain: Sequence[ChainedReplayStepDigest],
    candidate_chain: Sequence[ChainedReplayStepDigest],
) -> ReplayVerificationResult:
    """Verify two SHA-384 replay digest chains for exact step-by-step determinism."""
    golden_len = len(golden_chain)
    candidate_len = len(candidate_chain)
    golden_head = _head_sha384(golden_chain)
    candidate_head = _head_sha384(candidate_chain)

    if golden_len == 0:
        return ReplayVerificationResult(
            deterministic=False,
            reason="invalid_golden_digest",
            checked_steps=0,
            golden_length=0,
            candidate_length=candidate_len,
            golden_head_sha384="",
            candidate_head_sha384=candidate_head,
            first_divergence_step=None,
            first_divergence_seat_id=None,
        )
    if candidate_len == 0:
        return ReplayVerificationResult(
            deterministic=False,
            reason="invalid_candidate_digest",
            checked_steps=0,
            golden_length=golden_len,
            candidate_length=0,
            golden_head_sha384=golden_head,
            candidate_head_sha384="",
            first_divergence_step=golden_chain[0].step_index,
            first_divergence_seat_id=golden_chain[0].seat_id,
        )

    expected_prev = GENESIS_CHAIN_SHA384
    common_len = min(golden_len, candidate_len)
    checked = 0

    for idx in range(common_len):
        golden = golden_chain[idx]
        candidate = candidate_chain[idx]

        if not _is_valid_chained_entry(golden):
            return ReplayVerificationResult(
                deterministic=False,
                reason="invalid_golden_digest",
                checked_steps=checked,
                golden_length=golden_len,
                candidate_length=candidate_len,
                golden_head_sha384=golden_head,
                candidate_head_sha384=candidate_head,
                first_divergence_step=golden.step_index,
                first_divergence_seat_id=golden.seat_id,
            )
        if not _is_valid_chained_entry(candidate):
            return ReplayVerificationResult(
                deterministic=False,
                reason="invalid_candidate_digest",
                checked_steps=checked,
                golden_length=golden_len,
                candidate_length=candidate_len,
                golden_head_sha384=golden_head,
                candidate_head_sha384=candidate_head,
                first_divergence_step=candidate.step_index,
                first_divergence_seat_id=candidate.seat_id,
            )
        if (
            golden.prev_chain_sha384 != expected_prev
            or golden.chain_sha384 != _expected_chain_hash(golden)
            or candidate.prev_chain_sha384 != expected_prev
            or candidate.chain_sha384 != _expected_chain_hash(candidate)
        ):
            return ReplayVerificationResult(
                deterministic=False,
                reason="chain_link_mismatch",
                checked_steps=checked,
                golden_length=golden_len,
                candidate_length=candidate_len,
                golden_head_sha384=golden_head,
                candidate_head_sha384=candidate_head,
                first_divergence_step=golden.step_index,
                first_divergence_seat_id=golden.seat_id,
            )
        if golden.seat_id != candidate.seat_id:
            return ReplayVerificationResult(
                deterministic=False,
                reason="seat_order_mismatch",
                checked_steps=checked,
                golden_length=golden_len,
                candidate_length=candidate_len,
                golden_head_sha384=golden_head,
                candidate_head_sha384=candidate_head,
                first_divergence_step=golden.step_index,
                first_divergence_seat_id=candidate.seat_id,
            )
        if golden.step_index != candidate.step_index:
            return ReplayVerificationResult(
                deterministic=False,
                reason="step_index_mismatch",
                checked_steps=checked,
                golden_length=golden_len,
                candidate_length=candidate_len,
                golden_head_sha384=golden_head,
                candidate_head_sha384=candidate_head,
                first_divergence_step=candidate.step_index,
                first_divergence_seat_id=candidate.seat_id,
            )
        if (
            golden.frame_sha384 != candidate.frame_sha384
            or golden.uia_tree_sha384 != candidate.uia_tree_sha384
        ):
            return ReplayVerificationResult(
                deterministic=False,
                reason="frame_or_uia_digest_mismatch",
                checked_steps=checked,
                golden_length=golden_len,
                candidate_length=candidate_len,
                golden_head_sha384=golden_head,
                candidate_head_sha384=candidate_head,
                first_divergence_step=golden.step_index,
                first_divergence_seat_id=golden.seat_id,
            )

        checked += 1
        expected_prev = golden.chain_sha384

    if golden_len != candidate_len:
        longer = golden_chain if golden_len > candidate_len else candidate_chain
        extra = longer[common_len]
        return ReplayVerificationResult(
            deterministic=False,
            reason="length_mismatch",
            checked_steps=checked,
            golden_length=golden_len,
            candidate_length=candidate_len,
            golden_head_sha384=golden_head,
            candidate_head_sha384=candidate_head,
            first_divergence_step=extra.step_index,
            first_divergence_seat_id=extra.seat_id,
        )

    return ReplayVerificationResult(
        deterministic=True,
        reason="",
        checked_steps=checked,
        golden_length=golden_len,
        candidate_length=candidate_len,
        golden_head_sha384=golden_head,
        candidate_head_sha384=candidate_head,
        first_divergence_step=None,
        first_divergence_seat_id=None,
    )


def verify_replay_determinism(
    golden_chain: Sequence[ChainedReplayStepDigest],
    candidate_steps: Sequence[ReplayStepSnapshot],
) -> ReplayVerificationResult:
    """Verify candidate replay step snapshots against a golden SHA-384 digest chain."""
    golden_len = len(golden_chain)
    candidate_len = len(candidate_steps)
    golden_head = _head_sha384(golden_chain)

    if golden_len == 0:
        return ReplayVerificationResult(
            deterministic=False,
            reason="invalid_golden_digest",
            checked_steps=0,
            golden_length=0,
            candidate_length=candidate_len,
            golden_head_sha384="",
            candidate_head_sha384="",
            first_divergence_step=None,
            first_divergence_seat_id=None,
        )
    if candidate_len == 0:
        return ReplayVerificationResult(
            deterministic=False,
            reason="invalid_candidate_digest",
            checked_steps=0,
            golden_length=golden_len,
            candidate_length=0,
            golden_head_sha384=golden_head,
            candidate_head_sha384="",
            first_divergence_step=golden_chain[0].step_index,
            first_divergence_seat_id=golden_chain[0].seat_id,
        )

    try:
        candidate_chain = build_replay_digest_chain(candidate_steps)
    except ValueError:
        first_bad_step: int | None = None
        first_bad_seat: str | None = None
        for step in candidate_steps:
            if not (
                _is_valid_seat_id(step.seat_id)
                and _is_valid_step_index(step.step_index)
                and _validate_sha384_hex(step.frame_sha384, field_name="frame_sha384")
                and _validate_sha384_hex(step.uia_tree_sha384, field_name="uia_tree_sha384")
            ):
                first_bad_step = step.step_index
                first_bad_seat = step.seat_id
                break
        return ReplayVerificationResult(
            deterministic=False,
            reason="invalid_candidate_digest",
            checked_steps=0,
            golden_length=golden_len,
            candidate_length=candidate_len,
            golden_head_sha384=golden_head,
            candidate_head_sha384="",
            first_divergence_step=first_bad_step,
            first_divergence_seat_id=first_bad_seat,
        )

    return verify_digest_chains(golden_chain, candidate_chain)
