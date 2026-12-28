"""Shared deterministic Jev semantic-delta restraint (pure Python 3.10+ stdlib).

Prevents wall-clock, UUID, nonce, and volatile telemetry churn from triggering
redundant Jev System-1 calls, while recording decision flip-vs-hold telemetry
across genuine semantic changes.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import hashlib
import json
import re
import threading
from typing import Any, Generic, TypeVar

T = TypeVar("T")

VOLATILE_KEYS: frozenset[str] = frozenset(
    {
        "checked_at",
        "correlation_id",
        "created_at",
        "duration_ms",
        "elapsed_ms",
        "emitted_at",
        "ended_at",
        "event_id",
        "expires_at",
        "generated_at",
        "invocation_id",
        "last_seen",
        "latency_ms",
        "mtime",
        "nonce",
        "now",
        "req_id",
        "request_id",
        "run_id",
        "span_id",
        "started_at",
        "timestamp",
        "trace_id",
        "ts",
        "updated_at",
        "uuid",
        "wall_clock",
    }
)

_ISO_TIMESTAMP_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_KV_NONCE_RE = re.compile(
    r"(?i)\b(nonce|request_id|req_id|trace_id|span_id|event_id|ts|timestamp)=([^\s,;\"'&]+)"
)


def _scrub_clock_entropy_str(text: str) -> str:
    out = _ISO_TIMESTAMP_RE.sub("<TS>", text)
    out = _UUID_RE.sub("<UUID>", out)
    out = _KV_NONCE_RE.sub(lambda m: f"{m.group(1)}=<VOLATILE>", out)
    return out


def strip_clock_entropy(
    value: Any,
    *,
    extra_volatile_keys: frozenset[str] | set[str] | None = None,
) -> Any:
    """Recursively remove volatile clock/UUID/nonce fields and normalize timestamps in strings."""
    volatile = (
        VOLATILE_KEYS
        if not extra_volatile_keys
        else VOLATILE_KEYS | {k.strip().lower() for k in extra_volatile_keys}
    )
    if isinstance(value, str):
        return _scrub_clock_entropy_str(value)
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.strip().lower() in volatile:
                continue
            cleaned[key_str] = strip_clock_entropy(v, extra_volatile_keys=extra_volatile_keys)
        return cleaned
    if isinstance(value, list):
        return [strip_clock_entropy(item, extra_volatile_keys=extra_volatile_keys) for item in value]
    if isinstance(value, tuple):
        return [strip_clock_entropy(item, extra_volatile_keys=extra_volatile_keys) for item in value]
    return value


def _canonical_json(obj: Any) -> str:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def semantic_digest(
    payload: Any,
    *,
    extra_volatile_keys: frozenset[str] | set[str] | None = None,
) -> str:
    """Compute a deterministic SHA-256 hex digest after stripping clock/nonce entropy."""
    normalized = strip_clock_entropy(payload, extra_volatile_keys=extra_volatile_keys)
    return hashlib.sha256(_canonical_json(normalized).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class DeltaTelemetry:
    calls: int
    cache_hits: int
    cache_misses: int
    decisions_held: int
    decisions_flipped: int

    @property
    def hit_rate(self) -> float:
        return round(self.cache_hits / self.calls, 6) if self.calls > 0 else 0.0

    @property
    def flip_rate(self) -> float:
        transitions = self.decisions_held + self.decisions_flipped
        return round(self.decisions_flipped / transitions, 6) if transitions > 0 else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "decisions_held": self.decisions_held,
            "decisions_flipped": self.decisions_flipped,
            "hit_rate": self.hit_rate,
            "flip_rate": self.flip_rate,
        }


@dataclass(frozen=True, slots=True)
class DeltaEvalResult(Generic[T]):
    decision: T
    semantic_hash: str
    cache_hit: bool
    transition: str  # "initial" | "hold" | "flip" | "cache_hit_hold"


class SemanticDeltaRestraint:
    """Thread-safe semantic-delta cache with decision flip-vs-hold telemetry."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, str], Any] = {}
        self._last_decision_key: dict[str, str] = {}
        self._calls: int = 0
        self._cache_hits: int = 0
        self._cache_misses: int = 0
        self._decisions_held: int = 0
        self._decisions_flipped: int = 0

    def evaluate(
        self,
        scope_key: str,
        payload: Any,
        decision_fn: Callable[[], T],
        *,
        extra_volatile_keys: frozenset[str] | set[str] | None = None,
        decision_key_fn: Callable[[T], Any] | None = None,
    ) -> DeltaEvalResult[T]:
        """Evaluate ``decision_fn`` only when the stripped semantic digest changes."""
        s_hash = semantic_digest(payload, extra_volatile_keys=extra_volatile_keys)
        cache_key = (scope_key, s_hash)

        with self._lock:
            if cache_key in self._cache:
                self._calls += 1
                self._cache_hits += 1
                self._decisions_held += 1
                return DeltaEvalResult(
                    decision=self._cache[cache_key],
                    semantic_hash=s_hash,
                    cache_hit=True,
                    transition="cache_hit_hold",
                )

        # Invoke outside lock so slow network calls do not block other scopes.
        decision = decision_fn()
        d_raw = decision_key_fn(decision) if decision_key_fn is not None else decision
        d_key = _canonical_json(d_raw)

        with self._lock:
            self._calls += 1
            self._cache_misses += 1
            prev_key = self._last_decision_key.get(scope_key)
            if prev_key is None:
                transition = "initial"
            elif prev_key == d_key:
                self._decisions_held += 1
                transition = "hold"
            else:
                self._decisions_flipped += 1
                transition = "flip"
            self._cache[cache_key] = decision
            self._last_decision_key[scope_key] = d_key

        return DeltaEvalResult(
            decision=decision,
            semantic_hash=s_hash,
            cache_hit=False,
            transition=transition,
        )

    def telemetry(self) -> DeltaTelemetry:
        with self._lock:
            return DeltaTelemetry(
                calls=self._calls,
                cache_hits=self._cache_hits,
                cache_misses=self._cache_misses,
                decisions_held=self._decisions_held,
                decisions_flipped=self._decisions_flipped,
            )

    def reset(self) -> None:
        with self._lock:
            self._cache.clear()
            self._last_decision_key.clear()
            self._calls = 0
            self._cache_hits = 0
            self._cache_misses = 0
            self._decisions_held = 0
            self._decisions_flipped = 0
