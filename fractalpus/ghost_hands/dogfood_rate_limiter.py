"""Per-domain rate limiting, concurrency control, and HTTP 429 cooldown."""

from __future__ import annotations

import asyncio
import datetime
import email.utils
import inspect
import os
import random
import threading
import time
import urllib.parse
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.pool_scheduler import (
    compute_headroom_slots,
    probe_live_host_headroom,
)

_ORGAN_ID = "fractalpus.ghost_hands.dogfood_rate_limiter"
_CONSUMER_ID = "fractalpus.ghost_hands.dogfood_browser_swarm"


def _emit_organ_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _ORGAN_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _ORGAN_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            _ORGAN_ID,
            phase=f"ghost_hands:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


@dataclass(frozen=True)
class DomainRateRule:
    """Rate limit parameters for a single domain."""

    min_interval_s: float
    max_concurrent: int | None = None


DEFAULT_DOMAIN_RULES: dict[str, DomainRateRule] = {
    "arxiv.org": DomainRateRule(min_interval_s=3.0, max_concurrent=1),
    "github.com": DomainRateRule(min_interval_s=1.0, max_concurrent=None),
    "default": DomainRateRule(min_interval_s=0.25, max_concurrent=None),
}


def extract_domain(url_or_domain: str) -> str:
    """Normalize a URL or bare domain to a lowercase hostname.

    Strips scheme, userinfo, port, path, query, fragment, trailing dot,
    and a leading ``www.`` prefix when present.
    """
    raw = (url_or_domain or "").strip()
    if not raw:
        return ""
    candidate = raw if "://" in raw else f"//{raw}"
    parsed = urllib.parse.urlsplit(candidate)
    host = parsed.hostname
    if not host:
        host = raw.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        if "@" in host:
            host = host.rsplit("@", 1)[1]
        if ":" in host and not host.startswith("["):
            host = host.split(":", 1)[0]
    normalized = host.strip().lower().rstrip(".")
    if normalized.startswith("www."):
        normalized = normalized[4:]
    return normalized


def _parse_retry_after(retry_after: str | float | None) -> float | None:
    """Parse an HTTP Retry-After header value into seconds."""
    if retry_after is None:
        return None
    if isinstance(retry_after, (int, float)) and not isinstance(retry_after, bool):
        return max(0.0, float(retry_after))
    text = str(retry_after).strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    return max(0.0, (dt - now_dt).total_seconds())


@dataclass
class _DomainState:
    active: int = 0
    last_acquire: float | None = None
    cooldown_until: float = 0.0
    requests: int = 0
    status_429: int = 0
    consecutive_429: int = 0
    total_wait_ms: float = 0.0
    min_observed_spacing_s: float | None = None
    max_observed_spacing_s: float | None = None
    aimd_window: float | None = None


class DomainRateLimiter:
    """Async- and sync-safe per-domain rate limiter with concurrency and 429 cooldown."""

    def __init__(
        self,
        rules: dict[str, DomainRateRule] | None = None,
        max_per_domain: int | None = None,
        clock: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], Any] | None = None,
        headroom_probe: Callable[[], Mapping[str, Any]] | None = None,
        per_slot_ram_mb: float = 32.0,
        aimd_additive_step: float = 1.0,
        aimd_multiplicative_decrease: float = 0.5,
    ) -> None:
        if max_per_domain is not None and (
            isinstance(max_per_domain, bool)
            or not isinstance(max_per_domain, int)
            or max_per_domain < 1
        ):
            raise ValueError(
                f"max_per_domain must be None or an int >= 1, got {max_per_domain!r}"
            )
        if (
            isinstance(per_slot_ram_mb, bool)
            or not isinstance(per_slot_ram_mb, (int, float))
            or per_slot_ram_mb <= 0
        ):
            raise ValueError(f"per_slot_ram_mb must be > 0, got {per_slot_ram_mb!r}")
        if (
            isinstance(aimd_additive_step, bool)
            or not isinstance(aimd_additive_step, (int, float))
            or aimd_additive_step <= 0
        ):
            raise ValueError(
                f"aimd_additive_step must be > 0, got {aimd_additive_step!r}"
            )
        if (
            isinstance(aimd_multiplicative_decrease, bool)
            or not isinstance(aimd_multiplicative_decrease, (int, float))
            or not (0.0 < float(aimd_multiplicative_decrease) < 1.0)
        ):
            raise ValueError(
                "aimd_multiplicative_decrease must be in (0, 1), "
                f"got {aimd_multiplicative_decrease!r}"
            )
        self._rules: dict[str, DomainRateRule] = (
            dict(DEFAULT_DOMAIN_RULES) if rules is None else dict(rules)
        )
        self._max_per_domain: int | None = max_per_domain
        self._clock: Callable[[], float] = time.monotonic if clock is None else clock
        self._sleep_fn = sleep_fn
        self._headroom_probe: Callable[[], Mapping[str, Any]] = (
            probe_live_host_headroom if headroom_probe is None else headroom_probe
        )
        self._per_slot_ram_mb = float(per_slot_ram_mb)
        self._aimd_additive_step = float(aimd_additive_step)
        self._aimd_multiplicative_decrease = float(aimd_multiplicative_decrease)
        self._lock = threading.Lock()
        self._states: dict[str, _DomainState] = {}

    def _rule_for(self, domain: str) -> DomainRateRule:
        if domain in self._rules:
            return self._rules[domain]
        if "default" in self._rules:
            return self._rules["default"]
        return DomainRateRule(min_interval_s=0.25, max_concurrent=self._max_per_domain)

    def _base_limit_for(self, rule: DomainRateRule) -> int:
        if rule.max_concurrent is not None:
            return max(1, int(rule.max_concurrent))
        if self._max_per_domain is not None:
            return self._max_per_domain
        headroom = self._headroom_probe()
        return compute_headroom_slots(headroom, per_slot_ram_mb=self._per_slot_ram_mb)

    def _effective_max_concurrent_locked(
        self, rule: DomainRateRule, state: _DomainState
    ) -> int:
        base_limit = self._base_limit_for(rule)
        if state.aimd_window is not None:
            return max(1, min(base_limit, int(state.aimd_window)))
        return base_limit

    def _state_for(self, domain: str) -> _DomainState:
        state = self._states.get(domain)
        if state is None:
            state = _DomainState()
            self._states[domain] = state
        return state

    async def _sleep(self, seconds: float) -> None:
        delay = max(0.0, float(seconds))
        if delay <= 0.0:
            return
        if self._sleep_fn is None:
            await asyncio.sleep(delay)
            return
        result = self._sleep_fn(delay)
        if inspect.isawaitable(result):
            await result

    async def acquire(self, url_or_domain: str) -> float:
        """Wait for concurrency slot, interval spacing, and any 429 cooldown.

        Returns the total queue wait time in milliseconds.
        """
        domain = extract_domain(url_or_domain)
        rule = self._rule_for(domain)
        start = self._clock()
        poll_interval = max(0.01, min(0.05, rule.min_interval_s / 10.0)) if rule.min_interval_s > 0 else 0.01

        while True:
            wait_s = 0.0
            acquired_snapshot: tuple[float, int, int, int] | None = None
            with self._lock:
                now = self._clock()
                state = self._state_for(domain)
                effective_max = self._effective_max_concurrent_locked(rule, state)
                if state.active >= effective_max:
                    wait_s = poll_interval
                else:
                    interval_wait = 0.0
                    if state.last_acquire is not None and rule.min_interval_s > 0:
                        elapsed = now - state.last_acquire
                        if elapsed < rule.min_interval_s:
                            interval_wait = rule.min_interval_s - elapsed
                    cooldown_wait = max(0.0, state.cooldown_until - now)
                    wait_s = max(interval_wait, cooldown_wait)
                    if wait_s <= 0.0:
                        if state.last_acquire is not None:
                            spacing = max(0.0, now - state.last_acquire)
                            if (
                                state.min_observed_spacing_s is None
                                or spacing < state.min_observed_spacing_s
                            ):
                                state.min_observed_spacing_s = spacing
                            if (
                                state.max_observed_spacing_s is None
                                or spacing > state.max_observed_spacing_s
                            ):
                                state.max_observed_spacing_s = spacing
                        state.active += 1
                        state.last_acquire = now
                        state.requests += 1
                        wait_ms = max(0.0, (now - start) * 1000.0)
                        state.total_wait_ms += wait_ms
                        acquired_snapshot = (wait_ms, state.requests, state.active, effective_max)
            if acquired_snapshot is not None:
                wait_ms, req_count, active_count, eff_max = acquired_snapshot
                _emit_organ_decision_effect(
                    action="acquire",
                    consumer_id=_CONSUMER_ID,
                    activation_mechanism="fractalpus.ghost_hands.dogfood_rate_limiter:DomainRateLimiter.acquire",
                    before=f"domain={domain},active={active_count - 1}",
                    after=f"domain={domain},active={active_count},wait_ms={wait_ms:.2f}",
                    receipt_id=f"rate_acquire:{domain}:{req_count}",
                    effective=True,
                    detail={
                        "domain": domain,
                        "wait_ms": round(wait_ms, 3),
                        "active": active_count,
                        "effective_max_concurrent": eff_max,
                    },
                )
                return wait_ms
            await self._sleep(wait_s)

    def release(self, url_or_domain: str) -> None:
        """Release a previously acquired concurrency slot safely."""
        domain = extract_domain(url_or_domain)
        with self._lock:
            state = self._states.get(domain)
            if state is not None and state.active > 0:
                state.active -= 1

    @asynccontextmanager
    async def slot(self, url_or_domain: str) -> AsyncIterator[float]:
        """Async context manager that acquires and always releases a domain slot."""
        wait_ms = await self.acquire(url_or_domain)
        try:
            yield wait_ms
        finally:
            self.release(url_or_domain)

    def record_http_status(
        self,
        url_or_domain: str,
        status_code: int,
        retry_after: str | float | None = None,
    ) -> float:
        """Record an HTTP status for a domain and update 429 cooldown if needed.

        Returns the cooldown backoff in seconds (0.0 for non-429 responses).
        """
        domain = extract_domain(url_or_domain)
        rule = self._rule_for(domain)
        with self._lock:
            state = self._state_for(domain)
            base_limit = self._base_limit_for(rule)
            if status_code != 429:
                state.consecutive_429 = 0
                prev_window = state.aimd_window
                if state.aimd_window is not None:
                    state.aimd_window = min(
                        float(base_limit), state.aimd_window + self._aimd_additive_step
                    )
                next_window = state.aimd_window
                backoff = 0.0
                c429 = 0
                current = prev_window
            else:
                state.status_429 += 1
                state.consecutive_429 += 1
                current = (
                    state.aimd_window
                    if state.aimd_window is not None
                    else float(base_limit)
                )
                state.aimd_window = max(1.0, current * self._aimd_multiplicative_decrease)
                base_backoff = min(60.0, float(2 ** min(state.consecutive_429 - 1, 6)))
                jitter = random.uniform(0.0, min(1.0, base_backoff * 0.25))
                backoff = base_backoff + jitter
                parsed_retry = _parse_retry_after(retry_after)
                if parsed_retry is not None:
                    backoff = max(backoff, parsed_retry)
                now = self._clock()
                deadline = now + backoff
                if deadline > state.cooldown_until:
                    state.cooldown_until = deadline
                next_window = state.aimd_window
                c429 = state.consecutive_429
        if status_code != 429:
            _emit_organ_decision_effect(
                action="record_http_status",
                consumer_id=_CONSUMER_ID,
                activation_mechanism="fractalpus.ghost_hands.dogfood_rate_limiter:DomainRateLimiter.record_http_status",
                before=f"status={status_code},aimd={current}",
                after=f"backoff=0.0,aimd={next_window}",
                receipt_id=f"rate_status:{domain}:{status_code}",
                effective=True,
                detail={"domain": domain, "status_code": status_code, "backoff_s": 0.0},
            )
            return 0.0
        _emit_organ_decision_effect(
            action="record_http_status",
            consumer_id=_CONSUMER_ID,
            activation_mechanism="fractalpus.ghost_hands.dogfood_rate_limiter:DomainRateLimiter.record_http_status",
            before=f"status=429,aimd={current}",
            after=f"backoff={backoff:.3f}s,aimd={next_window}",
            receipt_id=f"rate_429:{domain}:{c429}",
            effective=True,
            detail={
                "domain": domain,
                "status_code": 429,
                "backoff_s": round(backoff, 3),
                "consecutive_429": c429,
            },
        )
        return backoff

    def stats(self) -> dict[str, dict[str, int | float | None]]:
        """Return a snapshot of per-domain rate-limiter statistics."""
        with self._lock:
            snapshot = {
                domain: {
                    "requests": state.requests,
                    "status_429": state.status_429,
                    "total_wait_ms": state.total_wait_ms,
                    "min_observed_spacing_s": state.min_observed_spacing_s,
                    "max_observed_spacing_s": state.max_observed_spacing_s,
                    "aimd_window": state.aimd_window,
                    "effective_max_concurrent": self._effective_max_concurrent_locked(
                        self._rule_for(domain), state
                    ),
                }
                for domain, state in self._states.items()
            }
        _emit_organ_decision_effect(
            action="stats",
            consumer_id=_CONSUMER_ID,
            activation_mechanism="fractalpus.ghost_hands.dogfood_rate_limiter:DomainRateLimiter.stats",
            before="internal_states",
            after=f"domains={len(snapshot)}",
            receipt_id=f"rate_stats:{len(snapshot)}",
            effective=True,
            detail={"domain_count": len(snapshot)},
        )
        return snapshot
