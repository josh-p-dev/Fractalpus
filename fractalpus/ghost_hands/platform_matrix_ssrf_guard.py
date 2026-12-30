from __future__ import annotations

import ctypes
import ctypes.util
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import ipaddress
import os
import re
import shutil
import socket
import sys
import threading
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlsplit

# ---------------------------------------------------------------------------
# 1. Honest Cross-OS Platform Matrix
# ---------------------------------------------------------------------------

OS_CAPABILITY_STATUSES: tuple[str, ...] = (
    "available_live",
    "unsupported_on_os",
    "unavailable_missing_dep",
)

_WINDOWS_BACKEND = "windows_hdesk_win32"
_LINUX_BACKEND = "linux_xvfb_wayland_atspi"
_MACOS_BACKEND = "macos_quartz_ax"


@dataclass(frozen=True)
class CapabilityProbe:
    os_name: str
    backend: str
    status: str
    platform_match: bool
    reason: str
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "os_name": self.os_name,
            "backend": self.backend,
            "status": self.status,
            "platform_match": self.platform_match,
            "reason": self.reason,
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True)
class PlatformMatrixReport:
    detected_os: str
    honesty_level: str
    capabilities: dict[str, CapabilityProbe]
    active_backends: tuple[str, ...]
    unsupported_backends: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "detected_os": self.detected_os,
            "honesty_level": self.honesty_level,
            "capabilities": {k: v.to_dict() for k, v in self.capabilities.items()},
            "active_backends": list(self.active_backends),
            "unsupported_backends": list(self.unsupported_backends),
        }


def _normalize_os_name(raw_os: str | None) -> str:
    value = (raw_os if raw_os is not None else sys.platform).strip().lower()
    if value in ("win32", "windows", "cygwin", "msys") or value.startswith("win"):
        return "windows"
    if value in ("darwin", "macos", "osx") or value.startswith("darwin"):
        return "macos"
    if value.startswith("linux"):
        return "linux"
    return value


def _probe_windows_hdesk(
    detected_os: str,
    probe_overrides: Mapping[str, bool] | None,
) -> CapabilityProbe:
    if detected_os != "windows":
        return CapabilityProbe(
            os_name="windows",
            backend=_WINDOWS_BACKEND,
            status="unsupported_on_os",
            platform_match=False,
            reason=f"Windows Win32 HDesk backend is unsupported on '{detected_os}'.",
            evidence={"detected_os": detected_os, "required_os": "windows"},
        )

    if probe_overrides is not None and _WINDOWS_BACKEND in probe_overrides:
        available = bool(probe_overrides[_WINDOWS_BACKEND])
        return CapabilityProbe(
            os_name="windows",
            backend=_WINDOWS_BACKEND,
            status="available_live" if available else "unavailable_missing_dep",
            platform_match=True,
            reason=(
                "Windows Win32 HDesk probe overridden as available."
                if available
                else "Windows Win32 HDesk probe overridden as unavailable."
            ),
            evidence={"override": True, "available": available},
        )

    windll = getattr(ctypes, "windll", None)
    user32 = getattr(windll, "user32", None) if windll is not None else None
    create_desktop_w = getattr(user32, "CreateDesktopW", None) if user32 is not None else None
    available = create_desktop_w is not None
    return CapabilityProbe(
        os_name="windows",
        backend=_WINDOWS_BACKEND,
        status="available_live" if available else "unavailable_missing_dep",
        platform_match=True,
        reason=(
            "ctypes.windll.user32.CreateDesktopW is available."
            if available
            else "ctypes.windll.user32.CreateDesktopW is unavailable."
        ),
        evidence={
            "ctypes_windll": windll is not None,
            "user32_loaded": user32 is not None,
            "create_desktop_w": available,
        },
    )


def _probe_linux_xvfb_wayland_atspi(
    detected_os: str,
    probe_overrides: Mapping[str, bool] | None,
) -> CapabilityProbe:
    if detected_os != "linux":
        return CapabilityProbe(
            os_name="linux",
            backend=_LINUX_BACKEND,
            status="unsupported_on_os",
            platform_match=False,
            reason=f"Linux Xvfb/Wayland/AT-SPI backend is unsupported on '{detected_os}'.",
            evidence={"detected_os": detected_os, "required_os": "linux"},
        )

    if probe_overrides is not None and _LINUX_BACKEND in probe_overrides:
        available = bool(probe_overrides[_LINUX_BACKEND])
        return CapabilityProbe(
            os_name="linux",
            backend=_LINUX_BACKEND,
            status="available_live" if available else "unavailable_missing_dep",
            platform_match=True,
            reason=(
                "Linux Xvfb/Wayland/AT-SPI probe overridden as available."
                if available
                else "Linux Xvfb/Wayland/AT-SPI probe overridden as unavailable."
            ),
            evidence={"override": True, "available": available},
        )

    xvfb_path = shutil.which("Xvfb")
    display_env = os.environ.get("DISPLAY", "")
    wayland_env = os.environ.get("WAYLAND_DISPLAY", "")
    atspi_launcher = (
        shutil.which("at-spi-bus-launcher")
        or ("/usr/libexec/at-spi-bus-launcher" if os.path.exists("/usr/libexec/at-spi-bus-launcher") else None)
        or (
            "/usr/lib/at-spi2-core/at-spi-bus-launcher"
            if os.path.exists("/usr/lib/at-spi2-core/at-spi-bus-launcher")
            else None
        )
    )
    has_display_or_xvfb = bool(xvfb_path or display_env or wayland_env)
    available = has_display_or_xvfb
    return CapabilityProbe(
        os_name="linux",
        backend=_LINUX_BACKEND,
        status="available_live" if available else "unavailable_missing_dep",
        platform_match=True,
        reason=(
            "Linux display/Xvfb environment detected."
            if available
            else "Missing Xvfb and no DISPLAY/WAYLAND_DISPLAY session detected."
        ),
        evidence={
            "xvfb_path": xvfb_path,
            "display_set": bool(display_env),
            "wayland_display_set": bool(wayland_env),
            "atspi_launcher": atspi_launcher,
        },
    )


def _probe_macos_quartz_ax(
    detected_os: str,
    probe_overrides: Mapping[str, bool] | None,
) -> CapabilityProbe:
    if detected_os != "macos":
        return CapabilityProbe(
            os_name="macos",
            backend=_MACOS_BACKEND,
            status="unsupported_on_os",
            platform_match=False,
            reason=f"macOS Quartz/AX backend is unsupported on '{detected_os}'.",
            evidence={"detected_os": detected_os, "required_os": "macos"},
        )

    if probe_overrides is not None and _MACOS_BACKEND in probe_overrides:
        available = bool(probe_overrides[_MACOS_BACKEND])
        return CapabilityProbe(
            os_name="macos",
            backend=_MACOS_BACKEND,
            status="available_live" if available else "unavailable_missing_dep",
            platform_match=True,
            reason=(
                "macOS Quartz/AX probe overridden as available."
                if available
                else "macOS Quartz/AX probe overridden as unavailable."
            ),
            evidence={"override": True, "available": available},
        )

    cg_path = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
    as_path = "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
    cg_exists = os.path.exists(cg_path) or bool(ctypes.util.find_library("CoreGraphics"))
    as_exists = os.path.exists(as_path) or bool(ctypes.util.find_library("ApplicationServices"))
    available = cg_exists and as_exists
    return CapabilityProbe(
        os_name="macos",
        backend=_MACOS_BACKEND,
        status="available_live" if available else "unavailable_missing_dep",
        platform_match=True,
        reason=(
            "macOS CoreGraphics and ApplicationServices frameworks are available."
            if available
            else "macOS CoreGraphics or ApplicationServices framework is missing."
        ),
        evidence={
            "core_graphics_available": cg_exists,
            "application_services_available": as_exists,
        },
    )


def probe_platform_matrix(
    os_override: str | None = None,
    *,
    probe_overrides: Mapping[str, bool] | None = None,
) -> PlatformMatrixReport:
    detected_os = _normalize_os_name(os_override)
    honesty_level = (
        "live_probed"
        if (os_override is None and probe_overrides is None)
        else "simulated_os_probe"
    )
    capabilities = {
        _WINDOWS_BACKEND: _probe_windows_hdesk(detected_os, probe_overrides),
        _LINUX_BACKEND: _probe_linux_xvfb_wayland_atspi(detected_os, probe_overrides),
        _MACOS_BACKEND: _probe_macos_quartz_ax(detected_os, probe_overrides),
    }
    active_backends = tuple(
        name for name, probe in capabilities.items() if probe.status == "available_live"
    )
    unsupported_backends = tuple(
        name for name, probe in capabilities.items() if probe.status == "unsupported_on_os"
    )
    return PlatformMatrixReport(
        detected_os=detected_os,
        honesty_level=honesty_level,
        capabilities=capabilities,
        active_backends=active_backends,
        unsupported_backends=unsupported_backends,
    )


# ---------------------------------------------------------------------------
# 2. Fail-Closed S0 SSRF & Egress Guard
# ---------------------------------------------------------------------------

_ALLOWED_SCHEMES = frozenset({"http", "https"})

_CLOUD_METADATA_HOSTS = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
    }
)

_CLOUD_METADATA_IPS: frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address] = frozenset(
    {
        ipaddress.IPv4Address("169.254.169.254"),
        ipaddress.IPv4Address("169.254.170.2"),
        ipaddress.IPv6Address("fd00:ec2::254"),
    }
)

_NAT64_PREFIX = ipaddress.IPv6Network("64:ff9b::/96")
_CGNAT_NETWORK = ipaddress.IPv4Network("100.64.0.0/10")
_RFC1918_NETWORKS = (
    ipaddress.IPv4Network((0x0A000000, 8)),
    ipaddress.IPv4Network((0xAC100000, 12)),
    ipaddress.IPv4Network((0xC0A80000, 16)),
)
_IPV6_ULA_NETWORK = ipaddress.IPv6Network("fc00::/7")
_IPV4_UNSPECIFIED_NET = ipaddress.IPv4Network("0.0.0.0/8")

_IPV4_PART_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|0[0-7]*|[1-9][0-9]*)$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class SSRFDecision:
    allowed: bool
    url: str
    normalized_url: str
    scheme: str
    hostname: str
    resolved_ips: tuple[str, ...]
    reason: str
    violation_code: str | None = None
    redirect_chain: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "url": self.url,
            "normalized_url": self.normalized_url,
            "scheme": self.scheme,
            "hostname": self.hostname,
            "resolved_ips": list(self.resolved_ips),
            "reason": self.reason,
            "violation_code": self.violation_code,
            "redirect_chain": list(self.redirect_chain),
        }


def _unwrap_ipv6(addr: ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    addr_int = int(addr)
    if 1 < addr_int <= 0xFFFFFFFF:
        return ipaddress.IPv4Address(addr_int)
    if addr in _NAT64_PREFIX:
        return ipaddress.IPv4Address(addr_int & 0xFFFFFFFF)
    return addr


def _parse_ipv4_part(part: str) -> int | None:
    if not _IPV4_PART_RE.match(part):
        return None
    if part.startswith(("0x", "0X")):
        return int(part, 16)
    if len(part) > 1 and part.startswith("0"):
        return int(part, 8)
    return int(part, 10)


def normalize_ip_obfuscation(
    host: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not isinstance(host, str):
        return None
    cleaned = host.strip()
    if not cleaned:
        return None

    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1].strip()
        if not cleaned:
            return None

    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0].strip()
        if not cleaned:
            return None

    try:
        parsed_ip = ipaddress.ip_address(cleaned)
    except ValueError:
        parsed_ip = None

    if parsed_ip is not None:
        if isinstance(parsed_ip, ipaddress.IPv6Address):
            return _unwrap_ipv6(parsed_ip)
        return parsed_ip

    candidate = cleaned[:-1] if cleaned.endswith(".") and not cleaned.endswith("..") else cleaned
    parts = candidate.split(".")
    if not (1 <= len(parts) <= 4):
        return None

    nums: list[int] = []
    for part in parts:
        val = _parse_ipv4_part(part)
        if val is None:
            return None
        nums.append(val)

    if len(nums) == 1:
        if 0 <= nums[0] <= 0xFFFFFFFF:
            return ipaddress.IPv4Address(nums[0])
        return None
    if len(nums) == 2:
        if 0 <= nums[0] <= 0xFF and 0 <= nums[1] <= 0xFFFFFF:
            return ipaddress.IPv4Address((nums[0] << 24) | nums[1])
        return None
    if len(nums) == 3:
        if 0 <= nums[0] <= 0xFF and 0 <= nums[1] <= 0xFF and 0 <= nums[2] <= 0xFFFF:
            return ipaddress.IPv4Address((nums[0] << 24) | (nums[1] << 16) | nums[2])
        return None
    if all(0 <= n <= 0xFF for n in nums):
        return ipaddress.IPv4Address(
            (nums[0] << 24) | (nums[1] << 16) | (nums[2] << 8) | nums[3]
        )
    return None


def _default_resolver(hostname: str) -> Sequence[str]:
    infos = socket.getaddrinfo(hostname, None)
    seen: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr:
            ip_str = str(sockaddr[0])
            if ip_str not in seen:
                seen.append(ip_str)
    return tuple(seen)


def _classify_ip(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    hostname: str,
    allow_loopback_hosts: frozenset[str],
) -> tuple[str | None, str]:
    if ip_obj in _CLOUD_METADATA_IPS:
        return "cloud_metadata_blocked", f"Resolved IP {ip_obj} is a cloud metadata endpoint."

    if ip_obj.is_link_local:
        return "link_local_blocked", f"Resolved IP {ip_obj} is link-local."

    if ip_obj.is_loopback:
        if hostname in allow_loopback_hosts or str(ip_obj) in allow_loopback_hosts:
            return None, ""
        return "loopback_blocked", f"Resolved IP {ip_obj} is loopback and not allowlisted."

    if isinstance(ip_obj, ipaddress.IPv4Address):
        if any(ip_obj in net for net in _RFC1918_NETWORKS) or ip_obj in _CGNAT_NETWORK:
            return "private_ip_blocked", f"Resolved IP {ip_obj} is in a private/CGNAT range."
        if (
            ip_obj in _IPV4_UNSPECIFIED_NET
            or ip_obj.is_unspecified
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or not ip_obj.is_global
        ):
            return "non_public_ip_blocked", f"Resolved IP {ip_obj} is non-public."
    else:
        if ip_obj in _IPV6_ULA_NETWORK:
            return "private_ip_blocked", f"Resolved IP {ip_obj} is in IPv6 ULA range."
        if (
            ip_obj.is_unspecified
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or not ip_obj.is_global
        ):
            return "non_public_ip_blocked", f"Resolved IP {ip_obj} is non-public."

    return None, ""


class S0SSRFGuard:
    def __init__(
        self,
        *,
        allow_loopback_hosts: Sequence[str] = (),
        resolver: Callable[[str], Sequence[str]] | None = None,
    ) -> None:
        self._allow_loopback_hosts: frozenset[str] = frozenset(
            h.strip().lower().rstrip(".") for h in allow_loopback_hosts if h and h.strip()
        )
        self._resolver: Callable[[str], Sequence[str]] = resolver or _default_resolver

    def _check_single_url(self, url: str) -> SSRFDecision:
        if not isinstance(url, str) or not url.strip():
            return SSRFDecision(
                allowed=False,
                url=str(url) if url is not None else "",
                normalized_url="",
                scheme="",
                hostname="",
                resolved_ips=(),
                reason="URL is empty.",
                violation_code="invalid_url",
            )

        if _CONTROL_CHAR_RE.search(url) or any(ch.isspace() for ch in url):
            return SSRFDecision(
                allowed=False,
                url=url,
                normalized_url="",
                scheme="",
                hostname="",
                resolved_ips=(),
                reason="URL contains whitespace or control characters.",
                violation_code="invalid_url",
            )

        try:
            parsed = urlsplit(url)
        except ValueError as exc:
            return SSRFDecision(
                allowed=False,
                url=url,
                normalized_url="",
                scheme="",
                hostname="",
                resolved_ips=(),
                reason=f"Malformed URL: {exc}",
                violation_code="invalid_url",
            )

        scheme = parsed.scheme.lower()
        if not scheme:
            return SSRFDecision(
                allowed=False,
                url=url,
                normalized_url="",
                scheme="",
                hostname="",
                resolved_ips=(),
                reason="URL is missing a scheme.",
                violation_code="invalid_url",
            )

        if scheme not in _ALLOWED_SCHEMES:
            return SSRFDecision(
                allowed=False,
                url=url,
                normalized_url="",
                scheme=scheme,
                hostname=(parsed.hostname or "").lower(),
                resolved_ips=(),
                reason=f"Scheme '{scheme}' is not allowed; only http/https are permitted.",
                violation_code="blocked_scheme",
            )

        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            return SSRFDecision(
                allowed=False,
                url=url,
                normalized_url="",
                scheme=scheme,
                hostname=(parsed.hostname or "").lower(),
                resolved_ips=(),
                reason="Embedded credentials/userinfo in URL are not allowed.",
                violation_code="userinfo_not_allowed",
            )

        raw_hostname = parsed.hostname or ""
        hostname = raw_hostname.strip().lower().rstrip(".")
        if not hostname:
            return SSRFDecision(
                allowed=False,
                url=url,
                normalized_url="",
                scheme=scheme,
                hostname="",
                resolved_ips=(),
                reason="URL is missing a hostname.",
                violation_code="invalid_url",
            )

        normalized_url = parsed.geturl()

        if hostname in _CLOUD_METADATA_HOSTS:
            return SSRFDecision(
                allowed=False,
                url=url,
                normalized_url=normalized_url,
                scheme=scheme,
                hostname=hostname,
                resolved_ips=(),
                reason=f"Hostname '{hostname}' is a blocked cloud metadata endpoint.",
                violation_code="cloud_metadata_blocked",
            )

        literal_ip = normalize_ip_obfuscation(raw_hostname)
        if literal_ip is not None:
            resolved_ip_objs: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [literal_ip]
            resolved_ip_strs: tuple[str, ...] = (str(literal_ip),)
        else:
            try:
                raw_ips = tuple(self._resolver(hostname))
            except Exception as exc:
                return SSRFDecision(
                    allowed=False,
                    url=url,
                    normalized_url=normalized_url,
                    scheme=scheme,
                    hostname=hostname,
                    resolved_ips=(),
                    reason=f"DNS resolution failed for '{hostname}': {exc}",
                    violation_code="dns_resolution_failed",
                )
            if not raw_ips:
                return SSRFDecision(
                    allowed=False,
                    url=url,
                    normalized_url=normalized_url,
                    scheme=scheme,
                    hostname=hostname,
                    resolved_ips=(),
                    reason=f"DNS resolution returned no addresses for '{hostname}'.",
                    violation_code="dns_resolution_failed",
                )
            resolved_ip_objs = []
            normalized_strs: list[str] = []
            for raw_ip in raw_ips:
                ip_obj = normalize_ip_obfuscation(str(raw_ip))
                if ip_obj is None:
                    return SSRFDecision(
                        allowed=False,
                        url=url,
                        normalized_url=normalized_url,
                        scheme=scheme,
                        hostname=hostname,
                        resolved_ips=tuple(str(r) for r in raw_ips),
                        reason=f"DNS resolver returned unparseable IP '{raw_ip}'.",
                        violation_code="dns_resolution_failed",
                    )
                resolved_ip_objs.append(ip_obj)
                normalized_strs.append(str(ip_obj))
            resolved_ip_strs = tuple(normalized_strs)

        loopback_allowed_host = (
            hostname in self._allow_loopback_hosts
            or any(s in self._allow_loopback_hosts for s in resolved_ip_strs)
        )

        for ip_obj in resolved_ip_objs:
            code, reason = _classify_ip(
                ip_obj,
                hostname=hostname,
                allow_loopback_hosts=self._allow_loopback_hosts,
            )
            if code is not None:
                return SSRFDecision(
                    allowed=False,
                    url=url,
                    normalized_url=normalized_url,
                    scheme=scheme,
                    hostname=hostname,
                    resolved_ips=resolved_ip_strs,
                    reason=reason,
                    violation_code=code,
                )

        if loopback_allowed_host and not all(ip.is_loopback for ip in resolved_ip_objs):
            return SSRFDecision(
                allowed=False,
                url=url,
                normalized_url=normalized_url,
                scheme=scheme,
                hostname=hostname,
                resolved_ips=resolved_ip_strs,
                reason="Allowlisted loopback host resolved to non-loopback IP(s).",
                violation_code="loopback_blocked",
            )

        return SSRFDecision(
            allowed=True,
            url=url,
            normalized_url=normalized_url,
            scheme=scheme,
            hostname=hostname,
            resolved_ips=resolved_ip_strs,
            reason="URL passed S0 SSRF guard.",
            violation_code=None,
        )

    def check_url(
        self,
        url: str,
        *,
        redirect_chain: Sequence[str] = (),
    ) -> SSRFDecision:
        if not redirect_chain:
            return self._check_single_url(url)

        chain_list = list(redirect_chain)
        if not chain_list or chain_list[0] != url:
            full_chain = (url, *chain_list)
        else:
            full_chain = tuple(chain_list)
        return self.validate_redirect_chain(full_chain)

    def validate_redirect_chain(self, urls: Sequence[str]) -> SSRFDecision:
        chain = tuple(urls)
        if not chain:
            return SSRFDecision(
                allowed=False,
                url="",
                normalized_url="",
                scheme="",
                hostname="",
                resolved_ips=(),
                reason="Redirect chain is empty.",
                violation_code="invalid_url",
                redirect_chain=(),
            )

        last_decision: SSRFDecision | None = None
        for idx, hop in enumerate(chain):
            decision = self._check_single_url(hop)
            if not decision.allowed:
                return SSRFDecision(
                    allowed=False,
                    url=chain[0],
                    normalized_url=decision.normalized_url,
                    scheme=decision.scheme,
                    hostname=decision.hostname,
                    resolved_ips=decision.resolved_ips,
                    reason=(
                        f"Redirect hop {idx} ({hop}) blocked "
                        f"[{decision.violation_code}]: {decision.reason}"
                    ),
                    violation_code="redirect_ssrf_blocked",
                    redirect_chain=chain,
                )
            last_decision = decision

        assert last_decision is not None
        return SSRFDecision(
            allowed=True,
            url=chain[0],
            normalized_url=last_decision.normalized_url,
            scheme=last_decision.scheme,
            hostname=last_decision.hostname,
            resolved_ips=last_decision.resolved_ips,
            reason=f"All {len(chain)} redirect hop(s) passed S0 SSRF guard.",
            violation_code=None,
            redirect_chain=chain,
        )


def check_ssrf_url(
    url: str,
    *,
    allow_loopback_hosts: Sequence[str] = (),
    resolver: Callable[[str], Sequence[str]] | None = None,
    redirect_chain: Sequence[str] = (),
) -> SSRFDecision:
    guard = S0SSRFGuard(allow_loopback_hosts=allow_loopback_hosts, resolver=resolver)
    return guard.check_url(url, redirect_chain=redirect_chain)


# ---------------------------------------------------------------------------
# 3. Five Hard Walls Detector & Per-Tab Tier-B Human-Pause Controller
# ---------------------------------------------------------------------------

FIVE_HARD_WALLS: tuple[str, ...] = (
    "payment",
    "login_mfa_captcha",
    "external_publish",
    "destructive_mutation",
    "secret_or_privacy",
)


class HardWallType(str, Enum):
    PAYMENT = "payment"
    LOGIN_MFA_CAPTCHA = "login_mfa_captcha"
    EXTERNAL_PUBLISH = "external_publish"
    DESTRUCTIVE_MUTATION = "destructive_mutation"
    SECRET_OR_PRIVACY = "secret_or_privacy"


@dataclass(frozen=True)
class HardWallVerdict:
    triggered: bool
    wall_type: str | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "triggered": self.triggered,
            "wall_type": self.wall_type,
            "reason": self.reason,
        }


_HARD_WALL_PATTERNS: tuple[tuple[HardWallType, re.Pattern[str]], ...] = (
    (
        HardWallType.PAYMENT,
        re.compile(
            r"\b(?:checkout|payment|billing|credit[\s_-]?card|cvv|stripe|paypal|"
            r"place[\s_-]?order|buy[\s_-]?now|purchase|subscribe|wire[\s_-]?transfer|"
            r"pay[\s_-]?now|invoice[\s_-]?pay)\b",
            re.IGNORECASE,
        ),
    ),
    (
        HardWallType.LOGIN_MFA_CAPTCHA,
        re.compile(
            r"\b(?:login|log[\s_-]?in|sign[\s_-]?in|signin|password|mfa|2fa|otp|totp|"
            r"captcha|recaptcha|hcaptcha|turnstile|verify[\s_-]?you[\s_-]?are[\s_-]?human|"
            r"oauth|sso|passkey|authenticate)\b",
            re.IGNORECASE,
        ),
    ),
    (
        HardWallType.EXTERNAL_PUBLISH,
        re.compile(
            r"\b(?:publish|post[\s_-]?comment|tweet|send[\s_-]?email|send[\s_-]?message|"
            r"submit[\s_-]?comment|broadcast|deploy[\s_-]?prod|push[\s_-]?remote|"
            r"create[\s_-]?release|external[\s_-]?post)\b",
            re.IGNORECASE,
        ),
    ),
    (
        HardWallType.DESTRUCTIVE_MUTATION,
        re.compile(
            r"\b(?:delete|remove[\s_-]?account|drop[\s_-]?table|truncate|destroy|"
            r"rm\s+-rf|force[\s_-]?push|wipe|purge|terminate|format[\s_-]?disk|"
            r"revoke[\s_-]?all)\b",
            re.IGNORECASE,
        ),
    ),
    (
        HardWallType.SECRET_OR_PRIVACY,
        re.compile(
            r"(?:\b(?:api[\s_-]?key|secret|access[\s_-]?token|private[\s_-]?key|"
            r"credentials|ssn|social[\s_-]?security|passport)\b|"
            r"\.env\b|\.ops[/\\]captures|ghost-hands-capture\.)",
            re.IGNORECASE,
        ),
    ),
)


def check_five_hard_walls(action: Mapping[str, Any]) -> HardWallVerdict:
    explicit_wall = action.get("wall_type")
    if isinstance(explicit_wall, str) and explicit_wall.strip().lower() in FIVE_HARD_WALLS:
        wall = explicit_wall.strip().lower()
        return HardWallVerdict(
            triggered=True,
            wall_type=wall,
            reason=f"Explicit hard wall '{wall}' declared on action.",
        )

    fields_to_scan: list[tuple[str, str]] = []
    for key in (
        "action",
        "url",
        "url_template",
        "selector",
        "text",
        "value",
        "value_template",
        "label",
        "description",
        "path",
    ):
        val = action.get(key)
        if isinstance(val, str) and val.strip():
            fields_to_scan.append((key, val))

    for wall_enum, pattern in _HARD_WALL_PATTERNS:
        for field_name, field_value in fields_to_scan:
            match = pattern.search(field_value)
            if match is not None:
                return HardWallVerdict(
                    triggered=True,
                    wall_type=wall_enum.value,
                    reason=(
                        f"Hard wall '{wall_enum.value}' triggered by "
                        f"'{match.group(0)}' in field '{field_name}'."
                    ),
                )

    if bool(action.get("requires_tier_b_pause")):
        return HardWallVerdict(
            triggered=True,
            wall_type=HardWallType.DESTRUCTIVE_MUTATION.value,
            reason="Action explicitly sets requires_tier_b_pause=True.",
        )

    return HardWallVerdict(
        triggered=False,
        wall_type=None,
        reason="No hard wall triggered; safe for Tier-A autonomous execution.",
    )


class TabState(str, Enum):
    AUTONOMOUS_TIER_A = "AUTONOMOUS_TIER_A"
    PAUSED_TIER_B_HARD_WALL = "PAUSED_TIER_B_HARD_WALL"
    HUMAN_APPROVED = "HUMAN_APPROVED"
    ABORTED = "ABORTED"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class TabRecord:
    tab_id: str
    state: TabState
    url: str = ""
    wall_type: str | None = None
    reason: str = ""
    approver: str | None = None
    updated_at_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "tab_id": self.tab_id,
            "state": self.state.value,
            "url": self.url,
            "wall_type": self.wall_type,
            "reason": self.reason,
            "approver": self.approver,
            "updated_at_utc": self.updated_at_utc,
        }


class TabPauseController:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tabs: dict[str, TabRecord] = {}

    def register_tab(self, tab_id: str, url: str = "") -> TabRecord:
        with self._lock:
            record = TabRecord(
                tab_id=tab_id,
                state=TabState.AUTONOMOUS_TIER_A,
                url=url,
                updated_at_utc=_utc_now_iso(),
            )
            self._tabs[tab_id] = record
            return record

    def trigger_hard_wall(
        self,
        tab_id: str,
        *,
        wall_type: str,
        reason: str,
        url: str = "",
    ) -> TabRecord:
        with self._lock:
            existing = self._tabs.get(tab_id)
            effective_url = url or (existing.url if existing is not None else "")
            record = TabRecord(
                tab_id=tab_id,
                state=TabState.PAUSED_TIER_B_HARD_WALL,
                url=effective_url,
                wall_type=wall_type,
                reason=reason,
                approver=None,
                updated_at_utc=_utc_now_iso(),
            )
            self._tabs[tab_id] = record
            return record

    def approve_tab(
        self,
        tab_id: str,
        *,
        approver: str = "human",
        note: str = "",
    ) -> TabRecord:
        with self._lock:
            record = self._tabs.get(tab_id)
            if record is None:
                raise ValueError(f"Unknown tab_id: {tab_id!r}")
            if record.state == TabState.ABORTED:
                raise ValueError(f"Cannot approve aborted tab: {tab_id!r}")
            if record.state != TabState.PAUSED_TIER_B_HARD_WALL:
                raise ValueError(
                    f"Tab {tab_id!r} is in state {record.state.value}, expected "
                    f"{TabState.PAUSED_TIER_B_HARD_WALL.value}."
                )
            record.state = TabState.HUMAN_APPROVED
            record.approver = approver
            if note:
                record.reason = note
            record.updated_at_utc = _utc_now_iso()
            return record

    def resume_autonomous(self, tab_id: str) -> TabRecord:
        with self._lock:
            record = self._tabs.get(tab_id)
            if record is None:
                raise ValueError(f"Unknown tab_id: {tab_id!r}")
            if record.state != TabState.HUMAN_APPROVED:
                raise ValueError(
                    f"Tab {tab_id!r} is in state {record.state.value}, expected "
                    f"{TabState.HUMAN_APPROVED.value}."
                )
            record.state = TabState.AUTONOMOUS_TIER_A
            record.wall_type = None
            record.reason = ""
            record.updated_at_utc = _utc_now_iso()
            return record

    def abort_tab(self, tab_id: str, *, reason: str = "") -> TabRecord:
        with self._lock:
            record = self._tabs.get(tab_id)
            if record is None:
                record = TabRecord(
                    tab_id=tab_id,
                    state=TabState.ABORTED,
                    reason=reason,
                    updated_at_utc=_utc_now_iso(),
                )
                self._tabs[tab_id] = record
                return record
            record.state = TabState.ABORTED
            if reason:
                record.reason = reason
            record.updated_at_utc = _utc_now_iso()
            return record

    def get_tab(self, tab_id: str) -> TabRecord | None:
        with self._lock:
            return self._tabs.get(tab_id)

    def can_execute_autonomously(self, tab_id: str) -> bool:
        with self._lock:
            record = self._tabs.get(tab_id)
            if record is None:
                return False
            return record.state in (TabState.AUTONOMOUS_TIER_A, TabState.HUMAN_APPROVED)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            autonomous_count = 0
            paused_count = 0
            approved_count = 0
            aborted_count = 0
            for rec in self._tabs.values():
                if rec.state == TabState.AUTONOMOUS_TIER_A:
                    autonomous_count += 1
                elif rec.state == TabState.PAUSED_TIER_B_HARD_WALL:
                    paused_count += 1
                elif rec.state == TabState.HUMAN_APPROVED:
                    approved_count += 1
                elif rec.state == TabState.ABORTED:
                    aborted_count += 1
            return {
                "tabs": {k: v.to_dict() for k, v in self._tabs.items()},
                "autonomous_count": autonomous_count,
                "paused_count": paused_count,
                "approved_count": approved_count,
                "aborted_count": aborted_count,
                "collateral_stalls": 0,
            }

    def to_dict(self) -> dict[str, Any]:
        return self.snapshot()

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TabPauseController:
        controller = cls()
        tabs_data = data.get("tabs", {})
        if isinstance(tabs_data, Mapping):
            with controller._lock:
                for tab_id, raw in tabs_data.items():
                    if not isinstance(raw, Mapping):
                        continue
                    state_raw = raw.get("state", TabState.AUTONOMOUS_TIER_A.value)
                    state = (
                        state_raw
                        if isinstance(state_raw, TabState)
                        else TabState(str(state_raw))
                    )
                    controller._tabs[str(tab_id)] = TabRecord(
                        tab_id=str(raw.get("tab_id", tab_id)),
                        state=state,
                        url=str(raw.get("url", "")),
                        wall_type=(
                            str(raw["wall_type"])
                            if raw.get("wall_type") is not None
                            else None
                        ),
                        reason=str(raw.get("reason", "")),
                        approver=(
                            str(raw["approver"])
                            if raw.get("approver") is not None
                            else None
                        ),
                        updated_at_utc=str(raw.get("updated_at_utc", "")),
                    )
        return controller


__all__ = [
    "CapabilityProbe",
    "FIVE_HARD_WALLS",
    "HardWallType",
    "HardWallVerdict",
    "OS_CAPABILITY_STATUSES",
    "PlatformMatrixReport",
    "S0SSRFGuard",
    "SSRFDecision",
    "TabPauseController",
    "TabRecord",
    "TabState",
    "check_five_hard_walls",
    "check_ssrf_url",
    "normalize_ip_obfuscation",
    "probe_platform_matrix",
]
