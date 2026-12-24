"""Strict fail-closed URL validation, robots.txt checking, and access-block detection.

Pure Python 3.10+ stdlib only. Zero external dependencies.
Never bypasses access controls, robots.txt, or CAPTCHA/anti-bot challenges.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Union
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen
from urllib.robotparser import RobotFileParser

BLOCKED_SSRF = "BLOCKED_SSRF"
BLOCKED_ROBOTS = "BLOCKED_ROBOTS"
BLOCKED_BY_CAPTCHA = "BLOCKED_BY_CAPTCHA"
AUTH_REQUIRED = "AUTH_REQUIRED"

_ALLOWED_SCHEMES = frozenset({"http", "https"})
_DEFAULT_USER_AGENT = "FractalpusScout/3.0"
_ROBOTS_TIMEOUT_S = 10.0

_IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]

_BLOCKED_V4_NETWORKS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.IPv4Network((0x0A000000, 8)),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.IPv4Network((0xAC100000, 12)),
    ipaddress.IPv4Network((0xC0A80000, 16)),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
)

_BLOCKED_V6_NETWORKS = (
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
)

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_PASSWORD_INPUT_RE = re.compile(
    r"<input\b[^>]*\btype\s*=\s*[\"']?password[\"']?", re.IGNORECASE
)
_LOGIN_PATH_RE = re.compile(r"/(login|signin|sign-in|log-in|auth)\b", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")

_CAPTCHA_STRONG_MARKERS = (
    "cf-turnstile",
    "challenges.cloudflare.com",
    "g-recaptcha",
    "recaptcha/api.js",
    "h-captcha",
    "hcaptcha.com",
)

_CAPTCHA_PHRASE_MARKERS = (
    "verify you are human",
    "checking your browser",
    "just a moment...",
    "ddos protection by",
    "attention required! | cloudflare",
    "enable javascript and cookies to continue",
)

_AUTH_PHRASE_MARKERS = (
    "sign in to continue",
    "please log in",
    "please sign in",
    "log in to continue",
    "authentication required",
    "login required",
)

# origin -> (fetched_at_ts, mode["allow_all" | "rules"], RobotFileParser | None)
_ROBOTS_CACHE: dict[str, tuple[float, str, RobotFileParser | None]] = {}
_ROBOTS_CACHE_LOCK = threading.Lock()


@dataclass(frozen=True)
class UrlCheckResult:
    """Result of SSRF or robots.txt validation for a URL."""

    allowed: bool
    url: str
    normalized_url: str
    reason: str | None = None
    detail: str = ""
    resolved_ips: tuple[str, ...] = ()


@dataclass(frozen=True)
class AccessBlockResult:
    """Result of detecting an authentication wall or CAPTCHA/anti-bot block."""

    blocked: bool
    reason: str | None = None
    detail: str = ""


def clear_robots_cache() -> None:
    """Clear the in-memory robots.txt cache."""
    with _ROBOTS_CACHE_LOCK:
        _ROBOTS_CACHE.clear()


def _parse_ip(raw: str) -> _IPAddress | None:
    """Parse an IPv4/IPv6 literal, rejecting zone IDs."""
    text = raw.strip()
    if not text or "%" in text:
        return None
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def _is_blocked_ip(ip: _IPAddress) -> str | None:
    """Return a short reason string if an IP is non-public/blocked, else None."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        mapped_reason = _is_blocked_ip(ip.ipv4_mapped)
        if mapped_reason is not None:
            return f"ipv4_mapped_{mapped_reason}"
        return None

    if ip.is_loopback:
        return "loopback"
    if ip.is_link_local:
        return "link_local"
    if ip.is_multicast:
        return "multicast"
    if ip.is_unspecified:
        return "unspecified"
    if ip.is_private:
        return "private"
    if ip.is_reserved:
        return "reserved"

    networks = _BLOCKED_V4_NETWORKS if ip.version == 4 else _BLOCKED_V6_NETWORKS
    for net in networks:
        if ip in net:
            return f"blocked_range_{net}"
    return None


def _is_blocked_hostname(hostname: str) -> bool:
    host = hostname.rstrip(".").lower()
    return (
        host == "localhost"
        or host.endswith(".localhost")
        or host.endswith(".local")
    )


def _format_netloc(hostname: str, port: int | None) -> str:
    host = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None:
        return f"{host}:{port}"
    return host


def _default_resolver(hostname: str) -> list[str]:
    infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    seen: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr:
            ip_str = str(sockaddr[0])
            if ip_str not in seen:
                seen.append(ip_str)
    return seen


def _default_robots_fetcher(robots_url: str, *, user_agent: str) -> tuple[int, str]:
    req = Request(robots_url, headers={"User-Agent": user_agent})
    try:
        with urlopen(req, timeout=_ROBOTS_TIMEOUT_S) as resp:
            status = getattr(resp, "status", resp.getcode())
            body = resp.read().decode("utf-8", errors="replace")
            return int(status), body
    except HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        return int(exc.code), body
    except (URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"robots fetch failed: {exc}") from exc


def validate_url(
    url: str,
    *,
    allow_private: bool = False,
    resolver: Callable[[str], Sequence[str]] | None = None,
) -> UrlCheckResult:
    """Strictly validate and normalize an HTTP/HTTPS URL against SSRF rules."""
    if not isinstance(url, str):
        return UrlCheckResult(
            allowed=False,
            url="",
            normalized_url="",
            reason=BLOCKED_SSRF,
            detail="empty_url",
        )

    stripped = url.strip()
    if not stripped:
        return UrlCheckResult(
            allowed=False,
            url=url,
            normalized_url="",
            reason=BLOCKED_SSRF,
            detail="empty_url",
        )

    if _CONTROL_CHAR_RE.search(stripped):
        return UrlCheckResult(
            allowed=False,
            url=url,
            normalized_url="",
            reason=BLOCKED_SSRF,
            detail="malformed_url",
        )

    try:
        parsed = urlsplit(stripped)
        port = parsed.port
    except ValueError:
        return UrlCheckResult(
            allowed=False,
            url=url,
            normalized_url="",
            reason=BLOCKED_SSRF,
            detail="malformed_url",
        )

    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        return UrlCheckResult(
            allowed=False,
            url=url,
            normalized_url="",
            reason=BLOCKED_SSRF,
            detail="disallowed_scheme",
        )

    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
    ):
        return UrlCheckResult(
            allowed=False,
            url=url,
            normalized_url="",
            reason=BLOCKED_SSRF,
            detail="embedded_userinfo",
        )

    hostname = parsed.hostname
    if not hostname:
        return UrlCheckResult(
            allowed=False,
            url=url,
            normalized_url="",
            reason=BLOCKED_SSRF,
            detail="missing_hostname",
        )

    norm_host = hostname.lower()
    norm_netloc = _format_netloc(norm_host, port)
    normalized = urlunsplit((scheme, norm_netloc, parsed.path, parsed.query, ""))

    if allow_private:
        return UrlCheckResult(
            allowed=True,
            url=url,
            normalized_url=normalized,
        )

    if _is_blocked_hostname(norm_host):
        return UrlCheckResult(
            allowed=False,
            url=url,
            normalized_url=normalized,
            reason=BLOCKED_SSRF,
            detail="blocked_hostname",
        )

    literal_ip = _parse_ip(norm_host)
    if literal_ip is not None:
        ip_reason = _is_blocked_ip(literal_ip)
        ip_tuple = (str(literal_ip),)
        if ip_reason is not None:
            return UrlCheckResult(
                allowed=False,
                url=url,
                normalized_url=normalized,
                reason=BLOCKED_SSRF,
                detail=f"blocked_ip:{ip_reason}",
                resolved_ips=ip_tuple,
            )
        return UrlCheckResult(
            allowed=True,
            url=url,
            normalized_url=normalized,
            resolved_ips=ip_tuple,
        )

    # Reject raw IPv6 literals with zone IDs (e.g. fe80::1%eth0)
    if "%" in norm_host:
        return UrlCheckResult(
            allowed=False,
            url=url,
            normalized_url=normalized,
            reason=BLOCKED_SSRF,
            detail="blocked_ip:zone_id",
        )

    resolve_fn = resolver if resolver is not None else _default_resolver
    try:
        raw_ips = list(resolve_fn(norm_host))
    except Exception:
        return UrlCheckResult(
            allowed=False,
            url=url,
            normalized_url=normalized,
            reason=BLOCKED_SSRF,
            detail="dns_resolution_failed",
        )

    cleaned_ips: list[str] = []
    for item in raw_ips:
        if isinstance(item, str):
            val = item.strip()
            if val and val not in cleaned_ips:
                cleaned_ips.append(val)

    if not cleaned_ips:
        return UrlCheckResult(
            allowed=False,
            url=url,
            normalized_url=normalized,
            reason=BLOCKED_SSRF,
            detail="dns_resolution_failed",
        )

    resolved_tuple = tuple(cleaned_ips)
    for ip_str in cleaned_ips:
        parsed_ip = _parse_ip(ip_str)
        if parsed_ip is None:
            return UrlCheckResult(
                allowed=False,
                url=url,
                normalized_url=normalized,
                reason=BLOCKED_SSRF,
                detail="invalid_resolved_ip",
                resolved_ips=resolved_tuple,
            )
        ip_reason = _is_blocked_ip(parsed_ip)
        if ip_reason is not None:
            return UrlCheckResult(
                allowed=False,
                url=url,
                normalized_url=normalized,
                reason=BLOCKED_SSRF,
                detail=f"blocked_ip:{ip_reason}",
                resolved_ips=resolved_tuple,
            )

    return UrlCheckResult(
        allowed=True,
        url=url,
        normalized_url=normalized,
        resolved_ips=resolved_tuple,
    )


def check_robots(
    url: str,
    *,
    user_agent: str = _DEFAULT_USER_AGENT,
    strict_robots: bool = True,
    fetcher: Callable[[str], tuple[int, str]] | None = None,
    cache_ttl_s: float = 3600.0,
    now: float | None = None,
) -> UrlCheckResult:
    """Check robots.txt for a URL's origin with TTL caching and fail-closed defaults."""
    if not isinstance(url, str) or not url.strip():
        return UrlCheckResult(
            allowed=False,
            url=url if isinstance(url, str) else "",
            normalized_url="",
            reason=BLOCKED_SSRF,
            detail="empty_url",
        )

    stripped = url.strip()
    try:
        parsed = urlsplit(stripped)
        port = parsed.port
    except ValueError:
        return UrlCheckResult(
            allowed=False,
            url=url,
            normalized_url="",
            reason=BLOCKED_SSRF,
            detail="malformed_url",
        )

    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES or not parsed.hostname:
        return UrlCheckResult(
            allowed=False,
            url=url,
            normalized_url="",
            reason=BLOCKED_SSRF,
            detail="disallowed_scheme" if scheme not in _ALLOWED_SCHEMES else "missing_hostname",
        )

    origin_netloc = _format_netloc(parsed.hostname.lower(), port)
    origin = f"{scheme}://{origin_netloc}"
    normalized = urlunsplit((scheme, origin_netloc, parsed.path, parsed.query, ""))
    robots_url = f"{origin}/robots.txt"

    robots_check = validate_url(robots_url)
    if not robots_check.allowed:
        return UrlCheckResult(
            allowed=False,
            url=url,
            normalized_url=normalized,
            reason=BLOCKED_SSRF,
            detail=robots_check.detail,
            resolved_ips=robots_check.resolved_ips,
        )

    ts = time.monotonic() if now is None else now
    cached: tuple[float, str, RobotFileParser | None] | None = None
    with _ROBOTS_CACHE_LOCK:
        entry = _ROBOTS_CACHE.get(origin)
        if entry is not None and cache_ttl_s > 0 and (ts - entry[0]) < cache_ttl_s:
            cached = entry

    if cached is not None:
        _, mode, parser = cached
    else:
        try:
            if fetcher is not None:
                status, body = fetcher(robots_url)
            else:
                status, body = _default_robots_fetcher(robots_url, user_agent=user_agent)
        except Exception:
            if strict_robots:
                return UrlCheckResult(
                    allowed=False,
                    url=url,
                    normalized_url=normalized,
                    reason=BLOCKED_ROBOTS,
                    detail="robots_fetch_failed",
                )
            return UrlCheckResult(
                allowed=True,
                url=url,
                normalized_url=normalized,
                detail="robots_fetch_failed_ignored",
            )

        if status in (404, 410):
            mode = "allow_all"
            parser = None
            with _ROBOTS_CACHE_LOCK:
                _ROBOTS_CACHE[origin] = (ts, mode, parser)
        elif 200 <= status < 300:
            rp = RobotFileParser()
            rp.parse((body or "").splitlines())
            mode = "rules"
            parser = rp
            with _ROBOTS_CACHE_LOCK:
                _ROBOTS_CACHE[origin] = (ts, mode, parser)
        else:
            if strict_robots:
                return UrlCheckResult(
                    allowed=False,
                    url=url,
                    normalized_url=normalized,
                    reason=BLOCKED_ROBOTS,
                    detail="robots_fetch_failed",
                )
            return UrlCheckResult(
                allowed=True,
                url=url,
                normalized_url=normalized,
                detail="robots_fetch_failed_ignored",
            )

    if mode == "allow_all" or parser is None:
        return UrlCheckResult(
            allowed=True,
            url=url,
            normalized_url=normalized,
            detail="robots_allow_all",
        )

    if parser.can_fetch(user_agent, normalized):
        return UrlCheckResult(
            allowed=True,
            url=url,
            normalized_url=normalized,
        )

    return UrlCheckResult(
        allowed=False,
        url=url,
        normalized_url=normalized,
        reason=BLOCKED_ROBOTS,
        detail="robots_disallowed",
    )


def detect_access_block(
    *,
    http_status: int | None = None,
    url: str = "",
    title: str = "",
    text: str = "",
    html: str = "",
) -> AccessBlockResult:
    """Detect authentication walls, CAPTCHAs, and anti-bot interstitials.

    Fail-closed: never attempts to solve or bypass any detected block.
    """
    title_low = (title or "").lower()
    text_stripped = (text or "").strip()
    text_low = text_stripped.lower()
    html_low = (html or "").lower()
    url_low = (url or "").lower()

    if http_status == 401:
        return AccessBlockResult(
            blocked=True,
            reason=AUTH_REQUIRED,
            detail="http_401",
        )

    # Strong challenge widget / script markers in HTML (low false-positive risk)
    for marker in _CAPTCHA_STRONG_MARKERS:
        if marker in html_low or marker in title_low:
            return AccessBlockResult(
                blocked=True,
                reason=BLOCKED_BY_CAPTCHA,
                detail=f"marker:{marker}",
            )

    # Phrase-based anti-bot interstitials in title or short page body
    is_short_text = len(text_stripped) < 2000
    for phrase in _CAPTCHA_PHRASE_MARKERS:
        if phrase in title_low or (is_short_text and phrase in text_low):
            return AccessBlockResult(
                blocked=True,
                reason=BLOCKED_BY_CAPTCHA,
                detail=f"phrase:{phrase}",
            )

    if http_status == 403:
        if any(phrase in title_low or phrase in text_low for phrase in _AUTH_PHRASE_MARKERS):
            return AccessBlockResult(
                blocked=True,
                reason=AUTH_REQUIRED,
                detail="http_403_auth",
            )
        return AccessBlockResult(
            blocked=True,
            reason=BLOCKED_BY_CAPTCHA,
            detail="http_403",
        )

    # Auth / login wall phrases in title or short text
    is_auth_short = len(text_stripped) < 1500
    for phrase in _AUTH_PHRASE_MARKERS:
        if phrase in title_low or (is_auth_short and phrase in text_low):
            return AccessBlockResult(
                blocked=True,
                reason=AUTH_REQUIRED,
                detail=f"phrase:{phrase}",
            )

    # Login form with password input and minimal content
    if _PASSWORD_INPUT_RE.search(html or ""):
        effective_text = text_stripped
        if not effective_text and html:
            effective_text = _HTML_TAG_RE.sub(" ", html).strip()
        if len(effective_text) < 1200 and (
            _LOGIN_PATH_RE.search(url_low)
            or any(k in title_low for k in ("log in", "login", "sign in", "signin"))
            or len(effective_text) < 600
        ):
            return AccessBlockResult(
                blocked=True,
                reason=AUTH_REQUIRED,
                detail="login_wall",
            )

    return AccessBlockResult(blocked=False)


def guard_url(
    url: str,
    *,
    strict_robots: bool = True,
    allow_private: bool = False,
    user_agent: str = _DEFAULT_USER_AGENT,
    resolver: Callable[[str], Sequence[str]] | None = None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None = None,
) -> UrlCheckResult:
    """Validate URL for SSRF and optionally enforce robots.txt."""
    ssrf_result = validate_url(
        url,
        allow_private=allow_private,
        resolver=resolver,
    )
    if not ssrf_result.allowed:
        return ssrf_result

    if strict_robots or robots_fetcher is not None:
        robots_result = check_robots(
            ssrf_result.normalized_url,
            user_agent=user_agent,
            strict_robots=strict_robots,
            fetcher=robots_fetcher,
        )
        if not robots_result.allowed:
            return UrlCheckResult(
                allowed=False,
                url=url,
                normalized_url=ssrf_result.normalized_url,
                reason=robots_result.reason,
                detail=robots_result.detail,
                resolved_ips=ssrf_result.resolved_ips,
            )

    return ssrf_result
