"""Canonical unified browser executor, safety rails, and pluggable transports for Ghost Hands.

Consolidates the shared orchestration primitives previously duplicated across
``browser_farm_v2``, ``real_browser_bridge``, ``web_swarm``,
``blood_browser_adapter``, ``dogfood_browser_swarm``, and ``cdp_channel``:

- Fail-closed kill-switch check (``.ops/ghost_hands_kill_switch``).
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
import inspect
import json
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

from fractalpus.ghost_hands.errors import (
    BlockedOriginError,
    BridgeError,
    KillSwitchError,
    TerminalUIError,
)
from fractalpus.ghost_hands.pool_scheduler import probe_live_host_headroom
from fractalpus.ghost_hands.real_browser_bridge import CanonLawViolationError
from fractalpus.ghost_hands.standing_authority import (
    IMMUTABLE_HARD_WALLS,
    StandingAuthorityEnvelope,
)
from fractalpus.ghost_hands.tier_policy import (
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

KILL_SWITCH_RELATIVE_PATH = Path(".ops") / "ghost_hands_kill_switch"
_LEGACY_KILL_SWITCH_RELATIVE_PATH = Path(".ops") / "ghost_hands_kill_switch"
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
    ("missing_login_or_mfa", ("two-factor authentication", "enter your verification code", "one-time passcode", "sign in to continue", "mfa required", "totp code", "login required", "/mfa")),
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


_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

_CDP_DOM_MUTATION_PATTERNS: tuple[str, ...] = (
    ".click(",
    ".submit(",
    ".focus(",
    ".value =",
    ".value=",
    "dispatchEvent(",
    "innerHTML =",
    "innerHTML=",
    "outerHTML =",
    "outerHTML=",
    "setAttribute(",
    "removeAttribute(",
    "appendChild(",
    "removeChild(",
)

_BANNED_MUTATION_MECHANISMS: frozenset[str] = frozenset({
    "cdp_runtime_evaluate",
    "runtime_evaluate",
    "js_injection",
    "urllib_bypass",
    "curl_bypass",
    "api_download_bypass",
    "wm_settext",
    "osc_bypass",
})

_ALLOWED_HARDWARE_MECHANISMS: frozenset[str] = frozenset({
    "os_hardware_mouse",
    "os_hardware_keyboard",
    "hardware_click",
    "hardware_type",
    "hardware_scroll",
    "hardware_drag",
    "send_input",
    "cgevent",
    "xdotool",
    "ydotool",
    "ghost_hands_hardware",
})


def assert_read_only_cdp_expression(expression: str) -> None:
    """Assert that a CDP ``Runtime.evaluate`` JS expression performs no DOM mutation.

    Raises :class:`CanonLawViolationError` if any mutation pattern is found.
    Pure read-only perception expressions (e.g. ``document.title``,
    ``document.documentElement.outerHTML``, ``location.href``,
    ``getBoundingClientRect()``, ``performance.getEntriesByType(...)``) are allowed.
    """
    expr = expression or ""
    for pattern in _CDP_DOM_MUTATION_PATTERNS:
        if pattern in expr:
            raise CanonLawViolationError(
                f"Canon Law 1 violation: CDP Runtime.evaluate expression contains banned DOM mutation pattern {pattern!r}."
            )


def enforce_canon_law_1_browser_action(action: str, *, mechanism: str, url: str = "") -> None:
    """Enforce Canon Law 1 hardware-input browser action policy.

    Rejects banned mutation mechanisms with :class:`CanonLawViolationError` and
    permits OS hardware-level input mechanisms.
    """
    mech = (mechanism or "").strip().lower()
    if mech in _BANNED_MUTATION_MECHANISMS:
        target = f" on {url!r}" if url else ""
        raise CanonLawViolationError(
            f"Canon Law 1 violation: mechanism {mechanism!r} is banned for browser action {action!r}{target}."
        )
    if mech in _ALLOWED_HARDWARE_MECHANISMS:
        return
    if mech:
        target = f" on {url!r}" if url else ""
        raise CanonLawViolationError(
            f"Canon Law 1 violation: mechanism {mechanism!r} is not an approved OS hardware input mechanism for browser action {action!r}{target}."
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
    """Return True if the Ghost Hands kill switch file or environment flag is active."""
    if _truthy_env("FRACTALPUS_GHOST_HANDS_KILL_SWITCH") or _truthy_env("FRACTALPUS_GHOST_HANDS_KILL_SWITCH"):
        return True
    resolved = resolve_ops_dir(ops_dir)
    # Check both <ops_dir>/ghost_hands_kill_switch and <repo>/.ops/ghost_hands_kill_switch (plus legacy ghost_hands_kill_switch).
    return (
        (resolved / "ghost_hands_kill_switch").exists()
        or (resolved / KILL_SWITCH_RELATIVE_PATH).exists()
        or (resolved / "ghost_hands_kill_switch").exists()
        or (resolved / _LEGACY_KILL_SWITCH_RELATIVE_PATH).exists()
    )


def check_kill_switch(ops_dir: Path | str | None = None) -> None:
    """Fail-closed kill switch gate; raises :class:`KillSwitchError` when engaged."""
    if is_kill_switch_engaged(ops_dir):
        raise KillSwitchError(
            "Ghost Hands kill switch is engaged (.ops/ghost_hands_kill_switch); halting browser execution.",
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
    ``fractalpus.ghost_hands.standing_authority.IMMUTABLE_HARD_WALLS`` or ``None``.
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
        ram_available_bytes = (
            headroom.get("ram_available_bytes")
            if isinstance(headroom, Mapping)
            else getattr(headroom, "ram_available_bytes", None)
        )
        if ram_available_bytes is not None:
            avail_ram_mb = float(ram_available_bytes) / (1024.0 * 1024.0)
            budget = max(1, int(avail_ram_mb // self.per_tab_ram_mb))
        else:
            cpu_count = (
                headroom.get("cpu_count")
                if isinstance(headroom, Mapping)
                else getattr(headroom, "cpu_count", None)
            )
            budget = max(1, int(cpu_count or os.cpu_count() or 1))
        return max(1, min(pending_tasks, budget))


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
    max_retries: int | None = None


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


@dataclass(frozen=True)
class AssetAcquisitionTask:
    """A single parallel asset acquisition task executed via the tab-group broker."""

    url: str
    asset_id: str
    expected_sha256: str
    download_path: str | Path | None = None
    hardware_steps: tuple[Mapping[str, Any], ...] = ()
    profile_id: str | None = None
    tab_group_id: str | None = None
    capture_filename: str | None = None


@dataclass
class AssetAcquisitionResult:
    """Structured result for a single parallel asset acquisition task."""

    asset_id: str
    url: str
    ok: bool
    lease_id: str = ""
    profile_id: str = ""
    tab_group_id: str = ""
    capture_path: str = ""
    download_path: str = ""
    sha256_verified: bool = False
    actual_sha256: str = ""
    hardware_actions_executed: int = 0
    error: str | None = None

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
    profile_dir: Path | str | None = None
    tab_group_id: str | None = None
    focus_theft_guard: bool = True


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

    async def run_fleet_stress(
        self,
        tasks: Sequence[BrowserTask],
        *,
        os_platform: str | None = None,
        desktop_kind: str | None = None,
    ) -> Any:
        """Execute browser tasks through the multi-desktop AIMD swarm executor."""
        from fractalpus.ghost_hands.aimd_fleet_stress import FleetAimdController
        from fractalpus.ghost_hands.swarm_executor import SwarmExecutor

        controller = self.aimd_controller if self.aimd_controller is not None else FleetAimdController()
        self.aimd_controller = controller
        swarm = SwarmExecutor(browser_executor=self, aimd_controller=controller)
        return await swarm.execute_mixed_fleet(
            browser_tasks=tasks,
            os_platform=os_platform,
            desktop_kind=desktop_kind,
        )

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
        parsed = urlparse((url or "").strip())
        host = (parsed.hostname or "").lower()
        if host not in _LOOPBACK_HOSTS:
            raise CanonLawViolationError(
                "LoopbackHttpTransport is strictly scoped to loopback/test servers; "
                "use real browser hardware UI clicks for external URLs."
            )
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
        return {
            "url": url,
            "status_code": None,
            "headers": {},
            "body": "",
            "error": f"unsupported_action: {action!r} is not supported by {self.name}",
        }

    async def run_fleet_stress(
        self,
        tasks: Sequence[BrowserTask],
        *,
        os_platform: str | None = None,
        desktop_kind: str | None = None,
    ) -> Any:
        """Execute browser tasks through the multi-desktop AIMD swarm executor."""
        from fractalpus.ghost_hands.aimd_fleet_stress import FleetAimdController
        from fractalpus.ghost_hands.swarm_executor import SwarmExecutor

        controller = self.aimd_controller if self.aimd_controller is not None else FleetAimdController()
        self.aimd_controller = controller
        swarm = SwarmExecutor(browser_executor=self, aimd_controller=controller)
        return await swarm.execute_mixed_fleet(
            browser_tasks=tasks,
            os_platform=os_platform,
            desktop_kind=desktop_kind,
        )

    async def close(self) -> None:
        return None


class CDPLiveTransport:
    """Default-live GhostHands CDP transport (``auto``: attach_user -> persistent_profile)."""

    name: str = "cdp_live_auto"

    def __init__(
        self,
        *,
        mode: str = "auto",
        hardware_dispatcher: Any | None = None,
        enforce_hardware_input: bool = False,
    ) -> None:
        normalized = (mode or "auto").strip().lower()
        self.mode = "auto" if normalized == "auto_dual" else normalized
        self.hardware_dispatcher = hardware_dispatcher
        self.enforce_hardware_input = bool(enforce_hardware_input)
        self._session: Any = None
        self._transport: Any = None
        self._channel: Any = None

    async def _ensure_channel(self) -> Any:
        if self._channel is not None:
            return self._channel
        if self._session is None:
            from fractalpus.ghost_hands.real_browser_bridge import acquire_real_browser

            self._session = acquire_real_browser(mode=self.mode)
        if self._session is None:
            raise BridgeError("No live CDP browser session available for CDPLiveTransport.")
        ws_url = getattr(self._session, "browser_ws_url", None)
        if not ws_url:
            raise BridgeError("Live CDP browser session does not expose browser_ws_url.")
        from fractalpus.ghost_hands.cdp_channel import CDPChannelManager, WebSocketCDPTransport

        self._transport = WebSocketCDPTransport(ws_url)
        await self._transport.connect()
        self._channel = CDPChannelManager(self._transport)
        return self._channel

    async def _extract_page_snapshot(
        self, channel: Any, session_id: str, fallback_url: str, nav_resp: Any, timeout_seconds: float
    ) -> dict[str, Any]:
        error_text = None
        status_code: int | None = None
        if isinstance(nav_resp, Mapping):
            res = nav_resp.get("result") if isinstance(nav_resp.get("result"), Mapping) else nav_resp
            raw_err = res.get("errorText") if isinstance(res, Mapping) else None
            if raw_err:
                error_text = str(raw_err)
            raw_status = res.get("status") if isinstance(res, Mapping) else None
            if isinstance(raw_status, int):
                status_code = raw_status

        body = await channel.evaluate(
            session_id,
            "document.documentElement ? document.documentElement.outerHTML : ''",
            return_by_value=True,
            timeout=timeout_seconds,
        )
        final_url = await channel.evaluate(
            session_id,
            "location.href",
            return_by_value=True,
            timeout=timeout_seconds,
        )
        if status_code is None:
            nav_status = await channel.evaluate(
                session_id,
                "(function(){try{var e=performance.getEntriesByType('navigation')[0];return e&&typeof e.responseStatus==='number'?e.responseStatus:null;}catch(_){return null;}})()",
                return_by_value=True,
                timeout=timeout_seconds,
            )
            if isinstance(nav_status, int) and nav_status > 0:
                status_code = nav_status

        payload: dict[str, Any] = {
            "url": str(final_url or fallback_url),
            "status_code": status_code,
            "headers": {},
            "body": str(body or ""),
        }
        if error_text:
            payload["error"] = error_text
        return payload

    async def fetch(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = 30.0,
    ) -> dict[str, Any]:
        channel = await self._ensure_channel()
        tab = await channel.create_tab(url="about:blank", timeout=timeout_seconds)
        try:
            nav_resp = await channel.navigate(tab.session_id, url, timeout=timeout_seconds)
            return await self._extract_page_snapshot(channel, tab.session_id, url, nav_resp, timeout_seconds)
        finally:
            await channel.close_tab(tab.session_id)

    async def action(
        self,
        url: str,
        *,
        action: str,
        selector: str | None = None,
        value: str | None = None,
        timeout_seconds: float = 30.0,
    ) -> dict[str, Any]:
        act = (action or "").strip().lower()
        if act not in ("click", "type", "fill"):
            return {
                "url": url,
                "status_code": None,
                "headers": {},
                "body": "",
                "error": f"unsupported_action: {action!r} is not supported by {self.name}",
            }
        if not selector:
            return {
                "url": url,
                "status_code": None,
                "headers": {},
                "body": "",
                "error": f"missing_selector: action {action!r} requires a selector",
            }
        if self.enforce_hardware_input and self.hardware_dispatcher is None:
            raise CanonLawViolationError(
                f"Canon Law 1 violation: enforce_hardware_input=True requires a hardware_dispatcher for browser action {act!r}."
            )
        channel = await self._ensure_channel()
        tab = await channel.create_tab(url="about:blank", timeout=timeout_seconds)
        try:
            nav_resp = await channel.navigate(tab.session_id, url, timeout=timeout_seconds)
            sel_json = json.dumps(selector)
            if self.hardware_dispatcher is not None:
                rect_expr = (
                    f"(function(){{var el=document.querySelector({sel_json});"
                    "if(!el)return null;"
                    "var r=el.getBoundingClientRect();"
                    "return {x:r.left+r.width/2,y:r.top+r.height/2,width:r.width,height:r.height};})()"
                )
                assert_read_only_cdp_expression(rect_expr)
                rect = await channel.evaluate(
                    tab.session_id,
                    rect_expr,
                    return_by_value=True,
                    timeout=timeout_seconds,
                )
                if not rect or not isinstance(rect, Mapping):
                    return {
                        "url": url,
                        "status_code": None,
                        "headers": {},
                        "body": "",
                        "error": f"selector_not_found: {selector!r}",
                    }
                disp_res = self.hardware_dispatcher(
                    action=act,
                    x=float(rect.get("x", 0.0)),
                    y=float(rect.get("y", 0.0)),
                    value=value,
                    url=url,
                )
                if inspect.isawaitable(disp_res):
                    await disp_res
                res = await self._extract_page_snapshot(channel, tab.session_id, url, nav_resp, timeout_seconds)
                res["action_executed"] = action
                res["selector"] = selector
                res["value"] = value
                res["hardware_input"] = True
                return res
            if act == "click":
                click_res = await channel.evaluate(
                    tab.session_id,
                    f"(function(){{var el=document.querySelector({sel_json});if(!el)return {{found:false,clicked:false}};var d=Boolean(el.disabled)||el.getAttribute('aria-disabled')==='true';if(d)return {{found:true,disabled:true,clicked:false}};var bt0=(document.body&&document.body.innerText)?document.body.innerText:'';var pre_url=String(location.href||'');var pre_snap=String(bt0.length)+':'+bt0.slice(0,256)+':'+(el.value||'');el.scrollIntoView({{block:'center'}});el.click();var bt1=(document.body&&document.body.innerText)?document.body.innerText:'';var post_url=String(location.href||'');var post_snap=String(bt1.length)+':'+bt1.slice(0,256)+':'+(el?(el.value||''):'');var aria_invalid=Boolean(document.querySelector('[aria-invalid=\"true\"]'));var alert_nodes=document.querySelectorAll('[role=\"alert\"],[aria-invalid=\"true\"],.error,.alert-danger,.toast-error');var alert_parts=[];for(var i=0;i<alert_nodes.length;i++){{var t=(alert_nodes[i].innerText||alert_nodes[i].textContent||'').trim();if(t)alert_parts.push(t);}}return {{found:true,disabled:false,clicked:true,pre_url:pre_url,post_url:post_url,pre_snap:pre_snap,post_snap:post_snap,pre_text:bt0.slice(0,1024),post_text:bt1.slice(0,1024),aria_invalid:aria_invalid,alert_text:alert_parts.join(' ').slice(0,512)}};}})()",
                    return_by_value=True,
                    timeout=timeout_seconds,
                )
                if not click_res or (isinstance(click_res, Mapping) and (not click_res.get("found", True) or (not click_res.get("disabled") and not click_res.get("clicked", False)))):
                    return {
                        "url": url,
                        "status_code": None,
                        "headers": {},
                        "body": "",
                        "error": f"selector_not_found: {selector!r}",
                    }
                if isinstance(click_res, Mapping) and click_res.get("disabled"):
                    return {
                        "url": url,
                        "status_code": None,
                        "headers": {},
                        "body": "",
                        "error": f"element_disabled: {selector!r}",
                        "disabled": True,
                        "postcondition_verified": False,
                        "url_changed": False,
                        "dom_changed": False,
                        "state_changed": False,
                    }
                pre_url = str(click_res.get("pre_url") or "") if isinstance(click_res, Mapping) else ""
                post_url = str(click_res.get("post_url") or "") if isinstance(click_res, Mapping) else ""
                pre_snap = str(click_res.get("pre_snap") or "") if isinstance(click_res, Mapping) else ""
                post_snap = str(click_res.get("post_snap") or "") if isinstance(click_res, Mapping) else ""
                pre_text = str(click_res.get("pre_text") or "") if isinstance(click_res, Mapping) else ""
                post_text = str(click_res.get("post_text") or "") if isinstance(click_res, Mapping) else ""
                alert_text = str(click_res.get("alert_text") or "") if isinstance(click_res, Mapping) else ""
                aria_invalid = bool(click_res.get("aria_invalid")) if isinstance(click_res, Mapping) else False
                url_changed = bool(pre_url and post_url and pre_url != post_url)
                dom_changed = bool(pre_snap and post_snap and pre_snap != post_snap)
                state_changed = url_changed or dom_changed
                _err_re = re.compile(
                    r"\b(?:failed|failure|error|invalid|denied|rejected|forbidden|unauthorized|unable\s+to)\b",
                    re.IGNORECASE,
                )
                added_text = post_text
                if pre_text and post_text.startswith(pre_text):
                    added_text = post_text[len(pre_text):]
                elif pre_text and pre_text in post_text:
                    added_text = post_text.replace(pre_text, " ", 1)
                error_detected = (
                    aria_invalid
                    or bool(alert_text and _err_re.search(alert_text))
                    or bool(dom_changed and added_text and _err_re.search(added_text))
                )
                postcondition_ok = state_changed and not error_detected
                click_meta: dict[str, Any] = {
                    "disabled": False,
                    "pre_url": pre_url,
                    "post_url": post_url,
                    "url_changed": url_changed,
                    "dom_changed": dom_changed,
                    "state_changed": state_changed,
                    "error_detected": error_detected,
                    "postcondition_verified": postcondition_ok,
                }
            else:
                click_meta = {}
                clear_js = "if('value' in el){el.value='';el.dispatchEvent(new Event('input',{bubbles:true}));}" if act == "fill" else ""
                focused = await channel.evaluate(
                    tab.session_id,
                    f"(function(){{var el=document.querySelector({sel_json});if(!el)return false;el.focus();{clear_js}return true;}})()",
                    return_by_value=True,
                    timeout=timeout_seconds,
                )
                if not focused:
                    return {
                        "url": url,
                        "status_code": None,
                        "headers": {},
                        "body": "",
                        "error": f"selector_not_found: {selector!r}",
                    }
                await channel.insert_text(tab.session_id, str(value or ""), timeout=timeout_seconds)
            res = await self._extract_page_snapshot(channel, tab.session_id, url, nav_resp, timeout_seconds)
            res["action_executed"] = action
            res["selector"] = selector
            res["value"] = value
            if click_meta:
                res.update(click_meta)
            return res
        finally:
            await channel.close_tab(tab.session_id)

    async def run_fleet_stress(
        self,
        tasks: Sequence[BrowserTask],
        *,
        os_platform: str | None = None,
        desktop_kind: str | None = None,
    ) -> Any:
        """Execute browser tasks through the multi-desktop AIMD swarm executor."""
        from fractalpus.ghost_hands.aimd_fleet_stress import FleetAimdController
        from fractalpus.ghost_hands.swarm_executor import SwarmExecutor

        controller = self.aimd_controller if self.aimd_controller is not None else FleetAimdController()
        self.aimd_controller = controller
        swarm = SwarmExecutor(browser_executor=self, aimd_controller=controller)
        return await swarm.execute_mixed_fleet(
            browser_tasks=tasks,
            os_platform=os_platform,
            desktop_kind=desktop_kind,
        )

    async def close(self) -> None:
        if self._transport is not None:
            close_fn = getattr(self._transport, "close", None)
            if callable(close_fn):
                res = close_fn()
                if inspect.isawaitable(res):
                    await res
            self._transport = None
        self._channel = None
        if self._session is not None:
            close_fn = getattr(self._session, "close", None)
            if callable(close_fn):
                res = close_fn()
                if inspect.isawaitable(res):
                    await res
            self._session = None


class BloodBrowserTransport:
    """Thin transport wrapper around ``blood_browser_adapter.BloodBrowserSwarmAdapter``."""

    name: str = "blood_browser"

    def __init__(self, adapter: Any | None = None) -> None:
        self._adapter = adapter

    def _get_adapter(self) -> Any:
        if self._adapter is None:
            from fractalpus.ghost_hands.blood_browser_adapter import BloodBrowserSwarmAdapter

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
        result = await asyncio.to_thread(adapter.fetch, url, headers=headers, timeout_s=timeout_seconds)
        if isinstance(result, Mapping):
            return dict(result)
        raw_html = str(getattr(result, "html", "") or "")
        raw_md = str(getattr(result, "markdown", "") or "")
        raw_status = getattr(result, "status_code", None)
        status_code = int(raw_status) if isinstance(raw_status, int) else None
        escalation_reason = getattr(result, "escalation_reason", None)
        if escalation_reason is not None and hasattr(escalation_reason, "value"):
            escalation_reason = escalation_reason.value
        return {
            "url": str(getattr(result, "final_url", None) or getattr(result, "url", None) or url),
            "status_code": status_code,
            "headers": dict(getattr(result, "headers", {}) or {}),
            "body": raw_html or raw_md,
            "html": raw_html,
            "markdown": raw_md,
            "title": str(getattr(result, "title", "") or ""),
            "ok": getattr(result, "ok", None),
            "requires_tier2": getattr(result, "requires_tier2", None),
            "escalation_reason": escalation_reason,
            "backend_kind": getattr(result, "backend_kind", None),
            "error": getattr(result, "error", None),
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
        return {
            "url": url,
            "status_code": None,
            "headers": {},
            "body": "",
            "error": f"unsupported_action: {action!r} is not supported by {self.name}",
        }

    async def run_fleet_stress(
        self,
        tasks: Sequence[BrowserTask],
        *,
        os_platform: str | None = None,
        desktop_kind: str | None = None,
    ) -> Any:
        """Execute browser tasks through the multi-desktop AIMD swarm executor."""
        from fractalpus.ghost_hands.aimd_fleet_stress import FleetAimdController
        from fractalpus.ghost_hands.swarm_executor import SwarmExecutor

        controller = self.aimd_controller if self.aimd_controller is not None else FleetAimdController()
        self.aimd_controller = controller
        swarm = SwarmExecutor(browser_executor=self, aimd_controller=controller)
        return await swarm.execute_mixed_fleet(
            browser_tasks=tasks,
            os_platform=os_platform,
            desktop_kind=desktop_kind,
        )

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
        aimd_controller: Any | None = None,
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
        self.aimd_controller: Any | None = aimd_controller

    def _origin(self, url: str) -> str:
        parsed = urlparse(url)
        return f"{parsed.scheme}://{parsed.netloc}".lower()

    def _emit_outcome_trajectory(
        self, task: BrowserTask, result: TabExecutionResult
    ) -> None:
        """Emit a redacted browser trajectory record for verified completed tasks."""
        if result.status != TAB_STATUS_COMPLETED:
            return
        if result.metadata.get("requires_tier2"):
            return
        action_name = (task.action or "extract").strip().lower()
        if action_name in {"fill", "type"}:
            return
        try:
            from fractalpus.ghost_hands.cerebellum_daemon import (
                append_ghost_hands_outcome_record,
                build_ghost_hands_trajectory_record,
                redact_sensitive_payload,
                resolve_outcomes_log_path,
            )

            log_path = resolve_outcomes_log_path(ops_dir=self.config.ops_dir)
            meta: dict[str, Any] = {}
            ctx = task.context if isinstance(task.context, Mapping) else {}
            if ctx.get("is_local_or_staging"):
                meta["is_local_or_staging"] = True
            ctx_bucket = ctx.get("bucket")
            res_bucket = result.metadata.get("bucket")
            ctx_tier = ctx.get("tier")
            res_tier = result.metadata.get("tier")
            ctx_tb = ctx.get("tier_b_quarantined")
            res_tb = result.metadata.get("tier_b_quarantined")
            ctx_handoff = ctx.get("requires_human_handoff")
            res_handoff = result.metadata.get("requires_human_handoff")

            def _is_quarantine_bucket(val: Any) -> bool:
                s = str(val or "").strip().upper()
                return s in {"A", "BUCKET_A", "QUARANTINE", "QUARANTINED"} or "QUARANTIN" in s

            def _is_restrictive_tier(val: Any) -> bool:
                s = str(val or "").strip().upper()
                return (
                    "BLOCK" in s
                    or "TIER_B" in s
                    or "BUCKET_A" in s
                    or "QUARANTIN" in s
                    or s == "B"
                )

            def _tier_rank(val: Any) -> int:
                s = str(val or "").strip().upper()
                if not s:
                    return 0
                if "BLOCK" in s:
                    return 3
                if "TIER_B" in s or "BUCKET_A" in s or "QUARANTIN" in s or s == "B":
                    return 2
                return 1

            bucket_val = (
                res_bucket
                if _is_quarantine_bucket(res_bucket)
                else (ctx_bucket if ctx_bucket is not None else res_bucket)
            )
            tier_val = (
                res_tier
                if _tier_rank(res_tier) >= _tier_rank(ctx_tier) and res_tier is not None
                else (ctx_tier if ctx_tier is not None else res_tier)
            )
            tb_quarantined = (
                True
                if (bool(ctx_tb) or bool(res_tb))
                else (ctx_tb if ctx_tb is not None else res_tb)
            )
            req_handoff = (
                True
                if (bool(ctx_handoff) or bool(res_handoff))
                else (ctx_handoff if ctx_handoff is not None else res_handoff)
            )
            is_blocked = bool(ctx.get("blocked")) or bool(result.metadata.get("blocked")) or ("BLOCK" in str(tier_val or "").strip().upper())
            if is_blocked:
                meta["blocked"] = True
            if bucket_val is not None:
                meta["bucket"] = bucket_val
            if tier_val is not None:
                meta["tier"] = tier_val
            if tb_quarantined is not None:
                meta["tier_b_quarantined"] = bool(tb_quarantined)
            if req_handoff is not None:
                meta["requires_human_handoff"] = bool(req_handoff)

            tier_str = str(tier_val or "").strip().upper()
            is_tier_b = (
                is_blocked
                or _is_quarantine_bucket(bucket_val)
                or bool(tb_quarantined)
                or bool(req_handoff)
                or _is_restrictive_tier(tier_val)
            )
            if is_blocked:
                meta["tier_b_quarantined"] = True
                record_tier = str(tier_val) if "BLOCK" in tier_str else "BLOCKED"
            elif is_tier_b:
                meta["tier_b_quarantined"] = True
                record_tier = str(tier_val) if "TIER_B" in tier_str else "TIER_B_HUMAN_CONFIRM"
            else:
                record_tier = "TIER_A_AUTONOMOUS"

            dry_run = result.metadata.get("dry_run") is True
            dispatched_false = result.metadata.get("dispatched") is False
            for k in (
                "dry_run",
                "dispatched",
                "steps_completed",
                "completed_steps",
                "executed_steps",
                "steps_executed",
            ):
                if k in result.metadata:
                    meta[k] = result.metadata[k]

            click_verified = True
            if action_name == "click":
                zero_steps = any(
                    isinstance(result.metadata.get(k), int)
                    and not isinstance(result.metadata.get(k), bool)
                    and result.metadata.get(k) <= 0
                    for k in ("steps_completed", "completed_steps", "executed_steps", "steps_executed")
                )
                explicit_failure = (
                    zero_steps
                    or result.metadata.get("disabled") is True
                    or result.metadata.get("error_detected") is True
                    or result.metadata.get("action_executed") is False
                    or result.metadata.get("postcondition_verified") is False
                    or result.metadata.get("clicked") is False
                )
                click_verified = (not explicit_failure) and any(
                    result.metadata.get(k) is True
                    for k in ("postcondition_verified", "url_changed", "dom_changed", "state_changed")
                )
                for k in (
                    "action_executed",
                    "postcondition_verified",
                    "url_changed",
                    "dom_changed",
                    "state_changed",
                    "disabled",
                    "clicked",
                ):
                    if k in result.metadata:
                        meta[k] = result.metadata[k]

            safe_url = str(redact_sensitive_payload(result.url))
            selector_observed = any(
                result.metadata.get(k) is True
                for k in ("selector_matched", "selector_found", "anchor_observed")
            )
            dom_or_ax_anchors: list[dict[str, str]] = []
            if task.selector and selector_observed:
                dom_or_ax_anchors.append(
                    {
                        "url_pattern": safe_url,
                        "css_selector": task.selector,
                    }
                )

            outcome_verified = (
                (not is_tier_b)
                and (not is_blocked)
                and (not dry_run)
                and (not dispatched_false)
                and click_verified
            )
            record = build_ghost_hands_trajectory_record(
                surface="browser",
                workflow_name=f"browser_executor.{task.action or 'extract'}",
                action_sequence=[
                    {
                        "step_index": 0,
                        "modality": "browser",
                        "action": task.action or "extract",
                        "params": {
                            "url": safe_url,
                            "selector": task.selector or "",
                        },
                        "outputs": {
                            "status_code": result.status_code,
                        },
                        "succeeded": outcome_verified,
                        "metadata": dict(meta),
                    }
                ],
                dom_or_ax_anchors=dom_or_ax_anchors,
                outcome_verified=outcome_verified,
                tier=record_tier,
                source_tier=result.transport_name or "browser_executor",
                provenance="live_execution",
                metadata=meta,
                latency_ms=float(result.elapsed_ms),
            )
            append_ghost_hands_outcome_record(log_path, record)
        except Exception as exc:
            logger.debug("Skipped browser outcome trajectory emit: %s", exc)

    async def execute_task(self, task: BrowserTask) -> TabExecutionResult:
        """Execute a single tab task with all safety rails and 429 backoff."""
        t0 = time.monotonic()
        task_id = task.task_id or f"tab-{abs(hash((task.url, t0))) % 10_000_000}"
        result = TabExecutionResult(
            task_id=task_id,
            url=task.url,
            status=TAB_STATUS_RUNNING,
            transport_name=getattr(self.transport, "name", type(self.transport).__name__),
            metadata={
                "tab_group_id": self.config.tab_group_id,
                "focus_theft_guard": self.config.focus_theft_guard,
            },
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

        # 4. Pre-flight TierPolicy / StandingAuthority / immutable hard-wall checks
        if self.policy is not None:
            decision = self.policy.evaluate(
                task.action or "extract",
                validated_url,
                surface="browser",
                context=task.context,
            )
            if decision.kill_switch_engaged:
                raise KillSwitchError(
                    decision.reason,
                    details={"rule_id": decision.rule_id, "url": validated_url},
                )
            if not decision.allowed:
                canonical_wall = detect_immutable_wall(
                    decision.reason,
                    url=validated_url,
                    context=task.context,
                )
                result.metadata["policy_rule_id"] = decision.rule_id
                if decision.requires_human_handoff or canonical_wall is not None:
                    wall_id = canonical_wall or decision.denial_reason or decision.rule_id
                    result.status = TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF
                    result.wall = wall_id
                    result.error = decision.reason
                    result.elapsed_ms = (time.monotonic() - t0) * 1000.0
                    if self.config.fail_on_immutable_wall:
                        raise TerminalUIError(result.error, code=wall_id, details={"url": validated_url})
                    return result
                result.status = TAB_STATUS_FAILED
                result.error = decision.reason
                result.elapsed_ms = (time.monotonic() - t0) * 1000.0
                return result

        if self.authority is not None:
            hw = self.authority.check_immutable_hard_walls(
                task.action or "extract",
                validated_url,
                task.context,
            )
            if hw.blocked:
                result.status = TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF
                result.wall = hw.wall_id
                result.error = hw.reason
                result.elapsed_ms = (time.monotonic() - t0) * 1000.0
                if self.config.fail_on_immutable_wall:
                    raise TerminalUIError(result.error, code=hw.wall_id, details={"url": validated_url})
                return result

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
        raw_status: Any = None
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

            raw_status = payload.get("status_code")
            status_code = int(raw_status) if isinstance(raw_status, int) else 0
            result.status_code = status_code
            headers = {str(k).lower(): str(v) for k, v in (payload.get("headers") or {}).items()}
            if status_code in (429, 503):
                delay = self.backoff.record_rate_limit(origin, headers.get("retry-after"))
                if self.aimd_controller is not None and hasattr(self.aimd_controller, "record_http_429"):
                    self.aimd_controller.record_http_429(
                        delay,
                        origin=origin,
                        reason=f"http_{status_code}",
                    )
                if attempt < max_attempts:
                    await asyncio.sleep(delay)
                    result.retry_after_slept_s += delay
                    continue
                result.status = TAB_STATUS_FAILED
                result.error = f"HTTP {status_code} rate limited after {attempt} attempts"
                result.elapsed_ms = (time.monotonic() - t0) * 1000.0
                return result

            if status_code and 200 <= status_code < 400 and not payload.get("error") and payload.get("ok") is not False:
                self.backoff.record_success(origin)
                if self.aimd_controller is not None and hasattr(self.aimd_controller, "evaluate"):
                    self.aimd_controller.evaluate()
            break

        payload_meta = payload.get("metadata") if isinstance(payload.get("metadata"), Mapping) else {}
        top_req_tier2 = payload.get("requires_tier2")
        nested_req_tier2 = payload_meta.get("requires_tier2")
        if bool(top_req_tier2) or bool(nested_req_tier2):
            result.metadata["requires_tier2"] = True
        elif top_req_tier2 is not None:
            result.metadata["requires_tier2"] = bool(top_req_tier2)
        elif nested_req_tier2 is not None:
            result.metadata["requires_tier2"] = bool(nested_req_tier2)
        esc_reason = payload.get("escalation_reason")
        if esc_reason is None and "escalation_reason" in payload_meta:
            esc_reason = payload_meta.get("escalation_reason")
        if esc_reason is not None:
            result.metadata["escalation_reason"] = str(esc_reason)
        def _is_quarantine_bucket_val(val: Any) -> bool:
            s = str(val or "").strip().upper()
            return s in {"A", "BUCKET_A", "QUARANTINE", "QUARANTINED"} or "QUARANTIN" in s

        def _tier_rank_val(val: Any) -> int:
            s = str(val or "").strip().upper()
            if not s:
                return 0
            if "BLOCK" in s:
                return 3
            if "TIER_B" in s or "BUCKET_A" in s or "QUARANTIN" in s or s == "B":
                return 2
            return 1

        for key in ("requires_human_handoff", "tier_b_quarantined", "blocked"):
            top_v = payload.get(key)
            nested_v = payload_meta.get(key)
            if bool(top_v) or bool(nested_v):
                result.metadata[key] = True
            elif top_v is not None:
                result.metadata[key] = bool(top_v)
            elif nested_v is not None:
                result.metadata[key] = bool(nested_v)

        top_bucket = payload.get("bucket")
        nested_bucket = payload_meta.get("bucket")
        if _is_quarantine_bucket_val(nested_bucket) and not _is_quarantine_bucket_val(top_bucket):
            result.metadata["bucket"] = nested_bucket
        elif top_bucket is not None:
            result.metadata["bucket"] = top_bucket
        elif nested_bucket is not None:
            result.metadata["bucket"] = nested_bucket

        top_tier = payload.get("tier")
        nested_tier = payload_meta.get("tier")
        if _tier_rank_val(nested_tier) > _tier_rank_val(top_tier):
            result.metadata["tier"] = nested_tier
        elif top_tier is not None:
            result.metadata["tier"] = top_tier
        elif nested_tier is not None:
            result.metadata["tier"] = nested_tier

        top_dry_run = payload.get("dry_run")
        nested_dry_run = payload_meta.get("dry_run")
        if top_dry_run is True or nested_dry_run is True:
            result.metadata["dry_run"] = True
        elif top_dry_run is not None:
            result.metadata["dry_run"] = top_dry_run
        elif nested_dry_run is not None:
            result.metadata["dry_run"] = nested_dry_run

        top_dispatched = payload.get("dispatched")
        nested_dispatched = payload_meta.get("dispatched")
        if top_dispatched is False or nested_dispatched is False:
            result.metadata["dispatched"] = False
        elif top_dispatched is not None:
            result.metadata["dispatched"] = top_dispatched
        elif nested_dispatched is not None:
            result.metadata["dispatched"] = nested_dispatched

        for key in (
            "steps_completed",
            "completed_steps",
            "executed_steps",
            "steps_executed",
        ):
            top_v = payload.get(key)
            nested_v = payload_meta.get(key)
            if (
                isinstance(top_v, int)
                and not isinstance(top_v, bool)
                and isinstance(nested_v, int)
                and not isinstance(nested_v, bool)
            ):
                result.metadata[key] = min(top_v, nested_v)
            elif top_v is not None:
                result.metadata[key] = top_v
            elif nested_v is not None:
                result.metadata[key] = nested_v

        for key in (
            "action_executed",
            "postcondition_verified",
            "state_changed",
            "url_changed",
            "dom_changed",
            "disabled",
            "clicked",
            "selector_matched",
            "selector_found",
            "anchor_observed",
            "pre_url",
            "post_url",
            "pre_dom_hash",
            "post_dom_hash",
        ):
            val = payload.get(key)
            if val is None and key in payload_meta:
                val = payload_meta.get(key)
            if val is not None:
                result.metadata[key] = val

        raw_body = str(payload.get("body", "") or "")
        title, text = extract_title_and_text(raw_body)
        if not title and payload.get("title"):
            title = str(payload.get("title") or "")
        if not text and payload.get("markdown"):
            text = str(payload.get("markdown") or "")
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

        # 7. Fail-closed checks for transport errors, ok=False, missing status, or HTTP error status
        if payload.get("error"):
            result.status = TAB_STATUS_FAILED
            result.error = str(payload.get("error"))
            result.elapsed_ms = (time.monotonic() - t0) * 1000.0
            return result

        if payload.get("ok") is False:
            result.status = TAB_STATUS_FAILED
            result.error = str(payload.get("error") or "Transport reported ok=False")
            result.elapsed_ms = (time.monotonic() - t0) * 1000.0
            return result

        if raw_status is None:
            result.status = TAB_STATUS_FAILED
            result.error = "Missing HTTP status code from transport"
            result.elapsed_ms = (time.monotonic() - t0) * 1000.0
            return result

        if result.status_code <= 0 or result.status_code >= 400:
            result.status = TAB_STATUS_FAILED
            result.error = f"HTTP {result.status_code} response"
            result.elapsed_ms = (time.monotonic() - t0) * 1000.0
            return result

        result.status = TAB_STATUS_COMPLETED
        result.elapsed_ms = (time.monotonic() - t0) * 1000.0
        self._emit_outcome_trajectory(task, result)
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
                try:
                    return await self.execute_task(task)
                except (asyncio.CancelledError, KillSwitchError):
                    raise
                except Exception as exc:
                    return TabExecutionResult(
                        task_id=task.task_id or f"tab-{abs(hash(task.url)) % 10_000_000}",
                        url=task.url,
                        status=TAB_STATUS_FAILED,
                        error=f"{type(exc).__name__}: {exc}",
                        transport_name=getattr(self.transport, "name", type(self.transport).__name__),
                    )

        return list(await asyncio.gather(*(_run(t) for t in tasks)))

    async def acquire_parallel_assets(
        self,
        tasks: Sequence[AssetAcquisitionTask],
        *,
        broker: Any | None = None,
        hardware_dispatcher: Any | None = None,
        profiles_root: Path | str | None = None,
    ) -> list[AssetAcquisitionResult]:
        """Acquire parallel assets via disjoint multi-profile tab-group broker leases."""
        check_kill_switch(self.config.ops_dir)
        if not tasks:
            return []

        from fractalpus.ghost_hands.real_browser_bridge import (
            CanonLawViolationError,
            MultiProfileTabGroupBroker,
            validate_local_capture_path,
            verify_download_sha256,
        )

        active_broker = (
            broker
            if broker is not None
            else MultiProfileTabGroupBroker(
                ops_dir=self.config.ops_dir,
                profiles_root=profiles_root,
            )
        )
        concurrency = active_broker.compute_headroom_capacity(len(tasks))
        sem = asyncio.Semaphore(max(1, concurrency))

        async def _acquire(idx: int, task: AssetAcquisitionTask) -> AssetAcquisitionResult:
            async with sem:
                try:
                    validated_url = validate_navigation_url(
                        task.url,
                        allow_loopback=self.config.allow_loopback,
                        loopback_grant=self.config.loopback_grant,
                        allowed_origins=self.config.allowed_origins,
                    )
                except (SsrfBlockedError, BlockedOriginError) as exc:
                    return AssetAcquisitionResult(
                        asset_id=task.asset_id,
                        url=task.url,
                        ok=False,
                        error=f"{type(exc).__name__}: {exc}",
                    )

                lease = active_broker.acquire_lease(
                    task.profile_id or f"profile-{idx}-{task.asset_id}",
                    owner_id=task.asset_id,
                    tab_group_id=task.tab_group_id,
                )
                capture_path_str = ""
                executed = 0
                dl_path_str = str(task.download_path) if task.download_path is not None else ""
                try:
                    if task.capture_filename:
                        resolved_capture = validate_local_capture_path(
                            Path(lease.capture_dir) / task.capture_filename,
                            ops_dir=self.config.ops_dir,
                        )
                        capture_path_str = str(resolved_capture)

                    for step in task.hardware_steps:
                        step_params = step.get("params") if isinstance(step.get("params"), Mapping) else None
                        active_broker.dispatch_hardware_mutation(
                            lease.lease_id,
                            action=str(step.get("action", "")),
                            mechanism=str(step.get("mechanism", "")),
                            params=step_params,
                            hardware_dispatcher=hardware_dispatcher,
                        )
                        executed += 1

                    sha_res = verify_download_sha256(task.download_path or "", task.expected_sha256)
                    if not sha_res["ok"]:
                        return AssetAcquisitionResult(
                            asset_id=task.asset_id,
                            url=validated_url,
                            ok=False,
                            lease_id=lease.lease_id,
                            profile_id=lease.profile_id,
                            tab_group_id=lease.tab_group_id,
                            capture_path=capture_path_str,
                            download_path=dl_path_str,
                            sha256_verified=False,
                            actual_sha256=sha_res["actual_sha256"],
                            hardware_actions_executed=executed,
                            error=sha_res["error"],
                        )

                    return AssetAcquisitionResult(
                        asset_id=task.asset_id,
                        url=validated_url,
                        ok=True,
                        lease_id=lease.lease_id,
                        profile_id=lease.profile_id,
                        tab_group_id=lease.tab_group_id,
                        capture_path=capture_path_str,
                        download_path=dl_path_str,
                        sha256_verified=True,
                        actual_sha256=sha_res["actual_sha256"],
                        hardware_actions_executed=executed,
                    )
                except CanonLawViolationError as exc:
                    return AssetAcquisitionResult(
                        asset_id=task.asset_id,
                        url=validated_url,
                        ok=False,
                        lease_id=lease.lease_id,
                        profile_id=lease.profile_id,
                        tab_group_id=lease.tab_group_id,
                        capture_path=capture_path_str,
                        download_path=dl_path_str,
                        hardware_actions_executed=executed,
                        error=f"CanonLawViolationError: {exc}",
                    )
                except (asyncio.CancelledError, KillSwitchError):
                    raise
                except Exception as exc:
                    return AssetAcquisitionResult(
                        asset_id=task.asset_id,
                        url=validated_url,
                        ok=False,
                        lease_id=lease.lease_id,
                        profile_id=lease.profile_id,
                        tab_group_id=lease.tab_group_id,
                        capture_path=capture_path_str,
                        download_path=dl_path_str,
                        hardware_actions_executed=executed,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                finally:
                    active_broker.release_lease(lease.lease_id)

        return list(await asyncio.gather(*(_acquire(i, t) for i, t in enumerate(tasks))))

    async def run_fleet_stress(
        self,
        tasks: Sequence[BrowserTask],
        *,
        os_platform: str | None = None,
        desktop_kind: str | None = None,
    ) -> Any:
        """Execute browser tasks through the multi-desktop AIMD swarm executor."""
        from fractalpus.ghost_hands.aimd_fleet_stress import FleetAimdController
        from fractalpus.ghost_hands.swarm_executor import SwarmExecutor

        controller = self.aimd_controller if self.aimd_controller is not None else FleetAimdController()
        self.aimd_controller = controller
        swarm = SwarmExecutor(browser_executor=self, aimd_controller=controller)
        return await swarm.execute_mixed_fleet(
            browser_tasks=tasks,
            os_platform=os_platform,
            desktop_kind=desktop_kind,
        )

    async def close(self) -> None:
        """Close the underlying transport."""
        await self.transport.close()


def _emit_ghost_hands_decision_effect(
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
    """Shared DecisionContractV1/DecisionEffectV1 emitter for Ghost Hands modules."""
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


emit_ghost_hands_decision_effect = _emit_ghost_hands_decision_effect


__all__ = [
    "ActionTier",
    "AIMDBackoffController",
    "AssetAcquisitionResult",
    "AssetAcquisitionTask",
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
    "assert_read_only_cdp_expression",
    "check_kill_switch",
    "detect_challenge_wall",
    "detect_immutable_wall",
    "emit_ghost_hands_decision_effect",
    "enforce_canon_law_1_browser_action",
    "extract_title_and_text",
    "fence_untrusted_web_content",
    "is_kill_switch_engaged",
    "is_reconnectable_error",
    "parse_retry_after",
    "resolve_ops_dir",
    "validate_navigation_url",
]
