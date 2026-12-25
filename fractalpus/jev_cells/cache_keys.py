"""Egress scrubbing, secret redaction, state digesting, and judgment cache keys."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import re
from typing import Any
import urllib.parse

from .transport_retry import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    MAX_NESTING_DEPTH,
    _DEFAULT_CALLER_SCOPE,
    _normalize_endpoint,
)

_AUTH_HEADER_RE = re.compile(r"(?i)authorization\s*(?::|%3a)[^\r\n]*")
_BEARER_TOKEN_RE = re.compile(r"(?i)\bbearer(?:\s+|%20|\+)[^\s\"'&;,\]\)]+")


def _redact_secrets(text: str, *, extra_secrets: Sequence[str] = ()) -> str:
    """Redact raw/URL-encoded secrets, Authorization headers, and Bearer tokens."""
    redacted = text
    variants: list[str] = []
    seen: set[str] = set()
    for secret in extra_secrets:
        if not secret:
            continue
        for candidate in (
            secret,
            urllib.parse.quote(secret, safe=""),
            urllib.parse.quote_plus(secret),
        ):
            if candidate and candidate not in seen:
                seen.add(candidate)
                variants.append(candidate)
    variants.sort(key=len, reverse=True)
    for variant in variants:
        redacted = redacted.replace(variant, "[REDACTED]")
    redacted = _AUTH_HEADER_RE.sub("[REDACTED AUTH HEADER]", redacted)
    redacted = _BEARER_TOKEN_RE.sub("Bearer [REDACTED]", redacted)
    return redacted


def _redact_secret(text: str, secret: str) -> str:
    """Redact any occurrence of the API key or Bearer header from text."""
    return _redact_secrets(text, extra_secrets=(secret,) if secret else ())


_SENSITIVE_KEY_NAMES: frozenset[str] = frozenset({
    "cookie",
    "cookies",
    "set-cookie",
    "set_cookie",
    "authorization",
    "api_key",
    "apikey",
    "secret",
    "password",
    "passwd",
    "access_token",
    "refresh_token",
    "id_token",
    "auth_token",
    "jwt",
    "bearer",
})
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_COOKIE_LINE_RE = re.compile(r"(?i)\b(?:set-)?cookie\s*:[^\r\n]*")
_API_KEY_PREFIX_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{16,}|gho_[A-Za-z0-9]{16,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16}|"
    r"xox[baprs]-[A-Za-z0-9-]{10,})\b"
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(token|secret|password|passwd|api_key|apikey)\s*=\s*([^\s\"'&;,\]\)]+)"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_WIN_USER_PATH_RE = re.compile(r"(?i)([A-Z]:[\\/]+Users[\\/]+)([^\\/\s\"'&;,]+)")
_POSIX_USER_PATH_RE = re.compile(r"(/(?:Users|home)/)([^/\s\"'&;,]+)")


def scrub_egress_text(text: str, *, extra_secrets: Sequence[str] = ()) -> str:
    """Scrub PII, secrets, cookies, tokens, and local user paths from outbound text."""
    if not text:
        return text
    out = _redact_secrets(text, extra_secrets=extra_secrets)
    out = _JWT_RE.sub("[REDACTED_JWT]", out)
    out = _COOKIE_LINE_RE.sub("[REDACTED_COOKIE]", out)
    out = _API_KEY_PREFIX_RE.sub("[REDACTED]", out)
    out = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", out)
    out = _EMAIL_RE.sub("[REDACTED_EMAIL]", out)

    userprofile = os.environ.get("USERPROFILE", "")
    if userprofile:
        out = out.replace(userprofile, "<USERPROFILE>")
        out = out.replace(userprofile.replace("\\", "/"), "<USERPROFILE>")
    try:
        home_str = str(Path.home())
        if home_str:
            out = out.replace(home_str, "<USERPROFILE>")
            out = out.replace(home_str.replace("\\", "/"), "<USERPROFILE>")
    except Exception:
        pass
    out = _WIN_USER_PATH_RE.sub(r"\1<user>", out)
    out = _POSIX_USER_PATH_RE.sub(r"\1<user>", out)
    return out


def scrub_egress_payload(obj: Any, *, extra_secrets: Sequence[str] = ()) -> Any:
    """Recursively scrub sensitive keys and PII/secret strings without mutating inputs."""
    if isinstance(obj, str):
        return scrub_egress_text(obj, extra_secrets=extra_secrets)
    if isinstance(obj, Mapping):
        cleaned: dict[Any, Any] = {}
        for k, v in obj.items():
            if isinstance(k, str) and k.strip().lower() in _SENSITIVE_KEY_NAMES:
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = scrub_egress_payload(v, extra_secrets=extra_secrets)
        return cleaned
    if isinstance(obj, list):
        return [scrub_egress_payload(item, extra_secrets=extra_secrets) for item in obj]
    if isinstance(obj, tuple):
        return tuple(scrub_egress_payload(item, extra_secrets=extra_secrets) for item in obj)
    return copy.deepcopy(obj)


def _check_depth_and_finiteness(obj: Any, depth: int = 0) -> None:
    """Validate nesting depth and ensure all numeric values are finite."""
    if depth > MAX_NESTING_DEPTH:
        raise ValueError(f"nesting depth exceeds {MAX_NESTING_DEPTH}")
    if isinstance(obj, bool) or obj is None or isinstance(obj, str):
        return
    if isinstance(obj, (int, float)):
        if not math.isfinite(obj):
            raise ValueError("non-finite numeric value")
        return
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if not isinstance(k, str):
                raise ValueError("mapping keys must be strings")
            _check_depth_and_finiteness(v, depth + 1)
        return
    if isinstance(obj, (list, tuple)):
        for item in obj:
            _check_depth_and_finiteness(item, depth + 1)
        return
    raise ValueError(f"unsupported value type: {type(obj).__name__}")


def compute_state_digest(
    state: Mapping[str, Any],
    image_digests: Sequence[Mapping[str, Any]] | None = None,
) -> str:
    """Compute a canonical sorted-JSON SHA-256 hex digest for state (and optional image_digests)."""
    if image_digests:
        sorted_digests = sorted(
            (dict(d) for d in image_digests),
            key=lambda d: json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
        )
        digest_input: Any = {"state": state, "image_digests": sorted_digests}
    else:
        digest_input = state
    canonical = json.dumps(
        digest_input,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _canonicalize_question_preserving_choice_order(q_body: Mapping[str, Any]) -> dict[str, Any]:
    """Canonicalize a question body while preserving choice criteria order."""
    out = copy.deepcopy(dict(q_body))
    if out.get("type") == "choice" and "criteria" in out:
        criteria = out["criteria"]
        if isinstance(criteria, Mapping):
            out["criteria"] = [[k, v] for k, v in criteria.items()]
        elif isinstance(criteria, Sequence) and not isinstance(criteria, (str, bytes)):
            out["criteria"] = list(criteria)
    return out


def compute_judgment_cache_key(
    state: Mapping[str, Any] | None = None,
    questions: Sequence[Mapping[str, Any]] | Mapping[str, Mapping[str, Any]] = (),
    *,
    state_digest: str | None = None,
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    long_context: bool = False,
    verify_order: bool = False,
    caller_scope: str | None = None,
    rubric_version: str | None = None,
    evidence_id: str | None = None,
    region_revision: str | None = None,
    assets: Mapping[str, Any] | None = None,
    enable_images: bool = False,
) -> str:
    """Compute a versioned, order-preserving judgment cache key."""
    if state_digest is None:
        if state is None:
            raise ValueError("either state or state_digest must be provided")
        state_digest = compute_state_digest(state)
    assets_copy: dict[str, Any] | None = None
    if assets is not None:
        if not isinstance(assets, Mapping):
            raise TypeError("assets must be a mapping")
        if assets:
            assets_copy = copy.deepcopy(dict(assets))
    effective_scope = _DEFAULT_CALLER_SCOPE if caller_scope is None else str(caller_scope)
    q_entries: list[dict[str, Any]] = []
    if isinstance(questions, Mapping):
        for qid, q_body in questions.items():
            q_entries.append({
                "id": str(qid),
                "payload": _canonicalize_question_preserving_choice_order(q_body),
            })
    else:
        for idx, q in enumerate(questions):
            q_copy = copy.deepcopy(dict(q))
            qid = str(q_copy.pop("id", f"q_{idx}"))
            q_entries.append({
                "id": qid,
                "payload": _canonicalize_question_preserving_choice_order(q_copy),
            })

    key_material: dict[str, Any] = {
        "v": 2,
        "state_digest": state_digest,
        "evidence_id": evidence_id,
        "region_revision": region_revision,
        "model": model,
        "endpoint": _normalize_endpoint(base_url),
        "long_context": bool(long_context),
        "verify_order": bool(verify_order),
        "rubric_version": rubric_version,
        "caller_scope": effective_scope,
        "questions": q_entries,
    }
    if assets_copy:
        key_material["assets"] = assets_copy
    if bool(enable_images):
        key_material["enable_images"] = True
    canonical = json.dumps(
        key_material,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"jev:judgment:v2:{digest}"


def _sha256_json(obj: Any) -> str:
    """Compute canonical JSON SHA-256 hex digest for receipt linkage."""
    canonical = json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
