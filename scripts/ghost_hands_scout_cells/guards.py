"""SSRF, robots.txt, and access-block guards plus fallback HTTP fetcher."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from .capsule import _empty_capsule
from .constants import _DEFAULT_USER_AGENT, DEFAULT_PER_TAB_TIMEOUT_S


class _InlineUrlGuard:
    """Minimal self-contained SSRF/access-block guard (replaces legacy cul_url_guard)."""

    BLOCKED_SSRF = "BLOCKED_SSRF"
    BLOCKED_ROBOTS = "BLOCKED_ROBOTS"
    BLOCKED_BY_CAPTCHA = "BLOCKED_BY_CAPTCHA"
    AUTH_REQUIRED = "AUTH_REQUIRED"

    class UrlCheckResult:
        def __init__(
            self,
            *,
            allowed: bool,
            url: str,
            normalized_url: str,
            reason: str | None = None,
            detail: str = "",
            resolved_ips: tuple[str, ...] = (),
        ) -> None:
            self.allowed = allowed
            self.url = url
            self.normalized_url = normalized_url
            self.reason = reason
            self.detail = detail
            self.resolved_ips = resolved_ips

    class AccessBlockResult:
        def __init__(self, *, blocked: bool, reason: str | None = None, detail: str = "") -> None:
            self.blocked = blocked
            self.reason = reason
            self.detail = detail

    @classmethod
    def validate_url(
        cls,
        url: str,
        *,
        allow_private: bool = False,
        resolver: Callable[[str], Any] | None = None,
    ) -> _InlineUrlGuard.UrlCheckResult:
        import ipaddress
        import socket

        raw = str(url or "").strip()
        parts = urlsplit(raw)
        scheme = (parts.scheme or "").lower()
        host = (parts.hostname or "").strip().lower().rstrip(".")
        if scheme not in ("http", "https") or not host:
            return cls.UrlCheckResult(
                allowed=False,
                url=raw,
                normalized_url=raw,
                reason=cls.BLOCKED_SSRF,
                detail="invalid_url",
            )
        if not allow_private and (host == "localhost" or host.endswith((".localhost", ".local"))):
            return cls.UrlCheckResult(
                allowed=False,
                url=raw,
                normalized_url=raw,
                reason=cls.BLOCKED_SSRF,
                detail="loopback_host",
            )
        ips: list[str] = []
        try:
            ip = ipaddress.ip_address(host)
            ips = [str(ip)]
        except ValueError:
            if resolver is not None:
                try:
                    ips = [str(x) for x in (resolver(host) or ())]
                except Exception:  # noqa: BLE001
                    return cls.UrlCheckResult(
                        allowed=False,
                        url=raw,
                        normalized_url=raw,
                        reason=cls.BLOCKED_SSRF,
                        detail="dns_resolution_failed",
                    )
            else:
                try:
                    ips = [info[4][0] for info in socket.getaddrinfo(host, None)]
                except Exception:  # noqa: BLE001
                    return cls.UrlCheckResult(
                        allowed=False,
                        url=raw,
                        normalized_url=raw,
                        reason=cls.BLOCKED_SSRF,
                        detail="dns_resolution_failed",
                    )
        if not allow_private:
            if not ips:
                return cls.UrlCheckResult(
                    allowed=False,
                    url=raw,
                    normalized_url=raw,
                    reason=cls.BLOCKED_SSRF,
                    detail="dns_resolution_failed",
                )
            for raw_ip in ips:
                try:
                    ip = ipaddress.ip_address(raw_ip)
                except ValueError:
                    return cls.UrlCheckResult(
                        allowed=False,
                        url=raw,
                        normalized_url=raw,
                        reason=cls.BLOCKED_SSRF,
                        detail="invalid_ip",
                    )
                if (
                    ip.is_loopback
                    or ip.is_private
                    or ip.is_link_local
                    or ip.is_multicast
                    or ip.is_reserved
                    or ip.is_unspecified
                ):
                    return cls.UrlCheckResult(
                        allowed=False,
                        url=raw,
                        normalized_url=raw,
                        reason=cls.BLOCKED_SSRF,
                        detail="non_public_ip",
                        resolved_ips=tuple(ips),
                    )
        norm_url = f"{scheme}://{parts.netloc.lower()}{parts.path or '/'}"
        if parts.query:
            norm_url += f"?{parts.query}"
        return cls.UrlCheckResult(
            allowed=True,
            url=raw,
            normalized_url=norm_url,
            resolved_ips=tuple(ips),
        )

    @classmethod
    def guard_url(
        cls,
        url: str,
        *,
        strict_robots: bool = True,
        allow_private: bool = False,
        user_agent: str = _DEFAULT_USER_AGENT,
        resolver: Callable[[str], Any] | None = None,
        robots_fetcher: Callable[[str], tuple[int, str]] | None = None,
    ) -> _InlineUrlGuard.UrlCheckResult:
        res = cls.validate_url(url, allow_private=allow_private, resolver=resolver)
        if not res.allowed or not strict_robots or robots_fetcher is None:
            return res
        parts = urlsplit(res.normalized_url)
        robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"
        try:
            status, body = robots_fetcher(robots_url)
        except Exception:  # noqa: BLE001
            return cls.UrlCheckResult(
                allowed=False,
                url=url,
                normalized_url=res.normalized_url,
                reason=cls.BLOCKED_ROBOTS,
                detail="robots_fetch_failed",
                resolved_ips=res.resolved_ips,
            )
        if status in (404, 410):
            return res
        if 200 <= status < 300:
            rp = RobotFileParser()
            rp.parse((body or "").splitlines())
            if not rp.can_fetch(user_agent, res.normalized_url):
                return cls.UrlCheckResult(
                    allowed=False,
                    url=url,
                    normalized_url=res.normalized_url,
                    reason=cls.BLOCKED_ROBOTS,
                    detail="robots_disallowed",
                    resolved_ips=res.resolved_ips,
                )
        return res

    @classmethod
    def detect_access_block(
        cls,
        *,
        http_status: int | None = None,
        url: str = "",
        title: str = "",
        text: str = "",
        html: str = "",
    ) -> _InlineUrlGuard.AccessBlockResult:
        if http_status == 401:
            return cls.AccessBlockResult(blocked=True, reason=cls.AUTH_REQUIRED, detail="http_401")
        if http_status == 403:
            sample = f"{title} {text}".lower()
            if "sign in" in sample or "log in" in sample:
                return cls.AccessBlockResult(
                    blocked=True, reason=cls.AUTH_REQUIRED, detail="http_403_auth"
                )
            return cls.AccessBlockResult(
                blocked=True, reason=cls.BLOCKED_BY_CAPTCHA, detail="http_403"
            )
        sample = f"{title}\n{text}\n{html}".lower()
        for marker in (
            "cf-turnstile",
            "g-recaptcha",
            "h-captcha",
            "verify you are human",
            "just a moment...",
        ):
            if marker in sample:
                return cls.AccessBlockResult(
                    blocked=True, reason=cls.BLOCKED_BY_CAPTCHA, detail=marker
                )
        return cls.AccessBlockResult(blocked=False)


class _InlineHttpFetcher:
    """Minimal fallback static HTTP fetcher (replaces legacy cul_http_fetcher)."""

    @staticmethod
    def fetch_static_url(
        url: str,
        *,
        timeout_s: float = DEFAULT_PER_TAB_TIMEOUT_S,
        strict_robots: bool = True,
        allow_private: bool = False,
        resolver: Callable[[str], Any] | None = None,
        robots_fetcher: Callable[[str], tuple[int, str]] | None = None,
    ) -> dict[str, Any]:
        return {
            "ok": False,
            "url": url,
            "final_url": url,
            "status_code": None,
            "error": "static_http_fetcher_unavailable",
            "title": "",
            "text": "",
            "html": "",
        }


def _load_url_guard() -> Any:
    """Return the built-in SSRF/robots/access-block guard."""
    return _InlineUrlGuard


def _load_http_fetcher() -> Any:
    """Return the built-in static HTTP fetcher fallback."""
    return _InlineHttpFetcher


def _default_mock_resolver(_hostname: str) -> list[str]:
    """Synthetic public-IP resolver for offline mock mode.

    IP literals and ``localhost``/``.local`` are rejected by ``_InlineUrlGuard``
    before this resolver is consulted.
    """
    return ["93.184.216.34"]


def _default_mock_robots_fetcher(_robots_url: str) -> tuple[int, str]:
    """Synthetic allow-all robots fetcher for offline mock mode."""
    return 200, "User-agent: *\nAllow: /\n"


def _evaluate_robots_with_fetcher(
    normalized_url: str,
    *,
    strict_robots: bool,
    robots_fetcher: Callable[[str], tuple[int, str]],
    user_agent: str = _DEFAULT_USER_AGENT,
) -> tuple[bool, str | None, str]:
    guard = _load_url_guard()
    parts = urlsplit(normalized_url)
    origin = f"{parts.scheme.lower()}://{parts.netloc.lower()}"
    robots_url = f"{origin}/robots.txt"
    try:
        status, body = robots_fetcher(robots_url)
    except Exception:  # noqa: BLE001
        if strict_robots:
            return False, guard.BLOCKED_ROBOTS, "robots_fetch_failed"
        return True, None, "robots_fetch_failed_ignored"

    if status in (404, 410):
        return True, None, "robots_allow_all"
    if 200 <= status < 300:
        rp = RobotFileParser()
        rp.parse((body or "").splitlines())
        if rp.can_fetch(user_agent, normalized_url):
            return True, None, ""
        return False, guard.BLOCKED_ROBOTS, "robots_disallowed"
    if strict_robots:
        return False, guard.BLOCKED_ROBOTS, "robots_fetch_failed"
    return True, None, "robots_fetch_failed_ignored"


def _guard_target_url(
    url: str,
    *,
    is_mock: bool,
    strict_robots: bool,
    allow_private: bool,
    resolver: Callable[[str], Any] | None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None,
) -> Any:
    """Validate a target URL fail-closed via ``_InlineUrlGuard``."""
    guard = _load_url_guard()
    eff_resolver = resolver if resolver is not None else (_default_mock_resolver if is_mock else None)
    eff_robots = (
        robots_fetcher
        if robots_fetcher is not None
        else (_default_mock_robots_fetcher if is_mock else None)
    )

    if eff_resolver is None:
        return guard.guard_url(
            url,
            strict_robots=strict_robots,
            allow_private=allow_private,
            user_agent=_DEFAULT_USER_AGENT,
            resolver=None,
            robots_fetcher=eff_robots,
        )

    ssrf_res = guard.validate_url(url, allow_private=allow_private, resolver=eff_resolver)
    if not ssrf_res.allowed:
        return ssrf_res

    if strict_robots and eff_robots is not None:
        allowed, reason, detail = _evaluate_robots_with_fetcher(
            ssrf_res.normalized_url,
            strict_robots=strict_robots,
            robots_fetcher=eff_robots,
            user_agent=_DEFAULT_USER_AGENT,
        )
        if not allowed:
            return guard.UrlCheckResult(
                allowed=False,
                url=url,
                normalized_url=ssrf_res.normalized_url,
                reason=reason,
                detail=detail,
                resolved_ips=ssrf_res.resolved_ips,
            )
    elif strict_robots:
        return guard.guard_url(
            url,
            strict_robots=strict_robots,
            allow_private=allow_private,
            user_agent=_DEFAULT_USER_AGENT,
            resolver=eff_resolver,
            robots_fetcher=None,
        )
    return ssrf_res


def _apply_access_block_check(
    capsule: dict[str, Any],
    *,
    http_status: int | None = None,
) -> dict[str, Any]:
    """Run fail-closed CAPTCHA/auth detection on an extracted capsule."""
    guard = _load_url_guard()
    blk = guard.detect_access_block(
        http_status=http_status,
        url=str(capsule.get("final_url") or capsule.get("url") or ""),
        title=str(capsule.get("title") or ""),
        text=" ".join(capsule.get("text_blocks") or []),
    )
    if blk.blocked:
        return _empty_capsule(
            str(capsule.get("url") or ""),
            error=f"{blk.reason}: {blk.detail}",
            elapsed_ms=float(capsule.get("elapsed_ms") or 0.0),
            block_reason=blk.reason,
            final_url=str(capsule.get("final_url") or capsule.get("url") or ""),
        )
    return capsule


def _preflight_urls(
    urls: list[str],
    *,
    is_mock: bool,
    strict_robots: bool,
    allow_private: bool,
    resolver: Callable[[str], Any] | None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None,
) -> tuple[list[tuple[int, str]], list[dict[str, Any] | None]]:
    """Run ``_InlineUrlGuard`` on every URL before opening any tab or browser."""
    allowed_entries: list[tuple[int, str]] = []
    slots: list[dict[str, Any] | None] = [None] * len(urls)
    for idx, url in enumerate(urls):
        check = _guard_target_url(
            url,
            is_mock=is_mock,
            strict_robots=strict_robots,
            allow_private=allow_private,
            resolver=resolver,
            robots_fetcher=robots_fetcher,
        )
        if not check.allowed:
            reason = check.reason or "BLOCKED_SSRF"
            detail = check.detail or "blocked"
            slots[idx] = _empty_capsule(
                url,
                error=f"{reason}: {detail}",
                elapsed_ms=0.0,
                block_reason=reason,
                final_url=url,
            )
        else:
            allowed_entries.append((idx, url))
    return allowed_entries, slots
