"""Fail-closed Tier A / Tier B policy engine and untrusted web content fencing."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
import hashlib
import hmac
import ipaddress
import os
from pathlib import Path
import re
import secrets
import socket
import threading
import time
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import unquote, urlsplit

from fractalpus.cul.errors import (
    AuthGateError,
    BlockedOriginError,
    KillSwitchError,
    PermissionDeniedError,
)
from fractalpus.cul.standing_authority import (
    BUCKET_A_IMMUTABLE_HARD_WALLS,
    BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND,
    StandingAuthorityEnvelope,
    _strip_obfuscation,
)


class AuthCredentialRejectedError(PermissionDeniedError):
    """Raised when an unauthenticated request carries credentials or forbidden headers."""

    code: str = "auth_credential_rejected"


class SsrfBlockedError(BlockedOriginError):
    """Raised when a headless browse URL or resolved IP is blocked by SSRF policy."""

    code: str = "ssrf_blocked"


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
    organ_id = "fractalpus.cul.tier_policy"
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


class ActionTier(str, Enum):
    """Execution authorization tier for CUL actions."""

    TIER_A_AUTONOMOUS = "TIER_A"
    TIER_B_HUMAN_CONFIRM = "TIER_B"
    BLOCKED = "BLOCKED"


@dataclass(frozen=True)
class PolicyDecision:
    """Immutable decision produced by :class:`TierPolicy`."""

    tier: str
    allowed: bool
    requires_human_handoff: bool
    reason: str
    rule_id: str
    action: str
    target: str = ""
    surface: str = "browser"
    scope_isolated: bool = True
    kill_switch_engaged: bool = False
    handoff_hint: str = ""
    denial_reason: str | None = None
    bucket_a_immutable_wall: bool = False
    bucket_a_wall_id: str = ""
    bucket_a_class: str = ""
    receipt_kind: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


_UNTRUSTED_TAG_NAME = "UNTRUSTED_WEB_CONTENT"
_OPEN_TAG_RE = re.compile(
    r"^\[UNTRUSTED_WEB_CONTENT(?:[ \t]+[^\]\r\n]*)?\]\r?\n",
)
_CLOSE_TAG = "[/UNTRUSTED_WEB_CONTENT]"
_EMBEDDED_TAG_RE = re.compile(
    r"\[\s*/?\s*UNTRUSTED_WEB_CONTENT[^\]]*\]?",
    re.IGNORECASE,
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WHITESPACE_RE = re.compile(r"\s+")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_SCHEMELESS_HOST_RE = re.compile(r"^[A-Za-z0-9.\[\]-]+(?::\d+)?(?:/.*)?$")


def _neutralize_tag_match(match: re.Match[str]) -> str:
    return match.group(0).replace("[", "(").replace("]", ")")


def _sanitize_fenced_payload(payload: str) -> str:
    text = "" if payload is None else str(payload)
    while True:
        updated = _EMBEDDED_TAG_RE.sub(_neutralize_tag_match, text)
        if updated == text:
            return updated
        text = updated


def _sanitize_source_url(source_url: str) -> str:
    if source_url is None:
        return ""
    cleaned = _CONTROL_CHARS_RE.sub(" ", str(source_url))
    cleaned = cleaned.replace("[", "(").replace("]", ")")
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    return _sanitize_fenced_payload(cleaned)


def fence_untrusted_web_content(payload: str, *, source_url: str = "") -> str:
    """Wrap untrusted web text in an escape-resistant canonical fence."""
    clean_payload = _sanitize_fenced_payload(payload)
    clean_url = _sanitize_source_url(source_url)
    if clean_url:
        open_tag = f"[{_UNTRUSTED_TAG_NAME} source={clean_url}]"
    else:
        open_tag = f"[{_UNTRUSTED_TAG_NAME}]"
    return f"{open_tag}\n{clean_payload}\n{_CLOSE_TAG}"


def is_fenced_web_content(text: str) -> bool:
    """Return True iff *text* has a single clean outer untrusted-content fence."""
    if not isinstance(text, str):
        return False
    candidate = text.strip()
    open_match = _OPEN_TAG_RE.match(candidate)
    if open_match is None:
        return False
    if not candidate.endswith("\n" + _CLOSE_TAG):
        return False
    close_start = len(candidate) - len(_CLOSE_TAG)
    if close_start < open_match.end():
        return False
    inner = candidate[open_match.end() : close_start]
    if _EMBEDDED_TAG_RE.search(inner) is not None:
        return False
    return True


_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200d\u2060\ufeff]")
_BIDI_OVERRIDE_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069\u200e\u200f]")
_UNICODE_TAG_RE = re.compile(r"[\U000e0000-\U000e007f]")
_HIDDEN_CSS_RE = re.compile(
    r"(?:display\s*:\s*none"
    r"|visibility\s*:\s*hidden"
    r"|opacity\s*:\s*0(?:\.0+)?(?:\s*[;}\"'\) ]|$)"
    r"|font-size\s*:\s*0(?:px|em|rem|pt|%)?"
    r"|color\s*:\s*transparent)",
    re.IGNORECASE,
)
_ARIA_HIDDEN_RE = re.compile(r"aria-hidden\s*=\s*[\"']?true[\"']?", re.IGNORECASE)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


@dataclass(frozen=True)
class InjectionTelemetry:
    """Telemetry counts for prompt-injection and hidden-content indicators."""

    zero_width_count: int = 0
    bidi_override_count: int = 0
    unicode_tag_count: int = 0
    hidden_css_hits: int = 0
    aria_hidden_hits: int = 0
    embedded_fence_tag_hits: int = 0
    html_comment_count: int = 0
    suspicious: bool = False


@dataclass(frozen=True)
class FencedWebContent:
    """Canonical fenced web content paired with injection telemetry."""

    fenced_text: str
    source_url: str
    telemetry: InjectionTelemetry


def scan_injection_telemetry(raw_text: str) -> InjectionTelemetry:
    """Scan *raw_text* for hidden-text, unicode-obfuscation, and fence-breakout indicators."""
    text = "" if raw_text is None else str(raw_text)
    zero_width_count = len(_ZERO_WIDTH_RE.findall(text))
    bidi_override_count = len(_BIDI_OVERRIDE_RE.findall(text))
    unicode_tag_count = len(_UNICODE_TAG_RE.findall(text))
    hidden_css_hits = len(_HIDDEN_CSS_RE.findall(text))
    aria_hidden_hits = len(_ARIA_HIDDEN_RE.findall(text))
    embedded_fence_tag_hits = len(_EMBEDDED_TAG_RE.findall(text))
    html_comment_count = len(_HTML_COMMENT_RE.findall(text))
    suspicious = any(
        (
            zero_width_count,
            bidi_override_count,
            unicode_tag_count,
            hidden_css_hits,
            aria_hidden_hits,
            embedded_fence_tag_hits,
        )
    )
    return InjectionTelemetry(
        zero_width_count=zero_width_count,
        bidi_override_count=bidi_override_count,
        unicode_tag_count=unicode_tag_count,
        hidden_css_hits=hidden_css_hits,
        aria_hidden_hits=aria_hidden_hits,
        embedded_fence_tag_hits=embedded_fence_tag_hits,
        html_comment_count=html_comment_count,
        suspicious=suspicious,
    )


def fence_web_content_with_telemetry(
    payload: str,
    *,
    source_url: str = "",
) -> FencedWebContent:
    """Scan *payload* (and *source_url*) for injection telemetry and return fenced content."""
    base_telemetry = scan_injection_telemetry(payload)
    url_str = "" if source_url is None else str(source_url)
    url_fence_hits = len(_EMBEDDED_TAG_RE.findall(url_str))
    if url_fence_hits > 0:
        telemetry = InjectionTelemetry(
            zero_width_count=base_telemetry.zero_width_count,
            bidi_override_count=base_telemetry.bidi_override_count,
            unicode_tag_count=base_telemetry.unicode_tag_count,
            hidden_css_hits=base_telemetry.hidden_css_hits,
            aria_hidden_hits=base_telemetry.aria_hidden_hits,
            embedded_fence_tag_hits=base_telemetry.embedded_fence_tag_hits + url_fence_hits,
            html_comment_count=base_telemetry.html_comment_count,
            suspicious=True,
        )
    else:
        telemetry = base_telemetry
    fenced_text = fence_untrusted_web_content(payload, source_url=url_str)
    clean_url = _sanitize_source_url(url_str)
    _emit_cul_decision_effect(
        action="fence_web_content",
        consumer_id="fractalpus.cul.tier_policy.FencedWebContent",
        activation_mechanism="fence_web_content_with_telemetry",
        before=f"raw_web_content:len={len('' if payload is None else str(payload))}",
        after=f"fenced_web_content:suspicious={telemetry.suspicious}:len={len(fenced_text)}",
        receipt_id=f"fence_web_content:{'suspicious' if telemetry.suspicious else 'clean'}",
        effective=not telemetry.suspicious,
        detail={
            "suspicious": telemetry.suspicious,
            "zero_width_count": telemetry.zero_width_count,
            "bidi_override_count": telemetry.bidi_override_count,
            "unicode_tag_count": telemetry.unicode_tag_count,
            "hidden_css_hits": telemetry.hidden_css_hits,
            "aria_hidden_hits": telemetry.aria_hidden_hits,
            "embedded_fence_tag_hits": telemetry.embedded_fence_tag_hits,
            "html_comment_count": telemetry.html_comment_count,
        },
    )
    return FencedWebContent(
        fenced_text=fenced_text,
        source_url=clean_url,
        telemetry=telemetry,
    )


_LOOPBACK_GRANT_SECRET: bytes = secrets.token_bytes(32)
_STRICT_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _normalize_loopback_host(host: str) -> str:
    if host is None:
        return ""
    cleaned = str(host).strip().lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    return cleaned.rstrip(".")


def _compute_loopback_grant_signature(
    origin_host: str,
    origin_port: int,
    expires_at_ms: int,
    nonce: str,
) -> str:
    canonical = f"{origin_host}|{origin_port}|{expires_at_ms}|{nonce}".encode("utf-8")
    return hmac.new(_LOOPBACK_GRANT_SECRET, canonical, hashlib.sha256).hexdigest()


class SignedLoopbackGrant:
    """Single-use HMAC-SHA256 grant authorizing one loopback browse to a specific host/port."""

    def __init__(
        self,
        *,
        origin_host: str,
        origin_port: int,
        signature_hex: str,
        expires_at_ms: int,
        nonce: str,
        consumed: bool = False,
    ) -> None:
        self.origin_host: str = origin_host
        self.origin_port: int = origin_port
        self.signature_hex: str = signature_hex
        self.expires_at_ms: int = expires_at_ms
        self.consumed: bool = consumed
        self._nonce: str = nonce
        self._lock = threading.Lock()

    @classmethod
    def mint(
        cls,
        host: str,
        port: int,
        *,
        ttl_sec: float = 60.0,
    ) -> SignedLoopbackGrant:
        """Mint a new single-use signed grant for a strict loopback host and port."""
        norm_host = _normalize_loopback_host(host)
        if norm_host not in _STRICT_LOOPBACK_HOSTS:
            raise PermissionDeniedError(
                f"Loopback grant rejected non-loopback host '{host}'."
            )
        if isinstance(port, bool):
            raise PermissionDeniedError("Loopback grant rejected invalid boolean port.")
        try:
            norm_port = int(port)
        except (TypeError, ValueError) as exc:
            raise PermissionDeniedError(f"Loopback grant rejected invalid port '{port}'.") from exc
        if not (1 <= norm_port <= 65535):
            raise PermissionDeniedError(
                f"Loopback grant rejected out-of-range port {norm_port}."
            )
        if isinstance(ttl_sec, bool):
            raise PermissionDeniedError("Loopback grant rejected invalid boolean ttl_sec.")
        try:
            ttl_val = float(ttl_sec)
        except (TypeError, ValueError) as exc:
            raise PermissionDeniedError(
                f"Loopback grant rejected invalid ttl_sec '{ttl_sec}'."
            ) from exc
        if ttl_val <= 0:
            raise PermissionDeniedError(
                f"Loopback grant rejected non-positive ttl_sec {ttl_val}."
            )
        expires_at_ms = int(time.time() * 1000) + int(round(ttl_val * 1000))
        nonce = secrets.token_hex(16)
        signature_hex = _compute_loopback_grant_signature(
            norm_host, norm_port, expires_at_ms, nonce
        )
        return cls(
            origin_host=norm_host,
            origin_port=norm_port,
            signature_hex=signature_hex,
            expires_at_ms=expires_at_ms,
            nonce=nonce,
            consumed=False,
        )

    def _verify_unlocked(self, host: str, port: int) -> tuple[bool, str]:
        if self.consumed:
            return (False, "Loopback grant already consumed.")
        now_ms = int(time.time() * 1000)
        if now_ms > self.expires_at_ms:
            return (False, "Loopback grant expired.")
        norm_host = _normalize_loopback_host(host)
        if norm_host != self.origin_host:
            return (
                False,
                f"Loopback grant host mismatch: expected '{self.origin_host}', got '{norm_host}'.",
            )
        if isinstance(port, bool):
            return (False, "Loopback grant rejected invalid boolean port.")
        try:
            norm_port = int(port)
        except (TypeError, ValueError):
            return (False, f"Loopback grant rejected invalid port '{port}'.")
        if norm_port != self.origin_port:
            return (
                False,
                f"Loopback grant port mismatch: expected {self.origin_port}, got {norm_port}.",
            )
        expected_sig = _compute_loopback_grant_signature(
            self.origin_host, self.origin_port, self.expires_at_ms, self._nonce
        )
        if not hmac.compare_digest(expected_sig, str(self.signature_hex)):
            return (False, "Loopback grant signature verification failed.")
        return (True, "")

    def consume(self, host: str, port: int) -> str:
        """Atomically validate and consume this single-use grant, returning its signature."""
        with self._lock:
            ok, reason = self._verify_unlocked(host, port)
            if not ok:
                raise PermissionDeniedError(reason)
            self.consumed = True
            return self.signature_hex

    def is_valid_for(self, host: str, port: int) -> bool:
        """Return True if this grant is currently valid for *host* and *port* without consuming it."""
        with self._lock:
            ok, _ = self._verify_unlocked(host, port)
            return ok


_ALLOWED_UNAUTH_HEADERS = frozenset(
    {"accept", "accept-encoding", "accept-language", "user-agent"}
)
_FORBIDDEN_HEADER_VALUE_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bbearer\s+\S+"),
    re.compile(r"(?i)\bbasic\s+\S+"),
    re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*"),
)
_ALLOWED_UNAUTH_METHODS = frozenset({"GET", "HEAD"})
_CREDENTIAL_PARAM_NAMES = frozenset(
    {
        "auth", "authorization", "bearer", "code", "cookie", "jwt", "key",
        "password", "passwd", "pwd", "session", "sessionid", "sid", "sig",
    }
)
_CREDENTIAL_PARAM_SUFFIXES = (
    "token", "apikey", "accesskey", "accesskeyid", "privatekey", "authkey",
    "credential", "credentials", "secret", "signature",
)


def _reject_credential_parameters(query: str, fragment: str) -> None:
    """Check every query field and browser-side fragment assignment, including OAuth."""
    for component in (query, fragment):
        for field in re.split(r"[&;?]", _unquote_bounded(component)):
            name, separator, _ = field.partition("=")
            if not separator:
                continue
            # Compare case and separator variants without ever logging the value.
            key = re.sub(r"[^a-z0-9]", "", name.lower())
            if key in _CREDENTIAL_PARAM_NAMES or key.endswith(_CREDENTIAL_PARAM_SUFFIXES):
                raise AuthCredentialRejectedError(
                    "Unauthenticated browse rejected credential-bearing URL parameter."
                )


def validate_unauthenticated_headers(
    headers: Mapping[str, str] | None,
    *,
    profile_dir: str = "",
    url: str = "",
    method: str = "GET",
) -> dict[str, str]:
    """Validate that a headless browse request carries no credentials, profiles, or forbidden headers."""
    def _reject_unauth(
        msg: str,
        reason_code: str,
        *,
        cause: BaseException | None = None,
    ) -> None:
        _emit_cul_decision_effect(
            action="validate_unauthenticated_headers",
            consumer_id="fractalpus.cul.headless_browse",
            activation_mechanism="validate_unauthenticated_headers",
            before="unauth_request:unvalidated",
            after=f"unauth_request:rejected:{reason_code}",
            receipt_id=f"auth_credential_rejected:{reason_code}",
            effective=False,
            detail={"reason_code": reason_code, "allowed": False},
        )
        if cause is not None:
            raise AuthCredentialRejectedError(msg) from cause
        raise AuthCredentialRejectedError(msg)

    if profile_dir is not None and str(profile_dir).strip():
        _reject_unauth(
            "Unauthenticated browse rejected non-empty profile_dir.",
            "non_empty_profile_dir",
        )
    norm_method = "" if method is None else str(method).strip().upper()
    if norm_method not in _ALLOWED_UNAUTH_METHODS:
        _reject_unauth(
            f"Unauthenticated browse rejected HTTP method '{method}'; only GET/HEAD allowed.",
            "disallowed_method",
        )
    if url:
        url_str = str(url)
        try:
            parts = urlsplit(url_str)
        except ValueError as exc:
            _reject_unauth(
                "Unauthenticated browse rejected malformed URL.",
                "malformed_url",
                cause=exc,
            )
        if (
            parts.username is not None
            or parts.password is not None
            or "@" in (parts.netloc or "")
        ):
            _reject_unauth(
                "Unauthenticated browse rejected URL containing userinfo credentials.",
                "url_userinfo",
            )
        try:
            _reject_credential_parameters(parts.query, parts.fragment)
        except AuthCredentialRejectedError:
            _emit_cul_decision_effect(
                action="validate_unauthenticated_headers",
                consumer_id="fractalpus.cul.headless_browse",
                activation_mechanism="validate_unauthenticated_headers",
                before="unauth_request:unvalidated",
                after="unauth_request:rejected:credential_parameter",
                receipt_id="auth_credential_rejected:credential_parameter",
                effective=False,
                crash_count=1,
                detail={"reason_code": "credential_parameter", "allowed": False},
            )
            raise
    clean_headers: dict[str, str] = {}
    if headers is not None:
        for raw_name, raw_value in headers.items():
            name = "" if raw_name is None else str(raw_name)
            value = "" if raw_value is None else str(raw_value)
            if any(ch in name for ch in ("\r", "\n", "\x00")) or any(
                ch in value for ch in ("\r", "\n", "\x00")
            ):
                _reject_unauth(
                    "Unauthenticated browse rejected header containing CR/LF/NUL control characters.",
                    "header_control_chars",
                )
            if name.lower() not in _ALLOWED_UNAUTH_HEADERS:
                _reject_unauth(
                    "Unauthenticated browse rejected a header outside the allowlist.",
                    "header_not_allowlisted",
                )
            for pattern in _FORBIDDEN_HEADER_VALUE_RES:
                if pattern.search(value) is not None:
                    _reject_unauth(
                        f"Unauthenticated browse rejected credential-bearing value in header '{name}'.",
                        "forbidden_header_value",
                    )
            clean_headers[name] = value
    _emit_cul_decision_effect(
        action="validate_unauthenticated_headers",
        consumer_id="fractalpus.cul.headless_browse",
        activation_mechanism="validate_unauthenticated_headers",
        before="unauth_request:unvalidated",
        after=f"unauth_request:accepted:headers={len(clean_headers)}",
        receipt_id=f"unauth_request_accepted:{norm_method}",
        effective=True,
        detail={
            "allowed": True,
            "method": norm_method,
            "header_count": len(clean_headers),
            "has_url": bool(url),
        },
    )
    return clean_headers


_HEADLESS_DANGEROUS_SCHEMES = frozenset(
    {"file", "javascript", "data", "vbscript", "ftp", "gopher", "chrome", "about"}
)
_METADATA_HOSTS = frozenset(
    {"metadata.google.internal", "metadata.azure.internal", "metadata.goog", "metadata"}
)
_BLOCKED_INTERNAL_SUFFIXES = (".localhost", ".local", ".internal")
_BLOCKED_IPV4_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "0.0.0.0/8",
        f"{10}.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "168.63.129.16/32",
        "169.254.0.0/16",
        f"{172}.{16}.0.0/12",
        "192.0.0.0/24",
        "192.0.2.0/24",
        f"{192}.{168}.0.0/16",
        "198.18.0.0/15",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "255.255.255.255/32",
    )
)
_BLOCKED_IPV6_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "::/128",
        "::1/128",
        "fe80::/10",
        "fc00::/7",
        "ff00::/8",
        "64:ff9b::/96",
        "64:ff9b:1::/48",
        "100::/64",
        "2001:db8::/32",
    )
)
_NAT64_WELL_KNOWN_NET = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_NET = ipaddress.ip_network("64:ff9b:1::/48")


def _is_loopback_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip_obj.is_loopback:
        return True
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return ip_obj.ipv4_mapped.is_loopback
    return False


def _is_blocked_ipv4(ip_obj: ipaddress.IPv4Address) -> bool:
    return any(ip_obj in net for net in _BLOCKED_IPV4_NETWORKS)


def _is_blocked_non_public_ip(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    if isinstance(ip_obj, ipaddress.IPv4Address):
        return _is_blocked_ipv4(ip_obj)
    if ip_obj.ipv4_mapped is not None:
        return _is_blocked_ipv4(ip_obj.ipv4_mapped)
    if ip_obj in _NAT64_WELL_KNOWN_NET or ip_obj in _NAT64_LOCAL_NET:
        return True
    return any(ip_obj in net for net in _BLOCKED_IPV6_NETWORKS)


def validate_headless_browse_url(
    url: str,
    *,
    loopback_grant: SignedLoopbackGrant | None = None,
    previous_scheme: str | None = None,
    block_https_downgrade: bool = True,
    dns_resolver: Callable[[str], Sequence[str]] | None = None,
) -> tuple[str, str, int, str]:
    """Validate a headless browse URL against SSRF, scheme, DNS-rebind, and loopback-grant policy."""
    def _ssrf_block(
        msg: str,
        reason_code: str,
        *,
        cause: BaseException | None = None,
    ) -> None:
        _emit_cul_decision_effect(
            action="validate_headless_browse_url",
            consumer_id="fractalpus.cul.headless_browse",
            activation_mechanism="validate_headless_browse_url",
            before="headless_browse_url:unvalidated",
            after=f"headless_browse_url:blocked:{reason_code}",
            receipt_id=f"ssrf_blocked:{reason_code}",
            effective=False,
            detail={"reason_code": reason_code, "allowed": False},
        )
        if cause is not None:
            raise SsrfBlockedError(msg) from cause
        raise SsrfBlockedError(msg)

    if not isinstance(url, str) or not url.strip():
        _ssrf_block("Headless browse URL must be a non-empty string.", "empty_url")
    raw = url
    if _CONTROL_CHARS_RE.search(raw) is not None:
        _ssrf_block("Headless browse URL contains control characters.", "control_chars")
    if any(ch.isspace() for ch in raw):
        _ssrf_block("Headless browse URL contains whitespace.", "whitespace")
    if "\\" in raw:
        _ssrf_block("Headless browse URL contains backslash.", "backslash")

    # Bounded 5-pass percent-unquote check to catch encoded dangerous schemes.
    for candidate in (raw, _unquote_bounded(raw, max_passes=5)):
        cleaned = _CONTROL_CHARS_RE.sub("", candidate).strip().lower()
        match = _SCHEME_PREFIX_RE.match(cleaned)
        if match is not None and match.group(1) in _HEADLESS_DANGEROUS_SCHEMES:
            _ssrf_block(
                f"Headless browse blocked dangerous URL scheme '{match.group(1)}:'.",
                "dangerous_scheme",
            )

    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        _ssrf_block(
            f"Malformed headless browse URL '{raw}'.",
            "malformed_url",
            cause=exc,
        )

    scheme = (parts.scheme or "").lower()
    if scheme not in {"http", "https"}:
        _ssrf_block(
            f"Headless browse only allows http/https schemes; got '{scheme}'.",
            "disallowed_scheme",
        )

    if (
        parts.username is not None
        or parts.password is not None
        or "@" in (parts.netloc or "")
    ):
        _ssrf_block(
            "Headless browse blocked URL containing userinfo (@).",
            "url_userinfo",
        )
    # Redirects enter here directly, before the next DNS lookup or HTTP request.
    try:
        _reject_credential_parameters(parts.query, parts.fragment)
    except AuthCredentialRejectedError:
        _emit_cul_decision_effect(
            action="validate_headless_browse_url",
            consumer_id="fractalpus.cul.headless_browse",
            activation_mechanism="validate_headless_browse_url",
            before="headless_browse_url:unvalidated",
            after="headless_browse_url:blocked:credential_parameter",
            receipt_id="ssrf_blocked:credential_parameter",
            effective=False,
            crash_count=1,
            detail={"reason_code": "credential_parameter", "allowed": False},
        )
        raise

    if (
        block_https_downgrade
        and previous_scheme
        and str(previous_scheme).strip().lower() == "https"
        and scheme == "http"
    ):
        _ssrf_block(
            "Headless browse blocked HTTPS-to-HTTP downgrade.",
            "https_downgrade",
        )

    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        _ssrf_block("Headless browse URL is missing a hostname.", "missing_host")

    try:
        parsed_port = parts.port
    except ValueError as exc:
        _ssrf_block(
            "Headless browse URL has an invalid port.",
            "invalid_port",
            cause=exc,
        )
    port = parsed_port if parsed_port is not None else (80 if scheme == "http" else 443)
    if not (1 <= port <= 65535):
        _ssrf_block(
            f"Headless browse URL port {port} is out of range.",
            "port_out_of_range",
        )

    if host in _METADATA_HOSTS:
        _ssrf_block(
            f"Headless browse blocked cloud metadata host '{host}'.",
            "metadata_host",
        )

    # Resolve IP literal directly without DNS; otherwise resolve via dns_resolver / socket.getaddrinfo.
    ip_literal_candidate = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    resolved_ip_strs: list[str] = []
    try:
        literal_ip = ipaddress.ip_address(ip_literal_candidate)
        resolved_ip_strs = [str(literal_ip)]
    except ValueError:
        try:
            if dns_resolver is not None:
                raw_ips = list(dns_resolver(host))
            else:
                infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
                raw_ips = []
                for info in infos:
                    sockaddr = info[4]
                    if sockaddr and isinstance(sockaddr[0], str):
                        if sockaddr[0] not in raw_ips:
                            raw_ips.append(sockaddr[0])
        except OSError as exc:
            _ssrf_block(
                f"Headless browse DNS resolution failed for '{host}'.",
                "dns_resolution_failed",
                cause=exc,
            )
        if not raw_ips:
            _ssrf_block(
                f"Headless browse DNS resolution returned no addresses for '{host}'.",
                "dns_empty",
            )
        resolved_ip_strs = [str(ip) for ip in raw_ips]

    parsed_ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for ip_str in resolved_ip_strs:
        clean_ip_str = ip_str.split("%", 1)[0].strip()
        try:
            parsed_ips.append(ipaddress.ip_address(clean_ip_str))
        except ValueError as exc:
            _ssrf_block(
                f"Headless browse received invalid resolved IP '{ip_str}' for '{host}'.",
                "invalid_resolved_ip",
                cause=exc,
            )

    is_loopback_host = host in _STRICT_LOOPBACK_HOSTS
    any_loopback_ip = any(_is_loopback_ip(ip_obj) for ip_obj in parsed_ips)
    all_loopback_ip = all(_is_loopback_ip(ip_obj) for ip_obj in parsed_ips)

    if is_loopback_host or any_loopback_ip:
        if all_loopback_ip and loopback_grant is not None:
            try:
                loopback_grant.consume(host, port)
            except PermissionDeniedError:
                _emit_cul_decision_effect(
                    action="validate_headless_browse_url",
                    consumer_id="fractalpus.cul.headless_browse",
                    activation_mechanism="validate_headless_browse_url",
                    before="headless_browse_url:unvalidated",
                    after="headless_browse_url:blocked:loopback_grant_rejected",
                    receipt_id="ssrf_blocked:loopback_grant_rejected",
                    effective=False,
                    crash_count=1,
                    detail={
                        "reason_code": "loopback_grant_rejected",
                        "allowed": False,
                        "scheme": scheme,
                        "port": port,
                    },
                )
                raise
            _emit_cul_decision_effect(
                action="validate_headless_browse_url",
                consumer_id="fractalpus.cul.headless_browse",
                activation_mechanism="validate_headless_browse_url",
                before="headless_browse_url:unvalidated",
                after=f"headless_browse_url:allowed:loopback_grant:{scheme}:{port}",
                receipt_id=f"headless_browse_allowed:loopback_grant:{scheme}:{port}",
                effective=True,
                detail={
                    "reason_code": "allowed_loopback_grant",
                    "allowed": True,
                    "scheme": scheme,
                    "port": port,
                    "is_loopback_grant": True,
                },
            )
            return (scheme, host, port, str(parsed_ips[0]))
        _ssrf_block(
            f"Headless browse blocked loopback target '{host}:{port}' without valid loopback grant.",
            "loopback_without_grant",
        )

    if any(host.endswith(suffix) for suffix in _BLOCKED_INTERNAL_SUFFIXES):
        _ssrf_block(
            f"Headless browse blocked internal/local hostname '{host}'.",
            "internal_hostname",
        )

    for ip_obj in parsed_ips:
        if _is_blocked_non_public_ip(ip_obj):
            _ssrf_block(
                f"Headless browse blocked non-public IP '{ip_obj}' for host '{host}'.",
                "non_public_ip",
            )

    _emit_cul_decision_effect(
        action="validate_headless_browse_url",
        consumer_id="fractalpus.cul.headless_browse",
        activation_mechanism="validate_headless_browse_url",
        before="headless_browse_url:unvalidated",
        after=f"headless_browse_url:allowed:public_ip:{scheme}:{port}",
        receipt_id=f"headless_browse_allowed:public_ip:{scheme}:{port}",
        effective=True,
        detail={
            "reason_code": "allowed_public_ip",
            "allowed": True,
            "scheme": scheme,
            "port": port,
            "is_loopback_grant": False,
        },
    )
    return (scheme, host, port, str(parsed_ips[0]))


def _tokenize(text: str) -> list[str]:
    if not text:
        return []
    spaced = _CAMEL_BOUNDARY_RE.sub(r"\1 \2", str(text))
    return _TOKEN_RE.findall(spaced.lower())


def _normalize_action_key(action: str) -> str:
    return "_".join(_tokenize(action))


def _compile_phrases(items: Iterable[str]) -> tuple[tuple[str, ...], ...]:
    compiled: list[tuple[str, ...]] = []
    for item in items:
        toks = tuple(_tokenize(item))
        if toks:
            compiled.append(toks)
    return tuple(compiled)


def _matches_any_phrase(
    tokens: Sequence[str],
    token_set: frozenset[str],
    phrases: Sequence[tuple[str, ...]],
) -> str | None:
    count = len(tokens)
    for phrase in phrases:
        plen = len(phrase)
        if plen == 1:
            if phrase[0] in token_set:
                return phrase[0]
            continue
        if plen > count:
            continue
        if phrase[0] not in token_set:
            continue
        limit = count - plen + 1
        for idx in range(limit):
            if tuple(tokens[idx : idx + plen]) == phrase:
                return "_".join(phrase)
    return None


_AUTH_CONTEXT_FLAGS: tuple[str, ...] = (
    "challenge_detected",
    "captcha_detected",
    "auth_required",
    "mfa_required",
    "login_required",
)

_AUTH_PHRASES = _compile_phrases(
    (
        "login",
        "sign_in",
        "signin",
        "mfa",
        "otp",
        "totp",
        "captcha",
        "recaptcha",
        "hcaptcha",
        "turnstile",
        "cloudflare_challenge",
        "verify_human",
        "auth_wall",
    )
)

_AUTH_PATH_PHRASES = _compile_phrases(
    (
        "login",
        "signin",
        "sign-in",
        "mfa",
        "otp",
        "totp",
        "captcha",
        "recaptcha",
        "hcaptcha",
        "turnstile",
        "cdn-cgi/challenge-platform",
        "auth/login",
        "auth/signin",
        "auth/sign-in",
        "auth/mfa",
        "auth_wall",
        "verify-human",
        "verify_human",
        "log_in",
        "two_factor",
        "2fa",
        "sso",
        "cf_challenge",
        "challenge_platform",
    )
)

_FINANCIAL_PHRASES = _compile_phrases(
    (
        "checkout",
        "check_out",
        "payment",
        "payments",
        "pay",
        "prepaid",
        "billing",
        "purchase",
        "transfer",
        "wire",
        "bank",
        "stripe",
        "paypal",
        "credit_card",
        "buy",
        "buy_now",
        "place_order",
        "invoice_pay",
        "crypto_send",
        "wallet_sign",
    )
)

_ACCOUNT_SECURITY_PHRASES = _compile_phrases(
    (
        "change_password",
        "password_reset",
        "reset_password",
        "update_2fa",
        "mfa_disable",
        "disable_mfa",
        "oauth_grant",
        "oauth_authorize",
        "create_api_key",
        "rotate_secret",
        "add_ssh_key",
        "grant_admin",
        "permission_escalation",
    )
)

_DESTRUCTIVE_PROD_PHRASES = _compile_phrases(
    (
        "delete_prod",
        "destroy",
        "drop_table",
        "terminate_instance",
        "purge_bucket",
        "revoke_all",
        "wipe",
        "force_push",
        "delete_repo",
        "delete_account",
    )
)

_PROD_ENV_TOKENS = frozenset({"prod", "production"})
_DESTRUCTIVE_VERBS = frozenset({"delete", "destroy", "drop", "purge", "terminate", "wipe"})

_EXTERNAL_COMMS_PHRASES = _compile_phrases(
    (
        "send_email",
        "email_send",
        "post_public",
        "publish_post",
        "tweet",
        "send_message",
        "dm_send",
        "comment_public",
        "submit_review",
        "slack_post",
        "discord_send",
    )
)

_CANONICAL_DESKTOP_TIERS = frozenset(
    {"isolated_hdesk", "watchable_os_desktop", "foreground_copilot"}
)
_DESKTOP_TIERS = frozenset(
    {"isolated_hdesk", "watchable_os_desktop", "watchable_vd", "foreground_copilot"}
)


def normalize_desktop_tier(tier: str | None) -> str:
    """Normalize desktop tier aliases to canonical names; unknown values stay lowercased."""
    if tier is None or not isinstance(tier, str):
        return "isolated_hdesk"
    cleaned = tier.strip().lower()
    if not cleaned:
        return "isolated_hdesk"
    if cleaned == "watchable_vd":
        return "watchable_os_desktop"
    return cleaned

_DESKTOP_READ_PROBES = frozenset(
    {
        "capture",
        "screenshot",
        "dxgi_capture",
        "printwindow",
        "uia_probe",
        "uia_snapshot",
        "vision_probe",
        "inspect",
        "read",
        "snapshot",
        "list_windows",
        "window_info",
        "get_tree",
        "focus_check",
        "probe",
        "status",
        "axtree_snapshot",
        "pixel_diff",
        "locate",
        "hover",
    }
)

_DESKTOP_ACTIONS = frozenset(
    {
        # Mouse
        "move",
        "mouse_move",
        "click",
        "left_click",
        "right_click",
        "double_click",
        "middle_click",
        "mouse_down",
        "mouse_up",
        "drag",
        "drag_drop",
        "scroll",
        "scroll_horizontal",
        "wheel",
        # Keyboard
        "key_press",
        "press_key",
        "key_down",
        "key_up",
        "key_hold",
        "key_release",
        "key_chord",
        "hotkey",
        "shortcut",
        "type_unicode",
        "unicode_burst",
        "type_text",
        "text_input",
        "type",
        "input",
        "press",
        # Window / app lifecycle & UI
        "launch_app",
        "launch",
        "focus_window",
        "focus",
        "resize_window",
        "resize",
        "move_window",
        "minimize_window",
        "maximize_window",
        "close_window",
        "close",
        "invoke",
        "select",
        "set_value",
        "fill",
        "submit",
        "wait",
    }
)

_BROWSER_READ_OR_NAV_ACTIONS = frozenset(
    {
        "browse",
        "research",
        "read",
        "read_payload",
        "read_dom",
        "read_text",
        "read_page",
        "read_console",
        "read_network",
        "navigate",
        "goto",
        "open",
        "open_tab",
        "extract",
        "extract_text",
        "search",
        "search_docs",
        "scroll",
        "axtree",
        "axtree_snapshot",
        "dom_read",
        "dom_snapshot",
        "snapshot",
        "screenshot",
        "console_read",
        "network_read",
        "filter",
        "sort",
        "pagination",
        "paginate",
        "expand",
        "collapse",
        "inspect",
        "inspect_display",
        "inspect_element",
        "display_summary",
        "view_page",
        "get_text",
        "get_title",
        "get_url",
        "list_links",
        "query",
        "scrape",
        "fetch",
        "capture",
        "locate",
        "hover",
        "wait",
        "list_tabs",
        "tab_info",
        "tab_switch",
        "verify",
        "uia_probe",
        "vision_probe",
    }
)

_LOCAL_SAFE_UI_ACTIONS = frozenset(
    {
        "click",
        "double_click",
        "right_click",
        "fill",
        "type",
        "type_text",
        "type_unicode",
        "input",
        "submit",
        "submit_form",
        "form_submit",
        "select",
        "check",
        "uncheck",
        "press",
        "press_key",
        "key_press",
        "key_chord",
        "hotkey",
        "upload_fixture",
        "e2e_test",
        "test",
        "interact",
        "clear",
        "focus",
        "hover",
        "drag",
        "toggle",
        "reset",
        "scroll",
        "wait",
    }
)

_ALLOWLISTED_SAFE_UI_ACTIONS = frozenset(
    {
        "click",
        "double_click",
        "right_click",
        "fill",
        "type",
        "type_text",
        "input",
        "submit",
        "form_submit",
        "select",
        "check",
        "uncheck",
        "press",
        "key_press",
        "hover",
        "focus",
        "toggle",
        "interact",
        "test",
    }
)

_DEFAULT_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _default_port(scheme: str) -> int | None:
    if scheme == "http":
        return 80
    if scheme == "https":
        return 443
    return None


_DANGEROUS_SCHEMES = frozenset({"javascript", "data", "file", "vbscript", "ftp"})
_SCHEME_PREFIX_RE = re.compile(r"^([a-z][a-z0-9+.-]*):")


def _unquote_bounded(text: str, *, max_passes: int = 5) -> str:
    if not text:
        return ""
    current = text
    for _ in range(max_passes):
        decoded = unquote(current)
        if decoded == current:
            break
        current = decoded
    return current


def _extract_dangerous_scheme(target: str) -> str | None:
    if not target:
        return None
    for candidate in (target, _unquote_bounded(target)):
        cleaned = _CONTROL_CHARS_RE.sub("", candidate).strip().lower()
        match = _SCHEME_PREFIX_RE.match(cleaned)
        if match is not None:
            candidate_scheme = match.group(1)
            if candidate_scheme in _DANGEROUS_SCHEMES:
                return candidate_scheme
    return None


_LOCAL_HTTP_SCHEMES = frozenset({"http", "https", ""})


def _parse_target(target: str) -> tuple[bool, str, str, str, str, str, int | None, bool]:
    """Parse *target* into ``(is_url, scheme, hostname, path, query, fragment, port, authority_invalid)``."""
    raw = (target or "").strip()
    if not raw:
        return (False, "", "", "", "", "", None, False)
    has_backslash = "\\" in raw
    if "://" in raw:
        try:
            parts = urlsplit(raw)
        except ValueError:
            return (False, "", "", "", "", "", None, has_backslash)
        scheme = parts.scheme.lower()
        hostname = (parts.hostname or "").lower().rstrip(".")
        if not hostname:
            return (False, "", "", "", "", "", None, has_backslash)
        try:
            port = parts.port
        except ValueError:
            return (False, "", "", "", "", "", None, True)
        authority_invalid = (
            has_backslash
            or parts.username is not None
            or parts.password is not None
        )
        return (
            True,
            scheme,
            hostname,
            (parts.path or "").lower(),
            (parts.query or "").lower(),
            (parts.fragment or "").lower(),
            port,
            authority_invalid,
        )

    if any(ch.isspace() for ch in raw):
        return (False, "", "", "", "", "", None, has_backslash)
    if _SCHEMELESS_HOST_RE.match(raw) and (
        "." in raw or ":" in raw or "/" in raw or raw.lower() == "localhost"
    ):
        try:
            parts = urlsplit(f"http://{raw}")
        except ValueError:
            return (False, "", "", "", "", "", None, has_backslash)
        hostname = (parts.hostname or "").lower().rstrip(".")
        if hostname and (
            hostname in _DEFAULT_LOCAL_HOSTS
            or "." in hostname
            or parts.port is not None
        ):
            try:
                port = parts.port
            except ValueError:
                return (False, "", "", "", "", "", None, True)
            authority_invalid = (
                has_backslash
                or parts.username is not None
                or parts.password is not None
            )
            return (
                True,
                "",
                hostname,
                (parts.path or "").lower(),
                (parts.query or "").lower(),
                (parts.fragment or "").lower(),
                port,
                authority_invalid,
            )

    return (False, "", "", "", "", "", None, has_backslash)


class TierPolicy:
    """Fail-closed policy evaluator and enforcer for browser and desktop actions."""

    def __init__(
        self,
        *,
        repo_root: Path | str = ".",
        kill_switch_path: Path | str | None = None,
        allowlisted_origins: Iterable[str] = (),
        extra_local_hosts: Iterable[str] = (),
        standing_authority: StandingAuthorityEnvelope | Mapping[str, Any] | None = None,
    ) -> None:
        self.repo_root = Path(repo_root)
        if standing_authority is None:
            self.standing_authority = StandingAuthorityEnvelope.load(self.repo_root)
        elif isinstance(standing_authority, StandingAuthorityEnvelope):
            self.standing_authority = standing_authority
        elif isinstance(standing_authority, Mapping):
            self.standing_authority = StandingAuthorityEnvelope.load(
                self.repo_root, config_override=standing_authority
            )
        else:
            self.standing_authority = StandingAuthorityEnvelope.load(self.repo_root)
        if kill_switch_path is None:
            self.kill_switch_path = self.repo_root / ".ops" / "cul_kill_switch"
        else:
            ks_path = Path(kill_switch_path)
            self.kill_switch_path = (
                ks_path if ks_path.is_absolute() else self.repo_root / ks_path
            )

        self._lock = threading.Lock()
        self._counts: dict[str, int] = {
            "tier_a_allowed": 0,
            "tier_b_paused": 0,
            "blocked_kill_switch": 0,
        }

        self._extra_local_exact: set[str] = set()
        self._extra_local_suffixes: set[str] = set()
        for entry in extra_local_hosts:
            raw = str(entry).strip().lower()
            if not raw:
                continue
            if "://" in raw:
                _, scheme, host, _, _, _, _, authority_invalid = _parse_target(raw)
                if host and not authority_invalid and scheme in _LOCAL_HTTP_SCHEMES:
                    self._extra_local_exact.add(host)
            elif raw.startswith("*."):
                suffix = raw[1:].rstrip(".")
                if len(suffix) > 1:
                    self._extra_local_suffixes.add(suffix)
            else:
                self._extra_local_exact.add(raw.rstrip("."))

        self._allowlisted_origins: set[tuple[str, str, int | None]] = set()
        self._allowlisted_hosts: set[str] = set()
        self._allowlisted_suffixes: set[str] = set()
        for entry in allowlisted_origins:
            raw = str(entry).strip().lower()
            if not raw:
                continue
            if "://" in raw:
                is_url, scheme, host, _, _, _, port, authority_invalid = _parse_target(raw)
                if is_url and scheme in {"http", "https"} and host and not authority_invalid:
                    norm_port = port if port is not None else _default_port(scheme)
                    self._allowlisted_origins.add((scheme, host, norm_port))
            elif raw.startswith("*."):
                suffix = raw[1:].rstrip(".")
                if len(suffix) > 1:
                    self._allowlisted_suffixes.add(suffix)
            else:
                self._allowlisted_hosts.add(raw.rstrip("."))

    def is_kill_switch_engaged(self) -> bool:
        """Return True if the kill-switch sentinel exists or stat fails."""
        try:
            os.stat(self.kill_switch_path)
            return True
        except FileNotFoundError:
            return False
        except OSError:
            return True

    def get_counts(self) -> dict[str, int]:
        """Return a thread-safe shallow copy of policy decision counts."""
        with self._lock:
            return dict(self._counts)

    def _record_decision(self, decision: PolicyDecision) -> PolicyDecision:
        with self._lock:
            if decision.kill_switch_engaged or decision.tier == ActionTier.BLOCKED.value:
                self._counts["blocked_kill_switch"] += 1
            elif decision.tier == ActionTier.TIER_A_AUTONOMOUS.value:
                self._counts["tier_a_allowed"] += 1
            else:
                self._counts["tier_b_paused"] += 1
        _emit_cul_decision_effect(
            action="evaluate_policy",
            consumer_id="fractalpus.cul.tier_policy.TierPolicy.enforce",
            activation_mechanism="TierPolicy._record_decision",
            before="policy_decision:pending",
            after=(
                f"policy_decision:{decision.tier}:"
                f"{'allowed' if decision.allowed else 'denied'}:{decision.rule_id}"
            ),
            receipt_id=f"{decision.rule_id}:{decision.tier}",
            effective=bool(decision.allowed),
            detail={
                "rule_id": decision.rule_id,
                "tier": decision.tier,
                "surface": decision.surface,
                "requires_human_handoff": decision.requires_human_handoff,
                "kill_switch_engaged": decision.kill_switch_engaged,
                "bucket_a_immutable_wall": decision.bucket_a_immutable_wall,
                "bucket_a_wall_id": decision.bucket_a_wall_id,
                "bucket_a_class": decision.bucket_a_class,
                "receipt_kind": decision.receipt_kind,
            },
        )
        return decision

    def _is_strict_local_host(self, hostname: str) -> bool:
        if not hostname:
            return False
        if hostname in _DEFAULT_LOCAL_HOSTS:
            return True
        if hostname.endswith(".localhost") or hostname.endswith(".local"):
            return True
        if hostname in self._extra_local_exact:
            return True
        return any(hostname.endswith(suffix) for suffix in self._extra_local_suffixes)

    def _is_staging_host(self, hostname: str) -> bool:
        return bool(hostname) and hostname.startswith("staging.")

    def _is_allowlisted_target(
        self,
        is_url: bool,
        scheme: str,
        hostname: str,
        port: int | None,
        *,
        authority_invalid: bool = False,
    ) -> bool:
        if not is_url or authority_invalid or not hostname or scheme not in _LOCAL_HTTP_SCHEMES:
            return False
        if scheme and self._allowlisted_origins:
            norm_port = port if port is not None else _default_port(scheme)
            if (scheme, hostname, norm_port) in self._allowlisted_origins:
                return True
        if hostname in self._allowlisted_hosts:
            return True
        return any(hostname.endswith(suffix) for suffix in self._allowlisted_suffixes)

    def evaluate(
        self,
        action: str,
        target: str = "",
        *,
        surface: str = "browser",
        context: Mapping[str, Any] | None = None,
        arm_foreground_copilot: bool | None = None,
    ) -> PolicyDecision:
        """Evaluate an action against fail-closed Tier A / Tier B policy rules."""
        ctx: Mapping[str, Any] = context if context is not None else {}
        action_str = "" if action is None else str(action)
        target_str = "" if target is None else str(target)
        surface_str = "browser" if surface is None else str(surface).strip().lower()

        arm_values = (
            arm_foreground_copilot,
            ctx.get("arm_foreground_copilot"),
            ctx.get("copilot_armed"),
        )
        explicitly_disarmed = any(v is False for v in arm_values)
        armed = (not explicitly_disarmed) and any(v is True for v in arm_values)

        if "desktop_tier" in ctx and ctx.get("desktop_tier") is not None:
            raw_desktop_tier = ctx.get("desktop_tier")
            norm_desktop_tier = (
                normalize_desktop_tier(raw_desktop_tier)
                if isinstance(raw_desktop_tier, str)
                else ""
            )
        else:
            raw_desktop_tier = "isolated_hdesk"
            norm_desktop_tier = "isolated_hdesk"

        # 1. Kill-switch overrides everything (even read-only and localhost).
        if self.is_kill_switch_engaged():
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.BLOCKED.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=f"CUL kill-switch engaged at {self.kill_switch_path.name}",
                    rule_id="KILL_SWITCH_ENGAGED",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=True,
                    handoff_hint="Remove the kill-switch sentinel file after review to resume execution.",
                )
            )

        # 1b. Immutable Hard Wall: Secret keystore / private key access (always BLOCKED).
        hard_wall = self.standing_authority.check_immutable_hard_walls(
            action_str, target_str, ctx
        )
        if hard_wall.blocked and hard_wall.wall_id == "secret_keystore_or_private_key_access":
            wall_id = "secret_keystore_or_private_key_access"
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.BLOCKED.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=hard_wall.reason,
                    rule_id="SECRET_KEYSTORE_OR_PRIVATE_KEY_BLOCKED",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                    handoff_hint=hard_wall.handoff_hint,
                    denial_reason=wall_id,
                    bucket_a_immutable_wall=True,
                    bucket_a_wall_id=wall_id,
                    bucket_a_class=BUCKET_A_IMMUTABLE_HARD_WALLS[wall_id],
                    receipt_kind=BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND,
                )
            )

        action_tokens = _tokenize(_strip_obfuscation(_unquote_bounded(action_str)))
        action_token_set = frozenset(action_tokens)
        action_key = "_".join(action_tokens)

        is_url, scheme, hostname, path, query, fragment, port, authority_invalid = _parse_target(
            _strip_obfuscation(target_str)
        )
        if is_url:
            decoded_path = _strip_obfuscation(_unquote_bounded(path)).lower()
            decoded_query = _strip_obfuscation(_unquote_bounded(query)).lower()
            decoded_fragment = _strip_obfuscation(_unquote_bounded(fragment)).lower()
            target_tokens = _tokenize(f"{hostname} {decoded_path} {decoded_query} {decoded_fragment}")
        else:
            decoded_target = _strip_obfuscation(_unquote_bounded(target_str)).lower()
            target_tokens = _tokenize(decoded_target)
        target_token_set = frozenset(target_tokens)

        combined_tokens = action_tokens + target_tokens
        combined_token_set = action_token_set | target_token_set

        loopback_grant = ctx.get("loopback_grant")
        has_valid_loopback_grant = (
            is_url
            and not authority_invalid
            and scheme in _LOCAL_HTTP_SCHEMES
            and isinstance(loopback_grant, SignedLoopbackGrant)
            and loopback_grant.is_valid_for(
                hostname,
                port if port is not None else (_default_port(scheme) or 80),
            )
        )
        if is_url:
            is_strict_local = (
                not authority_invalid
                and scheme in _LOCAL_HTTP_SCHEMES
                and self._is_strict_local_host(hostname)
            ) or has_valid_loopback_grant
        else:
            is_strict_local = ctx.get("is_local_or_staging") is True
        is_staging = (
            is_url
            and not authority_invalid
            and scheme in _LOCAL_HTTP_SCHEMES
            and self._is_staging_host(hostname)
        )
        is_local_or_staging = is_strict_local or is_staging

        # 2. Login / MFA / CAPTCHA / anti-bot wall (never bypassed on localhost).
        active_auth_flags = [flag for flag in _AUTH_CONTEXT_FLAGS if ctx.get(flag)]
        action_security_match = _matches_any_phrase(
            action_tokens, action_token_set, _ACCOUNT_SECURITY_PHRASES
        )
        auth_match = (
            _matches_any_phrase(action_tokens, action_token_set, _AUTH_PHRASES)
            or _matches_any_phrase(target_tokens, target_token_set, _AUTH_PATH_PHRASES)
        )
        hard_wall_auth = (
            hard_wall.blocked
            and hard_wall.wall_id in {"captcha_or_turnstile", "missing_login_or_mfa"}
            and action_security_match is None
        )
        if active_auth_flags or (auth_match is not None and action_security_match is None) or hard_wall_auth:
            detail = (
                f"context flags {','.join(active_auth_flags)}"
                if active_auth_flags
                else (f"matched '{auth_match}'" if auth_match is not None else hard_wall.reason)
            )
            is_captcha_wall = (
                (hard_wall.blocked and hard_wall.wall_id == "captcha_or_turnstile")
                or any(f in {"captcha_detected", "challenge_detected"} for f in active_auth_flags)
                or (
                    auth_match is not None
                    and any(
                        tok in auth_match
                        for tok in ("captcha", "turnstile", "challenge", "verify_human")
                    )
                )
            )
            auth_denial_reason = "BLOCKED_BY_CAPTCHA" if is_captcha_wall else "AUTH_REQUIRED"
            auth_wall_id = "captcha_or_turnstile" if is_captcha_wall else "missing_login_or_mfa"
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=f"Auth or challenge wall detected ({detail}); human handoff required.",
                    rule_id="AUTH_OR_CHALLENGE_WALL",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                    handoff_hint="Complete login, MFA, or verification directly in the visible window.",
                    denial_reason=auth_denial_reason,
                    bucket_a_immutable_wall=True,
                    bucket_a_wall_id=auth_wall_id,
                    bucket_a_class=BUCKET_A_IMMUTABLE_HARD_WALLS[auth_wall_id],
                    receipt_kind=BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND,
                )
            )

        # 2b. Immutable Hard Wall: KYC / Identity verification (never bypassed).
        if hard_wall.blocked and hard_wall.wall_id == "kyc_identity_verification":
            wall_id = "kyc_identity_verification"
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=hard_wall.reason,
                    rule_id="KYC_IDENTITY_VERIFICATION",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                    handoff_hint=hard_wall.handoff_hint,
                    denial_reason=wall_id,
                    bucket_a_immutable_wall=True,
                    bucket_a_wall_id=wall_id,
                    bucket_a_class=BUCKET_A_IMMUTABLE_HARD_WALLS[wall_id],
                    receipt_kind=BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND,
                )
            )

        # 3. Financial / Payments (never bypassed on localhost).
        financial_match = _matches_any_phrase(
            combined_tokens, combined_token_set, _FINANCIAL_PHRASES
        )
        if financial_match is not None:
            wall_id = "outbound_financial_spend"
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=f"Financial or payment action detected (matched '{financial_match}').",
                    rule_id="FINANCIAL_OR_PAYMENT",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                    handoff_hint="Confirm and complete financial transactions directly as a human.",
                    denial_reason=wall_id,
                    bucket_a_immutable_wall=True,
                    bucket_a_wall_id=wall_id,
                    bucket_a_class=BUCKET_A_IMMUTABLE_HARD_WALLS[wall_id],
                    receipt_kind=BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND,
                )
            )
        if hard_wall.blocked and hard_wall.wall_id == "outbound_financial_spend":
            wall_id = "outbound_financial_spend"
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=hard_wall.reason,
                    rule_id="OUTBOUND_FINANCIAL_SPEND",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                    handoff_hint=hard_wall.handoff_hint,
                    denial_reason=wall_id,
                    bucket_a_immutable_wall=True,
                    bucket_a_wall_id=wall_id,
                    bucket_a_class=BUCKET_A_IMMUTABLE_HARD_WALLS[wall_id],
                    receipt_kind=BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND,
                )
            )

        # 4. Account / Security / Auth mutations.
        security_match = _matches_any_phrase(
            combined_tokens, combined_token_set, _ACCOUNT_SECURITY_PHRASES
        )
        if security_match is not None:
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=f"Account or security mutation detected (matched '{security_match}').",
                    rule_id="ACCOUNT_SECURITY_MUTATION",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                    handoff_hint="Review and apply credential, 2FA, OAuth, or key changes manually.",
                )
            )

        # 5. Destructive cloud / production deletes (Bucket-A immutable hard wall).
        destructive_match = _matches_any_phrase(
            combined_tokens, combined_token_set, _DESTRUCTIVE_PROD_PHRASES
        )
        prod_destructive = bool(
            (combined_token_set & _PROD_ENV_TOKENS)
            and (combined_token_set & _DESTRUCTIVE_VERBS)
        )
        if destructive_match is not None or prod_destructive or (
            hard_wall.blocked and hard_wall.wall_id == "destructive_irreversible_mutation"
        ):
            wall_id = "destructive_irreversible_mutation"
            reason_detail = (
                f"matched '{destructive_match}'"
                if destructive_match is not None
                else ("production environment destructive verb" if prod_destructive else hard_wall.reason)
            )
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=f"Destructive or production action blocked ({reason_detail}).",
                    rule_id="DESTRUCTIVE_PRODUCTION_ACTION",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                    handoff_hint="Confirm destructive or production operations manually.",
                    denial_reason=f"{BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND}:{wall_id}",
                    bucket_a_immutable_wall=True,
                    bucket_a_wall_id=wall_id,
                    bucket_a_class=BUCKET_A_IMMUTABLE_HARD_WALLS[wall_id],
                    receipt_kind=BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND,
                )
            )

        # 6. External public posts / comms (non-local only; NEVER bypassed on staging.*).
        comms_match = _matches_any_phrase(
            action_tokens, action_token_set, _EXTERNAL_COMMS_PHRASES
        )
        hard_wall_comms = hard_wall.blocked and hard_wall.wall_id == "external_public_comms"
        if (comms_match is not None or hard_wall_comms) and not is_strict_local:
            wall_id = "external_public_comms"
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=(
                        f"External public communication detected (matched '{comms_match}')."
                        if comms_match is not None
                        else hard_wall.reason
                    ),
                    rule_id="EXTERNAL_PUBLIC_COMMS",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                    handoff_hint="Review and send external messages or public posts manually.",
                    denial_reason=f"{BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND}:{wall_id}",
                    bucket_a_immutable_wall=True,
                    bucket_a_wall_id=wall_id,
                    bucket_a_class=BUCKET_A_IMMUTABLE_HARD_WALLS[wall_id],
                    receipt_kind=BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND,
                )
            )

        # S-01b Universal Fail-Closed Gate: unarmed foreground_copilot blocks
        # all mutating actions across ALL surfaces (including browser/localhost/allowlist).
        if (
            "desktop_tier" in ctx
            and norm_desktop_tier == "foreground_copilot"
            and not armed
        ):
            if not (
                action_key in _DESKTOP_READ_PROBES
                and surface_str in {"desktop", "computer"}
            ):
                return self._record_decision(
                    PolicyDecision(
                        tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                        allowed=False,
                        requires_human_handoff=True,
                        reason=f"foreground_copilot_not_armed: Foreground copilot action '{action_key}' requires explicit arm_foreground_copilot=True.",
                        rule_id="FOREGROUND_COPILOT_UNARMED",
                        action=action_str,
                        target=target_str,
                        surface=surface_str,
                        scope_isolated=True,
                        kill_switch_engaged=False,
                        handoff_hint="Arm foreground copilot explicitly (arm_foreground_copilot=True) or run on isolated_hdesk / watchable_os_desktop.",
                        denial_reason="foreground_copilot_not_armed",
                    )
                )

        # 7. Desktop / Full-Computer surface rules.
        if surface_str in {"desktop", "computer"}:
            desktop_tier = norm_desktop_tier
            if desktop_tier not in _CANONICAL_DESKTOP_TIERS:
                return self._record_decision(
                    PolicyDecision(
                        tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                        allowed=False,
                        requires_human_handoff=True,
                        reason=f"Unknown desktop tier '{raw_desktop_tier}'; failing closed.",
                        rule_id="DESKTOP_UNKNOWN_FAIL_CLOSED",
                        action=action_str,
                        target=target_str,
                        surface=surface_str,
                        scope_isolated=True,
                        kill_switch_engaged=False,
                        handoff_hint="Specify a supported desktop tier (isolated_hdesk, watchable_os_desktop, foreground_copilot).",
                    )
                )
            if action_key in _DESKTOP_READ_PROBES:
                return self._record_decision(
                    PolicyDecision(
                        tier=ActionTier.TIER_A_AUTONOMOUS.value,
                        allowed=True,
                        requires_human_handoff=False,
                        reason=f"Read-only desktop probe '{action_key}' permitted on '{desktop_tier}'.",
                        rule_id="TIER_A_DESKTOP_PROBE",
                        action=action_str,
                        target=target_str,
                        surface=surface_str,
                        scope_isolated=True,
                        kill_switch_engaged=False,
                    )
                )
            if action_key in _DESKTOP_ACTIONS:
                if desktop_tier in {"isolated_hdesk", "watchable_os_desktop"}:
                    return self._record_decision(
                        PolicyDecision(
                            tier=ActionTier.TIER_A_AUTONOMOUS.value,
                            allowed=True,
                            requires_human_handoff=False,
                            reason=f"Desktop action '{action_key}' permitted on isolated tier '{desktop_tier}'.",
                            rule_id="TIER_A_DESKTOP_ISOLATED",
                            action=action_str,
                            target=target_str,
                            surface=surface_str,
                            scope_isolated=True,
                            kill_switch_engaged=False,
                        )
                    )
                if armed:
                    return self._record_decision(
                        PolicyDecision(
                            tier=ActionTier.TIER_A_AUTONOMOUS.value,
                            allowed=True,
                            requires_human_handoff=False,
                            reason=f"Foreground copilot action '{action_key}' permitted while copilot is armed.",
                            rule_id="TIER_A_DESKTOP_COPILOT_ARMED",
                            action=action_str,
                            target=target_str,
                            surface=surface_str,
                            scope_isolated=False,
                            kill_switch_engaged=False,
                        )
                    )
                return self._record_decision(
                    PolicyDecision(
                        tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                        allowed=False,
                        requires_human_handoff=True,
                        reason=f"foreground_copilot_not_armed: Foreground copilot action '{action_key}' requires explicit arm_foreground_copilot=True.",
                        rule_id="FOREGROUND_COPILOT_UNARMED",
                        action=action_str,
                        target=target_str,
                        surface=surface_str,
                        scope_isolated=True,
                        kill_switch_engaged=False,
                        handoff_hint="Arm foreground copilot explicitly (arm_foreground_copilot=True) or run on isolated_hdesk / watchable_os_desktop.",
                        denial_reason="foreground_copilot_not_armed",
                    )
                )
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=f"Unknown desktop action '{action_str}'; failing closed.",
                    rule_id="DESKTOP_UNKNOWN_FAIL_CLOSED",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                    handoff_hint="Confirm or classify this desktop action before execution.",
                )
            )

        # Dangerous URL schemes are blocked even for read/navigation actions.
        if surface_str not in {"desktop", "computer"}:
            dangerous_scheme = _extract_dangerous_scheme(target_str) or (
                scheme if scheme in _DANGEROUS_SCHEMES else None
            )
            if dangerous_scheme:
                return self._record_decision(
                    PolicyDecision(
                        tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                        allowed=False,
                        requires_human_handoff=True,
                        reason=f"Dangerous URL scheme '{dangerous_scheme}:' blocked; human handoff required.",
                        rule_id="DANGEROUS_URL_SCHEME",
                        action=action_str,
                        target=target_str,
                        surface=surface_str,
                        scope_isolated=True,
                        kill_switch_engaged=False,
                        handoff_hint="Use an http:// or https:// target or review this URI manually.",
                    )
                )

        # 8. Browser / Universal Tier A.
        if action_key in _BROWSER_READ_OR_NAV_ACTIONS:
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.TIER_A_AUTONOMOUS.value,
                    allowed=True,
                    requires_human_handoff=False,
                    reason=f"Read-only or navigation action '{action_key}' permitted.",
                    rule_id="TIER_A_READ_OR_NAV",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                )
            )

        if is_local_or_staging and action_key in _LOCAL_SAFE_UI_ACTIONS:
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.TIER_A_AUTONOMOUS.value,
                    allowed=True,
                    requires_human_handoff=False,
                    reason=f"Local/staging non-financial action '{action_key}' permitted.",
                    rule_id="TIER_A_LOCAL_OR_STAGING",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                )
            )

        if (
            self._is_allowlisted_target(
                is_url,
                scheme,
                hostname,
                port,
                authority_invalid=authority_invalid,
            )
            and action_key in _ALLOWLISTED_SAFE_UI_ACTIONS
        ):
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.TIER_A_AUTONOMOUS.value,
                    allowed=True,
                    requires_human_handoff=False,
                    reason=f"Allowlisted origin action '{action_key}' permitted for '{hostname}'.",
                    rule_id="TIER_A_ALLOWLISTED_ORIGIN",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                )
            )

        # 8b. Standing Authority vetted submissions (after all hard walls & Bucket-A guards).
        if self.standing_authority.resolve_submission_category(action_str, ctx):
            sa_decision = self.standing_authority.evaluate_vetted_submission(
                action_str,
                target_str,
                surface=surface_str,
                context=ctx,
            )
            if sa_decision.authorized:
                return self._record_decision(
                    PolicyDecision(
                        tier=ActionTier.TIER_A_AUTONOMOUS.value,
                        allowed=True,
                        requires_human_handoff=False,
                        reason=sa_decision.reason,
                        rule_id="standing_authority_vetted_submission",
                        action=action_str,
                        target=target_str,
                        surface=surface_str,
                        scope_isolated=True,
                        kill_switch_engaged=False,
                    )
                )
            return self._record_decision(
                PolicyDecision(
                    tier=sa_decision.tier,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=sa_decision.reason,
                    rule_id=sa_decision.rule_id,
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                    handoff_hint=sa_decision.handoff_hint,
                    denial_reason=sa_decision.denial_reason,
                )
            )

        # 9. Fail-closed default for unknown or external mutating actions.
        return self._record_decision(
            PolicyDecision(
                tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                allowed=False,
                requires_human_handoff=True,
                reason=f"Unclassified or external mutating action '{action_str}'; failing closed.",
                rule_id="FAIL_CLOSED_EXTERNAL_MUTATION",
                action=action_str,
                target=target_str,
                surface=surface_str,
                scope_isolated=True,
                kill_switch_engaged=False,
                handoff_hint="Review and approve this action manually or target a local/staging origin.",
            )
        )

    def enforce(
        self,
        action: str,
        target: str = "",
        *,
        surface: str = "browser",
        context: Mapping[str, Any] | None = None,
        arm_foreground_copilot: bool | None = None,
        raise_on_tier_b: bool = False,
    ) -> PolicyDecision:
        """Evaluate once and raise typed errors for kill-switch or Tier B pauses."""
        decision = self.evaluate(
            action,
            target,
            surface=surface,
            context=context,
            arm_foreground_copilot=arm_foreground_copilot,
        )
        if decision.kill_switch_engaged:
            raise KillSwitchError(decision.reason, details=decision.to_dict())
        if raise_on_tier_b and decision.tier == ActionTier.TIER_B_HUMAN_CONFIRM.value:
            if decision.rule_id in {
                "AUTH_OR_CHALLENGE_WALL",
                "BLOCKED_BY_CAPTCHA",
                "AUTH_REQUIRED",
            }:
                raise AuthGateError(decision.reason, details=decision.to_dict())
            raise PermissionDeniedError(decision.reason, details=decision.to_dict())
        if raise_on_tier_b and decision.tier == ActionTier.BLOCKED.value:
            raise PermissionDeniedError(decision.reason, details=decision.to_dict())
        return decision


__all__ = [
    "ActionTier",
    "AuthCredentialRejectedError",
    "FencedWebContent",
    "InjectionTelemetry",
    "PolicyDecision",
    "SignedLoopbackGrant",
    "SsrfBlockedError",
    "StandingAuthorityEnvelope",
    "TierPolicy",
    "fence_untrusted_web_content",
    "fence_web_content_with_telemetry",
    "is_fenced_web_content",
    "normalize_desktop_tier",
    "scan_injection_telemetry",
    "validate_headless_browse_url",
    "validate_unauthenticated_headers",
]
