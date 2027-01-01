"""Pure validation helpers, tokenization utilities, and lock-backed δ-CRDT
primitives extracted from ``fractalpus.blackboard_g1`` (HK-3 #9294).

Pure Python 3.10+ stdlib implementation (plus ``fractalpus.storage_io``) with
zero circular imports into ``fractalpus.blackboard_g1``.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.storage_io import atomic_write_json, file_lock

_DEFAULT_LOCK_TIMEOUT_S: float = 30.0
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


# ---------------------------------------------------------------------------
# Validation, JSON, timestamp, and tokenization helpers
# ---------------------------------------------------------------------------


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


def _tokenize(text: str) -> frozenset[str]:
    return frozenset(_TOKEN_RE.findall(text.lower()))


def _jaccard_distance(left: frozenset[str], right: frozenset[str]) -> float:
    union = left | right
    if not union:
        return 0.0
    return 1.0 - (len(left & right) / len(union))


# ---------------------------------------------------------------------------
# Lock-Backed δ-CRDT Primitives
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
