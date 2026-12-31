"""Task- and cost-aware OpenRouter 59-provider auto-router.

Pure Python 3.10+ stdlib. Selects the optimal OpenRouter provider routing
policy and reasoning configuration for ``deepseek/deepseek-v4.1-flash-1214``
based on task kind, latency budget, reasoning requirement, and privacy mode.
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any

try:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0 as _SSOT_JEV_MODEL_SLUG
except ImportError:
    from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID as _SSOT_JEV_MODEL_SLUG

__all__ = [
    "EU_OPENROUTER_BASE_URL",
    "OPENROUTER_BASE_URL",
    "QUALITY_FAILURE",
    "RECOMMENDED_MODEL",
    "TRANSPORT_402",
    "TRANSPORT_429",
    "TRANSPORT_AUTH",
    "TRANSPORT_TRANSIENT",
    "VALID_ROUTING_MODES",
    "ProviderHealthTracker",
    "TransportClassification",
    "classify_transport_outcome",
    "fetch_endpoints_snapshot",
    "normalize_budget_policy",
    "parse_retry_after",
    "select_provider_route",
    "why_recommended_deepseek_v41_1214",
]

TRANSPORT_402 = "transport_402"
TRANSPORT_429 = "transport_429"
TRANSPORT_AUTH = "transport_auth"
TRANSPORT_TRANSIENT = "transport_transient"
QUALITY_FAILURE = "quality_failure"

_402_PHRASES = (
    "payment required",
    "credit_exhausted",
    "billing_402",
    "insufficient credits",
    "insufficient_credits",
    "insufficient balance",
    "out of credits",
    "no credits",
)
_429_PHRASES = (
    "too many requests",
    "rate limit",
    "rate_limit",
    "throttl",
    "retry-after",
    "retry_after",
)
_AUTH_PHRASES = (
    "unauthorized",
    "invalid api key",
    "forbidden",
)
_STATUS_402_RE = re.compile(r"\b402\b")
_STATUS_429_RE = re.compile(r"\b429\b")

RECOMMENDED_MODEL = "deepseek/deepseek-v4.1-flash-1214"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
EU_OPENROUTER_BASE_URL = "https://eu.openrouter.ai/api/v1"

VALID_ROUTING_MODES: tuple[str, ...] = (
    "floor",
    "balanced",
    "nitro",
    "deep_reasoning",
    "privacy_strict",
    "eu_in_region",
)

_EXPLICIT_NITRO_OVERRIDE = "explicit_nitro_override"
_FLOOR_TASKS = frozenset({
    "bulk_logs",
    "sleep_consolidation",
    "trace_mining",
    "batch_summarize",
})
_NITRO_TASKS = frozenset({
    "interactive_hook",
    "pre_tool_use",
    "live_triage",
})
_DEEP_REASONING_TASKS = frozenset({
    "auto_composer",
    "decision_compiler",
    "root_cause_forensics",
})
_HYPER_SQUAD_TASKS = frozenset({
    "hyper_squad",
    "sovereign_sweep",
    "high_throughput",
})
_UNCAPPED_BUDGET_TOKENS = frozenset({
    "",
    "unlimited",
    "none",
    "null",
    "uncapped",
    "inf",
    "infinity",
})

_ENDPOINTS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


@dataclass(frozen=True, slots=True)
class TransportClassification:
    """Structured transport vs quality error classification (SS-10 isolated)."""

    category: str
    status_code: int | None = None
    retryable: bool = False
    affects_quality_score: bool = False
    retry_after_s: float | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "status_code": self.status_code,
            "retryable": self.retryable,
            "affects_quality_score": self.affects_quality_score,
            "retry_after_s": self.retry_after_s,
            "reason": self.reason,
        }


def parse_retry_after(
    value_or_exc: Any,
    *,
    now_epoch: float | None = None,
) -> float | None:
    """Parse HTTP ``Retry-After`` (delta-seconds or HTTP-date) from header/string/exception."""
    if value_or_exc is None:
        return None

    if isinstance(value_or_exc, BaseException):
        for attr in ("retry_after_s", "retry_after"):
            parsed = parse_retry_after(getattr(value_or_exc, attr, None), now_epoch=now_epoch)
            if parsed is not None:
                return parsed
        for container in (value_or_exc, getattr(value_or_exc, "response", None)):
            headers = getattr(container, "headers", None)
            if headers is not None and hasattr(headers, "get"):
                for hdr_name in ("Retry-After", "retry-after"):
                    parsed = parse_retry_after(headers.get(hdr_name), now_epoch=now_epoch)
                    if parsed is not None:
                        return parsed
        return None

    if isinstance(value_or_exc, (int, float)) and not isinstance(value_or_exc, bool):
        val = float(value_or_exc)
        return val if math.isfinite(val) and val >= 0.0 else None

    if isinstance(value_or_exc, str):
        raw = value_or_exc.strip()
        if not raw:
            return None
        try:
            num = float(raw)
            if math.isfinite(num) and num >= 0.0:
                return num
        except ValueError:
            pass
        try:
            dt = parsedate_to_datetime(raw)
            if dt is not None:
                now_ts = time.time() if now_epoch is None else float(now_epoch)
                return max(0.0, dt.timestamp() - now_ts)
        except Exception:  # noqa: BLE001
            return None
    return None


def _extract_http_status(exc: BaseException | None) -> int | None:
    if exc is None:
        return None
    for attr in ("status_code", "status", "code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and not isinstance(val, bool):
            return int(val)
    resp = getattr(exc, "response", None)
    if resp is not None:
        val = getattr(resp, "status_code", None)
        if isinstance(val, int) and not isinstance(val, bool):
            return int(val)
    return None


def classify_transport_outcome(
    exc: BaseException | None = None,
    *,
    status_code: int | None = None,
    quality_error: bool = False,
    retry_after_s: float | None = None,
) -> TransportClassification:
    """Classify an OpenRouter outcome into 402, 429, auth, transient, or quality failure.

    SS-10 invariant: HTTP 402 (credit exhaustion) and HTTP 429 (rate limit) NEVER set
    ``affects_quality_score=True`` so transient billing or throttling events never
    corrupt provider/seat quality learning.
    """
    if quality_error:
        return TransportClassification(
            category=QUALITY_FAILURE,
            status_code=status_code if isinstance(status_code, int) else 200,
            retryable=False,
            affects_quality_score=True,
            retry_after_s=None,
            reason="quality_failure",
        )

    code = status_code if isinstance(status_code, int) and not isinstance(status_code, bool) else _extract_http_status(exc)
    parsed_ra = retry_after_s if retry_after_s is not None else parse_retry_after(exc)

    if code == 402:
        return TransportClassification(
            category=TRANSPORT_402,
            status_code=402,
            retryable=False,
            affects_quality_score=False,
            retry_after_s=None,
            reason="credit_exhausted",
        )
    if code == 429:
        return TransportClassification(
            category=TRANSPORT_429,
            status_code=429,
            retryable=True,
            affects_quality_score=False,
            retry_after_s=parsed_ra,
            reason="rate_limited",
        )
    if code in (401, 403):
        return TransportClassification(
            category=TRANSPORT_AUTH,
            status_code=code,
            retryable=False,
            affects_quality_score=False,
            retry_after_s=None,
            reason="auth_rejected",
        )
    if code is not None and (code == 408 or 500 <= code < 600):
        return TransportClassification(
            category=TRANSPORT_TRANSIENT,
            status_code=code,
            retryable=True,
            affects_quality_score=False,
            retry_after_s=parsed_ra,
            reason=f"http_{code}",
        )

    text = f"{type(exc).__name__} {exc}".lower() if exc is not None else ""
    if _STATUS_429_RE.search(text) or any(p in text for p in _429_PHRASES):
        return TransportClassification(
            category=TRANSPORT_429,
            status_code=code or 429,
            retryable=True,
            affects_quality_score=False,
            retry_after_s=parsed_ra,
            reason="rate_limited",
        )
    if _STATUS_402_RE.search(text) or any(p in text for p in _402_PHRASES):
        return TransportClassification(
            category=TRANSPORT_402,
            status_code=code or 402,
            retryable=False,
            affects_quality_score=False,
            retry_after_s=None,
            reason="credit_exhausted",
        )
    if any(p in text for p in _AUTH_PHRASES):
        return TransportClassification(
            category=TRANSPORT_AUTH,
            status_code=code,
            retryable=False,
            affects_quality_score=False,
            retry_after_s=None,
            reason="auth_rejected",
        )

    return TransportClassification(
        category=TRANSPORT_TRANSIENT,
        status_code=code,
        retryable=True,
        affects_quality_score=False,
        retry_after_s=parsed_ra,
        reason="transient_transport_error",
    )


@dataclass
class _ProviderState:
    quality_score: float = 1.0
    quality_successes: int = 0
    quality_failures: int = 0
    transport_402_count: int = 0
    credit_exhausted: bool = False
    credit_exhausted_reason: str | None = None
    transport_429_count: int = 0
    rate_limit_streak: int = 0
    cooldown_until: float = 0.0
    last_retry_after_s: float | None = None
    aimd_factor: float = 1.0


class ProviderHealthTracker:
    """Thread-safe per-provider 402/429 isolation, AIMD backoff & SS-10 quality tracker.

    Enforces SS-10 non-poisoning: HTTP 402 (billing/credit exhaustion) and HTTP 429
    (rate-limit throttling) isolate transport selection without degrading provider
    or seat quality scores.
    """

    def __init__(
        self,
        *,
        clock: Any = time.monotonic,
        base_backoff_s: float = 0.5,
        max_backoff_s: float = 120.0,
        aimd_additive_increase: float = 0.1,
        aimd_multiplicative_decrease: float = 0.5,
        min_aimd_factor: float = 0.1,
    ) -> None:
        self._clock = clock
        base = float(base_backoff_s)
        max_b = float(max_backoff_s)
        inc = float(aimd_additive_increase)
        dec = float(aimd_multiplicative_decrease)
        min_f = float(min_aimd_factor)
        for name, val in (
            ("base_backoff_s", base),
            ("max_backoff_s", max_b),
            ("aimd_additive_increase", inc),
            ("aimd_multiplicative_decrease", dec),
            ("min_aimd_factor", min_f),
        ):
            if not math.isfinite(val) or val < 0.0:
                raise ValueError(f"{name} must be a non-negative finite number, got {val!r}.")
        self._base_backoff_s = max(0.01, base)
        self._max_backoff_s = max(self._base_backoff_s, max_b)
        self._aimd_inc = max(0.01, inc)
        self._aimd_dec = min(0.95, max(0.1, dec))
        self._min_aimd = min(1.0, max(0.05, min_f))
        self._lock = threading.Lock()
        self._providers: dict[str, _ProviderState] = {}

    def _get_locked(self, provider: str) -> _ProviderState:
        key = str(provider or "openrouter").strip() or "openrouter"
        state = self._providers.get(key)
        if state is None:
            state = _ProviderState()
            self._providers[key] = state
        return state

    def record_success(self, provider: str, *, quality_gain: float = 0.05) -> dict[str, Any]:
        """Record a healthy response: recover quality score & AIMD additive increase."""
        if isinstance(quality_gain, bool):
            raise ValueError(  # noqa: TRY004
                f"quality_gain must be a finite number, not bool: {quality_gain!r}."
            )
        gain = float(quality_gain)
        if not math.isfinite(gain) or gain < 0.0:
            raise ValueError(f"quality_gain must be a non-negative finite number, got {quality_gain!r}.")
        with self._lock:
            st = self._get_locked(provider)
            st.quality_successes += 1
            st.quality_score = min(1.0, round(st.quality_score + gain, 6))
            st.rate_limit_streak = 0
            st.cooldown_until = 0.0
            st.aimd_factor = min(1.0, round(st.aimd_factor + self._aimd_inc, 6))
            return self._snapshot_state_locked(provider, st)

    def record_transport_402(
        self,
        provider: str,
        *,
        reason: str = "credit_exhausted",
    ) -> dict[str, Any]:
        """Isolate a provider/account on HTTP 402 without poisoning quality_score (SS-10)."""
        with self._lock:
            st = self._get_locked(provider)
            st.transport_402_count += 1
            st.credit_exhausted = True
            st.credit_exhausted_reason = str(reason or "credit_exhausted")
            # SS-10: NEVER mutate st.quality_score or st.quality_failures on 402.
            return self._snapshot_state_locked(provider, st)

    def record_transport_429(
        self,
        provider: str,
        *,
        retry_after_s: float | None = None,
    ) -> dict[str, Any]:
        """Apply AIMD multiplicative decrease + bounded cooldown on HTTP 429 (SS-10 safe)."""
        now = float(self._clock())
        with self._lock:
            st = self._get_locked(provider)
            st.transport_429_count += 1
            st.rate_limit_streak += 1
            st.aimd_factor = max(self._min_aimd, round(st.aimd_factor * self._aimd_dec, 6))
            exp_delay = min(
                self._max_backoff_s,
                self._base_backoff_s * (2 ** min(st.rate_limit_streak - 1, 12)),
            )
            if retry_after_s is not None and math.isfinite(float(retry_after_s)) and float(retry_after_s) > 0.0:
                cooldown_s = min(self._max_backoff_s, float(retry_after_s))
                st.last_retry_after_s = float(retry_after_s)
            else:
                cooldown_s = exp_delay
                st.last_retry_after_s = None
            st.cooldown_until = max(st.cooldown_until, now + cooldown_s)
            # SS-10: NEVER mutate st.quality_score or st.quality_failures on 429.
            snap = self._snapshot_state_locked(provider, st)
            snap["applied_cooldown_s"] = round(cooldown_s, 6)
            return snap

    def record_quality_failure(
        self,
        provider: str,
        *,
        penalty: float = 0.2,
    ) -> dict[str, Any]:
        """Penalize provider quality score ONLY on true content/schema quality failures."""
        if isinstance(penalty, bool):
            raise ValueError(  # noqa: TRY004
                f"penalty must be a finite number, not bool: {penalty!r}."
            )
        pen = float(penalty)
        if not math.isfinite(pen) or pen < 0.0:
            raise ValueError(f"penalty must be a non-negative finite number, got {penalty!r}.")
        with self._lock:
            st = self._get_locked(provider)
            st.quality_failures += 1
            st.quality_score = max(0.0, round(st.quality_score - pen, 6))
            return self._snapshot_state_locked(provider, st)

    def is_provider_available(self, provider: str) -> bool:
        """Return True when provider is neither 402-isolated nor in 429 cooldown."""
        now = float(self._clock())
        with self._lock:
            st = self._providers.get(provider)
            if st is None:
                return True
            if st.credit_exhausted:
                return False
            return not (st.cooldown_until > 0.0 and now < st.cooldown_until)

    def ignored_providers(self) -> list[str]:
        """Return sorted provider slugs currently isolated by 402 or active 429 cooldown."""
        now = float(self._clock())
        with self._lock:
            isolated: list[str] = []
            for name, st in self._providers.items():
                if st.credit_exhausted or (st.cooldown_until > 0.0 and now < st.cooldown_until):
                    isolated.append(name)
            return sorted(isolated)

    def healthy_providers(self, candidates: Sequence[str]) -> list[str]:
        """Filter ``candidates`` to available providers ordered by quality_score descending."""
        if not candidates:
            return []
        now = float(self._clock())
        with self._lock:
            scored: list[tuple[float, int, str]] = []
            for idx, name in enumerate(candidates):
                if not isinstance(name, str) or not name.strip():
                    continue
                st = self._providers.get(name)
                if st is not None:
                    if st.credit_exhausted or (st.cooldown_until > 0.0 and now < st.cooldown_until):
                        continue
                    score = st.quality_score
                else:
                    score = 1.0
                scored.append((score, -idx, name))
            scored.sort(reverse=True)
            return [name for _score, _neg_idx, name in scored]

    def reset_provider(self, provider: str) -> None:
        """Clear 402/429 isolation and restore default state for a provider."""
        with self._lock:
            self._providers.pop(provider, None)

    def reset_all(self) -> None:
        with self._lock:
            self._providers.clear()

    def _snapshot_state_locked(self, provider: str, st: _ProviderState) -> dict[str, Any]:
        now = float(self._clock())
        cooldown_rem = max(0.0, st.cooldown_until - now) if st.cooldown_until > 0.0 else 0.0
        return {
            "provider": provider,
            "available": (not st.credit_exhausted) and cooldown_rem <= 0.0,
            "credit_exhausted": st.credit_exhausted,
            "credit_exhausted_reason": st.credit_exhausted_reason,
            "transport_402_count": st.transport_402_count,
            "transport_429_count": st.transport_429_count,
            "rate_limit_streak": st.rate_limit_streak,
            "cooldown_remaining_s": round(cooldown_rem, 6),
            "last_retry_after_s": st.last_retry_after_s,
            "aimd_factor": st.aimd_factor,
            "quality_score": st.quality_score,
            "quality_successes": st.quality_successes,
            "quality_failures": st.quality_failures,
            "ss10_quality_isolated": True,
        }

    def snapshot(self, provider: str | None = None) -> dict[str, Any]:
        """Return a thread-safe snapshot of one or all tracked providers."""
        with self._lock:
            if provider is not None:
                st = self._providers.get(provider)
                if st is None:
                    st = _ProviderState()
                return self._snapshot_state_locked(provider, st)
            return {
                name: self._snapshot_state_locked(name, st)
                for name, st in sorted(self._providers.items())
            }


def normalize_budget_policy(
    daily_budget_usd: float | str | None = None,
) -> dict[str, Any]:
    """Normalize an optional daily USD budget into a canonical policy dict.

    ``None`` and case-insensitive uncapped tokens (``""``, ``"unlimited"``,
    ``"none"``, ``"null"``, ``"uncapped"``, ``"inf"``, ``"infinity"``) return
    an uncapped policy. Positive finite numeric values (or numeric strings)
    return a capped policy. Booleans, non-positive values, ``NaN``, numeric
    ``Inf``, and invalid strings/types raise ``ValueError``.
    """
    if daily_budget_usd is None:
        return {"daily_budget_usd": None, "uncapped": True, "mode": "unlimited"}

    if isinstance(daily_budget_usd, bool):
        raise ValueError(  # noqa: TRY004
            "daily_budget_usd must be a positive finite number or uncapped token, not bool."
        )

    if isinstance(daily_budget_usd, str):
        cleaned = daily_budget_usd.strip().lower()
        if cleaned in _UNCAPPED_BUDGET_TOKENS:
            return {"daily_budget_usd": None, "uncapped": True, "mode": "unlimited"}
        try:
            value = float(cleaned)
        except ValueError as exc:
            raise ValueError(
                f"Invalid daily_budget_usd string: {daily_budget_usd!r}"
            ) from exc
    elif isinstance(daily_budget_usd, (int, float)):
        try:
            value = float(daily_budget_usd)
        except OverflowError as exc:
            raise ValueError(
                f"Invalid daily_budget_usd value: {daily_budget_usd!r}"
            ) from exc
    else:
        raise ValueError(  # noqa: TRY004
            f"Unsupported daily_budget_usd type: {type(daily_budget_usd).__name__}"
        )

    if not math.isfinite(value) or value <= 0.0:
        raise ValueError(
            f"daily_budget_usd must be a positive finite number, got {daily_budget_usd!r}."
        )

    return {"daily_budget_usd": value, "uncapped": False, "mode": "capped"}


def select_provider_route(
    *,
    task_kind: str = "general",
    token_estimate: int = 0,
    latency_budget_ms: int | None = None,
    needs_reasoning: bool = False,
    privacy_mode: str = "standard",
    model: str = RECOMMENDED_MODEL,
    daily_budget_usd: float | str | None = None,
    auto_provider_routing: bool = True,
    require_parameters: bool = False,
    health_tracker: ProviderHealthTracker | None = None,
) -> dict[str, Any]:
    """Select the optimal OpenRouter provider routing configuration.

    All standard routes default to least-expensive OpenRouter providers
    (``"sort": "price"``, ``"allow_fallbacks": auto_routing``) with zero
    artificial token, price, or reasoning caps.

    Modes:
    - ``privacy_strict`` / ``eu_in_region``: fail-closed zero-data-retention
      (``data_collection="deny"`` + ``"sort": "price"``), plus
      ``https://eu.openrouter.ai/api/v1`` when ``privacy_mode == "eu_in_region"``.
    - ``deep_reasoning``: ``auto_composer``, ``decision_compiler``,
      ``root_cause_forensics``, or ``needs_reasoning=True`` -> price-sorted
      routing with ``reasoning={"effort": "high"}`` and ``require_parameters=True``.
    - ``nitro``: ONLY when a caller explicitly passes
      ``task_kind="explicit_nitro_override"`` -> throughput-sorted routing.
    - ``floor``: ``bulk_logs``, ``sleep_consolidation``, ``trace_mining``,
      ``batch_summarize``, ``hyper_squad``, ``sovereign_sweep``,
      ``high_throughput``, ``interactive_hook``, ``pre_tool_use``,
      ``live_triage``, or low ``latency_budget_ms`` -> price-sorted routing
      across all healthy OpenRouter providers with no artificial caps.
    - ``balanced`` (default): ``general``, ``humanizer``, ``dialogue``,
      ``gh_portal``, ``context_membrane``, ``smartscript_json``, etc. ->
      price-sorted routing across all healthy OpenRouter providers;
      ``require_parameters=True`` is attached only when requested via
      ``require_parameters=True``.
    """
    if not isinstance(model, str) or not model.strip():
        raise ValueError(f"model must be a non-empty string, got {model!r}.")
    if isinstance(token_estimate, bool) or not isinstance(token_estimate, (int, float)):
        raise ValueError(  # noqa: TRY004
            f"token_estimate must be a non-negative finite number, got {token_estimate!r}."
        )
    tok_est_f = float(token_estimate)
    if not math.isfinite(tok_est_f) or tok_est_f < 0.0:
        raise ValueError(f"token_estimate must be a non-negative finite number, got {token_estimate!r}.")
    norm_tok_est = int(tok_est_f)
    norm_latency_ms: int | None = None
    if latency_budget_ms is not None:
        if isinstance(latency_budget_ms, bool) or not isinstance(latency_budget_ms, (int, float)):
            raise ValueError(
                f"latency_budget_ms must be a non-negative finite number, got {latency_budget_ms!r}."
            )
        lat_f = float(latency_budget_ms)
        if not math.isfinite(lat_f) or lat_f < 0.0:
            raise ValueError(
                f"latency_budget_ms must be a non-negative finite number, got {latency_budget_ms!r}."
            )
        norm_latency_ms = int(lat_f)

    budget_policy = normalize_budget_policy(daily_budget_usd)
    auto_routing = bool(auto_provider_routing)
    req_params = bool(require_parameters)
    norm_task = str(task_kind or "general").strip().lower()
    norm_privacy = str(privacy_mode or "standard").strip().lower()
    base_url = OPENROUTER_BASE_URL

    if norm_privacy in ("privacy_strict", "eu_in_region"):
        mode = norm_privacy
        if norm_privacy == "eu_in_region":
            base_url = EU_OPENROUTER_BASE_URL
        provider: dict[str, Any] = {
            "sort": "price",
            "data_collection": "deny",
            "allow_fallbacks": auto_routing,
        }
        if req_params or needs_reasoning:
            provider["require_parameters"] = True
        reasoning: dict[str, Any] | None = {"effort": "high"} if needs_reasoning else None
        rationale = (
            "Fail-closed EU in-region zero-data-retention price-sorted routing via eu.openrouter.ai."
            if norm_privacy == "eu_in_region"
            else "Strict privacy price-sorted routing with data_collection='deny' and automatic fallbacks."
        )
    elif needs_reasoning or norm_task in _DEEP_REASONING_TASKS:
        mode = "deep_reasoning"
        provider = {
            "sort": "price",
            "require_parameters": True,
            "allow_fallbacks": auto_routing,
        }
        reasoning = {"effort": "high"}
        rationale = (
            "Deep reasoning price-sorted mode with effort='high' and require_parameters=True "
            "for complex synthesis, decision compilation, or root-cause forensics."
        )
    elif norm_task == _EXPLICIT_NITRO_OVERRIDE:
        mode = "nitro"
        provider = {
            "sort": "throughput",
            "allow_fallbacks": auto_routing,
        }
        if req_params:
            provider["require_parameters"] = True
        reasoning = None
        rationale = (
            "Explicit nitro override requested by caller: throughput-sorted routing "
            "with automatic fallbacks and zero reasoning caps."
        )
    elif (
        norm_task in _FLOOR_TASKS
        or norm_task in _HYPER_SQUAD_TASKS
        or norm_task in _NITRO_TASKS
        or (norm_latency_ms is not None and norm_latency_ms <= 600)
    ):
        mode = "floor"
        provider = {
            "sort": "price",
            "allow_fallbacks": auto_routing,
        }
        if req_params:
            provider["require_parameters"] = True
        reasoning = None
        rationale = (
            "Universal price-sorted floor mode routing to the least expensive healthy "
            "OpenRouter providers with automatic fallbacks and zero reasoning/token caps."
        )
    else:
        mode = "balanced"
        provider = {
            "sort": "price",
            "allow_fallbacks": auto_routing,
        }
        if req_params:
            provider["require_parameters"] = True
        reasoning = None
        rationale = (
            "Default price-sorted balanced mode routing to the least expensive healthy "
            "OpenRouter providers with automatic fallbacks and zero reasoning/token caps."
        )

    if health_tracker is not None:
        ignored = health_tracker.ignored_providers()
        if ignored:
            provider["ignore"] = ignored

    return {
        "mode": mode,
        "model": model.strip(),
        "task_kind": norm_task,
        "token_estimate": norm_tok_est,
        "latency_budget_ms": norm_latency_ms,
        "privacy_mode": norm_privacy,
        "base_url": base_url,
        "provider": provider,
        "reasoning": reasoning,
        "rationale": rationale,
        "daily_budget_usd": budget_policy["daily_budget_usd"],
        "uncapped": budget_policy["uncapped"],
        "budget_mode": budget_policy["mode"],
        "auto_provider_routing": auto_routing,
    }


def why_recommended_deepseek_v41_1214() -> dict[str, Any]:
    """Return structured + human-readable rationale for the recommended default."""
    return {
        "recommended_model": RECOMMENDED_MODEL,
        "companion_s1_model": _SSOT_JEV_MODEL_SLUG,
        "headline": (
            "deepseek/deepseek-v4.1-flash-1214 is our recommended default for downstream "
            "Fractalpus repos: frontier agentic quality at ~$0.00677/1M effective cached "
            "input across 59+ auto-routed OpenRouter endpoints (99.94% availability)."
        ),
        "pricing": {
            "listed_input_per_1m_usd": 0.02,
            "listed_output_per_1m_usd": 0.10,
            "effective_cached_input_per_1m_usd": 0.00677,
            "kv_cache_hit_rate_note": "95%+ KV-cache hits on repetitive agent/repo prefixes",
            "jev_s1_promo": "$0.021/1M input promo through 2026-12-31 UTC, $0 output",
        },
        "reliability": {
            "three_day_uptime_pct": 100.0,
            "routed_availability_pct": 99.94,
            "unrouted_availability_pct": 98.94,
            "endpoint_count": 59,
        },
        "architecture": {
            "release": "Dec 14, 2026 CED sparse MoE update",
            "context_window_tokens": 1_000_000,
            "parallel_tool_calling": True,
            "completion_speed_note": "Shorter completion times than Flash 1017",
        },
        "benchmarks": {
            "automation_bench_aa": "75.8% (#13/68)",
            "terminal_bench_4_1": "55.6% (#20/166)",
            "coding_agent_index": "49.0",
            "intelligence_index": "40.0 (#16/46)",
        },
        "summary_bullets": [
            "Dec 14, 2026 CED sparse MoE update with 1.0M context, parallel tool calling, and shorter completion times than Flash 1017.",
            "$0.02/1M input & $0.10/1M output listed — drops to ~$0.00677/1M weighted-average effective input with 95%+ KV-cache hits.",
            "100.00% 3-day uptime and 99.94% availability across 59+ OpenRouter endpoints (vs 98.94% without auto-routing).",
            "Top-tier agentic benchmarks: 75.8% AutomationBench-AA (#13/68), 55.6% Terminal-Bench 4.1 (#20/166), 49.0 Coding Agent Index, 40.0 Intelligence Index (#16/46).",
            "Pairs seamlessly with hosted jev-1.16.0 ($0.021/1M promo thru 2026-12-31 UTC, $0 output) for sub-second System-1 reflex gates.",
        ],
    }


_ROUTING_SUFFIX_RE = re.compile(r":(?:floor|nitro|online|exacto|extended)$")


def fetch_endpoints_snapshot(
    model: str = RECOMMENDED_MODEL,
    *,
    timeout_s: float = 8.0,
    base_url: str = OPENROUTER_BASE_URL,
    cache_ttl_s: float = 300.0,
) -> dict[str, Any]:
    """Fetch public OpenRouter Endpoints metadata (zero API key required).

    Uses an in-process TTL cache and returns a clean offline fallback dict on
    network or HTTP errors. Strips OpenRouter routing suffixes (e.g. ``:floor``)
    when constructing the ``/models/{base_model}/endpoints`` URL while
    preserving ``model`` in the returned dict.
    """
    if not isinstance(model, str) or not model.strip():
        raise ValueError(f"model must be a non-empty string, got {model!r}.")
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
        raise ValueError(  # noqa: TRY004
            f"timeout_s must be a positive finite number, got {timeout_s!r}."
        )
    t_val = float(timeout_s)
    if not math.isfinite(t_val) or t_val <= 0.0:
        raise ValueError(f"timeout_s must be a positive finite number, got {timeout_s!r}.")
    if isinstance(cache_ttl_s, bool) or not isinstance(cache_ttl_s, (int, float)):
        raise ValueError(  # noqa: TRY004
            f"cache_ttl_s must be a non-negative finite number, got {cache_ttl_s!r}."
        )
    ttl_val = float(cache_ttl_s)
    if not math.isfinite(ttl_val) or ttl_val < 0.0:
        raise ValueError(f"cache_ttl_s must be a non-negative finite number, got {cache_ttl_s!r}.")
    if not isinstance(base_url, str) or not base_url.strip().startswith(("http://", "https://")):
        return {
            "ok": False,
            "offline_fallback": True,
            "model": model,
            "endpoint_count": 0,
            "endpoints": [],
            "error": f"ValueError: invalid base_url {base_url!r}",
        }
    base_model = _ROUTING_SUFFIX_RE.sub("", model.strip())
    cache_key = f"{base_url.rstrip('/')}|{base_model}"
    now = time.monotonic()
    cached = _ENDPOINTS_CACHE.get(cache_key)
    if cached is not None and (now - cached[0]) < ttl_val:
        out = dict(cached[1])
        out["model"] = model
        return out

    encoded_model = urllib.parse.quote(base_model, safe="/")
    url = f"{base_url.rstrip('/')}/models/{encoded_model}/endpoints"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "fractalpus-provider-router/1.0"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
        endpoints = []
        if isinstance(data, dict):
            inner = data.get("data")
            if isinstance(inner, dict) and isinstance(inner.get("endpoints"), list):
                endpoints = inner["endpoints"]
            elif isinstance(data.get("endpoints"), list):
                endpoints = data["endpoints"]
        result = {
            "ok": True,
            "offline_fallback": False,
            "model": model,
            "endpoint_count": len(endpoints),
            "endpoints": endpoints,
            "error": None,
        }
        _ENDPOINTS_CACHE[cache_key] = (now, result)
        return dict(result)
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "offline_fallback": True,
            "model": model,
            "endpoint_count": 0,
            "endpoints": [],
            "error": f"{type(exc).__name__}: {exc}",
        }
