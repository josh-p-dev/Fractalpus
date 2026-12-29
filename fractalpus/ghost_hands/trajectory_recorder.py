"""Privacy-safe trajectory recorder for Ghost Hands automation sessions.

Captures structured observe/ground/act/verify_delta steps, strips secrets and
raw media payloads before persistence, detects the five immutable Tier B hard
walls, validates output paths, and writes atomic trajectory JSON records.
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import hashlib
import json
import os
import re
import tempfile
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

SCHEMA_VERSION = "ghost_hands.trajectory.v1"
VALID_PHASES: tuple[str, ...] = ("observe", "ground", "act", "verify_delta")
VALID_SOURCES: tuple[str, ...] = ("agent_verified", "human_demo")
DEFAULT_TRAJECTORIES_SUBDIR = Path(".ops") / "captures" / "trajectories"

# Placeholder patterns that must never be double-redacted.
_SECRET_PLACEHOLDER_RE = re.compile(r"^\{\{secret_[a-zA-Z0-9_]+\}\}$")
_INLINE_PLACEHOLDER_RE = re.compile(
    r"\{\{secret_[a-zA-Z0-9_]+\}\}|\[REDACTED_[A-Z0-9_]+\]"
)
_EXACT_REDACTED_RE = re.compile(r"^\[REDACTED_[A-Z0-9_]+\]$")

# Secret key/param name patterns (lowercased substring/token checks).
_SECRET_KEY_TOKENS: tuple[str, ...] = (
    "password",
    "passwd",
    "pwd",
    "passphrase",
    "cookie",
    "set-cookie",
    "set_cookie",
    "authorization",
    "auth_header",
    "auth-header",
    "bearer",
    "api_key",
    "apikey",
    "api-key",
    "x-api-key",
    "x_api_key",
    "access_token",
    "refresh_token",
    "id_token",
    "auth_token",
    "session_token",
    "bearer_token",
    "csrf_token",
    "xsrf_token",
    "client_secret",
    "private_key",
    "ssh_key",
    "secret_key",
    "secret",
    "token",
    "session_id",
    "sessionid",
    "credential",
    "credentials",
    "totp",
    "otp",
    "pin",
    "cvv",
    "cvc",
    "card_number",
    "cc_number",
)

# Media / raw pixel / base64 payload key patterns.
_MEDIA_KEY_TOKENS: tuple[str, ...] = (
    "screenshot",
    "png_bytes",
    "jpeg_bytes",
    "jpg_bytes",
    "webp_bytes",
    "image_bytes",
    "pixel_bytes",
    "raw_pixels",
    "raw_image",
    "frame_bytes",
    "base64",
    "image_base64",
    "img_base64",
    "data_uri",
)

# Inline secret / credential / media patterns for free-form strings.
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 _-]+-----.*?-----END [A-Z0-9 _-]+-----",
    re.DOTALL,
)
_DATA_IMAGE_URI_RE = re.compile(
    r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=_\s-]+",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(
    r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}",
    re.IGNORECASE,
)
_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
)
_API_KEY_PREFIX_RE = re.compile(
    r"\b(?:"
    r"sk-[A-Za-z0-9_-]{16,}"
    r"|ghp_[A-Za-z0-9]{16,}"
    r"|gho_[A-Za-z0-9]{16,}"
    r"|ghu_[A-Za-z0-9]{16,}"
    r"|ghs_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r")\b"
)
_HEADER_LINE_RE = re.compile(
    r"(?im)\b(authorization|cookie|set-cookie|x-api-key)\s*:\s*([^\r\n]+)"
)

# 5 immutable Tier B hard walls.
_HARD_WALL_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "payments_billing_spend",
        (
            "payment",
            "payments",
            "pay",
            "checkout",
            "purchase",
            "billing",
            "card",
            "stripe",
            "invoice",
            "charge",
        ),
    ),
    (
        "external_public_comms",
        (
            "send_email",
            "send_message",
            "tweet",
            "publish",
            "post_comment",
            "broadcast",
            "external_post",
        ),
    ),
    (
        "destructive_irreversible_mutation",
        (
            "delete",
            "drop_table",
            "wipe",
            "destroy",
            "truncate",
            "purge",
            "permanently_remove",
            "remove_record",
        ),
    ),
    (
        "login_mfa_captcha_kyc",
        (
            "login",
            "sign_in",
            "password",
            "passwd",
            "mfa",
            "2fa",
            "totp",
            "otp",
            "captcha",
            "turnstile",
            "kyc",
        ),
    ),
    (
        "privilege_security_secret_change",
        (
            "privilege",
            "admin",
            "role_grant",
            "chmod",
            "iam",
            "api_key",
            "private_key",
            "ssh_key",
            "secret_change",
            "token_revoke",
        ),
    ),
)

_HARD_WALL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (
        wall_id,
        re.compile(
            r"(?<![a-z0-9])(?:"
            + "|".join(re.escape(term) for term in terms)
            + r")(?![a-z0-9])",
            re.IGNORECASE,
        ),
    )
    for wall_id, terms in _HARD_WALL_RULES
)

# Structural metadata keys ignored during redaction and hard-wall scanning.
_NON_SECRET_STRUCTURAL_KEYS = frozenset(
    {
        "is_secret",
        "secret_param_names",
        "redacted_count",
        "redacted_categories",
        "requires_tier_b_pause",
        "hard_wall_id",
        "schema_version",
        "provenance_sha256",
        "source_provenance_sha256",
        "timestamp_utc",
        "created_at_utc",
        "index",
        "phase",
    }
)

_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def _utc_now_iso() -> str:
    return (
        _dt.datetime.now(tz=_dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _sanitize_param_name(raw_name: str) -> str:
    """Convert an arbitrary field/key name into a clean template param name."""
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", raw_name.strip().lower()).strip("_")
    if not cleaned:
        return "value"
    return cleaned


def _secret_placeholder(param_name: str = "") -> str:
    """Build a deterministic secret placeholder without double 'secret_'."""
    if not param_name:
        return "[REDACTED_SECRET]"
    cleaned = _sanitize_param_name(param_name)
    if cleaned.startswith("secret_"):
        return f"{{{{{cleaned}}}}}"
    return f"{{{{secret_{cleaned}}}}}"


def _is_already_redacted(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    return bool(
        _SECRET_PLACEHOLDER_RE.match(stripped)
        or _EXACT_REDACTED_RE.match(stripped)
    )


def _extract_secret_placeholder_name(text: str) -> str | None:
    stripped = text.strip()
    match = _SECRET_PLACEHOLDER_RE.match(stripped)
    if not match:
        return None
    inner = stripped[2:-2]  # e.g. "secret_password"
    if inner.startswith("secret_"):
        return inner[len("secret_") :] or None
    return inner or None


def _is_secret_key(key: str) -> bool:
    norm = key.strip().lower()
    if not norm or norm in _NON_SECRET_STRUCTURAL_KEYS:
        return False
    if norm in _SECRET_KEY_TOKENS:
        return True
    norm_under = re.sub(r"[^a-z0-9]+", "_", norm).strip("_")
    if norm_under in _SECRET_KEY_TOKENS:
        return True
    parts = set(norm_under.split("_"))
    for token in _SECRET_KEY_TOKENS:
        if "_" in token or "-" in token:
            if token.replace("-", "_") in norm_under:
                return True
        elif token in parts:
            return True
    return False


def _is_media_key(key: str) -> bool:
    norm = key.strip().lower()
    if not norm or norm in _NON_SECRET_STRUCTURAL_KEYS:
        return False
    norm_under = re.sub(r"[^a-z0-9]+", "_", norm).strip("_")
    if norm_under in _MEDIA_KEY_TOKENS:
        return True
    for token in _MEDIA_KEY_TOKENS:
        if token in norm_under:
            return True
    return False


def _classify_secret_category(key: str) -> str:
    norm = key.strip().lower()
    if "cookie" in norm:
        return "cookie"
    if "pass" in norm or "pwd" in norm:
        return "password"
    if "bearer" in norm or "authorization" in norm or "auth_header" in norm or "auth-header" in norm:
        return "authorization_header"
    if "api_key" in norm or "apikey" in norm or "api-key" in norm:
        return "api_key"
    if "jwt" in norm:
        return "jwt"
    if "token" in norm or "csrf" in norm or "xsrf" in norm:
        return "token"
    if "private_key" in norm or "ssh_key" in norm:
        return "private_key"
    return "secret"


def _slugify(text: str, *, fallback: str = "trajectory") -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", text.strip().lower()).strip("-")
    return slug or fallback


class _RedactionTracker:
    """Tracks redaction stats across a step or full trajectory."""

    def __init__(self) -> None:
        self.redacted_count: int = 0
        self.secret_param_names: set[str] = set()
        self.redacted_categories: set[str] = set()

    def record(
        self,
        *,
        category: str,
        param_name: str = "",
        count: int = 1,
    ) -> None:
        if count > 0:
            self.redacted_count += count
            self.redacted_categories.add(category)
        if param_name:
            self.secret_param_names.add(_sanitize_param_name(param_name))

    def merge_summary(self, summary: Mapping[str, Any] | None) -> None:
        if not isinstance(summary, Mapping):
            return
        for name in summary.get("secret_param_names") or ():
            if isinstance(name, str) and name.strip():
                self.secret_param_names.add(_sanitize_param_name(name))
        for cat in summary.get("redacted_categories") or ():
            if isinstance(cat, str) and cat.strip():
                self.redacted_categories.add(cat.strip())
        raw_count = summary.get("redacted_count", 0)
        if isinstance(raw_count, int) and raw_count > 0:
            self.redacted_count += raw_count

    def to_summary(self) -> dict[str, Any]:
        return {
            "secret_param_names": sorted(self.secret_param_names),
            "redacted_count": self.redacted_count,
            "redacted_categories": sorted(self.redacted_categories),
        }


def _redact_inline_string(text: str, tracker: _RedactionTracker) -> str:
    """Scrub inline PEM blocks, data URIs, Bearer tokens, JWTs, API keys, headers."""
    if not text or _is_already_redacted(text):
        return text

    result = text

    def _sub_pem(_match: re.Match[str]) -> str:
        tracker.record(category="pem_block")
        return "[REDACTED_PEM]"

    result = _PEM_BLOCK_RE.sub(_sub_pem, result)

    def _sub_data_uri(_match: re.Match[str]) -> str:
        tracker.record(category="media_base64")
        return "[REDACTED_MEDIA]"

    result = _DATA_IMAGE_URI_RE.sub(_sub_data_uri, result)

    def _sub_header(match: re.Match[str]) -> str:
        header_name = match.group(1)
        header_val = match.group(2).strip()
        if _is_already_redacted(header_val):
            return match.group(0)
        category = _classify_secret_category(header_name)
        tracker.record(category=category, param_name=header_name)
        return f"{header_name}: {_secret_placeholder(header_name)}"

    result = _HEADER_LINE_RE.sub(_sub_header, result)

    def _sub_bearer(_match: re.Match[str]) -> str:
        tracker.record(category="authorization_header")
        return "Bearer [REDACTED_SECRET]"

    result = _BEARER_RE.sub(_sub_bearer, result)

    def _sub_jwt(_match: re.Match[str]) -> str:
        tracker.record(category="jwt")
        return "[REDACTED_JWT]"

    result = _JWT_RE.sub(_sub_jwt, result)

    def _sub_api_key(_match: re.Match[str]) -> str:
        tracker.record(category="api_key")
        return "[REDACTED_SECRET]"

    result = _API_KEY_PREFIX_RE.sub(_sub_api_key, result)

    return result


def _redact_url(url: str, tracker: _RedactionTracker) -> str:
    """Redact userinfo passwords and sensitive query parameters in a URL."""
    if not url or _is_already_redacted(url):
        return url

    if "data:image/" in url.lower():
        return _redact_inline_string(url, tracker)

    try:
        parts = urlsplit(url)
    except ValueError:
        return _redact_inline_string(url, tracker)

    netloc = parts.netloc
    if "@" in netloc:
        userinfo, hostport = netloc.rsplit("@", 1)
        if ":" in userinfo:
            user, pwd = userinfo.split(":", 1)
            if pwd and not _is_already_redacted(pwd):
                tracker.record(category="password", param_name="url_password")
                netloc = f"{user}:{_secret_placeholder('url_password')}@{hostport}"

    query = parts.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        encoded_parts: list[str] = []
        changed = False
        for k, v in pairs:
            if _is_secret_key(k):
                existing_name = _extract_secret_placeholder_name(v)
                if existing_name is not None:
                    tracker.secret_param_names.add(_sanitize_param_name(existing_name))
                    encoded_parts.append(f"{urlencode([(k, '')])[:-1]}{v}")
                elif v and not _is_already_redacted(v):
                    placeholder = _secret_placeholder(k)
                    tracker.record(
                        category=_classify_secret_category(k),
                        param_name=k,
                    )
                    encoded_parts.append(f"{urlencode([(k, '')])[:-1]}{placeholder}")
                    changed = True
                else:
                    encoded_parts.append(urlencode([(k, v)]))
            else:
                new_v = _redact_inline_string(v, tracker)
                if new_v != v:
                    changed = True
                    encoded_parts.append(f"{urlencode([(k, '')])[:-1]}{new_v}")
                else:
                    encoded_parts.append(urlencode([(k, v)]))
        if changed:
            query = "&".join(encoded_parts)

    fragment = _redact_inline_string(parts.fragment, tracker) if parts.fragment else parts.fragment
    rebuilt = urlunsplit((parts.scheme, netloc, parts.path, query, fragment))
    return _redact_inline_string(rebuilt, tracker)


def _redact_object(
    obj: Any,
    tracker: _RedactionTracker,
    *,
    key_hint: str = "",
) -> Any:
    """Recursively redact nested mappings, sequences, strings, and byte payloads."""
    if isinstance(obj, (bytes, bytearray, memoryview)):
        tracker.record(category="media_base64", param_name=key_hint if _is_secret_key(key_hint) else "")
        return "[REDACTED_MEDIA]"

    if isinstance(obj, Mapping):
        clean: dict[str, Any] = {}
        for raw_k, raw_v in obj.items():
            k = str(raw_k)
            if k in _NON_SECRET_STRUCTURAL_KEYS:
                clean[k] = raw_v
                continue
            if _is_media_key(k):
                if isinstance(raw_v, str) and _is_already_redacted(raw_v):
                    clean[k] = raw_v
                elif raw_v not in (None, "", [], {}):
                    tracker.record(category="media_base64")
                    clean[k] = "[REDACTED_MEDIA]"
                else:
                    clean[k] = raw_v
                continue
            if _is_secret_key(k):
                if isinstance(raw_v, str):
                    existing = _extract_secret_placeholder_name(raw_v)
                    if existing is not None:
                        tracker.secret_param_names.add(_sanitize_param_name(existing))
                        clean[k] = raw_v
                    elif _is_already_redacted(raw_v) or raw_v == "":
                        clean[k] = raw_v
                    else:
                        tracker.record(
                            category=_classify_secret_category(k),
                            param_name=k,
                        )
                        clean[k] = _secret_placeholder(k)
                elif isinstance(raw_v, (Mapping, list, tuple)):
                    clean[k] = _redact_object(raw_v, tracker, key_hint=k)
                elif raw_v is None or isinstance(raw_v, bool):
                    clean[k] = raw_v
                else:
                    tracker.record(
                        category=_classify_secret_category(k),
                        param_name=k,
                    )
                    clean[k] = _secret_placeholder(k)
                continue
            if k.lower() in ("url", "href", "endpoint", "redirect_uri") and isinstance(raw_v, str):
                clean[k] = _redact_url(raw_v, tracker)
                continue
            clean[k] = _redact_object(raw_v, tracker, key_hint=k)
        return clean

    if isinstance(obj, list):
        return [_redact_object(item, tracker, key_hint=key_hint) for item in obj]

    if isinstance(obj, tuple):
        return [_redact_object(item, tracker, key_hint=key_hint) for item in obj]

    if isinstance(obj, str):
        if _is_already_redacted(obj):
            existing = _extract_secret_placeholder_name(obj)
            if existing is not None:
                tracker.secret_param_names.add(_sanitize_param_name(existing))
            return obj
        return _redact_inline_string(obj, tracker)

    return obj


def redact_value_and_metadata(
    value: Any = "",
    metadata: Mapping[str, Any] | None = None,
    *,
    input_name: str = "",
    is_secret: bool = False,
    url: str = "",
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Redact a step value, optional URL, and metadata mapping.

    Returns ``(redacted_value, redacted_metadata, summary)`` where ``summary``
    has ``secret_param_names``, ``redacted_count``, and ``redacted_categories``.
    When ``url`` is provided, the redacted URL is also recorded under
    ``summary["redacted_url"]``.
    """
    tracker = _RedactionTracker()
    effective_secret = bool(is_secret or _is_secret_key(input_name))

    if isinstance(value, (bytes, bytearray, memoryview)):
        tracker.record(category="media_base64")
        redacted_value = "[REDACTED_MEDIA]"
    else:
        str_value = "" if value is None else str(value)
        if _is_already_redacted(str_value):
            existing = _extract_secret_placeholder_name(str_value)
            if existing is not None:
                tracker.secret_param_names.add(_sanitize_param_name(existing))
            redacted_value = str_value
        elif effective_secret and str_value:
            param = _sanitize_param_name(input_name) if input_name else "secret_value"
            tracker.record(
                category=_classify_secret_category(input_name or "secret"),
                param_name=param,
            )
            redacted_value = _secret_placeholder(param)
        elif effective_secret and input_name:
            tracker.secret_param_names.add(_sanitize_param_name(input_name))
            redacted_value = str_value
        else:
            redacted_value = _redact_inline_string(str_value, tracker)

    redacted_metadata: dict[str, Any] = {}
    if isinstance(metadata, Mapping):
        redacted_metadata = _redact_object(metadata, tracker)

    summary = tracker.to_summary()
    if url:
        summary["redacted_url"] = _redact_url(url, tracker)
        summary["secret_param_names"] = sorted(tracker.secret_param_names)
        summary["redacted_count"] = tracker.redacted_count
        summary["redacted_categories"] = sorted(tracker.redacted_categories)

    return redacted_value, redacted_metadata, summary


def _collect_hard_wall_text(data: Mapping[str, Any]) -> str:
    """Gather meaningful step text for hard-wall matching without meta noise."""
    parts: list[str] = []

    def _add(val: Any) -> None:
        if val is None or isinstance(val, bool):
            return
        if isinstance(val, str):
            cleaned = _INLINE_PLACEHOLDER_RE.sub(" ", val).strip()
            if cleaned:
                parts.append(cleaned)
        elif isinstance(val, Mapping):
            for k, v in val.items():
                sk = str(k)
                if sk in _NON_SECRET_STRUCTURAL_KEYS:
                    continue
                if isinstance(v, bool) and v is False:
                    continue
                if v is None or v == "":
                    continue
                parts.append(sk)
                _add(v)
        elif isinstance(val, (list, tuple)):
            for item in val:
                _add(item)

    for key in (
        "action",
        "selector",
        "input_name",
        "url",
        "hotkey",
        "uia_anchor",
        "dom_anchor",
        "expected_post_state",
        "verified_delta",
        "metadata",
    ):
        if key in data:
            _add(data.get(key))

    return " ".join(parts)


def detect_hard_wall(step_data: Mapping[str, Any] | TrajectoryStep) -> tuple[bool, str]:
    """Detect whether a step triggers one of the five immutable Tier B hard walls.

    Returns ``(True, wall_id)`` when matched, otherwise ``(False, "")``.
    """
    if isinstance(step_data, TrajectoryStep):
        mapping: Mapping[str, Any] = step_data.to_dict()
    elif isinstance(step_data, Mapping):
        mapping = step_data
    else:
        return (False, "")

    text = _collect_hard_wall_text(mapping)
    if not text:
        return (False, "")

    # Normalize separators to spaces so snake_case, kebab-case, and paths match.
    normalized = text.replace("-", "_")
    for wall_id, pattern in _HARD_WALL_PATTERNS:
        if pattern.search(text) or pattern.search(normalized):
            return (True, wall_id)

    return (False, "")


def validate_trajectory_output_path(
    path: str | Path,
    *,
    repo_root: str | Path | None = None,
) -> Path:
    """Validate a trajectory output path against traversal, UNC, and device tricks."""
    raw = str(path)
    if not raw or not raw.strip():
        raise ValueError("Trajectory output path must not be empty.")
    if "\x00" in raw:
        raise ValueError("Trajectory output path must not contain NUL bytes.")

    # Reject UNC and Windows device namespace prefixes.
    if raw.startswith(("\\\\", "//")):
        raise ValueError("Trajectory output path must not be a UNC or device path.")

    # Reject alternate data streams (colon outside drive prefix like C:\).
    without_drive = raw[2:] if len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha() else raw
    if ":" in without_drive:
        raise ValueError("Trajectory output path must not contain device/stream colons.")

    # Check traversal segments across both separator conventions.
    segments = [seg for seg in re.split(r"[\\/]+", raw) if seg]
    for seg in segments:
        if seg == "..":
            raise ValueError("Trajectory output path must not contain '..' traversal segments.")
        stem = seg.split(".", 1)[0].upper()
        if stem in _WINDOWS_RESERVED_NAMES:
            raise ValueError(f"Trajectory output path contains reserved device name: {seg!r}")

    candidate = Path(raw)
    if repo_root is not None and not candidate.is_absolute():
        candidate = Path(repo_root) / candidate

    return candidate.resolve()


@dataclass
class TrajectoryStep:
    """Single recorded Ghost Hands step."""

    index: int
    phase: str = "act"
    action: str = ""
    selector: str = ""
    uia_anchor: dict[str, Any] = field(default_factory=dict)
    dom_anchor: dict[str, Any] = field(default_factory=dict)
    hotkey: str = ""
    url: str = ""
    value: str = ""
    input_name: str = ""
    is_secret: bool = False
    expected_post_state: dict[str, Any] = field(default_factory=dict)
    verified_delta: dict[str, Any] = field(default_factory=dict)
    requires_tier_b_pause: bool = False
    hard_wall_id: str = ""
    timestamp_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": int(self.index),
            "phase": str(self.phase),
            "action": str(self.action),
            "selector": str(self.selector),
            "uia_anchor": dict(self.uia_anchor),
            "dom_anchor": dict(self.dom_anchor),
            "hotkey": str(self.hotkey),
            "url": str(self.url),
            "value": str(self.value),
            "input_name": str(self.input_name),
            "is_secret": bool(self.is_secret),
            "expected_post_state": dict(self.expected_post_state),
            "verified_delta": dict(self.verified_delta),
            "requires_tier_b_pause": bool(self.requires_tier_b_pause),
            "hard_wall_id": str(self.hard_wall_id),
            "timestamp_utc": str(self.timestamp_utc),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TrajectoryStep:
        phase = str(data.get("phase", "act") or "act")
        if phase not in VALID_PHASES:
            phase = "act"
        return cls(
            index=int(data.get("index", 0)),
            phase=phase,
            action=str(data.get("action", "") or ""),
            selector=str(data.get("selector", "") or ""),
            uia_anchor=dict(data.get("uia_anchor") or {}),
            dom_anchor=dict(data.get("dom_anchor") or {}),
            hotkey=str(data.get("hotkey", "") or ""),
            url=str(data.get("url", "") or ""),
            value="" if data.get("value") is None else str(data.get("value", "")),
            input_name=str(data.get("input_name", "") or ""),
            is_secret=bool(data.get("is_secret", False)),
            expected_post_state=dict(data.get("expected_post_state") or {}),
            verified_delta=dict(data.get("verified_delta") or {}),
            requires_tier_b_pause=bool(data.get("requires_tier_b_pause", False)),
            hard_wall_id=str(data.get("hard_wall_id", "") or ""),
            timestamp_utc=str(data.get("timestamp_utc", "") or ""),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass
class TrajectoryRecord:
    """Complete redacted Ghost Hands trajectory ready for persistence or distilling."""

    schema_version: str = SCHEMA_VERSION
    trajectory_id: str = ""
    name: str = ""
    source: str = "agent_verified"
    created_at_utc: str = ""
    steps: list[TrajectoryStep] = field(default_factory=list)
    redaction_summary: dict[str, Any] = field(
        default_factory=lambda: {
            "secret_param_names": [],
            "redacted_count": 0,
            "redacted_categories": [],
        }
    )
    provenance_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": str(self.schema_version),
            "trajectory_id": str(self.trajectory_id),
            "name": str(self.name),
            "source": str(self.source),
            "created_at_utc": str(self.created_at_utc),
            "steps": [step.to_dict() for step in self.steps],
            "redaction_summary": dict(self.redaction_summary),
            "provenance_sha256": str(self.provenance_sha256),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TrajectoryRecord:
        source = str(data.get("source", "agent_verified") or "agent_verified")
        if source not in VALID_SOURCES:
            source = "agent_verified"
        raw_steps = data.get("steps") or []
        steps = [
            step
            if isinstance(step, TrajectoryStep)
            else TrajectoryStep.from_dict(step)
            for step in raw_steps
        ]
        summary = dict(
            data.get("redaction_summary")
            or {
                "secret_param_names": [],
                "redacted_count": 0,
                "redacted_categories": [],
            }
        )
        return cls(
            schema_version=str(data.get("schema_version", SCHEMA_VERSION) or SCHEMA_VERSION),
            trajectory_id=str(data.get("trajectory_id", "") or ""),
            name=str(data.get("name", "") or ""),
            source=source,
            created_at_utc=str(data.get("created_at_utc", "") or ""),
            steps=steps,
            redaction_summary=summary,
            provenance_sha256=str(data.get("provenance_sha256", "") or ""),
        )


def _compute_provenance_sha256(record_dict: Mapping[str, Any]) -> str:
    payload = {k: v for k, v in record_dict.items() if k != "provenance_sha256"}
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _sanitize_step(step: TrajectoryStep, tracker: _RedactionTracker) -> TrajectoryStep:
    """Return a redacted, hard-wall-annotated copy of a TrajectoryStep."""
    effective_secret = bool(step.is_secret or _is_secret_key(step.input_name))
    redacted_value, redacted_metadata, step_summary = redact_value_and_metadata(
        step.value,
        step.metadata,
        input_name=step.input_name,
        is_secret=effective_secret,
        url=step.url,
    )
    redacted_url = step_summary.pop("redacted_url", step.url)
    tracker.merge_summary(step_summary)

    redacted_uia = _redact_object(step.uia_anchor, tracker)
    redacted_dom = _redact_object(step.dom_anchor, tracker)
    redacted_expected = _redact_object(step.expected_post_state, tracker)
    redacted_delta = _redact_object(step.verified_delta, tracker)
    redacted_selector = _redact_inline_string(step.selector, tracker)
    redacted_action = _redact_inline_string(step.action, tracker)
    redacted_hotkey = _redact_inline_string(step.hotkey, tracker)

    sanitized = TrajectoryStep(
        index=step.index,
        phase=step.phase if step.phase in VALID_PHASES else "act",
        action=redacted_action,
        selector=redacted_selector,
        uia_anchor=redacted_uia if isinstance(redacted_uia, dict) else {},
        dom_anchor=redacted_dom if isinstance(redacted_dom, dict) else {},
        hotkey=redacted_hotkey,
        url=redacted_url,
        value=redacted_value,
        input_name=step.input_name,
        is_secret=effective_secret,
        expected_post_state=redacted_expected if isinstance(redacted_expected, dict) else {},
        verified_delta=redacted_delta if isinstance(redacted_delta, dict) else {},
        requires_tier_b_pause=bool(step.requires_tier_b_pause),
        hard_wall_id=step.hard_wall_id,
        timestamp_utc=step.timestamp_utc or _utc_now_iso(),
        metadata=redacted_metadata,
    )

    is_wall, wall_id = detect_hard_wall(sanitized)
    if is_wall:
        sanitized.requires_tier_b_pause = True
        if not sanitized.hard_wall_id:
            sanitized.hard_wall_id = wall_id

    return sanitized


def redact_trajectory_record(
    record: TrajectoryRecord | Mapping[str, Any],
) -> TrajectoryRecord:
    """Return a fully redacted, hard-wall-annotated TrajectoryRecord copy."""
    base = (
        dataclasses.replace(record)
        if isinstance(record, TrajectoryRecord)
        else TrajectoryRecord.from_dict(record)
    )
    tracker = _RedactionTracker()
    tracker.merge_summary(base.redaction_summary)

    sanitized_steps = [_sanitize_step(step, tracker) for step in base.steps]
    trajectory_id = base.trajectory_id or f"traj-{_slugify(base.name)}-{uuid.uuid4().hex[:8]}"
    created_at_utc = base.created_at_utc or _utc_now_iso()
    source = base.source if base.source in VALID_SOURCES else "agent_verified"

    out = TrajectoryRecord(
        schema_version=SCHEMA_VERSION,
        trajectory_id=trajectory_id,
        name=base.name or "trajectory",
        source=source,
        created_at_utc=created_at_utc,
        steps=sanitized_steps,
        redaction_summary=tracker.to_summary(),
        provenance_sha256="",
    )
    out.provenance_sha256 = _compute_provenance_sha256(out.to_dict())
    return out


class TrajectoryRecorder:
    """Records Ghost Hands steps with immediate pre-persistence redaction."""

    def __init__(
        self,
        *,
        name: str = "trajectory",
        source: str = "agent_verified",
        trajectory_id: str | None = None,
        output_dir: str | Path | None = None,
    ) -> None:
        if source not in VALID_SOURCES:
            raise ValueError(
                f"Invalid source {source!r}; expected one of {VALID_SOURCES}."
            )
        self.name = name or "trajectory"
        self.source = source
        self.trajectory_id = (
            trajectory_id
            if trajectory_id
            else f"traj-{_slugify(self.name)}-{uuid.uuid4().hex[:8]}"
        )
        self.created_at_utc = _utc_now_iso()
        self.output_dir = Path(output_dir) if output_dir is not None else DEFAULT_TRAJECTORIES_SUBDIR
        self._steps: list[TrajectoryStep] = []
        self._tracker = _RedactionTracker()

    @property
    def steps(self) -> list[TrajectoryStep]:
        return list(self._steps)

    def record_step(
        self,
        *,
        phase: str = "act",
        action: str = "",
        selector: str = "",
        uia_anchor: Mapping[str, Any] | None = None,
        dom_anchor: Mapping[str, Any] | None = None,
        hotkey: str = "",
        url: str = "",
        value: Any = "",
        input_name: str = "",
        is_secret: bool = False,
        expected_post_state: Mapping[str, Any] | None = None,
        verified_delta: Mapping[str, Any] | None = None,
        requires_tier_b_pause: bool = False,
        hard_wall_id: str = "",
        timestamp_utc: str = "",
        metadata: Mapping[str, Any] | None = None,
        index: int | None = None,
    ) -> TrajectoryStep:
        """Record a single step after redaction and hard-wall detection."""
        if phase not in VALID_PHASES:
            raise ValueError(
                f"Invalid phase {phase!r}; expected one of {VALID_PHASES}."
            )
        step_index = len(self._steps) if index is None else int(index)
        raw_step = TrajectoryStep(
            index=step_index,
            phase=phase,
            action=action,
            selector=selector,
            uia_anchor=dict(uia_anchor or {}),
            dom_anchor=dict(dom_anchor or {}),
            hotkey=hotkey,
            url=url,
            value="" if value is None else (value if isinstance(value, str) else str(value)),
            input_name=input_name,
            is_secret=bool(is_secret),
            expected_post_state=dict(expected_post_state or {}),
            verified_delta=dict(verified_delta or {}),
            requires_tier_b_pause=bool(requires_tier_b_pause),
            hard_wall_id=hard_wall_id,
            timestamp_utc=timestamp_utc or _utc_now_iso(),
            metadata=dict(metadata or {}),
        )
        # Preserve raw byte payloads if passed as value so _sanitize_step tags media.
        if isinstance(value, (bytes, bytearray, memoryview)):
            raw_step.value = value  # type: ignore[assignment]
        sanitized = _sanitize_step(raw_step, self._tracker)
        self._steps.append(sanitized)
        return sanitized

    def record_from_mapping(self, data: Mapping[str, Any]) -> TrajectoryStep:
        """Record a step from an arbitrary mapping payload."""
        phase = str(data.get("phase", "act") or "act")
        if phase not in VALID_PHASES:
            phase = "act"
        return self.record_step(
            phase=phase,
            action=str(data.get("action", "") or ""),
            selector=str(data.get("selector", "") or ""),
            uia_anchor=data.get("uia_anchor") if isinstance(data.get("uia_anchor"), Mapping) else None,
            dom_anchor=data.get("dom_anchor") if isinstance(data.get("dom_anchor"), Mapping) else None,
            hotkey=str(data.get("hotkey", "") or ""),
            url=str(data.get("url", "") or ""),
            value=data.get("value", ""),
            input_name=str(data.get("input_name", "") or ""),
            is_secret=bool(data.get("is_secret", False)),
            expected_post_state=(
                data.get("expected_post_state")
                if isinstance(data.get("expected_post_state"), Mapping)
                else None
            ),
            verified_delta=(
                data.get("verified_delta")
                if isinstance(data.get("verified_delta"), Mapping)
                else None
            ),
            requires_tier_b_pause=bool(data.get("requires_tier_b_pause", False)),
            hard_wall_id=str(data.get("hard_wall_id", "") or ""),
            timestamp_utc=str(data.get("timestamp_utc", "") or ""),
            metadata=data.get("metadata") if isinstance(data.get("metadata"), Mapping) else None,
            index=data.get("index"),
        )

    def build_record(self) -> TrajectoryRecord:
        """Build a redacted, hard-wall-annotated TrajectoryRecord with SHA-256."""
        raw_record = TrajectoryRecord(
            schema_version=SCHEMA_VERSION,
            trajectory_id=self.trajectory_id,
            name=self.name,
            source=self.source,
            created_at_utc=self.created_at_utc,
            steps=[TrajectoryStep.from_dict(s.to_dict()) for s in self._steps],
            redaction_summary=self._tracker.to_summary(),
            provenance_sha256="",
        )
        return redact_trajectory_record(raw_record)

    def save(self, path: str | Path | None = None) -> Path:
        """Atomically persist the redacted trajectory record as JSON."""
        record = self.build_record()
        target_raw: str | Path
        if path is None:
            target_raw = self.output_dir / f"{record.trajectory_id}.trajectory.json"
        else:
            target_raw = path

        target = validate_trajectory_output_path(target_raw)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(record.to_dict(), indent=2, sort_keys=False) + "\n"

        fd, tmp_name = tempfile.mkstemp(
            dir=str(target.parent),
            prefix=".traj-",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

        return target

    @classmethod
    def load(cls, path: str | Path) -> TrajectoryRecord:
        """Load and return a TrajectoryRecord from a JSON file."""
        return load_trajectory(path)


def load_trajectory(path: str | Path) -> TrajectoryRecord:
    """Load a TrajectoryRecord from disk."""
    target = validate_trajectory_output_path(path)
    with target.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, Mapping):
        raise TypeError(f"Expected JSON object in trajectory file: {target}")
    return TrajectoryRecord.from_dict(data)
