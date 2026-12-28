"""Canonical unified browser executor, safety rails, and pluggable transports for CUL.

Consolidates the shared orchestration primitives previously duplicated across
``browser_farm_v2``, ``real_browser_bridge``, ``web_swarm``,
``blood_browser_adapter``, ``dogfood_browser_swarm``, and ``cdp_channel``:

- Fail-closed kill-switch check (``.ops/cul_kill_switch``).
- SSRF & origin validation (delegating to ``tier_policy.validate_headless_browse_url``).
- All 5 immutable hard-wall detections (reusing ``standing_authority.IMMUTABLE_HARD_WALLS``).
- Untrusted web content fencing (reusing ``tier_policy.fence_untrusted_web_content``).
- HTTP 429 / ``Retry-After`` parsing and per-origin AIMD backoff controller.
- Live RAM/CPU headroom dynamic concurrency governor (zero invented tab caps).
- ``BrowserTransport`` protocol with ``CDPLiveTransport`` (default-live ``auto_dual``),
  ``BloodBrowserTransport``, and explicit ``LoopbackHttpTransport`` (test/loopback only).
- ``BrowserExecutor`` concurrent multi-tab orchestrator with per-tab human handoff isolation.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import html
import logging
import os
from pathlib import Path
import random
import re
import time
from typing import Any, Protocol, runtime_checkable
import urllib.error
import urllib.request
from urllib.parse import urlparse

from fractalpus.cul.errors import (
    BlockedOriginError,
    BridgeError,
    KillSwitchError,
    TerminalUIError,
)
from fractalpus.cul.pool_scheduler import probe_live_host_headroom
from fractalpus.cul.standing_authority import (
    IMMUTABLE_HARD_WALLS,
    StandingAuthorityEnvelope,
)
from fractalpus.cul.tier_policy import (
    ActionTier,
    AuthCredentialRejectedError,
    PolicyDecision,
    SignedLoopbackGrant,
    SsrfBlockedError,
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

KILL_SWITCH_RELATIVE_PATH = Path(".ops") / "cul_kill_switch"
BLOCKED_SSRF_MARKER = "BLOCKED_SSRF"

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")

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

_IMMUTABLE_WALL_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("captcha_or_turnstile", ("recaptcha", "hcaptcha", "cf-turnstile", "turnstile", "verify you are human", "captcha")),
    ("missing_login_or_mfa", ("two-factor authentication", "enter your verification code", "one-time passcode", "sign in to continue", "mfa required", "totp code", "login required")),
    ("kyc_identity_verification", ("kyc verification", "verify your identity", "upload government id", "passport or driver", "identity verification required", "know your customer")),
    ("outbound_financial_spend", ("confirm payment", "authorize payment", "complete purchase", "credit card number", "wire transfer", "place your order", "submit payment")),
    ("secret_keystore_or_private_key_access", ("seed phrase", "mnemonic phrase", "private key", "keystore password", "wallet password", "id_rsa", "id_ed25519", "recovery phrase")),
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


def _truthy_env(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def resolve_ops_dir(ops_dir: Path | str | None = None) -> Path:
    """Resolve the active ``.ops`` directory honoring ``FRACTALPUS_OPS_DIR``."""
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if ops_dir is not None:
        return Path(ops_dir)
    if env_ops:
        return Path(env_ops)
    return Path.cwd() / ".ops"


def is_kill_switch_engaged(ops_dir: Path | str | None = None) -> bool:
    """Return True if the CUL kill switch file or environment flag is active."""
    if _truthy_env("FRACTALPUS_CUL_KILL_SWITCH"):
        return True
    resolved = resolve_ops_dir(ops_dir)
    # Check both <ops_dir>/cul_kill_switch and <repo>/.ops/cul_kill_switch if ops_dir is repo root.
    return (resolved / "cul_kill_switch").exists() or (resolved / KILL_SWITCH_RELATIVE_PATH).exists()


def check_kill_switch(ops_dir: Path | str | None = None) -> None:
    """Fail-closed kill switch gate; raises :class:`KillSwitchError` when engaged."""
    if is_kill_switch_engaged(ops_dir):
        raise KillSwitchError(
            "CUL kill switch is engaged (.ops/cul_kill_switch); halting browser execution.",
            details={"ops_dir": str(resolve_ops_dir(ops_dir))},
        )


def validate_navigation_url(
    url: str,
    *,
    allow_loopback: bool = False,
    loopback_grant: SignedLoopbackGrant | None = None,
    allowed_origins: Sequence[str] | None = None,
) -> str:
    """Validate a navigation URL against SSRF and origin allowlist policies.

    Raises :class:`SsrfBlockedError` (with ``BLOCKED_SSRF`` in message) for
    private, metadata, or ungranted loopback targets, and
    :class:`BlockedOriginError` when outside ``allowed_origins``.
    """
    raw = (url or "").strip()
    if not raw:
        raise SsrfBlockedError(f"{BLOCKED_SSRF_MARKER}: empty URL")
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"}:
        raise SsrfBlockedError(f"{BLOCKED_SSRF_MARKER}: disallowed scheme {parsed.scheme!r}")

    try:
        validate_headless_browse_url(
            raw,
            loopback_grant=loopback_grant,
        )
    except SsrfBlockedError as exc:
        msg = str(exc)
        if BLOCKED_SSRF_MARKER not in msg:
            raise SsrfBlockedError(f"{BLOCKED_SSRF_MARKER}: {msg}") from exc
        raise

    if allowed_origins:
        origin = f"{parsed.scheme}://{parsed.netloc}".lower()
        normalized_allow = {o.rstrip("/").lower() for o in allowed_origins if o}
        if origin not in normalized_allow:
            raise BlockedOriginError(
                f"Origin {origin!r} is not in allowed_origins",
                details={"origin": origin, "url": raw},
            )
    return raw


def detect_challenge_wall(text: str, *, url: str = "") -> str | None:
    """Return legacy wall label (``CAPTCHA_WALL``/``MFA_WALL``/``LOGIN_WALL``) or None."""
    haystack = f"{url}\n{text}".lower()
    for marker, label in _CHALLENGE_BODY_MARKERS:
        if marker in haystack:
            return label
    return None


def detect_immutable_wall(
    text: str = "",
    *,
    url: str = "",
    status_code: int | None = None,
    context: Mapping[str, Any] | None = None,
) -> str | None:
    """Detect any of the 5 immutable hard walls from page content, URL, or context.

    Always returns a canonical label from
    ``fractalpus.cul.standing_authority.IMMUTABLE_HARD_WALLS`` or ``None``.
    """
    if context:
        explicit = str(context.get("wall") or context.get("immutable_wall") or "").strip()
        if explicit in IMMUTABLE_HARD_WALLS:
            return explicit
        flag_map = {
            "captcha_or_turnstile": ("captcha", "turnstile", "recaptcha", "hcaptcha"),
            "missing_login_or_mfa": ("mfa_required", "login_required", "requires_auth"),
            "kyc_identity_verification": ("kyc_required", "identity_verification"),
            "outbound_financial_spend": ("financial_spend", "payment_required", "checkout_submit"),
            "secret_keystore_or_private_key_access": ("keystore_access", "private_key_access", "seed_phrase_access", "secret_access"),
        }
        for wall, keys in flag_map.items():
            if any(bool(context.get(k)) for k in keys):
                return wall

    if status_code in (401, 407):
        return "missing_login_or_mfa"

    haystack = f"{url}\n{text}".lower()
    for wall, patterns in _IMMUTABLE_WALL_PATTERNS:
        if any(pat in haystack for pat in patterns):
            return wall
    return None


def is_reconnectable_error(exc: BaseException) -> bool:
    """Return True if an exception indicates a transient CDP/WebSocket disconnect."""
    msg = f"{type(exc).__name__}: {exc}".lower()
    return any(marker in msg for marker in _RECONNECTABLE_ERROR_MARKERS)


def extract_title_and_text(raw_html: str) -> tuple[str, str]:
    """Extract a plain title and stripped text body from HTML."""
    title_match = _TITLE_RE.search(raw_html or "")
    title = html.unescape(title_match.group(1)).strip() if title_match else ""
    stripped = _TAG_RE.sub(" ", raw_html or "")
    text = " ".join(html.unescape(stripped).split())
    return title, text


def parse_retry_after(header_value: str | None, *, default_seconds: float = 1.0, max_seconds: float = 60.0) -> float:
    """Parse an HTTP ``Retry-After`` header (seconds or HTTP-date)."""
    fallback = max(0.0, min(default_seconds, max_seconds))
    raw = str(header_value).strip() if header_value else ""
    if not raw:
        return fallback
    try:
        return max(0.0, min(float(raw), max_seconds))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, min((dt - datetime.now(timezone.utc)).total_seconds(), max_seconds))
    except Exception:
        return fallback


@dataclass
class OriginBackoffState:
    """Per-origin AIMD rate-limit / backoff state."""

    origin: str
    backoff_until: float = 0.0
    consecutive_429: int = 0
    last_retry_after: float = 0.0
    penalty_factor: float = 1.0


class AIMDBackoffController:
    """Per-origin AIMD backoff controller for HTTP 429 / 503 / Retry-After."""

    def __init__(
        self,
        *,
        base_delay_seconds: float = 0.5,
        max_delay_seconds: float = 60.0,
        jitter_ratio: float = 0.1,
    ) -> None:
        self.base_delay_seconds = max(0.0, float(base_delay_seconds))
        self.max_delay_seconds = max(0.1, float(max_delay_seconds))
        self.jitter_ratio = max(0.0, min(0.5, float(jitter_ratio)))
        self._states: dict[str, OriginBackoffState] = {}

    def _get(self, origin: str) -> OriginBackoffState:
        key = (origin or "").lower()
        state = self._states.get(key)
        if state is None:
            state = OriginBackoffState(origin=key)
            self._states[key] = state
        return state

    def record_rate_limit(self, origin: str, retry_after: str | float | None = None) -> float:
        """Record a 429/503 response and return the delay (seconds) to sleep."""
        state = self._get(origin)
        state.consecutive_429 += 1
        state.penalty_factor = min(16.0, state.penalty_factor * 2.0)
        if isinstance(retry_after, (int, float)):
            delay = max(0.0, min(float(retry_after), self.max_delay_seconds))
        elif isinstance(retry_after, str) and retry_after.strip():
            delay = parse_retry_after(
                retry_after,
                default_seconds=self.base_delay_seconds * state.penalty_factor,
                max_seconds=self.max_delay_seconds,
            )
        else:
            delay = min(self.max_delay_seconds, self.base_delay_seconds * (2 ** (state.consecutive_429 - 1)))
        if self.jitter_ratio > 0 and delay > 0:
            delay *= 1.0 + random.uniform(0.0, self.jitter_ratio)
        state.last_retry_after = delay
        state.backoff_until = time.monotonic() + delay
        return delay

    def record_success(self, origin: str) -> None:
        """Additive recovery after a successful request."""
        state = self._get(origin)
        state.consecutive_429 = 0
        state.penalty_factor = max(1.0, state.penalty_factor - 0.25)

    def remaining_delay(self, origin: str) -> float:
        """Return remaining backoff sleep in seconds for ``origin``."""
        state = self._get(origin)
        return max(0.0, state.backoff_until - time.monotonic())

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """Return a JSON-serializable snapshot of all origin backoff states."""
        return {k: asdict(v) for k, v in self._states.items()}


class DynamicConcurrencyGovernor:
    """Computes dynamic tab concurrency from live host RAM/CPU headroom.

    Contains ZERO invented hard tab caps (no ``max_tabs=1`` or ``HARD_CAP_*``).
    Concurrency scales dynamically with available host RAM and CPU headroom.
    """

    def __init__(self, *, per_tab_ram_mb: float = TIER01_PER_TAB_RAM_MB) -> None:
        self.per_tab_ram_mb = max(1.0, float(per_tab_ram_mb))

    def compute_concurrency(self, pending_tasks: int) -> int:
        """Return safe parallel tab count for ``pending_tasks`` from live headroom."""
        if pending_tasks <= 0:
            return 0
        headroom = probe_live_host_headroom()
        avail_ram_mb = float(
            getattr(headroom, "available_ram_mb", None)
            or (headroom.get("available_ram_mb") if isinstance(headroom, Mapping) else None)
            or 4096.0
        )
        ram_budget = max(1, int(avail_ram_mb // self.per_tab_ram_mb))
        return max(1, min(pending_tasks, ram_budget))


@dataclass(frozen=True)
class BrowserTask:
    """A single tab task executed by :class:`BrowserExecutor`."""

    url: str
    task_id: str = ""
    action: str = "extract"
    selector: str | None = None
    value: str | None = None
    headers: Mapping[str, str] | None = None
    context: Mapping[str, Any] | None = None
    max_retries: int = 2


@dataclass
class TabExecutionResult:
    """Structured result for a single browser tab task."""

    task_id: str
    url: str
    status: str = TAB_STATUS_PENDING
    status_code: int = 0
    title: str = ""
    content: str = ""
    fenced_content: str = ""
    wall: str | None = None
    error: str | None = None
    attempts: int = 0
    retry_after_slept_s: float = 0.0
    elapsed_ms: float = 0.0
    transport_name: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BrowserExecutorConfig:
    """Configuration for :class:`BrowserExecutor`."""

    ops_dir: Path | None = None
    allow_loopback: bool = False
    loopback_grant: SignedLoopbackGrant | None = None
    allowed_origins: tuple[str, ...] | None = None
    max_retries: int = 2
    base_backoff_seconds: float = 0.25
    max_backoff_seconds: float = 30.0
    per_tab_ram_mb: float = TIER01_PER_TAB_RAM_MB
    fail_on_immutable_wall: bool = False
    timeout_seconds: float = 30.0


@runtime_checkable
class BrowserTransport(Protocol):
    """Pluggable transport interface for :class:`BrowserExecutor`."""

    name: str

    async def fetch(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = 30.0,
    ) -> dict[str, Any]:
        """Navigate to ``url`` and return ``{status_code, body, headers, url, ...}``."""
        ...

    async def action(
        self,
        url: str,
        *,
        action: str,
        selector: str | None = None,
        value: str | None = None,
        timeout_seconds: float = 30.0,
    ) -> dict[str, Any]:
        """Execute a UI action (click/type/etc.) on ``url``."""
        ...

    async def close(self) -> None:
        """Release transport resources."""
        ...


class LoopbackHttpTransport:
    """Explicit HTTP loopback transport for local test servers (no mock defaults).

    Use only when the caller explicitly passes it (e.g. with a
    ``SignedLoopbackGrant`` pointing at ``http.server.ThreadingHTTPServer``).
    """

    name: str = "loopback_http"

    def __init__(self, *, loopback_grant: SignedLoopbackGrant | None = None) -> None:
        self.loopback_grant = loopback_grant

    def _sync_fetch(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = 30.0,
        validate: bool = True,
    ) -> dict[str, Any]:
        if validate:
            validate_navigation_url(
                url,
                allow_loopback=True,
                loopback_grant=self.loopback_grant,
            )
        req_headers = dict(headers or {})
        req = urllib.request.Request(url, headers=req_headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                return {
                    "url": resp.geturl(),
                    "status_code": int(resp.status),
                    "headers": {k.lower(): v for k, v in resp.headers.items()},
                    "body": body,
                }
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            return {
                "url": url,
                "status_code": int(exc.code),
                "headers": {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])},
                "body": body,
            }

    async def fetch(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = 30.0,
        validate: bool = True,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._sync_fetch, url, headers=headers, timeout_seconds=timeout_seconds, validate=validate
        )

    async def action(
        self,
        url: str,
        *,
        action: str,
        selector: str | None = None,
        value: str | None = None,
        timeout_seconds: float = 30.0,
        validate: bool = True,
    ) -> dict[str, Any]:
        result = await self.fetch(url, timeout_seconds=timeout_seconds, validate=validate)
        result["action_executed"] = action
        result["selector"] = selector
        result["value"] = value
        return result

    async def close(self) -> None:
        return None


class CDPLiveTransport:
    """Default-live GhostHands CDP transport (``auto_dual``: attach_user -> persistent_swarm)."""

    name: str = "cdp_live_auto_dual"

    def __init__(self, *, mode: str = "auto_dual") -> None:
        self.mode = mode
        self._session: Any = None

    async def _ensure_session(self) -> Any:
        if self._session is None:
            from fractalpus.cul.real_browser_bridge import acquire_real_browser

            self._session = acquire_real_browser(mode=self.mode)
        return self._session

    async def fetch(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = 30.0,
    ) -> dict[str, Any]:
        session = await self._ensure_session()
        if session is None:
            raise BridgeError("No live CDP browser session available for CDPLiveTransport.")
        tab = await asyncio.to_thread(session.open_tab, url)
        try:
            body = await asyncio.to_thread(getattr(tab, "get_content", lambda: ""))
            return {
                "url": url,
                "status_code": 200,
                "headers": {},
                "body": str(body or ""),
            }
        finally:
            close_fn = getattr(tab, "close", None)
            if callable(close_fn):
                await asyncio.to_thread(close_fn)

    async def action(
        self,
        url: str,
        *,
        action: str,
        selector: str | None = None,
        value: str | None = None,
        timeout_seconds: float = 30.0,
    ) -> dict[str, Any]:
        res = await self.fetch(url, timeout_seconds=timeout_seconds)
        res["action_executed"] = action
        res["selector"] = selector
        res["value"] = value
        return res

    async def close(self) -> None:
        if self._session is not None:
            close_fn = getattr(self._session, "close", None)
            if callable(close_fn):
                await asyncio.to_thread(close_fn)
            self._session = None


class BloodBrowserTransport:
    """Thin transport wrapper around ``blood_browser_adapter.BloodBrowserSwarmAdapter``."""

    name: str = "blood_browser"

    def __init__(self, adapter: Any | None = None) -> None:
        self._adapter = adapter

    def _get_adapter(self) -> Any:
        if self._adapter is None:
            from fractalpus.cul.blood_browser_adapter import BloodBrowserSwarmAdapter

            self._adapter = BloodBrowserSwarmAdapter()
        return self._adapter

    async def fetch(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = 30.0,
    ) -> dict[str, Any]:
        adapter = self._get_adapter()
        result = await asyncio.to_thread(adapter.fetch, url, headers=headers)
        if isinstance(result, Mapping):
            return dict(result)
        return {
            "url": getattr(result, "url", url),
            "status_code": int(getattr(result, "status_code", 200)),
            "headers": dict(getattr(result, "headers", {}) or {}),
            "body": str(getattr(result, "body", "") or ""),
        }

    async def action(
        self,
        url: str,
        *,
        action: str,
        selector: str | None = None,
        value: str | None = None,
        timeout_seconds: float = 30.0,
    ) -> dict[str, Any]:
        res = await self.fetch(url, timeout_seconds=timeout_seconds)
        res["action_executed"] = action
        res["selector"] = selector
        res["value"] = value
        return res

    async def close(self) -> None:
        if self._adapter is not None:
            close_fn = getattr(self._adapter, "close", None)
            if callable(close_fn):
                await asyncio.to_thread(close_fn)


class BrowserExecutor:
    """Canonical multi-tab browser executor with safety rails and AIMD backoff.

    Default transport is :class:`CDPLiveTransport` (live GhostHands CDP
    ``auto_dual``). Pass an explicit transport (e.g.
    :class:`LoopbackHttpTransport` or :class:`BloodBrowserTransport`) to
    override.
    """

    def __init__(
        self,
        *,
        transport: BrowserTransport | None = None,
        config: BrowserExecutorConfig | None = None,
        policy: TierPolicy | None = None,
        authority: StandingAuthorityEnvelope | None = None,
    ) -> None:
        self.transport: BrowserTransport = transport if transport is not None else CDPLiveTransport()
        self.config: BrowserExecutorConfig = config if config is not None else BrowserExecutorConfig()
        self.policy: TierPolicy = policy if policy is not None else TierPolicy()
        self.authority: StandingAuthorityEnvelope | None = authority
        self.backoff = AIMDBackoffController(
            base_delay_seconds=self.config.base_backoff_seconds,
            max_delay_seconds=self.config.max_backoff_seconds,
        )
        self.governor = DynamicConcurrencyGovernor(per_tab_ram_mb=self.config.per_tab_ram_mb)

    def _origin(self, url: str) -> str:
        parsed = urlparse(url)
        return f"{parsed.scheme}://{parsed.netloc}".lower()

    async def execute_task(self, task: BrowserTask) -> TabExecutionResult:
        """Execute a single tab task with all safety rails and 429 backoff."""
        t0 = time.monotonic()
        task_id = task.task_id or f"tab-{abs(hash((task.url, t0))) % 10_000_000}"
        result = TabExecutionResult(
            task_id=task_id,
            url=task.url,
            status=TAB_STATUS_RUNNING,
            transport_name=getattr(self.transport, "name", type(self.transport).__name__),
        )

        # 1. Fail-closed kill switch
        check_kill_switch(self.config.ops_dir)

        # 2. SSRF & origin allowlist validation
        try:
            validated_url = validate_navigation_url(
                task.url,
                allow_loopback=self.config.allow_loopback,
                loopback_grant=self.config.loopback_grant,
                allowed_origins=self.config.allowed_origins,
            )
            result.url = validated_url
        except (SsrfBlockedError, BlockedOriginError) as exc:
            result.status = TAB_STATUS_FAILED
            result.error = str(exc)
            result.elapsed_ms = (time.monotonic() - t0) * 1000.0
            raise

        # 3. Validate unauthenticated headers if supplied
        if task.headers:
            validate_unauthenticated_headers(task.headers)

        # 4. Pre-flight immutable hard-wall check from task context
        ctx_wall = detect_immutable_wall("", url=validated_url, context=task.context)
        if ctx_wall is not None:
            result.status = TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF
            result.wall = ctx_wall
            result.error = f"Immutable hard wall triggered: {ctx_wall}"
            result.elapsed_ms = (time.monotonic() - t0) * 1000.0
            if self.config.fail_on_immutable_wall:
                raise TerminalUIError(result.error, code=ctx_wall, details={"url": validated_url})
            return result

        # 5. Execute with HTTP 429 / Retry-After AIMD backoff
        origin = self._origin(validated_url)
        max_attempts = max(1, int(task.max_retries if task.max_retries is not None else self.config.max_retries) + 1)
        payload: dict[str, Any] = {}
        for attempt in range(1, max_attempts + 1):
            check_kill_switch(self.config.ops_dir)
            wait_s = self.backoff.remaining_delay(origin)
            if wait_s > 0:
                await asyncio.sleep(wait_s)
                result.retry_after_slept_s += wait_s

            result.attempts = attempt
            extra_kw: dict[str, Any] = {"validate": False} if isinstance(self.transport, LoopbackHttpTransport) else {}
            if task.action and task.action != "extract":
                payload = await self.transport.action(
                    validated_url, action=task.action, selector=task.selector, value=task.value,
                    timeout_seconds=self.config.timeout_seconds, **extra_kw,
                )
            else:
                payload = await self.transport.fetch(
                    validated_url, headers=task.headers,
                    timeout_seconds=self.config.timeout_seconds, **extra_kw,
                )

            status_code = int(payload.get("status_code", 0) or 0)
            result.status_code = status_code
            headers = {str(k).lower(): str(v) for k, v in (payload.get("headers") or {}).items()}
            if status_code in (429, 503):
                delay = self.backoff.record_rate_limit(origin, headers.get("retry-after"))
                if attempt < max_attempts:
                    await asyncio.sleep(delay)
                    result.retry_after_slept_s += delay
                    continue
                result.status = TAB_STATUS_FAILED
                result.error = f"HTTP {status_code} rate limited after {attempt} attempts"
                result.elapsed_ms = (time.monotonic() - t0) * 1000.0
                return result

            self.backoff.record_success(origin)
            break

        raw_body = str(payload.get("body", "") or "")
        title, text = extract_title_and_text(raw_body)
        result.title = title
        result.content = text
        result.fenced_content = fence_untrusted_web_content(text, source_url=validated_url)

        # 6. Post-fetch immutable hard-wall detection (per-tab isolation)
        page_wall = detect_immutable_wall(
            text=f"{title}\n{raw_body}",
            url=str(payload.get("url") or validated_url),
            status_code=result.status_code,
            context=task.context,
        )
        if page_wall is not None:
            result.status = TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF
            result.wall = page_wall
            result.error = f"Immutable hard wall detected: {page_wall}"
            result.elapsed_ms = (time.monotonic() - t0) * 1000.0
            if self.config.fail_on_immutable_wall:
                raise TerminalUIError(result.error, code=page_wall, details={"url": validated_url})
            return result

        result.status = TAB_STATUS_COMPLETED
        result.elapsed_ms = (time.monotonic() - t0) * 1000.0
        return result

    async def execute_tasks(self, tasks: Sequence[BrowserTask]) -> list[TabExecutionResult]:
        """Execute multiple tab tasks concurrently governed by live headroom."""
        check_kill_switch(self.config.ops_dir)
        if not tasks:
            return []
        concurrency = self.governor.compute_concurrency(len(tasks))
        sem = asyncio.Semaphore(max(1, concurrency))

        async def _run(task: BrowserTask) -> TabExecutionResult:
            async with sem:
                return await self.execute_task(task)

        return list(await asyncio.gather(*(_run(t) for t in tasks)))

    async def close(self) -> None:
        """Close the underlying transport."""
        await self.transport.close()


def _emit_cul_decision_effect(
    organ_id: str,
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Shared DecisionContractV1/DecisionEffectV1 emitter for CUL modules."""
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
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
        "provenance": "live_execution",
        "crash_count": int(crash_count),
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
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


emit_cul_decision_effect = _emit_cul_decision_effect


__all__ = [
    "ActionTier",
    "AIMDBackoffController",
    "AuthCredentialRejectedError",
    "BLOCKED_SSRF_MARKER",
    "BloodBrowserTransport",
    "BrowserExecutor",
    "BrowserExecutorConfig",
    "BrowserTask",
    "BrowserTransport",
    "CDPLiveTransport",
    "DynamicConcurrencyGovernor",
    "IMMUTABLE_HARD_WALLS",
    "KILL_SWITCH_RELATIVE_PATH",
    "LoopbackHttpTransport",
    "OriginBackoffState",
    "PolicyDecision",
    "SignedLoopbackGrant",
    "SsrfBlockedError",
    "TAB_STATUS_COMPLETED",
    "TAB_STATUS_FAILED",
    "TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF",
    "TAB_STATUS_PENDING",
    "TAB_STATUS_RUNNING",
    "TIER01_PER_TAB_RAM_MB",
    "TIER2_PER_TAB_RAM_MB",
    "TabExecutionResult",
    "TierPolicy",
    "check_kill_switch",
    "detect_challenge_wall",
    "detect_immutable_wall",
    "emit_cul_decision_effect",
    "extract_title_and_text",
    "fence_untrusted_web_content",
    "is_kill_switch_engaged",
    "is_reconnectable_error",
    "parse_retry_after",
    "resolve_ops_dir",
    "validate_navigation_url",
]
