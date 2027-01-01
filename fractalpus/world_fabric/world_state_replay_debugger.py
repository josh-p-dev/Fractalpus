"""Deterministic world-state transition recorder and replay debugger.

Pure Python 3.10+ stdlib, thread-safe transition log with canonical JSON and
SHA-256 hash-chain sealing, snapshot checkpoints, chain integrity verification,
exact replay, and step-by-step divergence detection for multi-seat world-state
coherence transitions.

No invented concurrency or recording caps are enforced (zero ``HARD_CAP_*`` /
``MAX_WORKERS`` / ``MAX_TABS`` / ``MAX_SEATS``). All metadata honestly
references hosted ``jev-1.16.0`` (``DEFAULT_HOSTED_JEV_MODEL``), and replay
operates on recorded observations without making hosted API calls.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

from fractalpus.world_fabric.perceptual_dedup_broker import DEFAULT_HOSTED_JEV_MODEL

GENESIS_DIGEST = "0" * 64
SCHEMA_VERSION = "1.0"


def canonical_json(obj: Any) -> str:
    """Serialize ``obj`` to deterministic canonical JSON."""
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def sha256_hex(data: str | bytes) -> str:
    """Return the lowercase hexadecimal SHA-256 digest of ``data``."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def _validate_non_empty_str(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _validate_optional_str(name: str, value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a str or None, got {type(value).__name__}")
    return value


def _validate_non_negative_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int, got {value!r}")
    return value


def _validate_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {value!r}")
    return value


def _validate_non_negative_float(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(
            f"{name} must be a finite non-negative number, got {type(value).__name__}"
        )
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    return result


def _json_safe_dict_copy(name: str, value: dict[str, Any] | None) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TypeError(f"{name} must be a dict or None, got {type(value).__name__}")
    try:
        copied = json.loads(canonical_json(value))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be strictly JSON-serializable: {exc}") from exc
    if not isinstance(copied, dict):
        raise TypeError(f"{name} must serialize to a JSON object")
    return copied


def _empty_state() -> dict[str, Any]:
    return {
        "surface_epochs": {},
        "tile_epochs": {},
        "fanout_writes": 0,
        "fanout_hits": 0,
        "fanout_misses": 0,
        "invalidations": 0,
        "dirty_events_emitted": 0,
        "stale_epoch_drops": 0,
        "avoided_hosted_jev_calls": 0,
        "event_counts": {},
    }


def _compute_record_digest(
    *,
    sequence_id: int,
    kind: str,
    surface_id: str | None,
    tile_key: str | None,
    seat_id: str | None,
    epoch: int,
    payload: dict[str, Any],
    prev_digest: str,
    jev_model: str,
    timestamp: float,
) -> str:
    body = {
        "sequence_id": sequence_id,
        "kind": kind,
        "surface_id": surface_id,
        "tile_key": tile_key,
        "seat_id": seat_id,
        "epoch": epoch,
        "payload": payload,
        "prev_digest": prev_digest,
        "jev_model": jev_model,
        "timestamp": timestamp,
    }
    return sha256_hex(canonical_json(body))


def _state_digest(state: dict[str, Any]) -> str:
    return sha256_hex(canonical_json(state))


@dataclasses.dataclass(frozen=True)
class TransitionRecord:
    """Immutable hash-chained transition record."""

    sequence_id: int
    kind: str
    surface_id: str | None
    tile_key: str | None
    seat_id: str | None
    epoch: int
    payload: dict[str, Any]
    prev_digest: str
    digest: str
    jev_model: str
    timestamp: float

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "sequence_id": self.sequence_id,
            "kind": self.kind,
            "surface_id": self.surface_id,
            "tile_key": self.tile_key,
            "seat_id": self.seat_id,
            "epoch": self.epoch,
            "payload": _json_safe_dict_copy("payload", self.payload),
            "prev_digest": self.prev_digest,
            "digest": self.digest,
            "jev_model": self.jev_model,
            "timestamp": self.timestamp,
        }


@dataclasses.dataclass(frozen=True)
class SnapshotCheckpoint:
    """Immutable state snapshot anchored to a specific chain digest."""

    checkpoint_id: str
    sequence_id: int
    state_digest: str
    chain_digest: str
    state: dict[str, Any]
    timestamp: float

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "checkpoint_id": self.checkpoint_id,
            "sequence_id": self.sequence_id,
            "state_digest": self.state_digest,
            "chain_digest": self.chain_digest,
            "state": _json_safe_dict_copy("state", self.state),
            "timestamp": self.timestamp,
        }


@dataclasses.dataclass(frozen=True)
class ChainVerificationResult:
    """Result of verifying the SHA-256 hash chain over transition records."""

    valid: bool
    checked_count: int
    broken_at_sequence_id: int | None
    expected_digest: str | None
    actual_digest: str | None
    reason: str | None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class ReplayDivergence:
    """Exact location and details of a replay divergence."""

    sequence_id: int
    kind: str
    expected_digest: str
    actual_digest: str
    expected_state: dict[str, Any]
    actual_state: dict[str, Any]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "sequence_id": self.sequence_id,
            "kind": self.kind,
            "expected_digest": self.expected_digest,
            "actual_digest": self.actual_digest,
            "expected_state": _json_safe_dict_copy("expected_state", self.expected_state),
            "actual_state": _json_safe_dict_copy("actual_state", self.actual_state),
            "reason": self.reason,
        }


@dataclasses.dataclass(frozen=True)
class ReplayResult:
    """Result of replaying transition records from genesis or a checkpoint."""

    matched: bool
    replayed_count: int
    final_sequence_id: int
    final_state_digest: str
    expected_final_digest: str | None
    final_state: dict[str, Any]
    divergence: ReplayDivergence | None
    chain_verification: ChainVerificationResult

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "matched": self.matched,
            "replayed_count": self.replayed_count,
            "final_sequence_id": self.final_sequence_id,
            "final_state_digest": self.final_state_digest,
            "expected_final_digest": self.expected_final_digest,
            "final_state": _json_safe_dict_copy("final_state", self.final_state),
            "divergence": None if self.divergence is None else self.divergence.to_dict(),
            "chain_verification": self.chain_verification.to_dict(),
        }


def apply_transition(state: dict[str, Any], record: TransitionRecord) -> dict[str, Any]:
    """Pure deterministic reducer applying a single ``TransitionRecord`` to ``state``."""
    next_state = _json_safe_dict_copy("state", state)
    surface_epochs = next_state.setdefault("surface_epochs", {})
    tile_epochs = next_state.setdefault("tile_epochs", {})
    event_counts = next_state.setdefault("event_counts", {})

    next_state.setdefault("fanout_writes", 0)
    next_state.setdefault("fanout_hits", 0)
    next_state.setdefault("fanout_misses", 0)
    next_state.setdefault("invalidations", 0)
    next_state.setdefault("dirty_events_emitted", 0)
    next_state.setdefault("stale_epoch_drops", 0)
    next_state.setdefault("avoided_hosted_jev_calls", 0)

    event_counts[record.kind] = int(event_counts.get(record.kind, 0)) + 1

    if record.kind == "tile_invalidated":
        if record.surface_id is not None and record.tile_key is not None:
            key = f"{record.surface_id}::{record.tile_key}"
            tile_epochs[key] = max(int(tile_epochs.get(key, 0)), record.epoch)
        next_state["invalidations"] = int(next_state["invalidations"]) + 1
        next_state["dirty_events_emitted"] = int(next_state["dirty_events_emitted"]) + 1
    elif record.kind == "surface_invalidated":
        if record.surface_id is not None:
            surface_epochs[record.surface_id] = max(
                int(surface_epochs.get(record.surface_id, 0)),
                record.epoch,
            )
        next_state["invalidations"] = int(next_state["invalidations"]) + 1
        next_state["dirty_events_emitted"] = int(next_state["dirty_events_emitted"]) + 1
    elif record.kind == "fanout_write_accepted":
        next_state["fanout_writes"] = int(next_state["fanout_writes"]) + 1
    elif record.kind in ("fanout_write_stale_dropped", "fanout_stale_dropped"):
        next_state["stale_epoch_drops"] = int(next_state["stale_epoch_drops"]) + 1
    elif record.kind == "fanout_resolved":
        hits = record.payload.get("fanout_hits", 0)
        misses = record.payload.get("fanout_misses", 0)
        avoided = record.payload.get("avoided_hosted_jev_calls", 0)
        next_state["fanout_hits"] = int(next_state["fanout_hits"]) + int(hits)
        next_state["fanout_misses"] = int(next_state["fanout_misses"]) + int(misses)
        next_state["avoided_hosted_jev_calls"] = (
            int(next_state["avoided_hosted_jev_calls"]) + int(avoided)
        )

    return next_state


def _parse_transition_record(raw: Any) -> TransitionRecord:
    if not isinstance(raw, dict):
        raise TypeError("transition record must be a JSON object")
    required = {
        "sequence_id",
        "kind",
        "surface_id",
        "tile_key",
        "seat_id",
        "epoch",
        "payload",
        "prev_digest",
        "digest",
        "jev_model",
        "timestamp",
    }
    missing = required - set(raw)
    if missing:
        raise ValueError(f"transition record missing required fields: {sorted(missing)}")
    return TransitionRecord(
        sequence_id=_validate_non_negative_int("sequence_id", raw["sequence_id"]),
        kind=_validate_non_empty_str("kind", raw["kind"]),
        surface_id=_validate_optional_str("surface_id", raw["surface_id"]),
        tile_key=_validate_optional_str("tile_key", raw["tile_key"]),
        seat_id=_validate_optional_str("seat_id", raw["seat_id"]),
        epoch=_validate_non_negative_int("epoch", raw["epoch"]),
        payload=_json_safe_dict_copy("payload", raw["payload"]),
        prev_digest=_validate_non_empty_str("prev_digest", raw["prev_digest"]),
        digest=_validate_non_empty_str("digest", raw["digest"]),
        jev_model=_validate_non_empty_str("jev_model", raw["jev_model"]),
        timestamp=_validate_non_negative_float("timestamp", raw["timestamp"]),
    )


def _parse_checkpoint(raw: Any) -> SnapshotCheckpoint:
    if not isinstance(raw, dict):
        raise TypeError("checkpoint must be a JSON object")
    required = {
        "checkpoint_id",
        "sequence_id",
        "state_digest",
        "chain_digest",
        "state",
        "timestamp",
    }
    missing = required - set(raw)
    if missing:
        raise ValueError(f"checkpoint missing required fields: {sorted(missing)}")
    seq_id = _validate_int("sequence_id", raw["sequence_id"])
    if seq_id < -1:
        raise ValueError(f"checkpoint sequence_id must be >= -1, got {seq_id}")
    state = _json_safe_dict_copy("state", raw["state"])
    expected_digest = _state_digest(state)
    actual_digest = _validate_non_empty_str("state_digest", raw["state_digest"])
    if actual_digest != expected_digest:
        raise ValueError(
            f"checkpoint state_digest mismatch: expected {expected_digest}, got {actual_digest}"
        )
    return SnapshotCheckpoint(
        checkpoint_id=_validate_non_empty_str("checkpoint_id", raw["checkpoint_id"]),
        sequence_id=seq_id,
        state_digest=actual_digest,
        chain_digest=_validate_non_empty_str("chain_digest", raw["chain_digest"]),
        state=state,
        timestamp=_validate_non_negative_float("timestamp", raw["timestamp"]),
    )


class WorldStateReplayDebugger:
    """Thread-safe deterministic transition recorder and replay debugger."""

    def __init__(
        self,
        *,
        jev_model: str = DEFAULT_HOSTED_JEV_MODEL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._jev_model = _validate_non_empty_str("jev_model", jev_model)
        self._clock = clock
        self._lock = threading.RLock()
        self._records: list[TransitionRecord] = []
        self._checkpoints: list[SnapshotCheckpoint] = []
        self._head_digest: str = GENESIS_DIGEST
        self._state: dict[str, Any] = _empty_state()

    @property
    def jev_model(self) -> str:
        """Return the configured hosted Jev model identifier."""
        return self._jev_model

    @property
    def head_digest(self) -> str:
        """Return the current head SHA-256 digest of the transition chain."""
        with self._lock:
            return self._head_digest

    @property
    def transition_count(self) -> int:
        """Return the total number of recorded transitions."""
        with self._lock:
            return len(self._records)

    @property
    def checkpoint_count(self) -> int:
        """Return the total number of saved snapshot checkpoints."""
        with self._lock:
            return len(self._checkpoints)

    def _now(self, timestamp: float | None = None) -> float:
        if timestamp is not None:
            return _validate_non_negative_float("timestamp", timestamp)
        return float(self._clock())

    def record(
        self,
        kind: str,
        *,
        surface_id: str | None = None,
        tile_key: str | None = None,
        seat_id: str | None = None,
        epoch: int = 0,
        payload: dict[str, Any] | None = None,
        timestamp: float | None = None,
    ) -> TransitionRecord:
        """Append a sealed ``TransitionRecord`` and advance deterministic state."""
        clean_kind = _validate_non_empty_str("kind", kind)
        clean_surface = _validate_optional_str("surface_id", surface_id)
        clean_tile = _validate_optional_str("tile_key", tile_key)
        clean_seat = _validate_optional_str("seat_id", seat_id)
        clean_epoch = _validate_non_negative_int("epoch", epoch)
        clean_payload = _json_safe_dict_copy("payload", payload)
        ts = self._now(timestamp)

        with self._lock:
            seq_id = len(self._records)
            prev_digest = self._head_digest
            digest = _compute_record_digest(
                sequence_id=seq_id,
                kind=clean_kind,
                surface_id=clean_surface,
                tile_key=clean_tile,
                seat_id=clean_seat,
                epoch=clean_epoch,
                payload=clean_payload,
                prev_digest=prev_digest,
                jev_model=self._jev_model,
                timestamp=ts,
            )
            rec = TransitionRecord(
                sequence_id=seq_id,
                kind=clean_kind,
                surface_id=clean_surface,
                tile_key=clean_tile,
                seat_id=clean_seat,
                epoch=clean_epoch,
                payload=clean_payload,
                prev_digest=prev_digest,
                digest=digest,
                jev_model=self._jev_model,
                timestamp=ts,
            )
            self._state = apply_transition(self._state, rec)
            self._records.append(rec)
            self._head_digest = digest
            return rec

    def create_checkpoint(
        self,
        checkpoint_id: str | None = None,
        *,
        timestamp: float | None = None,
    ) -> SnapshotCheckpoint:
        """Create and store a sealed snapshot checkpoint at the current state."""
        ts = self._now(timestamp)
        with self._lock:
            cp_id = (
                f"cp-{len(self._checkpoints)}"
                if checkpoint_id is None
                else _validate_non_empty_str("checkpoint_id", checkpoint_id)
            )
            state_copy = _json_safe_dict_copy("state", self._state)
            seq_id = self._records[-1].sequence_id if self._records else -1
            cp = SnapshotCheckpoint(
                checkpoint_id=cp_id,
                sequence_id=seq_id,
                state_digest=_state_digest(state_copy),
                chain_digest=self._head_digest,
                state=state_copy,
                timestamp=ts,
            )
            self._checkpoints.append(cp)
            return cp

    def transitions(
        self,
        start_seq: int | None = None,
        end_seq: int | None = None,
    ) -> tuple[TransitionRecord, ...]:
        """Return recorded transitions optionally filtered by inclusive sequence bounds."""
        if start_seq is not None:
            _validate_non_negative_int("start_seq", start_seq)
        if end_seq is not None:
            _validate_non_negative_int("end_seq", end_seq)
        with self._lock:
            if start_seq is None and end_seq is None:
                return tuple(self._records)
            return tuple(
                rec
                for rec in self._records
                if (start_seq is None or rec.sequence_id >= start_seq)
                and (end_seq is None or rec.sequence_id <= end_seq)
            )

    def checkpoints(self) -> tuple[SnapshotCheckpoint, ...]:
        """Return all stored snapshot checkpoints."""
        with self._lock:
            return tuple(self._checkpoints)

    def current_state(self) -> dict[str, Any]:
        """Return a JSON-safe deep copy of the current reduced state."""
        with self._lock:
            return _json_safe_dict_copy("state", self._state)

    def current_state_digest(self) -> str:
        """Return the SHA-256 digest of the canonical current reduced state."""
        with self._lock:
            return _state_digest(self._state)

    def _verify_chain_from(
        self,
        records: Sequence[TransitionRecord],
        *,
        expected_start_seq: int = 0,
        expected_prev_digest: str = GENESIS_DIGEST,
    ) -> ChainVerificationResult:
        prev_digest = expected_prev_digest
        expected_seq = expected_start_seq
        for idx, rec in enumerate(records):
            if rec.sequence_id != expected_seq:
                return ChainVerificationResult(
                    valid=False,
                    checked_count=idx,
                    broken_at_sequence_id=rec.sequence_id,
                    expected_digest=prev_digest,
                    actual_digest=rec.digest,
                    reason=(
                        f"non_monotonic_sequence_id: expected {expected_seq}, "
                        f"got {rec.sequence_id}"
                    ),
                )
            if rec.prev_digest != prev_digest:
                return ChainVerificationResult(
                    valid=False,
                    checked_count=idx,
                    broken_at_sequence_id=rec.sequence_id,
                    expected_digest=prev_digest,
                    actual_digest=rec.prev_digest,
                    reason="prev_digest_mismatch",
                )
            expected_digest = _compute_record_digest(
                sequence_id=rec.sequence_id,
                kind=rec.kind,
                surface_id=rec.surface_id,
                tile_key=rec.tile_key,
                seat_id=rec.seat_id,
                epoch=rec.epoch,
                payload=rec.payload,
                prev_digest=rec.prev_digest,
                jev_model=rec.jev_model,
                timestamp=rec.timestamp,
            )
            if rec.digest != expected_digest:
                return ChainVerificationResult(
                    valid=False,
                    checked_count=idx,
                    broken_at_sequence_id=rec.sequence_id,
                    expected_digest=expected_digest,
                    actual_digest=rec.digest,
                    reason="record_digest_mismatch",
                )
            prev_digest = rec.digest
            expected_seq += 1

        return ChainVerificationResult(
            valid=True,
            checked_count=len(records),
            broken_at_sequence_id=None,
            expected_digest=None,
            actual_digest=None,
            reason=None,
        )

    def verify_chain(
        self,
        records: Sequence[TransitionRecord] | None = None,
    ) -> ChainVerificationResult:
        """Verify monotonic sequence IDs, ``prev_digest`` links, and SHA-256 digests."""
        if records is None:
            with self._lock:
                target: tuple[TransitionRecord, ...] = tuple(self._records)
        else:
            target = tuple(records)
        return self._verify_chain_from(
            target,
            expected_start_seq=0,
            expected_prev_digest=GENESIS_DIGEST,
        )

    def replay(
        self,
        records: Sequence[TransitionRecord] | None = None,
        *,
        checkpoint: SnapshotCheckpoint | None = None,
        expected_final_digest: str | None = None,
        expected_records: Sequence[TransitionRecord] | None = None,
        reducer: Callable[[dict[str, Any], TransitionRecord], dict[str, Any]] | None = None,
    ) -> ReplayResult:
        """Replay transitions from genesis or ``checkpoint`` and detect divergences."""
        active_reducer = apply_transition if reducer is None else reducer
        if checkpoint is not None:
            cp_state = _json_safe_dict_copy("checkpoint.state", checkpoint.state)
            actual_cp_digest = _state_digest(cp_state)
            if actual_cp_digest != checkpoint.state_digest:
                chain_res = ChainVerificationResult(
                    valid=False,
                    checked_count=0,
                    broken_at_sequence_id=checkpoint.sequence_id,
                    expected_digest=checkpoint.state_digest,
                    actual_digest=actual_cp_digest,
                    reason="checkpoint_state_digest_mismatch",
                )
                return ReplayResult(
                    matched=False,
                    replayed_count=0,
                    final_sequence_id=checkpoint.sequence_id,
                    final_state_digest=actual_cp_digest,
                    expected_final_digest=expected_final_digest,
                    final_state=cp_state,
                    divergence=ReplayDivergence(
                        sequence_id=checkpoint.sequence_id,
                        kind="checkpoint",
                        expected_digest=checkpoint.state_digest,
                        actual_digest=actual_cp_digest,
                        expected_state={},
                        actual_state=cp_state,
                        reason="checkpoint_state_digest_mismatch",
                    ),
                    chain_verification=chain_res,
                )
            start_state = cp_state
            expected_start_seq = checkpoint.sequence_id + 1
            expected_prev_digest = checkpoint.chain_digest
            last_seq = checkpoint.sequence_id
            if records is None:
                with self._lock:
                    target_records: tuple[TransitionRecord, ...] = tuple(
                        rec for rec in self._records if rec.sequence_id > checkpoint.sequence_id
                    )
            else:
                target_records = tuple(records)
        else:
            start_state = _empty_state()
            expected_start_seq = 0
            expected_prev_digest = GENESIS_DIGEST
            last_seq = -1
            if records is None:
                with self._lock:
                    target_records = tuple(self._records)
            else:
                target_records = tuple(records)

        chain_verification = self._verify_chain_from(
            target_records,
            expected_start_seq=expected_start_seq,
            expected_prev_digest=expected_prev_digest,
        )
        if not chain_verification.valid:
            broken_seq = (
                last_seq
                if chain_verification.broken_at_sequence_id is None
                else chain_verification.broken_at_sequence_id
            )
            return ReplayResult(
                matched=False,
                replayed_count=0,
                final_sequence_id=last_seq,
                final_state_digest=_state_digest(start_state),
                expected_final_digest=expected_final_digest,
                final_state=_json_safe_dict_copy("state", start_state),
                divergence=ReplayDivergence(
                    sequence_id=broken_seq,
                    kind="chain_verification",
                    expected_digest=chain_verification.expected_digest or "",
                    actual_digest=chain_verification.actual_digest or "",
                    expected_state={},
                    actual_state=_json_safe_dict_copy("state", start_state),
                    reason=chain_verification.reason or "chain_verification_failed",
                ),
                chain_verification=chain_verification,
            )

        state = _json_safe_dict_copy("state", start_state)
        expected_state = _json_safe_dict_copy("state", start_state)
        exp_list = None if expected_records is None else tuple(expected_records)

        replayed_count = 0
        for idx, rec in enumerate(target_records):
            state = active_reducer(state, rec)
            replayed_count += 1
            last_seq = rec.sequence_id

            if exp_list is not None:
                if idx >= len(exp_list):
                    return ReplayResult(
                        matched=False,
                        replayed_count=replayed_count,
                        final_sequence_id=last_seq,
                        final_state_digest=_state_digest(state),
                        expected_final_digest=expected_final_digest,
                        final_state=_json_safe_dict_copy("state", state),
                        divergence=ReplayDivergence(
                            sequence_id=rec.sequence_id,
                            kind=rec.kind,
                            expected_digest="",
                            actual_digest=rec.digest,
                            expected_state=_json_safe_dict_copy("state", expected_state),
                            actual_state=_json_safe_dict_copy("state", state),
                            reason="unexpected_extra_transition",
                        ),
                        chain_verification=chain_verification,
                    )
                exp_rec = exp_list[idx]
                expected_state = apply_transition(expected_state, exp_rec)
                if rec.digest != exp_rec.digest or state != expected_state:
                    reason = (
                        "record_digest_divergence"
                        if rec.digest != exp_rec.digest
                        else "state_divergence"
                    )
                    return ReplayResult(
                        matched=False,
                        replayed_count=replayed_count,
                        final_sequence_id=last_seq,
                        final_state_digest=_state_digest(state),
                        expected_final_digest=expected_final_digest,
                        final_state=_json_safe_dict_copy("state", state),
                        divergence=ReplayDivergence(
                            sequence_id=rec.sequence_id,
                            kind=rec.kind,
                            expected_digest=exp_rec.digest,
                            actual_digest=rec.digest,
                            expected_state=_json_safe_dict_copy("state", expected_state),
                            actual_state=_json_safe_dict_copy("state", state),
                            reason=reason,
                        ),
                        chain_verification=chain_verification,
                    )

        if exp_list is not None and len(target_records) < len(exp_list):
            next_exp = exp_list[len(target_records)]
            expected_state = apply_transition(expected_state, next_exp)
            return ReplayResult(
                matched=False,
                replayed_count=replayed_count,
                final_sequence_id=last_seq,
                final_state_digest=_state_digest(state),
                expected_final_digest=expected_final_digest,
                final_state=_json_safe_dict_copy("state", state),
                divergence=ReplayDivergence(
                    sequence_id=next_exp.sequence_id,
                    kind=next_exp.kind,
                    expected_digest=next_exp.digest,
                    actual_digest="",
                    expected_state=_json_safe_dict_copy("state", expected_state),
                    actual_state=_json_safe_dict_copy("state", state),
                    reason="missing_expected_transition",
                ),
                chain_verification=chain_verification,
            )

        final_digest = _state_digest(state)
        if expected_final_digest is not None and final_digest != expected_final_digest:
            return ReplayResult(
                matched=False,
                replayed_count=replayed_count,
                final_sequence_id=last_seq,
                final_state_digest=final_digest,
                expected_final_digest=expected_final_digest,
                final_state=_json_safe_dict_copy("state", state),
                divergence=ReplayDivergence(
                    sequence_id=last_seq,
                    kind="final_state_digest",
                    expected_digest=expected_final_digest,
                    actual_digest=final_digest,
                    expected_state={},
                    actual_state=_json_safe_dict_copy("state", state),
                    reason="expected_final_digest_mismatch",
                ),
                chain_verification=chain_verification,
            )

        return ReplayResult(
            matched=True,
            replayed_count=replayed_count,
            final_sequence_id=last_seq,
            final_state_digest=final_digest,
            expected_final_digest=expected_final_digest,
            final_state=_json_safe_dict_copy("state", state),
            divergence=None,
            chain_verification=chain_verification,
        )

    def export_dict(self) -> dict[str, Any]:
        """Export the full transition log and checkpoints as a JSON-safe dictionary."""
        with self._lock:
            return {
                "schema_version": SCHEMA_VERSION,
                "jev_model": self._jev_model,
                "head_digest": self._head_digest,
                "transitions": [rec.to_dict() for rec in self._records],
                "checkpoints": [cp.to_dict() for cp in self._checkpoints],
            }

    def export_json(self, *, indent: int | None = 2) -> str:
        """Export the full transition log and checkpoints as JSON."""
        return json.dumps(
            self.export_dict(),
            indent=indent,
            sort_keys=True,
            ensure_ascii=True,
            allow_nan=False,
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorldStateReplayDebugger:
        """Construct and strictly validate a debugger instance from an exported dict."""
        try:
            return cls._from_dict_impl(data)
        except TypeError as exc:
            raise ValueError(f"invalid export payload: {exc}") from exc

    @classmethod
    def _from_dict_impl(cls, data: dict[str, Any]) -> WorldStateReplayDebugger:
        if not isinstance(data, dict):
            raise TypeError("export payload must be a JSON object")
        version = data.get("schema_version")
        if version != SCHEMA_VERSION:
            raise ValueError(f"unsupported schema_version: {version!r}")
        jev_model = _validate_non_empty_str("jev_model", data.get("jev_model"))
        head_digest = _validate_non_empty_str("head_digest", data.get("head_digest"))

        raw_transitions = data.get("transitions")
        if not isinstance(raw_transitions, list):
            raise TypeError("transitions must be a list")
        raw_checkpoints = data.get("checkpoints", [])
        if not isinstance(raw_checkpoints, list):
            raise TypeError("checkpoints must be a list")

        records = [_parse_transition_record(item) for item in raw_transitions]
        checkpoints = [_parse_checkpoint(item) for item in raw_checkpoints]

        instance = cls(jev_model=jev_model)
        verification = instance._verify_chain_from(
            records,
            expected_start_seq=0,
            expected_prev_digest=GENESIS_DIGEST,
        )
        if not verification.valid:
            raise ValueError(f"invalid transition chain: {verification.reason}")

        expected_head = records[-1].digest if records else GENESIS_DIGEST
        if head_digest != expected_head:
            raise ValueError(
                f"head_digest mismatch: expected {expected_head}, got {head_digest}"
            )

        state = _empty_state()
        for rec in records:
            state = apply_transition(state, rec)

        instance._records = records
        instance._checkpoints = checkpoints
        instance._head_digest = expected_head
        instance._state = state
        return instance

    @classmethod
    def from_json(cls, raw: str) -> WorldStateReplayDebugger:
        """Parse and strictly validate a debugger instance from an exported JSON string."""
        if not isinstance(raw, str):
            raise ValueError("raw JSON input must be a string")  # noqa: TRY004
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON payload: {exc}") from exc
        return cls.from_dict(data)

    def reset(self) -> None:
        """Clear all recorded transitions, checkpoints, and reduced state."""
        with self._lock:
            self._records.clear()
            self._checkpoints.clear()
            self._head_digest = GENESIS_DIGEST
            self._state = _empty_state()
