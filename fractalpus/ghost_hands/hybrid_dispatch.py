"""Hybrid Ghost Hands-UIA-CDP Fusion Dispatcher (Blueprint S1).

Routes UI interactions deterministically without stealing OS focus:
  1. ``a11y_ref`` lookup (``ElementStore`` or ``a11y_ref_lookup`` callback)
  2. ``cdp_invoke`` (``CDPChannelManager`` or ``cdp_invoker`` callback)
  3. ``uia_invoke`` (``NativeBridge`` or ``uia_invoker`` callback)
  4. ``jev_dirty_tile_fallback`` (when ``force_vision``/``occluded``/``canvas``/
     ``unlabelled`` or all semantic routes miss; via ``vision_fallback``,
     ``vision_pyramid``, or ``modality_router``)

Also provides:
  - ``detect_human_handoff`` / ``HumanHandoffSignal`` fail-closed anti-bypass gate
  - ``UniversalWebGrounder`` / ``GroundedElement`` / ``extract_page_snapshot``
    3-tier site-agnostic grounding cascade (AXTree+DOM -> text/selector -> Jev vision)
  - ``LiveCDPActuator`` full-capability WebSocket CDP actuator with focus-theft checks
    and bounded network/console event capture

All Windows-only / ``ctypes.WINFUNCTYPE`` hooks are guarded so this module
imports cleanly on both Windows and Linux.
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import hashlib
import html as html_lib
import json
import os
import re
import secrets
import sys
import time
import urllib.request
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fractalpus.bus_io import atomic_write_json, file_lock
from fractalpus.ghost_hands.cdp_channel import (
    CDPChannelManager,
    TargetAllowlist,
    WebSocketCDPTransport,
    _normalize_origin,
)
from fractalpus.ghost_hands.element_store import ElementStore
from fractalpus.ghost_hands.errors import (
    BridgeError,
    KillSwitchError,
    PermissionDeniedError,
    TerminalUIError,
)
from fractalpus.ghost_hands.jev_vision_pyramid import JevVisualPyramid
from fractalpus.ghost_hands.modality_router import GhostHandsModalityRouter
from fractalpus.ghost_hands.native_bridge import NativeBridge
from fractalpus.ghost_hands.privacy_rail import validate_private_output_dir

try:
    from fractalpus.ghost_hands.blood_browser_adapter import (
        EscalationReason,
        TierAffinityCache,
    )
except ImportError:
    EscalationReason = None  # type: ignore[assignment,misc]
    TierAffinityCache = None  # type: ignore[assignment,misc]

if sys.platform == "win32":  # pragma: no cover - platform guard
    try:
        import ctypes

        _HAS_WINFUNCTYPE = hasattr(ctypes, "WINFUNCTYPE")
    except Exception:
        _HAS_WINFUNCTYPE = False
else:
    _HAS_WINFUNCTYPE = False

DEFAULT_VISION_BASELINE_TOKENS = 1200
DEFAULT_AX_TREE_DEPTH = 8
DEFAULT_SCREENSHOT_FORMAT = "jpeg"
DEFAULT_SCREENSHOT_QUALITY = 75
DEFAULT_CDP_URL = "http://127.0.0.1:9222"
STATUS_HUMAN_HANDOFF_REQUIRED = "HUMAN_HANDOFF_REQUIRED"


def _to_finite_float(val: Any) -> float | None:
    if isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _unpack_bbox_xywh(bbox_px: Any) -> tuple[float, float, float, float] | None:
    """Normalize a ``(x, y, w, h)`` sequence or mapping bbox into ``(x, y, w, h)``."""
    if isinstance(bbox_px, (tuple, list)) and len(bbox_px) == 4:
        nums = [_to_finite_float(v) for v in bbox_px]
        if any(n is None for n in nums):
            return None
        bx, by, bw, bh = (float(n) for n in nums if n is not None)
        return (bx, by, max(0.0, bw), max(0.0, bh))

    if isinstance(bbox_px, dict):
        if "x" in bbox_px and "y" in bbox_px:
            w_raw = bbox_px.get("w", bbox_px.get("width"))
            h_raw = bbox_px.get("h", bbox_px.get("height"))
            bx = _to_finite_float(bbox_px.get("x"))
            by = _to_finite_float(bbox_px.get("y"))
            bw = _to_finite_float(w_raw)
            bh = _to_finite_float(h_raw)
            if None not in (bx, by, bw, bh):
                assert bx is not None and by is not None and bw is not None and bh is not None
                return (bx, by, max(0.0, bw), max(0.0, bh))

        if all(k in bbox_px for k in ("x1", "y1", "x2", "y2")):
            x1 = _to_finite_float(bbox_px.get("x1"))
            y1 = _to_finite_float(bbox_px.get("y1"))
            x2 = _to_finite_float(bbox_px.get("x2"))
            y2 = _to_finite_float(bbox_px.get("y2"))
            if None not in (x1, y1, x2, y2):
                assert x1 is not None and y1 is not None and x2 is not None and y2 is not None
                return (x1, y1, max(0.0, x2 - x1), max(0.0, y2 - y1))

        if all(k in bbox_px for k in ("left", "top", "right", "bottom")):
            x1 = _to_finite_float(bbox_px.get("left"))
            y1 = _to_finite_float(bbox_px.get("top"))
            x2 = _to_finite_float(bbox_px.get("right"))
            y2 = _to_finite_float(bbox_px.get("bottom"))
            if None not in (x1, y1, x2, y2):
                assert x1 is not None and y1 is not None and x2 is not None and y2 is not None
                return (x1, y1, max(0.0, x2 - x1), max(0.0, y2 - y1))

    return None

_INTERSTITIAL_MAX_TEXT_CHARS = 2500

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_LD_JSON_SCRIPT_RE = re.compile(
    r"<script\b[^>]*\btype\s*=\s*(?:\"application/ld\+json\"|'application/ld\+json'|application/ld\+json)[^>]*>.*?</script>",
    re.IGNORECASE | re.DOTALL,
)
_PRE_BLOCK_RE = re.compile(r"<pre\b[^>]*>.*?</pre>", re.IGNORECASE | re.DOTALL)
_CODE_BLOCK_RE = re.compile(r"<code\b[^>]*>.*?</code>", re.IGNORECASE | re.DOTALL)
_SCRIPT_SRC_RE = re.compile(
    r"<script\b[^>]*\bsrc\s*=\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s>]+))",
    re.IGNORECASE,
)
_IFRAME_SRC_RE = re.compile(
    r"<iframe\b[^>]*\bsrc\s*=\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s>]+))",
    re.IGNORECASE,
)
_SCRIPT_BLOCK_RE = re.compile(r"<script\b[^>]*>.*?</script>", re.IGNORECASE | re.DOTALL)
_STYLE_BLOCK_RE = re.compile(r"<style\b[^>]*>.*?</style>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_ARTICLE_MARKER_RE = re.compile(
    r"<article\b|\brole\s*=\s*(?:\"article\"|'article'|article(?=[\s/>]))",
    re.IGNORECASE,
)
_PASSWORD_INPUT_RE = re.compile(
    r"<input\b[^>]*\btype\s*=\s*(?:\"password\"|'password'|password(?=[\s/>]))",
    re.IGNORECASE,
)
_OTP_AUTOCOMPLETE_RE = re.compile(
    r"<input\b[^>]*\bautocomplete\s*=\s*(?:\"one-time-code\"|'one-time-code'|one-time-code(?=[\s/>]))",
    re.IGNORECASE,
)
_MFA_INPUT_ATTR_RE = re.compile(
    r"<input\b[^>]*\b(?:name|id)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))",
    re.IGNORECASE,
)
_MFA_TOKEN_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:otp|totp|mfa|2fa|verification[_-]?code)(?:$|[^a-z0-9])",
    re.IGNORECASE,
)
_LOGIN_PATH_RE = re.compile(
    r"(?:^|/)(?:login|signin|sign-in|auth|oauth|sso)(?:/|$)",
    re.IGNORECASE,
)
_DOCS_PATH_RE = re.compile(
    r"(?:^|/)(?:docs|documentation|blog|tutorial|tutorials|guide|guides|wiki|learn|articles)(?:/|$)",
    re.IGNORECASE,
)
_FORM_INPUT_RE = re.compile(r"<form\b[^>]*>.*?</form>", re.IGNORECASE | re.DOTALL)
_INPUT_TAG_RE = re.compile(r"<input\b", re.IGNORECASE)
_ALTCHA_ATTR_RE = re.compile(r"<altcha-widget\b|\bdata-challengeurl\s*=", re.IGNORECASE)
_WORD_2FA_RE = re.compile(r"\b2fa\b", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")
_TOKEN_SPLIT_RE = re.compile(r"[a-z0-9]+", re.IGNORECASE)

_COMMON_KEY_CODES: dict[str, int] = {
    "Backspace": 8,
    "Tab": 9,
    "Enter": 13,
    "Escape": 27,
    " ": 32,
    "Space": 32,
    "ArrowLeft": 37,
    "ArrowUp": 38,
    "ArrowRight": 39,
    "ArrowDown": 40,
    "Delete": 46,
    "Home": 36,
    "End": 35,
    "PageUp": 33,
    "PageDown": 34,
}

__all__ = [
    "DEFAULT_CDP_URL",
    "DEFAULT_VISION_BASELINE_TOKENS",
    "DispatchReceipt",
    "GroundedElement",
    "HumanHandoffSignal",
    "HybridDispatcher",
    "LiveCDPActuator",
    "STATUS_HUMAN_HANDOFF_REQUIRED",
    "UniversalWebGrounder",
    "build_live_cdp_backend",
    "cdp_semantic_click_and_verify",
    "detect_human_handoff",
    "discover_cdp_targets",
    "extract_page_snapshot",
    "get_foreground_window",
    "get_window_pid",
    "load_fixture_dispatcher",
    "parse_target",
]


def get_foreground_window() -> int | None:
    """Return the active OS foreground window handle (HWND) on Windows, else ``None``."""
    if sys.platform != "win32":
        return None
    try:
        return int(ctypes.windll.user32.GetForegroundWindow())
    except Exception:
        return None


def get_window_pid(hwnd: int | None) -> int | None:
    """Return the owning process ID for *hwnd* on Windows, else ``None``."""
    if sys.platform != "win32" or not hwnd:
        return None
    try:
        pid = ctypes.c_ulong(0)
        ctypes.windll.user32.GetWindowThreadProcessId(ctypes.c_void_p(int(hwnd)), ctypes.byref(pid))
        return int(pid.value) if pid.value else None
    except Exception:
        return None


def _measure_focus_theft(
    before_hwnd: int | None,
    after_hwnd: int | None,
    owned_pids: set[int] | list[int] | tuple[int, ...] | None = None,
) -> dict[str, Any]:
    """Compare before/after foreground HWNDs and classify any focus change."""
    valid_hwnds = (
        before_hwnd is not None
        and after_hwnd is not None
        and before_hwnd != 0
        and after_hwnd != 0
    )
    focus_theft_verified = False
    focus_theft_events = 0
    external_focus_change_events = 0
    after_hwnd_pid: int | None = None
    if valid_hwnds:
        if before_hwnd == after_hwnd:
            focus_theft_verified = True
        else:
            after_hwnd_pid = get_window_pid(after_hwnd)
            if after_hwnd_pid is None:
                # Unresolved ownership cannot exonerate the browser.
                focus_theft_verified = False
            elif owned_pids is not None:
                focus_theft_verified = True
                owned_set = {int(p) for p in owned_pids}
                if after_hwnd_pid in owned_set:
                    focus_theft_events = 1
                else:
                    external_focus_change_events = 1
            else:
                focus_theft_verified = True
                focus_theft_events = 1
    return {
        "before_hwnd": before_hwnd,
        "after_hwnd": after_hwnd,
        "after_hwnd_pid": after_hwnd_pid,
        "focus_theft_events": focus_theft_events,
        "external_focus_change_events": external_focus_change_events,
        "focus_theft_verified": focus_theft_verified,
    }


def _run_coro_sync(coro: Any) -> Any:
    """Execute an async coroutine synchronously, safe inside or outside a running loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def parse_target(target: str) -> tuple[str, str]:
    """Split ``"role:name"`` on the first ``:``, else return ``("", target.strip())``."""
    raw = str(target or "").strip()
    if ":" in raw:
        role, name = raw.split(":", 1)
        return role.strip(), name.strip()
    return "", raw


def _is_route_success(res: Any) -> bool:
    """Return True only when a route result represents a successful action."""
    if res is None or res is False:
        return False
    if isinstance(res, dict) and res.get("ok") is False:
        return False
    return True


def _extract_focus_theft_events(res: Any) -> int:
    """Extract non-negative focus-theft event count from a route result."""
    if isinstance(res, dict):
        raw = res.get("focus_theft_events", 0)
        if isinstance(raw, bool):
            return 0
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return 0
    return 0


def _apply_focus_theft_fields(
    out: dict[str, Any],
    val_map: dict[str, Any],
    val: Any,
) -> None:
    """Copy focus-theft telemetry fields from a vision route result into *out*."""
    for int_key in ("focus_theft_events", "external_focus_change_events"):
        raw = (
            val_map.get(int_key)
            if int_key in val_map
            else getattr(val, int_key, None)
        )
        if raw is None or isinstance(raw, bool):
            continue
        try:
            out[int_key] = max(0, int(raw))
        except (TypeError, ValueError):
            out[int_key] = 0
    raw_verified = (
        val_map.get("focus_theft_verified")
        if "focus_theft_verified" in val_map
        else getattr(val, "focus_theft_verified", None)
    )
    if raw_verified is not None:
        out["focus_theft_verified"] = bool(raw_verified)


def _compute_token_reduction_pct(used: int, baseline: int) -> float:
    return round(max(0.0, (1.0 - used / max(1, baseline)) * 100.0), 2)


def _derive_ws_url_from_http(cdp_url: str) -> str:
    norm_url = cdp_url.rstrip("/")
    if norm_url.startswith("https://"):
        return "wss://" + norm_url[len("https://") :]
    if norm_url.startswith("http://"):
        return "ws://" + norm_url[len("http://") :]
    return norm_url


def _derive_synthetic_target_id(ws_url: str) -> str:
    parsed = urlparse((ws_url or "").strip())
    last_seg = parsed.path.rstrip("/").rsplit("/", 1)[-1].strip() if parsed.path else ""
    return last_seg or "direct-page"


def _extract_attr_urls(pattern: re.Pattern[str], raw_html: str) -> list[str]:
    urls: list[str] = []
    for match in pattern.finditer(raw_html):
        val = match.group(1) or match.group(2) or match.group(3) or ""
        if val:
            urls.append(val)
    return urls


@dataclass(frozen=True)
class HumanHandoffSignal:
    """Fail-closed signal emitted when human completion is required (anti-bypass)."""

    required: bool
    status: str
    category: str
    reason: str
    url: str
    title: str
    markers: tuple[str, ...]
    user_hint: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this handoff signal."""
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


def detect_human_handoff(
    *,
    url: str = "",
    title: str = "",
    html: str = "",
    text: str = "",
    status_code: int | None = None,
) -> HumanHandoffSignal:
    """Detect CAPTCHA, Turnstile, anti-bot, MFA, or login walls without bypassing them.

    Applies strict false-positive guards so documentation, blog posts, and
    ``<code>`` / ``<pre>`` snippets mentioning these topics return ``status="OK"``.
    """
    raw_url = str(url or "")
    raw_title = str(title or "")
    raw_html = str(html or "")
    raw_text = str(text or "")

    url_lower = raw_url.lower()
    title_lower = raw_title.lower()
    parsed_path = (urlparse(raw_url).path or "").lower()
    is_docs_path = bool(_DOCS_PATH_RE.search(parsed_path))

    # Strip comments, JSON-LD, <pre>, and <code> blocks before inspecting DOM/widget markers.
    sanitized_html = _HTML_COMMENT_RE.sub(" ", raw_html)
    sanitized_html = _LD_JSON_SCRIPT_RE.sub(" ", sanitized_html)
    sanitized_html = _PRE_BLOCK_RE.sub(" ", sanitized_html)
    sanitized_html = _CODE_BLOCK_RE.sub(" ", sanitized_html)

    # Preserve external <script src=...> URLs before stripping inline script/style bodies.
    script_srcs_lower = " ".join(_extract_attr_urls(_SCRIPT_SRC_RE, sanitized_html)).lower()
    iframe_srcs_lower = " ".join(_extract_attr_urls(_IFRAME_SRC_RE, sanitized_html)).lower()
    markup = _SCRIPT_BLOCK_RE.sub(" ", sanitized_html)
    markup = _STYLE_BLOCK_RE.sub(" ", markup)
    markup_lower = markup.lower()

    is_article_or_docs = bool(_ARTICLE_MARKER_RE.search(markup))

    if raw_text.strip():
        visible_text = _WS_RE.sub(" ", raw_text).strip()
    elif markup:
        stripped = _TAG_RE.sub(" ", markup)
        visible_text = _WS_RE.sub(" ", html_lib.unescape(stripped)).strip()
    else:
        visible_text = ""
    visible_lower = visible_text.lower()

    # Text-only phrases only fire on title matches or short non-article/non-docs interstitials.
    is_short_interstitial = (
        len(visible_text) <= _INTERSTITIAL_MAX_TEXT_CHARS
        and not is_article_or_docs
        and not is_docs_path
    )
    interstitial_lower = visible_lower if is_short_interstitial else ""
    resource_urls_lower = " ".join((url_lower, script_srcs_lower, iframe_srcs_lower))

    def _emit(category: str, reason: str, markers: list[str], user_hint: str) -> HumanHandoffSignal:
        return HumanHandoffSignal(
            required=True,
            status=STATUS_HUMAN_HANDOFF_REQUIRED,
            category=category,
            reason=reason,
            url=raw_url,
            title=raw_title,
            markers=tuple(dict.fromkeys(markers)),
            user_hint=user_hint,
        )

    # 1. Cloudflare Turnstile
    turnstile_markers: list[str] = []
    if re.search(r"\bcf-turnstile\b", markup_lower):
        turnstile_markers.append("dom:cf-turnstile")
    if "challenges.cloudflare.com" in resource_urls_lower:
        turnstile_markers.append("url:challenges.cloudflare.com")
    if "turnstile/v0" in resource_urls_lower:
        turnstile_markers.append("url:turnstile/v0")
    for phrase in (
        "just a moment...",
        "attention required! | cloudflare",
        "checking your browser",
    ):
        if phrase in title_lower:
            turnstile_markers.append(f"title:{phrase}")
        elif phrase in interstitial_lower:
            turnstile_markers.append(f"interstitial:{phrase}")
    if turnstile_markers:
        return _emit(
            "turnstile",
            "Cloudflare Turnstile challenge detected; automation halted.",
            turnstile_markers,
            "Complete the Cloudflare Turnstile check directly in the visible browser window, then resume.",
        )

    # 2. CAPTCHA widgets (reCAPTCHA, hCaptcha, FunCaptcha/Arkose, Altcha)
    captcha_markers: list[str] = []
    if re.search(r"\bg-recaptcha\b", markup_lower):
        captcha_markers.append("dom:g-recaptcha")
    if "recaptcha/api.js" in resource_urls_lower:
        captcha_markers.append("url:recaptcha/api.js")
    if re.search(r"\bh-captcha\b", markup_lower):
        captcha_markers.append("dom:h-captcha")
    if "hcaptcha.com" in resource_urls_lower:
        captcha_markers.append("url:hcaptcha.com")
    if re.search(r"\bfuncaptcha\b", markup_lower) or "funcaptcha" in resource_urls_lower:
        captcha_markers.append("dom:funcaptcha")
    if "arkoselabs" in resource_urls_lower or re.search(r"\barkoselabs\b", markup_lower):
        captcha_markers.append("url:arkoselabs")
    if _ALTCHA_ATTR_RE.search(markup) or (
        "altcha" in script_srcs_lower and "altcha" in markup_lower
    ):
        captcha_markers.append("dom:altcha-widget")
    for phrase in (
        "verify you are human",
        "complete the captcha",
        "i'm not a robot",
    ):
        if phrase in title_lower:
            captcha_markers.append(f"title:{phrase}")
        elif phrase in interstitial_lower:
            captcha_markers.append(f"interstitial:{phrase}")
    if captcha_markers:
        return _emit(
            "captcha",
            "CAPTCHA verification challenge detected; automation halted.",
            captcha_markers,
            "Complete the CAPTCHA challenge directly in the visible browser window, then resume.",
        )

    # 3. Anti-bot interstitials (PerimeterX, DataDome, DDoS protection pages)
    anti_bot_markers: list[str] = []
    if re.search(r"\bpx-captcha\b", markup_lower):
        anti_bot_markers.append("dom:px-captcha")
    if "perimeterx" in resource_urls_lower:
        anti_bot_markers.append("url:perimeterx")
    if "geo.captcha-delivery.com" in resource_urls_lower:
        anti_bot_markers.append("url:geo.captcha-delivery.com")
    if "datadome" in resource_urls_lower:
        anti_bot_markers.append("url:datadome")
    elif re.search(r"\bdatadome\b", markup_lower) and ("captcha" in markup_lower or "dd=" in markup_lower):
        anti_bot_markers.append("dom:datadome")
    for phrase in (
        "ddos protection by",
        "enable javascript and cookies to continue",
        "bot detection",
        "access denied | cloudflare",
        "datadome",
    ):
        if phrase in title_lower:
            anti_bot_markers.append(f"title:{phrase}")
        elif phrase in interstitial_lower:
            anti_bot_markers.append(f"interstitial:{phrase}")
    if anti_bot_markers:
        return _emit(
            "anti_bot",
            "Anti-bot protection screen detected; automation halted.",
            anti_bot_markers,
            "Resolve the anti-bot verification directly in the visible browser window, then resume.",
        )

    # 4. MFA / 2FA prompts
    mfa_markers: list[str] = []
    if _OTP_AUTOCOMPLETE_RE.search(markup):
        mfa_markers.append("dom:autocomplete=one-time-code")
    for match in _MFA_INPUT_ATTR_RE.finditer(markup):
        attr_val = match.group(1) or match.group(2) or match.group(3) or ""
        token_match = _MFA_TOKEN_RE.search(attr_val)
        if token_match:
            mfa_markers.append(f"dom:input_mfa={attr_val}")
            break
    for phrase in (
        "two-factor",
        "authenticator app",
        "one-time passcode",
        "enter verification code",
        "security key",
    ):
        if phrase in title_lower:
            mfa_markers.append(f"title:{phrase}")
        elif phrase in interstitial_lower:
            mfa_markers.append(f"interstitial:{phrase}")
    if _WORD_2FA_RE.search(raw_title):
        mfa_markers.append("title:2fa")
    elif is_short_interstitial and _WORD_2FA_RE.search(visible_text):
        mfa_markers.append("interstitial:2fa")
    if mfa_markers:
        return _emit(
            "mfa",
            "Multi-factor authentication prompt detected; automation halted.",
            mfa_markers,
            "Enter your MFA / verification code directly in the visible browser window, then resume.",
        )

    # 5. Login wall / authentication gate
    login_markers: list[str] = []
    has_password_input = bool(_PASSWORD_INPUT_RE.search(markup))
    if has_password_input:
        login_markers.append("dom:input[type=password]")
    if status_code in (401, 407):
        login_markers.append(f"http:{status_code}")

    has_auth_phrase = False
    for phrase in (
        "sign in to continue",
        "log in to continue",
        "please sign in",
        "authentication required",
    ):
        if phrase in title_lower:
            login_markers.append(f"title:{phrase}")
            has_auth_phrase = True
        elif phrase in interstitial_lower:
            login_markers.append(f"interstitial:{phrase}")
            has_auth_phrase = True

    has_auth_form = any(_INPUT_TAG_RE.search(m.group(0)) for m in _FORM_INPUT_RE.finditer(markup))
    has_login_path = bool(_LOGIN_PATH_RE.search(parsed_path)) and not is_docs_path
    if has_login_path and (has_password_input or has_auth_form or has_auth_phrase):
        login_markers.append(f"path:{parsed_path}")
    if status_code == 403 and (
        has_password_input
        or has_auth_phrase
        or has_login_path
        or "sign in" in title_lower
        or "log in" in title_lower
        or "unauthorized" in title_lower
        or "sign in" in interstitial_lower
        or "log in" in interstitial_lower
    ):
        login_markers.append("http:403+auth")

    if login_markers:
        return _emit(
            "login_wall",
            "Authentication or login wall detected; automation halted.",
            login_markers,
            "Sign in directly in the visible browser window, then resume.",
        )

    return HumanHandoffSignal(
        required=False,
        status="OK",
        category="",
        reason="",
        url=raw_url,
        title=raw_title,
        markers=(),
        user_hint="",
    )


@dataclass(frozen=True)
class GroundedElement:
    """Resolved on-page UI element produced by :class:`UniversalWebGrounder`."""

    tier: str
    x: float
    y: float
    bbox: tuple[float, float, float, float]
    role: str
    name: str
    selector: str = ""
    confidence: float = 1.0
    latency_ms: float = 0.0
    vlm_tokens_used: int = 0
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this grounded element."""
        return {
            "tier": self.tier,
            "x": self.x,
            "y": self.y,
            "bbox": list(self.bbox),
            "role": self.role,
            "name": self.name,
            "selector": self.selector,
            "confidence": self.confidence,
            "latency_ms": self.latency_ms,
            "vlm_tokens_used": self.vlm_tokens_used,
            "details": dict(self.details),
        }


_JS_COMMON_HELPERS = r"""
function normWs(s) {
  return String(s || '').replace(/\s+/g, ' ').trim();
}
function escIdent(s) {
  if (window.CSS && typeof window.CSS.escape === 'function') {
    return window.CSS.escape(s);
  }
  return String(s || '').replace(/([!"#$%&'()*+,./:;<=>?@[\\\]^`{|}~])/g, '\\$1');
}
function collectAllElements(root, out, inShadow) {
  if (!root || !root.querySelectorAll) return out;
  const nodes = root.querySelectorAll('*');
  for (const el of nodes) {
    out.push({ el, inShadow });
    if (el.shadowRoot) {
      collectAllElements(el.shadowRoot, out, true);
    }
  }
  return out;
}
function isVisible(el) {
  let node = el;
  while (node && node.nodeType === 1) {
    const st = window.getComputedStyle(node);
    if (!st) break;
    if (st.display === 'none' || st.visibility === 'hidden' || st.visibility === 'collapse' || parseFloat(st.opacity) === 0) {
      return false;
    }
    if (node.parentElement) {
      node = node.parentElement;
    } else {
      const root = node.getRootNode ? node.getRootNode() : null;
      node = (root && root.host) ? root.host : null;
    }
  }
  const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
  return Boolean(rect && rect.width > 0 && rect.height > 0);
}
function isDisabled(el) {
  return Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true');
}
function inferRole(el) {
  const explicit = (el.getAttribute('role') || '').trim().toLowerCase();
  if (explicit) return explicit;
  const tag = (el.tagName || '').toLowerCase();
  if (tag === 'button') return 'button';
  if (tag === 'a' && el.hasAttribute('href')) return 'link';
  if (tag === 'select') return 'combobox';
  if (tag === 'textarea') return 'textbox';
  if (tag === 'input') {
    const t = (el.getAttribute('type') || 'text').toLowerCase();
    if (t === 'button' || t === 'submit' || t === 'reset') return 'button';
    if (t === 'checkbox') return 'checkbox';
    if (t === 'radio') return 'radio';
    if (t === 'search') return 'searchbox';
    if (t === 'range') return 'slider';
    return 'textbox';
  }
  if (tag === 'summary') return 'button';
  if (tag === 'option') return 'option';
  if (tag === 'nav') return 'navigation';
  if (tag === 'main') return 'main';
  if (/^h[1-6]$/.test(tag)) return 'heading';
  return tag;
}
function accessibleName(el) {
  const root = el.getRootNode ? el.getRootNode() : document;
  const labelledBy = (el.getAttribute('aria-labelledby') || '').trim();
  if (labelledBy) {
    const parts = [];
    for (const id of labelledBy.split(/\s+/)) {
      const ref = (root && root.getElementById ? root.getElementById(id) : null) || document.getElementById(id);
      if (ref) parts.push(normWs(ref.innerText || ref.textContent || ''));
    }
    const joined = normWs(parts.join(' '));
    if (joined) return joined.slice(0, 240);
  }
  const aria = normWs(el.getAttribute('aria-label') || '');
  if (aria) return aria.slice(0, 240);
  const elId = (el.getAttribute('id') || '').trim();
  if (elId && root && root.querySelector) {
    const lbl = root.querySelector('label[for="' + elId.replace(/"/g, '\\"') + '"]');
    if (lbl) {
      const txt = normWs(lbl.innerText || lbl.textContent || '');
      if (txt) return txt.slice(0, 240);
    }
  }
  const parentLabel = el.closest ? el.closest('label') : null;
  if (parentLabel) {
    const txt = normWs(parentLabel.innerText || parentLabel.textContent || '');
    if (txt) return txt.slice(0, 240);
  }
  const tag = (el.tagName || '').toLowerCase();
  if (tag === 'input') {
    const t = (el.getAttribute('type') || 'text').toLowerCase();
    if ((t === 'button' || t === 'submit' || t === 'reset') && el.value) {
      return normWs(el.value).slice(0, 240);
    }
  }
  const alt = normWs(el.getAttribute('alt') || '');
  if (alt) return alt.slice(0, 240);
  const inner = normWs(el.innerText || el.textContent || '');
  if (inner) return inner.slice(0, 240);
  const title = normWs(el.getAttribute('title') || '');
  if (title) return title.slice(0, 240);
  const nameAttr = normWs(el.getAttribute('name') || '');
  if (nameAttr) return nameAttr.slice(0, 240);
  return '';
}
function localSelector(el) {
  const tag = (el.tagName || '').toLowerCase();
  const id = (el.getAttribute('id') || '').trim();
  if (id) return '#' + escIdent(id);
  const testId = (el.getAttribute('data-testid') || '').trim();
  if (testId) return tag + '[data-testid="' + testId.replace(/"/g, '\\"') + '"]';
  const parts = [];
  let cur = el;
  let depth = 0;
  while (cur && cur.nodeType === 1 && depth < 4) {
    const ctag = (cur.tagName || '').toLowerCase();
    const cid = (cur.getAttribute('id') || '').trim();
    if (cid) {
      parts.unshift('#' + escIdent(cid));
      break;
    }
    let seg = ctag;
    const parent = cur.parentElement;
    if (parent) {
      const sameTag = Array.from(parent.children).filter((c) => c.tagName === cur.tagName);
      if (sameTag.length > 1) {
        seg += ':nth-of-type(' + (sameTag.indexOf(cur) + 1) + ')';
      }
    }
    parts.unshift(seg);
    cur = parent;
    depth += 1;
  }
  return parts.join(' > ');
}
function buildSelector(el) {
  const root = el.getRootNode ? el.getRootNode() : null;
  if (root && root.host) {
    return buildSelector(root.host) + ' >>> ' + localSelector(el);
  }
  return localSelector(el);
}
function isInteractive(el) {
  const tag = (el.tagName || '').toLowerCase();
  if (tag === 'button' || tag === 'input' || tag === 'select' || tag === 'textarea' || tag === 'summary' || tag === 'option') {
    return true;
  }
  if (tag === 'a' && el.hasAttribute('href')) return true;
  const role = (el.getAttribute('role') || '').trim().toLowerCase();
  if (['button', 'link', 'tab', 'menuitem', 'checkbox', 'radio', 'switch', 'combobox', 'textbox', 'searchbox', 'option', 'slider'].includes(role)) {
    return true;
  }
  if (el.hasAttribute('onclick')) return true;
  const tabIdx = el.getAttribute('tabindex');
  if (tabIdx !== null && tabIdx !== '' && parseInt(tabIdx, 10) >= 0) return true;
  return false;
}
"""

_JS_SNAPSHOT_EXPR = (
    "(() => {\n"
    + _JS_COMMON_HELPERS
    + r"""
const entries = collectAllElements(document, [], false);
const interactive = [];
const mdLines = [];
for (const { el, inShadow } of entries) {
  const tag = (el.tagName || '').toLowerCase();
  if (tag === 'script' || tag === 'style' || tag === 'noscript' || tag === 'meta' || tag === 'link') {
    continue;
  }
  const vis = isVisible(el);
  if (isInteractive(el)) {
    const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : { left: 0, top: 0, width: 0, height: 0 };
    interactive.push({
      tag,
      role: inferRole(el),
      name: accessibleName(el),
      id: (el.getAttribute('id') || '').trim(),
      selector: buildSelector(el),
      href: el.getAttribute('href') || '',
      type: el.getAttribute('type') || '',
      disabled: isDisabled(el),
      visible: vis,
      bbox: [rect.left, rect.top, rect.width, rect.height],
      in_shadow: inShadow,
    });
  }
  if (vis && mdLines.length < 300) {
    if (/^h[1-6]$/.test(tag)) {
      const lvl = parseInt(tag[1], 10);
      const t = normWs(el.innerText || el.textContent || '').slice(0, 200);
      if (t) mdLines.push('#'.repeat(lvl) + ' ' + t);
    } else if (tag === 'p' || tag === 'li') {
      const t = normWs(el.innerText || el.textContent || '').slice(0, 240);
      if (t) mdLines.push((tag === 'li' ? '- ' : '') + t);
    } else if (tag === 'a' && el.hasAttribute('href')) {
      const t = accessibleName(el);
      if (t) mdLines.push('[' + t + '](' + (el.getAttribute('href') || '') + ')');
    } else if (tag === 'button') {
      const t = accessibleName(el);
      if (t) mdLines.push('[' + t + ']');
    }
  }
}
const bodyText = document.body ? normWs(document.body.innerText || document.body.textContent || '') : '';
return {
  url: String(location.href || ''),
  title: String(document.title || ''),
  html_head: document.head ? String(document.head.innerHTML || '').slice(0, 8000) : '',
  text: bodyText.slice(0, 50000),
  markdown: mdLines.join('\n').slice(0, 50000),
  interactive_elements: interactive.slice(0, 500),
};
})()
"""
)

_JS_COLLECT_INTERACTIVE_EXPR = (
    "(() => {\n"
    + _JS_COMMON_HELPERS
    + r"""
const entries = collectAllElements(document, [], false);
const items = [];
for (const { el, inShadow } of entries) {
  if (!isInteractive(el)) continue;
  if (isDisabled(el)) continue;
  if (!isVisible(el)) continue;
  const rect = el.getBoundingClientRect();
  if (!rect || rect.width <= 0 || rect.height <= 0) continue;
  items.push({
    tag: (el.tagName || '').toLowerCase(),
    role: inferRole(el),
    name: accessibleName(el),
    aria_label: normWs(el.getAttribute('aria-label') || ''),
    title: normWs(el.getAttribute('title') || ''),
    alt: normWs(el.getAttribute('alt') || ''),
    text: normWs(el.innerText || el.textContent || '').slice(0, 240),
    selector: buildSelector(el),
    bbox: [rect.left, rect.top, rect.width, rect.height],
    in_shadow: inShadow,
  });
}
return items.slice(0, 1000);
})()
"""
)


def _build_js_query_selector_expr(selector: str) -> str:
    return (
        "(() => {\n"
        + _JS_COMMON_HELPERS
        + f"const sel = {json.dumps(selector)};\n"
        + r"""
function queryDeep(root, query) {
  try {
    const direct = root.querySelector ? root.querySelector(query) : null;
    if (direct) return direct;
  } catch (err) {
    return { __selector_error: String(err) };
  }
  const nodes = root.querySelectorAll ? root.querySelectorAll('*') : [];
  for (const node of nodes) {
    if (node.shadowRoot) {
      const found = queryDeep(node.shadowRoot, query);
      if (found) return found;
    }
  }
  return null;
}
let el = null;
if (sel.includes('>>>')) {
  const parts = sel.split('>>>').map((p) => p.trim()).filter(Boolean);
  let root = document;
  for (let i = 0; i < parts.length; i++) {
    let found = null;
    try {
      found = root.querySelector ? root.querySelector(parts[i]) : null;
    } catch (err) {
      return { ok: false, error: 'invalid selector: ' + String(err) };
    }
    if (!found) break;
    if (i === parts.length - 1) {
      el = found;
    } else if (found.shadowRoot) {
      root = found.shadowRoot;
    } else {
      break;
    }
  }
} else {
  el = queryDeep(document, sel);
}
if (el && el.__selector_error) {
  return { ok: false, error: 'invalid selector: ' + el.__selector_error };
}
if (!el) return { ok: false, error: 'selector not found' };
if (isDisabled(el)) return { ok: false, error: 'element is disabled' };
if (!isVisible(el)) return { ok: false, error: 'element is hidden or zero-sized' };
if (typeof el.scrollIntoView === 'function') {
  try { el.scrollIntoView({ block: 'center', inline: 'center' }); } catch (_) {}
}
const rect = el.getBoundingClientRect();
if (!rect || rect.width <= 0 || rect.height <= 0) {
  return { ok: false, error: 'element has zero rect' };
}
return {
  ok: true,
  tag: (el.tagName || '').toLowerCase(),
  role: inferRole(el),
  name: accessibleName(el),
  selector: buildSelector(el),
  bbox: [rect.left, rect.top, rect.width, rect.height],
};
})()
"""
    )


def _extract_ax_field_value(raw: Any) -> str:
    if isinstance(raw, dict):
        return str(raw.get("value") or "").strip()
    if raw is None:
        return ""
    return str(raw).strip()


def _summarize_ax_nodes(nodes: list[dict[str, Any]], *, limit: int = 200) -> list[dict[str, Any]]:
    interesting_roles = {
        "button",
        "link",
        "textbox",
        "searchbox",
        "combobox",
        "checkbox",
        "radio",
        "switch",
        "tab",
        "tabpanel",
        "menuitem",
        "option",
        "slider",
        "heading",
        "navigation",
        "main",
        "banner",
        "contentinfo",
        "complementary",
        "region",
        "form",
        "dialog",
        "alert",
    }
    summary: list[dict[str, Any]] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        role_val = _extract_ax_field_value(node.get("role"))
        name_val = _extract_ax_field_value(node.get("name"))
        ignored = bool(node.get("ignored", False))
        if ignored:
            continue
        if role_val.lower() not in interesting_roles and not name_val:
            continue
        summary.append(
            {
                "role": role_val,
                "name": name_val,
                "ignored": ignored,
                "backendDOMNodeId": node.get("backendDOMNodeId"),
            }
        )
        if len(summary) >= limit:
            break
    return summary


def _looks_like_css_selector(target: str) -> bool:
    t = target.strip()
    if not t:
        return False
    if t.startswith(("#", ".", "[")):
        return True
    if any(ch in t for ch in (">", "=", ":nth-", "::")):
        return True
    return False


def _tokenize(text: str) -> set[str]:
    return {m.group(0).lower() for m in _TOKEN_SPLIT_RE.finditer(text or "") if m.group(0)}


def _extract_pyramid_tokens(res: Any) -> tuple[int, bool]:
    requests_made = int(getattr(res, "requests_made", 0) or 0)
    raw_vlm_tokens = getattr(res, "vlm_tokens_used", None)
    if raw_vlm_tokens is not None:
        return max(0, int(raw_vlm_tokens)), False
    in_tok = int(getattr(res, "input_tokens", 0) or 0)
    out_tok = int(getattr(res, "output_tokens", 0) or 0)
    if in_tok + out_tok > 0:
        return in_tok + out_tok, False
    return max(1, requests_made) * 200, True


class UniversalWebGrounder:
    """Site-agnostic 3-tier grounding cascade: AXTree+DOM -> text/selector -> Jev vision."""

    def __init__(
        self,
        vision_pyramid: JevVisualPyramid | None = None,
        element_store: ElementStore | None = None,
        *,
        ax_tree_depth: int = DEFAULT_AX_TREE_DEPTH,
        screenshot_format: str = DEFAULT_SCREENSHOT_FORMAT,
        screenshot_quality: int = DEFAULT_SCREENSHOT_QUALITY,
    ) -> None:
        self.vision_pyramid = vision_pyramid
        self.element_store = element_store
        self.ax_tree_depth = max(1, int(ax_tree_depth))
        self.screenshot_format = str(screenshot_format or DEFAULT_SCREENSHOT_FORMAT).strip().lower()
        self.screenshot_quality = int(screenshot_quality)

    async def _fetch_ax_tree_best_effort(
        self,
        manager: CDPChannelManager,
        session_id: str,
        *,
        depth: int | None = None,
        timeout: float = 10.0,
    ) -> list[dict[str, Any]]:
        try:
            await manager.send_command(session_id, "Accessibility.enable", timeout=timeout)
        except Exception:
            pass
        try:
            effective_depth = self.ax_tree_depth if depth is None else int(depth)
            params: dict[str, Any] = {"depth": max(1, effective_depth)}
            resp = await manager.send_command(
                session_id,
                "Accessibility.getFullAXTree",
                params,
                timeout=timeout,
            )
            nodes = (resp.get("result") or {}).get("nodes")
            return [n for n in nodes if isinstance(n, dict)] if isinstance(nodes, list) else []
        except Exception:
            return []

    async def _eval_value(
        self,
        manager: CDPChannelManager,
        session_id: str,
        expression: str,
        *,
        timeout: float = 10.0,
    ) -> Any:
        resp = await manager.send_command(
            session_id,
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True},
            timeout=timeout,
        )
        return ((resp.get("result") or {}).get("result") or {}).get("value")

    async def extract_page_snapshot(
        self,
        manager: CDPChannelManager,
        session_id: str,
        *,
        include_ax_tree: bool = True,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Extract a site-agnostic page snapshot including open Shadow DOM and AXTree."""
        val = await self._eval_value(manager, session_id, _JS_SNAPSHOT_EXPR, timeout=timeout)
        snapshot: dict[str, Any] = dict(val) if isinstance(val, dict) else {}
        snapshot.setdefault("url", "")
        snapshot.setdefault("title", "")
        snapshot.setdefault("html_head", "")
        snapshot.setdefault("text", "")
        snapshot.setdefault("markdown", "")
        snapshot.setdefault("interactive_elements", [])
        if include_ax_tree:
            ax_nodes = await self._fetch_ax_tree_best_effort(manager, session_id, timeout=timeout)
            snapshot["ax_node_count"] = len(ax_nodes)
            snapshot["ax_summary"] = _summarize_ax_nodes(ax_nodes)
        else:
            snapshot["ax_node_count"] = 0
            snapshot["ax_summary"] = []
        return snapshot

    async def ground(
        self,
        *,
        manager: CDPChannelManager,
        session_id: str,
        target: str,
        selector: str | None = None,
        origin: str = "",
        route_pattern: str = "/",
        viewport_hash: str | None = None,
        min_tier0_confidence: float = 0.80,
        force_vision: bool = False,
        timeout: float = 10.0,
    ) -> GroundedElement | None:
        """Locate *target* using Tier 0 ElementStore/AXTree+DOM, Tier 1 text/selector, then Tier 2 vision."""
        start_ns = time.perf_counter_ns()
        role, name = parse_target(target)
        role_l = role.strip().lower()
        name_l = name.strip().lower()

        def _elapsed_ms() -> float:
            return round((time.perf_counter_ns() - start_ns) / 1_000_000.0, 3)

        def _to_grounded(
            item: dict[str, Any],
            *,
            tier: str,
            confidence: float,
            details: dict[str, Any] | None = None,
        ) -> GroundedElement:
            raw_bbox = item.get("bbox") or [0.0, 0.0, 0.0, 0.0]
            bx = float(raw_bbox[0])
            by = float(raw_bbox[1])
            bw = float(raw_bbox[2])
            bh = float(raw_bbox[3])
            return GroundedElement(
                tier=tier,
                x=bx + bw / 2.0,
                y=by + bh / 2.0,
                bbox=(bx, by, bw, bh),
                role=str(item.get("role") or role_l or ""),
                name=str(item.get("name") or name or target),
                selector=str(item.get("selector") or selector or ""),
                confidence=confidence,
                latency_ms=_elapsed_ms(),
                vlm_tokens_used=0,
                details=dict(details or {}),
            )

        if not force_vision:
            # Tier 0 fast path: ElementStore.lookup_tier0 (<5ms, $0, zero CDP/vision calls)
            if self.element_store is not None and hasattr(self.element_store, "lookup_tier0"):
                try:
                    t0_hit = self.element_store.lookup_tier0(
                        name or target,
                        app_origin=origin,
                        route_pattern=route_pattern,
                        viewport_hash=viewport_hash or "",
                        min_confidence=min_tier0_confidence,
                    )
                except Exception:
                    t0_hit = None
                if t0_hit is not None:
                    unpacked = _unpack_bbox_xywh(getattr(t0_hit.record, "bbox", None))
                    if unpacked is not None:
                        bx, by, bw, bh = unpacked
                        rec_locator = dict(getattr(t0_hit.record, "locator", None) or {})
                        rec_selector = str(rec_locator.get("selector") or selector or "")
                        return GroundedElement(
                            tier="tier0_element_store",
                            x=bx + bw / 2.0,
                            y=by + bh / 2.0,
                            bbox=(bx, by, bw, bh),
                            role=str(getattr(t0_hit.record, "role_tag", "") or role_l or ""),
                            name=str(
                                getattr(t0_hit.record, "visible_text", "")
                                or getattr(t0_hit.record, "element_key", "")
                                or name
                                or target
                            ),
                            selector=rec_selector,
                            confidence=float(t0_hit.confidence),
                            latency_ms=_elapsed_ms(),
                            vlm_tokens_used=0,
                            details={
                                "source": "element_store.lookup_tier0",
                                "element_key": getattr(t0_hit.record, "element_key", ""),
                                "locator": rec_locator,
                                "viewport_hash": getattr(t0_hit.record, "viewport_hash", ""),
                            },
                        )

            ax_nodes = await self._fetch_ax_tree_best_effort(manager, session_id, timeout=timeout)
            ax_pairs = {
                (
                    _extract_ax_field_value(n.get("role")).lower(),
                    _extract_ax_field_value(n.get("name")).lower(),
                )
                for n in ax_nodes
                if not n.get("ignored", False)
            }
            ax_names = {n for _, n in ax_pairs if n}

            # Tier 0: explicit selector or exact AXTree+DOM role/name match
            if selector:
                sel_val = await self._eval_value(
                    manager,
                    session_id,
                    _build_js_query_selector_expr(selector),
                    timeout=timeout,
                )
                if isinstance(sel_val, dict) and sel_val.get("ok"):
                    item_role = str(sel_val.get("role") or "").lower()
                    item_name = str(sel_val.get("name") or "").lower()
                    return _to_grounded(
                        sel_val,
                        tier="tier0_axtree_dom",
                        confidence=1.0,
                        details={
                            "match": "explicit_selector",
                            "ax_node_count": len(ax_nodes),
                            "ax_corroborated": (item_role, item_name) in ax_pairs or (bool(item_name) and item_name in ax_names),
                        },
                    )

            interactive_val = await self._eval_value(
                manager,
                session_id,
                _JS_COLLECT_INTERACTIVE_EXPR,
                timeout=timeout,
            )
            items = (
                [x for x in interactive_val if isinstance(x, dict)]
                if isinstance(interactive_val, list)
                else []
            )

            best_t0: tuple[int, dict[str, Any], bool] | None = None
            for item in items:
                item_role = str(item.get("role") or "").strip().lower()
                item_name = str(item.get("name") or "").strip().lower()
                item_aria = str(item.get("aria_label") or "").strip().lower()
                item_text = str(item.get("text") or "").strip().lower()
                ax_corroborated = (item_role, item_name) in ax_pairs or (
                    bool(name_l) and (role_l, name_l) in ax_pairs
                )

                role_ok = (not role_l) or (item_role == role_l)
                name_exact = bool(name_l) and (
                    item_name == name_l or item_aria == name_l or item_text == name_l
                )
                score = 0
                if role_l and name_l and item_role == role_l and name_exact:
                    score = 100 + (10 if ax_corroborated else 0)
                elif (not role_l) and name_exact:
                    score = 90 + (10 if item_name in ax_names else 0)
                elif role_l and (not name_l) and role_ok:
                    score = 70 + (10 if ax_corroborated else 0)

                if score > 0 and (best_t0 is None or score > best_t0[0]):
                    best_t0 = (score, item, ax_corroborated)

            if best_t0 is not None:
                score, item, ax_corroborated = best_t0
                return _to_grounded(
                    item,
                    tier="tier0_axtree_dom",
                    confidence=0.98 if ax_corroborated else 0.92,
                    details={
                        "match": "exact_role_name" if (role_l and name_l) else ("exact_name" if name_l else "exact_role"),
                        "ax_node_count": len(ax_nodes),
                        "ax_corroborated": ax_corroborated,
                        "score": score,
                    },
                )

            # Tier 1: direct CSS selector in target or partial/fuzzy text/ARIA match
            if _looks_like_css_selector(target):
                sel_val = await self._eval_value(
                    manager,
                    session_id,
                    _build_js_query_selector_expr(target.strip()),
                    timeout=timeout,
                )
                if isinstance(sel_val, dict) and sel_val.get("ok"):
                    return _to_grounded(
                        sel_val,
                        tier="tier1_text_selector",
                        confidence=0.9,
                        details={"match": "target_css_selector"},
                    )

            query_text = (name or target).strip().lower()
            query_tokens = _tokenize(query_text)
            best_t1: tuple[float, dict[str, Any], str] | None = None
            for item in items:
                item_role = str(item.get("role") or "").strip().lower()
                if role_l and item_role != role_l:
                    continue
                haystack_parts = [
                    str(item.get("name") or ""),
                    str(item.get("aria_label") or ""),
                    str(item.get("text") or ""),
                    str(item.get("title") or ""),
                    str(item.get("alt") or ""),
                ]
                haystack = " ".join(p for p in haystack_parts if p).strip().lower()
                if not haystack:
                    continue
                if query_text and query_text in haystack:
                    # Prefer tighter matches
                    tightness = min(1.0, len(query_text) / max(1, len(haystack)))
                    score_f = 0.75 + 0.2 * tightness
                    if best_t1 is None or score_f > best_t1[0]:
                        best_t1 = (score_f, item, "substring")
                elif query_tokens:
                    item_tokens = _tokenize(haystack)
                    if not item_tokens:
                        continue
                    overlap = len(query_tokens & item_tokens)
                    recall = overlap / len(query_tokens)
                    jaccard = overlap / len(query_tokens | item_tokens)
                    if recall >= 0.5:
                        score_f = 0.5 * recall + 0.25 * jaccard
                        if best_t1 is None or score_f > best_t1[0]:
                            best_t1 = (score_f, item, "token_overlap")

            if best_t1 is not None:
                score_f, item, match_kind = best_t1
                return _to_grounded(
                    item,
                    tier="tier1_text_selector",
                    confidence=round(min(0.95, score_f), 3),
                    details={"match": match_kind, "score": round(score_f, 3)},
                )

        # Tier 2: Jev visual pyramid fallback
        if self.vision_pyramid is not None and hasattr(self.vision_pyramid, "find_target"):
            shot_params: dict[str, Any] = {"format": self.screenshot_format}
            if self.screenshot_format != "png" and self.screenshot_quality is not None:
                shot_params["quality"] = int(self.screenshot_quality)
            shot_resp = await manager.send_command(
                session_id,
                "Page.captureScreenshot",
                shot_params,
                timeout=timeout,
            )
            shot_b64 = str((shot_resp.get("result") or {}).get("data") or "")
            if not shot_b64:
                return None
            shot_bytes = base64.b64decode(shot_b64)
            vis_res = self.vision_pyramid.find_target(
                shot_bytes,
                target,
                element_store=self.element_store,
                app_origin=origin,
            )
            tokens_used, tokens_estimated = _extract_pyramid_tokens(vis_res)
            abstained = bool(getattr(vis_res, "abstained", False))
            matches = list(getattr(vis_res, "matches", None) or ())
            if abstained or not matches:
                return None
            top = matches[0]
            unpacked = _unpack_bbox_xywh(getattr(top, "bbox_px", None))
            if unpacked is None:
                return None
            bx, by, bw, bh = unpacked
            cx = bx + bw / 2.0
            cy = by + bh / 2.0
            details: dict[str, Any] = {
                "source": "vision_pyramid",
                "bbox_px": [bx, by, bw, bh],
                "requests_made": int(getattr(vis_res, "requests_made", 0) or 0),
                "estimated_cost_usd": getattr(vis_res, "estimated_cost_usd", None),
                "answered_model": getattr(vis_res, "answered_model", None),
                "tile_id": getattr(top, "tile_id", None),
                "tokens_estimated": tokens_estimated,
            }
            return GroundedElement(
                tier="tier2_jev_vision",
                x=cx,
                y=cy,
                bbox=(bx, by, bw, bh),
                role=role_l or "visual",
                name=name or target,
                selector="",
                confidence=float(getattr(top, "confidence", 0.0) or 0.0),
                latency_ms=_elapsed_ms(),
                vlm_tokens_used=tokens_used,
                details=details,
            )

        return None


async def extract_page_snapshot(
    manager: CDPChannelManager,
    session_id: str,
    *,
    include_ax_tree: bool = True,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Extract a site-agnostic page snapshot from *session_id* via :class:`UniversalWebGrounder`."""
    return await UniversalWebGrounder().extract_page_snapshot(
        manager,
        session_id,
        include_ax_tree=include_ax_tree,
        timeout=timeout,
    )


class _PageScopedTransport:
    """Adapter that strips synthetic ``direct:...`` sessionIds for direct page WebSockets."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.ws_url = getattr(inner, "ws_url", "")

    async def connect(self) -> None:
        if hasattr(self._inner, "connect"):
            await self._inner.connect()

    async def close(self) -> None:
        if hasattr(self._inner, "close"):
            await self._inner.close()

    async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
        sid = payload.get("sessionId")
        if isinstance(sid, str) and sid.startswith("direct:"):
            outbound = {k: v for k, v in payload.items() if k != "sessionId"}
        else:
            outbound = payload
        return await self._inner.send(outbound)


class LiveCDPActuator:
    """Full-capability WebSocket CDP actuator with focus-theft accounting and event capture."""

    def __init__(
        self,
        *,
        manager: CDPChannelManager | None = None,
        session_id: str | None = None,
        ws_url: str = "",
        target_id: str | None = None,
        origin: str = "",
        allowlist: TargetAllowlist | None = None,
        kill_switch: Callable[[], bool] | None = None,
        transport_factory: Callable[..., Any] | None = None,
        vision_pyramid: JevVisualPyramid | None = None,
        element_store: ElementStore | None = None,
        owned_pids: set[int] | list[int] | tuple[int, ...] | None = None,
        grounder: UniversalWebGrounder | None = None,
        connect_timeout: float = 10.0,
        max_event_buffer: int = 500,
    ) -> None:
        attached_mode = manager is not None and session_id is not None
        direct_mode = bool(ws_url)
        if not attached_mode and not direct_mode:
            raise ValueError("LiveCDPActuator requires either (manager, session_id) or ws_url")

        self.manager: CDPChannelManager | None = manager
        self.session_id: str = str(session_id or "")
        self.ws_url: str = str(ws_url or "")
        self.target_id: str | None = target_id.strip() if target_id else None
        self.origin: str = origin
        self.allowlist: TargetAllowlist | None = allowlist
        self.kill_switch: Callable[[], bool] | None = kill_switch
        self.transport_factory: Callable[..., Any] | None = transport_factory
        self.vision_pyramid: JevVisualPyramid | None = vision_pyramid
        self.element_store: ElementStore | None = element_store
        self.owned_pids = owned_pids
        self.grounder: UniversalWebGrounder = (
            grounder
            if grounder is not None
            else UniversalWebGrounder(
                vision_pyramid=vision_pyramid,
                element_store=element_store,
            )
        )
        self.connect_timeout: float = float(connect_timeout)
        self._network_events: deque[dict[str, Any]] = deque(maxlen=max(1, int(max_event_buffer)))
        self._console_events: deque[dict[str, Any]] = deque(maxlen=max(1, int(max_event_buffer)))
        self._raw_transport: Any = None
        self._owns_transport: bool = False
        self._connected: bool = attached_mode

    def handle_cdp_event(self, msg: dict[str, Any]) -> None:
        """Buffer incoming ``Network.*``, ``Runtime.*``, and ``Log.entryAdded`` CDP events."""
        if not isinstance(msg, dict):
            return
        method = str(msg.get("method") or "")
        if not method:
            return
        if method.startswith("Network."):
            self._network_events.append(msg)
        elif method in ("Runtime.consoleAPICalled", "Runtime.exceptionThrown", "Log.entryAdded"):
            self._console_events.append(msg)

    def _effective_allowlist(self) -> TargetAllowlist:
        if self.allowlist is not None:
            return self.allowlist
        if self.origin:
            return TargetAllowlist(allowed_origins=[self.origin])
        return TargetAllowlist()

    def _assert_not_killed(self) -> None:
        if self.manager is not None:
            self.manager._assert_not_killed()
            return
        if self.kill_switch is not None:
            try:
                engaged = bool(self.kill_switch())
            except Exception as exc:
                raise KillSwitchError(
                    f"CDP kill switch check failed closed: {exc}",
                    details={"source": "external_error"},
                ) from exc
            if engaged:
                raise KillSwitchError(
                    "CDP channel halted by external kill switch",
                    details={"source": "external"},
                )

    def _build_transport(self) -> Any:
        if self.transport_factory is not None:
            try:
                return self.transport_factory(
                    self.ws_url,
                    connect_timeout=self.connect_timeout,
                    event_handler=self.handle_cdp_event,
                )
            except TypeError:
                return self.transport_factory(self.ws_url)
        return WebSocketCDPTransport(
            self.ws_url,
            connect_timeout=self.connect_timeout,
            event_handler=self.handle_cdp_event,
        )

    def _require_ready(self) -> tuple[CDPChannelManager, str]:
        if self.manager is None or not self.session_id:
            raise BridgeError("LiveCDPActuator is not connected; call connect() first")
        return self.manager, self.session_id

    def _focus_fields(self, before_hwnd: int | None, after_hwnd: int | None) -> dict[str, Any]:
        return _measure_focus_theft(before_hwnd, after_hwnd, owned_pids=self.owned_pids)

    async def connect(self) -> LiveCDPActuator:
        """Connect to CDP (flattened browser WS or direct page WS) with allowlist & kill-switch checks."""
        if self._connected and self.manager is not None and self.session_id:
            return self
        if not self.ws_url:
            raise BridgeError("LiveCDPActuator has no ws_url to connect")

        allowlist = self._effective_allowlist()
        check_tid = self.target_id or _derive_synthetic_target_id(self.ws_url)
        self._assert_not_killed()
        allowlist.check_target(check_tid, self.origin)

        raw_transport = self._build_transport()
        self._raw_transport = raw_transport
        self._owns_transport = True

        try:
            if self.target_id is not None:
                if hasattr(raw_transport, "connect"):
                    await raw_transport.connect()
                manager = CDPChannelManager(
                    raw_transport,
                    allowlist=allowlist,
                    kill_switch=self.kill_switch,
                )
                attach_resp = await asyncio.wait_for(
                    raw_transport.send(
                        {
                            "id": 900101,
                            "method": "Target.attachToTarget",
                            "params": {"targetId": self.target_id, "flatten": True},
                        }
                    ),
                    timeout=self.connect_timeout,
                )
                if isinstance(attach_resp, dict) and "error" in attach_resp:
                    raise BridgeError(f"Target.attachToTarget failed: {attach_resp['error']}")
                session_id = str(((attach_resp or {}).get("result") or {}).get("sessionId") or "").strip()
                if not session_id:
                    raise BridgeError("Target.attachToTarget returned empty sessionId")
                manager.register_tab(
                    target_id=self.target_id,
                    session_id=session_id,
                    origin=self.origin,
                )
                self.manager = manager
                self.session_id = session_id
            else:
                scoped_transport = _PageScopedTransport(raw_transport)
                await scoped_transport.connect()
                manager = CDPChannelManager(
                    scoped_transport,
                    allowlist=allowlist,
                    kill_switch=self.kill_switch,
                )
                session_id = f"direct:{check_tid}"
                manager.register_tab(
                    target_id=check_tid,
                    session_id=session_id,
                    origin=self.origin,
                )
                self.manager = manager
                self.session_id = session_id
            self._connected = True
            return self
        except Exception:
            await self.close()
            raise

    async def close(self) -> None:
        """Close the owned transport if this actuator created it."""
        raw = self._raw_transport
        owns = self._owns_transport
        self._raw_transport = None
        self._owns_transport = False
        self._connected = False
        if owns and raw is not None and hasattr(raw, "close"):
            await raw.close()

    async def __aenter__(self) -> LiveCDPActuator:
        return await self.connect()

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def evaluate(
        self,
        expression: str,
        *,
        await_promise: bool = False,
        return_by_value: bool = True,
        timeout: float = 10.0,
    ) -> Any:
        """Evaluate JavaScript in the attached page session."""
        manager, session_id = self._require_ready()
        resp = await manager.send_command(
            session_id,
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": bool(await_promise),
                "returnByValue": bool(return_by_value),
            },
            timeout=timeout,
        )
        res = resp.get("result") or {}
        if "exceptionDetails" in res:
            raise BridgeError(
                f"Runtime.evaluate exception: {res['exceptionDetails']}",
                details={"exceptionDetails": res["exceptionDetails"]},
            )
        remote = res.get("result") or {}
        return remote.get("value") if return_by_value else remote

    async def navigate(
        self,
        url: str,
        *,
        wait_ready: bool = True,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        """Navigate the attached page to *url* and optionally wait for ``readyState == 'complete'``."""
        manager, session_id = self._require_ready()
        before_hwnd = get_foreground_window()
        try:
            await manager.send_command(session_id, "Page.enable", timeout=timeout)
        except Exception:
            pass
        nav_resp = await manager.send_command(
            session_id,
            "Page.navigate",
            {"url": url},
            timeout=timeout,
        )
        nav_result = (nav_resp.get("result") or {}) if isinstance(nav_resp, dict) else {}
        error_text = str(nav_result.get("errorText") or "").strip()
        ready_state = ""
        if wait_ready and not error_text:
            deadline = time.monotonic() + max(0.1, float(timeout))
            while True:
                try:
                    ready_state = str(
                        await self.evaluate("document.readyState", timeout=min(5.0, timeout)) or ""
                    )
                except Exception:
                    ready_state = ""
                if ready_state == "complete" or time.monotonic() >= deadline:
                    break
                await asyncio.sleep(0.05)
        after_hwnd = get_foreground_window()
        return {
            "ok": not bool(error_text),
            "url": url,
            "frame_id": nav_result.get("frameId"),
            "ready_state": ready_state,
            "error": error_text or None,
            **self._focus_fields(before_hwnd, after_hwnd),
        }

    async def click(
        self,
        *,
        target: str | None = None,
        selector: str | None = None,
        x: float | None = None,
        y: float | None = None,
        button: str = "left",
        click_count: int = 1,
        origin: str = "",
        force_vision: bool = False,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Dispatch mouse move/press/release at *(x, y)* or grounded *target* / *selector*."""
        manager, session_id = self._require_ready()
        grounded: GroundedElement | None = None
        if x is None or y is None:
            if not target and not selector:
                return {
                    "ok": False,
                    "error": "click requires either (x, y) coordinates or target/selector",
                    **self._focus_fields(get_foreground_window(), get_foreground_window()),
                }
            grounded = await self.grounder.ground(
                manager=manager,
                session_id=session_id,
                target=target or "",
                selector=selector,
                origin=origin or self.origin,
                force_vision=force_vision,
                timeout=timeout,
            )
            if grounded is None:
                hwnd = get_foreground_window()
                return {
                    "ok": False,
                    "error": f"could not ground click target={target!r} selector={selector!r}",
                    **self._focus_fields(hwnd, hwnd),
                }
            click_x = float(grounded.x)
            click_y = float(grounded.y)
        else:
            click_x = float(x)
            click_y = float(y)

        before_hwnd = get_foreground_window()
        await manager.send_command(
            session_id,
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": click_x, "y": click_y, "button": "none"},
            timeout=timeout,
        )
        await manager.send_command(
            session_id,
            "Input.dispatchMouseEvent",
            {
                "type": "mousePressed",
                "x": click_x,
                "y": click_y,
                "button": button,
                "clickCount": int(click_count),
            },
            timeout=timeout,
        )
        await manager.send_command(
            session_id,
            "Input.dispatchMouseEvent",
            {
                "type": "mouseReleased",
                "x": click_x,
                "y": click_y,
                "button": button,
                "clickCount": int(click_count),
            },
            timeout=timeout,
        )
        after_hwnd = get_foreground_window()
        payload: dict[str, Any] = {
            "ok": True,
            "x": click_x,
            "y": click_y,
            "button": button,
            "click_count": int(click_count),
            **self._focus_fields(before_hwnd, after_hwnd),
        }
        if grounded is not None:
            payload["grounded"] = grounded.to_dict()
            payload["vlm_tokens_used"] = grounded.vlm_tokens_used
        return payload

    async def inspect_human_handoff(
        self,
        *,
        status_code: int | None = None,
        timeout: float = 10.0,
    ) -> HumanHandoffSignal:
        """Inspect the active page for human-handoff gates without acting on them."""
        val = await self.evaluate(
            """(() => ({
  url: String(location.href || ''),
  title: String(document.title || ''),
  html: document.documentElement ? String(document.documentElement.outerHTML || '').slice(0, 100000) : '',
  text: document.body ? String(document.body.innerText || document.body.textContent || '').slice(0, 10000) : '',
}))()""",
            timeout=timeout,
        )
        page = val if isinstance(val, dict) else {}
        return detect_human_handoff(
            url=str(page.get("url") or ""),
            title=str(page.get("title") or ""),
            html=str(page.get("html") or ""),
            text=str(page.get("text") or ""),
            status_code=status_code,
        )

    async def ground_and_click(
        self,
        target: str,
        *,
        selector: str | None = None,
        origin: str = "",
        force_vision: bool = False,
        button: str = "left",
        click_count: int = 1,
        check_handoff: bool = True,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Fail closed on human-handoff gates, otherwise ground *target* and click it."""
        if check_handoff:
            signal = await self.inspect_human_handoff(timeout=timeout)
            if signal.required:
                hwnd = get_foreground_window()
                return {
                    "ok": False,
                    "status": STATUS_HUMAN_HANDOFF_REQUIRED,
                    "handoff": signal.to_dict(),
                    "error": f"{STATUS_HUMAN_HANDOFF_REQUIRED}: {signal.reason}",
                    "before_hwnd": hwnd,
                    "after_hwnd": hwnd,
                    "after_hwnd_pid": None,
                    "focus_theft_events": 0,
                    "external_focus_change_events": 0,
                    "focus_theft_verified": True,
                }
        return await self.click(
            target=target,
            selector=selector,
            button=button,
            click_count=click_count,
            origin=origin or self.origin,
            force_vision=force_vision,
            timeout=timeout,
        )

    async def type_text(
        self,
        text: str,
        *,
        target: str | None = None,
        selector: str | None = None,
        clear_first: bool = False,
        origin: str = "",
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Optionally focus *target*/*selector*, optionally clear via Ctrl+A+Backspace, and insert *text*."""
        manager, session_id = self._require_ready()
        before_hwnd = get_foreground_window()
        click_info: dict[str, Any] | None = None
        if target or selector:
            click_info = await self.click(
                target=target,
                selector=selector,
                origin=origin or self.origin,
                timeout=timeout,
            )
            if not click_info.get("ok"):
                return click_info
        if clear_first:
            await manager.send_command(
                session_id,
                "Input.dispatchKeyEvent",
                {
                    "type": "rawKeyDown",
                    "key": "a",
                    "code": "KeyA",
                    "modifiers": 2,
                    "windowsVirtualKeyCode": 65,
                    "nativeVirtualKeyCode": 65,
                },
                timeout=timeout,
            )
            await manager.send_command(
                session_id,
                "Input.dispatchKeyEvent",
                {
                    "type": "keyUp",
                    "key": "a",
                    "code": "KeyA",
                    "modifiers": 2,
                    "windowsVirtualKeyCode": 65,
                    "nativeVirtualKeyCode": 65,
                },
                timeout=timeout,
            )
            await self.press_key(
                "Backspace",
                code="Backspace",
                key_code=8,
                timeout=timeout,
            )
        await manager.send_command(
            session_id,
            "Input.insertText",
            {"text": text},
            timeout=timeout,
        )
        after_hwnd = get_foreground_window()
        payload: dict[str, Any] = {
            "ok": True,
            "typed_length": len(text),
            "clear_first": bool(clear_first),
            **self._focus_fields(before_hwnd, after_hwnd),
        }
        if click_info is not None and "grounded" in click_info:
            payload["grounded"] = click_info["grounded"]
        return payload

    async def press_key(
        self,
        key: str,
        *,
        code: str = "",
        key_code: int = 0,
        modifiers: int = 0,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        """Dispatch ``rawKeyDown``, optional printable ``char``, and ``keyUp`` events."""
        manager, session_id = self._require_ready()
        vk = int(key_code) if key_code else _COMMON_KEY_CODES.get(key, ord(key.upper()) if len(key) == 1 else 0)
        resolved_code = code or (
            key
            if key in _COMMON_KEY_CODES
            else (f"Key{key.upper()}" if len(key) == 1 and key.isalpha() else "")
        )
        base_params: dict[str, Any] = {"key": key, "modifiers": int(modifiers)}
        if resolved_code:
            base_params["code"] = resolved_code
        if vk:
            base_params["windowsVirtualKeyCode"] = vk
            base_params["nativeVirtualKeyCode"] = vk

        before_hwnd = get_foreground_window()
        await manager.send_command(
            session_id,
            "Input.dispatchKeyEvent",
            {"type": "rawKeyDown", **base_params},
            timeout=timeout,
        )
        if len(key) == 1 and (int(modifiers) & 0b0111) == 0:
            await manager.send_command(
                session_id,
                "Input.dispatchKeyEvent",
                {"type": "char", "text": key, **base_params},
                timeout=timeout,
            )
        await manager.send_command(
            session_id,
            "Input.dispatchKeyEvent",
            {"type": "keyUp", **base_params},
            timeout=timeout,
        )
        after_hwnd = get_foreground_window()
        return {
            "ok": True,
            "key": key,
            "code": resolved_code,
            "key_code": vk,
            "modifiers": int(modifiers),
            **self._focus_fields(before_hwnd, after_hwnd),
        }

    async def scroll(
        self,
        x: float = 0.0,
        y: float = 0.0,
        *,
        delta_x: float = 0.0,
        delta_y: float = 300.0,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        """Dispatch a ``mouseWheel`` event at *(x, y)*."""
        manager, session_id = self._require_ready()
        before_hwnd = get_foreground_window()
        await manager.send_command(
            session_id,
            "Input.dispatchMouseEvent",
            {
                "type": "mouseWheel",
                "x": float(x),
                "y": float(y),
                "deltaX": float(delta_x),
                "deltaY": float(delta_y),
            },
            timeout=timeout,
        )
        after_hwnd = get_foreground_window()
        return {
            "ok": True,
            "x": float(x),
            "y": float(y),
            "delta_x": float(delta_x),
            "delta_y": float(delta_y),
            **self._focus_fields(before_hwnd, after_hwnd),
        }

    async def get_full_ax_tree(
        self,
        *,
        depth: int | None = DEFAULT_AX_TREE_DEPTH,
        timeout: float = 10.0,
    ) -> list[dict[str, Any]]:
        """Return the full CDP accessibility node list for the attached page."""
        manager, session_id = self._require_ready()
        try:
            await manager.send_command(session_id, "Accessibility.enable", timeout=timeout)
        except Exception:
            pass
        params: dict[str, Any] = {}
        if depth is not None:
            params["depth"] = int(depth)
        resp = await manager.send_command(
            session_id,
            "Accessibility.getFullAXTree",
            params,
            timeout=timeout,
        )
        nodes = (resp.get("result") or {}).get("nodes")
        return [n for n in nodes if isinstance(n, dict)] if isinstance(nodes, list) else []

    get_ax_tree = get_full_ax_tree

    async def capture_screenshot(
        self,
        *,
        fmt: str = DEFAULT_SCREENSHOT_FORMAT,
        quality: int | None = DEFAULT_SCREENSHOT_QUALITY,
        full_page: bool = False,
        timeout: float = 10.0,
    ) -> bytes:
        """Capture a screenshot via ``Page.captureScreenshot`` and return decoded bytes."""
        manager, session_id = self._require_ready()
        norm_fmt = str(fmt or DEFAULT_SCREENSHOT_FORMAT).strip().lower()
        params: dict[str, Any] = {"format": norm_fmt}
        if quality is not None and norm_fmt != "png":
            params["quality"] = int(quality)
        if full_page:
            params["captureBeyondViewport"] = True
        resp = await manager.send_command(
            session_id,
            "Page.captureScreenshot",
            params,
            timeout=timeout,
        )
        b64_data = str((resp.get("result") or {}).get("data") or "")
        return base64.b64decode(b64_data)

    async def enable_network_console_capture(
        self,
        *,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Enable ``Network``, ``Runtime``, and ``Log`` event capture domains."""
        manager, session_id = self._require_ready()
        enabled: list[str] = []
        errors: dict[str, str] = {}
        for domain in ("Network", "Runtime", "Log"):
            try:
                await manager.send_command(session_id, f"{domain}.enable", timeout=timeout)
                enabled.append(domain)
            except Exception as exc:
                errors[domain] = str(exc)
        return {"ok": len(enabled) > 0, "enabled": enabled, "errors": errors}

    def drain_network_console_events(self, *, clear: bool = True) -> dict[str, Any]:
        """Return buffered network and console events, optionally clearing the ring buffers."""
        network = list(self._network_events)
        console = list(self._console_events)
        if clear:
            self._network_events.clear()
            self._console_events.clear()
        return {"network": network, "console": console}

    collect_network_console = drain_network_console_events


@dataclass(frozen=True)
class DispatchReceipt:
    """Structured receipt emitted by :meth:`HybridDispatcher.dispatch`."""

    tab: str
    target: str
    route_taken: str
    focus_theft_events: int
    latency_ms: float
    vlm_tokens_used: int
    vlm_baseline_tokens: int
    vlm_token_reduction_pct: float
    fallback_used: bool
    ok: bool
    error: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this receipt."""
        return {
            "tab": self.tab,
            "target": self.target,
            "route_taken": self.route_taken,
            "focus_theft_events": int(self.focus_theft_events),
            "latency_ms": self.latency_ms,
            "vlm_tokens_used": self.vlm_tokens_used,
            "vlm_baseline_tokens": self.vlm_baseline_tokens,
            "vlm_token_reduction_pct": self.vlm_token_reduction_pct,
            "fallback_used": self.fallback_used,
            "ok": self.ok,
            "error": self.error,
            "details": dict(self.details),
        }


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


class _LocalTierAffinityCache:
    """Lightweight fallback tier affinity cache when blood_browser_adapter is unavailable."""

    DEFAULT_TIER0_TTL_S: float = 300.0
    DEFAULT_TIER2_TTL_S: float = 600.0

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], dict[str, Any]] = {}

    @staticmethod
    def _key(origin: str, route_pattern: str = "/") -> tuple[str, str]:
        norm = _normalize_origin(origin) if origin else ""
        norm_origin = norm or str(origin or "").strip().lower()
        norm_route = (route_pattern or "/").strip() or "/"
        if not norm_route.startswith("/"):
            norm_route = "/" + norm_route
        return norm_origin, norm_route

    def lookup(
        self,
        origin: str,
        route_pattern: str = "/",
        *,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        key = self._key(origin, route_pattern)
        ts = time.monotonic() if now is None else float(now)
        entry = self._entries.get(key)
        if entry is None:
            return None
        if ts >= float(entry["expires_at"]):
            self._entries.pop(key, None)
            return None
        return dict(entry)

    def record(
        self,
        origin: str,
        route_pattern: str = "/",
        *,
        tier: str,
        reason: Any = "NONE",
        ttl_sec: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        key = self._key(origin, route_pattern)
        ts = time.monotonic() if now is None else float(now)
        norm_reason = _normalize_escalation_reason(reason)
        tier_norm = str(tier).strip().lower()
        default_ttl = (
            self.DEFAULT_TIER2_TTL_S
            if tier_norm in {"tier2", "tier_2", "chromium_tier2", "chrome_tier2"}
            else self.DEFAULT_TIER0_TTL_S
        )
        ttl = default_ttl if ttl_sec is None else max(0.0, float(ttl_sec))
        entry = {
            "origin": key[0],
            "route_pattern": key[1],
            "engine_tier": str(tier),
            "tier": str(tier),
            "reason": norm_reason,
            "expires_at": ts + ttl,
        }
        self._entries[key] = entry
        return dict(entry)

    def should_route_tier2(
        self,
        origin: str,
        route_pattern: str = "/",
        *,
        now: float | None = None,
    ) -> tuple[bool, Any]:
        entry = self.lookup(origin, route_pattern, now=now)
        if entry is not None:
            tier_norm = str(entry.get("tier", entry.get("engine_tier", ""))).strip().lower()
            reason = entry.get("reason", "NONE")
            reason_norm = str(getattr(reason, "value", reason) or "").strip().upper()
            if tier_norm in {"tier2", "tier_2", "chromium_tier2", "chrome_tier2"} or (
                reason_norm not in {"", "NONE"}
            ):
                return True, reason
        return False, "NONE"

    def discard(self, origin: str, route_pattern: str = "/") -> None:
        self._entries.pop(self._key(origin, route_pattern), None)

    def clear(self) -> None:
        self._entries.clear()


def _unpack_should_route_tier2(raw: Any) -> tuple[bool, str]:
    """Normalize TierAffinityCache.should_route_tier2() return values (tuple or bool)."""
    if isinstance(raw, tuple) and len(raw) == 2:
        flag, reason = raw
        reason_str = (
            str(reason.value) if hasattr(reason, "value") else str(reason or "")
        )
        return bool(flag), reason_str
    return bool(raw), ""


def _human_reason(reason: str) -> bool:
    """Accept both native enum values and serialized handoff categories."""
    normalized = _normalize_escalation_reason(reason)
    if EscalationReason is not None and isinstance(normalized, EscalationReason):
        return normalized.requires_human
    return reason.strip().lower() in {
        "captcha_or_antibot_wall", "auth_login_or_mfa_wall", "tier_b_sensitive_action",
        "auth_session_required", "turnstile", "captcha", "anti_bot", "mfa", "login_wall",
        "mfa_wall", "login", "turnstile_wall", "captcha_wall", "antibot_wall",
    }


def _require_capability_escalation(reason: str) -> None:
    if not getattr(_normalize_escalation_reason(reason), "permits_tier2", False):
        raise PermissionDeniedError("Blood escalation lacks a permitted capability reason.")


def _pause_origin(origin: str) -> str:
    """Bind a pause to the site, including across tabs and equivalent URL spellings."""
    parsed = urlparse((origin or "").strip())
    if not parsed.hostname:
        return _normalize_origin(origin)
    host = parsed.hostname.rstrip(".").encode("idna").decode("ascii")
    if ":" in host:
        host = f"[{host}]"
    port = parsed.port
    if port == {"http": 80, "https": 443}.get(parsed.scheme):
        port = None
    return f"{parsed.scheme}://{host}" + (f":{port}" if port is not None else "")


def _read_pause(path: Path) -> tuple[str, str] | None:
    """Only absence permits dispatch. Corrupt or unreadable state fails closed."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    reason, pause_id = record["reason"], record["pause_id"]
    if not _human_reason(reason) or not re.fullmatch(r"[0-9a-f]{32}", pause_id):
        raise TerminalUIError("Invalid Tier-B pause record")
    return reason, pause_id


def _extract_blood_browser_fields(res: Any, default_origin: str) -> dict[str, Any]:
    """Extract normalized fields from a dict or BloodBrowserFetchResult-like object."""
    is_dict = isinstance(res, dict)

    def _get(name: str, default: Any = None) -> Any:
        if is_dict:
            return res.get(name, default)
        return getattr(res, name, default)

    url = str(_get("final_url") or _get("url") or default_origin or "")
    title = str(_get("title") or "")
    html = str(_get("html") or _get("raw_html") or "")

    text_val = _get("text") or _get("markdown")
    if not text_val:
        text_val = _get("body")
    if not text_val:
        text_val = _get("fenced_text")
    if not text_val:
        fenced = _get("fenced_content")
        if isinstance(fenced, dict):
            text_val = fenced.get("fenced_text") or fenced.get("text")
        elif fenced is not None:
            text_val = getattr(fenced, "fenced_text", None) or getattr(fenced, "text", None)
    text = str(text_val or "")

    raw_status = _get("http_status")
    if raw_status is None:
        raw_status = _get("status_code")
    status_code: int | None = None
    if raw_status is not None and not isinstance(raw_status, bool):
        try:
            status_code = int(raw_status)
        except (TypeError, ValueError):
            status_code = None

    ok_val = _get("ok", True)
    raw_reason = _get("escalation_reason")
    if raw_reason is None:
        escalation_reason = "NONE"
    elif hasattr(raw_reason, "value"):
        escalation_reason = str(raw_reason.value or "NONE")
    else:
        escalation_reason = str(raw_reason or "NONE")

    return {
        "url": url,
        "title": title,
        "html": html,
        "text": text,
        "status_code": status_code,
        "ok": bool(ok_val) if ok_val is not None else True,
        "requires_tier_b_pause": bool(_get("requires_tier_b_pause", False)),
        "requires_tier2": bool(_get("requires_tier2", False)),
        "escalation_reason": escalation_reason,
        "error": _get("error"),
    }


def _record_tier_affinity(
    cache: Any,
    origin: str,
    tier: str,
    reason: Any,
    route_pattern: str = "/",
) -> None:
    if cache is None or not hasattr(cache, "record"):
        return
    cache.record(
        origin,
        route_pattern,
        tier=tier,
        reason=_normalize_escalation_reason(reason),
    )


def _emit_hybrid_dispatch_decision_effect(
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
    organ_id = "fractalpus.ghost_hands.hybrid_dispatch"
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
            phase=f"ghost_hands_dispatch:{action}",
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


class HybridDispatcher:
    """Deterministic-first UI action dispatcher fusing A11y, CDP, UIA, and Jev vision."""

    def __init__(
        self,
        *,
        element_store: ElementStore | None = None,
        cdp_manager: CDPChannelManager | None = None,
        native_bridge: NativeBridge | None = None,
        modality_router: GhostHandsModalityRouter | None = None,
        vision_pyramid: JevVisualPyramid | None = None,
        a11y_ref_lookup: Callable[..., Any] | None = None,
        cdp_invoker: Callable[..., Any] | None = None,
        uia_invoker: Callable[..., Any] | None = None,
        vision_fallback: Callable[..., Any] | None = None,
        blood_browser_invoker: Callable[..., Any] | None = None,
        affinity_cache: Any | None = None,
        tier_b_verifier: Callable[[str, str, str, object], bool] | None = None,
        tier_b_state_dir: Path | None = None,
        vision_baseline_tokens: int = DEFAULT_VISION_BASELINE_TOKENS,
    ) -> None:
        self.element_store = element_store
        self.cdp_manager = cdp_manager
        self.native_bridge = native_bridge
        self.modality_router = modality_router
        self.vision_pyramid = vision_pyramid
        self.a11y_ref_lookup = a11y_ref_lookup
        self.cdp_invoker = cdp_invoker
        self.uia_invoker = uia_invoker
        self.vision_fallback = vision_fallback
        self.blood_browser_invoker = blood_browser_invoker
        self._tier_b_verifier = tier_b_verifier
        if tier_b_state_dir is None:
            root = os.getenv("LOCALAPPDATA" if os.name == "nt" else "XDG_STATE_HOME")
            base = Path(root) if root else Path.home() / ".local" / "state"
            tier_b_state_dir = base / "fractalpus" / "tier-b-pauses"
        self._tier_b_state_dir = validate_private_output_dir(tier_b_state_dir)
        if affinity_cache is not None:
            self.affinity_cache = affinity_cache
        else:
            self.affinity_cache = (
                TierAffinityCache() if TierAffinityCache is not None else _LocalTierAffinityCache()
            )
        self.vision_baseline_tokens = max(1, int(vision_baseline_tokens))

    def _pause_path(self, key: str) -> Path:
        self._tier_b_state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        return self._tier_b_state_dir / (hashlib.sha256(key.encode()).hexdigest() + ".json")

    def clear_tier_b_pause(self, origin: str, proof: object) -> bool:
        """Release only the current pause after trusted, challenge-bound verification.

        The host installs its verifier at construction. It must authenticate the
        proof against (canonical origin, pause ID, reason). No verifier, failed
        verification, or a verifier exception leaves the pause in place.
        """
        key = _pause_origin(origin)
        path = self._pause_path(key)
        with file_lock(path.with_suffix(".gate"), stale_s=-1):
            pause = _read_pause(path)
            if pause is None or self._tier_b_verifier is None:
                return False
            reason, pause_id = pause
            if self._tier_b_verifier(key, pause_id, reason, proof) is not True:
                return False
            path.unlink()
            return True

    def _handoff(
        self, tab: str, target: str, origin: str, start_ns: int,
        reason: str, signal: HumanHandoffSignal | None = None,
        *, pause_id: str | None = None,
    ) -> DispatchReceipt:
        key = _pause_origin(origin)
        if pause_id is None:
            # Persist only a recognized category and fresh challenge, never page data.
            reason = reason.strip() if _human_reason(reason) else "TIER_B_SENSITIVE_ACTION"
            pause_id = secrets.token_hex(16)
            atomic_write_json(self._pause_path(key), {"reason": reason, "pause_id": pause_id})
        if signal is None or not signal.required:
            signal = HumanHandoffSignal(
                required=True, status=STATUS_HUMAN_HANDOFF_REQUIRED,
                category=reason, reason="Tier-B human handoff required",
                url=key, title="", markers=(reason,),
                user_hint="Complete the requested action manually before resuming.",
            )
        role, name = parse_target(target)
        return self._make_receipt(
            tab=tab, target=target, route_taken="tier_b_human_handoff",
            start_ns=start_ns, ok=False, error=signal.reason,
            details={
                "role": role, "name": name, "origin": origin,
                "requires_tier_b_pause": True, "pause_id": pause_id,
                "escalated_to": "chrome_tier2", "escalation_reason": reason,
                "handoff_signal": signal.to_dict(),
            },
        )

    def _make_receipt(
        self,
        *,
        tab: str,
        target: str,
        route_taken: str,
        start_ns: int,
        ok: bool,
        fallback_used: bool = False,
        vlm_tokens_used: int = 0,
        focus_theft_events: int = 0,
        error: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> DispatchReceipt:
        latency_ms = round((time.perf_counter_ns() - start_ns) / 1_000_000.0, 3)
        tokens_used = max(0, int(vlm_tokens_used))
        reduction_pct = (
            _compute_token_reduction_pct(tokens_used, self.vision_baseline_tokens)
            if ok
            else 0.0
        )
        return DispatchReceipt(
            tab=tab,
            target=target,
            route_taken=route_taken,
            focus_theft_events=max(0, int(focus_theft_events)),
            latency_ms=latency_ms,
            vlm_tokens_used=tokens_used,
            vlm_baseline_tokens=self.vision_baseline_tokens,
            vlm_token_reduction_pct=reduction_pct,
            fallback_used=fallback_used,
            ok=ok,
            error=error,
            details=dict(details or {}),
        )

    def _try_a11y_ref(
        self,
        tab: str,
        target: str,
        role: str,
        name: str,
        origin: str,
        *,
        route_pattern: str = "/",
        viewport_hash: str | None = None,
        min_tier0_confidence: float = 0.80,
    ) -> Any:
        if self.a11y_ref_lookup is not None:
            return self.a11y_ref_lookup(tab=tab, target=target, role=role, name=name, origin=origin)
        if self.element_store is not None:
            query = name or target
            if hasattr(self.element_store, "lookup_tier0"):
                hit = self.element_store.lookup_tier0(
                    query,
                    app_origin=origin,
                    route_pattern=route_pattern,
                    viewport_hash=viewport_hash or "",
                    min_confidence=min_tier0_confidence,
                )
                if hit is not None:
                    return {
                        "hit": hit.record.element_key,
                        "confidence": hit.confidence,
                        "tier": "tier0_element_store",
                        "bbox": hit.record.bbox,
                        "locator": hit.record.locator,
                    }
                if viewport_hash is not None:
                    return None
            if hasattr(self.element_store, "search"):
                hits = self.element_store.search(
                    query,
                    app_origin=origin,
                    limit=1,
                    include_demoted=False,
                )
                if hits:
                    return {"hit": hits[0].record.element_key, "confidence": hits[0].confidence}
        return None

    def _try_cdp_invoke(
        self,
        tab: str,
        target: str,
        role: str,
        name: str,
        origin: str,
        a11y_hit: Any,
    ) -> Any:
        if self.cdp_invoker is not None:
            return self.cdp_invoker(
                tab=tab,
                target=target,
                role=role,
                name=name,
                origin=origin,
                a11y_hit=a11y_hit,
            )
        if self.cdp_manager is not None and hasattr(self.cdp_manager, "invoke"):
            return self.cdp_manager.invoke(tab, target, origin=origin)
        return None

    def _try_uia_invoke(self, tab: str, target: str, role: str, name: str, origin: str) -> Any:
        if self.uia_invoker is not None:
            return self.uia_invoker(tab=tab, target=target, role=role, name=name, origin=origin)
        if self.native_bridge is not None and hasattr(self.native_bridge, "invoke"):
            return self.native_bridge.invoke(tab=tab, target=target, origin=origin)
        return None

    def _try_vision_fallback(
        self,
        tab: str,
        target: str,
        role: str,
        name: str,
        origin: str,
        reason: str,
        *,
        route_pattern: str = "/",
        viewport_hash: str = "",
        image: bytes | str | Path | None = None,
    ) -> tuple[Any, int]:
        if self.vision_fallback is not None:
            result = self.vision_fallback(
                tab=tab,
                target=target,
                role=role,
                name=name,
                origin=origin,
                reason=reason,
            )
            if isinstance(result, dict):
                tokens = int(result.get("vlm_tokens_used", 0))
                return result, tokens
            return result, 0
        if self.vision_pyramid is not None and hasattr(self.vision_pyramid, "find_target"):
            if image is None:
                return {
                    "ok": False,
                    "error": "vision_pyramid requires image bytes/path for find_target",
                }, 0
            res = self.vision_pyramid.find_target(
                image,
                target,
                element_store=self.element_store,
                app_origin=origin,
            )
            requests_made = int(getattr(res, "requests_made", 0) or 0)
            tokens_used, tokens_estimated = _extract_pyramid_tokens(res)
            abstained = bool(getattr(res, "abstained", False))
            matches = list(getattr(res, "matches", None) or ())
            if abstained or not matches:
                abstain_reason = getattr(res, "abstain_reason", None) or "no_matches"
                return {
                    "ok": False,
                    "error": f"vision_pyramid abstained: {abstain_reason}",
                }, tokens_used
            top = matches[0]
            bbox_px = getattr(top, "bbox_px", None)
            details: dict[str, Any] = {
                "ok": True,
                "source": "vision_pyramid",
                "reason": reason,
                "bbox_px": list(bbox_px) if isinstance(bbox_px, (tuple, list)) else bbox_px,
                "confidence": getattr(top, "confidence", None),
                "requests_made": requests_made,
                "estimated_cost_usd": getattr(res, "estimated_cost_usd", None),
                "answered_model": getattr(res, "answered_model", None),
            }
            if tokens_estimated:
                details["tokens_estimated"] = True
                details["tokens_estimate_note"] = "estimated as max(1, requests_made) * 200"
            return details, tokens_used
        if self.modality_router is not None and (
            isinstance(self.modality_router, GhostHandsModalityRouter)
            or hasattr(self.modality_router, "route")
        ):
            vision_params: dict[str, Any] = {
                "tab": tab,
                "role": role,
                "name": name,
                "reason": reason,
                "image": image,
                "force_vision": True,
            }
            if image is not None:
                vision_params["image_path"] = image
                vision_params["screenshot_path"] = image
            route_res = self.modality_router.route(
                target,
                app_origin=origin,
                route_pattern=route_pattern or "/",
                viewport_hash=viewport_hash or "",
                params=vision_params,
                allow_free_tiers=False,
                allow_vision=True,
                surface="browser",
            )
            stats = getattr(route_res, "stats", None)
            val = getattr(route_res, "value", None)
            err = getattr(route_res, "error", None)
            sel_tier = getattr(route_res, "selected_tier", None)
            val_map = val if isinstance(val, dict) else {}
            tokens = int(
                val_map.get("vlm_tokens_used", 0)
                or getattr(val, "vlm_tokens_used", 0)
                or 0
            )
            abstained = bool(
                val_map.get("abstained", False) or getattr(val, "abstained", False)
            )
            explicit_ok_false = (
                val_map.get("ok") is False or getattr(val, "ok", None) is False
            )
            if not getattr(route_res, "success", False) or abstained or explicit_ok_false:
                err_msg = (
                    str(err)
                    if err is not None
                    else str(
                        val_map.get("error")
                        or val_map.get("abstain_reason")
                        or getattr(val, "error", None)
                        or getattr(val, "abstain_reason", None)
                        or (
                            "modality_router abstained"
                            if abstained
                            else "modality_router vision returned ok=False"
                            if explicit_ok_false
                            else "modality_router produced no executable vision route result"
                        )
                    )
                )
                fail_details: dict[str, Any] = {
                    "ok": False,
                    "source": "modality_router",
                    "error": err_msg,
                }
                _apply_focus_theft_fields(fail_details, val_map, val)
                return fail_details, tokens
            details: dict[str, Any] = {
                "ok": True,
                "source": "modality_router",
                "reason": reason,
                "selected_tier": (
                    sel_tier.name
                    if hasattr(sel_tier, "name")
                    else str(sel_tier)
                    if sel_tier is not None
                    else None
                ),
                "estimated_cost_usd": (
                    val_map.get("estimated_cost_usd")
                    if "estimated_cost_usd" in val_map
                    else getattr(stats, "estimated_cost_usd", None)
                ),
                "answered_model": (
                    val_map.get("answered_model")
                    or getattr(val, "answered_model", None)
                ),
                "confidence": (
                    val_map.get("confidence")
                    if "confidence" in val_map
                    else getattr(val, "confidence", None)
                ),
            }
            bbox_px = val_map.get("bbox_px") if "bbox_px" in val_map else getattr(val, "bbox_px", None)
            if bbox_px is not None:
                details["bbox_px"] = (
                    list(bbox_px) if isinstance(bbox_px, (tuple, list)) else bbox_px
                )
            bbox = val_map.get("bbox") if "bbox" in val_map else getattr(val, "bbox", None)
            if bbox is not None:
                details["bbox"] = list(bbox) if isinstance(bbox, (tuple, list)) else bbox
            _apply_focus_theft_fields(details, val_map, val)
            return details, tokens
        return None, 0

    def dispatch(
        self,
        *,
        tab: str,
        target: str,
        origin: str = "http://127.0.0.1",
        route_pattern: str = "/",
        viewport_hash: str | None = None,
        min_tier0_confidence: float = 0.80,
        image: bytes | str | Path | None = None,
        force_vision: bool = False,
        occluded: bool = False,
        canvas: bool = False,
        unlabelled: bool = False,
    ) -> DispatchReceipt:
        """Dispatch a UI action through A11y -> CDP -> UIA -> Jev dirty-tile fallback."""
        start_ns = time.perf_counter_ns()
        # Never age out the lock on a slow browse. Serialize each origin through
        # the decision and action so an overlapping retry cannot outrun a gate.
        path = self._pause_path(_pause_origin(origin))
        with file_lock(path.with_suffix(".gate"), stale_s=-1):
            pause = _read_pause(path)
            if pause is not None:
                reason, pause_id = pause
                receipt = self._handoff(tab, target, origin, start_ns, reason, pause_id=pause_id)
            else:
                raw_t2 = (
                    self.affinity_cache.should_route_tier2(origin)
                    if hasattr(self.affinity_cache, "should_route_tier2")
                    else (False, "NONE")
                )
                should_t2, cached_t2_reason = _unpack_should_route_tier2(raw_t2)
                if _human_reason(cached_t2_reason):
                    # Migrate legacy/shared human-wall affinity into a mandatory pause.
                    receipt = self._handoff(tab, target, origin, start_ns, cached_t2_reason)
                    if hasattr(self.affinity_cache, "discard"):
                        self.affinity_cache.discard(origin)
                else:
                    if should_t2:
                        _require_capability_escalation(cached_t2_reason)
                    receipt = self._dispatch_unpaused(
                        tab=tab, target=target, origin=origin, route_pattern=route_pattern,
                        viewport_hash=viewport_hash, min_tier0_confidence=min_tier0_confidence,
                        image=image, force_vision=force_vision, occluded=occluded, canvas=canvas,
                        unlabelled=unlabelled, start_ns=start_ns, should_t2=should_t2,
                        cached_t2_reason=cached_t2_reason,
                    )
        raw_target = "" if target is None else str(target)
        target_sha = hashlib.sha256(
            raw_target.encode("utf-8", errors="replace")
        ).hexdigest()[:12]
        _emit_hybrid_dispatch_decision_effect(
            action="dispatch",
            consumer_id="fractalpus.ghost_hands.ghost_hands.dispatch_consumer",
            activation_mechanism="fractalpus/ghost_hands/ghost_hands.py:_run_web_tab",
            before=f"pending:{tab}:len={len(raw_target)}:sha={target_sha}",
            after=f"route:{receipt.route_taken}:ok={bool(receipt.ok)}",
            receipt_id=f"dispatch:{tab}:{receipt.route_taken}:{time.time_ns()}",
            effective=bool(receipt.ok),
            crashed=False,
            detail={
                "route_taken": receipt.route_taken,
                "fallback_used": bool(receipt.fallback_used),
                "vlm_tokens_used": int(receipt.vlm_tokens_used),
                "focus_theft_events": int(receipt.focus_theft_events),
                "target_len": len(raw_target),
                "target_sha256_prefix": target_sha,
            },
        )
        return receipt

    def _dispatch_unpaused(
        self, *, tab: str, target: str, origin: str, route_pattern: str,
        viewport_hash: str | None, min_tier0_confidence: float,
        image: bytes | str | Path | None, force_vision: bool, occluded: bool,
        canvas: bool, unlabelled: bool, start_ns: int, should_t2: bool,
        cached_t2_reason: str,
    ) -> DispatchReceipt:
        role, name = parse_target(target)
        errors: list[str] = []
        focus_theft_events = 0

        bypass_reason: str | None = None
        if force_vision:
            bypass_reason = "force_vision"
        elif occluded:
            bypass_reason = "occluded"
        elif canvas:
            bypass_reason = "canvas"
        elif unlabelled:
            bypass_reason = "unlabelled"

        if bypass_reason is None:
            # 1. a11y_ref lookup
            a11y_hit: Any = None
            try:
                a11y_hit = self._try_a11y_ref(
                    tab,
                    target,
                    role,
                    name,
                    origin,
                    route_pattern=route_pattern,
                    viewport_hash=viewport_hash,
                    min_tier0_confidence=min_tier0_confidence,
                )
            except (TerminalUIError, PermissionError):
                raise
            except Exception as exc:
                errors.append(f"a11y_ref: {exc}")

            # 1b. Tier-0/1 blood_browser_invoker (skipped if origin is cached Tier-2)
            tier_affinity_hit = False
            escalated_from_tier0 = False
            tier0_escalation_reason: str | None = None
            if should_t2:
                tier_affinity_hit = True
            elif self.blood_browser_invoker is not None:
                # Do not translate an exception (including privacy denials) into
                # permission to run a different engine.
                if callable(self.blood_browser_invoker):
                    bb_res = self.blood_browser_invoker(
                        tab=tab, target=target, role=role, name=name,
                        origin=origin, a11y_hit=a11y_hit,
                    )
                else:
                    bb_res = self.blood_browser_invoker.fetch(origin)
                if bb_res is None:
                    raise TerminalUIError("No Blood routing decision")
                bb_fields = _extract_blood_browser_fields(bb_res, origin)
                handoff_signal = detect_human_handoff(
                    url=bb_fields["url"],
                    title=bb_fields["title"],
                    html=bb_fields["html"],
                    text=bb_fields["text"],
                    status_code=bb_fields["status_code"],
                )
                if (
                    handoff_signal.required
                    or handoff_signal.status != "OK"
                    or bb_fields["requires_tier_b_pause"]
                    or _human_reason(bb_fields["escalation_reason"])
                ):
                    if handoff_signal.required or handoff_signal.status != "OK":
                        handoff_reason = (
                            "AUTH_LOGIN_OR_MFA_WALL"
                            if handoff_signal.category in {"mfa", "login_wall"}
                            else "CAPTCHA_OR_ANTIBOT_WALL"
                        )
                    else:
                        handoff_reason = (
                            bb_fields["escalation_reason"]
                            if bb_fields["escalation_reason"].upper() != "NONE"
                            else "TIER_B_SENSITIVE_ACTION"
                        )
                    return self._handoff(
                        tab, target, origin, start_ns, handoff_reason, handoff_signal
                    )

                esc_reason_raw = bb_fields["escalation_reason"]
                has_escalation_reason = bool(
                    esc_reason_raw and esc_reason_raw.upper() != "NONE"
                )
                if (
                    bb_fields["requires_tier2"]
                    or has_escalation_reason
                    or not bb_fields["ok"]
                    or not _is_route_success(bb_res)
                ):
                    _require_capability_escalation(esc_reason_raw)
                    _record_tier_affinity(
                        self.affinity_cache,
                        origin,
                        "chrome_tier2",
                        reason=esc_reason_raw,
                    )
                    escalated_from_tier0 = True
                    tier0_escalation_reason = esc_reason_raw
                    if bb_fields["error"]:
                        errors.append(f"blood_browser_tier0: {bb_fields['error']}")
                else:
                    _record_tier_affinity(
                        self.affinity_cache,
                        origin,
                        "blood_tier0",
                        reason="NONE",
                    )
                    bb_details: dict[str, Any] = {
                        "role": role,
                        "name": name,
                        "origin": origin,
                        "engine_tier": "blood_tier0",
                    }
                    if a11y_hit is not None:
                        bb_details["a11y_ref"] = a11y_hit
                    if isinstance(bb_res, dict):
                        bb_details.update(bb_res)
                        bb_details.setdefault("engine_tier", "blood_tier0")
                    elif hasattr(bb_res, "to_dict"):
                        bb_details["blood_browser_result"] = bb_res.to_dict()
                    return self._make_receipt(
                        tab=tab,
                        target=target,
                        route_taken="blood_browser_tier0",
                        start_ns=start_ns,
                        ok=True,
                        fallback_used=False,
                        vlm_tokens_used=0,
                        focus_theft_events=focus_theft_events,
                        details=bb_details,
                    )

            # 2. cdp_invoke
            try:
                cdp_res = self._try_cdp_invoke(tab, target, role, name, origin, a11y_hit)
                focus_theft_events += _extract_focus_theft_events(cdp_res)
                if _is_route_success(cdp_res):
                    details: dict[str, Any] = {"role": role, "name": name, "origin": origin}
                    if a11y_hit is not None:
                        details["a11y_ref"] = a11y_hit
                    if isinstance(cdp_res, dict):
                        details.update(cdp_res)
                    if tier_affinity_hit:
                        details["tier_affinity_hit"] = True
                        details["engine_tier"] = "chrome_tier2"
                        if cached_t2_reason and cached_t2_reason.upper() != "NONE":
                            details["escalation_reason"] = cached_t2_reason
                    if escalated_from_tier0:
                        details["escalated_from"] = "blood_tier0"
                        details["engine_tier"] = "chrome_tier2"
                        if tier0_escalation_reason:
                            details["escalation_reason"] = tier0_escalation_reason
                    return self._make_receipt(
                        tab=tab,
                        target=target,
                        route_taken="cdp_invoke",
                        start_ns=start_ns,
                        ok=True,
                        fallback_used=escalated_from_tier0,
                        vlm_tokens_used=0,
                        focus_theft_events=focus_theft_events,
                        details=details,
                    )
                if isinstance(cdp_res, dict) and cdp_res.get("ok") is False:
                    errors.append(f"cdp_invoke: {cdp_res.get('error') or 'returned ok=false'}")
            except (TerminalUIError, PermissionError):
                raise
            except Exception as exc:
                errors.append(f"cdp_invoke: {exc}")

            # 3. uia_invoke
            try:
                uia_res = self._try_uia_invoke(tab, target, role, name, origin)
                focus_theft_events += _extract_focus_theft_events(uia_res)
                if _is_route_success(uia_res):
                    details = {"role": role, "name": name, "origin": origin}
                    if isinstance(uia_res, dict):
                        details.update(uia_res)
                    return self._make_receipt(
                        tab=tab,
                        target=target,
                        route_taken="uia_invoke",
                        start_ns=start_ns,
                        ok=True,
                        fallback_used=False,
                        vlm_tokens_used=0,
                        focus_theft_events=focus_theft_events,
                        details=details,
                    )
                if isinstance(uia_res, dict) and uia_res.get("ok") is False:
                    errors.append(f"uia_invoke: {uia_res.get('error') or 'returned ok=false'}")
            except (TerminalUIError, PermissionError):
                raise
            except Exception as exc:
                errors.append(f"uia_invoke: {exc}")

            fallback_reason = "semantic_miss"
        else:
            fallback_reason = bypass_reason

        # 4. jev_dirty_tile_fallback
        vision_tokens_used = 0
        vis_res: Any = None
        try:
            vis_res, tokens_used = self._try_vision_fallback(
                tab,
                target,
                role,
                name,
                origin,
                fallback_reason,
                route_pattern=route_pattern,
                viewport_hash=viewport_hash or "",
                image=image,
            )
            vision_tokens_used = max(0, int(tokens_used))
            focus_theft_events += _extract_focus_theft_events(vis_res)
            if _is_route_success(vis_res):
                details = {
                    "role": role,
                    "name": name,
                    "origin": origin,
                    "reason": fallback_reason,
                }
                if isinstance(vis_res, dict):
                    details.update(vis_res)
                return self._make_receipt(
                    tab=tab,
                    target=target,
                    route_taken="jev_dirty_tile_fallback",
                    start_ns=start_ns,
                    ok=True,
                    fallback_used=True,
                    vlm_tokens_used=vision_tokens_used,
                    focus_theft_events=focus_theft_events,
                    details=details,
                )
            if isinstance(vis_res, dict) and vis_res.get("ok") is False:
                errors.append(
                    f"jev_dirty_tile_fallback: {vis_res.get('error') or 'returned ok=false'}"
                )
        except Exception as exc:
            errors.append(f"jev_dirty_tile_fallback: {exc}")

        fallback_configured = (
            self.vision_fallback is not None
            or (self.vision_pyramid is not None and hasattr(self.vision_pyramid, "find_target"))
            or (self.modality_router is not None and hasattr(self.modality_router, "route"))
        )
        miss_details: dict[str, Any] = {
            "role": role,
            "name": name,
            "origin": origin,
            "reason": fallback_reason,
        }
        if isinstance(vis_res, dict):
            _apply_focus_theft_fields(miss_details, vis_res, vis_res)
        return self._make_receipt(
            tab=tab,
            target=target,
            route_taken="jev_dirty_tile_fallback" if fallback_configured else "unavailable",
            start_ns=start_ns,
            ok=False,
            fallback_used=fallback_configured,
            vlm_tokens_used=vision_tokens_used,
            focus_theft_events=focus_theft_events,
            error="; ".join(errors) if errors else f"no route matched target {target!r} ({fallback_reason})",
            details=miss_details,
        )


def discover_cdp_targets(
    cdp_url: str = DEFAULT_CDP_URL,
    *,
    timeout: float = 0.5,
) -> list[dict[str, Any]]:
    """Fetch the live Chrome/CDP debugging target list from ``/json/list``."""
    endpoint = f"{cdp_url.rstrip('/')}/json/list"
    try:
        with urllib.request.urlopen(endpoint, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except Exception as exc:
        raise RuntimeError(f"CDP endpoint unreachable at {cdp_url}: {exc}") from exc
    try:
        data = json.loads(raw)
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise ValueError("expected a JSON list of target objects")
    except (json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError(f"CDP discovery returned invalid response from {cdp_url}: {exc}") from exc
    return data


def _discover_browser_ws_url(cdp_url: str, *, timeout: float) -> str:
    endpoint = f"{cdp_url.rstrip('/')}/json/version"
    try:
        with urllib.request.urlopen(endpoint, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if isinstance(data, dict):
            return str(data.get("webSocketDebuggerUrl") or "").strip()
    except Exception:
        return ""
    return ""


def build_live_cdp_backend(
    cdp_url: str = DEFAULT_CDP_URL,
    *,
    origin: str = "http://127.0.0.1",
    timeout: float = 1.0,
    allowlist: TargetAllowlist | None = None,
    owned_pids: set[int] | list[int] | tuple[int, ...] | None = None,
    vision_pyramid: JevVisualPyramid | None = None,
    transport_factory: Callable[..., Any] | None = None,
) -> tuple[CDPChannelManager, Callable[..., Any]]:
    """Discover live CDP targets and return ``(cdp_manager, cdp_invoker)``."""
    targets = discover_cdp_targets(cdp_url, timeout=timeout)
    effective_allowlist = allowlist if allowlist is not None else TargetAllowlist(allowed_origins=[origin])
    ws_url = ""
    for entry in targets:
        candidate_ws = str(entry.get("webSocketDebuggerUrl") or "").strip()
        if candidate_ws:
            ws_url = candidate_ws
            break
    if not ws_url:
        ws_url = _derive_ws_url_from_http(cdp_url)
    cdp_manager = CDPChannelManager(
        transport=WebSocketCDPTransport(ws_url, connect_timeout=timeout),
        allowlist=effective_allowlist,
    )
    norm_origin = _normalize_origin(origin)
    registered_pages: list[dict[str, Any]] = []

    for entry in targets:
        target_type = str(entry.get("type") or "").strip().lower()
        target_id = str(entry.get("id") or "").strip()
        target_url = str(entry.get("url") or "").strip()
        target_title = str(entry.get("title") or "")
        target_origin = _normalize_origin(target_url)
        if target_type != "page" or not target_id or not target_origin or target_origin != norm_origin:
            continue
        cdp_manager.register_tab(
            target_id=target_id,
            session_id=f"http:{target_id}",
            origin=target_origin,
            title=target_title,
            url=target_url,
        )
        registered_pages.append(entry)

    browser_ws_url = _discover_browser_ws_url(cdp_url, timeout=timeout)

    def cdp_invoker(
        *,
        tab: str,
        target: str,
        role: str,
        name: str,
        origin: str,
        a11y_hit: Any,
    ) -> dict[str, Any]:
        del role, name, origin, a11y_hit
        tab_key = str(tab or "")
        matched: dict[str, Any] | None = None
        for entry in registered_pages:
            if str(entry.get("id") or "") == tab_key:
                matched = entry
                break
        if matched is None and tab_key:
            for entry in registered_pages:
                eurl = str(entry.get("url") or "")
                etitle = str(entry.get("title") or "")
                if tab_key in eurl or tab_key in etitle:
                    matched = entry
                    break
        if matched is None:
            return {
                "ok": False,
                "error": f"no live CDP target matched tab={tab!r} at {cdp_url}",
                "focus_theft_verified": False,
            }
        target_id = str(matched.get("id") or "").strip()
        target_url = str(matched.get("url") or "").strip()
        target_title = str(matched.get("title") or "")
        target_ws_url = str(matched.get("webSocketDebuggerUrl") or "")
        target_origin = _normalize_origin(target_url)
        effective_allowlist.check_target(target_id, target_origin)

        base_meta: dict[str, Any] = {
            "backend": "cdp_websocket",
            "cdp_url": cdp_url,
            "target_id": target_id,
            "url": target_url,
            "title": target_title,
            "webSocketDebuggerUrl": target_ws_url,
            "requested_target": target,
        }

        async def _execute_live_action() -> dict[str, Any]:
            if browser_ws_url:
                actuator = LiveCDPActuator(
                    ws_url=browser_ws_url,
                    target_id=target_id,
                    origin=target_origin,
                    allowlist=effective_allowlist,
                    transport_factory=transport_factory,
                    vision_pyramid=vision_pyramid,
                    owned_pids=owned_pids,
                    connect_timeout=timeout,
                )
            else:
                actuator = LiveCDPActuator(
                    ws_url=target_ws_url or ws_url,
                    target_id=None,
                    origin=target_origin,
                    allowlist=effective_allowlist,
                    transport_factory=transport_factory,
                    vision_pyramid=vision_pyramid,
                    owned_pids=owned_pids,
                    connect_timeout=timeout,
                )
            try:
                await actuator.connect()
            except Exception as exc:
                return {
                    "ok": False,
                    "error": f"CDP WebSocket action transport unavailable: {exc}",
                    **base_meta,
                    "background": None,
                    "focus_theft_events": 0,
                    "focus_theft_verified": False,
                }
            try:
                signal = await actuator.inspect_human_handoff(timeout=timeout)
                if signal.required:
                    return {
                        "ok": False,
                        "status": STATUS_HUMAN_HANDOFF_REQUIRED,
                        "handoff": signal.to_dict(),
                        "error": f"{STATUS_HUMAN_HANDOFF_REQUIRED}: {signal.reason}",
                        **base_meta,
                        "background": True,
                        "focus_theft_events": 0,
                        "external_focus_change_events": 0,
                        "focus_theft_verified": True,
                    }
                manager, session_id = actuator._require_ready()
                grounded = await actuator.grounder.ground(
                    manager=manager,
                    session_id=session_id,
                    target=target,
                    origin=target_origin,
                    timeout=timeout,
                )
                if grounded is None:
                    return {
                        "ok": False,
                        "error": f"universal grounder could not locate target {target!r}",
                        **base_meta,
                        "background": True,
                        "focus_theft_events": 0,
                        "external_focus_change_events": 0,
                        "focus_theft_verified": True,
                    }
                click_res = await actuator.click(
                    x=grounded.x,
                    y=grounded.y,
                    origin=target_origin,
                    timeout=timeout,
                )
                return {
                    **base_meta,
                    "background": True,
                    "grounded": grounded.to_dict(),
                    "vlm_tokens_used": grounded.vlm_tokens_used,
                    **click_res,
                }
            except Exception as exc:
                return {
                    "ok": False,
                    "error": f"CDP WebSocket action failed: {exc}",
                    **base_meta,
                    "background": True,
                    "focus_theft_events": 0,
                    "focus_theft_verified": False,
                }
            finally:
                await actuator.close()

        return _run_coro_sync(_execute_live_action())

    return cdp_manager, cdp_invoker


def load_fixture_dispatcher(fixture_path: Path) -> tuple[HybridDispatcher, dict[str, Any]]:
    """Build a :class:`HybridDispatcher` backed by an offline JSON fixture."""
    data = json.loads(Path(fixture_path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Fixture JSON must be an object.")

    a11y_map = data.get("a11y_refs") if isinstance(data.get("a11y_refs"), dict) else {}
    cdp_map = data.get("cdp_targets") if isinstance(data.get("cdp_targets"), dict) else {}
    uia_map = data.get("uia_targets") if isinstance(data.get("uia_targets"), dict) else {}
    vision_map = data.get("vision_targets") if isinstance(data.get("vision_targets"), dict) else {}
    baseline = int(data.get("vlm_baseline_tokens", DEFAULT_VISION_BASELINE_TOKENS))

    def _lookup_a11y(*, tab: str, target: str, **_: Any) -> Any:
        return a11y_map.get(f"{tab}:{target}") or a11y_map.get(target)

    def _invoke_cdp(*, tab: str, target: str, **_: Any) -> Any:
        return cdp_map.get(f"{tab}:{target}") or cdp_map.get(target)

    def _invoke_uia(*, tab: str, target: str, **_: Any) -> Any:
        return uia_map.get(f"{tab}:{target}") or uia_map.get(target)

    def _fallback_vision(*, tab: str, target: str, reason: str, **_: Any) -> Any:
        entry = vision_map.get(f"{tab}:{target}") or vision_map.get(target) or vision_map.get("*")
        if isinstance(entry, dict):
            return {"reason": reason, **entry}
        return entry

    dispatcher = HybridDispatcher(
        a11y_ref_lookup=_lookup_a11y,
        cdp_invoker=_invoke_cdp,
        uia_invoker=_invoke_uia,
        vision_fallback=_fallback_vision,
        vision_baseline_tokens=baseline,
    )
    return dispatcher, data


async def _cdp_semantic_click_and_verify_async(
    *,
    browser_ws_url: str,
    target_id: str,
    origin: str,
    target: str = "",
    selector: str | None = None,
    verify_selector: str | None = None,
    expect_active_class: str | None = None,
    settle_timeout: float = 3.0,
    kill_switch: Callable[[], bool] | None = None,
    allowlist: TargetAllowlist | None = None,
    connect_timeout: float = 10.0,
    owned_pids: set[int] | list[int] | tuple[int, ...] | None = None,
) -> dict[str, Any]:
    """Attach to *target_id* over flattened CDP, click a semantic control, and verify state change."""
    role, name = parse_target(target)
    effective_allowlist = allowlist if allowlist is not None else TargetAllowlist(allowed_origins=[origin])
    transport = WebSocketCDPTransport(browser_ws_url, connect_timeout=connect_timeout)
    manager = CDPChannelManager(transport, allowlist=effective_allowlist, kill_switch=kill_switch)

    before_hwnd: int | None = None
    after_hwnd: int | None = None
    result: dict[str, Any] = {
        "ok": False,
        "focus_theft_events": 0,
        "external_focus_change_events": 0,
        "focus_theft_verified": False,
        "state_changed": False,
        "before_hwnd": None,
        "after_hwnd": None,
        "after_hwnd_pid": None,
        "matched_count": 0,
        "target": target or (selector or ""),
        "details": {},
        "error": None,
    }

    try:
        # Enforce allowlist + kill switch before connecting/attaching.
        manager._assert_not_killed()
        effective_allowlist.check_target(target_id, origin)

        await transport.connect()
        attach_resp = await transport.send(
            {
                "id": 900001,
                "method": "Target.attachToTarget",
                "params": {"targetId": target_id, "flatten": True},
            }
        )
        if "error" in attach_resp:
            result["error"] = f"Target.attachToTarget failed: {attach_resp['error']}"
            return result
        session_id = str((attach_resp.get("result") or {}).get("sessionId") or "").strip()
        if not session_id:
            result["error"] = "Target.attachToTarget returned empty sessionId"
            return result

        manager.register_tab(target_id=target_id, session_id=session_id, origin=origin)

        # Resolve semantic target in DOM and fail closed on any ambiguity/hidden/disabled/zero-rect.
        resolve_js = f"""
(() => {{
  const sel = {json.dumps(selector)};
  const role = {json.dumps(role.lower())};
  const name = {json.dumps(name)};

  let matches = [];
  if (sel) {{
    matches = Array.from(document.querySelectorAll(sel));
  }} else {{
    const candidates = role === "button"
      ? Array.from(document.querySelectorAll('button, [role="button"], input[type="button"], input[type="submit"]'))
      : role
        ? Array.from(document.querySelectorAll(`[role="${{role}}"], ${{role}}`))
        : Array.from(document.querySelectorAll('button, a, [role="button"], [role="tab"], input, select'));
    const normName = (name || "").trim().toLowerCase();
    matches = candidates.filter((el) => {{
      const aria = (el.getAttribute("aria-label") || "").trim().toLowerCase();
      const txt = (el.textContent || el.innerText || el.value || "").replace(/\\s+/g, " ").trim().toLowerCase();
      return !normName || aria === normName || txt === normName;
    }});
  }}

  if (matches.length === 0) {{
    return {{ ok: false, matched_count: 0, error: "control not found" }};
  }}
  if (matches.length > 1) {{
    return {{ ok: false, matched_count: matches.length, error: "ambiguous duplicate controls" }};
  }}

  const el = matches[0];
  if (el.disabled || el.getAttribute("aria-disabled") === "true") {{
    return {{ ok: false, matched_count: 1, error: "control is disabled" }};
  }}

  let node = el;
  while (node && node.nodeType === 1) {{
    const st = window.getComputedStyle(node);
    if (st.display === "none" || st.visibility === "hidden" || st.visibility === "collapse" || parseFloat(st.opacity) === 0) {{
      return {{ ok: false, matched_count: 1, error: "control or ancestor is hidden" }};
    }}
    node = node.parentElement;
  }}

  if (typeof el.scrollIntoView === "function") {{
    el.scrollIntoView({{ block: "center", inline: "center" }});
  }}
  const rect = el.getBoundingClientRect();
  if (!rect || rect.width <= 0 || rect.height <= 0) {{
    return {{ ok: false, matched_count: 1, error: "control has zero rect" }};
  }}

  return {{
    ok: true,
    matched_count: 1,
    x: rect.left + rect.width / 2,
    y: rect.top + rect.height / 2,
    tag: el.tagName,
    text: (el.innerText || el.textContent || "").trim().slice(0, 120),
    class_name: String(el.className || ""),
  }};
}})()
"""
        eval_resp = await manager.send_command(
            session_id,
            "Runtime.evaluate",
            {"expression": resolve_js, "returnByValue": True},
        )
        resolve_val = ((eval_resp.get("result") or {}).get("result") or {}).get("value")
        if not isinstance(resolve_val, dict):
            result["error"] = f"unexpected resolve result: {resolve_val!r}"
            return result
        result["matched_count"] = int(resolve_val.get("matched_count", 0))
        if not resolve_val.get("ok"):
            result["error"] = str(resolve_val.get("error") or "control resolution failed")
            return result

        snap_js = f"""
(() => {{
  const vsel = {json.dumps(verify_selector)};
  const expectClass = {json.dumps(expect_active_class)};
  const activePanes = Array.from(document.querySelectorAll('.tab-pane.active')).map((n) => n.id || n.className);
  const bodyText = (document.body ? (document.body.innerText || document.body.textContent || "") : "");
  let verifyEl = null;
  let verifyClass = "";
  let verifyText = "";
  let verifyRowCount = 0;
  let hasExpectClass = false;
  if (vsel) {{
    verifyEl = document.querySelector(vsel);
    if (verifyEl) {{
      verifyClass = String(verifyEl.className || "");
      verifyText = (verifyEl.innerText || verifyEl.textContent || "").trim().slice(0, 400);
      verifyRowCount = verifyEl.querySelectorAll("tr").length;
      if (expectClass) {{
        hasExpectClass = verifyEl.classList ? verifyEl.classList.contains(expectClass) : verifyClass.split(/\\s+/).includes(expectClass);
      }}
    }}
  }}
  return {{
    active_panes: activePanes,
    body_len: bodyText.length,
    body_sig: bodyText.slice(0, 200) + ":" + bodyText.slice(-200),
    verify_exists: Boolean(verifyEl),
    verify_class: verifyClass,
    verify_text: verifyText,
    verify_row_count: verifyRowCount,
    has_expect_class: hasExpectClass,
  }};
}})()
"""

        async def _take_snapshot() -> dict[str, Any]:
            r = await manager.send_command(
                session_id,
                "Runtime.evaluate",
                {"expression": snap_js, "returnByValue": True},
            )
            val = ((r.get("result") or {}).get("result") or {}).get("value")
            return dict(val) if isinstance(val, dict) else {}

        before_hwnd = get_foreground_window()
        result["before_hwnd"] = before_hwnd
        before_snapshot = await _take_snapshot()

        x = float(resolve_val["x"])
        y = float(resolve_val["y"])
        await manager.send_command(
            session_id,
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1},
        )
        await manager.send_command(
            session_id,
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
        )

        deadline = time.monotonic() + max(0.1, float(settle_timeout))
        after_snapshot = before_snapshot
        state_changed = False
        while True:
            await asyncio.sleep(0.1)
            after_snapshot = await _take_snapshot()
            state_changed = after_snapshot != before_snapshot
            expect_ok = (not expect_active_class) or bool(after_snapshot.get("has_expect_class"))
            if state_changed and expect_ok:
                break
            if time.monotonic() >= deadline:
                break

        after_hwnd = get_foreground_window()
        focus_metrics = _measure_focus_theft(before_hwnd, after_hwnd, owned_pids=owned_pids)
        result.update(focus_metrics)
        result["state_changed"] = state_changed
        result["details"] = {
            "resolve": resolve_val,
            "before_snapshot": before_snapshot,
            "after_snapshot": after_snapshot,
            "target_id": target_id,
            "session_id": session_id,
        }

        if not state_changed:
            result["ok"] = False
            result["error"] = "no state change detected after CDP click"
            return result
        if expect_active_class and not after_snapshot.get("has_expect_class"):
            result["ok"] = False
            result["error"] = f"expected class {expect_active_class!r} not active on {verify_selector!r}"
            return result

        result["ok"] = True
        return result
    except Exception as exc:
        result["ok"] = False
        result["error"] = str(exc)
        return result
    finally:
        await transport.close()


def cdp_semantic_click_and_verify(
    *,
    browser_ws_url: str,
    target_id: str,
    origin: str,
    target: str = "",
    selector: str | None = None,
    verify_selector: str | None = None,
    expect_active_class: str | None = None,
    settle_timeout: float = 3.0,
    kill_switch: Callable[[], bool] | None = None,
    allowlist: TargetAllowlist | None = None,
    connect_timeout: float = 10.0,
    owned_pids: set[int] | list[int] | tuple[int, ...] | None = None,
) -> dict[str, Any]:
    """Synchronous wrapper for :func:`_cdp_semantic_click_and_verify_async`."""
    return asyncio.run(
        _cdp_semantic_click_and_verify_async(
            browser_ws_url=browser_ws_url,
            target_id=target_id,
            origin=origin,
            target=target,
            selector=selector,
            verify_selector=verify_selector,
            expect_active_class=expect_active_class,
            settle_timeout=settle_timeout,
            kill_switch=kill_switch,
            allowlist=allowlist,
            connect_timeout=connect_timeout,
            owned_pids=owned_pids,
        )
    )
