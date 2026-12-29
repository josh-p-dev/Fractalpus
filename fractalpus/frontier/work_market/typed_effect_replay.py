"""Typed-Effect Deterministic Replay Parity Harness.

Executes algebraic typed effects (ReadEffect, WriteEffect, EmitEffect,
LeaseEffect, ClockEffect) against an explicit state container, produces a
SHA-256 hash-chained effect log and canonical state-root commitment, and
verifies deterministic replay parity fail-closed against tampering,
non-deterministic read drift, or unauthorized side-effect injection.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from typing import Any

GENESIS_EFFECT_HASH = "0" * 64
ALLOWED_EFFECT_TYPES: frozenset[str] = frozenset({"read", "write", "emit", "lease", "clock"})


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def _sha256_hex(obj: Any) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def compute_entry_hash(
    seq: int,
    prev_hash: str,
    effect_type: str,
    payload: dict[str, Any],
) -> str:
    return _sha256_hex(
        {
            "seq": seq,
            "prev_hash": prev_hash,
            "effect_type": effect_type,
            "payload": payload,
        }
    )


@dataclass(frozen=True)
class ReadEffect:
    key: str
    expected_value: Any
    observed_hash: str = ""
    actor: str = "system"
    effect_type: str = "read"

    def payload(self) -> dict[str, Any]:
        obs_hash = self.observed_hash or _sha256_hex(self.expected_value)
        return {
            "key": self.key,
            "expected_value": self.expected_value,
            "observed_hash": obs_hash,
            "actor": self.actor,
        }


@dataclass(frozen=True)
class WriteEffect:
    key: str
    value: Any
    actor: str = "system"
    effect_type: str = "write"

    def payload(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "value": self.value,
            "actor": self.actor,
        }


@dataclass(frozen=True)
class EmitEffect:
    topic: str
    payload_data: dict[str, Any]
    actor: str = "system"
    effect_type: str = "emit"

    def payload(self) -> dict[str, Any]:
        return {
            "topic": self.topic,
            "payload": self.payload_data,
            "actor": self.actor,
        }


@dataclass(frozen=True)
class LeaseEffect:
    action: str  # acquire | release | expire
    resource: str
    holder: str
    lease_id: str
    actor: str = "system"
    effect_type: str = "lease"

    def payload(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "resource": self.resource,
            "holder": self.holder,
            "lease_id": self.lease_id,
            "actor": self.actor,
        }


@dataclass(frozen=True)
class ClockEffect:
    delta_ms: int
    timestamp_ms: int | None = None
    actor: str = "system"
    effect_type: str = "clock"

    def payload(self) -> dict[str, Any]:
        return {
            "delta_ms": self.delta_ms,
            "timestamp_ms": self.timestamp_ms,
            "actor": self.actor,
        }


TypedEffect = ReadEffect | WriteEffect | EmitEffect | LeaseEffect | ClockEffect


@dataclass
class ReplayState:
    kv_store: dict[str, Any] = field(default_factory=dict)
    active_leases: dict[str, dict[str, str]] = field(default_factory=dict)
    emitted_events: list[dict[str, Any]] = field(default_factory=list)
    clock_ms: int = 0

    def clone(self) -> ReplayState:
        return ReplayState(
            kv_store=copy.deepcopy(self.kv_store),
            active_leases=copy.deepcopy(self.active_leases),
            emitted_events=copy.deepcopy(self.emitted_events),
            clock_ms=int(self.clock_ms),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kv_store": self.kv_store,
            "active_leases": self.active_leases,
            "emitted_events": self.emitted_events,
            "clock_ms": self.clock_ms,
        }


def compute_state_root(state: ReplayState) -> str:
    """Compute deterministic SHA-256 commitment over canonical ReplayState."""
    return _sha256_hex(state.to_dict())


@dataclass(frozen=True)
class EffectLogEntry:
    seq: int
    prev_hash: str
    entry_hash: str
    effect_type: str
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "effect_type": self.effect_type,
            "payload": self.payload,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EffectLogEntry:
        return cls(
            seq=int(data["seq"]),
            prev_hash=str(data["prev_hash"]),
            entry_hash=str(data["entry_hash"]),
            effect_type=str(data["effect_type"]),
            payload=dict(data["payload"]),
        )


@dataclass(frozen=True)
class LiveRunResult:
    initial_state_hash: str
    final_state: ReplayState
    state_hash: str
    effect_log: tuple[EffectLogEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "initial_state_hash": self.initial_state_hash,
            "final_state": self.final_state.to_dict(),
            "state_hash": self.state_hash,
            "effect_log": [e.to_dict() for e in self.effect_log],
        }


@dataclass(frozen=True)
class ReplayParityResult:
    parity_ok: bool
    expected_state_hash: str
    replay_state_hash: str
    replayed_count: int
    violations: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "parity_ok": self.parity_ok,
            "expected_state_hash": self.expected_state_hash,
            "replay_state_hash": self.replay_state_hash,
            "replayed_count": self.replayed_count,
            "violations": list(self.violations),
        }


def _apply_payload(
    state: ReplayState,
    effect_type: str,
    payload: dict[str, Any],
) -> str | None:
    """Apply a single validated effect payload to state. Returns violation string or None."""
    if effect_type == "read":
        key = str(payload["key"])
        actual = state.kv_store.get(key)
        expected = payload.get("expected_value")
        expected_hash = str(payload.get("observed_hash", ""))
        actual_hash = _sha256_hex(actual)
        if actual != expected or (expected_hash and actual_hash != expected_hash):
            return f"read_observation_mismatch:{key}"
        return None

    if effect_type == "write":
        key = str(payload["key"])
        state.kv_store[key] = copy.deepcopy(payload["value"])
        return None

    if effect_type == "emit":
        state.emitted_events.append(
            {
                "topic": str(payload["topic"]),
                "payload": copy.deepcopy(payload["payload"]),
                "actor": str(payload.get("actor", "system")),
            }
        )
        return None

    if effect_type == "lease":
        action = str(payload["action"])
        resource = str(payload["resource"])
        holder = str(payload["holder"])
        lease_id = str(payload["lease_id"])
        if action == "acquire":
            existing = state.active_leases.get(resource)
            if existing is not None and existing.get("lease_id") != lease_id:
                return f"lease_conflict:{resource}"
            state.active_leases[resource] = {"holder": holder, "lease_id": lease_id}
            return None
        if action in ("release", "expire"):
            existing = state.active_leases.get(resource)
            if existing is None or existing.get("lease_id") != lease_id:
                return f"lease_not_held:{resource}:{lease_id}"
            del state.active_leases[resource]
            return None
        return f"invalid_lease_action:{action}"

    if effect_type == "clock":
        delta_ms = int(payload["delta_ms"])
        if delta_ms < 0:
            return f"negative_clock_delta:{delta_ms}"
        state.clock_ms += delta_ms
        ts = payload.get("timestamp_ms")
        if ts is not None and int(ts) != state.clock_ms:
            return f"clock_timestamp_mismatch:expected={ts},actual={state.clock_ms}"
        return None

    return f"unauthorized_effect_type:{effect_type}"


class EffectExecutor:
    """Executes typed effects live and emits a hash-chained immutable EffectLogEntry stream."""

    def execute_live(
        self,
        initial_state: ReplayState,
        effects: Sequence[TypedEffect],
    ) -> LiveRunResult:
        state = initial_state.clone()
        initial_hash = compute_state_root(state)
        entries: list[EffectLogEntry] = []
        prev_hash = GENESIS_EFFECT_HASH

        for seq, effect in enumerate(effects):
            effect_type = effect.effect_type
            if effect_type not in ALLOWED_EFFECT_TYPES:
                raise ValueError(f"Unauthorized effect type: {effect_type}")
            payload = effect.payload()
            if effect_type == "clock" and payload.get("timestamp_ms") is None:
                payload = dict(payload)
                payload["timestamp_ms"] = state.clock_ms + int(payload["delta_ms"])
            violation = _apply_payload(state, effect_type, payload)
            if violation is not None:
                raise ValueError(f"Live effect execution failed at seq={seq}: {violation}")
            entry_hash = compute_entry_hash(seq, prev_hash, effect_type, payload)
            entries.append(
                EffectLogEntry(
                    seq=seq,
                    prev_hash=prev_hash,
                    entry_hash=entry_hash,
                    effect_type=effect_type,
                    payload=payload,
                )
            )
            prev_hash = entry_hash

        return LiveRunResult(
            initial_state_hash=initial_hash,
            final_state=state,
            state_hash=compute_state_root(state),
            effect_log=tuple(entries),
        )


def verify_replay_parity(
    initial_state: ReplayState,
    effect_log: Sequence[EffectLogEntry],
    expected_state_hash: str,
    allowed_effect_types: AbstractSet[str] | None = None,
) -> ReplayParityResult:
    """Deterministically replay an effect log and verify SHA-256 state-root parity fail-closed."""
    allowed = (
        frozenset(allowed_effect_types)
        if allowed_effect_types is not None
        else ALLOWED_EFFECT_TYPES
    )
    state = initial_state.clone()
    violations: list[str] = []
    expected_prev = GENESIS_EFFECT_HASH
    replayed = 0

    for idx, entry in enumerate(effect_log):
        if entry.seq != idx:
            violations.append(f"seq_mismatch:expected={idx},actual={entry.seq}")
            break
        if entry.prev_hash != expected_prev:
            violations.append(f"prev_hash_mismatch:seq={idx}")
            break
        recomputed = compute_entry_hash(
            entry.seq,
            entry.prev_hash,
            entry.effect_type,
            entry.payload,
        )
        if entry.entry_hash != recomputed:
            violations.append(f"entry_hash_tampered:seq={idx}")
            break
        if entry.effect_type not in allowed:
            violations.append(f"unauthorized_effect_type:{entry.effect_type}:seq={idx}")
            break

        err = _apply_payload(state, entry.effect_type, entry.payload)
        if err is not None:
            violations.append(f"{err}:seq={idx}")
            break

        expected_prev = entry.entry_hash
        replayed += 1

    replay_hash = compute_state_root(state)
    if not violations and replay_hash != expected_state_hash:
        violations.append(
            f"state_root_mismatch:expected={expected_state_hash},actual={replay_hash}"
        )

    return ReplayParityResult(
        parity_ok=(len(violations) == 0 and replay_hash == expected_state_hash),
        expected_state_hash=expected_state_hash,
        replay_state_hash=replay_hash,
        replayed_count=replayed,
        violations=tuple(violations),
    )
