"""Parallel multi-tab web swarm orchestrator over one flattened CDP WebSocket.

Executes 1..32 concurrent tab tasks (multi-step action plans or research URLs)
with domain politeness semaphores, SSRF/origin allowlist enforcement, per-tab
deadlines, fail-closed human-handoff isolation, optional ultra-fast sub-penny hosted Jev System-1 API (jev-1.16.0, with $0 local deterministic fallback) capsule
distillation, zero-focus-theft probing, and prompt-injection fencing.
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
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlparse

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
from fractalpus.cul.hybrid_dispatch import get_foreground_window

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

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

UNTRUSTED_WEB_CONTENT_START = "[UNTRUSTED_WEB_CONTENT]"
UNTRUSTED_WEB_CONTENT_END = "[/UNTRUSTED_WEB_CONTENT]"

_START_TAG_RE = re.compile(r"\[UNTRUSTED_WEB_CONTENT\]", re.IGNORECASE)
_END_TAG_RE = re.compile(r"\[/UNTRUSTED_WEB_CONTENT\]", re.IGNORECASE)

MIN_SWARM_TABS = 1
MAX_SWARM_TABS = 32
DEFAULT_SWARM_TABS = 16
DEFAULT_MAX_PER_DOMAIN = 3
DEFAULT_TAB_DEADLINE_S = 20.0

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
    "DEFAULT_MAX_PER_DOMAIN",
    "DEFAULT_SWARM_TABS",
    "DEFAULT_TAB_DEADLINE_S",
    "MAX_SWARM_TABS",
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


def _neutralize_fence_markers(raw: str) -> str:
    """Neutralize embedded untrusted-content fence markers case-insensitively."""
    text = _START_TAG_RE.sub("[UNTRUSTED_WEB_CONTENT_ESCAPED]", str(raw or ""))
    text = _END_TAG_RE.sub("[/UNTRUSTED_WEB_CONTENT_ESCAPED]", text)
    return text


def fence_untrusted_web_content(text: str, *, url: str = "", title: str = "") -> str:
    """Wrap untrusted web text in neutralizable prompt-injection fence markers."""
    safe_url = _neutralize_fence_markers(url).replace("\r", " ").replace("\n", " ").strip()
    safe_title = _neutralize_fence_markers(title).replace("\r", " ").replace("\n", " ").strip()
    safe_body = _neutralize_fence_markers(text)

    lines = [UNTRUSTED_WEB_CONTENT_START]
    if safe_url:
        lines.append(f"URL: {safe_url}")
    if safe_title:
        lines.append(f"Title: {safe_title}")
    lines.append(safe_body)
    lines.append(UNTRUSTED_WEB_CONTENT_END)
    return "\n".join(lines)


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
    """Detect CAPTCHA, Cloudflare, login, 2FA/OTP/MFA, or payment walls."""
    del status_code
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
) -> Any:
    """Run ``hybrid_dispatch.detect_human_handoff`` when available, else fallback."""
    _ensure_hybrid_dispatch_extras()
    detector = detect_human_handoff if callable(detect_human_handoff) else _fallback_detect_human_handoff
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
        max_tabs: int = DEFAULT_SWARM_TABS,
        max_per_domain: int = DEFAULT_MAX_PER_DOMAIN,
        browser_mode: str = "auto",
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
        focus_probe: Callable[[], int | None] | None = None,
        owned_pids: Sequence[int] | None = None,
        default_deadline_s: float = DEFAULT_TAB_DEADLINE_S,
    ) -> None:
        self.max_tabs = max(MIN_SWARM_TABS, min(MAX_SWARM_TABS, int(max_tabs)))
        self.max_per_domain = max(1, int(max_per_domain))
        self.browser_mode = str(browser_mode or "auto").strip().lower()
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
        self.focus_probe = focus_probe if focus_probe is not None else get_foreground_window
        self.owned_pids = tuple(int(p) for p in owned_pids) if owned_pids is not None else None
        self.default_deadline_s = max(0.1, float(default_deadline_s))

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

    def _next_cmd_id(self) -> int:
        return next(self._cmd_ids)

    def _check_url_allowed(self, url: str) -> str:
        """Validate URL SSRF rules and allowlist; return normalized origin."""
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
        return origin

    def _distill_with_jev(
        self,
        *,
        final_url: str,
        title: str,
        extracted_text: str,
        query: str,
    ) -> dict[str, Any] | None:
        """Optionally compress extracted content via ultra-fast sub-penny hosted Jev System-1 API (jev-1.16.0, with $0 local deterministic fallback) capsule distillation."""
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
        res = classify_fn(capsule, effective_query, live=False)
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
        fmt: str = "png",
        timeout: float = 10.0,
    ) -> bytes:
        """Capture screenshot without stalling Chromium under focus emulation."""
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
            shot_resp = await manager.send_command(
                session_id,
                "Page.captureScreenshot",
                {"format": fmt},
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
        )

    async def _run_single_tab_inner(
        self,
        task: TabTaskSpec,
        *,
        transport: CDPTransport,
        manager: CDPChannelManager,
        jev_distill: bool,
        start_ns: int,
        swarm_target_ids: set[str] | None,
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
        step_timeout = min(10.0, max(1.0, float(task.deadline_s or self.default_deadline_s)))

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

            # Initial navigation & snapshot
            await manager.send_command(
                session_id,
                "Page.navigate",
                {"url": task.url},
                timeout=step_timeout,
            )
            await self._wait_for_ready_state(manager, session_id, timeout=step_timeout)
            snap = await self._take_snapshot(manager, session_id, timeout=step_timeout)
            final_url = snap["url"] or task.url
            title = snap["title"]
            extracted_text = snap["text"]

            handoff = _inspect_handoff(
                url=final_url,
                title=title,
                html=snap["html"],
                text=extracted_text,
            )
            if getattr(handoff, "required", False):
                return self._make_handoff_result(
                    task=task,
                    final_url=final_url,
                    title=title,
                    extracted_text=extracted_text,
                    elapsed_s=(time.perf_counter_ns() - start_ns) / 1e9,
                    steps_completed=steps_completed,
                    handoff_signal=handoff,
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
                    await manager.send_command(
                        session_id,
                        "Page.navigate",
                        {"url": nav_url},
                        timeout=s_timeout,
                    )
                    await self._wait_for_ready_state(manager, session_id, timeout=s_timeout)
                    snap = await self._take_snapshot(manager, session_id, timeout=s_timeout)
                    final_url = snap["url"] or nav_url
                    title = snap["title"] or title
                    extracted_text = snap["text"]
                    steps_completed += 1

                    handoff = _inspect_handoff(
                        url=final_url,
                        title=title,
                        html=snap["html"],
                        text=extracted_text,
                    )
                    if getattr(handoff, "required", False):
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
                        )

                elif action == "click":
                    cx: float | None = step.x
                    cy: float | None = step.y
                    if cx is None or cy is None:
                        if UniversalWebGrounder is not None:
                            try:
                                if grounder is None:
                                    grounder = UniversalWebGrounder(vision_pyramid=self.vision_pyramid)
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
                    )
                    if getattr(handoff, "required", False):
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
                    )
                    if getattr(handoff, "required", False):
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
                    raw_bytes = await self._capture_screenshot_no_focus_stall(
                        manager,
                        session_id,
                        fmt=str(step.params.get("format", "png")),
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
                    ax_resp = await manager.send_command(
                        session_id,
                        "Accessibility.getFullAXTree",
                        {},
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
                    {},
                    timeout=step_timeout,
                )
                nodes = (ax_resp.get("result") or {}).get("nodes")
                ax_node_count = len(nodes) if isinstance(nodes, list) else 0

            if task.capture_screenshot and screenshot_bytes_len == 0:
                raw_bytes = await self._capture_screenshot_no_focus_stall(
                    manager,
                    session_id,
                    fmt="png",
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
            )
        finally:
            if session is not None:
                try:
                    await manager.close_tab(session.session_id, timeout=5.0)
                except Exception as exc:
                    logger.debug("close_tab failed for %s: %s", session.session_id, exc)
            elif target_id:
                await self._close_target_best_effort(transport, target_id)
            if swarm_target_ids is not None and target_id:
                swarm_target_ids.discard(target_id)

    async def _execute_tab_task(
        self,
        task: TabTaskSpec,
        *,
        transport: CDPTransport,
        manager: CDPChannelManager,
        global_sem: asyncio.Semaphore,
        domain_semaphores: dict[str, asyncio.Semaphore],
        jev_distill: bool,
        swarm_target_ids: set[str] | None,
    ) -> TabTaskResult:
        host = _normalized_hostname(task.url)
        domain_sem = domain_semaphores.setdefault(host, asyncio.Semaphore(self.max_per_domain))
        start_ns = time.perf_counter_ns()
        deadline = max(0.05, float(task.deadline_s or self.default_deadline_s))

        # Fail fast on SSRF / origin violations before waiting on semaphores.
        try:
            self._check_url_allowed(task.url)
        except (BlockedOriginError, PermissionDeniedError) as exc:
            elapsed_s = (time.perf_counter_ns() - start_ns) / 1e9
            return TabTaskResult(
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

        # Acquire per-domain semaphore BEFORE global semaphore so one slow host
        # cannot starve unrelated domains waiting for global tab slots.
        async with domain_sem:
            async with global_sem:
                try:
                    return await asyncio.wait_for(
                        self._run_single_tab_inner(
                            task,
                            transport=transport,
                            manager=manager,
                            jev_distill=jev_distill,
                            start_ns=start_ns,
                            swarm_target_ids=swarm_target_ids,
                        ),
                        timeout=deadline,
                    )
                except asyncio.TimeoutError:
                    elapsed_s = (time.perf_counter_ns() - start_ns) / 1e9
                    return TabTaskResult(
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
                except (BlockedOriginError, PermissionDeniedError) as exc:
                    elapsed_s = (time.perf_counter_ns() - start_ns) / 1e9
                    return TabTaskResult(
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
                except (KillSwitchError, BridgeError, Exception) as exc:
                    elapsed_s = (time.perf_counter_ns() - start_ns) / 1e9
                    return TabTaskResult(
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

    async def _run_batch(
        self,
        tasks: Sequence[TabTaskSpec],
        *,
        transport: CDPTransport,
        manager: CDPChannelManager,
        effective_max_tabs: int,
        jev_distill: bool,
        swarm_target_ids: set[str] | None,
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
                    swarm_target_ids=swarm_target_ids,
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
                            swarm_target_ids=swarm_target_ids,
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
            transport = WebSocketCDPTransport(self.browser_ws_url)
            await transport.connect()
            return transport, True, None, "browser_ws", "CDP_WEBSOCKET_LIVE", None

        _ensure_real_browser_bridge()
        if acquire_real_browser is None:
            raise BridgeError(
                "real_browser_bridge.acquire_real_browser is unavailable; pass transport or browser_ws_url"
            )

        browser = acquire_real_browser(
            mode=self.browser_mode,
            port=self.cdp_port,
            cdp_url=self.cdp_url,
            profile_dir=self.profile_dir,
            visible=self.visible,
            offscreen=self.offscreen,
            allowlist=self._allowlist,
        )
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

        transport = WebSocketCDPTransport(ws_url)
        try:
            await transport.connect()
        except Exception:
            await self._close_browser_safely(browser)
            raise
        return transport, True, browser, mode, honesty_label, swarm_target_ids

    async def _close_browser_safely(self, browser: Any) -> None:
        if browser is None:
            return
        try:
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
        effective_max_tabs: int,
        jev_distill: bool = False,
        measure_serial: bool = False,
    ) -> WebSwarmReport:
        clamped_max_tabs = max(MIN_SWARM_TABS, min(MAX_SWARM_TABS, int(effective_max_tabs)))
        task_list = list(tasks)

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
            return WebSwarmReport(
                mode=self.browser_mode,
                honesty_label="NO_TASKS",
                tabs_requested=0,
                tabs_succeeded=0,
                tabs_handoff_required=0,
                tabs_failed=0,
                max_tabs=clamped_max_tabs,
                max_per_domain=self.max_per_domain,
                parallel_elapsed_s=0.0,
                serial_elapsed_s=0.0,
                serial_mode="measured" if measure_serial else "estimated_sum",
                wall_clock_speedup_x=0.0,
                focus_theft_events=focus_theft,
                before_hwnd=before_hwnd,
                after_hwnd=after_hwnd,
                results=(),
            )

        transport, owns_transport, browser, mode, honesty_label, swarm_target_ids = (
            await self._acquire_transport_and_browser()
        )
        manager = CDPChannelManager(transport, allowlist=self._allowlist)
        try:
            results, parallel_elapsed_s = await self._run_batch(
                task_list,
                transport=transport,
                manager=manager,
                effective_max_tabs=clamped_max_tabs,
                jev_distill=jev_distill,
                swarm_target_ids=swarm_target_ids,
            )

            if measure_serial:
                _, serial_elapsed_s = await self._run_batch(
                    task_list,
                    transport=transport,
                    manager=manager,
                    effective_max_tabs=1,
                    jev_distill=jev_distill,
                    swarm_target_ids=swarm_target_ids,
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
            await self._close_browser_safely(browser)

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

        return WebSwarmReport(
            mode=mode,
            honesty_label=honesty_label,
            tabs_requested=len(task_list),
            tabs_succeeded=tabs_succeeded,
            tabs_handoff_required=tabs_handoff,
            tabs_failed=tabs_failed,
            max_tabs=clamped_max_tabs,
            max_per_domain=self.max_per_domain,
            parallel_elapsed_s=parallel_rounded,
            serial_elapsed_s=serial_rounded,
            serial_mode=serial_mode,
            wall_clock_speedup_x=speedup_x,
            focus_theft_events=focus_theft_events,
            before_hwnd=before_hwnd,
            after_hwnd=after_hwnd,
            results=tuple(results),
        )

    async def run_tasks_async(
        self,
        tasks: Sequence[TabTaskSpec],
        *,
        jev_distill: bool = False,
        measure_serial: bool = False,
    ) -> WebSwarmReport:
        """Run declarative ``TabTaskSpec`` jobs concurrently over one CDP connection."""
        return await self._run_tasks_with_max_tabs(
            tasks,
            effective_max_tabs=self.max_tabs,
            jev_distill=jev_distill,
            measure_serial=measure_serial,
        )

    def run_tasks(
        self,
        tasks: Sequence[TabTaskSpec],
        *,
        jev_distill: bool = False,
        measure_serial: bool = False,
    ) -> WebSwarmReport:
        """Synchronous wrapper for :meth:`run_tasks_async`."""
        return asyncio.run(
            self.run_tasks_async(
                tasks,
                jev_distill=jev_distill,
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
            measure_serial=measure_serial,
        )

    def research(
        self,
        queries_or_urls: Sequence[str],
        *,
        query: str = "",
        max_tabs: int | None = None,
        jev_distill: bool = True,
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
    return "\n".join(lines)
