"""Epic G-1 collective-IQ primitives: stigmergic blackboard, graveyard, crossover, and peer ledger.

Pure Python 3.10+ standard-library implementation with zero third-party dependencies.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import time
from typing import Any, Callable, Iterable, Sequence

from fractalpus.stigmergic_board.privacy import sanitize_public_text
from fractalpus.storage_io import atomic_write_json, file_lock

__all__ = [
    "ENTRY_KINDS",
    "DEFAULT_INJECTION_BUDGET_CHARS",
    "SCAR_STATUSES",
    "LWWRegister",
    "ORSet",
    "PNCounter",
    "DeltaCRDTState",
    "BlackboardEntry",
    "DeliveryRecord",
    "StigmergicBlackboard",
    "CausalScar",
    "CausalGraveyard",
    "PlanBranch",
    "DistinguishingInput",
    "CrossoverResult",
    "PlanCrossoverEngine",
    "ExecutionReceipt",
    "PeerAuditRecord",
    "CivicReputationEvent",
    "PeerReputationLedger",
    "publish_civic_event_to_blackboard",
]

ENTRY_KINDS: frozenset[str] = frozenset(
    {"hypothesis", "verdict", "peer_signal", "attestation", "dispute"}
)
DEFAULT_INJECTION_BUDGET_CHARS: int = 799
SCAR_STATUSES: frozenset[str] = frozenset({"active", "quarantined", "invalidated"})
_DEFAULT_LOCK_TIMEOUT_S: float = 30.0

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value


def _require_finite_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite real number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{field_name} must be finite")
    return result


def _require_positive_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field_name} must be a positive integer")
    return value


def _require_non_negative_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be a non-negative integer")
    return value


def _require_budget(max_chars: Any, field_name: str = "max_injection_chars") -> int:
    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise ValueError(f"{field_name} must be an integer with 0 < {field_name} < 800")
    if max_chars <= 0 or max_chars >= 800:
        raise ValueError(f"{field_name} must satisfy 0 < {field_name} < 800, got {max_chars}")
    return max_chars


def _read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def _canonical_tie_key(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=repr)


def _epoch_to_utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# 0. Lock-Backed δ-CRDT Primitives
# ---------------------------------------------------------------------------


class LWWRegister:
    """Last-Write-Wins Register ordered by ``(timestamp, node_id, tie_key)``."""

    def __init__(
        self,
        value: Any = None,
        timestamp: float = float("-inf"),
        node_id: str = "",
        *,
        _dirty: bool = False,
    ) -> None:
        self._value: Any = value
        self.timestamp: float = float(timestamp)
        self.node_id: str = node_id
        self._dirty: bool = _dirty

    @property
    def value(self) -> Any:
        return self._value

    def _order_key(self) -> tuple[float, str, str]:
        return (self.timestamp, self.node_id, _canonical_tie_key(self._value))

    def set(self, value: Any, timestamp: float, node_id: str) -> bool:
        ts = _require_finite_float(timestamp, "timestamp")
        nid = _require_non_empty_str(node_id, "node_id")
        candidate_key = (ts, nid, _canonical_tie_key(value))
        if candidate_key > self._order_key():
            self._value = value
            self.timestamp = ts
            self.node_id = nid
            self._dirty = True
            return True
        return False

    def delta(self) -> LWWRegister:
        out = LWWRegister(
            value=self._value,
            timestamp=self.timestamp,
            node_id=self.node_id,
            _dirty=False,
        )
        self._dirty = False
        return out

    def merge(self, other: LWWRegister) -> LWWRegister:
        if not isinstance(other, LWWRegister):
            raise ValueError("other must be an LWWRegister")
        if other._order_key() > self._order_key():
            self._value = other._value
            self.timestamp = other.timestamp
            self.node_id = other.node_id
            self._dirty = True
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "value": self._value,
            "timestamp": None if math.isinf(self.timestamp) else float(self.timestamp),
            "node_id": self.node_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LWWRegister:
        if not isinstance(data, dict):
            raise ValueError("LWWRegister data must be a dict")
        raw_ts = data.get("timestamp")
        ts = float("-inf") if raw_ts is None else _require_finite_float(raw_ts, "timestamp")
        raw_nid = data.get("node_id", "")
        if not isinstance(raw_nid, str):
            raise ValueError("node_id must be a string")
        return cls(
            value=data.get("value"),
            timestamp=ts,
            node_id=raw_nid,
            _dirty=False,
        )


class ORSet:
    """Add-wins Observed-Remove Set keyed by unique ``(node_id, dot)`` add tags."""

    def __init__(self) -> None:
        self._entries: dict[Any, set[tuple[str, int]]] = {}
        self._tombstones: set[tuple[str, int]] = set()
        self._clocks: dict[str, int] = {}
        self._dirty_entries: dict[Any, set[tuple[str, int]]] = {}
        self._dirty_tombstones: set[tuple[str, int]] = set()

    def _is_dirty(self) -> bool:
        return bool(self._dirty_entries or self._dirty_tombstones)

    def add(self, elem: Any, node_id: str, dot: int | None = None) -> tuple[str, int]:
        nid = _require_non_empty_str(node_id, "node_id")
        if dot is None:
            next_dot = self._clocks.get(nid, 0) + 1
        else:
            next_dot = _require_non_negative_int(dot, "dot")
        if next_dot > self._clocks.get(nid, 0):
            self._clocks[nid] = next_dot
        tag = (nid, next_dot)
        if tag not in self._tombstones:
            self._entries.setdefault(elem, set()).add(tag)
            self._dirty_entries.setdefault(elem, set()).add(tag)
        return tag

    def remove(self, elem: Any) -> None:
        tags = self._entries.pop(elem, None)
        if not tags:
            return
        self._tombstones.update(tags)
        self._dirty_tombstones.update(tags)
        if elem in self._dirty_entries:
            self._dirty_entries[elem].difference_update(tags)
            if not self._dirty_entries[elem]:
                self._dirty_entries.pop(elem, None)

    def elements(self) -> set[Any]:
        return {
            elem for elem, tags in self._entries.items() if tags - self._tombstones
        }

    def delta(self) -> ORSet:
        out = ORSet()
        if self._is_dirty():
            for elem, tags in self._dirty_entries.items():
                if tags:
                    out._entries[elem] = set(tags)
            out._tombstones = set(self._dirty_tombstones)
            touched_nodes = {t[0] for t in out._tombstones}
            for tags in out._entries.values():
                touched_nodes.update(t[0] for t in tags)
            for nid in touched_nodes:
                if nid in self._clocks:
                    out._clocks[nid] = self._clocks[nid]
            self._dirty_entries.clear()
            self._dirty_tombstones.clear()
        else:
            for elem, tags in self._entries.items():
                live = tags - self._tombstones
                if live:
                    out._entries[elem] = set(live)
            out._tombstones = set(self._tombstones)
            out._clocks = dict(self._clocks)
        return out

    def merge(self, other: ORSet) -> ORSet:
        if not isinstance(other, ORSet):
            raise ValueError("other must be an ORSet")
        new_tombs = other._tombstones - self._tombstones
        if new_tombs:
            self._tombstones.update(new_tombs)
            self._dirty_tombstones.update(new_tombs)
        for nid, clock in other._clocks.items():
            if clock > self._clocks.get(nid, 0):
                self._clocks[nid] = clock
        for elem, tags in other._entries.items():
            live = tags - self._tombstones
            if live:
                dest = self._entries.setdefault(elem, set())
                added = live - dest
                if added:
                    dest.update(added)
                    self._dirty_entries.setdefault(elem, set()).update(added)
        if self._tombstones:
            empty_elems: list[Any] = []
            for elem, tags in self._entries.items():
                tags.difference_update(self._tombstones)
                if not tags:
                    empty_elems.append(elem)
            for elem in empty_elems:
                del self._entries[elem]
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "entries": [
                {
                    "elem": elem,
                    "tags": [[nid, dot] for nid, dot in sorted(tags)],
                }
                for elem, tags in self._entries.items()
                if tags - self._tombstones
            ],
            "tombstones": [[nid, dot] for nid, dot in sorted(self._tombstones)],
            "clocks": dict(self._clocks),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ORSet:
        if not isinstance(data, dict):
            raise ValueError("ORSet data must be a dict")
        raw_tombs = data.get("tombstones", [])
        raw_clocks = data.get("clocks", {})
        raw_entries = data.get("entries", [])
        if not isinstance(raw_tombs, list):
            raise ValueError("ORSet tombstones must be a list")
        if not isinstance(raw_clocks, dict):
            raise ValueError("ORSet clocks must be a dict")
        if not isinstance(raw_entries, list):
            raise ValueError("ORSet entries must be a list")
        orset = cls()
        for raw_tomb in raw_tombs:
            if not isinstance(raw_tomb, (list, tuple)) or len(raw_tomb) != 2:
                raise ValueError("ORSet tombstone must be a 2-element sequence")
            t_nid = _require_non_empty_str(raw_tomb[0], "tombstone node_id")
            t_dot = _require_non_negative_int(raw_tomb[1], "tombstone dot")
            orset._tombstones.add((t_nid, t_dot))
        for nid, clock in raw_clocks.items():
            orset._clocks[_require_non_empty_str(nid, "clock node_id")] = (
                _require_non_negative_int(clock, "clock")
            )
        for item in raw_entries:
            if not isinstance(item, dict) or "elem" not in item:
                raise ValueError("ORSet entry must be a dict with 'elem'")
            elem = item["elem"]
            raw_tags = item.get("tags", [])
            if not isinstance(raw_tags, list):
                raise ValueError("ORSet entry tags must be a list")
            tags: set[tuple[str, int]] = set()
            for t in raw_tags:
                if not isinstance(t, (list, tuple)) or len(t) != 2:
                    raise ValueError("ORSet tag must be a 2-element sequence")
                tag = (
                    _require_non_empty_str(t[0], "tag node_id"),
                    _require_non_negative_int(t[1], "tag dot"),
                )
                if tag not in orset._tombstones:
                    tags.add(tag)
            if tags:
                orset._entries[elem] = tags
        return orset


class PNCounter:
    """Positive-Negative Grow-Only Counter map keyed by ``node_id``."""

    def __init__(self) -> None:
        self._pos: dict[str, int] = {}
        self._neg: dict[str, int] = {}
        self._dirty_pos: set[str] = set()
        self._dirty_neg: set[str] = set()

    def _is_dirty(self) -> bool:
        return bool(self._dirty_pos or self._dirty_neg)

    def increment(self, node_id: str, amount: int = 1) -> None:
        nid = _require_non_empty_str(node_id, "node_id")
        amt = _require_non_negative_int(amount, "amount")
        self._pos[nid] = self._pos.get(nid, 0) + amt
        self._dirty_pos.add(nid)

    def decrement(self, node_id: str, amount: int = 1) -> None:
        nid = _require_non_empty_str(node_id, "node_id")
        amt = _require_non_negative_int(amount, "amount")
        self._neg[nid] = self._neg.get(nid, 0) + amt
        self._dirty_neg.add(nid)

    @property
    def value(self) -> int:
        return sum(self._pos.values()) - sum(self._neg.values())

    def delta(self) -> PNCounter:
        out = PNCounter()
        if self._is_dirty():
            for nid in self._dirty_pos:
                out._pos[nid] = self._pos[nid]
            for nid in self._dirty_neg:
                out._neg[nid] = self._neg[nid]
            self._dirty_pos.clear()
            self._dirty_neg.clear()
        else:
            out._pos = dict(self._pos)
            out._neg = dict(self._neg)
        return out

    def merge(self, other: PNCounter) -> PNCounter:
        if not isinstance(other, PNCounter):
            raise ValueError("other must be a PNCounter")
        for nid, val in other._pos.items():
            if val > self._pos.get(nid, 0):
                self._pos[nid] = val
                self._dirty_pos.add(nid)
        for nid, val in other._neg.items():
            if val > self._neg.get(nid, 0):
                self._neg[nid] = val
                self._dirty_neg.add(nid)
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "pos": dict(self._pos),
            "neg": dict(self._neg),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PNCounter:
        if not isinstance(data, dict):
            raise ValueError("PNCounter data must be a dict")
        raw_pos = data.get("pos", {})
        raw_neg = data.get("neg", {})
        if not isinstance(raw_pos, dict) or not isinstance(raw_neg, dict):
            raise ValueError("PNCounter pos and neg must be dicts")
        counter = cls()
        for nid, val in raw_pos.items():
            counter._pos[_require_non_empty_str(nid, "pos node_id")] = (
                _require_non_negative_int(val, "pos")
            )
        for nid, val in raw_neg.items():
            counter._neg[_require_non_empty_str(nid, "neg node_id")] = (
                _require_non_negative_int(val, "neg")
            )
        return counter


class DeltaCRDTState:
    """Bundled δ-CRDT state with lock-backed atomic persistence."""

    def __init__(
        self,
        registers: dict[str, LWWRegister] | None = None,
        sets: dict[str, ORSet] | None = None,
        counters: dict[str, PNCounter] | None = None,
    ) -> None:
        self.registers: dict[str, LWWRegister] = dict(registers) if registers else {}
        self.sets: dict[str, ORSet] = dict(sets) if sets else {}
        self.counters: dict[str, PNCounter] = dict(counters) if counters else {}

    def _has_dirty(self) -> bool:
        return (
            any(r._dirty for r in self.registers.values())
            or any(s._is_dirty() for s in self.sets.values())
            or any(c._is_dirty() for c in self.counters.values())
        )

    def delta(self) -> DeltaCRDTState:
        if self._has_dirty():
            regs = {k: v.delta() for k, v in self.registers.items() if v._dirty}
            sets = {k: v.delta() for k, v in self.sets.items() if v._is_dirty()}
            ctrs = {k: v.delta() for k, v in self.counters.items() if v._is_dirty()}
            return DeltaCRDTState(registers=regs, sets=sets, counters=ctrs)
        return DeltaCRDTState(
            registers={k: v.delta() for k, v in self.registers.items()},
            sets={k: v.delta() for k, v in self.sets.items()},
            counters={k: v.delta() for k, v in self.counters.items()},
        )

    def merge(self, other: DeltaCRDTState) -> DeltaCRDTState:
        if not isinstance(other, DeltaCRDTState):
            raise ValueError("other must be a DeltaCRDTState")
        for key, reg in other.registers.items():
            if key in self.registers:
                self.registers[key].merge(reg)
            else:
                self.registers[key] = LWWRegister(
                    value=reg._value,
                    timestamp=reg.timestamp,
                    node_id=reg.node_id,
                    _dirty=True,
                )
        for key, orset in other.sets.items():
            if key in self.sets:
                self.sets[key].merge(orset)
            else:
                new_set = ORSet()
                new_set.merge(orset)
                self.sets[key] = new_set
        for key, ctr in other.counters.items():
            if key in self.counters:
                self.counters[key].merge(ctr)
            else:
                new_ctr = PNCounter()
                new_ctr.merge(ctr)
                self.counters[key] = new_ctr
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "registers": {k: v.to_dict() for k, v in self.registers.items()},
            "sets": {k: v.to_dict() for k, v in self.sets.items()},
            "counters": {k: v.to_dict() for k, v in self.counters.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DeltaCRDTState:
        if not isinstance(data, dict):
            raise ValueError("DeltaCRDTState data must be a dict")
        raw_regs = data.get("registers", {})
        raw_sets = data.get("sets", {})
        raw_ctrs = data.get("counters", {})
        if not isinstance(raw_regs, dict) or not isinstance(raw_sets, dict) or not isinstance(raw_ctrs, dict):
            raise ValueError("DeltaCRDTState registers, sets, and counters must be dicts")
        regs = {
            _require_non_empty_str(k, "register key"): LWWRegister.from_dict(v)
            for k, v in raw_regs.items()
        }
        sets = {
            _require_non_empty_str(k, "set key"): ORSet.from_dict(v)
            for k, v in raw_sets.items()
        }
        ctrs = {
            _require_non_empty_str(k, "counter key"): PNCounter.from_dict(v)
            for k, v in raw_ctrs.items()
        }
        return cls(registers=regs, sets=sets, counters=ctrs)

    def save(self, path: Path | str, *, timeout_s: float = _DEFAULT_LOCK_TIMEOUT_S) -> None:
        target = Path(path)
        with file_lock(target, timeout_s=timeout_s):
            atomic_write_json(target, self.to_dict())

    @classmethod
    def load(cls, path: Path | str) -> DeltaCRDTState:
        return cls.from_dict(_read_json(Path(path)))

    @classmethod
    def transact(
        cls,
        path: Path | str,
        fn: Callable[[DeltaCRDTState], Any],
        *,
        timeout_s: float = _DEFAULT_LOCK_TIMEOUT_S,
    ) -> Any:
        target = Path(path)
        with file_lock(target, timeout_s=timeout_s):
            if target.exists():
                state = cls.from_dict(_read_json(target))
            else:
                state = cls()
            result = fn(state)
            if isinstance(result, DeltaCRDTState) and result is not state:
                state.merge(result)
            atomic_write_json(target, state.to_dict())
            return result if result is not None else state


def _tokenize(text: str) -> frozenset[str]:
    return frozenset(_TOKEN_RE.findall(text.lower()))


def _jaccard_distance(left: frozenset[str], right: frozenset[str]) -> float:
    union = left | right
    if not union:
        return 0.0
    return 1.0 - (len(left & right) / len(union))


# ---------------------------------------------------------------------------
# 1. TTL-Decayed, Salience-Ranked Stigmergic Blackboard
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BlackboardEntry:
    artifact_id: str
    kind: str
    author_id: str
    summary: str
    salience: float
    created_at: float
    ttl_seconds: float
    scope_tags: tuple[str, ...] = ()
    payload: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _require_non_empty_str(self.artifact_id, "artifact_id")
        _require_non_empty_str(self.author_id, "author_id")
        if self.kind not in ENTRY_KINDS:
            raise ValueError(f"kind must be one of {sorted(ENTRY_KINDS)}, got {self.kind!r}")
        salience = _require_finite_float(self.salience, "salience")
        if salience < 0.0 or salience > 1.0:
            raise ValueError(f"salience must be in [0.0, 1.0], got {salience}")
        _require_finite_float(self.created_at, "created_at")
        ttl = _require_finite_float(self.ttl_seconds, "ttl_seconds")
        if ttl <= 0.0:
            raise ValueError(f"ttl_seconds must be > 0, got {ttl}")
        if not isinstance(self.summary, str):
            raise ValueError("summary must be a string")
        object.__setattr__(self, "scope_tags", tuple(self.scope_tags))
        if not isinstance(self.payload, dict):
            raise ValueError("payload must be a dict")

    def is_expired(self, now: float) -> bool:
        ts = _require_finite_float(now, "now")
        return ts >= self.created_at + self.ttl_seconds

    def ttl_decay_factor(self, now: float) -> float:
        ts = _require_finite_float(now, "now")
        if ts >= self.created_at + self.ttl_seconds:
            return 0.0
        age = ts - self.created_at
        return max(0.0, min(1.0, 1.0 - (age / self.ttl_seconds)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "kind": self.kind,
            "author_id": self.author_id,
            "summary": self.summary,
            "salience": float(self.salience),
            "created_at": float(self.created_at),
            "ttl_seconds": float(self.ttl_seconds),
            "scope_tags": list(self.scope_tags),
            "payload": self.payload,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BlackboardEntry:
        if not isinstance(data, dict):
            raise ValueError("BlackboardEntry data must be a dict")
        raw_payload = data.get("payload", {})
        if not isinstance(raw_payload, dict):
            raise ValueError("BlackboardEntry payload must be a dict")
        raw_tags = data.get("scope_tags", ())
        if not isinstance(raw_tags, (list, tuple)):
            raise ValueError("BlackboardEntry scope_tags must be a list or tuple")
        return cls(
            artifact_id=data["artifact_id"],
            kind=data["kind"],
            author_id=data["author_id"],
            summary=data["summary"],
            salience=data["salience"],
            created_at=data["created_at"],
            ttl_seconds=data["ttl_seconds"],
            scope_tags=tuple(raw_tags),
            payload=dict(raw_payload),
        )


@dataclass
class DeliveryRecord:
    artifact_id: str
    consumer_id: str
    delivered_at: float
    consumed_at: float | None = None

    def __post_init__(self) -> None:
        _require_non_empty_str(self.artifact_id, "artifact_id")
        _require_non_empty_str(self.consumer_id, "consumer_id")
        _require_finite_float(self.delivered_at, "delivered_at")
        if self.consumed_at is not None:
            _require_finite_float(self.consumed_at, "consumed_at")

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "consumer_id": self.consumer_id,
            "delivered_at": float(self.delivered_at),
            "consumed_at": None if self.consumed_at is None else float(self.consumed_at),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DeliveryRecord:
        if not isinstance(data, dict):
            raise ValueError("DeliveryRecord data must be a dict")
        return cls(
            artifact_id=data["artifact_id"],
            consumer_id=data["consumer_id"],
            delivered_at=data["delivered_at"],
            consumed_at=data.get("consumed_at"),
        )


def _default_ranker(entry: BlackboardEntry, now: float) -> float:
    return float(entry.salience) * entry.ttl_decay_factor(now)


class StigmergicBlackboard:
    def __init__(
        self,
        path: Path | str | None = None,
        ranker: Callable[[BlackboardEntry, float], float] | None = None,
        max_injection_chars: int = DEFAULT_INJECTION_BUDGET_CHARS,
    ) -> None:
        self.max_injection_chars = _require_budget(max_injection_chars, "max_injection_chars")
        self.path: Path | None = Path(path) if path is not None else None
        self._ranker: Callable[[BlackboardEntry, float], float] = (
            ranker if ranker is not None else _default_ranker
        )
        self._entries: dict[str, BlackboardEntry] = {}
        self._deliveries: dict[tuple[str, str], DeliveryRecord] = {}

    def _merge_disk_into_state(self, data: dict[str, Any]) -> None:
        for raw_entry in data.get("entries", []):
            entry = BlackboardEntry.from_dict(raw_entry)
            if entry.artifact_id not in self._entries:
                self._entries[entry.artifact_id] = entry
        for raw_delivery in data.get("deliveries", []):
            rec = DeliveryRecord.from_dict(raw_delivery)
            key = (rec.artifact_id, rec.consumer_id)
            local = self._deliveries.get(key)
            if local is None:
                self._deliveries[key] = rec
            elif local.consumed_at is None and rec.consumed_at is not None:
                self._deliveries[key] = DeliveryRecord(
                    artifact_id=local.artifact_id,
                    consumer_id=local.consumer_id,
                    delivered_at=min(local.delivered_at, rec.delivered_at),
                    consumed_at=rec.consumed_at,
                )

    def _build_payload(self) -> dict[str, Any]:
        return {
            "version": 1,
            "max_injection_chars": self.max_injection_chars,
            "entries": [entry.to_dict() for entry in self._entries.values()],
            "deliveries": [rec.to_dict() for rec in self._deliveries.values()],
        }

    def publish(self, entry: BlackboardEntry) -> BlackboardEntry:
        if not isinstance(entry, BlackboardEntry):
            raise ValueError("entry must be a BlackboardEntry")
        if self.path is None:
            self._entries[entry.artifact_id] = entry
            return entry
        with file_lock(self.path, timeout_s=_DEFAULT_LOCK_TIMEOUT_S):
            if self.path.exists():
                self._merge_disk_into_state(_read_json(self.path))
            self._entries[entry.artifact_id] = entry
            atomic_write_json(self.path, self._build_payload())
        return entry

    def deliver(
        self, artifact_id: str, consumer_id: str, now: float | None = None
    ) -> DeliveryRecord:
        _require_non_empty_str(consumer_id, "consumer_id")
        ts = time.time() if now is None else _require_finite_float(now, "now")
        key = (artifact_id, consumer_id)

        def _apply() -> DeliveryRecord:
            if artifact_id not in self._entries:
                raise KeyError(f"Unknown artifact_id: {artifact_id!r}")
            existing = self._deliveries.get(key)
            if existing is not None:
                record = DeliveryRecord(
                    artifact_id=artifact_id,
                    consumer_id=consumer_id,
                    delivered_at=existing.delivered_at,
                    consumed_at=existing.consumed_at,
                )
            else:
                record = DeliveryRecord(
                    artifact_id=artifact_id,
                    consumer_id=consumer_id,
                    delivered_at=ts,
                    consumed_at=None,
                )
            self._deliveries[key] = record
            return record

        if self.path is None:
            return _apply()
        with file_lock(self.path, timeout_s=_DEFAULT_LOCK_TIMEOUT_S):
            if self.path.exists():
                self._merge_disk_into_state(_read_json(self.path))
            record = _apply()
            atomic_write_json(self.path, self._build_payload())
        return record

    def acknowledge_consumed(
        self, artifact_id: str, consumer_id: str, now: float | None = None
    ) -> DeliveryRecord:
        _require_non_empty_str(consumer_id, "consumer_id")
        ts = time.time() if now is None else _require_finite_float(now, "now")
        key = (artifact_id, consumer_id)

        def _apply() -> DeliveryRecord:
            if artifact_id not in self._entries:
                raise KeyError(f"Unknown artifact_id: {artifact_id!r}")
            existing = self._deliveries.get(key)
            if existing is None:
                raise ValueError(
                    f"Cannot acknowledge undelivered artifact {artifact_id!r} for consumer {consumer_id!r}"
                )
            record = DeliveryRecord(
                artifact_id=artifact_id,
                consumer_id=consumer_id,
                delivered_at=existing.delivered_at,
                consumed_at=ts,
            )
            self._deliveries[key] = record
            return record

        if self.path is None:
            return _apply()
        with file_lock(self.path, timeout_s=_DEFAULT_LOCK_TIMEOUT_S):
            if self.path.exists():
                self._merge_disk_into_state(_read_json(self.path))
            record = _apply()
            atomic_write_json(self.path, self._build_payload())
        return record

    def pending_for_consumer(
        self,
        consumer_id: str,
        now: float | None = None,
        include_delivered_unconsumed: bool = True,
    ) -> list[BlackboardEntry]:
        _require_non_empty_str(consumer_id, "consumer_id")
        ts = time.time() if now is None else _require_finite_float(now, "now")
        pending: list[BlackboardEntry] = []
        for entry in self._entries.values():
            if entry.is_expired(ts):
                continue
            record = self._deliveries.get((entry.artifact_id, consumer_id))
            if record is not None:
                if record.consumed_at is not None:
                    continue
                if not include_delivered_unconsumed:
                    continue
            pending.append(entry)
        pending.sort(key=lambda e: (-e.created_at, e.artifact_id))
        return pending

    def query_ranked(
        self,
        *,
        now: float | None = None,
        k: int = 5,
        consumer_id: str | None = None,
        scope_tags: Iterable[str] | None = None,
        kinds: Iterable[str] | None = None,
        exclude_consumed: bool = False,
    ) -> list[BlackboardEntry]:
        ts = time.time() if now is None else _require_finite_float(now, "now")
        if k <= 0:
            return []
        scope_filter = frozenset(scope_tags) if scope_tags is not None else None
        kind_filter = frozenset(kinds) if kinds is not None else None

        candidates: list[BlackboardEntry] = []
        for entry in self._entries.values():
            # Filter expired entries FIRST so even adversarial rankers cannot resurrect stale entries.
            if entry.is_expired(ts):
                continue
            if kind_filter is not None and entry.kind not in kind_filter:
                continue
            if scope_filter is not None and not (scope_filter & frozenset(entry.scope_tags)):
                continue
            if exclude_consumed and consumer_id is not None:
                rec = self._deliveries.get((entry.artifact_id, consumer_id))
                if rec is not None and rec.consumed_at is not None:
                    continue
            candidates.append(entry)

        scored: list[tuple[float, BlackboardEntry]] = []
        for entry in candidates:
            score = _require_finite_float(self._ranker(entry, ts), "ranker score")
            scored.append((score, entry))

        scored.sort(key=lambda item: (-item[0], -item[1].created_at, item[1].artifact_id))
        return [entry for _, entry in scored[:k]]

    def render_injection(
        self,
        *,
        now: float | None = None,
        consumer_id: str | None = None,
        max_chars: int | None = None,
        k: int = 10,
        scope_tags: Iterable[str] | None = None,
    ) -> str:
        budget = (
            self.max_injection_chars
            if max_chars is None
            else _require_budget(max_chars, "max_chars")
        )
        ts = time.time() if now is None else _require_finite_float(now, "now")
        entries = self.query_ranked(
            now=ts,
            k=k,
            consumer_id=consumer_id,
            scope_tags=scope_tags,
        )
        if not entries:
            return ""

        lines: list[str] = []
        used = 0
        for entry in entries:
            sep_len = 1 if lines else 0
            remaining = budget - used - sep_len
            if remaining <= 0:
                break
            prefix = f"[{entry.kind}:{entry.artifact_id}] "
            summary_clean = " ".join(entry.summary.split())
            line = f"{prefix}{summary_clean}"
            if len(line) > remaining:
                if remaining <= len(prefix) + 3:
                    continue
                avail = remaining - len(prefix) - 3
                line = f"{prefix}{summary_clean[:avail]}..."
            lines.append(line)
            used += sep_len + len(line)

        return "\n".join(lines)

    def save(self) -> None:
        if self.path is None:
            raise ValueError("Cannot save StigmergicBlackboard without a configured path")
        with file_lock(self.path, timeout_s=_DEFAULT_LOCK_TIMEOUT_S):
            if self.path.exists():
                self._merge_disk_into_state(_read_json(self.path))
            atomic_write_json(self.path, self._build_payload())

    @classmethod
    def load(
        cls,
        path: Path | str,
        ranker: Callable[[BlackboardEntry, float], float] | None = None,
    ) -> StigmergicBlackboard:
        file_path = Path(path)
        data = _read_json(file_path)
        board = cls(
            path=file_path,
            ranker=ranker,
            max_injection_chars=data.get("max_injection_chars", DEFAULT_INJECTION_BUDGET_CHARS),
        )
        for raw_entry in data.get("entries", []):
            entry = BlackboardEntry.from_dict(raw_entry)
            board._entries[entry.artifact_id] = entry
        for raw_delivery in data.get("deliveries", []):
            rec = DeliveryRecord.from_dict(raw_delivery)
            board._deliveries[(rec.artifact_id, rec.consumer_id)] = rec
        return board


# ---------------------------------------------------------------------------
# 2. Bi-Temporal Causal Episodic Graveyard
# ---------------------------------------------------------------------------


@dataclass
class CausalScar:
    scar_id: str
    signature: str
    summary: str
    valid_at: float
    invalid_at: float | None = None
    parent_scar_id: str | None = None
    caused_by: tuple[str, ...] = ()
    episode_id: str = ""
    scope_tags: tuple[str, ...] = ()
    e_value: float = 1.0
    status: str = "active"
    true_prevent_count: int = 0
    false_alarm_count: int = 0
    t_valid: str | None = None
    t_invalid: str | None = None
    t_tx_ingested: str | None = None
    superseded_by: str | None = None
    parent_record_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_non_empty_str(self.scar_id, "scar_id")
        _require_non_empty_str(self.signature, "signature")
        if self.status not in SCAR_STATUSES:
            raise ValueError(f"status must be one of {sorted(SCAR_STATUSES)}, got {self.status!r}")
        valid_at = _require_finite_float(self.valid_at, "valid_at")
        if self.invalid_at is not None:
            invalid_at = _require_finite_float(self.invalid_at, "invalid_at")
            if invalid_at < valid_at:
                raise ValueError(
                    f"invalid_at ({invalid_at}) must be >= valid_at ({valid_at})"
                )
        e_val = _require_finite_float(self.e_value, "e_value")
        if e_val <= 0.0:
            raise ValueError(f"e_value must be > 0, got {e_val}")
        _require_non_negative_int(self.true_prevent_count, "true_prevent_count")
        _require_non_negative_int(self.false_alarm_count, "false_alarm_count")
        self.caused_by = tuple(self.caused_by)
        self.scope_tags = tuple(self.scope_tags)
        if self.t_valid is None:
            self.t_valid = _epoch_to_utc_iso(valid_at)
        if self.t_invalid is None and self.invalid_at is not None:
            self.t_invalid = _epoch_to_utc_iso(self.invalid_at)
        if self.t_tx_ingested is None:
            self.t_tx_ingested = self.t_valid
        merged_parents: list[str] = []
        for pid in self.parent_record_ids:
            if pid and pid not in merged_parents:
                merged_parents.append(str(pid))
        if self.parent_scar_id and self.parent_scar_id not in merged_parents:
            merged_parents.append(self.parent_scar_id)
        for cid in self.caused_by:
            if cid and cid not in merged_parents:
                merged_parents.append(str(cid))
        self.parent_record_ids = tuple(merged_parents)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scar_id": self.scar_id,
            "signature": self.signature,
            "summary": self.summary,
            "valid_at": float(self.valid_at),
            "invalid_at": None if self.invalid_at is None else float(self.invalid_at),
            "parent_scar_id": self.parent_scar_id,
            "caused_by": list(self.caused_by),
            "episode_id": self.episode_id,
            "scope_tags": list(self.scope_tags),
            "e_value": float(self.e_value),
            "status": self.status,
            "true_prevent_count": int(self.true_prevent_count),
            "false_alarm_count": int(self.false_alarm_count),
            "t_valid": self.t_valid,
            "t_invalid": self.t_invalid,
            "t_tx_ingested": self.t_tx_ingested,
            "superseded_by": self.superseded_by,
            "parent_record_ids": list(self.parent_record_ids),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CausalScar:
        if not isinstance(data, dict):
            raise ValueError("CausalScar data must be a dict")
        if not isinstance(data.get("summary"), str):
            raise ValueError("CausalScar summary must be a string")
        return cls(
            scar_id=data["scar_id"],
            signature=data["signature"],
            summary=data["summary"],
            valid_at=data["valid_at"],
            invalid_at=data.get("invalid_at"),
            parent_scar_id=data.get("parent_scar_id"),
            caused_by=tuple(data.get("caused_by", ())),
            episode_id=data.get("episode_id", ""),
            scope_tags=tuple(data.get("scope_tags", ())),
            e_value=data.get("e_value", 1.0),
            status=data.get("status", "active"),
            true_prevent_count=data.get("true_prevent_count", 0),
            false_alarm_count=data.get("false_alarm_count", 0),
            t_valid=data.get("t_valid"),
            t_invalid=data.get("t_invalid"),
            t_tx_ingested=data.get("t_tx_ingested"),
            superseded_by=data.get("superseded_by"),
            parent_record_ids=tuple(data.get("parent_record_ids", ())),
        )


class CausalGraveyard:
    def __init__(
        self,
        path: Path | str | None = None,
        quarantine_threshold: float = 20.0,
    ) -> None:
        threshold = _require_finite_float(quarantine_threshold, "quarantine_threshold")
        if threshold <= 0.0:
            raise ValueError(f"quarantine_threshold must be > 0, got {threshold}")
        self.quarantine_threshold: float = threshold
        self.path: Path | None = Path(path) if path is not None else None
        self._scars: dict[str, CausalScar] = {}

    @staticmethod
    def _has_cycle_with_candidate(
        scars: dict[str, CausalScar], candidate: CausalScar
    ) -> bool:
        """Iterative 3-color DFS over both ``parent_scar_id`` and ``caused_by`` edges.

        Accepts valid diamond DAGs while rejecting self-, 2-, and multi-hop cycles
        without mutating ``scars``.
        """

        def _neighbors(node_id: str) -> list[str]:
            node = candidate if node_id == candidate.scar_id else scars.get(node_id)
            if node is None:
                return []
            out: list[str] = []
            if node.parent_scar_id is not None:
                out.append(node.parent_scar_id)
            out.extend(node.caused_by)
            return out

        # 0 = unvisited (absent), 1 = visiting (on active stack), 2 = visited (done)
        color: dict[str, int] = {}
        stack: list[tuple[str, bool]] = [(candidate.scar_id, False)]
        while stack:
            node_id, exiting = stack.pop()
            if exiting:
                color[node_id] = 2
                continue
            state = color.get(node_id, 0)
            if state == 2:
                continue
            if state == 1:
                return True
            color[node_id] = 1
            stack.append((node_id, True))
            for nbr in _neighbors(node_id):
                nbr_state = color.get(nbr, 0)
                if nbr_state == 1:
                    return True
                if nbr_state == 0:
                    stack.append((nbr, False))
        return False

    def _merge_disk_into_state(self, data: dict[str, Any]) -> None:
        for raw_scar in data.get("scars", []):
            scar = CausalScar.from_dict(raw_scar)
            if scar.scar_id not in self._scars:
                self._scars[scar.scar_id] = scar

    def _build_payload(self) -> dict[str, Any]:
        return {
            "version": 1,
            "quarantine_threshold": self.quarantine_threshold,
            "scars": [scar.to_dict() for scar in self._scars.values()],
        }

    def record_scar(self, scar: CausalScar) -> CausalScar:
        if not isinstance(scar, CausalScar):
            raise ValueError("scar must be a CausalScar")
        if self.path is None:
            if self._has_cycle_with_candidate(self._scars, scar):
                raise ValueError(
                    f"Causal cycle detected involving scar_id={scar.scar_id!r}"
                )
            self._scars[scar.scar_id] = scar
            return scar
        with file_lock(self.path, timeout_s=_DEFAULT_LOCK_TIMEOUT_S):
            merged = dict(self._scars)
            if self.path.exists():
                for raw_scar in _read_json(self.path).get("scars", []):
                    disk_scar = CausalScar.from_dict(raw_scar)
                    if disk_scar.scar_id not in merged:
                        merged[disk_scar.scar_id] = disk_scar
            if self._has_cycle_with_candidate(merged, scar):
                raise ValueError(
                    f"Causal cycle detected involving scar_id={scar.scar_id!r}"
                )
            merged[scar.scar_id] = scar
            self._scars = merged
            atomic_write_json(self.path, self._build_payload())
        return scar

    def invalidate_scar(
        self,
        scar_id: str,
        invalid_at: float,
        *,
        superseded_by: str | None = None,
    ) -> CausalScar:
        inv_ts = _require_finite_float(invalid_at, "invalid_at")

        def _apply() -> CausalScar:
            scar = self._scars.get(scar_id)
            if scar is None:
                raise KeyError(f"Unknown scar_id: {scar_id!r}")
            if inv_ts < scar.valid_at:
                raise ValueError(
                    f"invalid_at ({inv_ts}) must be >= valid_at ({scar.valid_at})"
                )
            scar.invalid_at = inv_ts
            scar.t_invalid = _epoch_to_utc_iso(inv_ts)
            if superseded_by is not None:
                scar.superseded_by = superseded_by
            scar.status = "invalidated"
            return scar

        if self.path is None:
            return _apply()
        with file_lock(self.path, timeout_s=_DEFAULT_LOCK_TIMEOUT_S):
            if self.path.exists():
                self._merge_disk_into_state(_read_json(self.path))
            scar = _apply()
            atomic_write_json(self.path, self._build_payload())
        return scar

    def is_valid_at(self, scar: CausalScar, at_time: float) -> bool:
        ts = _require_finite_float(at_time, "at_time")
        return scar.valid_at <= ts and (scar.invalid_at is None or ts < scar.invalid_at)

    def update_guard_e_value(
        self,
        scar_id: str,
        *,
        false_positive: bool,
        lr_fp: float = 2.5,
        lr_tp: float = 0.5,
    ) -> CausalScar:
        fp_mult = _require_finite_float(lr_fp, "lr_fp")
        tp_mult = _require_finite_float(lr_tp, "lr_tp")
        if fp_mult <= 0.0:
            raise ValueError(f"lr_fp must be > 0, got {fp_mult}")
        if tp_mult <= 0.0:
            raise ValueError(f"lr_tp must be > 0, got {tp_mult}")
        if not isinstance(false_positive, bool):
            raise ValueError("false_positive must be a bool")

        def _apply() -> CausalScar:
            scar = self._scars.get(scar_id)
            if scar is None:
                raise KeyError(f"Unknown scar_id: {scar_id!r}")
            if false_positive:
                scar.e_value *= fp_mult
                scar.false_alarm_count += 1
            else:
                scar.e_value *= tp_mult
                scar.true_prevent_count += 1
            if scar.e_value >= self.quarantine_threshold and scar.status == "active":
                scar.status = "quarantined"
            return scar

        if self.path is None:
            return _apply()
        with file_lock(self.path, timeout_s=_DEFAULT_LOCK_TIMEOUT_S):
            if self.path.exists():
                self._merge_disk_into_state(_read_json(self.path))
            scar = _apply()
            atomic_write_json(self.path, self._build_payload())
        return scar

    def query_active(
        self,
        *,
        at_time: float | None = None,
        scope_tags: Iterable[str] | None = None,
        include_quarantined: bool = False,
    ) -> list[CausalScar]:
        ts = time.time() if at_time is None else _require_finite_float(at_time, "at_time")
        scope_filter = frozenset(scope_tags) if scope_tags is not None else None

        results: list[CausalScar] = []
        for scar in self._scars.values():
            if not self.is_valid_at(scar, ts):
                continue
            if scar.status == "quarantined" and not include_quarantined:
                continue
            if scope_filter is not None and not (scope_filter & frozenset(scar.scope_tags)):
                continue
            results.append(scar)

        results.sort(key=lambda s: (s.valid_at, s.scar_id))
        return results

    def causal_ancestry(self, scar_id: str) -> list[CausalScar]:
        scar = self._scars.get(scar_id)
        if scar is None:
            raise KeyError(f"Unknown scar_id: {scar_id!r}")
        ancestry: list[CausalScar] = []
        visited: set[str] = {scar_id}
        cur_id = scar.parent_scar_id
        while cur_id is not None and cur_id not in visited:
            visited.add(cur_id)
            parent = self._scars.get(cur_id)
            if parent is None:
                break
            ancestry.append(parent)
            cur_id = parent.parent_scar_id
        return ancestry

    def causal_descendants(self, scar_id: str) -> list[CausalScar]:
        if scar_id not in self._scars:
            raise KeyError(f"Unknown scar_id: {scar_id!r}")
        children_map: dict[str, list[str]] = {}
        for s in self._scars.values():
            if s.parent_scar_id is not None:
                children_map.setdefault(s.parent_scar_id, []).append(s.scar_id)
            for cause_id in s.caused_by:
                children_map.setdefault(cause_id, []).append(s.scar_id)

        visited: set[str] = {scar_id}
        queue: deque[str] = deque([scar_id])
        descendants: list[CausalScar] = []
        while queue:
            cur = queue.popleft()
            for child_id in children_map.get(cur, ()):
                if child_id in visited:
                    continue
                visited.add(child_id)
                child = self._scars.get(child_id)
                if child is not None:
                    descendants.append(child)
                    queue.append(child_id)

        descendants.sort(key=lambda s: (s.valid_at, s.scar_id))
        return descendants

    def save(self) -> None:
        if self.path is None:
            raise ValueError("Cannot save CausalGraveyard without a configured path")
        with file_lock(self.path, timeout_s=_DEFAULT_LOCK_TIMEOUT_S):
            if self.path.exists():
                self._merge_disk_into_state(_read_json(self.path))
            atomic_write_json(self.path, self._build_payload())

    @classmethod
    def load(cls, path: Path | str) -> CausalGraveyard:
        file_path = Path(path)
        data = _read_json(file_path)
        graveyard = cls(
            path=file_path,
            quarantine_threshold=data.get("quarantine_threshold", 20.0),
        )
        for raw_scar in data.get("scars", []):
            scar = CausalScar.from_dict(raw_scar)
            graveyard._scars[scar.scar_id] = scar
        return graveyard


# ---------------------------------------------------------------------------
# 3. PlanSearch + S* Distinguishing-Input Crossover Engine
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlanBranch:
    branch_id: str
    plan_summary: str
    mechanisms: tuple[str, ...]
    candidate_fn: Callable[[Any], Any]
    confidence: float = 0.5

    def __post_init__(self) -> None:
        _require_non_empty_str(self.branch_id, "branch_id")
        if not isinstance(self.plan_summary, str):
            raise ValueError("plan_summary must be a string")
        object.__setattr__(self, "mechanisms", tuple(self.mechanisms))
        if not callable(self.candidate_fn):
            raise ValueError("candidate_fn must be callable")
        conf = _require_finite_float(self.confidence, "confidence")
        if conf < 0.0 or conf > 1.0:
            raise ValueError(f"confidence must be in [0.0, 1.0], got {conf}")


@dataclass(frozen=True)
class DistinguishingInput:
    input_id: str
    payload: Any
    expected_predicate: Callable[[Any], bool]
    description: str = ""

    def __post_init__(self) -> None:
        _require_non_empty_str(self.input_id, "input_id")
        if not callable(self.expected_predicate):
            raise ValueError("expected_predicate must be callable")
        if not isinstance(self.description, str):
            raise ValueError("description must be a string")


@dataclass(frozen=True)
class CrossoverResult:
    selected_branch_id: str
    branch_scores: dict[str, int]
    distinguishing_witnesses: tuple[str, ...]
    colmad_rounds_executed: int
    evidence_saturated: bool
    synthesized_mechanisms: tuple[str, ...]
    order_invariant_digest: str


def _eval_branch_on_input(
    branch: PlanBranch, probe: DistinguishingInput
) -> tuple[bool, str]:
    try:
        result = branch.candidate_fn(probe.payload)
    except Exception as exc:  # noqa: BLE001
        err_sig = json.dumps(["ERR", type(exc).__name__, str(exc)], sort_keys=True)
        return False, err_sig
    sig = json.dumps(["OK", result], sort_keys=True, default=repr)
    try:
        passed = bool(probe.expected_predicate(result))
    except Exception:  # noqa: BLE001
        passed = False
    return passed, sig


class PlanCrossoverEngine:
    def diversify_plans(
        self,
        branches: Sequence[PlanBranch],
        min_jaccard_distance: float = 0.25,
    ) -> list[PlanBranch]:
        min_dist = _require_finite_float(min_jaccard_distance, "min_jaccard_distance")
        if min_dist < 0.0 or min_dist > 1.0:
            raise ValueError(
                f"min_jaccard_distance must be in [0.0, 1.0], got {min_dist}"
            )
        canonical = sorted(branches, key=lambda b: b.branch_id)
        kept: list[PlanBranch] = []
        kept_tokens: list[frozenset[str]] = []
        for branch in canonical:
            tokens = _tokenize(branch.plan_summary)
            if all(_jaccard_distance(tokens, prev) >= min_dist for prev in kept_tokens):
                kept.append(branch)
                kept_tokens.append(tokens)
        return kept

    def find_distinguishing_inputs(
        self,
        branches: Sequence[PlanBranch],
        probe_inputs: Sequence[DistinguishingInput],
    ) -> list[DistinguishingInput]:
        canonical_branches = sorted(branches, key=lambda b: b.branch_id)
        canonical_inputs = sorted(probe_inputs, key=lambda i: i.input_id)
        distinguishing: list[DistinguishingInput] = []
        for probe in canonical_inputs:
            outcomes = {
                _eval_branch_on_input(branch, probe)
                for branch in canonical_branches
            }
            if len(outcomes) > 1:
                distinguishing.append(probe)
        return distinguishing

    def evaluate_and_crossover(
        self,
        branches: Sequence[PlanBranch],
        probe_inputs: Sequence[DistinguishingInput],
        *,
        max_colmad_rounds: int = 1,
    ) -> CrossoverResult:
        if isinstance(max_colmad_rounds, bool) or max_colmad_rounds != 1:
            raise ValueError(
                f"max_colmad_rounds must be strictly 1 (1-pass ColMAD), got {max_colmad_rounds!r}"
            )
        if not branches:
            raise ValueError("branches must not be empty")
        if not probe_inputs:
            raise ValueError("probe_inputs must not be empty")

        seen_branch_ids: set[str] = set()
        for branch in branches:
            if branch.branch_id in seen_branch_ids:
                raise ValueError(f"Duplicate branch_id: {branch.branch_id!r}")
            seen_branch_ids.add(branch.branch_id)

        seen_input_ids: set[str] = set()
        for probe in probe_inputs:
            if probe.input_id in seen_input_ids:
                raise ValueError(f"Duplicate input_id: {probe.input_id!r}")
            seen_input_ids.add(probe.input_id)

        canonical_branches = sorted(branches, key=lambda b: b.branch_id)
        canonical_inputs = sorted(probe_inputs, key=lambda i: i.input_id)

        pass_matrix: dict[str, dict[str, bool]] = {b.branch_id: {} for b in canonical_branches}
        witness_ids: list[str] = []

        for probe in canonical_inputs:
            outcomes: set[tuple[bool, str]] = set()
            for branch in canonical_branches:
                passed, sig = _eval_branch_on_input(branch, probe)
                pass_matrix[branch.branch_id][probe.input_id] = passed
                outcomes.add((passed, sig))
            if len(outcomes) > 1:
                witness_ids.append(probe.input_id)

        witness_set = frozenset(witness_ids)
        branch_scores: dict[str, int] = {}
        ranking_rows: list[tuple[int, int, str, PlanBranch]] = []

        for branch in canonical_branches:
            results_map = pass_matrix[branch.branch_id]
            pass_count = sum(1 for passed in results_map.values() if passed)
            distinguishing_pass_count = sum(
                1 for wid in witness_set if results_map.get(wid, False)
            )
            branch_scores[branch.branch_id] = pass_count
            ranking_rows.append(
                (-pass_count, -distinguishing_pass_count, branch.branch_id, branch)
            )

        ranking_rows.sort(key=lambda row: (row[0], row[1], row[2]))
        best_neg_pass, _, selected_branch_id, _ = ranking_rows[0]
        best_pass_count = -best_neg_pass

        synthesized: list[str] = []
        seen_mechanisms: set[str] = set()
        if best_pass_count > 0:
            top_branches = [
                branch
                for branch in canonical_branches
                if branch_scores[branch.branch_id] == best_pass_count
            ]
            for branch in top_branches:
                for mech in branch.mechanisms:
                    if mech not in seen_mechanisms:
                        seen_mechanisms.add(mech)
                        synthesized.append(mech)

        distinguishing_witnesses = tuple(witness_ids)
        synthesized_mechanisms = tuple(synthesized)
        sorted_scores = {k: branch_scores[k] for k in sorted(branch_scores)}

        digest_payload = {
            "selected_branch_id": selected_branch_id,
            "branch_scores": sorted_scores,
            "distinguishing_witnesses": list(distinguishing_witnesses),
            "colmad_rounds_executed": 1,
            "evidence_saturated": True,
            "synthesized_mechanisms": list(synthesized_mechanisms),
        }
        canonical_json = json.dumps(digest_payload, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()

        return CrossoverResult(
            selected_branch_id=selected_branch_id,
            branch_scores=sorted_scores,
            distinguishing_witnesses=distinguishing_witnesses,
            colmad_rounds_executed=1,
            evidence_saturated=True,
            synthesized_mechanisms=synthesized_mechanisms,
            order_invariant_digest=digest,
        )


# ---------------------------------------------------------------------------
# 4. Civic Peer Accountability Ledger
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExecutionReceipt:
    exit_code: int
    failing_test: str
    output_text: str
    output_sha256: str

    def is_valid_counterexample(self) -> bool:
        if isinstance(self.exit_code, bool) or not isinstance(self.exit_code, int):
            return False
        if self.exit_code == 0:
            return False
        if not isinstance(self.failing_test, str) or not self.failing_test.strip():
            return False
        if not isinstance(self.output_text, str) or not isinstance(self.output_sha256, str):
            return False
        computed = hashlib.sha256(self.output_text.encode("utf-8")).hexdigest()
        return computed == self.output_sha256

    def to_dict(self) -> dict[str, Any]:
        return {
            "exit_code": int(self.exit_code),
            "failing_test": self.failing_test,
            "output_text": self.output_text,
            "output_sha256": self.output_sha256,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ExecutionReceipt:
        if not isinstance(data, dict):
            raise ValueError("ExecutionReceipt data must be a dict")
        return cls(
            exit_code=data["exit_code"],
            failing_test=data["failing_test"],
            output_text=data["output_text"],
            output_sha256=data["output_sha256"],
        )


@dataclass(frozen=True)
class PeerAuditRecord:
    audit_id: str
    reviewer_id: str
    pr_id: str
    predicted_defect_prob: float
    claimed_defect: bool
    actual_defect: bool | None = None
    receipt: ExecutionReceipt | None = None
    bounty_awarded: float = 0.0
    brier_score: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "reviewer_id": self.reviewer_id,
            "pr_id": self.pr_id,
            "predicted_defect_prob": float(self.predicted_defect_prob),
            "claimed_defect": bool(self.claimed_defect),
            "actual_defect": self.actual_defect,
            "receipt": None if self.receipt is None else self.receipt.to_dict(),
            "bounty_awarded": float(self.bounty_awarded),
            "brier_score": None if self.brier_score is None else float(self.brier_score),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PeerAuditRecord:
        if not isinstance(data, dict):
            raise ValueError("PeerAuditRecord data must be a dict")
        raw_receipt = data.get("receipt")
        return cls(
            audit_id=data["audit_id"],
            reviewer_id=data["reviewer_id"],
            pr_id=data["pr_id"],
            predicted_defect_prob=data["predicted_defect_prob"],
            claimed_defect=data["claimed_defect"],
            actual_defect=data.get("actual_defect"),
            receipt=None if raw_receipt is None else ExecutionReceipt.from_dict(raw_receipt),
            bounty_awarded=data.get("bounty_awarded", 0.0),
            brier_score=data.get("brier_score"),
        )


@dataclass(frozen=True)
class CivicReputationEvent:
    event_id: str
    actor_id: str
    event_type: str
    delta: float
    timestamp: str
    pr_id: str | None = None
    issue_number: int | None = None
    evidence_ref: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _require_non_empty_str(self.event_id, "event_id")
        _require_non_empty_str(self.actor_id, "actor_id")
        _require_non_empty_str(self.event_type, "event_type")
        _require_finite_float(self.delta, "delta")
        _require_non_empty_str(self.timestamp, "timestamp")
        if not isinstance(self.metadata, dict):
            raise ValueError("metadata must be a dict")

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "actor_id": self.actor_id,
            "event_type": self.event_type,
            "delta": self.delta,
            "timestamp": self.timestamp,
            "pr_id": self.pr_id,
            "issue_number": self.issue_number,
            "evidence_ref": self.evidence_ref,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CivicReputationEvent:
        if not isinstance(data, dict):
            raise ValueError("CivicReputationEvent data must be a dict")
        raw_meta = data.get("metadata", {})
        if not isinstance(raw_meta, dict):
            raise ValueError("CivicReputationEvent metadata must be a dict")
        return cls(
            event_id=data["event_id"],
            actor_id=data["actor_id"],
            event_type=data["event_type"],
            delta=_require_finite_float(data["delta"], "delta"),
            timestamp=data["timestamp"],
            pr_id=data.get("pr_id"),
            issue_number=data.get("issue_number"),
            evidence_ref=data.get("evidence_ref", ""),
            metadata=dict(raw_meta),
        )


class PeerReputationLedger:
    def __init__(
        self,
        path: Path | str | None = None,
        initial_reputation: float = 1.0,
        min_reputation: float = 0.05,
        max_reputation: float = 2.0,
        max_audits_per_pr: int = 1,
        base_bounty: float = 10.0,
        slot_decay: float = 0.5,
        bounty_floor: float = 0.5,
    ) -> None:
        min_rep = _require_finite_float(min_reputation, "min_reputation")
        max_rep = _require_finite_float(max_reputation, "max_reputation")
        init_rep = _require_finite_float(initial_reputation, "initial_reputation")
        if min_rep <= 0.0:
            raise ValueError(f"min_reputation must be > 0, got {min_rep}")
        if max_rep < min_rep:
            raise ValueError(
                f"max_reputation ({max_rep}) must be >= min_reputation ({min_rep})"
            )
        if init_rep < min_rep or init_rep > max_rep:
            raise ValueError(
                f"initial_reputation ({init_rep}) must be within [{min_rep}, {max_rep}]"
            )
        if (
            isinstance(max_audits_per_pr, bool)
            or not isinstance(max_audits_per_pr, int)
            or max_audits_per_pr != 1
        ):
            raise ValueError(
                f"max_audits_per_pr must be strictly 1 (1-pass audit cap), got {max_audits_per_pr!r}"
            )
        max_audits = max_audits_per_pr
        base_b = _require_finite_float(base_bounty, "base_bounty")
        if base_b < 0.0:
            raise ValueError(f"base_bounty must be >= 0, got {base_b}")
        decay = _require_finite_float(slot_decay, "slot_decay")
        if decay <= 0.0 or decay > 1.0:
            raise ValueError(f"slot_decay must be in (0.0, 1.0], got {decay}")
        floor = _require_finite_float(bounty_floor, "bounty_floor")
        if floor < 0.0:
            raise ValueError(f"bounty_floor must be >= 0, got {floor}")

        self.path: Path | None = Path(path) if path is not None else None
        self.initial_reputation: float = init_rep
        self.min_reputation: float = min_rep
        self.max_reputation: float = max_rep
        self.max_audits_per_pr: int = max_audits
        self.base_bounty: float = base_b
        self.slot_decay: float = decay
        self.bounty_floor: float = floor

        self._records: dict[str, PeerAuditRecord] = {}
        self._reputations: dict[str, float] = {}
        self._brier_history: dict[str, list[float]] = {}
        self._reviewer_pr_counts: dict[tuple[str, str], int] = {}
        self._fingerprint_counts: dict[tuple[str, str, str], int] = {}
        self._civic_events: dict[str, CivicReputationEvent] = {}

    def _merge_disk_into_state(self, data: dict[str, Any]) -> None:
        for raw_rec in data.get("records", []):
            rec = PeerAuditRecord.from_dict(raw_rec)
            if rec.audit_id not in self._records:
                self._records[rec.audit_id] = rec
        for reviewer_id, rep in data.get("reputations", {}).items():
            if reviewer_id not in self._reputations:
                self._reputations[reviewer_id] = float(rep)
        for reviewer_id, scores in data.get("brier_history", {}).items():
            if reviewer_id not in self._brier_history:
                self._brier_history[reviewer_id] = [float(s) for s in scores]
        for item in data.get("reviewer_pr_counts", []):
            key = (item["reviewer_id"], item["pr_id"])
            disk_count = int(item["count"])
            if disk_count > self._reviewer_pr_counts.get(key, 0):
                self._reviewer_pr_counts[key] = disk_count
        for item in data.get("fingerprint_counts", []):
            fp_key = (item["pr_id"], item["failing_test"], item["output_sha256"])
            disk_count = int(item["count"])
            if disk_count > self._fingerprint_counts.get(fp_key, 0):
                self._fingerprint_counts[fp_key] = disk_count
        for raw_ev in data.get("civic_events", []):
            ev = CivicReputationEvent.from_dict(raw_ev)
            if ev.event_id not in self._civic_events:
                self._civic_events[ev.event_id] = ev

    def _build_payload(self) -> dict[str, Any]:
        return {
            "version": 1,
            "initial_reputation": self.initial_reputation,
            "min_reputation": self.min_reputation,
            "max_reputation": self.max_reputation,
            "max_audits_per_pr": self.max_audits_per_pr,
            "base_bounty": self.base_bounty,
            "slot_decay": self.slot_decay,
            "bounty_floor": self.bounty_floor,
            "records": [rec.to_dict() for rec in self._records.values()],
            "reputations": dict(self._reputations),
            "brier_history": {k: list(v) for k, v in self._brier_history.items()},
            "reviewer_pr_counts": [
                {"reviewer_id": k[0], "pr_id": k[1], "count": v}
                for k, v in self._reviewer_pr_counts.items()
            ],
            "fingerprint_counts": [
                {
                    "pr_id": k[0],
                    "failing_test": k[1],
                    "output_sha256": k[2],
                    "count": v,
                }
                for k, v in self._fingerprint_counts.items()
            ],
            "civic_events": [ev.to_dict() for ev in self._civic_events.values()],
        }

    def submit_audit(
        self,
        *,
        audit_id: str,
        reviewer_id: str,
        pr_id: str,
        predicted_defect_prob: float,
        claimed_defect: bool,
        receipt: ExecutionReceipt | None = None,
    ) -> PeerAuditRecord:
        _require_non_empty_str(audit_id, "audit_id")
        _require_non_empty_str(reviewer_id, "reviewer_id")
        _require_non_empty_str(pr_id, "pr_id")
        prob = _require_finite_float(predicted_defect_prob, "predicted_defect_prob")
        if prob < 0.0 or prob > 1.0:
            raise ValueError(f"predicted_defect_prob must be in [0.0, 1.0], got {prob}")
        if not isinstance(claimed_defect, bool):
            raise ValueError("claimed_defect must be a bool")

        def _apply() -> PeerAuditRecord:
            if audit_id in self._records:
                raise ValueError(f"Duplicate audit_id: {audit_id!r}")
            rp_key = (reviewer_id, pr_id)
            current_audits = self._reviewer_pr_counts.get(rp_key, 0)
            if current_audits >= self.max_audits_per_pr:
                raise ValueError(
                    f"Reviewer {reviewer_id!r} exceeded max_audits_per_pr={self.max_audits_per_pr} "
                    f"for pr_id={pr_id!r}"
                )
            bounty = 0.0
            if claimed_defect and receipt is not None and receipt.is_valid_counterexample():
                fp_key = (pr_id, receipt.failing_test.strip(), receipt.output_sha256)
                prior_claims = self._fingerprint_counts.get(fp_key, 0)
                bounty = max(self.bounty_floor, self.base_bounty * (self.slot_decay ** prior_claims))
                self._fingerprint_counts[fp_key] = prior_claims + 1

            record = PeerAuditRecord(
                audit_id=audit_id,
                reviewer_id=reviewer_id,
                pr_id=pr_id,
                predicted_defect_prob=prob,
                claimed_defect=claimed_defect,
                actual_defect=None,
                receipt=receipt,
                bounty_awarded=bounty,
                brier_score=None,
            )
            self._records[audit_id] = record
            self._reviewer_pr_counts[rp_key] = current_audits + 1
            return record

        if self.path is None:
            return _apply()
        with file_lock(self.path, timeout_s=_DEFAULT_LOCK_TIMEOUT_S):
            if self.path.exists():
                self._merge_disk_into_state(_read_json(self.path))
            record = _apply()
            atomic_write_json(self.path, self._build_payload())
        return record

    def resolve_outcome(self, audit_id: str, *, actual_defect: bool) -> PeerAuditRecord:
        if not isinstance(actual_defect, bool):
            raise ValueError("actual_defect must be a bool")

        def _apply() -> PeerAuditRecord:
            rec = self._records.get(audit_id)
            if rec is None:
                raise KeyError(f"Unknown audit_id: {audit_id!r}")
            if rec.actual_defect is not None:
                raise ValueError(f"Audit {audit_id!r} is already resolved")

            y = 1.0 if actual_defect else 0.0
            brier = (rec.predicted_defect_prob - y) ** 2
            rep = self.reputation(rec.reviewer_id)
            bounty = rec.bounty_awarded

            if not rec.claimed_defect and actual_defect:
                # Rubber-stamper slash (missed P0)
                rep *= 0.55
            elif rec.claimed_defect and not actual_defect:
                # Nitpicker slash (false positive)
                rep *= 0.65
                bounty = 0.0
            elif rec.claimed_defect and actual_defect:
                # True counterexample
                if rec.receipt is not None and rec.receipt.is_valid_counterexample():
                    rep += 0.25 * (1.0 - brier)
                else:
                    rep += 0.08 * (1.0 - brier)
            else:
                # True clean pass
                rep += 0.12 * (1.0 - brier)

            rep = max(self.min_reputation, min(self.max_reputation, rep))
            self._reputations[rec.reviewer_id] = rep
            self._brier_history.setdefault(rec.reviewer_id, []).append(brier)

            updated = PeerAuditRecord(
                audit_id=rec.audit_id,
                reviewer_id=rec.reviewer_id,
                pr_id=rec.pr_id,
                predicted_defect_prob=rec.predicted_defect_prob,
                claimed_defect=rec.claimed_defect,
                actual_defect=actual_defect,
                receipt=rec.receipt,
                bounty_awarded=bounty,
                brier_score=brier,
            )
            self._records[audit_id] = updated
            return updated

        if self.path is None:
            return _apply()
        with file_lock(self.path, timeout_s=_DEFAULT_LOCK_TIMEOUT_S):
            if self.path.exists():
                self._merge_disk_into_state(_read_json(self.path))
            updated = _apply()
            atomic_write_json(self.path, self._build_payload())
        return updated

    def reputation(self, reviewer_id: str) -> float:
        return self._reputations.get(reviewer_id, self.initial_reputation)

    def mean_brier_score(self, reviewer_id: str) -> float | None:
        scores = self._brier_history.get(reviewer_id)
        if not scores:
            return None
        return sum(scores) / len(scores)

    def effective_vote_weight(self, reviewer_id: str) -> float:
        rep = self.reputation(reviewer_id)
        mean_brier = self.mean_brier_score(reviewer_id)
        return rep * (1.0 - min(0.9, mean_brier or 0.0))

    def record_civic_event(
        self,
        *,
        event_id: str,
        actor_id: str,
        event_type: str,
        delta: float,
        timestamp: str,
        pr_id: str | None = None,
        issue_number: int | None = None,
        evidence_ref: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> CivicReputationEvent:
        def _apply() -> CivicReputationEvent:
            existing = self._civic_events.get(event_id)
            if existing is not None:
                return existing
            event = CivicReputationEvent(
                event_id=event_id,
                actor_id=actor_id,
                event_type=event_type,
                delta=delta,
                timestamp=timestamp,
                pr_id=pr_id,
                issue_number=issue_number,
                evidence_ref=evidence_ref,
                metadata=dict(metadata) if metadata is not None else {},
            )
            new_rep = max(
                self.min_reputation,
                min(self.max_reputation, self.reputation(actor_id) + event.delta),
            )
            self._reputations[actor_id] = new_rep
            self._civic_events[event_id] = event
            return event

        if self.path is None:
            return _apply()
        with file_lock(self.path, timeout_s=_DEFAULT_LOCK_TIMEOUT_S):
            if self.path.exists():
                self._merge_disk_into_state(_read_json(self.path))
            event = _apply()
            atomic_write_json(self.path, self._build_payload())
        return event

    def civic_events(self, actor_id: str | None = None) -> list[CivicReputationEvent]:
        if actor_id is None:
            return list(self._civic_events.values())
        return [ev for ev in self._civic_events.values() if ev.actor_id == actor_id]

    def save(self) -> None:
        if self.path is None:
            raise ValueError("Cannot save PeerReputationLedger without a configured path")
        with file_lock(self.path, timeout_s=_DEFAULT_LOCK_TIMEOUT_S):
            if self.path.exists():
                self._merge_disk_into_state(_read_json(self.path))
            atomic_write_json(self.path, self._build_payload())

    @classmethod
    def load(cls, path: Path | str) -> PeerReputationLedger:
        file_path = Path(path)
        data = _read_json(file_path)
        ledger = cls(
            path=file_path,
            initial_reputation=data.get("initial_reputation", 1.0),
            min_reputation=data.get("min_reputation", 0.05),
            max_reputation=data.get("max_reputation", 2.0),
            max_audits_per_pr=data.get("max_audits_per_pr", 1),
            base_bounty=data.get("base_bounty", 10.0),
            slot_decay=data.get("slot_decay", 0.5),
            bounty_floor=data.get("bounty_floor", 0.5),
        )
        for raw_rec in data.get("records", []):
            rec = PeerAuditRecord.from_dict(raw_rec)
            ledger._records[rec.audit_id] = rec
        for reviewer_id, rep in data.get("reputations", {}).items():
            ledger._reputations[reviewer_id] = float(rep)
        for reviewer_id, scores in data.get("brier_history", {}).items():
            ledger._brier_history[reviewer_id] = [float(s) for s in scores]
        for item in data.get("reviewer_pr_counts", []):
            ledger._reviewer_pr_counts[(item["reviewer_id"], item["pr_id"])] = int(
                item["count"]
            )
        for item in data.get("fingerprint_counts", []):
            ledger._fingerprint_counts[
                (item["pr_id"], item["failing_test"], item["output_sha256"])
            ] = int(item["count"])
        for raw_ev in data.get("civic_events", []):
            ev = CivicReputationEvent.from_dict(raw_ev)
            ledger._civic_events[ev.event_id] = ev
        return ledger


def publish_civic_event_to_blackboard(
    board: StigmergicBlackboard, event: CivicReputationEvent
) -> BlackboardEntry:
    if not isinstance(board, StigmergicBlackboard):
        raise ValueError("board must be a StigmergicBlackboard")
    if not isinstance(event, CivicReputationEvent):
        raise ValueError("event must be a CivicReputationEvent")
    summary = sanitize_public_text(f"civic:{event.event_type} ({event.delta:+.2f})")[
        :DEFAULT_INJECTION_BUDGET_CHARS
    ]
    entry = BlackboardEntry(
        artifact_id=f"civic:{event.event_id}",
        kind="attestation",
        author_id=event.actor_id,
        summary=summary,
        salience=min(1.0, max(0.1, abs(event.delta))),
        created_at=time.time(),
        ttl_seconds=3600.0,
        scope_tags=(f"civic:{event.event_type}",),
        payload=event.to_dict(),
    )
    return board.publish(entry)
