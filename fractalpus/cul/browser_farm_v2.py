"""Hyper-parallel real Chrome/Edge 32+ tab research & E2E farm (v2).

Composes ``fractalpus.cul.real_browser_bridge``, ``fractalpus.cul.cdp_channel``,
``fractalpus.cul.pool_scheduler.probe_live_host_headroom``, and
``fractalpus.cul.tier_policy`` to execute unbounded concurrent browser jobs
governed strictly by live host RAM/CPU headroom and per-origin HTTP 429 /
``Retry-After`` AIMD backpressure.

Hard invariants:
- ZERO invented tab or worker concurrency caps.
- Per-tab Tier-B human handoff isolation (CAPTCHA / MFA / login / payment
  pauses ONLY the affected tab while sibling tabs run unblocked; NEVER bypass
  or solve bot checks).
- Automatic CDP crash-reconnect recreates ONLY swarm-owned tabs and NEVER
  touches or closes user-owned tabs in ``attach_user`` mode.
- Extracted web content is always fenced with ``fence_untrusted_web_content``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
import html
import logging
import os
from pathlib import Path
import random
import re
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse
import uuid
from typing import Any, Protocol

from fractalpus.cul.errors import BridgeError, KillSwitchError, PermissionDeniedError, TerminalUIError
from fractalpus.cul.pool_scheduler import probe_live_host_headroom
from fractalpus.cul.real_browser_bridge import (
    DEFAULT_SWARM_TAB_GROUP_COLOR,
    DEFAULT_SWARM_TAB_GROUP_NAME,
    DiscoveredCDPEndpoint,
    SwarmTabHandle,
    UserBrowserSession,
    acquire_real_browser,
)
from fractalpus.cul.tier_policy import (
    AuthCredentialRejectedError,
    PolicyDecision,
    TierPolicy,
    fence_untrusted_web_content,
    validate_headless_browse_url,
    validate_unauthenticated_headers,
)

logger = logging.getLogger(__name__)

TAB_STATUS_PENDING = "PENDING"
TAB_STATUS_RUNNING = "RUNNING"
TAB_STATUS_COMPLETED = "COMPLETED"
TAB_STATUS_FAILED = "FAILED"
TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF = "PAUSED_FOR_HUMAN_HANDOFF"

TIER01_PER_TAB_RAM_MB: float = 32.0
TIER2_PER_TAB_RAM_MB: float = 180.0

try:
    from fractalpus.cul.blood_browser_installer import (
        BloodBrowserConfig,
        load_blood_browser_config,
    )
except ImportError:
    BloodBrowserConfig = None  # type: ignore[assignment,misc]
    load_blood_browser_config = None  # type: ignore[assignment]

try:
    from fractalpus.cul.blood_browser_adapter import (
        BloodBrowserFetchResult,
        BloodBrowserSwarmAdapter,
        EscalationReason,
        TierAffinityCache,
    )
except ImportError:
    BloodBrowserFetchResult = None  # type: ignore[assignment,misc]
    BloodBrowserSwarmAdapter = None  # type: ignore[assignment,misc]
    EscalationReason = None  # type: ignore[assignment,misc]
    TierAffinityCache = None  # type: ignore[assignment,misc]

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_CHALLENGE_BODY_MARKERS: tuple[tuple[str, str], ...] = (
    ("recaptcha", "CAPTCHA_WALL"),
    ("hcaptcha", "CAPTCHA_WALL"),
    ("cf-turnstile", "CAPTCHA_WALL"),
    ("verify you are human", "CAPTCHA_WALL"),
    ("captcha", "CAPTCHA_WALL"),
    ("two-factor authentication", "MFA_WALL"),
    ("enter your verification code", "MFA_WALL"),
    ("one-time passcode", "MFA_WALL"),
    ("sign in to continue", "LOGIN_WALL"),
)

_RECONNECTABLE_ERROR_MARKERS: tuple[str, ...] = (
    "websocket",
    "connection closed",
    "connection reset",
    "target closed",
    "target detached",
    "renderer crashed",
    "session closed",
    "cdp disconnected",
    "broken pipe",
    "eof",
)


def _emit_cul_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    provenance: str = "live_execution",
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.cul.browser_farm_v2"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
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
            organ_id,
            phase=f"cul:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _origin_of(url: str) -> str:
    parsed = urlparse((url or "").strip())
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    return (url or "unknown").strip().lower() or "unknown"


def parse_retry_after(
    value: str | int | float | None,
    *,
    now: float | None = None,
) -> float | None:
    """Parse an HTTP ``Retry-After`` header (delta-seconds or HTTP-date).

    Returns a non-negative delay in seconds, or ``None`` if *value* is absent
    or unparseable.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ref = time.time() if now is None else float(now)
        return max(0.0, dt.timestamp() - ref)
    except (TypeError, ValueError, OverflowError):
        return None


@dataclass
class OriginRateState:
    """Adaptive AIMD + Retry-After rate state for a single origin."""

    origin: str
    aimd_window: float | None = None
    in_flight: int = 0
    consecutive_429: int = 0
    backoff_count: int = 0
    cooldown_until: float = 0.0
    last_retry_after_s: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "origin": self.origin,
            "aimd_window": self.aimd_window,
            "in_flight": self.in_flight,
            "consecutive_429": self.consecutive_429,
            "backoff_count": self.backoff_count,
            "cooldown_until": self.cooldown_until,
            "last_retry_after_s": self.last_retry_after_s,
        }


class DynamicFarmGovernor:
    """Dynamic RAM / CPU / HTTP-429 backpressure governor with zero static caps.

    Computes admissible concurrent tabs purely from live host free RAM headroom
    (preserving ``min_free_ram_gb``) and optional live CPU load, plus per-origin
    HTTP 429 / ``Retry-After`` AIMD backpressure.
    """

    def __init__(
        self,
        *,
        min_free_ram_gb: float = 10.0,
        per_tab_ram_mb: float = TIER2_PER_TAB_RAM_MB,
        cpu_pressure_threshold: float = 0.85,
        aimd_additive_step: float = 1.0,
        aimd_multiplicative_decrease: float = 0.5,
        default_429_base_backoff_s: float = 0.25,
        headroom_probe: Callable[[], Mapping[str, Any]] = probe_live_host_headroom,
        cpu_load_probe: Callable[[], float] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        if min_free_ram_gb < 0:
            raise ValueError("min_free_ram_gb must be non-negative")
        if per_tab_ram_mb <= 0:
            raise ValueError("per_tab_ram_mb must be positive")
        if not (0.0 < aimd_multiplicative_decrease < 1.0):
            raise ValueError("aimd_multiplicative_decrease must be in (0, 1)")

        self.min_free_ram_gb = float(min_free_ram_gb)
        self.per_tab_ram_mb = float(per_tab_ram_mb)
        self.cpu_pressure_threshold = float(cpu_pressure_threshold)
        self.aimd_additive_step = float(aimd_additive_step)
        self.aimd_multiplicative_decrease = float(aimd_multiplicative_decrease)
        self.default_429_base_backoff_s = float(default_429_base_backoff_s)

        self._headroom_probe = headroom_probe
        self._cpu_load_probe = cpu_load_probe
        self._clock = clock
        self._wall_clock = wall_clock

        self._origins: dict[str, OriginRateState] = {}
        self._min_free_ram_gb_observed: float | None = None
        self._admissible_samples: list[int] = []
        self._total_429_backoffs: int = 0
        self._lock = asyncio.Lock()

    @classmethod
    def for_tier(cls, engine_tier: str, **kwargs: Any) -> DynamicFarmGovernor:
        """Create a governor parameterized for Tier-0/1 (32 MB/tab) or Tier-2 (180 MB/tab)."""
        tier_norm = (engine_tier or "").strip().lower()
        if tier_norm in {"tier0", "tier1", "tier01", "blood", "blood_tier0", "blood_tier1"}:
            per_tab = TIER01_PER_TAB_RAM_MB
        else:
            per_tab = TIER2_PER_TAB_RAM_MB
        kwargs.setdefault("per_tab_ram_mb", per_tab)
        return cls(**kwargs)

    def _origin_state(self, origin: str) -> OriginRateState:
        key = origin.lower().strip() or "unknown"
        state = self._origins.get(key)
        if state is None:
            state = OriginRateState(origin=key)
            self._origins[key] = state
        return state

    def compute_admissible_concurrency(self) -> tuple[int, dict[str, Any]]:
        """Compute admissible concurrent tabs from live host RAM and CPU."""
        headroom = dict(self._headroom_probe() or {})
        ram_avail_bytes = headroom.get("ram_available_bytes")
        cpu_count = headroom.get("cpu_count") or os.cpu_count() or 4

        free_ram_gb: float | None = None
        if isinstance(ram_avail_bytes, (int, float)) and ram_avail_bytes >= 0:
            free_ram_gb = float(ram_avail_bytes) / (1024.0**3)
            if (
                self._min_free_ram_gb_observed is None
                or free_ram_gb < self._min_free_ram_gb_observed
            ):
                self._min_free_ram_gb_observed = free_ram_gb

            reserve_bytes = int(self.min_free_ram_gb * (1024.0**3))
            usable_bytes = max(0.0, float(ram_avail_bytes) - reserve_bytes)
            per_tab_bytes = self.per_tab_ram_mb * (1024.0**2)
            ram_admissible = max(1, int(usable_bytes // per_tab_bytes))
        else:
            # If OS RAM probe is unavailable, derive dynamically from CPU count
            # without imposing any static cap.
            ram_admissible = max(1, int(cpu_count) * 4)

        cpu_load: float | None = None
        admissible = ram_admissible
        if self._cpu_load_probe is not None:
            try:
                raw_load = float(self._cpu_load_probe())
                cpu_load = max(0.0, min(1.0, raw_load))
                if cpu_load > self.cpu_pressure_threshold:
                    span = max(0.05, 1.0 - self.cpu_pressure_threshold)
                    excess = (cpu_load - self.cpu_pressure_threshold) / span
                    scale = max(0.25, 1.0 - 0.75 * excess)
                    admissible = max(1, int(admissible * scale))
            except Exception as exc:
                logger.debug("CPU load probe failed: %s", exc)

        self._admissible_samples.append(admissible)
        return admissible, {
            "free_ram_gb": free_ram_gb,
            "cpu_load": cpu_load,
            "cpu_count": cpu_count,
            "admissible_concurrency": admissible,
        }

    async def record_429(
        self,
        origin: str,
        *,
        retry_after: str | int | float | None = None,
        current_in_flight: int | None = None,
    ) -> float:
        """Record an HTTP 429 response, apply AIMD multiplicative decrease, and return delay."""
        async with self._lock:
            state = self._origin_state(origin)
            state.consecutive_429 += 1
            state.backoff_count += 1
            self._total_429_backoffs += 1

            base_window = (
                state.aimd_window
                if state.aimd_window is not None
                else float(max(2, current_in_flight or state.in_flight or 2))
            )
            state.aimd_window = max(1.0, base_window * self.aimd_multiplicative_decrease)

            parsed_delay = parse_retry_after(retry_after, now=self._wall_clock())
            if parsed_delay is not None:
                delay = parsed_delay
            else:
                delay = self.default_429_base_backoff_s * (2 ** min(state.consecutive_429 - 1, 6))

            now_mono = self._clock()
            state.last_retry_after_s = delay
            state.cooldown_until = max(state.cooldown_until, now_mono + delay)
            new_window = state.aimd_window
            backoff_count = state.backoff_count
        _emit_cul_decision_effect(
            action="record_429",
            consumer_id="cul.browser_farm_v2.backpressure_consumer",
            activation_mechanism="fractalpus/cul/browser_farm_v2.py:DynamicFarmGovernor.record_429",
            before=f"window:{base_window}",
            after=f"window:{new_window},delay_s:{delay:.3f}",
            receipt_id=f"429:{origin}:{backoff_count}",
            effective=True,
        )
        return delay

    async def record_success(self, origin: str) -> None:
        """Record a successful response and apply AIMD additive increase."""
        async with self._lock:
            state = self._origin_state(origin)
            state.consecutive_429 = 0
            if state.aimd_window is not None:
                state.aimd_window += self.aimd_additive_step / max(1.0, state.aimd_window)

    async def acquire_origin_slot(self, origin: str) -> None:
        """Wait for any active 429 cooldown and AIMD window capacity for *origin*."""
        while True:
            sleep_s = 0.0
            async with self._lock:
                state = self._origin_state(origin)
                now_mono = self._clock()
                if state.cooldown_until > now_mono:
                    sleep_s = state.cooldown_until - now_mono
                elif state.aimd_window is not None and state.in_flight >= int(state.aimd_window):
                    sleep_s = 0.02
                else:
                    state.in_flight += 1
                    return
            await asyncio.sleep(sleep_s)

    async def release_origin_slot(self, origin: str) -> None:
        """Release an acquired origin slot."""
        async with self._lock:
            state = self._origin_state(origin)
            state.in_flight = max(0, state.in_flight - 1)

    @property
    def total_429_backoffs(self) -> int:
        return self._total_429_backoffs

    @property
    def min_free_ram_gb_observed(self) -> float | None:
        return self._min_free_ram_gb_observed

    @property
    def admissible_samples(self) -> list[int]:
        return list(self._admissible_samples)

    def snapshot_telemetry(self) -> dict[str, Any]:
        admissible, probe_info = self.compute_admissible_concurrency()
        return {
            **probe_info,
            "admissible_concurrency": admissible,
            "min_free_ram_gb_target": self.min_free_ram_gb,
            "min_free_ram_gb_observed": self._min_free_ram_gb_observed,
            "per_tab_ram_mb": self.per_tab_ram_mb,
            "total_429_backoffs": self._total_429_backoffs,
            "origins": {k: v.to_dict() for k, v in self._origins.items()},
        }


@dataclass
class TabHandoffEvent:
    """Structured event emitted when a single tab pauses for Tier-B human handoff."""

    tab_id: str
    job_id: str
    url: str
    reason: str
    rule_id: str
    handoff_hint: str
    paused_at: float
    resumed_at: float | None = None
    operator_note: str = ""
    status: str = TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class TabHandoffState:
    """Per-tab Tier-B human handoff isolation manager.

    Pauses ONLY the specific tab that hits a login, MFA, CAPTCHA, payment, or
    destructive Tier-B gate while all sibling tabs continue executing unblocked.
    NEVER attempts to solve or bypass CAPTCHAs or bot checks.
    """

    def __init__(
        self,
        *,
        policy: TierPolicy | None = None,
        on_handoff: Callable[[TabHandoffEvent], Any] | None = None,
    ) -> None:
        self._policy = policy if policy is not None else TierPolicy()
        self._on_handoff = on_handoff
        self._events: dict[str, TabHandoffEvent] = {}
        self._resume_signals: dict[str, asyncio.Event] = {}

    def evaluate_job(
        self,
        action: str,
        url: str,
        *,
        context: Mapping[str, Any] | None = None,
    ) -> PolicyDecision:
        """Evaluate a tab action/URL against fail-closed TierPolicy."""
        return self._policy.evaluate(
            action,
            url,
            surface="browser",
            context=context or {},
        )

    def detect_challenge_in_response(
        self,
        *,
        url: str,
        http_status: int,
        body: str,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[str, str] | None:
        """Detect CAPTCHA, MFA, or login gates in an HTTP/DOM response."""
        lower_headers = {k.lower(): v for k, v in (headers or {}).items()}
        if lower_headers.get("x-tier-b-gate"):
            return (
                f"Server signaled Tier-B gate: {lower_headers['x-tier-b-gate']}",
                "SERVER_TIER_B_GATE",
            )
        if http_status in (401, 403):
            lower_body = (body or "").lower()
            for marker, rule_id in _CHALLENGE_BODY_MARKERS:
                if marker in lower_body:
                    return (
                        f"Challenge/auth wall detected in HTTP {http_status} response ({marker}).",
                        rule_id,
                    )
        lower_body = (body or "").lower()
        for marker, rule_id in _CHALLENGE_BODY_MARKERS:
            if marker in lower_body:
                return (
                    f"Challenge/auth wall detected on {url} ({marker}); human handoff required.",
                    rule_id,
                )
        return None

    def pause_tab(
        self,
        *,
        tab_id: str,
        job_id: str,
        url: str,
        reason: str,
        rule_id: str,
        handoff_hint: str = "Complete login, MFA, or CAPTCHA directly in the visible browser tab, then resume.",
    ) -> TabHandoffEvent:
        """Pause ONLY *job_id*/*tab_id* and emit a structured handoff event."""
        event = TabHandoffEvent(
            tab_id=tab_id,
            job_id=job_id,
            url=url,
            reason=reason,
            rule_id=rule_id,
            handoff_hint=handoff_hint,
            paused_at=time.time(),
            status=TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF,
        )
        self._events[job_id] = event
        self._resume_signals[job_id] = asyncio.Event()
        if self._on_handoff is not None:
            try:
                self._on_handoff(event)
            except Exception as exc:
                logger.warning("on_handoff callback raised for job %s: %s", job_id, exc)
        _emit_cul_decision_effect(
            action="pause_tab",
            consumer_id="cul.browser_farm_v2.handoff_consumer",
            activation_mechanism="fractalpus/cul/browser_farm_v2.py:TabHandoffState.pause_tab",
            before="running",
            after=f"paused:{rule_id}",
            receipt_id=f"handoff:{job_id}",
            effective=True,
        )
        return event

    def resume_tab(self, job_id: str, *, operator_note: str = "") -> TabHandoffEvent | None:
        """Mark a paused tab as resumed by the human operator."""
        event = self._events.get(job_id)
        if event is None:
            return None
        event.resumed_at = time.time()
        event.operator_note = operator_note
        event.status = TAB_STATUS_RUNNING
        signal = self._resume_signals.get(job_id)
        if signal is not None:
            signal.set()
        return event

    async def wait_for_resume(self, job_id: str, *, timeout: float | None = None) -> bool:
        """Await explicit human resume for *job_id*."""
        signal = self._resume_signals.get(job_id)
        if signal is None:
            return True
        try:
            await asyncio.wait_for(signal.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    def get_event(self, job_id: str) -> TabHandoffEvent | None:
        return self._events.get(job_id)

    def list_events(self) -> list[TabHandoffEvent]:
        return list(self._events.values())


@dataclass(frozen=True)
class TabJob:
    """Single research or E2E tab job submitted to ``HyperParallelBrowserFarmV2``."""

    job_id: str
    url: str
    action: str = "navigate"
    idempotent: bool = True
    context: dict[str, Any] = field(default_factory=dict)


@dataclass
class TabFetchOutcome:
    """Raw outcome returned by a pluggable browser farm backend."""

    target_id: str
    http_status: int
    title: str
    body: str
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class TabExecutionResult:
    """Per-tab execution result included in ``BrowserFarmRunReport``."""

    job_id: str
    url: str
    status: str
    http_status: int | None = None
    title: str = ""
    content_excerpt: str = ""
    latency_ms: float = 0.0
    reconnect_count: int = 0
    backoff_429_count: int = 0
    handoff_event: TabHandoffEvent | None = None
    error: str | None = None
    target_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.handoff_event is not None:
            data["handoff_event"] = self.handoff_event.to_dict()
        return data


@dataclass
class BrowserFarmRunReport:
    """Aggregate telemetry and per-tab outcomes for a farm batch run."""

    run_id: str
    total_jobs: int
    completed_count: int
    paused_handoff_count: int
    failed_count: int
    peak_concurrency: int
    total_reconnects: int
    total_429_backoffs: int
    min_free_ram_gb_observed: float | None
    admissible_concurrency_samples: list[int]
    elapsed_ms: float
    results: list[TabExecutionResult]
    handoff_events: list[TabHandoffEvent]

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "total_jobs": self.total_jobs,
            "completed_count": self.completed_count,
            "paused_handoff_count": self.paused_handoff_count,
            "failed_count": self.failed_count,
            "peak_concurrency": self.peak_concurrency,
            "total_reconnects": self.total_reconnects,
            "total_429_backoffs": self.total_429_backoffs,
            "min_free_ram_gb_observed": self.min_free_ram_gb_observed,
            "admissible_concurrency_samples": list(self.admissible_concurrency_samples),
            "elapsed_ms": self.elapsed_ms,
            "results": [r.to_dict() for r in self.results],
            "handoff_events": [e.to_dict() for e in self.handoff_events],
        }


class BrowserFarmBackend(Protocol):
    """Pluggable CDP / loopback transport backend for ``HyperParallelBrowserFarmV2``."""

    @property
    def protected_user_target_ids(self) -> frozenset[str]:
        ...

    async def execute_tab(self, job: TabJob) -> TabFetchOutcome:
        ...

    async def reconnect(self) -> None:
        ...

    async def close_swarm_tab(self, target_id: str) -> None:
        ...


class CDPReconnectSupervisor:
    """Automatic CDP crash-reconnect and swarm-only tab recovery supervisor.

    Detects dropped WebSockets, crashed renderers, or detached targets,
    reconnects the CDP transport with bounded exponential backoff + jitter,
    and recreates ONLY swarm-owned tabs (never touching or closing user-owned
    tabs in ``attach_user`` mode).
    """

    def __init__(
        self,
        *,
        max_reconnect_attempts: int = 3,
        base_backoff_s: float = 0.05,
        backoff_ceiling_s: float = 2.0,
        jitter_ratio: float = 0.25,
        rng: random.Random | None = None,
    ) -> None:
        self.max_reconnect_attempts = max(0, int(max_reconnect_attempts))
        self.base_backoff_s = max(0.001, float(base_backoff_s))
        self.backoff_ceiling_s = max(self.base_backoff_s, float(backoff_ceiling_s))
        self.jitter_ratio = max(0.0, float(jitter_ratio))
        self._rng = rng if rng is not None else random.Random()
        self._swarm_owned_targets: set[str] = set()
        self._reconnect_lock = asyncio.Lock()
        self.total_reconnects: int = 0

    @staticmethod
    def is_reconnectable_error(exc: BaseException) -> bool:
        if isinstance(exc, (TerminalUIError, PermissionError)):
            return False
        if isinstance(exc, (BridgeError, ConnectionError, OSError)):
            return True
        msg = str(exc).lower()
        return any(marker in msg for marker in _RECONNECTABLE_ERROR_MARKERS)

    def register_swarm_target(
        self,
        target_id: str,
        *,
        protected_user_targets: frozenset[str],
    ) -> None:
        if target_id in protected_user_targets:
            raise BridgeError(
                f"Refusing to claim protected user-owned target {target_id!r} as swarm-owned"
            )
        self._swarm_owned_targets.add(target_id)

    async def safe_close_swarm_tab(
        self,
        backend: BrowserFarmBackend,
        target_id: str,
    ) -> None:
        """Close *target_id* ONLY if it is swarm-owned and not a protected user tab."""
        if target_id in backend.protected_user_target_ids:
            logger.warning("Skipping close on protected user tab %s", target_id)
            return
        if target_id not in self._swarm_owned_targets:
            return
        await backend.close_swarm_tab(target_id)
        self._swarm_owned_targets.discard(target_id)

    def _compute_backoff(self, attempt: int) -> float:
        raw = min(self.backoff_ceiling_s, self.base_backoff_s * (2**attempt))
        jitter = raw * self.jitter_ratio * self._rng.random()
        return raw + jitter

    async def execute_with_recovery(
        self,
        backend: BrowserFarmBackend,
        job: TabJob,
    ) -> tuple[TabFetchOutcome, int]:
        """Execute *job* with automatic CDP crash-reconnect for idempotent jobs."""
        reconnects = 0
        for attempt in range(self.max_reconnect_attempts + 1):
            try:
                outcome = await backend.execute_tab(job)
                self.register_swarm_target(
                    outcome.target_id,
                    protected_user_targets=backend.protected_user_target_ids,
                )
                return outcome, reconnects
            except Exception as exc:
                if (
                    not job.idempotent
                    or not self.is_reconnectable_error(exc)
                    or attempt >= self.max_reconnect_attempts
                ):
                    raise
                delay = self._compute_backoff(attempt)
                await asyncio.sleep(delay)
                async with self._reconnect_lock:
                    await backend.reconnect()
                    self.total_reconnects += 1
                reconnects += 1
        raise BridgeError(f"Exhausted reconnect attempts for job {job.job_id}")


class LoopbackHTTPFarmBackend:
    """Deterministic real-network loopback HTTP backend for E2E farm tests and CLI smoke."""

    def __init__(
        self,
        *,
        timeout_s: float = 10.0,
        protected_user_target_ids: frozenset[str] = frozenset(),
        fault_injector: Callable[[TabJob, int], BaseException | None] | None = None,
    ) -> None:
        self._timeout_s = float(timeout_s)
        self._protected_user_target_ids = frozenset(protected_user_target_ids)
        self._fault_injector = fault_injector
        self._attempts: dict[str, int] = {}
        self.reconnect_calls: int = 0
        self.closed_swarm_targets: list[str] = []

    @property
    def protected_user_target_ids(self) -> frozenset[str]:
        return self._protected_user_target_ids

    async def reconnect(self) -> None:
        self.reconnect_calls += 1

    async def close_swarm_tab(self, target_id: str) -> None:
        if target_id in self._protected_user_target_ids:
            raise BridgeError(f"Attempted to close protected user tab {target_id!r}")
        self.closed_swarm_targets.append(target_id)

    def _sync_fetch(self, url: str) -> tuple[int, str, dict[str, str]]:
        req = urllib.request.Request(url, headers={"User-Agent": "Fractalpus-BrowserFarmV2/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=self._timeout_s) as resp:
                status = int(resp.status)
                raw_body = resp.read().decode("utf-8", errors="replace")
                headers = {k.lower(): v for k, v in resp.headers.items()}
                return status, raw_body, headers
        except urllib.error.HTTPError as err:
            raw_body = ""
            try:
                raw_body = err.read().decode("utf-8", errors="replace")
            except Exception:
                raw_body = ""
            headers = {k.lower(): v for k, v in err.headers.items()} if err.headers else {}
            return int(err.code), raw_body, headers

    async def execute_tab(self, job: TabJob) -> TabFetchOutcome:
        attempt = self._attempts.get(job.job_id, 0)
        self._attempts[job.job_id] = attempt + 1
        if self._fault_injector is not None:
            injected = self._fault_injector(job, attempt)
            if injected is not None:
                raise injected

        status, body, headers = await asyncio.to_thread(self._sync_fetch, job.url)
        match = _TITLE_RE.search(body)
        title = html.unescape(match.group(1)).strip() if match else ""
        target_id = f"swarm-tab-{job.job_id}-{attempt}"
        return TabFetchOutcome(
            target_id=target_id,
            http_status=status,
            title=title,
            body=body,
            headers=headers,
        )


class RealBrowserBridgeBackend:
    """Real Chrome/Edge CDP backend composing ``acquire_real_browser``."""

    def __init__(
        self,
        *,
        mode: str = "attach_user",
        allow_live_browser_attach: bool = False,
        cdp_url: str | None = None,
        profile_dir: str | None = None,
        tab_group_name: str = DEFAULT_SWARM_TAB_GROUP_NAME,
        tab_group_color: str = DEFAULT_SWARM_TAB_GROUP_COLOR,
        allowed_origins: Sequence[str] = (),
        allow_public_https: bool = False,
        timeout_s: float = 15.0,
    ) -> None:
        self._mode = mode
        self._allow_live_browser_attach = bool(allow_live_browser_attach)
        self._cdp_url = cdp_url
        self._profile_dir = profile_dir
        self._tab_group_name = tab_group_name
        self._tab_group_color = tab_group_color
        self._allowed_origins = tuple(allowed_origins)
        self._allow_public_https = bool(allow_public_https)
        self._timeout_s = float(timeout_s)
        self._browser: Any = None
        self._session: Any = None
        self._handles: dict[str, SwarmTabHandle] = {}
        self._bootstrap_lock: asyncio.Lock | None = None
        self._bootstrap_lock_loop: asyncio.AbstractEventLoop | None = None

    def _get_bootstrap_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._bootstrap_lock is None or self._bootstrap_lock_loop is not loop:
            self._bootstrap_lock = asyncio.Lock()
            self._bootstrap_lock_loop = loop
        return self._bootstrap_lock

    @property
    def protected_user_target_ids(self) -> frozenset[str]:
        if self._session is not None and hasattr(self._session, "initial_user_target_ids"):
            return frozenset(self._session.initial_user_target_ids)
        return frozenset()

    def _ensure_session(self) -> Any:
        if self._session is not None:
            return self._session
        acquired = acquire_real_browser(
            mode=self._mode,
            allow_live_browser_attach=self._allow_live_browser_attach,
            cdp_url=self._cdp_url,
            profile_dir=self._profile_dir,
            allowed_origins=self._allowed_origins,
            allow_public_https=self._allow_public_https,
            timeout=self._timeout_s,
        )
        if hasattr(acquired, "open_swarm_tab"):
            if hasattr(acquired, "tab_group_name"):
                acquired.tab_group_name = self._tab_group_name
            if hasattr(acquired, "tab_group_color"):
                acquired.tab_group_color = self._tab_group_color
            self._session = acquired
            return self._session

        # PersistentSwarmBrowser (or any object lacking open_swarm_tab): wrap in UserBrowserSession
        self._browser = acquired
        http_url = str(getattr(acquired, "http_url", "") or getattr(acquired, "debug_url", "") or "")
        ws_url = str(getattr(acquired, "browser_ws_url", "") or "")
        browser_name = str(getattr(acquired, "browser_name", "chromium") or "chromium")
        port_raw = getattr(acquired, "port", None)
        if isinstance(port_raw, int) and not isinstance(port_raw, bool) and port_raw > 0:
            port = port_raw
        else:
            parsed = urlparse(http_url)
            port = int(parsed.port or 0)
        profile_dir_str = str(getattr(acquired, "profile_dir", "") or self._profile_dir or "")
        endpoint = DiscoveredCDPEndpoint(
            browser_name=browser_name,
            port=port,
            http_url=http_url,
            browser_ws_url=ws_url,
            user_data_dir=profile_dir_str,
            source="persistent_profile",
        )
        self._session = UserBrowserSession(
            endpoint=endpoint,
            initial_user_target_ids=(),
            tab_group_name=self._tab_group_name,
            tab_group_color=self._tab_group_color,
            allowed_origins=self._allowed_origins,
            allow_public_https=self._allow_public_https,
            timeout=self._timeout_s,
        )
        return self._session

    async def aclose(self) -> None:
        """Asynchronously close CDP session/channel and terminate any owned browser process."""
        session = self._session
        browser = self._browser
        self._session = None
        self._browser = None
        self._handles.clear()
        try:
            if session is not None:
                close_fn = getattr(session, "close", None)
                if callable(close_fn):
                    res = close_fn()
                    if asyncio.iscoroutine(res):
                        await res
        except Exception as exc:
            logger.debug("Best-effort session aclose failed: %s", exc)
        finally:
            if browser is not None:
                browser_close = getattr(browser, "close", None)
                if callable(browser_close):
                    browser_close()

    def close(self) -> None:
        """Synchronously close CDP session and terminate any owned browser process."""
        session = self._session
        browser = self._browser
        self._session = None
        self._browser = None
        self._handles.clear()
        try:
            if session is not None:
                close_fn = getattr(session, "close", None)
                if callable(close_fn):
                    res = close_fn()
                    if asyncio.iscoroutine(res):
                        try:
                            asyncio.get_running_loop()
                        except RuntimeError:
                            asyncio.run(res)
                        else:
                            res.close()
        except Exception as exc:
            logger.debug("Best-effort session close failed: %s", exc)
        finally:
            if browser is not None:
                browser_close = getattr(browser, "close", None)
                if callable(browser_close):
                    browser_close()

    async def reconnect(self) -> None:
        try:
            await self.aclose()
        except Exception as exc:
            logger.debug("Cleanup before reconnect failed: %s", exc)
        self._ensure_session()

    async def close_swarm_tab(self, target_id: str) -> None:
        if target_id in self.protected_user_target_ids:
            raise BridgeError(f"Refusing to close user-owned tab {target_id!r}")
        handle = self._handles.pop(target_id, None)
        if self._session is not None:
            if hasattr(self._session, "close_swarm_tab"):
                await self._session.close_swarm_tab(target_id)
            elif getattr(self._session, "channel", None) is not None and handle is not None:
                await self._session.channel.close_tab(handle.session_id, timeout=min(self._timeout_s, 5.0))
                swarm_ids = getattr(self._session, "swarm_target_ids", None)
                if isinstance(swarm_ids, set):
                    swarm_ids.discard(target_id)
                swarm_tabs = getattr(self._session, "swarm_tabs", None)
                if isinstance(swarm_tabs, dict):
                    swarm_tabs.pop(target_id, None)

    async def execute_tab(self, job: TabJob) -> TabFetchOutcome:
        session = self._ensure_session()
        needs_bootstrap = getattr(session, "channel", None) is None or not getattr(session, "swarm_tabs", None)
        if needs_bootstrap:
            async with self._get_bootstrap_lock():
                handle = await session.open_swarm_tab(
                    url=job.url,
                    background=True,
                    timeout=self._timeout_s,
                )
        else:
            handle = await session.open_swarm_tab(
                url=job.url,
                background=True,
                timeout=self._timeout_s,
            )
        self._handles[handle.target_id] = handle
        channel = getattr(session, "channel", None)
        title = ""
        body = ""
        http_status: int | None = None
        response_headers: dict[str, str] = {}

        def _normalize_headers(raw_headers: Any) -> dict[str, str]:
            if not isinstance(raw_headers, Mapping):
                return {}
            return {str(k).lower(): str(v) for k, v in raw_headers.items()}

        def _consume_network_event(event: Any) -> None:
            nonlocal http_status
            if not isinstance(event, Mapping):
                return
            if event.get("method") != "Network.responseReceived":
                return
            ev_session = event.get("sessionId")
            if ev_session and str(ev_session) != str(handle.session_id):
                return
            params = event.get("params") or {}
            if not isinstance(params, Mapping):
                return
            if params.get("type") not in (None, "Document"):
                return
            resp = params.get("response") or {}
            if not isinstance(resp, Mapping):
                return
            raw_status = resp.get("status")
            if isinstance(raw_status, (int, float)) and not isinstance(raw_status, bool):
                status_int = int(raw_status)
                if status_int > 0:
                    http_status = status_int
            hdrs = _normalize_headers(resp.get("headers"))
            if hdrs:
                response_headers.update(hdrs)

        def _drain_channel_events(ch: Any) -> None:
            for attr in ("poll_events", "drain_events"):
                fn = getattr(ch, attr, None)
                if callable(fn):
                    try:
                        events = fn(handle.session_id)
                    except TypeError:
                        try:
                            events = fn()
                        except Exception:
                            events = ()
                    except Exception:
                        events = ()
                    if isinstance(events, Sequence) and not isinstance(events, (str, bytes)):
                        for ev in events:
                            _consume_network_event(ev)
            queued = getattr(ch, "events", None)
            if isinstance(queued, Sequence) and not isinstance(queued, (str, bytes)):
                for ev in list(queued):
                    _consume_network_event(ev)

        if channel is not None:
            import json

            unsub: Callable[[], Any] | None = None
            remove_fn: Callable[[Any], Any] | None = None
            for reg_attr, rem_attr in (
                ("on_event", "off_event"),
                ("add_event_listener", "remove_event_listener"),
                ("add_event_callback", "remove_event_callback"),
                ("subscribe", "unsubscribe"),
            ):
                reg_fn = getattr(channel, reg_attr, None)
                if callable(reg_fn):
                    try:
                        maybe_unsub = reg_fn(_consume_network_event)
                        if callable(maybe_unsub):
                            unsub = maybe_unsub
                        else:
                            cand_rem = getattr(channel, rem_attr, None)
                            if callable(cand_rem):
                                remove_fn = cand_rem
                    except Exception as exc:
                        logger.debug("CDP event listener registration failed: %s", exc)
                    break

            try:
                try:
                    await channel.send_command(
                        handle.session_id,
                        "Network.enable",
                        {},
                        timeout=min(self._timeout_s, 5.0),
                    )
                except Exception as exc:
                    logger.debug("Best-effort Network.enable failed: %s", exc)

                _drain_channel_events(channel)

                eval_expr = (
                    "(() => {"
                    "const nav = (typeof performance !== 'undefined' && performance.getEntriesByType) "
                    "? (performance.getEntriesByType('navigation')[0] || {}) : {};"
                    "return JSON.stringify({"
                    "ready: document.readyState || '', "
                    "title: document.title || '', "
                    "text: (document.body && document.body.innerText) ? document.body.innerText.slice(0, 4000) : '', "
                    "responseStatus: typeof nav.responseStatus === 'number' ? nav.responseStatus : null, "
                    "transferSize: typeof nav.transferSize === 'number' ? nav.transferSize : null"
                    "});"
                    "})()"
                )
                deadline = time.monotonic() + min(self._timeout_s, 5.0)
                perf_status: int | None = None
                while True:
                    eval_resp = await channel.send_command(
                        handle.session_id,
                        "Runtime.evaluate",
                        {
                            "expression": eval_expr,
                            "returnByValue": True,
                        },
                        timeout=self._timeout_s,
                    )
                    _drain_channel_events(channel)
                    if isinstance(eval_resp, Mapping):
                        ev_list = eval_resp.get("events")
                        if isinstance(ev_list, Sequence) and not isinstance(ev_list, (str, bytes)):
                            for ev in ev_list:
                                _consume_network_event(ev)
                        resp_hdrs = _normalize_headers(eval_resp.get("headers"))
                        if resp_hdrs:
                            response_headers.update(resp_hdrs)
                        for status_key in ("http_status", "status"):
                            raw_st = eval_resp.get(status_key)
                            if (
                                http_status is None
                                and isinstance(raw_st, (int, float))
                                and not isinstance(raw_st, bool)
                                and int(raw_st) > 0
                            ):
                                http_status = int(raw_st)

                    raw_val = (
                        (eval_resp or {})
                        .get("result", {})
                        .get("result", {})
                        .get("value", "")
                    )
                    if not raw_val and isinstance(eval_resp, dict):
                        raw_val = (eval_resp.get("result") or {}).get("value", "")
                    ready_state = ""
                    if isinstance(raw_val, str) and raw_val:
                        try:
                            parsed = json.loads(raw_val)
                            ready_state = str(parsed.get("ready", ""))
                            title = str(parsed.get("title", ""))
                            body = str(parsed.get("text", ""))
                            raw_perf_status = parsed.get("responseStatus")
                            if (
                                isinstance(raw_perf_status, (int, float))
                                and not isinstance(raw_perf_status, bool)
                                and int(raw_perf_status) > 0
                            ):
                                perf_status = int(raw_perf_status)
                            parsed_hdrs = _normalize_headers(parsed.get("headers"))
                            if parsed_hdrs:
                                response_headers.update(parsed_hdrs)
                        except Exception:
                            body = raw_val
                            break
                    if ready_state == "complete" or title or body or time.monotonic() >= deadline:
                        break
                    await asyncio.sleep(0.05)

                if http_status is None and perf_status is not None:
                    http_status = perf_status
            finally:
                if unsub is not None:
                    try:
                        unsub()
                    except Exception:
                        pass
                elif remove_fn is not None:
                    try:
                        remove_fn(_consume_network_event)
                    except Exception:
                        pass

        return TabFetchOutcome(
            target_id=handle.target_id,
            http_status=int(http_status) if http_status is not None else 200,
            title=title,
            body=body,
            headers=response_headers,
        )


def _normalize_escalation_reason(reason: Any) -> Any:
    """Normalize reason values for ``TierAffinityCache.record()``."""
    if EscalationReason is None:
        if reason is None:
            return "NONE"
        val = getattr(reason, "value", None)
        if isinstance(val, str):
            return "NONE" if val.strip().upper() in {"", "NONE"} else val
        s = str(reason).strip()
        return "NONE" if s.upper() in {"", "NONE"} else s
    if isinstance(reason, EscalationReason):
        return reason
    if reason is None:
        return EscalationReason.NONE
    raw = str(getattr(reason, "value", reason) or "").strip()
    if not raw or raw.upper() == "NONE":
        return EscalationReason.NONE
    lower = raw.lower()
    for member in EscalationReason:
        if member.value == lower or member.name.lower() == lower:
            return member
    return raw


class _FallbackTierAffinityCache:
    """Lightweight fallback origin-level tier affinity cache when L2-B is not installed."""

    def __init__(self, *, default_ttl_sec: float = 300.0) -> None:
        self._default_ttl_sec = max(1.0, float(default_ttl_sec))
        self._entries: dict[tuple[str, str], tuple[str, Any, float]] = {}

    @staticmethod
    def _key(origin: str, route_pattern: str = "/") -> tuple[str, str]:
        norm_route = (route_pattern or "/").strip() or "/"
        if not norm_route.startswith("/"):
            norm_route = "/" + norm_route
        return _origin_of(origin), norm_route

    def lookup(
        self,
        origin: str,
        route_pattern: str = "/",
        *,
        now: float | None = None,
    ) -> tuple[str, Any] | None:
        ts = time.time() if now is None else float(now)
        key = self._key(origin, route_pattern)
        entry = self._entries.get(key)
        if entry is None:
            return None
        tier, reason, expires_at = entry
        if ts >= expires_at:
            self._entries.pop(key, None)
            return None
        return tier, reason

    def record(
        self,
        origin: str,
        route_pattern: str = "/",
        *,
        tier: str,
        reason: Any = None,
        ttl_sec: float | None = None,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else float(now)
        ttl = self._default_ttl_sec if ttl_sec is None else max(0.0, float(ttl_sec))
        norm_reason = _normalize_escalation_reason(reason)
        self._entries[self._key(origin, route_pattern)] = (
            str(tier),
            norm_reason,
            ts + ttl,
        )

    def should_route_tier2(
        self,
        origin: str,
        route_pattern: str = "/",
        *,
        now: float | None = None,
    ) -> tuple[bool, Any]:
        found = self.lookup(origin, route_pattern, now=now)
        if found is None:
            return False, None
        tier, reason = found
        tier_norm = str(tier).strip().lower()
        reason_norm = str(getattr(reason, "value", reason) or "").strip().upper()
        if tier_norm in {"tier2", "tier_2", "chromium_tier2", "chrome_tier2"} or (
            reason_norm not in {"", "NONE"}
        ):
            return True, reason
        return False, reason

    def clear(self) -> None:
        self._entries.clear()


class TieredBrowserFarmBackend:
    """Default-ON 2-tier composite ``BrowserFarmBackend`` (Tier-0/1 Blood -> Tier-2 Chrome/Edge)."""

    def __init__(
        self,
        *,
        tier01_adapter: Any | None = None,
        tier2_backend: BrowserFarmBackend | None = None,
        affinity_cache: Any | None = None,
        config: Any | None = None,
        repo_root: str | Path | None = None,
    ) -> None:
        self._repo_root = Path(repo_root) if repo_root is not None else None
        self._config = config
        if self._config is None and callable(load_blood_browser_config):
            self._config = load_blood_browser_config(repo_root=self._repo_root)

        if affinity_cache is not None:
            self._affinity_cache = affinity_cache
        elif TierAffinityCache is not None:
            try:
                self._affinity_cache = TierAffinityCache()
            except Exception:
                self._affinity_cache = _FallbackTierAffinityCache()
        else:
            self._affinity_cache = _FallbackTierAffinityCache()

        self._tier01_adapter = tier01_adapter
        if (
            self._tier01_adapter is None
            and not self._is_blood_browser_disabled()
            and BloodBrowserSwarmAdapter is not None
        ):
            self._tier01_adapter = BloodBrowserSwarmAdapter(config=self._config)

        self._tier2_backend: BrowserFarmBackend | None = tier2_backend
        self._policy = TierPolicy()
        self._handoff_detector = TabHandoffState(policy=self._policy)

        self._tier01_hits: int = 0
        self._tier2_preflight_routes: int = 0
        self._tier2_escalations: int = 0
        self._tier_b_escalations: int = 0
        self._affinity_hits: int = 0
        self._last_route_by_job: dict[str, str] = {}

    @property
    def stats(self) -> dict[str, Any]:
        return {
            "tier01_hits": self._tier01_hits,
            "tier2_preflight_routes": self._tier2_preflight_routes,
            "tier2_escalations": self._tier2_escalations,
            "tier_b_escalations": self._tier_b_escalations,
            "affinity_hits": self._affinity_hits,
            "last_route_by_job": dict(self._last_route_by_job),
        }

    @property
    def protected_user_target_ids(self) -> frozenset[str]:
        if self._tier2_backend is not None:
            return self._tier2_backend.protected_user_target_ids
        return frozenset()

    def _is_blood_browser_disabled(self) -> bool:
        env_val = os.environ.get("FRACTALPUS_BLOOD_BROWSER_DISABLED", "").strip().lower()
        if env_val in {"1", "true", "yes", "on"}:
            return True
        if self._config is not None and getattr(self._config, "enabled", True) is False:
            return True
        return False

    def _get_tier2_backend(self) -> BrowserFarmBackend:
        if self._tier2_backend is None:
            self._tier2_backend = RealBrowserBridgeBackend(
                mode="persistent_profile",
                allow_public_https=True,
            )
        return self._tier2_backend

    def _validate_destination(self, job: TabJob) -> None:
        """Apply the same firewall to all routes, including cached and forced ones."""
        if self._policy.is_kill_switch_engaged() or os.getenv("FRACTALPUS_CUL_KILL_SWITCH", "").strip() == "1":
            raise KillSwitchError("CUL kill switch is engaged; halting browser farm.")
        headers = (job.context or {}).get("headers")
        if headers is not None and not isinstance(headers, Mapping):
            raise AuthCredentialRejectedError("Expected a mapping of browser request headers.")
        validate_unauthenticated_headers(headers, url=job.url)
        # Use the adapter's configured resolver when present. Disabled or absent
        # adapters still have to pass the standard destination check.
        validate = getattr(self._tier01_adapter, "validate_destination", None)
        if callable(validate):
            validate(job.url)
        else:
            validate_headless_browse_url(job.url)

    def _preflight_tier2_reason(self, job: TabJob) -> str | None:
        if self._is_blood_browser_disabled():
            return "blood_browser_disabled"
        if self._tier01_adapter is None:
            return "tier01_adapter_unavailable"
        is_avail_fn = getattr(self._tier01_adapter, "is_available", None)
        if callable(is_avail_fn) and not is_avail_fn():
            return "tier01_adapter_not_available"

        ctx = job.context or {}
        if bool(ctx.get("force_tier2")) or str(ctx.get("pixel_parity", "")).strip().lower() == "chromium_blink":
            return "explicit_tier2_or_pixel_parity"

        if bool(ctx.get("requires_auth")):
            return "auth_required"
        if ctx.get("cookies"):
            return "cookies_present"
        if ctx.get("profile_dir"):
            return "profile_dir_present"
        origin = _origin_of(job.url)
        should_t2, reason = self._affinity_cache.should_route_tier2(origin)
        if should_t2:
            if not getattr(_normalize_escalation_reason(reason), "permits_tier2", False):
                raise PermissionDeniedError("Cached escalation lacks a permitted capability reason.")
            self._affinity_hits += 1
            return "affinity_cache_tier2"

        return None

    @staticmethod
    def _reason_to_str(reason: Any) -> str:
        if reason is None:
            return ""
        val = getattr(reason, "value", None)
        if isinstance(val, str) and val:
            return val
        name = getattr(reason, "name", None)
        if isinstance(name, str) and name:
            return name
        return str(reason)

    @staticmethod
    def _extract_fenced_text(result: Any) -> str:
        fc = getattr(result, "fenced_content", None)
        if fc is not None:
            ft = getattr(fc, "fenced_text", None)
            if isinstance(ft, str):
                return ft
            if isinstance(fc, str):
                return fc
        body = getattr(result, "body", None)
        if isinstance(body, str):
            return body
        return ""

    async def execute_tab(self, job: TabJob) -> TabFetchOutcome:
        def _emit_route_outcome(outcome: TabFetchOutcome) -> TabFetchOutcome:
            _emit_cul_decision_effect(
                action="execute_tab",
                consumer_id="cul.browser_farm_v2.tiered_router_consumer",
                activation_mechanism="fractalpus/cul/browser_farm_v2.py:TieredBrowserFarmBackend.execute_tab",
                before=f"job:{job.job_id}",
                after=self._last_route_by_job[job.job_id],
                receipt_id=f"route:{job.job_id}:{outcome.http_status}",
                effective=bool(outcome.http_status and 100 <= outcome.http_status <= 599),
            )
            return outcome

        await asyncio.to_thread(self._validate_destination, job)
        preflight_reason = self._preflight_tier2_reason(job)
        if preflight_reason is not None:
            self._tier2_preflight_routes += 1
            self._last_route_by_job[job.job_id] = f"tier2_preflight:{preflight_reason}"
            outcome = await self._get_tier2_backend().execute_tab(job)
            return _emit_route_outcome(outcome)

        origin = _origin_of(job.url)
        # A denial can also occur after initial validation (e.g. redirect or
        # DNS rebind). Propagate exceptions without touching either route cache.
        afetch_fn = getattr(self._tier01_adapter, "afetch", None)
        if callable(afetch_fn):
            result = await afetch_fn(job.url)
        else:
            result = await asyncio.to_thread(self._tier01_adapter.fetch, job.url)

        raw_reason = getattr(result, "escalation_reason", None)
        reason_str = self._reason_to_str(raw_reason)
        reason_upper = reason_str.strip().upper()
        requires_tier_b = bool(getattr(result, "requires_tier_b_pause", False))
        requires_tier2 = bool(getattr(result, "requires_tier2", False))
        raw_status = getattr(result, "status_code", getattr(result, "http_status", None))
        http_status = raw_status if isinstance(raw_status, int) and 100 <= raw_status <= 599 else 0
        body_text = self._extract_fenced_text(result)
        raw_hdrs = getattr(result, "headers", None)
        merged_headers: dict[str, str] = (
            {str(k).lower(): str(v) for k, v in raw_hdrs.items()}
            if isinstance(raw_hdrs, Mapping)
            else {}
        )

        challenge = self._handoff_detector.detect_challenge_in_response(
            url=job.url,
            http_status=http_status,
            body=body_text,
            headers=merged_headers,
        )
        is_tier_b_wall = (
            requires_tier_b
            or getattr(_normalize_escalation_reason(raw_reason), "requires_human", False)
            or challenge is not None
        )

        if is_tier_b_wall:
            self._tier_b_escalations += 1
            self._last_route_by_job[job.job_id] = "tier_b_human_handoff"
            merged_headers["x-tier-b-gate"] = challenge[1] if challenge else reason_str or "TIER_B_HUMAN_HANDOFF"
            outcome = TabFetchOutcome(
                target_id=f"blood-{job.job_id}",
                http_status=http_status,
                title=str(getattr(result, "title", "") or ""),
                body=body_text,
                headers=merged_headers,
            )
            return _emit_route_outcome(outcome)

        if requires_tier2 or (reason_upper and reason_upper != "NONE"):
            if not getattr(_normalize_escalation_reason(raw_reason), "permits_tier2", False):
                raise PermissionDeniedError("Blood escalation lacks a permitted capability reason.")
            self._affinity_cache.record(
                origin,
                "/",
                tier="tier2",
                reason=_normalize_escalation_reason(raw_reason or reason_str),
            )
            self._tier2_escalations += 1
            self._last_route_by_job[job.job_id] = f"tier2_escalation:{reason_str or 'requires_tier2'}"
            outcome = await self._get_tier2_backend().execute_tab(job)
            return _emit_route_outcome(outcome)

        if not http_status or getattr(result, "ok", True) is not True:
            raise PermissionDeniedError("Blood did not complete the browser request.")
        self._affinity_cache.record(
            origin,
            "/",
            tier="tier01",
            reason=_normalize_escalation_reason(raw_reason),
        )
        self._tier01_hits += 1
        self._last_route_by_job[job.job_id] = "tier01"
        engine_tier = str(getattr(result, "engine_tier", "") or "blood_tier0")
        merged_headers["x-cul-engine-tier"] = engine_tier
        shard_id = getattr(result, "shard_id", None) or job.job_id
        outcome = TabFetchOutcome(
            target_id=f"blood-{shard_id}",
            http_status=http_status,
            title=str(getattr(result, "title", "") or ""),
            body=body_text,
            headers=merged_headers,
        )
        return _emit_route_outcome(outcome)

    async def reconnect(self) -> None:
        if self._tier2_backend is not None:
            await self._tier2_backend.reconnect()

    async def close_swarm_tab(self, target_id: str) -> None:
        if str(target_id).startswith("blood-"):
            return
        if self._tier2_backend is not None:
            await self._tier2_backend.close_swarm_tab(target_id)

    def close(self) -> None:
        for obj in (self._tier2_backend, self._tier01_adapter):
            if obj is None:
                continue
            close_fn = getattr(obj, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception as exc:
                    logger.debug("TieredBrowserFarmBackend.close ignoring error: %s", exc)

    async def aclose(self) -> None:
        for obj in (self._tier2_backend, self._tier01_adapter):
            if obj is None:
                continue
            aclose_fn = getattr(obj, "aclose", None)
            if callable(aclose_fn):
                try:
                    await aclose_fn()
                except Exception as exc:
                    logger.debug("TieredBrowserFarmBackend.aclose ignoring error: %s", exc)
                continue
            close_fn = getattr(obj, "close", None)
            if callable(close_fn):
                try:
                    res = close_fn()
                    if asyncio.iscoroutine(res):
                        await res
                except Exception as exc:
                    logger.debug("TieredBrowserFarmBackend.aclose close() ignoring error: %s", exc)


class HyperParallelBrowserFarmV2:
    """Hyper-parallel 32+ tab concurrent research & E2E executor."""

    def __init__(
        self,
        backend: BrowserFarmBackend,
        *,
        governor: DynamicFarmGovernor | None = None,
        supervisor: CDPReconnectSupervisor | None = None,
        handoff_state: TabHandoffState | None = None,
        max_429_retries_per_job: int = 5,
        excerpt_chars: int = 512,
    ) -> None:
        self.backend = backend
        self.governor = governor if governor is not None else DynamicFarmGovernor()
        self.supervisor = supervisor if supervisor is not None else CDPReconnectSupervisor()
        self.handoff_state = handoff_state if handoff_state is not None else TabHandoffState()
        self.max_429_retries_per_job = max(0, int(max_429_retries_per_job))
        self.excerpt_chars = max(64, int(excerpt_chars))

    async def run_batch(self, jobs: Sequence[TabJob]) -> BrowserFarmRunReport:
        """Execute all *jobs* concurrently under dynamic RAM/CPU/429 backpressure."""
        run_id = f"farm-v2-{uuid.uuid4().hex[:12]}"
        started_mono = time.monotonic()

        active_count = 0
        peak_concurrency = 0
        slot_cond = asyncio.Condition()
        results: list[TabExecutionResult | None] = [None] * len(jobs)

        async def _acquire_global_slot() -> None:
            nonlocal active_count, peak_concurrency
            async with slot_cond:
                while True:
                    admissible, _ = self.governor.compute_admissible_concurrency()
                    if active_count < admissible:
                        active_count += 1
                        if active_count > peak_concurrency:
                            peak_concurrency = active_count
                        return
                    try:
                        await asyncio.wait_for(slot_cond.wait(), timeout=0.05)
                    except asyncio.TimeoutError:
                        continue

        async def _release_global_slot() -> None:
            nonlocal active_count
            async with slot_cond:
                active_count = max(0, active_count - 1)
                slot_cond.notify_all()

        async def _run_one(idx: int, job: TabJob) -> None:
            job_start = time.monotonic()
            origin = _origin_of(job.url)
            tab_id = f"tab-{job.job_id}"

            # 1. Pre-flight TierPolicy check (fail-closed Tier-B isolation).
            decision = self.handoff_state.evaluate_job(
                job.action,
                job.url,
                context=job.context,
            )
            if not decision.allowed or decision.requires_human_handoff:
                event = self.handoff_state.pause_tab(
                    tab_id=tab_id,
                    job_id=job.job_id,
                    url=job.url,
                    reason=decision.reason,
                    rule_id=decision.rule_id,
                    handoff_hint=decision.handoff_hint
                    or "Complete Tier-B confirmation in the visible tab.",
                )
                results[idx] = TabExecutionResult(
                    job_id=job.job_id,
                    url=job.url,
                    status=TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF,
                    latency_ms=(time.monotonic() - job_start) * 1000.0,
                    handoff_event=event,
                    target_id=tab_id,
                )
                return

            await _acquire_global_slot()
            reconnects = 0
            backoffs_429 = 0
            target_id: str | None = None
            try:
                for retry_429 in range(self.max_429_retries_per_job + 1):
                    await self.governor.acquire_origin_slot(origin)
                    try:
                        outcome, step_reconnects = await self.supervisor.execute_with_recovery(
                            self.backend,
                            job,
                        )
                        reconnects += step_reconnects
                        target_id = outcome.target_id
                    finally:
                        await self.governor.release_origin_slot(origin)

                    if outcome.http_status == 429:
                        backoffs_429 += 1
                        retry_after = outcome.headers.get("retry-after")
                        await self.governor.record_429(
                            origin,
                            retry_after=retry_after,
                            current_in_flight=active_count,
                        )
                        if retry_429 < self.max_429_retries_per_job:
                            continue
                        results[idx] = TabExecutionResult(
                            job_id=job.job_id,
                            url=job.url,
                            status=TAB_STATUS_FAILED,
                            http_status=429,
                            latency_ms=(time.monotonic() - job_start) * 1000.0,
                            reconnect_count=reconnects,
                            backoff_429_count=backoffs_429,
                            error="Exhausted HTTP 429 retries",
                            target_id=target_id,
                        )
                        return

                    # Detect post-navigation CAPTCHA / MFA / login walls.
                    challenge = self.handoff_state.detect_challenge_in_response(
                        url=job.url,
                        http_status=outcome.http_status,
                        body=outcome.body,
                        headers=outcome.headers,
                    )
                    if challenge is not None:
                        reason, rule_id = challenge
                        event = self.handoff_state.pause_tab(
                            tab_id=target_id or tab_id,
                            job_id=job.job_id,
                            url=job.url,
                            reason=reason,
                            rule_id=rule_id,
                        )
                        results[idx] = TabExecutionResult(
                            job_id=job.job_id,
                            url=job.url,
                            status=TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF,
                            http_status=outcome.http_status,
                            title=outcome.title,
                            latency_ms=(time.monotonic() - job_start) * 1000.0,
                            reconnect_count=reconnects,
                            backoff_429_count=backoffs_429,
                            handoff_event=event,
                            target_id=target_id,
                        )
                        return

                    await self.governor.record_success(origin)
                    excerpt = fence_untrusted_web_content(
                        outcome.body[: self.excerpt_chars],
                        source_url=job.url,
                    )
                    results[idx] = TabExecutionResult(
                        job_id=job.job_id,
                        url=job.url,
                        status=TAB_STATUS_COMPLETED,
                        http_status=outcome.http_status,
                        title=outcome.title,
                        content_excerpt=excerpt,
                        latency_ms=(time.monotonic() - job_start) * 1000.0,
                        reconnect_count=reconnects,
                        backoff_429_count=backoffs_429,
                        target_id=target_id,
                    )
                    return
            except Exception as exc:
                results[idx] = TabExecutionResult(
                    job_id=job.job_id,
                    url=job.url,
                    status=TAB_STATUS_FAILED,
                    latency_ms=(time.monotonic() - job_start) * 1000.0,
                    reconnect_count=reconnects,
                    backoff_429_count=backoffs_429,
                    error=f"{type(exc).__name__}: {exc}",
                    target_id=target_id,
                )
            finally:
                if target_id is not None:
                    try:
                        await self.supervisor.safe_close_swarm_tab(self.backend, target_id)
                    except Exception as close_exc:
                        logger.debug("Ignoring close error for %s: %s", target_id, close_exc)
                await _release_global_slot()

        await asyncio.gather(*(_run_one(i, job) for i, job in enumerate(jobs)))

        final_results = [r for r in results if r is not None]
        completed_count = sum(1 for r in final_results if r.status == TAB_STATUS_COMPLETED)
        paused_count = sum(
            1 for r in final_results if r.status == TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF
        )
        failed_count = sum(1 for r in final_results if r.status == TAB_STATUS_FAILED)
        elapsed_ms = (time.monotonic() - started_mono) * 1000.0

        _emit_cul_decision_effect(
            action="run_batch",
            consumer_id="cul.browser_farm_v2.run_report_consumer",
            activation_mechanism="fractalpus/cul/browser_farm_v2.py:HyperParallelBrowserFarmV2.run_batch",
            before=f"pending:{len(jobs)}",
            after=f"completed:{completed_count},paused:{paused_count},failed:{failed_count}",
            receipt_id=run_id,
            effective=bool(completed_count > 0 or paused_count > 0),
            crashed=False,
        )

        return BrowserFarmRunReport(
            run_id=run_id,
            total_jobs=len(jobs),
            completed_count=completed_count,
            paused_handoff_count=paused_count,
            failed_count=failed_count,
            peak_concurrency=peak_concurrency,
            total_reconnects=self.supervisor.total_reconnects,
            total_429_backoffs=self.governor.total_429_backoffs,
            min_free_ram_gb_observed=self.governor.min_free_ram_gb_observed,
            admissible_concurrency_samples=self.governor.admissible_samples,
            elapsed_ms=elapsed_ms,
            results=final_results,
            handoff_events=self.handoff_state.list_events(),
        )
