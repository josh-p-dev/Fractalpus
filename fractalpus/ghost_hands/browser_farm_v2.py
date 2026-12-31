"""Hyper-parallel real Chrome/Edge 32+ tab research & E2E farm (v2).

Composes ``real_browser_bridge``, ``cdp_channel``, ``browser_executor``,
``pool_scheduler.probe_live_host_headroom``, and ``tier_policy`` to execute
unbounded concurrent browser jobs governed by live host RAM/CPU headroom and
per-origin HTTP 429 / ``Retry-After`` AIMD backpressure.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

from fractalpus.ghost_hands.browser_executor import (
    _CHALLENGE_BODY_MARKERS,
    TAB_STATUS_COMPLETED,
    TAB_STATUS_FAILED,
    TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF,
    TAB_STATUS_RUNNING,
    TIER01_PER_TAB_RAM_MB,
    TIER2_PER_TAB_RAM_MB,
    LoopbackHttpTransport,
    detect_immutable_wall,
    extract_title_and_text,
)
from fractalpus.ghost_hands.browser_executor import (
    TAB_STATUS_PENDING as TAB_STATUS_PENDING,
)
from fractalpus.ghost_hands.browser_executor import (
    is_kill_switch_engaged as _be_is_kill_switch_engaged,
)
from fractalpus.ghost_hands.browser_executor import (
    is_reconnectable_error as _be_is_reconnectable_error,
)
from fractalpus.ghost_hands.browser_executor import (
    parse_retry_after as _be_parse_retry_after,
)
from fractalpus.ghost_hands.errors import (
    BridgeError,
    KillSwitchError,
    PermissionDeniedError,
    TerminalUIError,
)
from fractalpus.ghost_hands.pool_scheduler import probe_live_host_headroom
from fractalpus.ghost_hands.real_browser_bridge import (
    DEFAULT_SWARM_TAB_GROUP_COLOR,
    DEFAULT_SWARM_TAB_GROUP_NAME,
    DiscoveredCDPEndpoint,
    SwarmTabHandle,
    UserBrowserSession,
    acquire_real_browser,
)
from fractalpus.ghost_hands.tier_policy import (
    AuthCredentialRejectedError,
    PolicyDecision,
    TierPolicy,
    fence_untrusted_web_content,
    validate_headless_browse_url,
    validate_unauthenticated_headers,
)

logger = logging.getLogger(__name__)

try:
    from fractalpus.ghost_hands.blood_browser_installer import (
        BloodBrowserConfig,
        load_blood_browser_config,
    )
except ImportError:
    BloodBrowserConfig = None  # type: ignore[assignment,misc]
    load_blood_browser_config = None  # type: ignore[assignment]

try:
    from fractalpus.ghost_hands.blood_browser_adapter import (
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


def _emit_ghost_hands_decision_effect(**kwargs: Any) -> dict[str, Any] | None:
    from fractalpus.ghost_hands.browser_executor import emit_ghost_hands_decision_effect

    crashed = kwargs.pop("crashed", False)
    kwargs.pop("provenance", None)
    return emit_ghost_hands_decision_effect("fractalpus.ghost_hands.browser_farm_v2", crash_count=1 if crashed else 0, **kwargs)


def _origin_of(url: str) -> str:
    parsed = urlparse((url or "").strip())
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    return (url or "unknown").strip().lower() or "unknown"


def _normalize_headers(raw_headers: Any) -> dict[str, str]:
    if not isinstance(raw_headers, Mapping):
        return {}
    return {str(k).lower(): str(v) for k, v in raw_headers.items()}


def _positive_int(val: Any) -> int | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and int(val) > 0:
        return int(val)
    return None


def parse_retry_after(value: str | float | None, *, now: float | None = None) -> float | None:
    """Parse an HTTP ``Retry-After`` header (delta-seconds or HTTP-date)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    raw = str(value).strip()
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ref = time.time() if now is None else float(now)
        return max(0.0, dt.timestamp() - ref)
    except (TypeError, ValueError, OverflowError):
        return _be_parse_retry_after(raw, default_seconds=0.0, max_seconds=1e9) or None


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
        return asdict(self)


class DynamicFarmGovernor:
    """Dynamic RAM / CPU / HTTP-429 backpressure governor with zero static caps."""

    def __init__(
        self, *, min_free_ram_gb: float = 10.0, per_tab_ram_mb: float = TIER2_PER_TAB_RAM_MB,
        cpu_pressure_threshold: float = 0.85, aimd_additive_step: float = 1.0,
        aimd_multiplicative_decrease: float = 0.5, default_429_base_backoff_s: float = 0.25,
        headroom_probe: Callable[[], Mapping[str, Any]] = probe_live_host_headroom,
        cpu_load_probe: Callable[[], float] | None = None,
        clock: Callable[[], float] = time.monotonic, wall_clock: Callable[[], float] = time.time,
    ) -> None:
        if min_free_ram_gb < 0 or per_tab_ram_mb <= 0 or not (0.0 < aimd_multiplicative_decrease < 1.0):
            raise ValueError("Invalid DynamicFarmGovernor parameters")
        self.min_free_ram_gb, self.per_tab_ram_mb = float(min_free_ram_gb), float(per_tab_ram_mb)
        self.cpu_pressure_threshold, self.aimd_additive_step = float(cpu_pressure_threshold), float(aimd_additive_step)
        self.aimd_multiplicative_decrease = float(aimd_multiplicative_decrease)
        self.default_429_base_backoff_s = float(default_429_base_backoff_s)
        self._headroom_probe, self._cpu_load_probe = headroom_probe, cpu_load_probe
        self._clock, self._wall_clock = clock, wall_clock
        self._origins: dict[str, OriginRateState] = {}
        self._min_free_ram_gb_observed: float | None = None
        self._admissible_samples: list[int] = []
        self._total_429_backoffs = 0
        self._lock = asyncio.Lock()

    @classmethod
    def for_tier(cls, engine_tier: str, **kwargs: Any) -> DynamicFarmGovernor:
        """Create a governor parameterized for Tier-0/1 (32 MB/tab) or Tier-2 (180 MB/tab)."""
        tier_norm = (engine_tier or "").strip().lower()
        per_tab = TIER01_PER_TAB_RAM_MB if tier_norm in {"tier0", "tier1", "tier01", "blood", "blood_tier0", "blood_tier1"} else TIER2_PER_TAB_RAM_MB
        kwargs.setdefault("per_tab_ram_mb", per_tab)
        return cls(**kwargs)

    def _origin_state(self, origin: str) -> OriginRateState:
        key = origin.lower().strip() or "unknown"
        if key not in self._origins:
            self._origins[key] = OriginRateState(origin=key)
        return self._origins[key]

    def compute_admissible_concurrency(self) -> tuple[int, dict[str, Any]]:
        """Compute admissible concurrent tabs from live host RAM and CPU."""
        headroom = dict(self._headroom_probe() or {})
        ram_avail_bytes = headroom.get("ram_available_bytes")
        cpu_count = headroom.get("cpu_count") or os.cpu_count() or 4

        free_ram_gb: float | None = None
        if isinstance(ram_avail_bytes, (int, float)) and ram_avail_bytes >= 0:
            free_ram_gb = float(ram_avail_bytes) / (1024.0**3)
            if self._min_free_ram_gb_observed is None or free_ram_gb < self._min_free_ram_gb_observed:
                self._min_free_ram_gb_observed = free_ram_gb
            usable_bytes = max(0.0, float(ram_avail_bytes) - int(self.min_free_ram_gb * (1024.0**3)))
            admissible = max(1, int(usable_bytes // (self.per_tab_ram_mb * (1024.0**2))))
        else:
            admissible = max(1, int(cpu_count) * 4)

        cpu_load: float | None = None
        if self._cpu_load_probe is not None:
            try:
                cpu_load = max(0.0, min(1.0, float(self._cpu_load_probe())))
                if cpu_load > self.cpu_pressure_threshold:
                    excess = (cpu_load - self.cpu_pressure_threshold) / max(0.05, 1.0 - self.cpu_pressure_threshold)
                    admissible = max(1, int(admissible * max(0.25, 1.0 - 0.75 * excess)))
            except Exception as exc:
                logger.debug("CPU load probe failed: %s", exc)

        self._admissible_samples.append(admissible)
        return admissible, {"free_ram_gb": free_ram_gb, "cpu_load": cpu_load, "cpu_count": cpu_count, "admissible_concurrency": admissible}

    async def record_429(self, origin: str, *, retry_after: str | float | None = None, current_in_flight: int | None = None) -> float:
        """Record an HTTP 429 response, apply AIMD multiplicative decrease, and return delay."""
        async with self._lock:
            state = self._origin_state(origin)
            state.consecutive_429 += 1
            state.backoff_count += 1
            self._total_429_backoffs += 1
            base_window = state.aimd_window if state.aimd_window is not None else float(max(2, current_in_flight or state.in_flight or 2))
            state.aimd_window = max(1.0, base_window * self.aimd_multiplicative_decrease)
            parsed = parse_retry_after(retry_after, now=self._wall_clock())
            delay = parsed if parsed is not None else self.default_429_base_backoff_s * (2 ** min(state.consecutive_429 - 1, 6))
            state.last_retry_after_s = delay
            state.cooldown_until = max(state.cooldown_until, self._clock() + delay)
            new_window, backoff_count = state.aimd_window, state.backoff_count
        _emit_ghost_hands_decision_effect(
            action="record_429",
            consumer_id="ghost_hands.browser_farm_v2.backpressure_consumer",
            activation_mechanism="fractalpus/ghost_hands/browser_farm_v2.py:DynamicFarmGovernor.record_429",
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
    """Per-tab Tier-B human handoff isolation manager."""

    def __init__(self, *, policy: TierPolicy | None = None, on_handoff: Callable[[TabHandoffEvent], Any] | None = None) -> None:
        self._policy = policy if policy is not None else TierPolicy()
        self._on_handoff = on_handoff
        self._events: dict[str, TabHandoffEvent] = {}
        self._resume_signals: dict[str, asyncio.Event] = {}

    def evaluate_job(self, action: str, url: str, *, context: Mapping[str, Any] | None = None) -> PolicyDecision:
        return self._policy.evaluate(action, url, surface="browser", context=context or {})

    def detect_challenge_in_response(
        self,
        *,
        url: str,
        http_status: int,
        body: str,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[str, str] | None:
        """Detect CAPTCHA, MFA, or login gates in an HTTP/DOM response."""
        lower_headers = _normalize_headers(headers)
        if lower_headers.get("x-tier-b-gate"):
            return f"Server signaled Tier-B gate: {lower_headers['x-tier-b-gate']}", "SERVER_TIER_B_GATE"
        lower_body = (body or "").lower()
        for marker, rule_id in _CHALLENGE_BODY_MARKERS:
            if marker in lower_body:
                if http_status in (401, 403):
                    return f"Challenge/auth wall detected in HTTP {http_status} response ({marker}).", rule_id
                return f"Challenge/auth wall detected on {url} ({marker}); human handoff required.", rule_id
        wall = detect_immutable_wall(text=body, url=url, status_code=http_status)
        if wall is not None:
            return f"Immutable hard wall detected on {url} ({wall}); human handoff required.", wall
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
        event = TabHandoffEvent(
            tab_id=tab_id, job_id=job_id, url=url, reason=reason, rule_id=rule_id,
            handoff_hint=handoff_hint, paused_at=time.time(), status=TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF,
        )
        self._events[job_id] = event
        self._resume_signals[job_id] = asyncio.Event()
        if self._on_handoff is not None:
            try:
                self._on_handoff(event)
            except Exception as exc:
                logger.warning("on_handoff callback raised for job %s: %s", job_id, exc)
        _emit_ghost_hands_decision_effect(
            action="pause_tab",
            consumer_id="ghost_hands.browser_farm_v2.handoff_consumer",
            activation_mechanism="fractalpus/ghost_hands/browser_farm_v2.py:TabHandoffState.pause_tab",
            before="running",
            after=f"paused:{rule_id}",
            receipt_id=f"handoff:{job_id}",
            effective=True,
        )
        return event

    def resume_tab(self, job_id: str, *, operator_note: str = "") -> TabHandoffEvent | None:
        event = self._events.get(job_id)
        if event is None:
            return None
        event.resumed_at, event.operator_note, event.status = time.time(), operator_note, TAB_STATUS_RUNNING
        if (signal := self._resume_signals.get(job_id)) is not None:
            signal.set()
        return event

    async def wait_for_resume(self, job_id: str, *, timeout: float | None = None) -> bool:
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
            **asdict(self),
            "results": [r.to_dict() for r in self.results],
            "handoff_events": [e.to_dict() for e in self.handoff_events],
        }


class BrowserFarmBackend(Protocol):
    """Pluggable CDP / loopback transport backend for ``HyperParallelBrowserFarmV2``."""

    @property
    def protected_user_target_ids(self) -> frozenset[str]: ...
    async def execute_tab(self, job: TabJob) -> TabFetchOutcome: ...
    async def reconnect(self) -> None: ...
    async def close_swarm_tab(self, target_id: str) -> None: ...


class CDPReconnectSupervisor:
    """Automatic CDP crash-reconnect and swarm-only tab recovery supervisor."""

    def __init__(
        self, *, max_reconnect_attempts: int = 3, base_backoff_s: float = 0.05,
        backoff_ceiling_s: float = 2.0, jitter_ratio: float = 0.25, rng: random.Random | None = None,
    ) -> None:
        self.max_reconnect_attempts = max(0, int(max_reconnect_attempts))
        self.base_backoff_s = max(0.001, float(base_backoff_s))
        self.backoff_ceiling_s = max(self.base_backoff_s, float(backoff_ceiling_s))
        self.jitter_ratio = max(0.0, float(jitter_ratio))
        self._rng = rng if rng is not None else random.Random()
        self._swarm_owned_targets: set[str] = set()
        self._reconnect_lock = asyncio.Lock()
        self.total_reconnects = 0

    @staticmethod
    def is_reconnectable_error(exc: BaseException) -> bool:
        if isinstance(exc, (TerminalUIError, PermissionError)):
            return False
        return isinstance(exc, (BridgeError, ConnectionError, OSError)) or _be_is_reconnectable_error(exc)

    def register_swarm_target(self, target_id: str, *, protected_user_targets: frozenset[str]) -> None:
        if target_id in protected_user_targets:
            raise BridgeError(f"Refusing to claim protected user-owned target {target_id!r} as swarm-owned")
        self._swarm_owned_targets.add(target_id)

    async def safe_close_swarm_tab(self, backend: BrowserFarmBackend, target_id: str) -> None:
        """Close *target_id* ONLY if it is swarm-owned and not a protected user tab."""
        if target_id in backend.protected_user_target_ids:
            logger.warning("Skipping close on protected user tab %s", target_id)
            return
        if target_id in self._swarm_owned_targets:
            await backend.close_swarm_tab(target_id)
            self._swarm_owned_targets.discard(target_id)

    def _compute_backoff(self, attempt: int) -> float:
        raw = min(self.backoff_ceiling_s, self.base_backoff_s * (2**attempt))
        return raw + raw * self.jitter_ratio * self._rng.random()

    async def execute_with_recovery(self, backend: BrowserFarmBackend, job: TabJob) -> tuple[TabFetchOutcome, int]:
        """Execute *job* with automatic CDP crash-reconnect for idempotent jobs."""
        reconnects = 0
        for attempt in range(self.max_reconnect_attempts + 1):
            try:
                outcome = await backend.execute_tab(job)
                self.register_swarm_target(outcome.target_id, protected_user_targets=backend.protected_user_target_ids)
                return outcome, reconnects
            except Exception as exc:
                if not job.idempotent or not self.is_reconnectable_error(exc) or attempt >= self.max_reconnect_attempts:
                    raise
                await asyncio.sleep(self._compute_backoff(attempt))
                async with self._reconnect_lock:
                    await backend.reconnect()
                    self.total_reconnects += 1
                reconnects += 1
        raise BridgeError(f"Exhausted reconnect attempts for job {job.job_id}")


class LoopbackHTTPFarmBackend:
    """Deterministic real-network loopback HTTP backend for E2E farm tests and CLI smoke."""

    def __init__(self, *, timeout_s: float = 10.0, protected_user_target_ids: frozenset[str] = frozenset(), fault_injector: Callable[[TabJob, int], BaseException | None] | None = None) -> None:
        self._timeout_s = float(timeout_s)
        self._transport = LoopbackHttpTransport()
        self._protected_user_target_ids = frozenset(protected_user_target_ids)
        self._fault_injector = fault_injector
        self._attempts: dict[str, int] = {}
        self.reconnect_calls = 0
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
        parsed = urlparse((url or "").strip())
        if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            from fractalpus.ghost_hands.real_browser_bridge import CanonLawViolationError

            raise CanonLawViolationError(
                f"LoopbackHTTPFarmBackend only permits loopback hosts, got {parsed.hostname!r}"
            )
        res = self._transport._sync_fetch(
            url, headers={"User-Agent": "Fractalpus-BrowserFarmV2/1.0"},
            timeout_seconds=self._timeout_s, validate=False,
        )
        return int(res["status_code"]), str(res["body"]), dict(res["headers"])

    async def execute_tab(self, job: TabJob) -> TabFetchOutcome:
        attempt = self._attempts.get(job.job_id, 0)
        self._attempts[job.job_id] = attempt + 1
        if self._fault_injector is not None and (injected := self._fault_injector(job, attempt)) is not None:
            raise injected
        status, body, headers = await asyncio.to_thread(self._sync_fetch, job.url)
        title, _ = extract_title_and_text(body)
        return TabFetchOutcome(target_id=f"swarm-tab-{job.job_id}-{attempt}", http_status=status, title=title, body=body, headers=headers)


class RealBrowserBridgeBackend:
    """Real Chrome/Edge CDP backend composing ``acquire_real_browser``."""

    def __init__(
        self, *, mode: str = "attach_user", allow_live_browser_attach: bool = False,
        cdp_url: str | None = None, profile_dir: str | None = None,
        tab_group_name: str = DEFAULT_SWARM_TAB_GROUP_NAME, tab_group_color: str = DEFAULT_SWARM_TAB_GROUP_COLOR,
        tab_group_id: str | None = None, focus_theft_guard: bool = True,
        allowed_origins: Sequence[str] = (), allow_public_https: bool = True, timeout_s: float = 15.0,
    ) -> None:
        self._mode, self._allow_live_browser_attach = mode, bool(allow_live_browser_attach)
        self._cdp_url, self._profile_dir = cdp_url, profile_dir
        self._tab_group_name, self._tab_group_color = tab_group_name, tab_group_color
        self._tab_group_id, self._focus_theft_guard = tab_group_id, bool(focus_theft_guard)
        self._allowed_origins, self._allow_public_https = tuple(allowed_origins), bool(allow_public_https)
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
            mode=self._mode, allow_live_browser_attach=self._allow_live_browser_attach,
            cdp_url=self._cdp_url, profile_dir=self._profile_dir,
            allowed_origins=self._allowed_origins, allow_public_https=self._allow_public_https,
            timeout=self._timeout_s,
        )
        if hasattr(acquired, "open_swarm_tab"):
            for attr, val in (("tab_group_name", self._tab_group_name), ("tab_group_color", self._tab_group_color)):
                if hasattr(acquired, attr):
                    setattr(acquired, attr, val)
            self._session = acquired
            return self._session

        self._browser = acquired
        http_url = str(getattr(acquired, "http_url", "") or getattr(acquired, "debug_url", "") or "")
        port = _positive_int(getattr(acquired, "port", None)) or int(urlparse(http_url).port or 0)
        endpoint = DiscoveredCDPEndpoint(
            browser_name=str(getattr(acquired, "browser_name", "chromium") or "chromium"),
            port=port,
            http_url=http_url,
            browser_ws_url=str(getattr(acquired, "browser_ws_url", "") or ""),
            user_data_dir=str(getattr(acquired, "profile_dir", "") or self._profile_dir or ""),
            source="persistent_profile",
        )
        self._session = UserBrowserSession(
            endpoint=endpoint, initial_user_target_ids=(),
            tab_group_name=self._tab_group_name, tab_group_color=self._tab_group_color,
            allowed_origins=self._allowed_origins, allow_public_https=self._allow_public_https,
            timeout=self._timeout_s,
        )
        return self._session

    def _detach_resources(self) -> tuple[Any, Any]:
        session, browser = self._session, self._browser
        self._session = self._browser = None
        self._handles.clear()
        return session, browser

    async def aclose(self) -> None:
        session, browser = self._detach_resources()
        try:
            if session is not None and callable(close_fn := getattr(session, "close", None)):
                res = close_fn()
                if asyncio.iscoroutine(res):
                    await res
        except Exception as exc:
            logger.debug("Best-effort session aclose failed: %s", exc)
        finally:
            if browser is not None and callable(bc := getattr(browser, "close", None)):
                bc()

    def close(self) -> None:
        session, browser = self._detach_resources()
        try:
            if session is not None and callable(close_fn := getattr(session, "close", None)):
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
            if browser is not None and callable(bc := getattr(browser, "close", None)):
                bc()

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
        if self._session is None:
            return
        if hasattr(self._session, "close_swarm_tab"):
            await self._session.close_swarm_tab(target_id)
        elif getattr(self._session, "channel", None) is not None and handle is not None:
            await self._session.channel.close_tab(handle.session_id, timeout=min(self._timeout_s, 5.0))
            if isinstance(swarm_ids := getattr(self._session, "swarm_target_ids", None), set):
                swarm_ids.discard(target_id)
            if isinstance(swarm_tabs := getattr(self._session, "swarm_tabs", None), dict):
                swarm_tabs.pop(target_id, None)

    async def execute_tab(self, job: TabJob) -> TabFetchOutcome:
        session = self._ensure_session()
        if getattr(session, "channel", None) is None or not getattr(session, "swarm_tabs", None):
            async with self._get_bootstrap_lock():
                handle = await session.open_swarm_tab(url=job.url, background=bool(self._focus_theft_guard), timeout=self._timeout_s)
        else:
            handle = await session.open_swarm_tab(url=job.url, background=bool(self._focus_theft_guard), timeout=self._timeout_s)
        self._handles[handle.target_id] = handle
        channel = getattr(session, "channel", None)
        title = body = ""
        http_status: int | None = None
        response_headers: dict[str, str] = {}

        def _consume(event: Any) -> None:
            nonlocal http_status
            if not isinstance(event, Mapping) or event.get("method") != "Network.responseReceived":
                return
            if (ev_sid := event.get("sessionId")) and str(ev_sid) != str(handle.session_id):
                return
            params = event.get("params") or {}
            resp = params.get("response") if isinstance(params, Mapping) and params.get("type") in (None, "Document") else None
            if isinstance(resp, Mapping):
                if (st := _positive_int(resp.get("status"))) is not None:
                    http_status = st
                response_headers.update(_normalize_headers(resp.get("headers")))

        def _drain_seq(evs: Any) -> None:
            if isinstance(evs, Sequence) and not isinstance(evs, (str, bytes)):
                for ev in evs:
                    _consume(ev)

        def _drain(ch: Any) -> None:
            for attr in ("poll_events", "drain_events"):
                if callable(fn := getattr(ch, attr, None)):
                    try:
                        _drain_seq(fn(handle.session_id))
                    except TypeError:
                        try:
                            _drain_seq(fn())
                        except Exception:
                            pass
                    except Exception:
                        pass
            _drain_seq(list(q) if isinstance(q := getattr(ch, "events", None), Sequence) and not isinstance(q, (str, bytes)) else ())

        if channel is not None:
            cleanup: Callable[[], Any] | None = None
            for reg_attr, rem_attr in (
                ("on_event", "off_event"), ("add_event_listener", "remove_event_listener"),
                ("add_event_callback", "remove_event_callback"), ("subscribe", "unsubscribe"),
            ):
                if callable(reg_fn := getattr(channel, reg_attr, None)):
                    try:
                        ret = reg_fn(_consume)
                        cleanup = ret if callable(ret) else (lambda _rem=getattr(channel, rem_attr, None): _rem(_consume) if callable(_rem) else None)
                    except Exception as exc:
                        logger.debug("CDP event listener registration failed: %s", exc)
                    break

            try:
                try:
                    await channel.send_command(handle.session_id, "Network.enable", {}, timeout=min(self._timeout_s, 5.0))
                except Exception as exc:
                    logger.debug("Best-effort Network.enable failed: %s", exc)
                _drain(channel)

                eval_expr = (
                    "(() => {const nav = (typeof performance !== 'undefined' && performance.getEntriesByType) "
                    "? (performance.getEntriesByType('navigation')[0] || {}) : {};"
                    "return JSON.stringify({ready: document.readyState || '', title: document.title || '', "
                    "text: (document.body && document.body.innerText) ? document.body.innerText.slice(0, 4000) : '', "
                    "responseStatus: typeof nav.responseStatus === 'number' ? nav.responseStatus : null});})()"
                )
                for forbidden in (".click(", ".value=", "dispatchEvent(", "submit("):
                    if forbidden in eval_expr:
                        raise BridgeError(f"Non-read-only Runtime.evaluate expression rejected: contains {forbidden!r}")
                deadline, perf_status = time.monotonic() + min(self._timeout_s, 5.0), None
                while True:
                    eval_resp = await channel.send_command(
                        handle.session_id, "Runtime.evaluate",
                        {"expression": eval_expr, "returnByValue": True}, timeout=self._timeout_s,
                    )
                    _drain(channel)
                    if isinstance(eval_resp, Mapping):
                        _drain_seq(eval_resp.get("events"))
                        response_headers.update(_normalize_headers(eval_resp.get("headers")))
                        if http_status is None:
                            http_status = _positive_int(eval_resp.get("http_status")) or _positive_int(eval_resp.get("status"))
                    raw_val = (eval_resp or {}).get("result", {}).get("result", {}).get("value", "") or (
                        (eval_resp.get("result") or {}).get("value", "") if isinstance(eval_resp, dict) else ""
                    )
                    ready_state = ""
                    if isinstance(raw_val, str) and raw_val:
                        try:
                            parsed = json.loads(raw_val)
                            ready_state = str(parsed.get("ready", ""))
                            title, body = str(parsed.get("title", "")), str(parsed.get("text", ""))
                            perf_status = _positive_int(parsed.get("responseStatus")) or perf_status
                            response_headers.update(_normalize_headers(parsed.get("headers")))
                        except Exception:
                            body = raw_val
                            break
                    if ready_state == "complete" or title or body or time.monotonic() >= deadline:
                        break
                    await asyncio.sleep(0.05)
                if http_status is None and perf_status is not None:
                    http_status = perf_status
            finally:
                if cleanup is not None:
                    try:
                        cleanup()
                    except Exception:
                        pass

        return TabFetchOutcome(
            target_id=handle.target_id, http_status=int(http_status) if http_status is not None else 200,
            title=title, body=body, headers=response_headers,
        )


def _normalize_escalation_reason(reason: Any) -> Any:
    """Normalize reason values for ``TierAffinityCache.record()``."""
    if EscalationReason is None:
        if reason is None:
            return "NONE"
        val = getattr(reason, "value", None)
        s = val if isinstance(val, str) else str(reason).strip()
        return "NONE" if s.strip().upper() in {"", "NONE"} else s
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
        return _origin_of(origin), norm_route if norm_route.startswith("/") else "/" + norm_route

    def lookup(self, origin: str, route_pattern: str = "/", *, now: float | None = None) -> tuple[str, Any] | None:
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

    def record(self, origin: str, route_pattern: str = "/", *, tier: str, reason: Any = None, ttl_sec: float | None = None, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        ttl = self._default_ttl_sec if ttl_sec is None else max(0.0, float(ttl_sec))
        self._entries[self._key(origin, route_pattern)] = (str(tier), _normalize_escalation_reason(reason), ts + ttl)

    def should_route_tier2(self, origin: str, route_pattern: str = "/", *, now: float | None = None) -> tuple[bool, Any]:
        if (found := self.lookup(origin, route_pattern, now=now)) is None:
            return False, None
        tier, reason = found
        reason_norm = str(getattr(reason, "value", reason) or "").strip().upper()
        is_t2 = str(tier).strip().lower() in {"tier2", "tier_2", "chromium_tier2", "chrome_tier2"} or reason_norm not in {"", "NONE"}
        return is_t2, reason

    def clear(self) -> None:
        self._entries.clear()


class TieredBrowserFarmBackend:
    """Default-ON 2-tier composite ``BrowserFarmBackend`` (Tier-0/1 Blood -> Tier-2 Chrome/Edge)."""

    def __init__(
        self, *, tier01_adapter: Any | None = None, tier2_backend: BrowserFarmBackend | None = None,
        affinity_cache: Any | None = None, config: Any | None = None, repo_root: str | Path | None = None,
    ) -> None:
        self._repo_root = Path(repo_root) if repo_root is not None else None
        self._config = config if config is not None else (load_blood_browser_config(repo_root=self._repo_root) if callable(load_blood_browser_config) else None)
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
        if self._tier01_adapter is None and not self._is_blood_browser_disabled() and BloodBrowserSwarmAdapter is not None:
            self._tier01_adapter = BloodBrowserSwarmAdapter(config=self._config)
        self._tier2_backend: BrowserFarmBackend | None = tier2_backend
        self._policy = TierPolicy()
        self._handoff_detector = TabHandoffState(policy=self._policy)
        self._tier01_hits = self._tier2_preflight_routes = self._tier2_escalations = self._tier_b_escalations = self._affinity_hits = 0
        self._last_route_by_job: dict[str, str] = {}

    @property
    def stats(self) -> dict[str, Any]:
        return {
            "tier01_hits": self._tier01_hits, "tier2_preflight_routes": self._tier2_preflight_routes,
            "tier2_escalations": self._tier2_escalations, "tier_b_escalations": self._tier_b_escalations,
            "affinity_hits": self._affinity_hits, "last_route_by_job": dict(self._last_route_by_job),
        }

    @property
    def protected_user_target_ids(self) -> frozenset[str]:
        return self._tier2_backend.protected_user_target_ids if self._tier2_backend is not None else frozenset()

    def _is_blood_browser_disabled(self) -> bool:
        return (
            os.environ.get("FRACTALPUS_BLOOD_BROWSER_DISABLED", "").strip().lower() in {"1", "true", "yes", "on"}
            or (self._config is not None and getattr(self._config, "enabled", True) is False)
        )

    def _get_tier2_backend(self) -> BrowserFarmBackend:
        if self._tier2_backend is None:
            self._tier2_backend = RealBrowserBridgeBackend(mode="persistent_profile", allow_public_https=True)
        return self._tier2_backend

    def _validate_destination(self, job: TabJob) -> None:
        if self._policy.is_kill_switch_engaged() or _be_is_kill_switch_engaged():
            raise KillSwitchError("Ghost Hands kill switch is engaged; halting browser farm.")
        headers = (job.context or {}).get("headers")
        if headers is not None and not isinstance(headers, Mapping):
            raise AuthCredentialRejectedError("Expected a mapping of browser request headers.")
        validate_unauthenticated_headers(headers, url=job.url)
        validate = getattr(self._tier01_adapter, "validate_destination", None)
        validate(job.url) if callable(validate) else validate_headless_browse_url(job.url)

    def _preflight_tier2_reason(self, job: TabJob) -> str | None:
        if self._is_blood_browser_disabled():
            return "blood_browser_disabled"
        if self._tier01_adapter is None:
            return "tier01_adapter_unavailable"
        if callable(is_avail := getattr(self._tier01_adapter, "is_available", None)) and not is_avail():
            return "tier01_adapter_not_available"
        ctx = job.context or {}
        if bool(ctx.get("force_tier2")) or str(ctx.get("pixel_parity", "")).strip().lower() == "chromium_blink":
            return "explicit_tier2_or_pixel_parity"
        for key, label in (("requires_auth", "auth_required"), ("cookies", "cookies_present"), ("profile_dir", "profile_dir_present")):
            if ctx.get(key):
                return label
        should_t2, reason = self._affinity_cache.should_route_tier2(_origin_of(job.url))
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
        for attr in ("value", "name"):
            val = getattr(reason, attr, None)
            if isinstance(val, str) and val:
                return val
        return str(reason)

    @staticmethod
    def _extract_fenced_text(result: Any) -> str:
        fc = getattr(result, "fenced_content", None)
        if fc is not None:
            if isinstance(ft := getattr(fc, "fenced_text", None), str):
                return ft
            if isinstance(fc, str):
                return fc
        return body if isinstance(body := getattr(result, "body", None), str) else ""

    async def execute_tab(self, job: TabJob) -> TabFetchOutcome:
        def _emit(outcome: TabFetchOutcome) -> TabFetchOutcome:
            _emit_ghost_hands_decision_effect(
                action="execute_tab",
                consumer_id="ghost_hands.browser_farm_v2.tiered_router_consumer",
                activation_mechanism="fractalpus/ghost_hands/browser_farm_v2.py:TieredBrowserFarmBackend.execute_tab",
                before=f"job:{job.job_id}",
                after=self._last_route_by_job[job.job_id],
                receipt_id=f"route:{job.job_id}:{outcome.http_status}",
                effective=bool(outcome.http_status and 100 <= outcome.http_status <= 599),
            )
            return outcome

        await asyncio.to_thread(self._validate_destination, job)
        if (preflight := self._preflight_tier2_reason(job)) is not None:
            self._tier2_preflight_routes += 1
            self._last_route_by_job[job.job_id] = f"tier2_preflight:{preflight}"
            return _emit(await self._get_tier2_backend().execute_tab(job))

        origin = _origin_of(job.url)
        afetch_fn = getattr(self._tier01_adapter, "afetch", None)
        result = await afetch_fn(job.url) if callable(afetch_fn) else await asyncio.to_thread(self._tier01_adapter.fetch, job.url)
        raw_reason = getattr(result, "escalation_reason", None)
        norm_reason = _normalize_escalation_reason(raw_reason)
        reason_str = self._reason_to_str(raw_reason)
        raw_status = getattr(result, "status_code", getattr(result, "http_status", None))
        http_status = raw_status if isinstance(raw_status, int) and 100 <= raw_status <= 599 else 0
        body_text = self._extract_fenced_text(result)
        merged_headers = _normalize_headers(getattr(result, "headers", None))

        challenge = self._handoff_detector.detect_challenge_in_response(url=job.url, http_status=http_status, body=body_text, headers=merged_headers)
        if bool(getattr(result, "requires_tier_b_pause", False)) or getattr(norm_reason, "requires_human", False) or challenge is not None:
            self._tier_b_escalations += 1
            self._last_route_by_job[job.job_id] = "tier_b_human_handoff"
            merged_headers["x-tier-b-gate"] = challenge[1] if challenge else reason_str or "TIER_B_HUMAN_HANDOFF"
            return _emit(TabFetchOutcome(target_id=f"blood-{job.job_id}", http_status=http_status, title=str(getattr(result, "title", "") or ""), body=body_text, headers=merged_headers))

        if bool(getattr(result, "requires_tier2", False)) or (reason_str.strip().upper() not in {"", "NONE"}):
            if not getattr(norm_reason, "permits_tier2", False):
                raise PermissionDeniedError("Blood escalation lacks a permitted capability reason.")
            self._affinity_cache.record(origin, "/", tier="tier2", reason=_normalize_escalation_reason(raw_reason or reason_str))
            self._tier2_escalations += 1
            self._last_route_by_job[job.job_id] = f"tier2_escalation:{reason_str or 'requires_tier2'}"
            return _emit(await self._get_tier2_backend().execute_tab(job))

        if not http_status or getattr(result, "ok", True) is not True:
            raise PermissionDeniedError("Blood did not complete the browser request.")
        self._affinity_cache.record(origin, "/", tier="tier01", reason=norm_reason)
        self._tier01_hits += 1
        self._last_route_by_job[job.job_id] = "tier01"
        merged_headers["x-ghost_hands-engine-tier"] = str(getattr(result, "engine_tier", "") or "blood_tier0")
        return _emit(TabFetchOutcome(
            target_id=f"blood-{getattr(result, 'shard_id', None) or job.job_id}",
            http_status=http_status, title=str(getattr(result, "title", "") or ""), body=body_text, headers=merged_headers,
        ))

    async def reconnect(self) -> None:
        if self._tier2_backend is not None:
            await self._tier2_backend.reconnect()

    async def close_swarm_tab(self, target_id: str) -> None:
        if not str(target_id).startswith("blood-") and self._tier2_backend is not None:
            await self._tier2_backend.close_swarm_tab(target_id)

    def _close_obj(self, obj: Any) -> Any:
        if obj is not None and callable(fn := getattr(obj, "close", None)):
            try:
                return fn()
            except Exception as exc:
                logger.debug("TieredBrowserFarmBackend close ignoring error: %s", exc)
        return None

    def close(self) -> None:
        for obj in (self._tier2_backend, self._tier01_adapter):
            self._close_obj(obj)

    async def aclose(self) -> None:
        for obj in (self._tier2_backend, self._tier01_adapter):
            if obj is not None and callable(afn := getattr(obj, "aclose", None)):
                try:
                    await afn()
                except Exception as exc:
                    logger.debug("TieredBrowserFarmBackend.aclose ignoring error: %s", exc)
            elif asyncio.iscoroutine(res := self._close_obj(obj)):
                try:
                    await res
                except Exception as exc:
                    logger.debug("TieredBrowserFarmBackend.aclose close() ignoring error: %s", exc)


@dataclass(frozen=True)
class SeatProfilePartition:
    """Isolated Chromium profile partition allocated for a single seat."""

    seat_id: str
    sanitized_seat_id: str
    partition_hash: str
    session_partition_id: str
    root_dir: Path
    user_data_dir: Path
    download_dir: Path
    cookie_jar_path: Path
    cache_dir: Path
    lease_id: str = ""
    tab_group_id: str = ""
    tab_group_name: str = DEFAULT_SWARM_TAB_GROUP_NAME
    focus_theft_guard: bool = True

    def build_chrome_launch_args(
        self,
        *,
        extra_args: Sequence[str] = (),
        headless: bool = False,
        remote_debugging_port: int | None = None,
    ) -> list[str]:
        """Build Chromium CLI launch args enforcing strict per-seat isolation."""
        args = [
            f"--user-data-dir={self.user_data_dir}",
            f"--disk-cache-dir={self.cache_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-default-apps",
            "--disable-sync",
            "--disable-notifications",
        ]
        if self.focus_theft_guard:
            args.extend(["--silent-launch", "--disable-infobars"])
        if headless:
            args.append("--headless=new")
        if remote_debugging_port is not None:
            args.append(f"--remote-debugging-port={int(remote_debugging_port)}")
        args.extend(str(a) for a in extra_args)
        return args

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "sanitized_seat_id": self.sanitized_seat_id,
            "partition_hash": self.partition_hash,
            "session_partition_id": self.session_partition_id,
            "root_dir": str(self.root_dir),
            "user_data_dir": str(self.user_data_dir),
            "download_dir": str(self.download_dir),
            "cookie_jar_path": str(self.cookie_jar_path),
            "cache_dir": str(self.cache_dir),
            "lease_id": self.lease_id,
            "tab_group_id": self.tab_group_id,
            "tab_group_name": self.tab_group_name,
            "focus_theft_guard": self.focus_theft_guard,
        }


_SEAT_ID_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_-]+")


class PrivateProfilePartitionManager:
    """Thread-safe manager for deterministic per-seat Chromium profile partitions."""

    def __init__(
        self,
        base_root: str | Path | None = None,
        *,
        governor: DynamicFarmGovernor | None = None,
    ) -> None:
        self._lock = threading.RLock()
        if base_root is None:
            self.base_root = Path(tempfile.mkdtemp(prefix="fractalpus_chrome_seats_"))
            self._owns_base_root = True
        else:
            self.base_root = Path(base_root)
            self._owns_base_root = False
        self.governor = governor if governor is not None else DynamicFarmGovernor()
        self._active_partitions: dict[str, SeatProfilePartition] = {}
        self._active_tab_group_leases: dict[str, str] = {}

    def allocate_seat(
        self,
        seat_id: str,
        *,
        tab_group_id: str | None = None,
        tab_group_name: str | None = None,
        focus_theft_guard: bool = True,
    ) -> SeatProfilePartition:
        """Deterministically allocate an isolated Chromium partition for *seat_id*."""
        raw_id = str(seat_id)
        sanitized = _SEAT_ID_SANITIZE_RE.sub("-", raw_id).strip("-_")[:32] or "seat"
        partition_hash = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:16]
        session_partition_id = f"seat-{sanitized}-{partition_hash}"
        lease_id = f"gh-lease-{uuid.uuid4().hex[:12]}"
        resolved_tab_group_id = tab_group_id or f"gh-tab-{sanitized}-{partition_hash[:8]}"
        resolved_tab_group_name = tab_group_name or DEFAULT_SWARM_TAB_GROUP_NAME

        with self._lock:
            existing_seat = self._active_tab_group_leases.get(resolved_tab_group_id)
            if existing_seat is not None and existing_seat != raw_id:
                raise BridgeError(
                    f"Disjoint tab_group_id collision: {resolved_tab_group_id!r} is already leased by seat {existing_seat!r}"
                )
            root_dir = self.base_root / session_partition_id
            user_data_dir = root_dir / "user_data"
            download_dir = root_dir / "downloads"
            cookie_jar_path = root_dir / "cookies" / "Cookies.sqlite"
            cache_dir = root_dir / "cache"
            default_profile_dir = user_data_dir / "Default"

            for directory in (root_dir, user_data_dir, download_dir, cookie_jar_path.parent, cache_dir, default_profile_dir):
                directory.mkdir(parents=True, exist_ok=True)

            prefs = {
                "download": {
                    "default_directory": str(download_dir),
                    "prompt_for_download": False,
                    "directory_upgrade": True,
                },
                "savefile": {
                    "default_directory": str(download_dir),
                },
                "profile": {
                    "name": session_partition_id,
                },
                "fractalpus": {
                    "lease_id": lease_id,
                    "tab_group_id": resolved_tab_group_id,
                    "focus_theft_guard": bool(focus_theft_guard),
                },
            }
            prefs_path = default_profile_dir / "Preferences"
            tmp_path = default_profile_dir / "Preferences.tmp"
            tmp_path.write_text(json.dumps(prefs, indent=2), encoding="utf-8")
            tmp_path.replace(prefs_path)

            partition = SeatProfilePartition(
                seat_id=raw_id,
                sanitized_seat_id=sanitized,
                partition_hash=partition_hash,
                session_partition_id=session_partition_id,
                root_dir=root_dir,
                user_data_dir=user_data_dir,
                download_dir=download_dir,
                cookie_jar_path=cookie_jar_path,
                cache_dir=cache_dir,
                lease_id=lease_id,
                tab_group_id=resolved_tab_group_id,
                tab_group_name=resolved_tab_group_name,
                focus_theft_guard=bool(focus_theft_guard),
            )
            self._active_partitions[raw_id] = partition
            self._active_tab_group_leases[resolved_tab_group_id] = raw_id
            return partition

    def get_seat(self, seat_id: str) -> SeatProfilePartition | None:
        with self._lock:
            return self._active_partitions.get(str(seat_id))

    def active_seats(self) -> dict[str, SeatProfilePartition]:
        with self._lock:
            return dict(self._active_partitions)

    def compute_admissible_seats(self) -> tuple[int, dict[str, Any]]:
        """Delegate seat concurrency admission to live host RAM/CPU governor."""
        return self.governor.compute_admissible_concurrency()

    def release_seat(self, seat_id: str) -> bool:
        """Atomically remove only *seat_id*'s partition directory. Idempotent."""
        with self._lock:
            partition = self._active_partitions.pop(str(seat_id), None)
            if partition is None:
                return False
            if partition.tab_group_id and self._active_tab_group_leases.get(partition.tab_group_id) == str(seat_id):
                self._active_tab_group_leases.pop(partition.tab_group_id, None)
            shutil.rmtree(partition.root_dir, ignore_errors=True)
            return True

    def cleanup_all(self) -> int:
        """Release all active seat partitions and remove owned base root. Idempotent."""
        with self._lock:
            seat_ids = list(self._active_partitions.keys())
            removed = 0
            for sid in seat_ids:
                if self.release_seat(sid):
                    removed += 1
            if self._owns_base_root and self.base_root.exists():
                shutil.rmtree(self.base_root, ignore_errors=True)
            return removed

    def __enter__(self) -> PrivateProfilePartitionManager:  # noqa: PYI034
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object,
    ) -> None:
        self.cleanup_all()


class HyperParallelBrowserFarmV2:
    """Hyper-parallel 32+ tab concurrent research & E2E executor."""

    def __init__(
        self, backend: BrowserFarmBackend, *, governor: DynamicFarmGovernor | None = None,
        supervisor: CDPReconnectSupervisor | None = None, handoff_state: TabHandoffState | None = None,
        profile_manager: PrivateProfilePartitionManager | None = None,
        max_429_retries_per_job: int = 5, excerpt_chars: int = 512,
    ) -> None:
        self.backend = backend
        self.governor = governor if governor is not None else DynamicFarmGovernor()
        self.supervisor = supervisor if supervisor is not None else CDPReconnectSupervisor()
        self.handoff_state = handoff_state if handoff_state is not None else TabHandoffState()
        if profile_manager is not None:
            self.profile_manager = profile_manager
            self._owns_profile_manager = False
        else:
            self.profile_manager = PrivateProfilePartitionManager(governor=self.governor)
            self._owns_profile_manager = True
        self.max_429_retries_per_job = max(0, int(max_429_retries_per_job))
        self.excerpt_chars = max(64, int(excerpt_chars))

    async def run_batch(self, jobs: Sequence[TabJob]) -> BrowserFarmRunReport:
        """Execute all *jobs* concurrently under dynamic RAM/CPU/429 backpressure."""
        run_id = f"farm-v2-{uuid.uuid4().hex[:12]}"
        started_mono = time.monotonic()
        active_count = peak_concurrency = 0
        slot_cond = asyncio.Condition()
        results: list[TabExecutionResult | None] = [None] * len(jobs)

        async def _acquire_global_slot() -> None:
            nonlocal active_count, peak_concurrency
            async with slot_cond:
                while True:
                    admissible, _ = self.governor.compute_admissible_concurrency()
                    if active_count < admissible:
                        active_count += 1
                        peak_concurrency = max(peak_concurrency, active_count)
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
            origin, tab_id = _origin_of(job.url), f"tab-{job.job_id}"
            decision = self.handoff_state.evaluate_job(job.action, job.url, context=job.context)
            if not decision.allowed or decision.requires_human_handoff:
                event = self.handoff_state.pause_tab(
                    tab_id=tab_id, job_id=job.job_id, url=job.url, reason=decision.reason, rule_id=decision.rule_id,
                    handoff_hint=decision.handoff_hint or "Complete Tier-B confirmation in the visible tab.",
                )
                results[idx] = TabExecutionResult(
                    job_id=job.job_id, url=job.url, status=TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF,
                    latency_ms=(time.monotonic() - job_start) * 1000.0, handoff_event=event, target_id=tab_id,
                )
                return

            await _acquire_global_slot()
            seat_id = f"{run_id}:{job.job_id}"
            self.profile_manager.allocate_seat(seat_id)
            reconnects = backoffs_429 = 0
            target_id: str | None = None
            try:
                for retry_429 in range(self.max_429_retries_per_job + 1):
                    await self.governor.acquire_origin_slot(origin)
                    try:
                        outcome, step_reconnects = await self.supervisor.execute_with_recovery(self.backend, job)
                        reconnects += step_reconnects
                        target_id = outcome.target_id
                    finally:
                        await self.governor.release_origin_slot(origin)

                    if outcome.http_status == 429:
                        backoffs_429 += 1
                        await self.governor.record_429(origin, retry_after=outcome.headers.get("retry-after"), current_in_flight=active_count)
                        if retry_429 < self.max_429_retries_per_job:
                            continue
                        results[idx] = TabExecutionResult(
                            job_id=job.job_id, url=job.url, status=TAB_STATUS_FAILED, http_status=429,
                            latency_ms=(time.monotonic() - job_start) * 1000.0, reconnect_count=reconnects,
                            backoff_429_count=backoffs_429, error="Exhausted HTTP 429 retries", target_id=target_id,
                        )
                        return

                    challenge = self.handoff_state.detect_challenge_in_response(url=job.url, http_status=outcome.http_status, body=outcome.body, headers=outcome.headers)
                    if challenge is not None:
                        event = self.handoff_state.pause_tab(tab_id=target_id or tab_id, job_id=job.job_id, url=job.url, reason=challenge[0], rule_id=challenge[1])
                        results[idx] = TabExecutionResult(
                            job_id=job.job_id, url=job.url, status=TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF,
                            http_status=outcome.http_status, title=outcome.title, latency_ms=(time.monotonic() - job_start) * 1000.0,
                            reconnect_count=reconnects, backoff_429_count=backoffs_429, handoff_event=event, target_id=target_id,
                        )
                        return

                    await self.governor.record_success(origin)
                    results[idx] = TabExecutionResult(
                        job_id=job.job_id, url=job.url, status=TAB_STATUS_COMPLETED, http_status=outcome.http_status,
                        title=outcome.title, content_excerpt=fence_untrusted_web_content(outcome.body[: self.excerpt_chars], source_url=job.url),
                        latency_ms=(time.monotonic() - job_start) * 1000.0, reconnect_count=reconnects,
                        backoff_429_count=backoffs_429, target_id=target_id,
                    )
                    return
            except Exception as exc:
                results[idx] = TabExecutionResult(
                    job_id=job.job_id, url=job.url, status=TAB_STATUS_FAILED, latency_ms=(time.monotonic() - job_start) * 1000.0,
                    reconnect_count=reconnects, backoff_429_count=backoffs_429, error=f"{type(exc).__name__}: {exc}", target_id=target_id,
                )
            finally:
                if target_id is not None:
                    try:
                        await self.supervisor.safe_close_swarm_tab(self.backend, target_id)
                    except Exception as close_exc:
                        logger.debug("Ignoring close error for %s: %s", target_id, close_exc)
                self.profile_manager.release_seat(seat_id)
                await _release_global_slot()

        await asyncio.gather(*(_run_one(i, job) for i, job in enumerate(jobs)))
        final_results = [r for r in results if r is not None]
        completed_count = sum(1 for r in final_results if r.status == TAB_STATUS_COMPLETED)
        paused_count = sum(1 for r in final_results if r.status == TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF)
        failed_count = sum(1 for r in final_results if r.status == TAB_STATUS_FAILED)
        _emit_ghost_hands_decision_effect(
            action="run_batch",
            consumer_id="ghost_hands.browser_farm_v2.run_report_consumer",
            activation_mechanism="fractalpus/ghost_hands/browser_farm_v2.py:HyperParallelBrowserFarmV2.run_batch",
            before=f"pending:{len(jobs)}",
            after=f"completed:{completed_count},paused:{paused_count},failed:{failed_count}",
            receipt_id=run_id,
            effective=bool(completed_count > 0 or paused_count > 0),
            crashed=False,
        )
        return BrowserFarmRunReport(
            run_id=run_id, total_jobs=len(jobs), completed_count=completed_count,
            paused_handoff_count=paused_count, failed_count=failed_count, peak_concurrency=peak_concurrency,
            total_reconnects=self.supervisor.total_reconnects, total_429_backoffs=self.governor.total_429_backoffs,
            min_free_ram_gb_observed=self.governor.min_free_ram_gb_observed,
            admissible_concurrency_samples=self.governor.admissible_samples,
            elapsed_ms=(time.monotonic() - started_mono) * 1000.0,
            results=final_results, handoff_events=self.handoff_state.list_events(),
        )


BrowserFarmV2 = HyperParallelBrowserFarmV2


async def run_browser_farm_v2(
    jobs: Sequence[TabJob],
    *,
    backend: BrowserFarmBackend | None = None,
    governor: DynamicFarmGovernor | None = None,
    profile_manager: PrivateProfilePartitionManager | None = None,
    **kwargs: Any,
) -> BrowserFarmRunReport:
    """Convenience helper to execute *jobs* with ``HyperParallelBrowserFarmV2``."""
    resolved_backend = backend if backend is not None else LoopbackHTTPFarmBackend()
    farm = HyperParallelBrowserFarmV2(
        resolved_backend,
        governor=governor,
        profile_manager=profile_manager,
        **kwargs,
    )
    try:
        return await farm.run_batch(jobs)
    finally:
        if farm._owns_profile_manager:
            farm.profile_manager.cleanup_all()
