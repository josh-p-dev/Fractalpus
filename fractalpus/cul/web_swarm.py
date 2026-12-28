"""Parallel multi-tab web swarm orchestrator over one flattened CDP WebSocket.

Executes concurrent tab tasks (multi-step action plans or research URLs) with
live OS RAM-adaptive unbounded concurrency (zero invented hard caps), domain
politeness rate limiting & semaphores, SSRF/origin allowlist enforcement,
per-tab deadlines, fail-closed human-handoff tab preservation, HTTP
401/403/407/429 handling with Retry-After backoff, bounded AXTree & JPEG q75
defaults, optional Jev System-1 capsule distillation, zero-focus-theft probing,
and prompt-injection fencing.
"""

from __future__ import annotations

import asyncio
import base64
import datetime as _dt
import email.utils
import hashlib
import importlib.util
import inspect
import ipaddress
import itertools
import json
import logging
import os
import random
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urljoin, urlparse

from fractalpus.cul.cdp_channel import (
    CDPChannelManager,
    CDPTabSession,
    CDPTransport,
    TargetAllowlist,
    WebSocketCDPTransport,
    _normalize_origin,
)
from fractalpus.cul.errors import (
    BlockedOriginError,
    BridgeError,
    KillSwitchError,
    PermissionDeniedError,
)
from fractalpus.cul.hybrid_dispatch import (
    DEFAULT_AX_TREE_DEPTH,
    DEFAULT_SCREENSHOT_FORMAT,
    DEFAULT_SCREENSHOT_QUALITY,
    get_foreground_window,
)
from fractalpus.cul.pool_scheduler import probe_live_host_headroom
from fractalpus.cul.tier_policy import (
    SignedLoopbackGrant,
    SsrfBlockedError,
    fence_untrusted_web_content as _tier_policy_fence_untrusted_web_content,
    validate_headless_browse_url,
)

try:
    from fractalpus.cul.real_browser_bridge import (
        BridgeAttachResult,
        PersistentSwarmBrowser,
        UserBrowserSession,
        acquire_real_browser,
    )
except ImportError:
    BridgeAttachResult = None  # type: ignore[assignment,misc]
    PersistentSwarmBrowser = None  # type: ignore[assignment,misc]
    UserBrowserSession = None  # type: ignore[assignment,misc]
    acquire_real_browser = None  # type: ignore[assignment]

try:
    from fractalpus.cul.hybrid_dispatch import (
        UniversalWebGrounder,
        detect_human_handoff,
    )
except ImportError:
    UniversalWebGrounder = None  # type: ignore[assignment,misc]
    detect_human_handoff = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


def _emit_cul_decision_effect(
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
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.cul.web_swarm"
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


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

UNTRUSTED_WEB_CONTENT_START = "[UNTRUSTED_WEB_CONTENT]"
UNTRUSTED_WEB_CONTENT_END = "[/UNTRUSTED_WEB_CONTENT]"

_START_TAG_RE = re.compile(r"\[UNTRUSTED_WEB_CONTENT\]", re.IGNORECASE)
_END_TAG_RE = re.compile(r"\[/UNTRUSTED_WEB_CONTENT\]", re.IGNORECASE)

MIN_SWARM_TABS = 1
DEFAULT_SWARM_TABS: int | None = None
DEFAULT_MIN_FREE_RAM_MB = 1024
DEFAULT_EST_RAM_PER_TAB_MB = 128
DEFAULT_MEMORY_BACKPRESSURE_POLL_S = 0.05
DEFAULT_MAX_PER_DOMAIN = 16
DEFAULT_TAB_DEADLINE_S = 20.0
DEFAULT_MAX_429_RETRIES = 8
DEFAULT_RETRY_BASE_BACKOFF_S = 1.0
DEFAULT_DOMAIN_MIN_INTERVALS_S: dict[str, float] = {
    "arxiv.org": 3.0,
    "export.arxiv.org": 3.0,
}

SUPPORTED_TAB_ACTIONS: frozenset[str] = frozenset(
    {
        "navigate",
        "click",
        "type",
        "scroll",
        "extract",
        "screenshot",
        "wait_for_selector",
        "wait_for_text",
        "ax_tree",
    }
)

STATUS_OK = "OK"
STATUS_HUMAN_HANDOFF_REQUIRED = "HUMAN_HANDOFF_REQUIRED"
STATUS_BLOCKED = "BLOCKED"
STATUS_TIMEOUT = "TIMEOUT"
STATUS_ERROR = "ERROR"

_CLOUD_METADATA_HOSTS: frozenset[str] = frozenset(
    {
        "metadata.google.internal",
        "metadata.azure.internal",
        "metadata.goog",
        "metadata",
    }
)
_CLOUD_METADATA_IPS: frozenset[str] = frozenset(
    {
        "169.254.169.254",
        "100.100.100.200",
        "fd00:ec2::254",
    }
)
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_LINK_LOCAL_V4_NET = ipaddress.ip_network("169.254.0.0/16")

_JEV_CLASSIFY_FN: Callable[..., dict[str, Any]] | None = None
_JEV_LOAD_ATTEMPTED = False

__all__ = [
    "DEFAULT_AX_TREE_DEPTH",
    "DEFAULT_DOMAIN_MIN_INTERVALS_S",
    "DEFAULT_EST_RAM_PER_TAB_MB",
    "DEFAULT_MAX_429_RETRIES",
    "DEFAULT_MAX_PER_DOMAIN",
    "DEFAULT_MIN_FREE_RAM_MB",
    "DEFAULT_SCREENSHOT_FORMAT",
    "DEFAULT_SCREENSHOT_QUALITY",
    "DEFAULT_SWARM_TABS",
    "DEFAULT_TAB_DEADLINE_S",
    "DomainRateLimiter",
    "MIN_SWARM_TABS",
    "SUPPORTED_TAB_ACTIONS",
    "TabActionStep",
    "TabTaskResult",
    "TabTaskSpec",
    "UNTRUSTED_WEB_CONTENT_END",
    "UNTRUSTED_WEB_CONTENT_START",
    "WebSwarmOrchestrator",
    "WebSwarmReport",
    "fence_untrusted_web_content",
    "render_web_swarm_markdown",
]


def _get_os_free_ram_mb() -> int | None:
    """Return live available OS physical RAM in MiB via ``pool_scheduler.probe_live_host_headroom``."""
    try:
        headroom = probe_live_host_headroom()
        avail = headroom.get("ram_available_bytes")
        if isinstance(avail, (int, float)) and avail >= 0:
            return int(avail // (1024 * 1024))
    except Exception:
        return None
    return None


def _parse_retry_after_seconds(raw_value: Any, *, now_ts: float | None = None) -> float | None:
    """Parse an HTTP ``Retry-After`` header (numeric seconds or RFC 7231 HTTP-date)."""
    if raw_value is None:
        return None
    if isinstance(raw_value, (int, float)) and not isinstance(raw_value, bool):
        return max(0.0, float(raw_value))
    text = str(raw_value).strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        parsed_dt = email.utils.parsedate_to_datetime(text)
        if parsed_dt is None:
            return None
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=_dt.timezone.utc)
        now = time.time() if now_ts is None else float(now_ts)
        return max(0.0, parsed_dt.timestamp() - now)
    except Exception:
        return None


def _extract_header_ci(headers: Any, name: str) -> str | None:
    if not isinstance(headers, Mapping):
        return None
    needle = name.lower()
    for k, v in headers.items():
        if str(k).strip().lower() == needle and v is not None:
            return str(v).strip()
    return None


class DomainRateLimiter:
    """Per-domain minimum inter-request spacing limiter (supports suffix matching)."""

    def __init__(
        self,
        min_intervals_s: Mapping[str, float] | None = None,
        *,
        clock_fn: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        merged = dict(DEFAULT_DOMAIN_MIN_INTERVALS_S)
        if min_intervals_s:
            for host, interval in min_intervals_s.items():
                key = str(host or "").strip().lower().lstrip(".")
                if key:
                    merged[key] = max(0.0, float(interval))
        self._intervals: dict[str, float] = merged
        self._clock_fn = clock_fn if clock_fn is not None else time.monotonic
        self._sleep_fn = sleep_fn if sleep_fn is not None else asyncio.sleep
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_dispatch: dict[str, float] = {}

    def min_interval_for(self, host: str) -> float:
        norm = str(host or "").strip().lower().rstrip(".")
        if not norm:
            return 0.0
        if norm in self._intervals:
            return self._intervals[norm]
        best = 0.0
        for domain, interval in self._intervals.items():
            if norm.endswith("." + domain) and interval > best:
                best = interval
        return best

    def _bucket_for(self, host: str) -> str:
        norm = str(host or "").strip().lower().rstrip(".")
        matches = [
            domain
            for domain in self._intervals
            if norm == domain or norm.endswith("." + domain)
        ]
        if matches:
            return min(matches, key=len)
        return norm

    async def wait_turn(self, host: str) -> float:
        interval = self.min_interval_for(host)
        if interval <= 0.0:
            return 0.0
        bucket = self._bucket_for(host)
        lock = self._locks.setdefault(bucket, asyncio.Lock())
        async with lock:
            now = float(self._clock_fn())
            last = self._last_dispatch.get(bucket)
            waited = 0.0
            if last is not None:
                wait_s = (last + interval) - now
                if wait_s > 0.0:
                    await self._sleep_fn(wait_s)
                    waited = wait_s
                    now = float(self._clock_fn())
            self._last_dispatch[bucket] = now
            _emit_cul_decision_effect(
                action="domain_rate_limit_wait",
                consumer_id="fractalpus.cul.web_swarm.WebSwarmOrchestrator._navigate_with_policy",
                activation_mechanism="DomainRateLimiter.wait_turn",
                before=f"queued:{bucket}",
                after=f"granted:{bucket}:waited={waited:.4f}s",
                receipt_id=f"rate-limit:{bucket}:{now:.4f}",
                effective=True,
                detail={"host": bucket, "waited_s": waited, "interval_s": interval},
            )
            return waited


# ---------------------------------------------------------------------------
# Lazy runtime re-importers for sibling Wave 1 modules
# ---------------------------------------------------------------------------


def _ensure_real_browser_bridge() -> None:
    """Re-attempt importing ``fractalpus.cul.real_browser_bridge`` at runtime."""
    global BridgeAttachResult, PersistentSwarmBrowser, UserBrowserSession, acquire_real_browser
    if acquire_real_browser is not None:
        return
    try:
        from fractalpus.cul import real_browser_bridge as _rbb
    except ImportError:
        return
    BridgeAttachResult = getattr(_rbb, "BridgeAttachResult", None)
    PersistentSwarmBrowser = getattr(_rbb, "PersistentSwarmBrowser", None)
    UserBrowserSession = getattr(_rbb, "UserBrowserSession", None)
    acquire_real_browser = getattr(_rbb, "acquire_real_browser", None)


def _ensure_hybrid_dispatch_extras() -> None:
    """Re-attempt importing grounding/handoff symbols from ``hybrid_dispatch``."""
    global UniversalWebGrounder, detect_human_handoff
    if UniversalWebGrounder is not None and detect_human_handoff is not None:
        return
    try:
        from fractalpus.cul import hybrid_dispatch as _hd
    except ImportError:
        return
    if UniversalWebGrounder is None:
        UniversalWebGrounder = getattr(_hd, "UniversalWebGrounder", None)
    if detect_human_handoff is None:
        detect_human_handoff = getattr(_hd, "detect_human_handoff", None)


def _load_jev_classify_capsule() -> Callable[..., dict[str, Any]] | None:
    """Load ``classify_capsule`` from ``scripts/cul_jev_parser.py`` without mutating ``sys.path``."""
    global _JEV_CLASSIFY_FN, _JEV_LOAD_ATTEMPTED
    if _JEV_LOAD_ATTEMPTED:
        return _JEV_CLASSIFY_FN
    _JEV_LOAD_ATTEMPTED = True

    parser_path = Path(__file__).resolve().parents[2] / "scripts" / "cul_jev_parser.py"
    if not parser_path.is_file():
        logger.debug("Jev parser not found at %s", parser_path)
        return None
    try:
        spec = importlib.util.spec_from_file_location("fractalpus._cul_jev_parser", parser_path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        fn = getattr(module, "classify_capsule", None)
        if callable(fn):
            _JEV_CLASSIFY_FN = fn
    except Exception as exc:
        logger.warning("Failed to load Jev parser from %s: %s", parser_path, exc)
    return _JEV_CLASSIFY_FN


# ---------------------------------------------------------------------------
# Prompt-Injection Fencing
# ---------------------------------------------------------------------------


def fence_untrusted_web_content(text: str, *, url: str = "", title: str = "") -> str:
    """Wrap untrusted web text in neutralizable prompt-injection fence markers."""
    body_lines: list[str] = []
    safe_url = str(url or "").replace("\r", " ").replace("\n", " ").strip()
    safe_title = str(title or "").replace("\r", " ").replace("\n", " ").strip()
    if safe_url:
        body_lines.append(f"URL: {safe_url}")
    if safe_title:
        body_lines.append(f"Title: {safe_title}")
    body_lines.append(str(text or ""))
    return _tier_policy_fence_untrusted_web_content("\n".join(body_lines), source_url="")


# ---------------------------------------------------------------------------
# Fallback Human-Handoff Detection (used until hybrid_dispatch exports it)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _FallbackHandoffSignal:
    """Fallback handoff signal mirroring ``hybrid_dispatch.HumanHandoffSignal``."""

    required: bool
    status: str
    category: str
    reason: str
    url: str
    title: str
    markers: tuple[str, ...]
    user_hint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "required": self.required,
            "status": self.status,
            "category": self.category,
            "reason": self.reason,
            "url": self.url,
            "title": self.title,
            "markers": list(self.markers),
            "user_hint": self.user_hint,
        }


_HANDOFF_RULES: tuple[tuple[str, str, tuple[str, ...], str], ...] = (
    (
        "captcha",
        "anti-bot or CAPTCHA challenge detected",
        (
            "challenges.cloudflare.com",
            "cf-turnstile",
            "cf-challenge",
            "g-recaptcha",
            "h-captcha",
            "recaptcha",
            "hcaptcha",
            "turnstile",
            "verify you are human",
            "are you a robot",
            "just a moment...",
            "attention required! | cloudflare",
            "checking your browser",
            "captcha",
        ),
        "Complete the CAPTCHA or anti-bot challenge in your browser, then re-run this tab.",
    ),
    (
        "mfa_2fa",
        "multi-factor authentication challenge detected",
        (
            "two-factor",
            "two factor",
            "2fa",
            "mfa",
            "one-time password",
            "one-time passcode",
            "otp",
            "verification code",
            "authenticator app",
            "enter the 6-digit code",
        ),
        "Complete the 2FA/OTP/MFA verification step in your browser, then re-run this tab.",
    ),
    (
        "payment",
        "payment or checkout gate detected",
        (
            "checkout.stripe.com",
            "card number",
            "cvv",
            "billing address",
            "complete payment",
            "payment method",
            "credit card",
            "/checkout",
            "/billing",
        ),
        "Review and complete the payment or checkout step manually in your browser.",
    ),
    (
        "login",
        "authentication or sign-in gate detected",
        (
            "accounts.google.com/signin",
            "login.microsoftonline.com",
            "/login",
            "/signin",
            "/sign-in",
            "sign in to continue",
            "log in to continue",
            "sign in to your account",
            "enter your password",
            "type=\"password\"",
            "type='password'",
        ),
        "Sign in manually in your browser session, then re-run this tab.",
    ),
)


def _fallback_detect_human_handoff(
    *,
    url: str = "",
    title: str = "",
    html: str = "",
    text: str = "",
    status_code: int | None = None,
) -> _FallbackHandoffSignal:
    """Detect CAPTCHA, Cloudflare, login, 2FA/OTP/MFA, payment walls, or HTTP 401/403/407."""
    if status_code in (401, 403, 407):
        category = "access_denied" if status_code == 403 else "auth_required"
        return _FallbackHandoffSignal(
            required=True,
            status=STATUS_HUMAN_HANDOFF_REQUIRED,
            category=category,
            reason=f"HTTP {status_code} access/auth gate detected",
            url=url,
            title=title,
            markers=(f"http_{status_code}",),
            user_hint=f"Resolve HTTP {status_code} authentication/access check manually in your browser.",
        )
    haystack = " ".join(
        [
            (url or "").lower(),
            (title or "").lower(),
            (html or "")[:20000].lower(),
            (text or "")[:10000].lower(),
        ]
    )
    for category, reason, markers, hint in _HANDOFF_RULES:
        hits = tuple(m for m in markers if m in haystack)
        if hits:
            return _FallbackHandoffSignal(
                required=True,
                status=STATUS_HUMAN_HANDOFF_REQUIRED,
                category=category,
                reason=reason,
                url=url,
                title=title,
                markers=hits,
                user_hint=hint,
            )
    return _FallbackHandoffSignal(
        required=False,
        status=STATUS_OK,
        category="",
        reason="",
        url=url,
        title=title,
        markers=(),
        user_hint="",
    )


def _inspect_handoff(
    *,
    url: str = "",
    title: str = "",
    html: str = "",
    text: str = "",
    status_code: int | None = None,
) -> Any:
    """Run ``hybrid_dispatch.detect_human_handoff`` when available, else fallback."""
    if status_code in (401, 403, 407):
        return _fallback_detect_human_handoff(
            url=url,
            title=title,
            html=html,
            text=text,
            status_code=status_code,
        )
    _ensure_hybrid_dispatch_extras()
    detector = detect_human_handoff if callable(detect_human_handoff) else _fallback_detect_human_handoff
    try:
        sig = inspect.signature(detector)
        if "status_code" in sig.parameters:
            return detector(url=url, title=title, html=html, text=text, status_code=status_code)
    except (TypeError, ValueError):
        pass
    return detector(url=url, title=title, html=html, text=text)


# ---------------------------------------------------------------------------
# SSRF & Allowlist Validation
# ---------------------------------------------------------------------------


def _normalized_hostname(url: str) -> str:
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return host


def _is_loopback_host(host: str) -> bool:
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return ip.is_loopback
    except ValueError:
        return False


def _check_ip_literal(ip_raw: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_loopback: bool, url: str) -> None:
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ip_raw
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if str(ip).lower() in _CLOUD_METADATA_IPS:
        raise BlockedOriginError(f"Cloud metadata endpoint blocked: {url!r}")
    if isinstance(ip, ipaddress.IPv4Address) and ip in _LINK_LOCAL_V4_NET:
        raise BlockedOriginError(f"Link-local / cloud metadata IP blocked: {url!r}")
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
        raise BlockedOriginError(f"CGNAT private address blocked: {url!r}")
    if ip.is_loopback:
        if not allow_loopback:
            raise BlockedOriginError(f"Loopback address blocked: {url!r}")
        return
    if ip.is_private or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        raise BlockedOriginError(f"Non-public IP address blocked: {url!r}")


def _validate_url_ssrf(
    url: str,
    *,
    allow_public_https: bool,
    allow_public_http: bool,
    allow_loopback: bool,
    explicit_allowed_origins: frozenset[str],
) -> str:
    """Validate *url* against SSRF rules and return its normalized origin."""
    raw = (url or "").strip()
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise BlockedOriginError(f"Unsupported URL scheme blocked: {scheme!r}")

    host = _normalized_hostname(raw)
    if not host:
        raise BlockedOriginError(f"URL missing valid hostname: {url!r}")

    norm_origin = _normalize_origin(raw)

    # Cloud metadata hostnames/IPs are always rejected.
    if host in _CLOUD_METADATA_HOSTS or host in _CLOUD_METADATA_IPS:
        raise BlockedOriginError(f"Cloud metadata host blocked: {url!r}")

    # Explicit origin allowlist permits targeted HTTP or loopback test origins.
    if norm_origin in explicit_allowed_origins:
        return norm_origin

    is_loopback = _is_loopback_host(host)
    if is_loopback:
        if not allow_loopback:
            raise BlockedOriginError(f"Loopback origin blocked: {url!r}")
        return norm_origin

    # Reject raw IP literals in non-public ranges (including IPv4-mapped IPv6).
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        _check_ip_literal(ip_obj, allow_loopback=allow_loopback, url=url)

    if scheme == "http" and not allow_public_http:
        raise BlockedOriginError(f"Public HTTP origin blocked (HTTPS required): {url!r}")
    if scheme == "https" and not allow_public_https:
        raise BlockedOriginError(f"Public HTTPS origin not permitted: {url!r}")
    return norm_origin


def _validate_redirect_hop_ssrf(
    hop_url: str,
    *,
    previous_url: str = "",
    allow_public_https: bool = False,
    allow_public_http: bool = False,
    allow_loopback: bool = False,
    explicit_allowed_origins: frozenset[str] = frozenset(),
    block_https_downgrade: bool = True,
    dns_resolver: Callable[[str], Sequence[str]] | None = None,
    loopback_grant: SignedLoopbackGrant | None = None,
) -> tuple[str, str]:
    """Validate a single redirect hop against SSRF, HTTPS downgrade, and DNS-pinning."""
    raw = (hop_url or "").strip()
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise SsrfBlockedError(f"Unsupported redirect URL scheme blocked: {scheme!r}")

    host = _normalized_hostname(raw)
    if not host:
        raise SsrfBlockedError(f"Redirect URL missing valid hostname: {hop_url!r}")

    if host in _CLOUD_METADATA_HOSTS or host in _CLOUD_METADATA_IPS:
        raise SsrfBlockedError(f"Cloud metadata host blocked on redirect: {hop_url!r}")

    prev_raw = (previous_url or "").strip()
    prev_scheme = (urlparse(prev_raw).scheme or "").lower() if prev_raw else ""
    if block_https_downgrade and prev_scheme == "https" and scheme == "http":
        raise SsrfBlockedError(
            f"HTTPS to HTTP downgrade blocked on redirect: {previous_url!r} -> {hop_url!r}"
        )

    norm_origin = _normalize_origin(raw)
    is_explicit = norm_origin in explicit_allowed_origins
    is_loopback = _is_loopback_host(host)

    try:
        ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address | None = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if not is_explicit:
        if is_loopback:
            if not allow_loopback and loopback_grant is None:
                raise SsrfBlockedError(f"Loopback redirect origin blocked: {hop_url!r}")
        else:
            if ip_obj is not None:
                try:
                    _check_ip_literal(ip_obj, allow_loopback=allow_loopback, url=hop_url)
                except BlockedOriginError as exc:
                    raise SsrfBlockedError(str(exc)) from exc
            if scheme == "http" and not allow_public_http:
                raise BlockedOriginError(
                    f"Public HTTP redirect origin blocked (HTTPS required): {hop_url!r}"
                )
            if scheme == "https" and not allow_public_https:
                raise BlockedOriginError(
                    f"Public HTTPS redirect origin not permitted: {hop_url!r}"
                )

    if is_loopback and loopback_grant is None:
        pinned_ip = str(ip_obj) if ip_obj is not None else "127.0.0.1"
        return norm_origin, pinned_ip

    if dns_resolver is not None or loopback_grant is not None or (not is_explicit and not is_loopback):
        res = validate_headless_browse_url(
            raw,
            loopback_grant=loopback_grant,
            dns_resolver=dns_resolver,
        )
        if isinstance(res, tuple) and len(res) >= 4:
            pinned_ip = str(res[3])
        elif isinstance(res, str):
            pinned_ip = res
        elif hasattr(res, "pinned_ip"):
            pinned_ip = str(res.pinned_ip)
        else:
            pinned_ip = str(ip_obj) if ip_obj is not None else ""
        return norm_origin, pinned_ip

    return norm_origin, (str(ip_obj) if ip_obj is not None else "")


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TabActionStep:
    """Single action step executed inside a CDP tab session."""

    action: str
    target: str = ""
    value: str = ""
    selector: str = ""
    x: float | None = None
    y: float | None = None
    delta_y: float = 300.0
    timeout_s: float = 10.0
    params: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        norm_action = str(self.action or "").strip().lower()
        if norm_action not in SUPPORTED_TAB_ACTIONS:
            raise ValueError(
                f"Unsupported tab action {self.action!r}; "
                f"expected one of {sorted(SUPPORTED_TAB_ACTIONS)}"
            )
        object.__setattr__(self, "action", norm_action)
        object.__setattr__(self, "params", dict(self.params) if self.params else {})

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "target": self.target,
            "value": self.value,
            "selector": self.selector,
            "x": self.x,
            "y": self.y,
            "delta_y": self.delta_y,
            "timeout_s": self.timeout_s,
            "params": dict(self.params),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TabActionStep:
        return cls(
            action=str(data.get("action", "")),
            target=str(data.get("target", "")),
            value=str(data.get("value", "")),
            selector=str(data.get("selector", "")),
            x=float(data["x"]) if data.get("x") is not None else None,
            y=float(data["y"]) if data.get("y") is not None else None,
            delta_y=float(data.get("delta_y", 300.0)),
            timeout_s=float(data.get("timeout_s", 10.0)),
            params=dict(data.get("params") or {}),
        )


@dataclass(frozen=True)
class TabTaskSpec:
    """Declarative specification for one tab in a web swarm batch."""

    tab_id: str
    url: str
    query: str = ""
    steps: tuple[TabActionStep, ...] = ()
    deadline_s: float = DEFAULT_TAB_DEADLINE_S
    capture_screenshot: bool = False
    capture_ax_tree: bool = False
    extract_format: str = "markdown"

    def __post_init__(self) -> None:
        raw_steps = self.steps or ()
        coerced: list[TabActionStep] = []
        for item in raw_steps:
            if isinstance(item, TabActionStep):
                coerced.append(item)
            elif isinstance(item, Mapping):
                coerced.append(TabActionStep.from_dict(item))
            else:
                raise TypeError(
                    f"TabTaskSpec.steps entries must be TabActionStep or Mapping, got {type(item).__name__}"
                )
        object.__setattr__(self, "steps", tuple(coerced))

    def to_dict(self) -> dict[str, Any]:
        return {
            "tab_id": self.tab_id,
            "url": self.url,
            "query": self.query,
            "steps": [step.to_dict() for step in self.steps],
            "deadline_s": self.deadline_s,
            "capture_screenshot": self.capture_screenshot,
            "capture_ax_tree": self.capture_ax_tree,
            "extract_format": self.extract_format,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, index: int = 0) -> TabTaskSpec:
        raw_steps = data.get("steps") or ()
        steps = tuple(
            s if isinstance(s, TabActionStep) else TabActionStep.from_dict(s)
            for s in raw_steps
        )
        tab_id = str(data.get("tab_id") or f"tab-{index + 1}")
        return cls(
            tab_id=tab_id,
            url=str(data.get("url", "")),
            query=str(data.get("query", "")),
            steps=steps,
            deadline_s=float(data.get("deadline_s", DEFAULT_TAB_DEADLINE_S)),
            capture_screenshot=bool(data.get("capture_screenshot", False)),
            capture_ax_tree=bool(data.get("capture_ax_tree", False)),
            extract_format=str(data.get("extract_format", "markdown")),
        )


@dataclass(frozen=True)
class TabTaskResult:
    """Outcome emitted for a single tab task."""

    tab_id: str
    url: str
    final_url: str
    title: str
    status: str
    elapsed_s: float
    steps_completed: int
    extracted_text: str
    fenced_content: str
    extracted_json: Any = None
    ax_node_count: int = 0
    screenshot_bytes_len: int = 0
    screenshot_sha256: str = ""
    jev_distilled: dict[str, Any] | None = None
    handoff: dict[str, Any] | None = None
    error: str | None = None
    tab_preserved_open: bool = False
    target_id: str = ""
    http_status_code: int | None = None
    retry_count: int = 0
    retry_after_s: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tab_id": self.tab_id,
            "url": self.url,
            "final_url": self.final_url,
            "title": self.title,
            "status": self.status,
            "elapsed_s": self.elapsed_s,
            "steps_completed": self.steps_completed,
            "extracted_text": self.extracted_text,
            "fenced_content": self.fenced_content,
            "extracted_json": self.extracted_json,
            "ax_node_count": self.ax_node_count,
            "screenshot_bytes_len": self.screenshot_bytes_len,
            "screenshot_sha256": self.screenshot_sha256,
            "jev_distilled": dict(self.jev_distilled) if isinstance(self.jev_distilled, Mapping) else self.jev_distilled,
            "handoff": dict(self.handoff) if isinstance(self.handoff, Mapping) else self.handoff,
            "error": self.error,
            "tab_preserved_open": self.tab_preserved_open,
            "target_id": self.target_id,
            "http_status_code": self.http_status_code,
            "retry_count": self.retry_count,
            "retry_after_s": self.retry_after_s,
        }


@dataclass(frozen=True)
class WebSwarmReport:
    """Aggregated telemetry and per-tab outcomes for a swarm run."""

    mode: str
    honesty_label: str
    tabs_requested: int
    tabs_succeeded: int
    tabs_handoff_required: int
    tabs_failed: int
    max_tabs: int
    max_per_domain: int
    parallel_elapsed_s: float
    serial_elapsed_s: float
    serial_mode: str
    wall_clock_speedup_x: float
    focus_theft_events: int
    before_hwnd: int | None
    after_hwnd: int | None
    results: tuple[TabTaskResult, ...]
    preserved_handoff_target_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "honesty_label": self.honesty_label,
            "tabs_requested": self.tabs_requested,
            "tabs_succeeded": self.tabs_succeeded,
            "tabs_handoff_required": self.tabs_handoff_required,
            "tabs_failed": self.tabs_failed,
            "max_tabs": self.max_tabs,
            "max_per_domain": self.max_per_domain,
            "parallel_elapsed_s": self.parallel_elapsed_s,
            "serial_elapsed_s": self.serial_elapsed_s,
            "serial_mode": self.serial_mode,
            "wall_clock_speedup_x": self.wall_clock_speedup_x,
            "focus_theft_events": self.focus_theft_events,
            "before_hwnd": self.before_hwnd,
            "after_hwnd": self.after_hwnd,
            "preserved_handoff_target_ids": list(self.preserved_handoff_target_ids),
            "results": [r.to_dict() for r in self.results],
        }


# ---------------------------------------------------------------------------
# Helpers for CDP response parsing
# ---------------------------------------------------------------------------


def _eval_value(resp: Any) -> Any:
    if not isinstance(resp, Mapping):
        return None
    result = resp.get("result")
    if isinstance(result, Mapping):
        inner = result.get("result")
        if isinstance(inner, Mapping) and "value" in inner:
            return inner.get("value")
        if "value" in result:
            return result.get("value")
    return None


def _build_snapshot_js() -> str:
    return (
        "(() => ({"
        "url: String(window.location ? window.location.href : ''),"
        "title: String(document.title || ''),"
        "text: String(document.body ? (document.body.innerText || document.body.textContent || '') : ''),"
        "html: String(document.documentElement ? document.documentElement.outerHTML.slice(0, 60000) : '')"
        "}))()"
    )


def _build_extract_js(fmt: str) -> str:
    clean_fmt = (fmt or "markdown").strip().lower()
    if clean_fmt == "dom":
        return "(() => String(document.documentElement ? document.documentElement.outerHTML : ''))()"
    if clean_fmt == "json":
        return (
            "(() => {"
            "const headings = Array.from(document.querySelectorAll('h1,h2,h3')).slice(0, 40)"
            ".map(h => (h.innerText || h.textContent || '').trim()).filter(Boolean);"
            "const links = Array.from(document.querySelectorAll('a[href]')).slice(0, 40)"
            ".map(a => ({text: (a.innerText || a.textContent || '').trim(), href: a.href}));"
            "const text = String(document.body ? (document.body.innerText || document.body.textContent || '') : '');"
            "return {url: String(location.href || ''), title: String(document.title || ''), headings, links, text: text.slice(0, 20000)};"
            "})()"
        )
    if clean_fmt == "text":
        return "(() => String(document.body ? (document.body.innerText || document.body.textContent || '') : ''))()"
    # markdown
    return (
        "(() => {"
        "const title = String(document.title || '').trim();"
        "const parts = [];"
        "if (title) parts.push('# ' + title);"
        "const nodes = document.querySelectorAll('h1,h2,h3,p,li,pre');"
        "for (const n of nodes) {"
        "const t = (n.innerText || n.textContent || '').replace(/\\s+/g, ' ').trim();"
        "if (!t) continue;"
        "const tag = n.tagName.toLowerCase();"
        "if (tag === 'h1') parts.push('# ' + t);"
        "else if (tag === 'h2') parts.push('## ' + t);"
        "else if (tag === 'h3') parts.push('### ' + t);"
        "else if (tag === 'li') parts.push('- ' + t);"
        "else parts.push(t);"
        "if (parts.length >= 200) break;"
        "}"
        "if (parts.length <= 1) {"
        "const body = String(document.body ? (document.body.innerText || document.body.textContent || '') : '').trim();"
        "if (body) parts.push(body);"
        "}"
        "return parts.join('\\n\\n');"
        "})()"
    )


def _build_resolve_element_js(selector: str, target: str) -> str:
    return f"""
(() => {{
  const sel = {json.dumps(selector)};
  const target = {json.dumps(target)};
  let el = null;
  if (sel) {{
    el = document.querySelector(sel);
  }} else if (target) {{
    const idx = target.indexOf(':');
    const role = idx >= 0 ? target.slice(0, idx).trim().toLowerCase() : '';
    const name = (idx >= 0 ? target.slice(idx + 1) : target).trim().toLowerCase();
    const candidates = role
      ? Array.from(document.querySelectorAll(`[role="${{role}}"], ${{role}}`))
      : Array.from(document.querySelectorAll('button, a, input, textarea, select, [role="button"], [role="link"], [role="textbox"]'));
    el = candidates.find((cand) => {{
      const aria = (cand.getAttribute('aria-label') || '').trim().toLowerCase();
      const txt = (cand.innerText || cand.textContent || cand.value || '').replace(/\\s+/g, ' ').trim().toLowerCase();
      return !name || aria === name || txt === name || txt.includes(name);
    }}) || null;
  }}
  if (!el) return {{ ok: false, error: 'element not found' }};
  if (typeof el.scrollIntoView === 'function') el.scrollIntoView({{ block: 'center', inline: 'center' }});
  if (typeof el.focus === 'function') el.focus();
  const rect = el.getBoundingClientRect();
  return {{
    ok: rect.width > 0 && rect.height > 0,
    x: rect.left + rect.width / 2,
    y: rect.top + rect.height / 2,
    width: rect.width,
    height: rect.height,
  }};
}})()
"""


# ---------------------------------------------------------------------------
# WebSwarmOrchestrator
# ---------------------------------------------------------------------------


class WebSwarmOrchestrator:
    """Orchestrates parallel CDP tab execution over a single flattened WebSocket."""

    def __init__(
        self,
        *,
        max_tabs: int | None = DEFAULT_SWARM_TABS,
        max_per_domain: int = DEFAULT_MAX_PER_DOMAIN,
        browser_mode: str = "persistent_profile",
        allow_live_browser_attach: bool = False,
        cdp_port: int | None = None,
        cdp_url: str | None = None,
        profile_dir: Path | str | None = None,
        visible: bool = False,
        offscreen: bool = True,
        allow_public_https: bool = False,
        allow_public_http: bool = False,
        allow_loopback: bool = False,
        allowed_origins: Sequence[str] = (),
        allowlist: TargetAllowlist | None = None,
        transport: CDPTransport | None = None,
        browser_ws_url: str | None = None,
        vision_pyramid: Any | None = None,
        jev_distiller: Callable[..., dict[str, Any]] | None = None,
        jev_live: bool = False,
        focus_probe: Callable[[], int | None] | None = None,
        owned_pids: Sequence[int] | None = None,
        default_deadline_s: float = DEFAULT_TAB_DEADLINE_S,
        preserve_handoff_tabs: bool = True,
        ax_tree_depth: int = DEFAULT_AX_TREE_DEPTH,
        screenshot_format: str = DEFAULT_SCREENSHOT_FORMAT,
        screenshot_quality: int = DEFAULT_SCREENSHOT_QUALITY,
        max_429_retries: int = DEFAULT_MAX_429_RETRIES,
        domain_min_intervals_s: Mapping[str, float] | None = None,
        min_free_ram_mb: int = DEFAULT_MIN_FREE_RAM_MB,
        est_ram_per_tab_mb: int = DEFAULT_EST_RAM_PER_TAB_MB,
        memory_probe: Callable[[], int | None] | None = None,
        memory_backpressure_poll_s: float = DEFAULT_MEMORY_BACKPRESSURE_POLL_S,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
        clock_fn: Callable[[], float] | None = None,
        jitter_fn: Callable[[float], float] | None = None,
    ) -> None:
        if max_tabs is not None:
            parsed_max = int(max_tabs)
            if parsed_max < MIN_SWARM_TABS:
                raise ValueError(f"max_tabs must be >= {MIN_SWARM_TABS} or None, got {max_tabs!r}")
            self.max_tabs: int | None = parsed_max
        else:
            self.max_tabs = None
        self.max_per_domain = max(1, int(max_per_domain))
        self.browser_mode = str(browser_mode or "persistent_profile").strip().lower()
        self.allow_live_browser_attach = bool(allow_live_browser_attach)
        self.cdp_port = cdp_port
        self.cdp_url = cdp_url
        self.profile_dir = Path(profile_dir) if profile_dir is not None else None
        self.visible = bool(visible)
        self.offscreen = bool(offscreen)
        self.allow_public_https = bool(allow_public_https)
        self.allow_public_http = bool(allow_public_http)
        self.allow_loopback = bool(allow_loopback)
        self._explicit_allowed_origins: frozenset[str] = frozenset(
            norm for item in allowed_origins if (norm := _normalize_origin(item))
        )
        self.transport = transport
        self.browser_ws_url = browser_ws_url
        self.vision_pyramid = vision_pyramid
        self.jev_distiller = jev_distiller
        self.jev_live = bool(jev_live)
        self.focus_probe = focus_probe if focus_probe is not None else get_foreground_window
        self.owned_pids = tuple(int(p) for p in owned_pids) if owned_pids is not None else None
        self.default_deadline_s = max(0.1, float(default_deadline_s))
        self.preserve_handoff_tabs = bool(preserve_handoff_tabs)
        self.ax_tree_depth = max(1, int(ax_tree_depth))
        self.screenshot_format = str(screenshot_format or DEFAULT_SCREENSHOT_FORMAT).strip().lower()
        self.screenshot_quality = int(screenshot_quality)
        self.max_429_retries = max(0, int(max_429_retries))
        self.min_free_ram_mb = max(0, int(min_free_ram_mb))
        self.est_ram_per_tab_mb = max(1, int(est_ram_per_tab_mb))
        self.memory_probe = memory_probe if memory_probe is not None else _get_os_free_ram_mb
        self.memory_backpressure_poll_s = max(0.001, float(memory_backpressure_poll_s))
        self._sleep_fn: Callable[[float], Awaitable[None]] = sleep_fn if sleep_fn is not None else asyncio.sleep
        self._clock_fn: Callable[[], float] = clock_fn if clock_fn is not None else time.monotonic
        self._jitter_fn: Callable[[float], float] = (
            jitter_fn if jitter_fn is not None else (lambda span: random.uniform(0.0, max(0.0, span)))
        )
        self._rate_limiter = DomainRateLimiter(
            domain_min_intervals_s,
            clock_fn=self._clock_fn,
            sleep_fn=self._sleep_fn,
        )
        self._net_responses: dict[str, dict[str, Any]] = {}

        self._cmd_ids = itertools.count(100000)

        init_params = inspect.signature(TargetAllowlist.__init__).parameters
        self._allowlist_supports_ssrf = "allow_public_https" in init_params
        if allowlist is not None:
            self._allowlist = allowlist
            self._using_internal_allowlist = False
        elif self._allowlist_supports_ssrf:
            self._allowlist = TargetAllowlist(
                allowed_origins=allowed_origins,
                allow_public_https=self.allow_public_https,
                allow_public_http=self.allow_public_http,
                allow_loopback=self.allow_loopback,
            )
            self._using_internal_allowlist = True
        else:
            self._allowlist = TargetAllowlist(
                allowed_origins=allowed_origins,
                allow_all_origins=(
                    self.allow_public_https or self.allow_public_http or self.allow_loopback
                ),
            )
            self._using_internal_allowlist = True

    def _resolve_effective_max_tabs(self, requested_max_tabs: int | None, task_count: int) -> int:
        """Honor explicit positive ``max_tabs`` verbatim; otherwise adapt to live OS free RAM."""
        if requested_max_tabs is not None:
            parsed = int(requested_max_tabs)
            if parsed < MIN_SWARM_TABS:
                _emit_cul_decision_effect(
                    action="resolve_effective_max_tabs",
                    consumer_id="fractalpus.cul.web_swarm.WebSwarmOrchestrator._run_tasks_with_max_tabs",
                    activation_mechanism="WebSwarmOrchestrator._resolve_effective_max_tabs",
                    before=f"requested={requested_max_tabs},tasks={task_count}",
                    after=f"invalid_max_tabs:{requested_max_tabs}",
                    receipt_id=f"max-tabs:invalid:{requested_max_tabs}:{task_count}",
                    effective=False,
                    detail={"requested": requested_max_tabs, "task_count": task_count},
                )
                raise ValueError(
                    f"max_tabs must be >= {MIN_SWARM_TABS} or None, got {requested_max_tabs!r}"
                )
            resolved = parsed
            _emit_cul_decision_effect(
                action="resolve_effective_max_tabs",
                consumer_id="fractalpus.cul.web_swarm.WebSwarmOrchestrator._run_tasks_with_max_tabs",
                activation_mechanism="WebSwarmOrchestrator._resolve_effective_max_tabs",
                before=f"requested={requested_max_tabs},tasks={task_count}",
                after=f"resolved={resolved}",
                receipt_id=f"max-tabs:{requested_max_tabs}:{resolved}:{task_count}",
                effective=True,
                detail={"requested": requested_max_tabs, "resolved": resolved, "task_count": task_count},
            )
            return resolved

        free_mb: int | None = None
        try:
            probe_val = self.memory_probe()
            if probe_val is not None:
                free_mb = int(probe_val)
        except Exception:
            free_mb = None

        if free_mb is None:
            resolved = max(1, task_count)
        elif free_mb <= self.min_free_ram_mb:
            resolved = 1
        else:
            ram_budget_tabs = max(1, (free_mb - self.min_free_ram_mb) // self.est_ram_per_tab_mb)
            resolved = ram_budget_tabs if task_count <= 0 else max(1, min(task_count, ram_budget_tabs))

        _emit_cul_decision_effect(
            action="resolve_effective_max_tabs",
            consumer_id="fractalpus.cul.web_swarm.WebSwarmOrchestrator._run_tasks_with_max_tabs",
            activation_mechanism="WebSwarmOrchestrator._resolve_effective_max_tabs",
            before=f"requested={requested_max_tabs},tasks={task_count}",
            after=f"resolved={resolved}",
            receipt_id=f"max-tabs:auto:{resolved}:{task_count}",
            effective=True,
            detail={"requested": requested_max_tabs, "resolved": resolved, "task_count": task_count},
        )
        return resolved

    def _handle_cdp_event(self, event: Mapping[str, Any]) -> None:
        if not isinstance(event, Mapping):
            return
        method = event.get("method")
        session_id = str(event.get("sessionId") or "")
        params = event.get("params") or {}
        if not session_id or not isinstance(params, Mapping):
            return
        if method == "Network.requestWillBeSent":
            redirect_resp = params.get("redirectResponse")
            if isinstance(redirect_resp, Mapping):
                redirect_from = str(redirect_resp.get("url") or "")
                req = params.get("request")
                redirect_to = str(req.get("url") or "") if isinstance(req, Mapping) else ""
                if redirect_to:
                    try:
                        _validate_redirect_hop_ssrf(
                            redirect_to,
                            previous_url=redirect_from,
                            allow_public_https=self.allow_public_https,
                            allow_public_http=self.allow_public_http,
                            allow_loopback=self.allow_loopback,
                            explicit_allowed_origins=self._explicit_allowed_origins,
                        )
                    except BlockedOriginError as exc:
                        self._net_responses.setdefault(session_id, {})["ssrf_error"] = str(exc)
            return
        if method != "Network.responseReceived":
            return
        if params.get("type") not in (None, "Document"):
            return
        resp = params.get("response") or {}
        if not isinstance(resp, Mapping):
            return
        raw_status = resp.get("status")
        status_int: int | None = None
        if isinstance(raw_status, (int, float)) and not isinstance(raw_status, bool):
            status_int = int(raw_status)
        retry_after_raw = _extract_header_ci(resp.get("headers"), "retry-after")
        resp_url = str(resp.get("url") or "")
        existing = self._net_responses.get(session_id)
        ssrf_error = existing.get("ssrf_error") if isinstance(existing, Mapping) else None
        if status_int in (301, 302, 303, 307, 308):
            loc = _extract_header_ci(resp.get("headers"), "location")
            if loc:
                target_url = urljoin(resp_url, loc) if resp_url else loc
                try:
                    _validate_redirect_hop_ssrf(
                        target_url,
                        previous_url=resp_url,
                        allow_public_https=self.allow_public_https,
                        allow_public_http=self.allow_public_http,
                        allow_loopback=self.allow_loopback,
                        explicit_allowed_origins=self._explicit_allowed_origins,
                    )
                except BlockedOriginError as exc:
                    ssrf_error = str(exc)
        entry: dict[str, Any] = {
            "status_code": status_int,
            "retry_after_raw": retry_after_raw,
            "url": resp_url,
        }
        if ssrf_error:
            entry["ssrf_error"] = ssrf_error
        self._net_responses[session_id] = entry

    def _extract_nav_http_meta(
        self,
        session_id: str,
        nav_resp: Any,
    ) -> tuple[int | None, str | None]:
        status_code: int | None = None
        retry_after_raw: str | None = None

        net_info = self._net_responses.get(session_id)
        if isinstance(net_info, Mapping):
            if isinstance(net_info.get("status_code"), int):
                status_code = int(net_info["status_code"])
            if net_info.get("retry_after_raw") is not None:
                retry_after_raw = str(net_info["retry_after_raw"])

        if isinstance(nav_resp, Mapping):
            result = nav_resp.get("result")
            if isinstance(result, Mapping):
                for key in ("httpStatus", "statusCode", "status"):
                    raw_st = result.get(key)
                    if status_code is None and isinstance(raw_st, (int, float)) and not isinstance(raw_st, bool):
                        status_code = int(raw_st)
                if retry_after_raw is None:
                    if result.get("retryAfter") is not None:
                        retry_after_raw = str(result.get("retryAfter")).strip()
                    else:
                        retry_after_raw = _extract_header_ci(result.get("headers"), "retry-after")
        return status_code, retry_after_raw

    async def _probe_navigation_status_fallback(
        self,
        manager: CDPChannelManager,
        session_id: str,
        *,
        timeout: float = 2.0,
    ) -> int | None:
        try:
            resp = await manager.send_command(
                session_id,
                "Runtime.evaluate",
                {
                    "expression": "performance.getEntriesByType('navigation')[0]?.responseStatus ?? null",
                    "returnByValue": True,
                },
                timeout=max(0.5, min(2.0, timeout)),
            )
            val = _eval_value(resp)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and int(val) > 0:
                return int(val)
        except Exception:
            return None
        return None

    def _next_cmd_id(self) -> int:
        return next(self._cmd_ids)

    def _check_url_allowed(self, url: str) -> str:
        """Validate URL SSRF rules and allowlist; return normalized origin."""
        host = _normalized_hostname(url)
        try:
            if self._using_internal_allowlist or not self._allowlist_supports_ssrf:
                origin = _validate_url_ssrf(
                    url,
                    allow_public_https=self.allow_public_https,
                    allow_public_http=self.allow_public_http,
                    allow_loopback=self.allow_loopback,
                    explicit_allowed_origins=self._explicit_allowed_origins,
                )
            else:
                origin = _normalize_origin(url)
                if not origin:
                    raise BlockedOriginError(f"Invalid URL origin: {url!r}")
            if self._allowlist.allowed_target_ids is None:
                self._allowlist.check_target("pending_tab", origin)
        except (BlockedOriginError, PermissionDeniedError) as exc:
            _emit_cul_decision_effect(
                action="check_url_allowed",
                consumer_id="fractalpus.cul.web_swarm.WebSwarmOrchestrator._execute_tab_task",
                activation_mechanism="WebSwarmOrchestrator._check_url_allowed",
                before=f"unchecked:{host or 'invalid'}",
                after=f"blocked:{type(exc).__name__}",
                receipt_id=f"url-check:blocked:{host or 'invalid'}:{type(exc).__name__}",
                effective=False,
                crash_count=1,
                detail={"host": host, "error_type": type(exc).__name__},
            )
            raise
        _emit_cul_decision_effect(
            action="check_url_allowed",
            consumer_id="fractalpus.cul.web_swarm.WebSwarmOrchestrator._execute_tab_task",
            activation_mechanism="WebSwarmOrchestrator._check_url_allowed",
            before=f"unchecked:{host or 'invalid'}",
            after=f"allowed:{origin}",
            receipt_id=f"url-check:allowed:{origin}",
            effective=True,
            detail={"origin": origin, "host": host},
        )
        return origin

    def validate_redirect_chain(
        self,
        urls: Sequence[str],
        *,
        dns_resolver: Callable[[str], Sequence[str]] | None = None,
        loopback_grant: SignedLoopbackGrant | None = None,
        block_https_downgrade: bool = True,
    ) -> list[tuple[str, str]]:
        """Validate a sequence of redirect hop URLs against SSRF, downgrade, and DNS-pinning."""
        results: list[tuple[str, str]] = []
        failed_idx = -1
        try:
            for idx, hop_url in enumerate(urls):
                failed_idx = idx
                prev_url = urls[idx - 1] if idx > 0 else ""
                results.append(
                    _validate_redirect_hop_ssrf(
                        hop_url,
                        previous_url=prev_url,
                        allow_public_https=self.allow_public_https,
                        allow_public_http=self.allow_public_http,
                        allow_loopback=self.allow_loopback,
                        explicit_allowed_origins=self._explicit_allowed_origins,
                        block_https_downgrade=block_https_downgrade,
                        dns_resolver=dns_resolver,
                        loopback_grant=loopback_grant,
                    )
                )
        except (BlockedOriginError, SsrfBlockedError) as exc:
            _emit_cul_decision_effect(
                action="validate_redirect_chain",
                consumer_id="fractalpus.cul.web_swarm.WebSwarmOrchestrator.validate_redirect_chain",
                activation_mechanism="WebSwarmOrchestrator.validate_redirect_chain",
                before=f"hops={len(urls)}:unvalidated",
                after=f"blocked:hop={failed_idx}:{type(exc).__name__}",
                receipt_id=f"redirect-chain:blocked:{len(urls)}:{failed_idx}",
                effective=False,
                crash_count=1,
                detail={"hops": len(urls), "failed_hop": failed_idx, "error_type": type(exc).__name__},
            )
            raise
        _emit_cul_decision_effect(
            action="validate_redirect_chain",
            consumer_id="fractalpus.cul.web_swarm.WebSwarmOrchestrator.validate_redirect_chain",
            activation_mechanism="WebSwarmOrchestrator.validate_redirect_chain",
            before=f"hops={len(urls)}:unvalidated",
            after=f"validated={len(results)}",
            receipt_id=f"redirect-chain:ok:{len(results)}",
            effective=True,
            detail={"hops": len(urls), "validated": len(results)},
        )
        return results

    def _distill_with_jev(
        self,
        *,
        final_url: str,
        title: str,
        extracted_text: str,
        query: str,
        jev_live: bool | None = None,
    ) -> dict[str, Any] | None:
        """Optionally compress extracted content via Jev System-1 capsule distillation."""
        effective_jev_live = self.jev_live if jev_live is None else bool(jev_live)
        capsule = {"url": final_url, "title": title, "text": extracted_text}
        effective_query = query or title or final_url
        t0 = time.perf_counter_ns()
        if self.jev_distiller is not None:
            raw = self.jev_distiller(capsule, effective_query)
            latency_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
            out = dict(raw) if isinstance(raw, Mapping) else {"result": raw}
            raw_chars = int(out.get("raw_chars", len(extracted_text)))
            snippet = str(out.get("snippet", extracted_text[:240]))
            capsule_chars = int(out.get("capsule_chars", len(snippet)))
            reduction_pct = (
                round(max(0.0, min(100.0, (1.0 - capsule_chars / raw_chars) * 100.0)), 2)
                if raw_chars > 0
                else 0.0
            )
            out.setdefault("latency_ms", latency_ms)
            out.setdefault("category", "relevant")
            out.setdefault("score", 0.5)
            out.setdefault("snippet", snippet)
            out.setdefault("raw_chars", raw_chars)
            out.setdefault("capsule_chars", capsule_chars)
            out.setdefault("reduction_pct", reduction_pct)
            return out

        classify_fn = _load_jev_classify_capsule()
        if classify_fn is None:
            return None
        res = classify_fn(capsule, effective_query, live=bool(effective_jev_live))
        latency_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
        raw_chars = int(res.get("raw_chars", len(extracted_text)))
        capsule_chars = int(res.get("capsule_chars", 0))
        reduction_pct = (
            round(max(0.0, min(100.0, (1.0 - capsule_chars / raw_chars) * 100.0)), 2)
            if raw_chars > 0
            else 0.0
        )
        return {
            "latency_ms": latency_ms,
            "category": str(res.get("category", "relevant")),
            "score": float(res.get("score", 0.0)),
            "snippet": str(res.get("snippet", "")),
            "raw_chars": raw_chars,
            "capsule_chars": capsule_chars,
            "reduction_pct": reduction_pct,
        }

    async def _send_browser_command(
        self,
        transport: CDPTransport,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self._next_cmd_id(),
            "method": method,
            "params": dict(params or {}),
        }
        response = await asyncio.wait_for(transport.send(payload), timeout=timeout)
        if isinstance(response, Mapping) and "error" in response:
            raise BridgeError(f"Browser CDP {method} failed: {response['error']}")
        return dict(response) if isinstance(response, Mapping) else {}

    async def _open_tab_session(
        self,
        transport: CDPTransport,
        manager: CDPChannelManager,
        origin: str,
        url: str,
        *,
        timeout: float = 10.0,
    ) -> tuple[str, CDPTabSession | None]:
        """Create a background tab and attach a flattened CDP session."""
        create_resp = await self._send_browser_command(
            transport,
            "Target.createTarget",
            {"url": "about:blank", "background": True},
            timeout=timeout,
        )
        target_id = str((create_resp.get("result") or {}).get("targetId") or "").strip()
        if not target_id:
            raise BridgeError("Target.createTarget returned empty targetId")

        try:
            attach_resp = await self._send_browser_command(
                transport,
                "Target.attachToTarget",
                {"targetId": target_id, "flatten": True},
                timeout=timeout,
            )
            session_id = str((attach_resp.get("result") or {}).get("sessionId") or "").strip()
            if not session_id:
                raise BridgeError("Target.attachToTarget returned empty sessionId")
            session = manager.register_tab(target_id, session_id, origin, url=url)
            try:
                await manager.send_command(
                    session_id,
                    "Emulation.setFocusEmulationEnabled",
                    {"enabled": True},
                    timeout=min(timeout, 3.0),
                )
            except Exception as exc:
                logger.debug(
                    "Emulation.setFocusEmulationEnabled unavailable for %s: %s",
                    session_id,
                    exc,
                )
            return target_id, session
        except Exception:
            await self._close_target_best_effort(transport, target_id)
            raise

    async def _wait_for_ready_state(
        self,
        manager: CDPChannelManager,
        session_id: str,
        *,
        timeout: float = 5.0,
    ) -> None:
        """Best-effort wait until ``document.readyState`` reaches ``complete``."""
        deadline = time.monotonic() + max(0.1, min(timeout, 5.0))
        while time.monotonic() < deadline:
            try:
                resp = await manager.send_command(
                    session_id,
                    "Runtime.evaluate",
                    {"expression": "document.readyState", "returnByValue": True},
                    timeout=max(0.1, min(2.0, deadline - time.monotonic())),
                )
                ready = _eval_value(resp)
            except Exception:
                return
            if not isinstance(ready, str) or ready == "complete":
                return
            await asyncio.sleep(0.05)

    async def _capture_screenshot_no_focus_stall(
        self,
        manager: CDPChannelManager,
        session_id: str,
        *,
        fmt: str | None = None,
        quality: int | None = None,
        timeout: float = 10.0,
    ) -> bytes:
        """Capture screenshot without stalling Chromium under focus emulation."""
        eff_fmt = str(self.screenshot_format if fmt is None else fmt).strip().lower()
        eff_quality = self.screenshot_quality if quality is None else int(quality)
        try:
            await manager.send_command(
                session_id,
                "Emulation.setFocusEmulationEnabled",
                {"enabled": False},
                timeout=min(timeout, 3.0),
            )
        except Exception as exc:
            logger.debug(
                "Disabling focus emulation before screenshot failed for %s: %s",
                session_id,
                exc,
            )
        try:
            shot_params: dict[str, Any] = {"format": eff_fmt}
            if eff_fmt != "png":
                shot_params["quality"] = int(eff_quality)
            shot_resp = await manager.send_command(
                session_id,
                "Page.captureScreenshot",
                shot_params,
                timeout=timeout,
            )
            data_b64 = str((shot_resp.get("result") or {}).get("data") or "")
            return base64.b64decode(data_b64) if data_b64 else b""
        finally:
            try:
                await manager.send_command(
                    session_id,
                    "Emulation.setFocusEmulationEnabled",
                    {"enabled": True},
                    timeout=min(timeout, 3.0),
                )
            except Exception as exc:
                logger.debug(
                    "Restoring focus emulation after screenshot failed for %s: %s",
                    session_id,
                    exc,
                )

    async def _close_target_best_effort(self, transport: CDPTransport, target_id: str) -> None:
        if not target_id:
            return
        try:
            await self._send_browser_command(
                transport,
                "Target.closeTarget",
                {"targetId": target_id},
                timeout=5.0,
            )
        except Exception as exc:
            logger.debug("Fallback Target.closeTarget failed for %s: %s", target_id, exc)

    async def _take_snapshot(
        self,
        manager: CDPChannelManager,
        session_id: str,
        *,
        timeout: float = 8.0,
    ) -> dict[str, str]:
        resp = await manager.send_command(
            session_id,
            "Runtime.evaluate",
            {"expression": _build_snapshot_js(), "returnByValue": True},
            timeout=timeout,
        )
        val = _eval_value(resp)
        if not isinstance(val, Mapping):
            return {"url": "", "title": "", "text": "", "html": ""}
        return {
            "url": str(val.get("url") or ""),
            "title": str(val.get("title") or ""),
            "text": str(val.get("text") or ""),
            "html": str(val.get("html") or ""),
        }

    def _make_handoff_result(
        self,
        *,
        task: TabTaskSpec,
        final_url: str,
        title: str,
        extracted_text: str,
        elapsed_s: float,
        steps_completed: int,
        handoff_signal: Any,
        extracted_json: Any = None,
        ax_node_count: int = 0,
        screenshot_bytes_len: int = 0,
        screenshot_sha256: str = "",
        tab_preserved_open: bool = False,
        target_id: str = "",
        http_status_code: int | None = None,
        retry_count: int = 0,
        retry_after_s: float | None = None,
    ) -> TabTaskResult:
        handoff_dict = (
            handoff_signal.to_dict()
            if hasattr(handoff_signal, "to_dict")
            else dict(handoff_signal)
            if isinstance(handoff_signal, Mapping)
            else {"required": True, "status": STATUS_HUMAN_HANDOFF_REQUIRED}
        )
        fenced = fence_untrusted_web_content(extracted_text, url=final_url, title=title)
        return TabTaskResult(
            tab_id=task.tab_id,
            url=task.url,
            final_url=final_url,
            title=title,
            status=STATUS_HUMAN_HANDOFF_REQUIRED,
            elapsed_s=round(elapsed_s, 4),
            steps_completed=steps_completed,
            extracted_text=extracted_text,
            fenced_content=fenced,
            extracted_json=extracted_json,
            ax_node_count=ax_node_count,
            screenshot_bytes_len=screenshot_bytes_len,
            screenshot_sha256=screenshot_sha256,
            jev_distilled=None,
            handoff=handoff_dict,
            error=str(handoff_dict.get("reason") or "human handoff required"),
            tab_preserved_open=tab_preserved_open,
            target_id=target_id,
            http_status_code=http_status_code,
            retry_count=retry_count,
            retry_after_s=retry_after_s,
        )

    async def _navigate_with_policy(
        self,
        manager: CDPChannelManager,
        session_id: str,
        nav_url: str,
        *,
        timeout: float,
        tab_deadline_at: float,
    ) -> tuple[int | None, int, float | None]:
        """Navigate with domain rate limiting and HTTP 429 Retry-After backoff+jitter."""
        host = _normalized_hostname(nav_url)
        retry_count = 0
        last_retry_after_s: float | None = None
        last_status: int | None = None

        while True:
            await self._rate_limiter.wait_turn(host)
            self._net_responses.pop(session_id, None)
            remaining = max(0.5, tab_deadline_at - float(self._clock_fn()))
            nav_resp = await manager.send_command(
                session_id,
                "Page.navigate",
                {"url": nav_url},
                timeout=min(timeout, remaining),
            )
            net_info = self._net_responses.get(session_id)
            if isinstance(net_info, Mapping) and net_info.get("ssrf_error"):
                raise SsrfBlockedError(str(net_info["ssrf_error"]))
            status_code, retry_after_raw = self._extract_nav_http_meta(session_id, nav_resp)
            if status_code is None:
                status_code = await self._probe_navigation_status_fallback(
                    manager,
                    session_id,
                    timeout=min(timeout, 2.0),
                )
            last_status = status_code
            if status_code != 429:
                return last_status, retry_count, last_retry_after_s

            parsed_ra = _parse_retry_after_seconds(retry_after_raw)
            last_retry_after_s = parsed_ra
            if retry_count >= self.max_429_retries:
                return 429, retry_count, last_retry_after_s

            exp_backoff = DEFAULT_RETRY_BASE_BACKOFF_S * (2 ** retry_count)
            base_delay = max(parsed_ra if parsed_ra is not None else 0.0, exp_backoff)
            jitter = max(0.0, float(self._jitter_fn(min(0.5, max(0.05, base_delay * 0.25)))))
            delay = base_delay + jitter
            remaining_after = tab_deadline_at - float(self._clock_fn())
            if remaining_after <= 0.0 or delay > remaining_after:
                return 429, retry_count, last_retry_after_s
            retry_count += 1
            await self._sleep_fn(delay)

    async def _run_single_tab_inner(
        self,
        task: TabTaskSpec,
        *,
        transport: CDPTransport,
        manager: CDPChannelManager,
        jev_distill: bool,
        jev_live: bool | None,
        start_ns: int,
        swarm_target_ids: set[str] | None,
        preserved_handoff_target_ids: set[str] | None = None,
    ) -> TabTaskResult:
        origin = self._check_url_allowed(task.url)
        target_id = ""
        session: CDPTabSession | None = None
        steps_completed = 0
        final_url = task.url
        title = ""
        extracted_text = ""
        extracted_json: Any = None
        ax_node_count = 0
        screenshot_bytes_len = 0
        screenshot_sha256 = ""
        preserve_open = False
        http_status_code: int | None = None
        retry_count = 0
        retry_after_s: float | None = None
        deadline_s = max(1.0, float(task.deadline_s or self.default_deadline_s))
        tab_deadline_at = float(self._clock_fn()) + deadline_s
        step_timeout = min(10.0, deadline_s)

        try:
            target_id, session = await self._open_tab_session(
                transport,
                manager,
                origin,
                task.url,
                timeout=step_timeout,
            )
            if swarm_target_ids is not None and target_id:
                swarm_target_ids.add(target_id)
            assert session is not None
            session_id = session.session_id

            # Best-effort Network.enable so HTTP 401/403/407/429 & Retry-After events arrive.
            try:
                await manager.send_command(
                    session_id,
                    "Network.enable",
                    {},
                    timeout=min(step_timeout, 2.0),
                )
            except Exception:
                pass

            # Initial navigation with rate limiting + HTTP 429 retry
            http_status_code, retry_count, retry_after_s = await self._navigate_with_policy(
                manager,
                session_id,
                task.url,
                timeout=step_timeout,
                tab_deadline_at=tab_deadline_at,
            )
            if http_status_code == 429:
                return TabTaskResult(
                    tab_id=task.tab_id,
                    url=task.url,
                    final_url=final_url,
                    title=title,
                    status=STATUS_ERROR,
                    elapsed_s=round((time.perf_counter_ns() - start_ns) / 1e9, 4),
                    steps_completed=steps_completed,
                    extracted_text=extracted_text,
                    fenced_content=fence_untrusted_web_content(extracted_text, url=final_url, title=title),
                    error=f"HTTP 429 Too Many Requests after {retry_count} retries",
                    target_id=target_id,
                    http_status_code=429,
                    retry_count=retry_count,
                    retry_after_s=retry_after_s,
                )

            await self._wait_for_ready_state(manager, session_id, timeout=step_timeout)
            snap = await self._take_snapshot(manager, session_id, timeout=step_timeout)
            final_url = snap["url"] or task.url
            if final_url and final_url != task.url and final_url != "about:blank":
                _validate_redirect_hop_ssrf(
                    final_url,
                    previous_url=task.url,
                    allow_public_https=self.allow_public_https,
                    allow_public_http=self.allow_public_http,
                    allow_loopback=self.allow_loopback,
                    explicit_allowed_origins=self._explicit_allowed_origins,
                )
            title = snap["title"]
            extracted_text = snap["text"]

            handoff = _inspect_handoff(
                url=final_url,
                title=title,
                html=snap["html"],
                text=extracted_text,
                status_code=http_status_code,
            )
            if getattr(handoff, "required", False):
                preserve_open = bool(self.preserve_handoff_tabs)
                if preserve_open and preserved_handoff_target_ids is not None and target_id:
                    preserved_handoff_target_ids.add(target_id)
                return self._make_handoff_result(
                    task=task,
                    final_url=final_url,
                    title=title,
                    extracted_text=extracted_text,
                    elapsed_s=(time.perf_counter_ns() - start_ns) / 1e9,
                    steps_completed=steps_completed,
                    handoff_signal=handoff,
                    tab_preserved_open=preserve_open,
                    target_id=target_id,
                    http_status_code=http_status_code,
                    retry_count=retry_count,
                    retry_after_s=retry_after_s,
                )

            _ensure_hybrid_dispatch_extras()
            grounder: Any = None

            # Multi-step execution loop
            for step in task.steps:
                s_timeout = max(0.5, float(step.timeout_s))
                action = step.action

                if action == "navigate":
                    nav_url = step.value or step.target or task.url
                    nav_origin = self._check_url_allowed(nav_url)
                    # Re-register session origin when navigating to a newly validated origin.
                    if nav_origin != session.origin:
                        session = manager.register_tab(
                            target_id,
                            session_id,
                            nav_origin,
                            title=title,
                            url=nav_url,
                        )
                    nav_status, nav_retries, nav_ra = await self._navigate_with_policy(
                        manager,
                        session_id,
                        nav_url,
                        timeout=s_timeout,
                        tab_deadline_at=tab_deadline_at,
                    )
                    http_status_code = nav_status
                    retry_count += nav_retries
                    if nav_ra is not None:
                        retry_after_s = nav_ra
                    if nav_status == 429:
                        return TabTaskResult(
                            tab_id=task.tab_id,
                            url=task.url,
                            final_url=nav_url,
                            title=title,
                            status=STATUS_ERROR,
                            elapsed_s=round((time.perf_counter_ns() - start_ns) / 1e9, 4),
                            steps_completed=steps_completed,
                            extracted_text=extracted_text,
                            fenced_content=fence_untrusted_web_content(extracted_text, url=nav_url, title=title),
                            error=f"HTTP 429 Too Many Requests after {retry_count} retries",
                            target_id=target_id,
                            http_status_code=429,
                            retry_count=retry_count,
                            retry_after_s=retry_after_s,
                        )
                    await self._wait_for_ready_state(manager, session_id, timeout=s_timeout)
                    snap = await self._take_snapshot(manager, session_id, timeout=s_timeout)
                    final_url = snap["url"] or nav_url
                    if final_url and final_url != nav_url and final_url != "about:blank":
                        _validate_redirect_hop_ssrf(
                            final_url,
                            previous_url=nav_url,
                            allow_public_https=self.allow_public_https,
                            allow_public_http=self.allow_public_http,
                            allow_loopback=self.allow_loopback,
                            explicit_allowed_origins=self._explicit_allowed_origins,
                        )
                    title = snap["title"] or title
                    extracted_text = snap["text"]
                    steps_completed += 1

                    handoff = _inspect_handoff(
                        url=final_url,
                        title=title,
                        html=snap["html"],
                        text=extracted_text,
                        status_code=http_status_code,
                    )
                    if getattr(handoff, "required", False):
                        preserve_open = bool(self.preserve_handoff_tabs)
                        if preserve_open and preserved_handoff_target_ids is not None and target_id:
                            preserved_handoff_target_ids.add(target_id)
                        return self._make_handoff_result(
                            task=task,
                            final_url=final_url,
                            title=title,
                            extracted_text=extracted_text,
                            elapsed_s=(time.perf_counter_ns() - start_ns) / 1e9,
                            steps_completed=steps_completed,
                            handoff_signal=handoff,
                            extracted_json=extracted_json,
                            ax_node_count=ax_node_count,
                            screenshot_bytes_len=screenshot_bytes_len,
                            screenshot_sha256=screenshot_sha256,
                            tab_preserved_open=preserve_open,
                            target_id=target_id,
                            http_status_code=http_status_code,
                            retry_count=retry_count,
                            retry_after_s=retry_after_s,
                        )

                elif action == "click":
                    cx: float | None = step.x
                    cy: float | None = step.y
                    if cx is None or cy is None:
                        if UniversalWebGrounder is not None:
                            try:
                                if grounder is None:
                                    grounder = UniversalWebGrounder(
                                        vision_pyramid=self.vision_pyramid,
                                        ax_tree_depth=self.ax_tree_depth,
                                        screenshot_format=self.screenshot_format,
                                        screenshot_quality=self.screenshot_quality,
                                    )
                                grounded = await grounder.ground(
                                    manager=manager,
                                    session_id=session_id,
                                    target=step.target or step.selector,
                                    selector=step.selector or None,
                                    origin=session.origin,
                                    timeout=s_timeout,
                                )
                                if grounded is not None:
                                    cx = float(grounded.x)
                                    cy = float(grounded.y)
                            except Exception as exc:
                                logger.debug("UniversalWebGrounder click fallback for %s: %s", task.tab_id, exc)
                    if cx is None or cy is None:
                        eval_resp = await manager.send_command(
                            session_id,
                            "Runtime.evaluate",
                            {
                                "expression": _build_resolve_element_js(step.selector, step.target),
                                "returnByValue": True,
                            },
                            timeout=s_timeout,
                        )
                        resolved = _eval_value(eval_resp)
                        if not isinstance(resolved, Mapping) or not resolved.get("ok"):
                            err = (
                                resolved.get("error")
                                if isinstance(resolved, Mapping)
                                else "click target not found"
                            )
                            raise BridgeError(f"Click resolution failed: {err}")
                        cx = float(resolved["x"])
                        cy = float(resolved["y"])

                    await manager.send_command(
                        session_id,
                        "Input.dispatchMouseEvent",
                        {
                            "type": "mousePressed",
                            "x": cx,
                            "y": cy,
                            "button": "left",
                            "clickCount": 1,
                        },
                        timeout=s_timeout,
                    )
                    await manager.send_command(
                        session_id,
                        "Input.dispatchMouseEvent",
                        {
                            "type": "mouseReleased",
                            "x": cx,
                            "y": cy,
                            "button": "left",
                            "clickCount": 1,
                        },
                        timeout=s_timeout,
                    )
                    steps_completed += 1

                    snap = await self._take_snapshot(manager, session_id, timeout=s_timeout)
                    final_url = snap["url"] or final_url
                    title = snap["title"] or title
                    if snap["text"]:
                        extracted_text = snap["text"]
                    handoff = _inspect_handoff(
                        url=final_url,
                        title=title,
                        html=snap["html"],
                        text=extracted_text,
                        status_code=http_status_code,
                    )
                    if getattr(handoff, "required", False):
                        preserve_open = bool(self.preserve_handoff_tabs)
                        if preserve_open and preserved_handoff_target_ids is not None and target_id:
                            preserved_handoff_target_ids.add(target_id)
                        return self._make_handoff_result(
                            task=task,
                            final_url=final_url,
                            title=title,
                            extracted_text=extracted_text,
                            elapsed_s=(time.perf_counter_ns() - start_ns) / 1e9,
                            steps_completed=steps_completed,
                            handoff_signal=handoff,
                            extracted_json=extracted_json,
                            ax_node_count=ax_node_count,
                            screenshot_bytes_len=screenshot_bytes_len,
                            screenshot_sha256=screenshot_sha256,
                            tab_preserved_open=preserve_open,
                            target_id=target_id,
                            http_status_code=http_status_code,
                            retry_count=retry_count,
                            retry_after_s=retry_after_s,
                        )

                elif action == "type":
                    if step.selector or step.target:
                        await manager.send_command(
                            session_id,
                            "Runtime.evaluate",
                            {
                                "expression": _build_resolve_element_js(step.selector, step.target),
                                "returnByValue": True,
                            },
                            timeout=s_timeout,
                        )
                    await manager.send_command(
                        session_id,
                        "Input.insertText",
                        {"text": step.value},
                        timeout=s_timeout,
                    )
                    steps_completed += 1

                    snap = await self._take_snapshot(manager, session_id, timeout=s_timeout)
                    final_url = snap["url"] or final_url
                    title = snap["title"] or title
                    if snap["text"]:
                        extracted_text = snap["text"]
                    handoff = _inspect_handoff(
                        url=final_url,
                        title=title,
                        html=snap["html"],
                        text=extracted_text,
                        status_code=http_status_code,
                    )
                    if getattr(handoff, "required", False):
                        preserve_open = bool(self.preserve_handoff_tabs)
                        if preserve_open and preserved_handoff_target_ids is not None and target_id:
                            preserved_handoff_target_ids.add(target_id)
                        return self._make_handoff_result(
                            task=task,
                            final_url=final_url,
                            title=title,
                            extracted_text=extracted_text,
                            elapsed_s=(time.perf_counter_ns() - start_ns) / 1e9,
                            steps_completed=steps_completed,
                            handoff_signal=handoff,
                            extracted_json=extracted_json,
                            ax_node_count=ax_node_count,
                            screenshot_bytes_len=screenshot_bytes_len,
                            screenshot_sha256=screenshot_sha256,
                            tab_preserved_open=preserve_open,
                            target_id=target_id,
                            http_status_code=http_status_code,
                            retry_count=retry_count,
                            retry_after_s=retry_after_s,
                        )

                elif action == "scroll":
                    await manager.send_command(
                        session_id,
                        "Input.dispatchMouseEvent",
                        {
                            "type": "mouseWheel",
                            "x": step.x if step.x is not None else 100,
                            "y": step.y if step.y is not None else 100,
                            "deltaX": float(step.params.get("delta_x", 0.0)),
                            "deltaY": float(step.delta_y),
                        },
                        timeout=s_timeout,
                    )
                    steps_completed += 1

                elif action == "extract":
                    fmt = str(step.params.get("format") or task.extract_format or "markdown").lower()
                    eval_resp = await manager.send_command(
                        session_id,
                        "Runtime.evaluate",
                        {"expression": _build_extract_js(fmt), "returnByValue": True},
                        timeout=s_timeout,
                    )
                    val = _eval_value(eval_resp)
                    if fmt == "json":
                        extracted_json = val
                        if isinstance(val, Mapping) and isinstance(val.get("text"), str):
                            extracted_text = val["text"]
                        else:
                            extracted_text = json.dumps(val, ensure_ascii=False)
                    else:
                        extracted_text = str(val or "")
                    steps_completed += 1

                elif action == "screenshot":
                    raw_fmt = step.params.get("format")
                    raw_quality = step.params.get("quality")
                    raw_bytes = await self._capture_screenshot_no_focus_stall(
                        manager,
                        session_id,
                        fmt=str(raw_fmt) if raw_fmt is not None else None,
                        quality=int(raw_quality) if raw_quality is not None else None,
                        timeout=s_timeout,
                    )
                    screenshot_bytes_len = len(raw_bytes)
                    screenshot_sha256 = hashlib.sha256(raw_bytes).hexdigest() if raw_bytes else ""
                    steps_completed += 1

                elif action == "wait_for_selector":
                    sel = step.selector or step.target
                    deadline = time.monotonic() + s_timeout
                    matched = False
                    while True:
                        eval_resp = await manager.send_command(
                            session_id,
                            "Runtime.evaluate",
                            {
                                "expression": f"Boolean(document.querySelector({json.dumps(sel)}))",
                                "returnByValue": True,
                            },
                            timeout=max(0.5, min(2.0, s_timeout)),
                        )
                        if bool(_eval_value(eval_resp)):
                            matched = True
                            break
                        if time.monotonic() >= deadline:
                            break
                        await asyncio.sleep(0.05)
                    if not matched:
                        return TabTaskResult(
                            tab_id=task.tab_id,
                            url=task.url,
                            final_url=final_url,
                            title=title,
                            status=STATUS_TIMEOUT,
                            elapsed_s=round((time.perf_counter_ns() - start_ns) / 1e9, 4),
                            steps_completed=steps_completed,
                            extracted_text=extracted_text,
                            fenced_content=fence_untrusted_web_content(
                                extracted_text, url=final_url, title=title
                            ),
                            extracted_json=extracted_json,
                            ax_node_count=ax_node_count,
                            screenshot_bytes_len=screenshot_bytes_len,
                            screenshot_sha256=screenshot_sha256,
                            error=f"Selector not found within {s_timeout}s: {sel!r}",
                        )
                    steps_completed += 1

                elif action == "wait_for_text":
                    needle = step.value or step.target
                    deadline = time.monotonic() + s_timeout
                    matched = False
                    expr = (
                        "String(document.body ? (document.body.innerText || document.body.textContent || '') : '')"
                        f".includes({json.dumps(needle)})"
                    )
                    while True:
                        eval_resp = await manager.send_command(
                            session_id,
                            "Runtime.evaluate",
                            {"expression": expr, "returnByValue": True},
                            timeout=max(0.5, min(2.0, s_timeout)),
                        )
                        if bool(_eval_value(eval_resp)):
                            matched = True
                            break
                        if time.monotonic() >= deadline:
                            break
                        await asyncio.sleep(0.05)
                    if not matched:
                        return TabTaskResult(
                            tab_id=task.tab_id,
                            url=task.url,
                            final_url=final_url,
                            title=title,
                            status=STATUS_TIMEOUT,
                            elapsed_s=round((time.perf_counter_ns() - start_ns) / 1e9, 4),
                            steps_completed=steps_completed,
                            extracted_text=extracted_text,
                            fenced_content=fence_untrusted_web_content(
                                extracted_text, url=final_url, title=title
                            ),
                            extracted_json=extracted_json,
                            ax_node_count=ax_node_count,
                            screenshot_bytes_len=screenshot_bytes_len,
                            screenshot_sha256=screenshot_sha256,
                            error=f"Text not found within {s_timeout}s: {needle!r}",
                        )
                    steps_completed += 1

                elif action == "ax_tree":
                    step_depth = step.params.get("depth")
                    eff_depth = self.ax_tree_depth if step_depth is None else max(1, int(step_depth))
                    ax_resp = await manager.send_command(
                        session_id,
                        "Accessibility.getFullAXTree",
                        {"depth": eff_depth},
                        timeout=s_timeout,
                    )
                    nodes = (ax_resp.get("result") or {}).get("nodes")
                    ax_node_count = len(nodes) if isinstance(nodes, list) else 0
                    steps_completed += 1

            # Post-step optional captures
            if task.capture_ax_tree and ax_node_count == 0:
                ax_resp = await manager.send_command(
                    session_id,
                    "Accessibility.getFullAXTree",
                    {"depth": self.ax_tree_depth},
                    timeout=step_timeout,
                )
                nodes = (ax_resp.get("result") or {}).get("nodes")
                ax_node_count = len(nodes) if isinstance(nodes, list) else 0

            if task.capture_screenshot and screenshot_bytes_len == 0:
                raw_bytes = await self._capture_screenshot_no_focus_stall(
                    manager,
                    session_id,
                    fmt=self.screenshot_format,
                    quality=self.screenshot_quality,
                    timeout=step_timeout,
                )
                screenshot_bytes_len = len(raw_bytes)
                screenshot_sha256 = hashlib.sha256(raw_bytes).hexdigest() if raw_bytes else ""

            fenced = fence_untrusted_web_content(extracted_text, url=final_url, title=title)
            jev_distilled = (
                self._distill_with_jev(
                    final_url=final_url,
                    title=title,
                    extracted_text=extracted_text,
                    query=task.query,
                    jev_live=jev_live,
                )
                if jev_distill
                else None
            )
            elapsed_s = (time.perf_counter_ns() - start_ns) / 1e9
            return TabTaskResult(
                tab_id=task.tab_id,
                url=task.url,
                final_url=final_url,
                title=title,
                status=STATUS_OK,
                elapsed_s=round(elapsed_s, 4),
                steps_completed=steps_completed,
                extracted_text=extracted_text,
                fenced_content=fenced,
                extracted_json=extracted_json,
                ax_node_count=ax_node_count,
                screenshot_bytes_len=screenshot_bytes_len,
                screenshot_sha256=screenshot_sha256,
                jev_distilled=jev_distilled,
                handoff=None,
                error=None,
                tab_preserved_open=False,
                target_id=target_id,
                http_status_code=http_status_code,
                retry_count=retry_count,
                retry_after_s=retry_after_s,
            )
        finally:
            if session is not None:
                self._net_responses.pop(session.session_id, None)
            if preserve_open and self.preserve_handoff_tabs:
                logger.info(
                    "Preserving HUMAN_HANDOFF_REQUIRED tab open for user action (tab_id=%s, target_id=%s)",
                    task.tab_id,
                    target_id,
                )
            else:
                if session is not None:
                    try:
                        await manager.close_tab(session.session_id, timeout=5.0)
                    except Exception as exc:
                        logger.debug("close_tab failed for %s: %s", session.session_id, exc)
                elif target_id:
                    await self._close_target_best_effort(transport, target_id)
                if swarm_target_ids is not None and target_id:
                    swarm_target_ids.discard(target_id)

    async def _wait_for_memory_headroom(self, deadline_at: float) -> bool:
        """Yield briefly while live OS free RAM is below ``self.min_free_ram_mb``."""
        while True:
            try:
                probe_val = self.memory_probe()
            except Exception:
                return True
            if probe_val is None or int(probe_val) >= self.min_free_ram_mb:
                return True
            remaining = deadline_at - float(self._clock_fn())
            if remaining <= 0.0:
                return False
            await self._sleep_fn(min(self.memory_backpressure_poll_s, remaining))

    async def _execute_tab_task(
        self,
        task: TabTaskSpec,
        *,
        transport: CDPTransport,
        manager: CDPChannelManager,
        global_sem: asyncio.Semaphore,
        domain_semaphores: dict[str, asyncio.Semaphore],
        jev_distill: bool,
        jev_live: bool | None,
        swarm_target_ids: set[str] | None,
        preserved_handoff_target_ids: set[str] | None = None,
    ) -> TabTaskResult:
        host = _normalized_hostname(task.url)
        domain_sem = domain_semaphores.setdefault(host, asyncio.Semaphore(self.max_per_domain))
        start_ns = time.perf_counter_ns()
        deadline = max(0.05, float(task.deadline_s or self.default_deadline_s))
        deadline_at = float(self._clock_fn()) + deadline

        def _emit_tab_result(res: TabTaskResult) -> TabTaskResult:
            _emit_cul_decision_effect(
                action="execute_tab_task",
                consumer_id="fractalpus.cul.web_swarm.WebSwarmOrchestrator._run_batch",
                activation_mechanism="WebSwarmOrchestrator._execute_tab_task",
                before=f"tab:{task.tab_id}:pending",
                after=f"tab:{task.tab_id}:{res.status}",
                receipt_id=f"tab-exec:{task.tab_id}:{res.status}:{res.target_id or 'none'}",
                effective=(res.status == STATUS_OK),
                detail={
                    "tab_id": task.tab_id,
                    "status": res.status,
                    "steps_completed": res.steps_completed,
                    "elapsed_s": res.elapsed_s,
                    "host": host,
                },
            )
            return res

        # Fail fast on SSRF / origin violations before waiting on semaphores.
        try:
            self._check_url_allowed(task.url)
        except (BlockedOriginError, PermissionDeniedError) as exc:
            elapsed_s = (time.perf_counter_ns() - start_ns) / 1e9
            return _emit_tab_result(
                TabTaskResult(
                    tab_id=task.tab_id,
                    url=task.url,
                    final_url=task.url,
                    title="",
                    status=STATUS_BLOCKED,
                    elapsed_s=round(elapsed_s, 4),
                    steps_completed=0,
                    extracted_text="",
                    fenced_content=fence_untrusted_web_content("", url=task.url),
                    error=str(exc),
                )
            )

        # Acquire per-domain semaphore BEFORE global semaphore so one slow host
        # cannot starve unrelated domains waiting for global tab slots.
        async with domain_sem:
            async with global_sem:
                if not await self._wait_for_memory_headroom(deadline_at):
                    elapsed_s = (time.perf_counter_ns() - start_ns) / 1e9
                    return _emit_tab_result(
                        TabTaskResult(
                            tab_id=task.tab_id,
                            url=task.url,
                            final_url=task.url,
                            title="",
                            status=STATUS_TIMEOUT,
                            elapsed_s=round(elapsed_s, 4),
                            steps_completed=0,
                            extracted_text="",
                            fenced_content=fence_untrusted_web_content("", url=task.url),
                            error=(
                                f"Memory backpressure deferred tab past deadline of {deadline:.2f}s "
                                f"(min_free_ram_mb={self.min_free_ram_mb})"
                            ),
                        )
                    )
                try:
                    return _emit_tab_result(
                        await asyncio.wait_for(
                            self._run_single_tab_inner(
                                task,
                                transport=transport,
                                manager=manager,
                                jev_distill=jev_distill,
                                jev_live=jev_live,
                                start_ns=start_ns,
                                swarm_target_ids=swarm_target_ids,
                                preserved_handoff_target_ids=preserved_handoff_target_ids,
                            ),
                            timeout=deadline,
                        )
                    )
                except asyncio.TimeoutError:
                    elapsed_s = (time.perf_counter_ns() - start_ns) / 1e9
                    return _emit_tab_result(
                        TabTaskResult(
                            tab_id=task.tab_id,
                            url=task.url,
                            final_url=task.url,
                            title="",
                            status=STATUS_TIMEOUT,
                            elapsed_s=round(elapsed_s, 4),
                            steps_completed=0,
                            extracted_text="",
                            fenced_content=fence_untrusted_web_content("", url=task.url),
                            error=f"Tab exceeded deadline of {deadline:.2f}s",
                        )
                    )
                except (BlockedOriginError, PermissionDeniedError) as exc:
                    elapsed_s = (time.perf_counter_ns() - start_ns) / 1e9
                    return _emit_tab_result(
                        TabTaskResult(
                            tab_id=task.tab_id,
                            url=task.url,
                            final_url=task.url,
                            title="",
                            status=STATUS_BLOCKED,
                            elapsed_s=round(elapsed_s, 4),
                            steps_completed=0,
                            extracted_text="",
                            fenced_content=fence_untrusted_web_content("", url=task.url),
                            error=str(exc),
                        )
                    )
                except (KillSwitchError, BridgeError, Exception) as exc:
                    elapsed_s = (time.perf_counter_ns() - start_ns) / 1e9
                    return _emit_tab_result(
                        TabTaskResult(
                            tab_id=task.tab_id,
                            url=task.url,
                            final_url=task.url,
                            title="",
                            status=STATUS_ERROR,
                            elapsed_s=round(elapsed_s, 4),
                            steps_completed=0,
                            extracted_text="",
                            fenced_content=fence_untrusted_web_content("", url=task.url),
                            error=str(exc),
                        )
                    )

    async def _run_batch(
        self,
        tasks: Sequence[TabTaskSpec],
        *,
        transport: CDPTransport,
        manager: CDPChannelManager,
        effective_max_tabs: int,
        jev_distill: bool,
        jev_live: bool | None,
        swarm_target_ids: set[str] | None,
        preserved_handoff_target_ids: set[str] | None = None,
    ) -> tuple[list[TabTaskResult], float]:
        global_sem = asyncio.Semaphore(max(1, effective_max_tabs))
        domain_semaphores: dict[str, asyncio.Semaphore] = {}
        t0 = time.perf_counter_ns()
        if effective_max_tabs == 1:
            results: list[TabTaskResult] = []
            for task in tasks:
                res = await self._execute_tab_task(
                    task,
                    transport=transport,
                    manager=manager,
                    global_sem=global_sem,
                    domain_semaphores=domain_semaphores,
                    jev_distill=jev_distill,
                    jev_live=jev_live,
                    swarm_target_ids=swarm_target_ids,
                    preserved_handoff_target_ids=preserved_handoff_target_ids,
                )
                results.append(res)
        else:
            results = list(
                await asyncio.gather(
                    *(
                        self._execute_tab_task(
                            task,
                            transport=transport,
                            manager=manager,
                            global_sem=global_sem,
                            domain_semaphores=domain_semaphores,
                            jev_distill=jev_distill,
                            jev_live=jev_live,
                            swarm_target_ids=swarm_target_ids,
                            preserved_handoff_target_ids=preserved_handoff_target_ids,
                        )
                        for task in tasks
                    )
                )
            )
        elapsed_s = (time.perf_counter_ns() - t0) / 1e9
        return results, elapsed_s

    async def _acquire_transport_and_browser(
        self,
    ) -> tuple[CDPTransport, bool, Any, str, str, set[str] | None]:
        """Return ``(transport, owns_transport, browser, mode, honesty_label, swarm_target_ids)``."""
        if self.transport is not None:
            return self.transport, False, None, "injected_transport", "CDP_TRANSPORT_LIVE", None

        if self.browser_ws_url:
            transport = WebSocketCDPTransport(
                self.browser_ws_url,
                event_handler=self._handle_cdp_event,
            )
            await transport.connect()
            return transport, True, None, "browser_ws", "CDP_WEBSOCKET_LIVE", None

        _ensure_real_browser_bridge()
        if acquire_real_browser is None:
            raise BridgeError(
                "real_browser_bridge.acquire_real_browser is unavailable; pass transport or browser_ws_url"
            )

        acq_kwargs: dict[str, Any] = {
            "mode": self.browser_mode,
            "allow_live_browser_attach": self.allow_live_browser_attach,
            "port": self.cdp_port,
            "cdp_url": self.cdp_url,
            "profile_dir": self.profile_dir,
            "visible": self.visible,
            "offscreen": self.offscreen,
            "allowlist": self._allowlist,
            "allow_public_https": self.allow_public_https,
        }
        try:
            sig = inspect.signature(acquire_real_browser)
            acq_kwargs = {k: v for k, v in acq_kwargs.items() if k in sig.parameters}
        except (TypeError, ValueError):
            pass
        browser = acquire_real_browser(**acq_kwargs)
        mode = self.browser_mode
        honesty_label = "REAL_BROWSER_CDP_LIVE"
        swarm_target_ids: set[str] | None = None

        attach_info: BridgeAttachResult | None = None
        if hasattr(browser, "info") and callable(browser.info):
            info_obj = browser.info()
            if BridgeAttachResult is None or isinstance(info_obj, BridgeAttachResult):
                attach_info = info_obj
            if attach_info is not None and getattr(attach_info, "mode", None):
                mode = str(attach_info.mode)

        if UserBrowserSession is not None and isinstance(browser, UserBrowserSession):
            honesty_label = "USER_BROWSER_ATTACHED_LIVE"
            if hasattr(browser, "swarm_target_ids"):
                swarm_target_ids = browser.swarm_target_ids
        elif PersistentSwarmBrowser is not None and isinstance(browser, PersistentSwarmBrowser):
            honesty_label = "PERSISTENT_SWARM_BROWSER_LIVE"

        ws_url = str(getattr(browser, "browser_ws_url", "") or "").strip()
        if not ws_url:
            await self._close_browser_safely(browser)
            raise BridgeError("Acquired browser did not expose browser_ws_url")

        transport = WebSocketCDPTransport(
            ws_url,
            event_handler=self._handle_cdp_event,
        )
        try:
            await transport.connect()
        except Exception:
            await self._close_browser_safely(browser)
            raise
        return transport, True, browser, mode, honesty_label, swarm_target_ids

    async def _close_browser_safely(
        self,
        browser: Any,
        *,
        preserve_target_ids: Sequence[str] = (),
    ) -> None:
        if browser is None:
            return
        try:
            if preserve_target_ids and hasattr(browser, "close_swarm_tabs"):
                close_tabs_fn = browser.close_swarm_tabs
                try:
                    sig = inspect.signature(close_tabs_fn)
                    if "preserve_target_ids" in sig.parameters:
                        res = close_tabs_fn(preserve_target_ids=preserve_target_ids)
                    else:
                        res = close_tabs_fn()
                except (TypeError, ValueError):
                    res = close_tabs_fn()
                if inspect.isawaitable(res):
                    await res
                if UserBrowserSession is not None and isinstance(browser, UserBrowserSession):
                    return
            close_fn = getattr(browser, "close", None)
            if callable(close_fn):
                res = close_fn()
                if inspect.isawaitable(res):
                    await res
        except Exception as exc:
            logger.warning("Browser close failed during cleanup: %s", exc)

    async def _run_tasks_with_max_tabs(
        self,
        tasks: Sequence[TabTaskSpec],
        *,
        effective_max_tabs: int | None,
        jev_distill: bool = False,
        jev_live: bool | None = None,
        measure_serial: bool = False,
    ) -> WebSwarmReport:
        task_list = list(tasks)
        resolved_max_tabs = self._resolve_effective_max_tabs(effective_max_tabs, len(task_list))

        before_hwnd: int | None = None
        after_hwnd: int | None = None
        try:
            before_hwnd = self.focus_probe()
        except Exception:
            before_hwnd = None

        if not task_list:
            try:
                after_hwnd = self.focus_probe()
            except Exception:
                after_hwnd = None
            focus_theft = (
                1
                if (before_hwnd is not None and after_hwnd is not None and before_hwnd != after_hwnd)
                else 0
            )
            _emit_cul_decision_effect(
                action="run_tasks_with_max_tabs",
                consumer_id="fractalpus.cul.web_swarm.WebSwarmOrchestrator.run_tasks_async",
                activation_mechanism="WebSwarmOrchestrator._run_tasks_with_max_tabs",
                before=f"tasks=0,max_tabs={resolved_max_tabs}",
                after="ok=0,handoff=0,failed=0",
                receipt_id=f"swarm-run:empty:{self.browser_mode}:{resolved_max_tabs}",
                effective=False,
                detail={
                    "mode": self.browser_mode,
                    "tabs_requested": 0,
                    "tabs_succeeded": 0,
                    "tabs_handoff_required": 0,
                    "tabs_failed": 0,
                    "max_tabs": resolved_max_tabs,
                },
            )
            return WebSwarmReport(
                mode=self.browser_mode,
                honesty_label="NO_TASKS",
                tabs_requested=0,
                tabs_succeeded=0,
                tabs_handoff_required=0,
                tabs_failed=0,
                max_tabs=resolved_max_tabs,
                max_per_domain=self.max_per_domain,
                parallel_elapsed_s=0.0,
                serial_elapsed_s=0.0,
                serial_mode="measured" if measure_serial else "estimated_sum",
                wall_clock_speedup_x=0.0,
                focus_theft_events=focus_theft,
                before_hwnd=before_hwnd,
                after_hwnd=after_hwnd,
                results=(),
                preserved_handoff_target_ids=(),
            )

        transport, owns_transport, browser, mode, honesty_label, swarm_target_ids = (
            await self._acquire_transport_and_browser()
        )
        manager = CDPChannelManager(transport, allowlist=self._allowlist)
        preserved_handoff_target_ids: set[str] = set()
        try:
            results, parallel_elapsed_s = await self._run_batch(
                task_list,
                transport=transport,
                manager=manager,
                effective_max_tabs=resolved_max_tabs,
                jev_distill=jev_distill,
                jev_live=jev_live,
                swarm_target_ids=swarm_target_ids,
                preserved_handoff_target_ids=preserved_handoff_target_ids,
            )

            if measure_serial:
                _, serial_elapsed_s = await self._run_batch(
                    task_list,
                    transport=transport,
                    manager=manager,
                    effective_max_tabs=1,
                    jev_distill=jev_distill,
                    jev_live=jev_live,
                    swarm_target_ids=swarm_target_ids,
                    preserved_handoff_target_ids=preserved_handoff_target_ids,
                )
                serial_mode = "measured"
            else:
                serial_elapsed_s = sum(r.elapsed_s for r in results)
                serial_mode = "estimated_sum"
        finally:
            if owns_transport and hasattr(transport, "close"):
                try:
                    close_res = transport.close()
                    if inspect.isawaitable(close_res):
                        await close_res
                except Exception as exc:
                    logger.debug("WebSocketCDPTransport close failed: %s", exc)
            await self._close_browser_safely(
                browser,
                preserve_target_ids=tuple(sorted(preserved_handoff_target_ids)),
            )

        try:
            after_hwnd = self.focus_probe()
        except Exception:
            after_hwnd = None

        focus_theft_events = (
            1
            if (before_hwnd is not None and after_hwnd is not None and before_hwnd != after_hwnd)
            else 0
        )

        tabs_succeeded = sum(1 for r in results if r.status == STATUS_OK)
        tabs_handoff = sum(1 for r in results if r.status == STATUS_HUMAN_HANDOFF_REQUIRED)
        tabs_failed = len(results) - tabs_succeeded - tabs_handoff

        parallel_rounded = round(parallel_elapsed_s, 4)
        serial_rounded = round(serial_elapsed_s, 4)
        speedup_x = round(serial_elapsed_s / parallel_elapsed_s, 3) if parallel_elapsed_s > 0 else 0.0

        _emit_cul_decision_effect(
            action="run_tasks_with_max_tabs",
            consumer_id="fractalpus.cul.web_swarm.WebSwarmOrchestrator.run_tasks_async",
            activation_mechanism="WebSwarmOrchestrator._run_tasks_with_max_tabs",
            before=f"tasks={len(task_list)},max_tabs={resolved_max_tabs}",
            after=f"ok={tabs_succeeded},handoff={tabs_handoff},failed={tabs_failed}",
            receipt_id=f"swarm-run:{mode}:{len(task_list)}:{tabs_succeeded}:{tabs_handoff}:{tabs_failed}",
            effective=(tabs_failed == 0 and tabs_handoff == 0 and tabs_succeeded > 0),
            detail={
                "mode": mode,
                "tabs_requested": len(task_list),
                "tabs_succeeded": tabs_succeeded,
                "tabs_handoff_required": tabs_handoff,
                "tabs_failed": tabs_failed,
                "max_tabs": resolved_max_tabs,
            },
        )
        return WebSwarmReport(
            mode=mode,
            honesty_label=honesty_label,
            tabs_requested=len(task_list),
            tabs_succeeded=tabs_succeeded,
            tabs_handoff_required=tabs_handoff,
            tabs_failed=tabs_failed,
            max_tabs=resolved_max_tabs,
            max_per_domain=self.max_per_domain,
            parallel_elapsed_s=parallel_rounded,
            serial_elapsed_s=serial_rounded,
            serial_mode=serial_mode,
            wall_clock_speedup_x=speedup_x,
            focus_theft_events=focus_theft_events,
            before_hwnd=before_hwnd,
            after_hwnd=after_hwnd,
            results=tuple(results),
            preserved_handoff_target_ids=tuple(sorted(preserved_handoff_target_ids)),
        )

    async def run_tasks_async(
        self,
        tasks: Sequence[TabTaskSpec],
        *,
        jev_distill: bool = False,
        jev_live: bool | None = None,
        measure_serial: bool = False,
    ) -> WebSwarmReport:
        """Run declarative ``TabTaskSpec`` jobs concurrently over one CDP connection."""
        return await self._run_tasks_with_max_tabs(
            tasks,
            effective_max_tabs=self.max_tabs,
            jev_distill=jev_distill,
            jev_live=jev_live,
            measure_serial=measure_serial,
        )

    def run_tasks(
        self,
        tasks: Sequence[TabTaskSpec],
        *,
        jev_distill: bool = False,
        jev_live: bool | None = None,
        measure_serial: bool = False,
    ) -> WebSwarmReport:
        """Synchronous wrapper for :meth:`run_tasks_async`."""
        return asyncio.run(
            self.run_tasks_async(
                tasks,
                jev_distill=jev_distill,
                jev_live=jev_live,
                measure_serial=measure_serial,
            )
        )

    async def research_async(
        self,
        queries_or_urls: Sequence[str],
        *,
        query: str = "",
        max_tabs: int | None = None,
        jev_distill: bool = True,
        jev_live: bool | None = None,
        capture_screenshot: bool = False,
        measure_serial: bool = False,
    ) -> WebSwarmReport:
        """Research a list of URLs or search queries concurrently."""
        tasks: list[TabTaskSpec] = []
        for idx, raw_item in enumerate(queries_or_urls, start=1):
            item = str(raw_item or "").strip()
            if not item:
                continue
            if item.lower().startswith(("http://", "https://")):
                target_url = item
                item_query = query
            else:
                target_url = f"https://html.duckduckgo.com/html/?q={quote_plus(item)}"
                item_query = query or item
            tasks.append(
                TabTaskSpec(
                    tab_id=f"research-{idx}",
                    url=target_url,
                    query=item_query,
                    steps=(TabActionStep(action="extract", params={"format": "markdown"}),),
                    deadline_s=self.default_deadline_s,
                    capture_screenshot=capture_screenshot,
                )
            )
        effective_max = self.max_tabs if max_tabs is None else max_tabs
        return await self._run_tasks_with_max_tabs(
            tasks,
            effective_max_tabs=effective_max,
            jev_distill=jev_distill,
            jev_live=jev_live,
            measure_serial=measure_serial,
        )

    def research(
        self,
        queries_or_urls: Sequence[str],
        *,
        query: str = "",
        max_tabs: int | None = None,
        jev_distill: bool = True,
        jev_live: bool | None = None,
        capture_screenshot: bool = False,
        measure_serial: bool = False,
    ) -> WebSwarmReport:
        """Synchronous wrapper for :meth:`research_async`."""
        return asyncio.run(
            self.research_async(
                queries_or_urls,
                query=query,
                max_tabs=max_tabs,
                jev_distill=jev_distill,
                jev_live=jev_live,
                capture_screenshot=capture_screenshot,
                measure_serial=measure_serial,
            )
        )


# ---------------------------------------------------------------------------
# Markdown Renderer
# ---------------------------------------------------------------------------


def render_web_swarm_markdown(report: WebSwarmReport) -> str:
    """Render a :class:`WebSwarmReport` as concise GitHub-Flavored Markdown."""
    lines = [
        f"## Web Swarm Report ({report.honesty_label})",
        "",
        f"- **Mode:** `{report.mode}` | **Max Tabs:** {report.max_tabs} | **Max/Domain:** {report.max_per_domain}",
        (
            f"- **Tabs:** {report.tabs_requested} requested | "
            f"{report.tabs_succeeded} ok | "
            f"{report.tabs_handoff_required} handoff | "
            f"{report.tabs_failed} failed"
        ),
        (
            f"- **Timing:** {report.parallel_elapsed_s:.3f}s parallel vs "
            f"{report.serial_elapsed_s:.3f}s serial (`{report.serial_mode}`) — "
            f"**{report.wall_clock_speedup_x:.2f}x**"
        ),
        (
            f"- **Focus Theft:** {report.focus_theft_events} "
            f"(before={report.before_hwnd}, after={report.after_hwnd})"
        ),
        "",
        "| Tab | Status | Elapsed (s) | Steps | Title / URL | Notes |",
        "| :--- | :--- | ---: | ---: | :--- | :--- |",
    ]
    for r in report.results:
        label = (r.title or r.final_url or r.url).replace("|", "\\|")[:60]
        if r.status == STATUS_HUMAN_HANDOFF_REQUIRED and isinstance(r.handoff, Mapping):
            note = f"handoff: {r.handoff.get('category', 'required')}"
        elif r.error:
            note = str(r.error).replace("|", "\\|")[:80]
        elif isinstance(r.jev_distilled, Mapping):
            note = (
                f"jev={r.jev_distilled.get('category', '')} "
                f"score={r.jev_distilled.get('score', 0.0)} "
                f"(-{r.jev_distilled.get('reduction_pct', 0.0)}%)"
            )
        else:
            note = f"{len(r.extracted_text)} chars"
        lines.append(
            f"| `{r.tab_id}` | `{r.status}` | {r.elapsed_s:.3f} | {r.steps_completed} | {label} | {note} |"
        )
    rendered = "\n".join(lines)
    _emit_cul_decision_effect(
        action="render_web_swarm_markdown",
        consumer_id="fractalpus.cul.web_swarm.render_web_swarm_markdown",
        activation_mechanism="render_web_swarm_markdown",
        before=f"report:{report.mode}:{report.tabs_requested}",
        after=f"markdown:{len(rendered)}_chars",
        receipt_id=f"render-md:{report.mode}:{report.tabs_requested}:{report.tabs_succeeded}",
        effective=True,
        detail={"tabs_requested": report.tabs_requested, "mode": report.mode},
    )
    return rendered
