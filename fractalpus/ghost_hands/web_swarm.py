"""Parallel multi-tab web swarm orchestrator over one flattened CDP WebSocket.

Slim adapter over ``fractalpus.ghost_hands.browser_executor`` consolidating kill-switch
enforcement (``.ops/cul_kill_switch``), SSRF/origin validation (``BLOCKED_SSRF``),
the 5 immutable hard walls, ``parse_retry_after`` / AIMD backoff, dynamic live
RAM-adaptive concurrency (zero invented hard caps), and ``[UNTRUSTED_WEB_CONTENT]``
prompt-injection fencing.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib.util
import inspect
import ipaddress
import itertools
import json
import logging
import random
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urljoin, urlparse

from fractalpus.ghost_hands.browser_executor import (
    AIMDBackoffController,
    BLOCKED_SSRF_MARKER,
    DynamicConcurrencyGovernor,
    IMMUTABLE_HARD_WALLS,
    check_kill_switch,
    detect_challenge_wall,
    detect_immutable_wall,
    emit_cul_decision_effect as _be_emit_cul_decision_effect,
    parse_retry_after,
)
from fractalpus.ghost_hands.cdp_channel import (
    CDPChannelManager,
    CDPTabSession,
    CDPTransport,
    TargetAllowlist,
    WebSocketCDPTransport,
    _normalize_origin,
)
from fractalpus.ghost_hands.errors import BlockedOriginError, BridgeError, KillSwitchError, PermissionDeniedError
from fractalpus.ghost_hands.hybrid_dispatch import (
    DEFAULT_AX_TREE_DEPTH,
    DEFAULT_SCREENSHOT_FORMAT,
    DEFAULT_SCREENSHOT_QUALITY,
    get_foreground_window,
)
from fractalpus.ghost_hands.pool_scheduler import probe_live_host_headroom
from fractalpus.ghost_hands.tier_policy import (
    SignedLoopbackGrant,
    SsrfBlockedError,
    fence_untrusted_web_content as _tier_policy_fence_untrusted_web_content,
    validate_headless_browse_url,
)

try:
    from fractalpus.ghost_hands.real_browser_bridge import (
        BridgeAttachResult,
        PersistentSwarmBrowser,
        UserBrowserSession,
        acquire_real_browser,
    )
except ImportError:
    BridgeAttachResult = PersistentSwarmBrowser = UserBrowserSession = acquire_real_browser = None  # type: ignore[assignment,misc]

try:
    from fractalpus.ghost_hands.hybrid_dispatch import UniversalWebGrounder, detect_human_handoff
except ImportError:
    UniversalWebGrounder = detect_human_handoff = None  # type: ignore[assignment,misc]

logger = logging.getLogger(__name__)

UNTRUSTED_WEB_CONTENT_START = "[UNTRUSTED_WEB_CONTENT]"
UNTRUSTED_WEB_CONTENT_END = "[/UNTRUSTED_WEB_CONTENT]"
MIN_SWARM_TABS = 1
DEFAULT_SWARM_TABS: int | None = None
DEFAULT_MIN_FREE_RAM_MB = 1024
DEFAULT_EST_RAM_PER_TAB_MB = 128
DEFAULT_MEMORY_BACKPRESSURE_POLL_S = 0.05
DEFAULT_MAX_PER_DOMAIN = 16
DEFAULT_TAB_DEADLINE_S = 20.0
DEFAULT_MAX_429_RETRIES = 8
DEFAULT_RETRY_BASE_BACKOFF_S = 1.0
DEFAULT_DOMAIN_MIN_INTERVALS_S: dict[str, float] = {"arxiv.org": 3.0, "export.arxiv.org": 3.0}
SUPPORTED_TAB_ACTIONS: frozenset[str] = frozenset({
    "navigate", "click", "type", "scroll", "extract", "screenshot", "wait_for_selector", "wait_for_text", "ax_tree",
})
STATUS_OK = "OK"
STATUS_HUMAN_HANDOFF_REQUIRED = "HUMAN_HANDOFF_REQUIRED"
STATUS_BLOCKED = "BLOCKED"
STATUS_TIMEOUT = "TIMEOUT"
STATUS_ERROR = "ERROR"

_CLOUD_METADATA_HOSTS: frozenset[str] = frozenset({"metadata.google.internal", "metadata.azure.internal", "metadata.goog", "metadata"})
_CLOUD_METADATA_IPS: frozenset[str] = frozenset({"169.254.169.254", "100.100.100.200", "fd00:ec2::254"})
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_LINK_LOCAL_V4_NET = ipaddress.ip_network("169.254.0.0/16")
_WALL_HINT_MAP: dict[str, str] = {
    "captcha_or_turnstile": "Complete the CAPTCHA or anti-bot challenge in your browser, then re-run this tab.",
    "missing_login_or_mfa": "Complete the sign-in or 2FA/OTP/MFA verification step in your browser, then re-run this tab.",
    "kyc_identity_verification": "Complete identity verification manually in your browser.",
    "outbound_financial_spend": "Review and complete the payment or checkout step manually in your browser.",
    "secret_keystore_or_private_key_access": "Handle private key or keystore access manually outside automation.",
}
_JEV_CLASSIFY_FN: Callable[..., dict[str, Any]] | None = None
_JEV_LOAD_ATTEMPTED = False

__all__ = [
    "DEFAULT_AX_TREE_DEPTH", "DEFAULT_DOMAIN_MIN_INTERVALS_S", "DEFAULT_EST_RAM_PER_TAB_MB",
    "DEFAULT_MAX_429_RETRIES", "DEFAULT_MAX_PER_DOMAIN", "DEFAULT_MIN_FREE_RAM_MB",
    "DEFAULT_SCREENSHOT_FORMAT", "DEFAULT_SCREENSHOT_QUALITY", "DEFAULT_SWARM_TABS",
    "DEFAULT_TAB_DEADLINE_S", "DomainRateLimiter", "MIN_SWARM_TABS", "SUPPORTED_TAB_ACTIONS",
    "TabActionStep", "TabTaskResult", "TabTaskSpec", "UNTRUSTED_WEB_CONTENT_END",
    "UNTRUSTED_WEB_CONTENT_START", "WebSwarmOrchestrator", "WebSwarmReport",
    "fence_untrusted_web_content", "render_web_swarm_markdown",
]


def _emit_cul_decision_effect(**kwargs: Any) -> dict[str, Any] | None:
    return _be_emit_cul_decision_effect("fractalpus.ghost_hands.web_swarm", **kwargs)


def _get_os_free_ram_mb() -> int | None:
    try:
        avail = probe_live_host_headroom().get("ram_available_bytes")
        return int(avail // (1024 * 1024)) if isinstance(avail, (int, float)) and avail >= 0 else None
    except Exception:
        return None


def _parse_retry_after_seconds(raw_value: Any) -> float | None:
    """Thin compat shim for ``fractalpus.research_swarm`` delegating to ``browser_executor.parse_retry_after``."""
    if raw_value is None or isinstance(raw_value, bool) or not str(raw_value).strip():
        return None
    return parse_retry_after(str(raw_value), default_seconds=0.0, max_seconds=1e9) or None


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
        for host, interval in (min_intervals_s or {}).items():
            if key := str(host or "").strip().lower().lstrip("."):
                merged[key] = max(0.0, float(interval))
        self._intervals = merged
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
        return max((iv for d, iv in self._intervals.items() if norm.endswith("." + d)), default=0.0)

    def _bucket_for(self, host: str) -> str:
        norm = str(host or "").strip().lower().rstrip(".")
        matches = [d for d in self._intervals if norm == d or norm.endswith("." + d)]
        return min(matches, key=len) if matches else norm

    async def wait_turn(self, host: str) -> float:
        interval = self.min_interval_for(host)
        if interval <= 0.0:
            return 0.0
        bucket = self._bucket_for(host)
        async with self._locks.setdefault(bucket, asyncio.Lock()):
            now = float(self._clock_fn())
            last, waited = self._last_dispatch.get(bucket), 0.0
            if last is not None and (wait_s := (last + interval) - now) > 0.0:
                await self._sleep_fn(wait_s)
                waited, now = wait_s, float(self._clock_fn())
            self._last_dispatch[bucket] = now
            _emit_cul_decision_effect(
                action="domain_rate_limit_wait",
                consumer_id="fractalpus.ghost_hands.web_swarm.WebSwarmOrchestrator._navigate_with_policy",
                activation_mechanism="DomainRateLimiter.wait_turn",
                before=f"queued:{bucket}", after=f"granted:{bucket}:waited={waited:.4f}s",
                receipt_id=f"rate-limit:{bucket}:{now:.4f}", effective=True,
                detail={"host": bucket, "waited_s": waited, "interval_s": interval},
            )
            return waited


def _ensure_real_browser_bridge() -> None:
    global BridgeAttachResult, PersistentSwarmBrowser, UserBrowserSession, acquire_real_browser
    if acquire_real_browser is not None:
        return
    try:
        from fractalpus.ghost_hands import real_browser_bridge as _rbb
    except ImportError:
        return
    BridgeAttachResult = getattr(_rbb, "BridgeAttachResult", None)
    PersistentSwarmBrowser = getattr(_rbb, "PersistentSwarmBrowser", None)
    UserBrowserSession = getattr(_rbb, "UserBrowserSession", None)
    acquire_real_browser = getattr(_rbb, "acquire_real_browser", None)


def _ensure_hybrid_dispatch_extras() -> None:
    global UniversalWebGrounder, detect_human_handoff
    if UniversalWebGrounder is not None and detect_human_handoff is not None:
        return
    try:
        from fractalpus.ghost_hands import hybrid_dispatch as _hd
    except ImportError:
        return
    UniversalWebGrounder = UniversalWebGrounder or getattr(_hd, "UniversalWebGrounder", None)
    detect_human_handoff = detect_human_handoff or getattr(_hd, "detect_human_handoff", None)


def _load_jev_classify_capsule() -> Callable[..., dict[str, Any]] | None:
    global _JEV_CLASSIFY_FN, _JEV_LOAD_ATTEMPTED
    if _JEV_LOAD_ATTEMPTED:
        return _JEV_CLASSIFY_FN
    _JEV_LOAD_ATTEMPTED = True
    parser_path = Path(__file__).resolve().parents[2] / "scripts" / "cul_jev_parser.py"
    if not parser_path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("fractalpus._cul_jev_parser", parser_path)
        if spec and spec.loader:
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            if callable(fn := getattr(module, "classify_capsule", None)):
                _JEV_CLASSIFY_FN = fn
    except Exception as exc:
        logger.warning("Failed to load Jev parser from %s: %s", parser_path, exc)
    return _JEV_CLASSIFY_FN


def fence_untrusted_web_content(text: str, *, url: str = "", title: str = "") -> str:
    """Wrap untrusted web text in neutralizable prompt-injection fence markers."""
    lines = []
    if safe_url := str(url or "").replace("\r", " ").replace("\n", " ").strip():
        lines.append(f"URL: {safe_url}")
    if safe_title := str(title or "").replace("\r", " ").replace("\n", " ").strip():
        lines.append(f"Title: {safe_title}")
    lines.append(str(text or ""))
    return _tier_policy_fence_untrusted_web_content("\n".join(lines), source_url="")


@dataclass(frozen=True)
class _FallbackHandoffSignal:
    required: bool
    status: str
    category: str
    reason: str
    url: str
    title: str
    markers: tuple[str, ...]
    user_hint: str

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "markers": list(self.markers)}


def _fallback_detect_human_handoff(
    *, url: str = "", title: str = "", html: str = "", text: str = "", status_code: int | None = None
) -> _FallbackHandoffSignal:
    """Detect the 5 immutable hard walls or HTTP 401/403/407 via ``browser_executor``."""
    if status_code in (401, 403, 407):
        cat = "access_denied" if status_code == 403 else "auth_required"
        return _FallbackHandoffSignal(
            True, STATUS_HUMAN_HANDOFF_REQUIRED, cat, f"HTTP {status_code} access/auth gate detected",
            url, title, (f"http_{status_code}",),
            f"Resolve HTTP {status_code} authentication/access check manually in your browser.",
        )
    sample = f"{title}\n{(html or '')[:20000]}\n{(text or '')[:10000]}"
    wall = detect_immutable_wall(sample, url=url, status_code=status_code)
    legacy = detect_challenge_wall(sample, url=url) if wall is None else None
    if wall is not None or legacy is not None:
        cat = wall if wall in IMMUTABLE_HARD_WALLS else (legacy or "captcha_or_turnstile").lower()
        return _FallbackHandoffSignal(
            True, STATUS_HUMAN_HANDOFF_REQUIRED, cat, f"Immutable hard wall detected: {cat}",
            url, title, (cat,), _WALL_HINT_MAP.get(cat, "Complete the security check manually in your browser."),
        )
    return _FallbackHandoffSignal(False, STATUS_OK, "", "", url, title, (), "")


def _inspect_handoff(
    *, url: str = "", title: str = "", html: str = "", text: str = "", status_code: int | None = None
) -> Any:
    if status_code in (401, 403, 407):
        return _fallback_detect_human_handoff(url=url, title=title, html=html, text=text, status_code=status_code)
    _ensure_hybrid_dispatch_extras()
    detector = detect_human_handoff if callable(detect_human_handoff) else _fallback_detect_human_handoff
    try:
        if "status_code" in inspect.signature(detector).parameters:
            return detector(url=url, title=title, html=html, text=text, status_code=status_code)
    except (TypeError, ValueError):
        pass
    return detector(url=url, title=title, html=html, text=text)


def _normalized_hostname(url: str) -> str:
    host = (urlparse((url or "").strip()).hostname or "").strip().rstrip(".").lower()
    return host[1:-1] if host.startswith("[") and host.endswith("]") else host


def _parse_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _is_loopback_host(host: str) -> bool:
    if not host:
        return False
    if host == "localhost" or host.endswith((".localhost", ".local")):
        return True
    ip = _parse_ip(host)
    if ip is None:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def _check_ip_literal(ip_raw: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_loopback: bool, url: str) -> None:
    ip = ip_raw.ipv4_mapped if isinstance(ip_raw, ipaddress.IPv6Address) and ip_raw.ipv4_mapped else ip_raw
    if str(ip).lower() in _CLOUD_METADATA_IPS:
        raise BlockedOriginError(f"{BLOCKED_SSRF_MARKER}: Cloud metadata endpoint blocked: {url!r}")
    if isinstance(ip, ipaddress.IPv4Address) and (ip in _LINK_LOCAL_V4_NET or ip in _CGNAT_NET):
        raise BlockedOriginError(f"{BLOCKED_SSRF_MARKER}: Non-public IP blocked: {url!r}")
    if ip.is_loopback:
        if not allow_loopback:
            raise BlockedOriginError(f"{BLOCKED_SSRF_MARKER}: Loopback address blocked: {url!r}")
        return
    if ip.is_private or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        raise BlockedOriginError(f"{BLOCKED_SSRF_MARKER}: Non-public IP address blocked: {url!r}")


def _validate_url_ssrf(
    url: str, *, allow_public_https: bool, allow_public_http: bool, allow_loopback: bool, explicit_allowed_origins: frozenset[str]
) -> str:
    raw = (url or "").strip()
    scheme = (urlparse(raw).scheme or "").lower()
    if scheme not in ("http", "https"):
        raise BlockedOriginError(f"{BLOCKED_SSRF_MARKER}: Unsupported URL scheme blocked: {scheme!r}")
    host = _normalized_hostname(raw)
    if not host:
        raise BlockedOriginError(f"{BLOCKED_SSRF_MARKER}: URL missing valid hostname: {url!r}")
    norm_origin = _normalize_origin(raw)
    if host in _CLOUD_METADATA_HOSTS or host in _CLOUD_METADATA_IPS:
        raise BlockedOriginError(f"{BLOCKED_SSRF_MARKER}: Cloud metadata host blocked: {url!r}")
    if norm_origin in explicit_allowed_origins:
        return norm_origin
    if _is_loopback_host(host):
        if not allow_loopback:
            raise BlockedOriginError(f"{BLOCKED_SSRF_MARKER}: Loopback origin blocked: {url!r}")
        return norm_origin
    if (ip_obj := _parse_ip(host)) is not None:
        _check_ip_literal(ip_obj, allow_loopback=allow_loopback, url=url)
    if scheme == "http" and not allow_public_http:
        raise BlockedOriginError(f"{BLOCKED_SSRF_MARKER}: Public HTTP origin blocked (HTTPS required): {url!r}")
    if scheme == "https" and not allow_public_https:
        raise BlockedOriginError(f"{BLOCKED_SSRF_MARKER}: Public HTTPS origin not permitted: {url!r}")
    return norm_origin


def _validate_redirect_hop_ssrf(
    hop_url: str,
    *,
    previous_url: str = "",
    allow_public_https: bool = True,
    allow_public_http: bool = False,
    allow_loopback: bool = False,
    explicit_allowed_origins: frozenset[str] = frozenset(),
    block_https_downgrade: bool = True,
    dns_resolver: Callable[[str], Sequence[str]] | None = None,
    loopback_grant: SignedLoopbackGrant | None = None,
) -> tuple[str, str]:
    raw = (hop_url or "").strip()
    scheme = (urlparse(raw).scheme or "").lower()
    if scheme not in ("http", "https"):
        raise SsrfBlockedError(f"{BLOCKED_SSRF_MARKER}: Unsupported redirect URL scheme blocked: {scheme!r}")
    host = _normalized_hostname(raw)
    if not host:
        raise SsrfBlockedError(f"{BLOCKED_SSRF_MARKER}: Redirect URL missing valid hostname: {hop_url!r}")
    if host in _CLOUD_METADATA_HOSTS or host in _CLOUD_METADATA_IPS:
        raise SsrfBlockedError(f"{BLOCKED_SSRF_MARKER}: Cloud metadata host blocked on redirect: {hop_url!r}")
    prev_scheme = (urlparse((previous_url or "").strip()).scheme or "").lower()
    if block_https_downgrade and prev_scheme == "https" and scheme == "http":
        raise SsrfBlockedError(f"{BLOCKED_SSRF_MARKER}: HTTPS to HTTP downgrade blocked: {previous_url!r} -> {hop_url!r}")
    norm_origin, is_loopback, ip_obj = _normalize_origin(raw), _is_loopback_host(host), _parse_ip(host)
    is_explicit = norm_origin in explicit_allowed_origins
    if not is_explicit:
        if is_loopback:
            if not allow_loopback and loopback_grant is None:
                raise SsrfBlockedError(f"{BLOCKED_SSRF_MARKER}: Loopback redirect origin blocked: {hop_url!r}")
        else:
            if ip_obj is not None:
                try:
                    _check_ip_literal(ip_obj, allow_loopback=allow_loopback, url=hop_url)
                except BlockedOriginError as exc:
                    raise SsrfBlockedError(str(exc)) from exc
            if scheme == "http" and not allow_public_http:
                raise BlockedOriginError(f"{BLOCKED_SSRF_MARKER}: Public HTTP redirect blocked: {hop_url!r}")
            if scheme == "https" and not allow_public_https:
                raise BlockedOriginError(f"{BLOCKED_SSRF_MARKER}: Public HTTPS redirect not permitted: {hop_url!r}")
    if is_loopback and loopback_grant is None:
        return norm_origin, (str(ip_obj) if ip_obj is not None else "127.0.0.1")
    if dns_resolver is not None or loopback_grant is not None or (not is_explicit and not is_loopback):
        res = validate_headless_browse_url(raw, loopback_grant=loopback_grant, dns_resolver=dns_resolver)
        pinned = str(res[3]) if isinstance(res, tuple) and len(res) >= 4 else str(res) if isinstance(res, str) else str(getattr(res, "pinned_ip", ip_obj or ""))
        return norm_origin, pinned
    return norm_origin, (str(ip_obj) if ip_obj is not None else "")


@dataclass(frozen=True)
class TabActionStep:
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
        norm = str(self.action or "").strip().lower()
        if norm not in SUPPORTED_TAB_ACTIONS:
            raise ValueError(f"Unsupported tab action {self.action!r}; expected one of {sorted(SUPPORTED_TAB_ACTIONS)}")
        object.__setattr__(self, "action", norm)
        object.__setattr__(self, "params", dict(self.params) if self.params else {})

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TabActionStep:
        return cls(
            action=str(data.get("action", "")), target=str(data.get("target", "")),
            value=str(data.get("value", "")), selector=str(data.get("selector", "")),
            x=float(data["x"]) if data.get("x") is not None else None,
            y=float(data["y"]) if data.get("y") is not None else None,
            delta_y=float(data.get("delta_y", 300.0)), timeout_s=float(data.get("timeout_s", 10.0)),
            params=dict(data.get("params") or {}),
        )


@dataclass(frozen=True)
class TabTaskSpec:
    tab_id: str
    url: str
    query: str = ""
    steps: tuple[TabActionStep, ...] = ()
    deadline_s: float = DEFAULT_TAB_DEADLINE_S
    capture_screenshot: bool = False
    capture_ax_tree: bool = False
    extract_format: str = "markdown"

    def __post_init__(self) -> None:
        coerced: list[TabActionStep] = []
        for item in self.steps or ():
            if isinstance(item, TabActionStep):
                coerced.append(item)
            elif isinstance(item, Mapping):
                coerced.append(TabActionStep.from_dict(item))
            else:
                raise TypeError(f"TabTaskSpec.steps entries must be TabActionStep or Mapping, got {type(item).__name__}")
        object.__setattr__(self, "steps", tuple(coerced))

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "steps": [s.to_dict() for s in self.steps]}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, index: int = 0) -> TabTaskSpec:
        steps = tuple(s if isinstance(s, TabActionStep) else TabActionStep.from_dict(s) for s in (data.get("steps") or ()))
        return cls(
            tab_id=str(data.get("tab_id") or f"tab-{index + 1}"), url=str(data.get("url", "")),
            query=str(data.get("query", "")), steps=steps,
            deadline_s=float(data.get("deadline_s", DEFAULT_TAB_DEADLINE_S)),
            capture_screenshot=bool(data.get("capture_screenshot", False)),
            capture_ax_tree=bool(data.get("capture_ax_tree", False)),
            extract_format=str(data.get("extract_format", "markdown")),
        )


@dataclass(frozen=True)
class TabTaskResult:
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
        return asdict(self)


@dataclass(frozen=True)
class WebSwarmReport:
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
        return {**asdict(self), "preserved_handoff_target_ids": list(self.preserved_handoff_target_ids), "results": [r.to_dict() for r in self.results]}


def _eval_value(resp: Any) -> Any:
    result = resp.get("result") if isinstance(resp, Mapping) else None
    if isinstance(result, Mapping):
        inner = result.get("result")
        if isinstance(inner, Mapping) and "value" in inner:
            return inner.get("value")
        if "value" in result:
            return result.get("value")
    return None


def _build_snapshot_js() -> str:
    return (
        "(() => ({url:String(window.location?window.location.href:''),title:String(document.title||''),"
        "text:String(document.body?(document.body.innerText||document.body.textContent||''):''),"
        "html:String(document.documentElement?document.documentElement.outerHTML.slice(0,60000):'')}))()"
    )


def _build_extract_js(fmt: str) -> str:
    clean_fmt = (fmt or "markdown").strip().lower()
    if clean_fmt == "dom":
        return "(() => String(document.documentElement ? document.documentElement.outerHTML : ''))()"
    if clean_fmt == "text":
        return "(() => String(document.body ? (document.body.innerText || document.body.textContent || '') : ''))()"
    if clean_fmt == "json":
        return (
            "(() => {const headings=Array.from(document.querySelectorAll('h1,h2,h3')).slice(0,40)"
            ".map(h=>(h.innerText||h.textContent||'').trim()).filter(Boolean);"
            "const links=Array.from(document.querySelectorAll('a[href]')).slice(0,40)"
            ".map(a=>({text:(a.innerText||a.textContent||'').trim(),href:a.href}));"
            "const text=String(document.body?(document.body.innerText||document.body.textContent||''):'');"
            "return {url:String(location.href||''),title:String(document.title||''),headings,links,text:text.slice(0,20000)};})()"
        )
    return (
        "(() => {const t0=String(document.title||'').trim();const p=t0?['# '+t0]:[];"
        "for(const n of document.querySelectorAll('h1,h2,h3,p,li,pre')){"
        "const t=(n.innerText||n.textContent||'').replace(/\\s+/g,' ').trim();if(!t)continue;"
        "const g=n.tagName.toLowerCase();p.push(g==='h1'?'# '+t:g==='h2'?'## '+t:g==='h3'?'### '+t:g==='li'?'- '+t:t);"
        "if(p.length>=200)break;}if(p.length<=1){const b=String(document.body?(document.body.innerText||document.body.textContent||''):'').trim();if(b)p.push(b);}"
        "return p.join('\\n\\n');})()"
    )


def _build_resolve_element_js(selector: str, target: str) -> str:
    return (
        f"(() => {{const sel={json.dumps(selector)};const target={json.dumps(target)};let el=null;"
        "if(sel){el=document.querySelector(sel);}else if(target){const i=target.indexOf(':');"
        "const role=i>=0?target.slice(0,i).trim().toLowerCase():'';"
        "const name=(i>=0?target.slice(i+1):target).trim().toLowerCase();"
        "const cs=role?Array.from(document.querySelectorAll(`[role=\"${role}\"], ${role}`))"
        ":Array.from(document.querySelectorAll('button,a,input,textarea,select,[role=\"button\"],[role=\"link\"],[role=\"textbox\"]'));"
        "el=cs.find(c=>{const a=(c.getAttribute('aria-label')||'').trim().toLowerCase();"
        "const x=(c.innerText||c.textContent||c.value||'').replace(/\\s+/g,' ').trim().toLowerCase();"
        "return !name||a===name||x===name||x.includes(name);})||null;}"
        "if(!el)return{ok:false,error:'element not found'};"
        "if(typeof el.scrollIntoView==='function')el.scrollIntoView({block:'center',inline:'center'});"
        "if(typeof el.focus==='function')el.focus();const r=el.getBoundingClientRect();"
        "return{ok:r.width>0&&r.height>0,x:r.left+r.width/2,y:r.top+r.height/2,width:r.width,height:r.height};})()"
    )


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
        allow_public_https: bool = True,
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
        ops_dir: Path | str | None = None,
    ) -> None:
        if max_tabs is not None and int(max_tabs) < MIN_SWARM_TABS:
            raise ValueError(f"max_tabs must be >= {MIN_SWARM_TABS} or None, got {max_tabs!r}")
        self.max_tabs: int | None = int(max_tabs) if max_tabs is not None else None
        self.max_per_domain = max(1, int(max_per_domain))
        self.browser_mode = str(browser_mode or "persistent_profile").strip().lower()
        self.allow_live_browser_attach = bool(allow_live_browser_attach)
        self.cdp_port, self.cdp_url = cdp_port, cdp_url
        self.profile_dir = Path(profile_dir) if profile_dir is not None else None
        self.visible, self.offscreen = bool(visible), bool(offscreen)
        self.allow_public_https, self.allow_public_http, self.allow_loopback = bool(allow_public_https), bool(allow_public_http), bool(allow_loopback)
        self._explicit_allowed_origins: frozenset[str] = frozenset(n for item in allowed_origins if (n := _normalize_origin(item)))
        self.transport, self.browser_ws_url = transport, browser_ws_url
        self.vision_pyramid, self.jev_distiller, self.jev_live = vision_pyramid, jev_distiller, bool(jev_live)
        self.focus_probe = focus_probe if focus_probe is not None else get_foreground_window
        self.owned_pids = tuple(int(p) for p in owned_pids) if owned_pids is not None else None
        self.default_deadline_s = max(0.1, float(default_deadline_s))
        self.preserve_handoff_tabs = bool(preserve_handoff_tabs)
        self.ax_tree_depth = max(1, int(ax_tree_depth))
        self.screenshot_format = str(screenshot_format or DEFAULT_SCREENSHOT_FORMAT).strip().lower()
        self.screenshot_quality = int(screenshot_quality)
        self.max_429_retries = max(0, int(max_429_retries))
        self.min_free_ram_mb, self.est_ram_per_tab_mb = max(0, int(min_free_ram_mb)), max(1, int(est_ram_per_tab_mb))
        self.memory_probe = memory_probe if memory_probe is not None else _get_os_free_ram_mb
        self.memory_backpressure_poll_s = max(0.001, float(memory_backpressure_poll_s))
        self.ops_dir = Path(ops_dir) if ops_dir is not None else None
        self._sleep_fn = sleep_fn if sleep_fn is not None else asyncio.sleep
        self._clock_fn = clock_fn if clock_fn is not None else time.monotonic
        self._jitter_fn = jitter_fn if jitter_fn is not None else (lambda span: random.uniform(0.0, max(0.0, span)))
        self._rate_limiter = DomainRateLimiter(domain_min_intervals_s, clock_fn=self._clock_fn, sleep_fn=self._sleep_fn)
        self._backoff = AIMDBackoffController(base_delay_seconds=DEFAULT_RETRY_BASE_BACKOFF_S)
        self._governor = DynamicConcurrencyGovernor(per_tab_ram_mb=float(self.est_ram_per_tab_mb))
        self._net_responses: dict[str, dict[str, Any]] = {}
        self._cmd_ids = itertools.count(100000)

        self._allowlist_supports_ssrf = "allow_public_https" in inspect.signature(TargetAllowlist.__init__).parameters
        if allowlist is not None:
            self._allowlist, self._using_internal_allowlist = allowlist, False
        elif self._allowlist_supports_ssrf:
            self._allowlist = TargetAllowlist(
                allowed_origins=allowed_origins, allow_public_https=self.allow_public_https,
                allow_public_http=self.allow_public_http, allow_loopback=self.allow_loopback,
            )
            self._using_internal_allowlist = True
        else:
            self._allowlist = TargetAllowlist(
                allowed_origins=allowed_origins,
                allow_all_origins=(self.allow_public_https or self.allow_public_http or self.allow_loopback),
            )
            self._using_internal_allowlist = True

    @staticmethod
    def _emit(action: str, consumer: str, mechanism: str, before: str, after: str, receipt: str, *, effective: bool = True, crash_count: int = 0, **detail: Any) -> None:
        _emit_cul_decision_effect(
            action=action, consumer_id=consumer, activation_mechanism=mechanism,
            before=before, after=after, receipt_id=receipt, effective=effective,
            crash_count=crash_count, detail=detail,
        )

    def _make_result(self, task: TabTaskSpec, *, status: str, start_ns: int, error: str | None = None, handoff: dict[str, Any] | None = None, tab_preserved_open: bool = False, **kw: Any) -> TabTaskResult:
        final_url = kw.pop("final_url", "") or task.url
        title = kw.pop("title", "")
        extracted_text = kw.pop("extracted_text", "")
        return TabTaskResult(
            tab_id=task.tab_id, url=task.url, final_url=final_url, title=title, status=status,
            elapsed_s=round((time.perf_counter_ns() - start_ns) / 1e9, 4),
            extracted_text=extracted_text, fenced_content=fence_untrusted_web_content(extracted_text, url=final_url, title=title),
            handoff=handoff, error=error, tab_preserved_open=tab_preserved_open,
            steps_completed=kw.pop("steps_completed", 0), **kw,
        )

    def _resolve_effective_max_tabs(self, requested_max_tabs: int | None, task_count: int) -> int:
        if requested_max_tabs is not None:
            parsed = int(requested_max_tabs)
            if parsed < MIN_SWARM_TABS:
                self._emit("resolve_effective_max_tabs", "fractalpus.ghost_hands.web_swarm.WebSwarmOrchestrator._run_tasks_with_max_tabs", "WebSwarmOrchestrator._resolve_effective_max_tabs", f"requested={requested_max_tabs},tasks={task_count}", f"invalid_max_tabs:{requested_max_tabs}", f"max-tabs:invalid:{requested_max_tabs}:{task_count}", effective=False, requested=requested_max_tabs, task_count=task_count)
                raise ValueError(f"max_tabs must be >= {MIN_SWARM_TABS} or None, got {requested_max_tabs!r}")
            resolved, receipt = parsed, f"max-tabs:{requested_max_tabs}:{parsed}:{task_count}"
        else:
            try:
                pv = self.memory_probe()
                free_mb = int(pv) if pv is not None else None
            except Exception:
                free_mb = None
            if free_mb is None:
                resolved = self._governor.compute_concurrency(max(1, task_count)) if task_count > 0 else 1
            elif free_mb <= self.min_free_ram_mb:
                resolved = 1
            else:
                ram_budget = max(1, (free_mb - self.min_free_ram_mb) // self.est_ram_per_tab_mb)
                resolved = ram_budget if task_count <= 0 else max(1, min(task_count, ram_budget))
            receipt = f"max-tabs:auto:{resolved}:{task_count}"
        self._emit("resolve_effective_max_tabs", "fractalpus.ghost_hands.web_swarm.WebSwarmOrchestrator._run_tasks_with_max_tabs", "WebSwarmOrchestrator._resolve_effective_max_tabs", f"requested={requested_max_tabs},tasks={task_count}", f"resolved={resolved}", receipt, effective=True, requested=requested_max_tabs, resolved=resolved, task_count=task_count)
        return resolved

    def _validate_hop(self, hop_url: str, *, previous_url: str = "", **kw: Any) -> tuple[str, str]:
        return _validate_redirect_hop_ssrf(
            hop_url, previous_url=previous_url, allow_public_https=self.allow_public_https,
            allow_public_http=self.allow_public_http, allow_loopback=self.allow_loopback,
            explicit_allowed_origins=self._explicit_allowed_origins, **kw,
        )

    def _handle_cdp_event(self, event: Mapping[str, Any]) -> None:
        if not isinstance(event, Mapping):
            return
        method, session_id, params = event.get("method"), str(event.get("sessionId") or ""), event.get("params") or {}
        if not session_id or not isinstance(params, Mapping):
            return
        if method == "Network.requestWillBeSent":
            rr, req = params.get("redirectResponse"), params.get("request")
            redirect_to = str(req.get("url") or "") if isinstance(req, Mapping) else ""
            if isinstance(rr, Mapping) and redirect_to:
                try:
                    self._validate_hop(redirect_to, previous_url=str(rr.get("url") or ""))
                except BlockedOriginError as exc:
                    self._net_responses.setdefault(session_id, {})["ssrf_error"] = str(exc)
            return
        if method != "Network.responseReceived" or params.get("type") not in (None, "Document"):
            return
        resp = params.get("response") or {}
        if not isinstance(resp, Mapping):
            return
        raw_st = resp.get("status")
        status_int = int(raw_st) if isinstance(raw_st, (int, float)) and not isinstance(raw_st, bool) else None
        resp_url = str(resp.get("url") or "")
        existing = self._net_responses.get(session_id)
        ssrf_error = existing.get("ssrf_error") if isinstance(existing, Mapping) else None
        if status_int in (301, 302, 303, 307, 308) and (loc := _extract_header_ci(resp.get("headers"), "location")):
            try:
                self._validate_hop(urljoin(resp_url, loc) if resp_url else loc, previous_url=resp_url)
            except BlockedOriginError as exc:
                ssrf_error = str(exc)
        entry: dict[str, Any] = {"status_code": status_int, "retry_after_raw": _extract_header_ci(resp.get("headers"), "retry-after"), "url": resp_url}
        if ssrf_error:
            entry["ssrf_error"] = ssrf_error
        self._net_responses[session_id] = entry

    def _extract_nav_http_meta(self, session_id: str, nav_resp: Any) -> tuple[int | None, str | None]:
        status_code, retry_after_raw = None, None
        if isinstance(net := self._net_responses.get(session_id), Mapping):
            if isinstance(net.get("status_code"), int):
                status_code = int(net["status_code"])
            if net.get("retry_after_raw") is not None:
                retry_after_raw = str(net["retry_after_raw"])
        result = nav_resp.get("result") if isinstance(nav_resp, Mapping) else None
        if isinstance(result, Mapping):
            for key in ("httpStatus", "statusCode", "status"):
                raw_st = result.get(key)
                if status_code is None and isinstance(raw_st, (int, float)) and not isinstance(raw_st, bool):
                    status_code = int(raw_st)
            if retry_after_raw is None:
                retry_after_raw = str(result["retryAfter"]).strip() if result.get("retryAfter") is not None else _extract_header_ci(result.get("headers"), "retry-after")
        return status_code, retry_after_raw

    async def _probe_navigation_status_fallback(self, manager: CDPChannelManager, session_id: str, *, timeout: float = 2.0) -> int | None:
        try:
            resp = await manager.send_command(
                session_id, "Runtime.evaluate",
                {"expression": "performance.getEntriesByType('navigation')[0]?.responseStatus ?? null", "returnByValue": True},
                timeout=max(0.5, min(2.0, timeout)),
            )
            val = _eval_value(resp)
            return int(val) if isinstance(val, (int, float)) and not isinstance(val, bool) and int(val) > 0 else None
        except Exception:
            return None

    def _next_cmd_id(self) -> int:
        return next(self._cmd_ids)

    def _check_url_allowed(self, url: str) -> str:
        host = _normalized_hostname(url)
        try:
            if self._using_internal_allowlist or not self._allowlist_supports_ssrf:
                origin = _validate_url_ssrf(url, allow_public_https=self.allow_public_https, allow_public_http=self.allow_public_http, allow_loopback=self.allow_loopback, explicit_allowed_origins=self._explicit_allowed_origins)
            elif not (origin := _normalize_origin(url)):
                raise BlockedOriginError(f"{BLOCKED_SSRF_MARKER}: Invalid URL origin: {url!r}")
            if self._allowlist.allowed_target_ids is None:
                self._allowlist.check_target("pending_tab", origin)
        except (BlockedOriginError, PermissionDeniedError) as exc:
            self._emit("check_url_allowed", "fractalpus.ghost_hands.web_swarm.WebSwarmOrchestrator._execute_tab_task", "WebSwarmOrchestrator._check_url_allowed", f"unchecked:{host or 'invalid'}", f"blocked:{type(exc).__name__}", f"url-check:blocked:{host or 'invalid'}:{type(exc).__name__}", effective=False, crash_count=1, host=host, error_type=type(exc).__name__)
            raise
        self._emit("check_url_allowed", "fractalpus.ghost_hands.web_swarm.WebSwarmOrchestrator._execute_tab_task", "WebSwarmOrchestrator._check_url_allowed", f"unchecked:{host or 'invalid'}", f"allowed:{origin}", f"url-check:allowed:{origin}", effective=True, origin=origin, host=host)
        return origin

    def validate_redirect_chain(self, urls: Sequence[str], *, dns_resolver: Callable[[str], Sequence[str]] | None = None, loopback_grant: SignedLoopbackGrant | None = None, block_https_downgrade: bool = True) -> list[tuple[str, str]]:
        """Validate a sequence of redirect hop URLs against SSRF, downgrade, and DNS-pinning."""
        results: list[tuple[str, str]] = []
        failed_idx = -1
        try:
            for idx, hop_url in enumerate(urls):
                failed_idx = idx
                results.append(self._validate_hop(hop_url, previous_url=urls[idx - 1] if idx > 0 else "", block_https_downgrade=block_https_downgrade, dns_resolver=dns_resolver, loopback_grant=loopback_grant))
        except (BlockedOriginError, SsrfBlockedError) as exc:
            self._emit("validate_redirect_chain", "fractalpus.ghost_hands.web_swarm.WebSwarmOrchestrator.validate_redirect_chain", "WebSwarmOrchestrator.validate_redirect_chain", f"hops={len(urls)}:unvalidated", f"blocked:hop={failed_idx}:{type(exc).__name__}", f"redirect-chain:blocked:{len(urls)}:{failed_idx}", effective=False, crash_count=1, hops=len(urls), failed_hop=failed_idx, error_type=type(exc).__name__)
            raise
        self._emit("validate_redirect_chain", "fractalpus.ghost_hands.web_swarm.WebSwarmOrchestrator.validate_redirect_chain", "WebSwarmOrchestrator.validate_redirect_chain", f"hops={len(urls)}:unvalidated", f"validated={len(results)}", f"redirect-chain:ok:{len(results)}", effective=True, hops=len(urls), validated=len(results))
        return results

    def _distill_with_jev(self, *, final_url: str, title: str, extracted_text: str, query: str, jev_live: bool | None = None) -> dict[str, Any] | None:
        capsule, eff_q, t0 = {"url": final_url, "title": title, "text": extracted_text}, query or title or final_url, time.perf_counter_ns()
        if self.jev_distiller is not None:
            raw = self.jev_distiller(capsule, eff_q)
            out = dict(raw) if isinstance(raw, Mapping) else {"result": raw}
        else:
            if (fn := _load_jev_classify_capsule()) is None:
                return None
            out = dict(fn(capsule, eff_q, live=self.jev_live if jev_live is None else bool(jev_live)))
        raw_chars = int(out.get("raw_chars", len(extracted_text)))
        snippet = str(out.get("snippet", extracted_text[:240] if self.jev_distiller is not None else ""))
        capsule_chars = int(out.get("capsule_chars", len(snippet) if self.jev_distiller is not None else 0))
        return {
            **out, "latency_ms": float(out.get("latency_ms", round((time.perf_counter_ns() - t0) / 1e6, 3))),
            "category": str(out.get("category", "relevant")), "score": float(out.get("score", 0.5 if self.jev_distiller is not None else 0.0)),
            "snippet": snippet, "raw_chars": raw_chars, "capsule_chars": capsule_chars,
            "reduction_pct": round(max(0.0, min(100.0, (1.0 - capsule_chars / raw_chars) * 100.0)), 2) if raw_chars > 0 else 0.0,
        }

    async def _send_browser_command(self, transport: CDPTransport, method: str, params: dict[str, Any] | None = None, *, timeout: float = 10.0) -> dict[str, Any]:
        resp = await asyncio.wait_for(transport.send({"id": self._next_cmd_id(), "method": method, "params": dict(params or {})}), timeout=timeout)
        if isinstance(resp, Mapping) and "error" in resp:
            raise BridgeError(f"Browser CDP {method} failed: {resp['error']}")
        return dict(resp) if isinstance(resp, Mapping) else {}

    async def _open_tab_session(self, transport: CDPTransport, manager: CDPChannelManager, origin: str, url: str, *, timeout: float = 10.0) -> tuple[str, CDPTabSession | None]:
        tid = str(((await self._send_browser_command(transport, "Target.createTarget", {"url": "about:blank", "background": True}, timeout=timeout)).get("result") or {}).get("targetId") or "").strip()
        if not tid:
            raise BridgeError("Target.createTarget returned empty targetId")
        try:
            sid = str(((await self._send_browser_command(transport, "Target.attachToTarget", {"targetId": tid, "flatten": True}, timeout=timeout)).get("result") or {}).get("sessionId") or "").strip()
            if not sid:
                raise BridgeError("Target.attachToTarget returned empty sessionId")
            session = manager.register_tab(tid, sid, origin, url=url)
            try:
                await manager.send_command(sid, "Emulation.setFocusEmulationEnabled", {"enabled": True}, timeout=min(timeout, 3.0))
            except Exception:
                pass
            return tid, session
        except Exception:
            await self._close_target_best_effort(transport, tid)
            raise

    async def _wait_for_js_predicate(self, manager: CDPChannelManager, session_id: str, expression: str, *, timeout: float) -> bool:
        deadline = time.monotonic() + max(0.1, timeout)
        while True:
            if bool(_eval_value(await manager.send_command(session_id, "Runtime.evaluate", {"expression": expression, "returnByValue": True}, timeout=max(0.5, min(2.0, timeout))))):
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.05)

    async def _wait_for_ready_state(self, manager: CDPChannelManager, session_id: str, *, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + max(0.1, min(timeout, 5.0))
        while time.monotonic() < deadline:
            try:
                ready = _eval_value(await manager.send_command(session_id, "Runtime.evaluate", {"expression": "document.readyState", "returnByValue": True}, timeout=max(0.1, min(2.0, deadline - time.monotonic()))))
            except Exception:
                return
            if not isinstance(ready, str) or ready == "complete":
                return
            await asyncio.sleep(0.05)

    async def _capture_screenshot_no_focus_stall(self, manager: CDPChannelManager, session_id: str, *, fmt: str | None = None, quality: int | None = None, timeout: float = 10.0) -> bytes:
        eff_fmt = str(self.screenshot_format if fmt is None else fmt).strip().lower()
        params: dict[str, Any] = {"format": eff_fmt, **({"quality": int(self.screenshot_quality if quality is None else quality)} if eff_fmt != "png" else {})}
        try:
            await manager.send_command(session_id, "Emulation.setFocusEmulationEnabled", {"enabled": False}, timeout=min(timeout, 3.0))
        except Exception:
            pass
        try:
            data_b64 = str(((await manager.send_command(session_id, "Page.captureScreenshot", params, timeout=timeout)).get("result") or {}).get("data") or "")
            return base64.b64decode(data_b64) if data_b64 else b""
        finally:
            try:
                await manager.send_command(session_id, "Emulation.setFocusEmulationEnabled", {"enabled": True}, timeout=min(timeout, 3.0))
            except Exception:
                pass

    async def _close_target_best_effort(self, transport: CDPTransport, target_id: str) -> None:
        if target_id:
            try:
                await self._send_browser_command(transport, "Target.closeTarget", {"targetId": target_id}, timeout=5.0)
            except Exception as exc:
                logger.debug("Fallback Target.closeTarget failed for %s: %s", target_id, exc)

    async def _take_snapshot(self, manager: CDPChannelManager, session_id: str, *, timeout: float = 8.0) -> dict[str, str]:
        val = _eval_value(await manager.send_command(session_id, "Runtime.evaluate", {"expression": _build_snapshot_js(), "returnByValue": True}, timeout=timeout))
        return {k: str(val.get(k) or "") for k in ("url", "title", "text", "html")} if isinstance(val, Mapping) else {"url": "", "title": "", "text": "", "html": ""}

    async def _navigate_with_policy(self, manager: CDPChannelManager, session_id: str, nav_url: str, *, timeout: float, tab_deadline_at: float) -> tuple[int | None, int, float | None]:
        """Navigate with domain rate limiting and HTTP 429 Retry-After backoff via ``browser_executor``."""
        host, retry_count, last_ra = _normalized_hostname(nav_url), 0, None
        while True:
            check_kill_switch(self.ops_dir)
            await self._rate_limiter.wait_turn(host)
            self._net_responses.pop(session_id, None)
            nav_resp = await manager.send_command(session_id, "Page.navigate", {"url": nav_url}, timeout=min(timeout, max(0.5, tab_deadline_at - float(self._clock_fn()))))
            if isinstance(net := self._net_responses.get(session_id), Mapping) and net.get("ssrf_error"):
                raise SsrfBlockedError(str(net["ssrf_error"]))
            status_code, ra_raw = self._extract_nav_http_meta(session_id, nav_resp)
            if status_code is None:
                status_code = await self._probe_navigation_status_fallback(manager, session_id, timeout=min(timeout, 2.0))
            if status_code != 429:
                self._backoff.record_success(host)
                return status_code, retry_count, last_ra
            last_ra = parse_retry_after(ra_raw, default_seconds=0.0, max_seconds=1e9) if ra_raw else None
            if retry_count >= self.max_429_retries:
                return 429, retry_count, last_ra
            base_delay = max(last_ra or 0.0, DEFAULT_RETRY_BASE_BACKOFF_S * (2 ** retry_count))
            delay = base_delay + max(0.0, float(self._jitter_fn(min(0.5, max(0.05, base_delay * 0.25)))))
            self._backoff.record_rate_limit(host, retry_after=delay)
            if (tab_deadline_at - float(self._clock_fn())) < delay:
                return 429, retry_count, last_ra
            retry_count += 1
            await self._sleep_fn(delay)

    def _maybe_handoff(self, task: TabTaskSpec, *, html: str, start_ns: int, target_id: str, preserved: set[str] | None, **st: Any) -> TabTaskResult | None:
        sig = _inspect_handoff(url=st["final_url"], title=st["title"], html=html, text=st["extracted_text"], status_code=st.get("http_status_code"))
        if not getattr(sig, "required", False):
            return None
        ho = sig.to_dict() if hasattr(sig, "to_dict") else dict(sig) if isinstance(sig, Mapping) else {"required": True, "status": STATUS_HUMAN_HANDOFF_REQUIRED}
        keep = bool(self.preserve_handoff_tabs)
        if keep and preserved is not None and target_id:
            preserved.add(target_id)
        return self._make_result(task, status=STATUS_HUMAN_HANDOFF_REQUIRED, start_ns=start_ns, error=str(ho.get("reason") or "human handoff required"), handoff=ho, tab_preserved_open=keep, target_id=target_id, **st)

    async def _run_single_tab_inner(self, task: TabTaskSpec, *, transport: CDPTransport, manager: CDPChannelManager, jev_distill: bool, jev_live: bool | None, start_ns: int, swarm_target_ids: set[str] | None, preserved_handoff_target_ids: set[str] | None = None) -> TabTaskResult:
        origin = self._check_url_allowed(task.url)
        target_id, session, preserve_open = "", None, False
        deadline_s = max(1.0, float(task.deadline_s or self.default_deadline_s))
        tab_deadline_at, step_timeout = float(self._clock_fn()) + deadline_s, min(10.0, deadline_s)
        st: dict[str, Any] = {
            "final_url": task.url, "title": "", "extracted_text": "", "extracted_json": None,
            "steps_completed": 0, "ax_node_count": 0, "screenshot_bytes_len": 0, "screenshot_sha256": "",
            "http_status_code": None, "retry_count": 0, "retry_after_s": None,
        }
        try:
            check_kill_switch(self.ops_dir)
            target_id, session = await self._open_tab_session(transport, manager, origin, task.url, timeout=step_timeout)
            if swarm_target_ids is not None and target_id:
                swarm_target_ids.add(target_id)
            assert session is not None
            sid = session.session_id
            try:
                await manager.send_command(sid, "Network.enable", {}, timeout=min(step_timeout, 2.0))
            except Exception:
                pass
            st["http_status_code"], st["retry_count"], st["retry_after_s"] = await self._navigate_with_policy(manager, sid, task.url, timeout=step_timeout, tab_deadline_at=tab_deadline_at)
            if st["http_status_code"] == 429:
                return self._make_result(task, status=STATUS_ERROR, start_ns=start_ns, error=f"HTTP 429 Too Many Requests after {st['retry_count']} retries", target_id=target_id, **st)
            await self._wait_for_ready_state(manager, sid, timeout=step_timeout)
            snap = await self._take_snapshot(manager, sid, timeout=step_timeout)
            st["final_url"] = snap["url"] or task.url
            if st["final_url"] not in (task.url, "about:blank"):
                self._validate_hop(st["final_url"], previous_url=task.url)
            st["title"], st["extracted_text"] = snap["title"], snap["text"]
            if ho := self._maybe_handoff(task, html=snap["html"], start_ns=start_ns, target_id=target_id, preserved=preserved_handoff_target_ids, **st):
                preserve_open = ho.tab_preserved_open
                return ho

            _ensure_hybrid_dispatch_extras()
            grounder: Any = None
            for step in task.steps:
                check_kill_switch(self.ops_dir)
                s_timeout, action, snap_ho = max(0.5, float(step.timeout_s)), step.action, None
                if action == "navigate":
                    nav_url = step.value or step.target or task.url
                    nav_origin = self._check_url_allowed(nav_url)
                    if nav_origin != session.origin:
                        session = manager.register_tab(target_id, sid, nav_origin, title=st["title"], url=nav_url)
                    ns, nr, nra = await self._navigate_with_policy(manager, sid, nav_url, timeout=s_timeout, tab_deadline_at=tab_deadline_at)
                    st["http_status_code"], st["retry_count"] = ns, st["retry_count"] + nr
                    if nra is not None:
                        st["retry_after_s"] = nra
                    if ns == 429:
                        st["final_url"] = nav_url
                        return self._make_result(task, status=STATUS_ERROR, start_ns=start_ns, error=f"HTTP 429 Too Many Requests after {st['retry_count']} retries", target_id=target_id, **st)
                    await self._wait_for_ready_state(manager, sid, timeout=s_timeout)
                    snap_ho = await self._take_snapshot(manager, sid, timeout=s_timeout)
                    st["final_url"] = snap_ho["url"] or nav_url
                    if st["final_url"] not in (nav_url, "about:blank"):
                        self._validate_hop(st["final_url"], previous_url=nav_url)
                    st["title"], st["extracted_text"] = snap_ho["title"] or st["title"], snap_ho["text"]
                elif action == "click":
                    cx, cy = step.x, step.y
                    if (cx is None or cy is None) and UniversalWebGrounder is not None:
                        try:
                            grounder = grounder or UniversalWebGrounder(vision_pyramid=self.vision_pyramid, ax_tree_depth=self.ax_tree_depth, screenshot_format=self.screenshot_format, screenshot_quality=self.screenshot_quality)
                            if (g := await grounder.ground(manager=manager, session_id=sid, target=step.target or step.selector, selector=step.selector or None, origin=session.origin, timeout=s_timeout)) is not None:
                                cx, cy = float(g.x), float(g.y)
                        except Exception as exc:
                            logger.debug("UniversalWebGrounder fallback for %s: %s", task.tab_id, exc)
                    if cx is None or cy is None:
                        res = _eval_value(await manager.send_command(sid, "Runtime.evaluate", {"expression": _build_resolve_element_js(step.selector, step.target), "returnByValue": True}, timeout=s_timeout))
                        if not isinstance(res, Mapping) or not res.get("ok"):
                            raise BridgeError(f"Click resolution failed: {res.get('error') if isinstance(res, Mapping) else 'click target not found'}")
                        cx, cy = float(res["x"]), float(res["y"])
                    for ev in ("mousePressed", "mouseReleased"):
                        await manager.send_command(sid, "Input.dispatchMouseEvent", {"type": ev, "x": cx, "y": cy, "button": "left", "clickCount": 1}, timeout=s_timeout)
                    snap_ho = await self._take_snapshot(manager, sid, timeout=s_timeout)
                    st["final_url"], st["title"] = snap_ho["url"] or st["final_url"], snap_ho["title"] or st["title"]
                    if snap_ho["text"]:
                        st["extracted_text"] = snap_ho["text"]
                elif action == "type":
                    if step.selector or step.target:
                        await manager.send_command(sid, "Runtime.evaluate", {"expression": _build_resolve_element_js(step.selector, step.target), "returnByValue": True}, timeout=s_timeout)
                    await manager.send_command(sid, "Input.insertText", {"text": step.value}, timeout=s_timeout)
                    snap_ho = await self._take_snapshot(manager, sid, timeout=s_timeout)
                    st["final_url"], st["title"] = snap_ho["url"] or st["final_url"], snap_ho["title"] or st["title"]
                    if snap_ho["text"]:
                        st["extracted_text"] = snap_ho["text"]
                elif action == "scroll":
                    await manager.send_command(sid, "Input.dispatchMouseEvent", {"type": "mouseWheel", "x": step.x if step.x is not None else 100, "y": step.y if step.y is not None else 100, "deltaX": float(step.params.get("delta_x", 0.0)), "deltaY": float(step.delta_y)}, timeout=s_timeout)
                elif action == "extract":
                    fmt = str(step.params.get("format") or task.extract_format or "markdown").lower()
                    val = _eval_value(await manager.send_command(sid, "Runtime.evaluate", {"expression": _build_extract_js(fmt), "returnByValue": True}, timeout=s_timeout))
                    if fmt == "json":
                        st["extracted_json"] = val
                        st["extracted_text"] = val["text"] if isinstance(val, Mapping) and isinstance(val.get("text"), str) else json.dumps(val, ensure_ascii=False)
                    else:
                        st["extracted_text"] = str(val or "")
                elif action == "screenshot":
                    raw_bytes = await self._capture_screenshot_no_focus_stall(manager, sid, fmt=str(step.params["format"]) if step.params.get("format") is not None else None, quality=int(step.params["quality"]) if step.params.get("quality") is not None else None, timeout=s_timeout)
                    st["screenshot_bytes_len"], st["screenshot_sha256"] = len(raw_bytes), hashlib.sha256(raw_bytes).hexdigest() if raw_bytes else ""
                elif action in ("wait_for_selector", "wait_for_text"):
                    needle = (step.selector or step.target) if action == "wait_for_selector" else (step.value or step.target)
                    expr = f"Boolean(document.querySelector({json.dumps(needle)}))" if action == "wait_for_selector" else f"String(document.body?(document.body.innerText||document.body.textContent||''):'').includes({json.dumps(needle)})"
                    if not await self._wait_for_js_predicate(manager, sid, expr, timeout=s_timeout):
                        label = f"{'Selector' if action == 'wait_for_selector' else 'Text'} not found within {s_timeout}s: {needle!r}"
                        return self._make_result(task, status=STATUS_TIMEOUT, start_ns=start_ns, error=label, **st)
                elif action == "ax_tree":
                    depth = self.ax_tree_depth if step.params.get("depth") is None else max(1, int(step.params["depth"]))
                    nodes = ((await manager.send_command(sid, "Accessibility.getFullAXTree", {"depth": depth}, timeout=s_timeout)).get("result") or {}).get("nodes")
                    st["ax_node_count"] = len(nodes) if isinstance(nodes, list) else 0
                st["steps_completed"] += 1
                if snap_ho is not None and (ho := self._maybe_handoff(task, html=snap_ho["html"], start_ns=start_ns, target_id=target_id, preserved=preserved_handoff_target_ids, **st)):
                    preserve_open = ho.tab_preserved_open
                    return ho

            if task.capture_ax_tree and st["ax_node_count"] == 0:
                nodes = ((await manager.send_command(sid, "Accessibility.getFullAXTree", {"depth": self.ax_tree_depth}, timeout=step_timeout)).get("result") or {}).get("nodes")
                st["ax_node_count"] = len(nodes) if isinstance(nodes, list) else 0
            if task.capture_screenshot and st["screenshot_bytes_len"] == 0:
                raw_bytes = await self._capture_screenshot_no_focus_stall(manager, sid, fmt=self.screenshot_format, quality=self.screenshot_quality, timeout=step_timeout)
                st["screenshot_bytes_len"], st["screenshot_sha256"] = len(raw_bytes), hashlib.sha256(raw_bytes).hexdigest() if raw_bytes else ""
            jev = self._distill_with_jev(final_url=st["final_url"], title=st["title"], extracted_text=st["extracted_text"], query=task.query, jev_live=jev_live) if jev_distill else None
            return self._make_result(task, status=STATUS_OK, start_ns=start_ns, jev_distilled=jev, target_id=target_id, **st)
        finally:
            if session is not None:
                self._net_responses.pop(session.session_id, None)
            if preserve_open and self.preserve_handoff_tabs:
                logger.info("Preserving HUMAN_HANDOFF_REQUIRED tab open (tab_id=%s, target_id=%s)", task.tab_id, target_id)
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
        while True:
            try:
                pv = self.memory_probe()
            except Exception:
                return True
            if pv is None or int(pv) >= self.min_free_ram_mb:
                return True
            if (remaining := deadline_at - float(self._clock_fn())) <= 0.0:
                return False
            await self._sleep_fn(min(self.memory_backpressure_poll_s, remaining))

    async def _execute_tab_task(self, task: TabTaskSpec, *, transport: CDPTransport, manager: CDPChannelManager, global_sem: asyncio.Semaphore, domain_semaphores: dict[str, asyncio.Semaphore], jev_distill: bool, jev_live: bool | None, swarm_target_ids: set[str] | None, preserved_handoff_target_ids: set[str] | None = None) -> TabTaskResult:
        host = _normalized_hostname(task.url)
        domain_sem = domain_semaphores.setdefault(host, asyncio.Semaphore(self.max_per_domain))
        start_ns, deadline = time.perf_counter_ns(), max(0.05, float(task.deadline_s or self.default_deadline_s))
        deadline_at = float(self._clock_fn()) + deadline

        def _emit(res: TabTaskResult) -> TabTaskResult:
            self._emit("execute_tab_task", "fractalpus.ghost_hands.web_swarm.WebSwarmOrchestrator._run_batch", "WebSwarmOrchestrator._execute_tab_task", f"tab:{task.tab_id}:pending", f"tab:{task.tab_id}:{res.status}", f"tab-exec:{task.tab_id}:{res.status}:{res.target_id or 'none'}", effective=(res.status == STATUS_OK), tab_id=task.tab_id, status=res.status, steps_completed=res.steps_completed, elapsed_s=res.elapsed_s, host=host)
            return res

        try:
            self._check_url_allowed(task.url)
        except (BlockedOriginError, PermissionDeniedError) as exc:
            return _emit(self._make_result(task, status=STATUS_BLOCKED, start_ns=start_ns, error=str(exc)))
        async with domain_sem, global_sem:
            if not await self._wait_for_memory_headroom(deadline_at):
                return _emit(self._make_result(task, status=STATUS_TIMEOUT, start_ns=start_ns, error=f"Memory backpressure deferred tab past deadline of {deadline:.2f}s (min_free_ram_mb={self.min_free_ram_mb})"))
            try:
                return _emit(await asyncio.wait_for(self._run_single_tab_inner(task, transport=transport, manager=manager, jev_distill=jev_distill, jev_live=jev_live, start_ns=start_ns, swarm_target_ids=swarm_target_ids, preserved_handoff_target_ids=preserved_handoff_target_ids), timeout=deadline))
            except asyncio.TimeoutError:
                return _emit(self._make_result(task, status=STATUS_TIMEOUT, start_ns=start_ns, error=f"Tab exceeded deadline of {deadline:.2f}s"))
            except (BlockedOriginError, PermissionDeniedError) as exc:
                return _emit(self._make_result(task, status=STATUS_BLOCKED, start_ns=start_ns, error=str(exc)))
            except (KillSwitchError, BridgeError, Exception) as exc:
                return _emit(self._make_result(task, status=STATUS_ERROR, start_ns=start_ns, error=str(exc)))

    async def _run_batch(self, tasks: Sequence[TabTaskSpec], *, transport: CDPTransport, manager: CDPChannelManager, effective_max_tabs: int, jev_distill: bool, jev_live: bool | None, swarm_target_ids: set[str] | None, preserved_handoff_target_ids: set[str] | None = None) -> tuple[list[TabTaskResult], float]:
        global_sem, domain_sems, t0 = asyncio.Semaphore(max(1, effective_max_tabs)), {}, time.perf_counter_ns()
        results = list(await asyncio.gather(*(self._execute_tab_task(t, transport=transport, manager=manager, global_sem=global_sem, domain_semaphores=domain_sems, jev_distill=jev_distill, jev_live=jev_live, swarm_target_ids=swarm_target_ids, preserved_handoff_target_ids=preserved_handoff_target_ids) for t in tasks)))
        return results, (time.perf_counter_ns() - t0) / 1e9

    async def _acquire_transport_and_browser(self) -> tuple[CDPTransport, bool, Any, str, str, set[str] | None]:
        if self.transport is not None:
            return self.transport, False, None, "injected_transport", "CDP_TRANSPORT_LIVE", None
        if self.browser_ws_url:
            t = WebSocketCDPTransport(self.browser_ws_url, event_handler=self._handle_cdp_event)
            await t.connect()
            return t, True, None, "browser_ws", "CDP_WEBSOCKET_LIVE", None
        _ensure_real_browser_bridge()
        if acquire_real_browser is None:
            raise BridgeError("real_browser_bridge.acquire_real_browser is unavailable; pass transport or browser_ws_url")
        acq_kwargs: dict[str, Any] = {
            "mode": self.browser_mode, "allow_live_browser_attach": self.allow_live_browser_attach,
            "port": self.cdp_port, "cdp_url": self.cdp_url, "profile_dir": self.profile_dir,
            "visible": self.visible, "offscreen": self.offscreen, "allowlist": self._allowlist, "allow_public_https": self.allow_public_https,
        }
        try:
            sig = inspect.signature(acquire_real_browser)
            acq_kwargs = {k: v for k, v in acq_kwargs.items() if k in sig.parameters}
        except (TypeError, ValueError):
            pass
        browser = acquire_real_browser(**acq_kwargs)
        mode, honesty_label, swarm_tids = self.browser_mode, "REAL_BROWSER_CDP_LIVE", None
        if hasattr(browser, "info") and callable(browser.info):
            info = browser.info()
            if (BridgeAttachResult is None or isinstance(info, BridgeAttachResult)) and getattr(info, "mode", None):
                mode = str(info.mode)
        if UserBrowserSession is not None and isinstance(browser, UserBrowserSession):
            honesty_label, swarm_tids = "USER_BROWSER_ATTACHED_LIVE", getattr(browser, "swarm_target_ids", None)
        elif PersistentSwarmBrowser is not None and isinstance(browser, PersistentSwarmBrowser):
            honesty_label = "PERSISTENT_SWARM_BROWSER_LIVE"
        ws_url = str(getattr(browser, "browser_ws_url", "") or "").strip()
        if not ws_url:
            await self._close_browser_safely(browser)
            raise BridgeError("Acquired browser did not expose browser_ws_url")
        t = WebSocketCDPTransport(ws_url, event_handler=self._handle_cdp_event)
        try:
            await t.connect()
        except Exception:
            await self._close_browser_safely(browser)
            raise
        return t, True, browser, mode, honesty_label, swarm_tids

    async def _close_browser_safely(self, browser: Any, *, preserve_target_ids: Sequence[str] = ()) -> None:
        if browser is None:
            return
        try:
            if preserve_target_ids and hasattr(browser, "close_swarm_tabs"):
                fn = browser.close_swarm_tabs
                try:
                    res = fn(preserve_target_ids=preserve_target_ids) if "preserve_target_ids" in inspect.signature(fn).parameters else fn()
                except (TypeError, ValueError):
                    res = fn()
                if inspect.isawaitable(res):
                    await res
                if UserBrowserSession is not None and isinstance(browser, UserBrowserSession):
                    return
            if callable(close_fn := getattr(browser, "close", None)) and inspect.isawaitable(res := close_fn()):
                await res
        except Exception as exc:
            logger.warning("Browser close failed during cleanup: %s", exc)

    def _probe_focus(self) -> int | None:
        try:
            return self.focus_probe()
        except Exception:
            return None

    async def _run_tasks_with_max_tabs(self, tasks: Sequence[TabTaskSpec], *, effective_max_tabs: int | None, jev_distill: bool = False, jev_live: bool | None = None, measure_serial: bool = False) -> WebSwarmReport:
        task_list = list(tasks)
        max_tabs = self._resolve_effective_max_tabs(effective_max_tabs, len(task_list))
        before_hwnd, preserved = self._probe_focus(), set()
        if not task_list:
            after_hwnd = self._probe_focus()
            theft = int(before_hwnd is not None and after_hwnd is not None and before_hwnd != after_hwnd)
            self._emit("run_tasks_with_max_tabs", "fractalpus.ghost_hands.web_swarm.WebSwarmOrchestrator.run_tasks_async", "WebSwarmOrchestrator._run_tasks_with_max_tabs", f"tasks=0,max_tabs={max_tabs}", "ok=0,handoff=0,failed=0", f"swarm-run:empty:{self.browser_mode}:{max_tabs}", effective=False, mode=self.browser_mode, tabs_requested=0, tabs_succeeded=0, tabs_handoff_required=0, tabs_failed=0, max_tabs=max_tabs)
            return WebSwarmReport(self.browser_mode, "NO_TASKS", 0, 0, 0, 0, max_tabs, self.max_per_domain, 0.0, 0.0, "measured" if measure_serial else "estimated_sum", 0.0, theft, before_hwnd, after_hwnd, ())
        transport, owns_t, browser, mode, honesty, swarm_tids = await self._acquire_transport_and_browser()
        try:
            results, par_s = await self._run_batch(task_list, transport=transport, manager=CDPChannelManager(transport, allowlist=self._allowlist), effective_max_tabs=max_tabs, jev_distill=jev_distill, jev_live=jev_live, swarm_target_ids=swarm_tids, preserved_handoff_target_ids=preserved)
            if measure_serial:
                _, ser_s = await self._run_batch(task_list, transport=transport, manager=CDPChannelManager(transport, allowlist=self._allowlist), effective_max_tabs=1, jev_distill=jev_distill, jev_live=jev_live, swarm_target_ids=swarm_tids, preserved_handoff_target_ids=preserved)
                serial_mode = "measured"
            else:
                ser_s = sum(r.elapsed_s for r in results)
                serial_mode = "estimated_sum"
        finally:
            if owns_t and hasattr(transport, "close"):
                try:
                    if inspect.isawaitable(r := transport.close()):
                        await r
                except Exception as exc:
                    logger.debug("WebSocketCDPTransport close failed: %s", exc)
            await self._close_browser_safely(browser, preserve_target_ids=tuple(sorted(preserved)))
        after_hwnd = self._probe_focus()
        theft = int(before_hwnd is not None and after_hwnd is not None and before_hwnd != after_hwnd)
        ok, ho = sum(1 for r in results if r.status == STATUS_OK), sum(1 for r in results if r.status == STATUS_HUMAN_HANDOFF_REQUIRED)
        fail = len(results) - ok - ho
        self._emit("run_tasks_with_max_tabs", "fractalpus.ghost_hands.web_swarm.WebSwarmOrchestrator.run_tasks_async", "WebSwarmOrchestrator._run_tasks_with_max_tabs", f"tasks={len(task_list)},max_tabs={max_tabs}", f"ok={ok},handoff={ho},failed={fail}", f"swarm-run:{mode}:{len(task_list)}:{ok}:{ho}:{fail}", effective=(fail == 0 and ho == 0 and ok > 0), mode=mode, tabs_requested=len(task_list), tabs_succeeded=ok, tabs_handoff_required=ho, tabs_failed=fail, max_tabs=max_tabs)
        return WebSwarmReport(mode, honesty, len(task_list), ok, ho, fail, max_tabs, self.max_per_domain, round(par_s, 4), round(ser_s, 4), serial_mode, round(ser_s / par_s, 3) if par_s > 0 else 0.0, theft, before_hwnd, after_hwnd, tuple(results), tuple(sorted(preserved)))

    async def run_tasks_async(self, tasks: Sequence[TabTaskSpec], *, jev_distill: bool = False, jev_live: bool | None = None, measure_serial: bool = False) -> WebSwarmReport:
        return await self._run_tasks_with_max_tabs(tasks, effective_max_tabs=self.max_tabs, jev_distill=jev_distill, jev_live=jev_live, measure_serial=measure_serial)

    def run_tasks(self, tasks: Sequence[TabTaskSpec], *, jev_distill: bool = False, jev_live: bool | None = None, measure_serial: bool = False) -> WebSwarmReport:
        return asyncio.run(self.run_tasks_async(tasks, jev_distill=jev_distill, jev_live=jev_live, measure_serial=measure_serial))

    async def research_async(self, queries_or_urls: Sequence[str], *, query: str = "", max_tabs: int | None = None, jev_distill: bool = True, jev_live: bool | None = None, capture_screenshot: bool = False, measure_serial: bool = False) -> WebSwarmReport:
        tasks = [
            TabTaskSpec(tab_id=f"research-{i}", url=s if (u := s.lower().startswith(("http://", "https://"))) else f"https://html.duckduckgo.com/html/?q={quote_plus(s)}", query=query if u else (query or s), steps=(TabActionStep(action="extract", params={"format": "markdown"}),), deadline_s=self.default_deadline_s, capture_screenshot=capture_screenshot)
            for i, raw in enumerate(queries_or_urls, start=1) if (s := str(raw or "").strip())
        ]
        return await self._run_tasks_with_max_tabs(tasks, effective_max_tabs=self.max_tabs if max_tabs is None else max_tabs, jev_distill=jev_distill, jev_live=jev_live, measure_serial=measure_serial)

    def research(self, queries_or_urls: Sequence[str], *, query: str = "", max_tabs: int | None = None, jev_distill: bool = True, jev_live: bool | None = None, capture_screenshot: bool = False, measure_serial: bool = False) -> WebSwarmReport:
        return asyncio.run(self.research_async(queries_or_urls, query=query, max_tabs=max_tabs, jev_distill=jev_distill, jev_live=jev_live, capture_screenshot=capture_screenshot, measure_serial=measure_serial))


def render_web_swarm_markdown(report: WebSwarmReport) -> str:
    """Render a :class:`WebSwarmReport` as concise GitHub-Flavored Markdown."""
    lines = [
        f"## Web Swarm Report ({report.honesty_label})", "",
        f"- **Mode:** `{report.mode}` | **Max Tabs:** {report.max_tabs} | **Max/Domain:** {report.max_per_domain}",
        f"- **Tabs:** {report.tabs_requested} requested | {report.tabs_succeeded} ok | {report.tabs_handoff_required} handoff | {report.tabs_failed} failed",
        f"- **Timing:** {report.parallel_elapsed_s:.3f}s parallel vs {report.serial_elapsed_s:.3f}s serial (`{report.serial_mode}`) — **{report.wall_clock_speedup_x:.2f}x**",
        f"- **Focus Theft:** {report.focus_theft_events} (before={report.before_hwnd}, after={report.after_hwnd})", "",
        "| Tab | Status | Elapsed (s) | Steps | Title / URL | Notes |", "| :--- | :--- | ---: | ---: | :--- | :--- |",
    ]
    for r in report.results:
        label = (r.title or r.final_url or r.url).replace("|", "\\|")[:60]
        if r.status == STATUS_HUMAN_HANDOFF_REQUIRED and isinstance(r.handoff, Mapping):
            note = f"handoff: {r.handoff.get('category', 'required')}"
        elif r.error:
            note = str(r.error).replace("|", "\\|")[:80]
        elif isinstance(r.jev_distilled, Mapping):
            note = f"jev={r.jev_distilled.get('category', '')} score={r.jev_distilled.get('score', 0.0)} (-{r.jev_distilled.get('reduction_pct', 0.0)}%)"
        else:
            note = f"{len(r.extracted_text)} chars"
        lines.append(f"| `{r.tab_id}` | `{r.status}` | {r.elapsed_s:.3f} | {r.steps_completed} | {label} | {note} |")
    rendered = "\n".join(lines)
    _emit_cul_decision_effect(
        action="render_web_swarm_markdown", consumer_id="fractalpus.ghost_hands.web_swarm.render_web_swarm_markdown",
        activation_mechanism="render_web_swarm_markdown", before=f"report:{report.mode}:{report.tabs_requested}",
        after=f"markdown:{len(rendered)}_chars", receipt_id=f"render-md:{report.mode}:{report.tabs_requested}:{report.tabs_succeeded}",
        effective=True, detail={"tabs_requested": report.tabs_requested, "mode": report.mode},
    )
    return rendered
