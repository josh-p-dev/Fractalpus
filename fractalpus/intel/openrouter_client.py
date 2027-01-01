"""Embedded OpenRouter DeepSeek V4.1-1214 System-2 client (pure Python 3.10+ stdlib)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

from fractalpus.budget.ledger import (
    DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
    OPENROUTER_DEEPSEEK_V41_1214_ALIAS,
    OPENROUTER_DEEPSEEK_V41_1214_BATCH_INPUT_USD_PER_1M,
    OPENROUTER_DEEPSEEK_V41_1214_BATCH_MODEL,
    OPENROUTER_DEEPSEEK_V41_1214_BATCH_OUTPUT_USD_PER_1M,
    OPENROUTER_DEEPSEEK_V41_1214_CONTEXT_WINDOW,
    OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
    OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    OPENROUTER_DEEPSEEK_V41_1214_OUTPUT_USD_PER_1M,
    OPENROUTER_DEEPSEEK_V41_1214_TEE_MODEL,
    OPENROUTER_ENDPOINT,
    BudgetLedger,
    InsufficientBudgetError,
    estimate_openrouter_cost_usd,
)
from fractalpus.infra.resilience import (
    CircuitConfig,
    CircuitOpenError,
    CircuitRegistry,
    ErrorClass,
    _extract_retry_after,
    _extract_status_code,
    classify_error,
)
from fractalpus.intel.provider_router import (
    QUALITY_FAILURE,
    TRANSPORT_402,
    TRANSPORT_429,
    ProviderHealthTracker,
    classify_transport_outcome,
    normalize_budget_policy,
    select_provider_route,
)

_LOGGER = logging.getLogger(__name__)


def key_fingerprint(api_key: str | None) -> str:
    """Return an opaque SHA-256 fingerprint for telemetry (zero key-prefix logging)."""
    if not api_key:
        return "none"
    digest = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    return f"sha256:{digest[:12]}"

OPENROUTER_REFERER = "https://github.com/josh-p-dev/Fractalpus"
OPENROUTER_TITLE = "Fractalpus"
DEFAULT_SECRETS_PATH = Path.home() / ".fractalpus" / "secrets.json"
DEFAULT_LOCAL_CONFIG_REL_PATH = Path(".ops") / "fractalpus.local.json"
DEFAULT_CACHE_REL_PATH = Path(".ops") / "cache" / "intel_cache.sqlite"
DEFAULT_BUDGET_REL_PATH = Path(".ops") / "budget.sqlite"

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Authorization Bearer tokens
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{8,}"), "Bearer [REDACTED]"),
    # OpenRouter / OpenAI / Anthropic / generic sk- keys
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"), "[REDACTED_API_KEY]"),
    # Google API keys
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{12,}\b"), "[REDACTED_API_KEY]"),
    # GitHub tokens
    (re.compile(r"\bghp_[A-Za-z0-9]{12,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}\b"), "[REDACTED_TOKEN]"),
    # Slack bot tokens
    (re.compile(r"\bxoxb-[A-Za-z0-9\-]{10,}\b"), "[REDACTED_TOKEN]"),
    # .env style secret assignments (KEY=, TOKEN=, SECRET=, PASSWORD=)
    (
        re.compile(
            r"(?im)^([A-Z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PRIVATE_KEY)[A-Z0-9_]*\s*=\s*)([^\s#\"']+|\"[^\"]*\"|'[^']*')"
        ),
        r"\1[REDACTED_ENV]",
    ),
    # Windows user home paths: C:\Users\<name> or C:/Users/<name>
    (re.compile(r"(?i)[A-Z]:[\\/]Users[\\/][^\\/\s\"']+"), "<USER_HOME>"),
    # macOS / Linux user home paths
    (re.compile(r"/Users/[^/\s\"']+"), "<USER_HOME>"),
    (re.compile(r"/home/[^/\s\"']+"), "<USER_HOME>"),
)


def redact_egress_text(text: str) -> str:
    """Strip API keys, tokens, .env secrets, and local user-home prefixes before HTTP egress."""
    if not text:
        return text
    cleaned = text
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def _redact_messages(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    redacted: list[dict[str, Any]] = []
    for msg in messages:
        copied = dict(msg)
        content = copied.get("content")
        if isinstance(content, str):
            copied["content"] = redact_egress_text(content)
        elif isinstance(content, Sequence) and not isinstance(content, (bytes, bytearray)):
            redacted_parts: list[Any] = []
            for part in content:
                if isinstance(part, Mapping):
                    part_copy = dict(part)
                    if part_copy.get("type") == "text" and isinstance(part_copy.get("text"), str):
                        part_copy["text"] = redact_egress_text(part_copy["text"])
                    redacted_parts.append(part_copy)
                else:
                    redacted_parts.append(part)
            copied["content"] = redacted_parts
        redacted.append(copied)
    return redacted


ALLOWED_IMAGE_MIME_TYPES: frozenset[str] = frozenset({
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
})
ALLOWED_VIDEO_MIME_TYPES: frozenset[str] = frozenset({
    "video/mp4",
    "video/webm",
    "video/mpeg",
    "video/quicktime",
    "video/mov",
})
ALLOWED_AUDIO_FORMATS: frozenset[str] = frozenset({
    "wav",
    "mp3",
    "ogg",
    "flac",
    "m4a",
})
_ALLOWED_IMAGE_DETAILS: frozenset[str] = frozenset({"auto", "low", "high"})
_EXT_TO_IMAGE_MIME: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
_EXT_TO_VIDEO_MIME: dict[str, str] = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mpeg": "video/mpeg",
    ".mpg": "video/mpeg",
    ".mov": "video/quicktime",
}
_AUDIO_FORMAT_ALIASES: dict[str, str] = {
    "wave": "wav",
    "x-wav": "wav",
    "mpeg": "mp3",
    "x-m4a": "m4a",
    "mp4": "m4a",
}


def _normalize_mime(mime_type: str | None) -> str | None:
    if mime_type is None:
        return None
    cleaned = mime_type.strip().lower().split(";", 1)[0].strip()
    return cleaned or None


def _encode_media_to_url(
    source: str | Path | bytes | bytearray | memoryview,
    *,
    mime_type: str | None,
    allowed_mimes: frozenset[str],
    ext_to_mime: Mapping[str, str],
    media_label: str,
) -> str:
    """Resolve raw bytes, Path, data: URI, or http(s):// URL into a validated URL/data URI."""
    norm_mime = _normalize_mime(mime_type)
    if isinstance(source, str):
        stripped = source.strip()
        if not stripped:
            raise ValueError(f"{media_label} source must be non-empty")
        if stripped.startswith(("http://", "https://")):
            return stripped
        if stripped.startswith("data:"):
            header, sep, _payload = stripped.partition(",")
            if not sep or ";base64" not in header.lower():
                raise ValueError(f"{media_label} data URI must be base64-encoded")
            uri_mime = _normalize_mime(header[5:].split(";", 1)[0])
            if uri_mime not in allowed_mimes:
                raise ValueError(
                    f"Unsupported {media_label} MIME type: {uri_mime!r} (allowed: {sorted(allowed_mimes)})"
                )
            return stripped
        source = Path(stripped)

    if isinstance(source, Path):
        raw = source.read_bytes()
        resolved_mime = norm_mime or ext_to_mime.get(source.suffix.lower())
        if resolved_mime not in allowed_mimes:
            raise ValueError(
                f"Unsupported {media_label} MIME type: {resolved_mime!r} (allowed: {sorted(allowed_mimes)})"
            )
        encoded = base64.b64encode(raw).decode("ascii")
        return f"data:{resolved_mime};base64,{encoded}"

    if isinstance(source, (bytes, bytearray, memoryview)):
        if norm_mime not in allowed_mimes:
            raise ValueError(
                f"Unsupported or missing {media_label} MIME type: {norm_mime!r} (allowed: {sorted(allowed_mimes)})"
            )
        encoded = base64.b64encode(bytes(source)).decode("ascii")
        return f"data:{norm_mime};base64,{encoded}"

    raise TypeError(f"Unsupported {media_label} source type: {type(source).__name__}")


def build_image_url_block(
    source: str | Path | bytes | bytearray | memoryview,
    *,
    mime_type: str | None = None,
    detail: str = "auto",
) -> dict[str, Any]:
    """Build an OpenRouter/OpenAI-compatible ``image_url`` multimodal content block."""
    norm_detail = str(detail or "auto").strip().lower()
    if norm_detail not in _ALLOWED_IMAGE_DETAILS:
        raise ValueError(
            f"Unsupported image detail: {detail!r} (allowed: {sorted(_ALLOWED_IMAGE_DETAILS)})"
        )
    url = _encode_media_to_url(
        source,
        mime_type=mime_type,
        allowed_mimes=ALLOWED_IMAGE_MIME_TYPES,
        ext_to_mime=_EXT_TO_IMAGE_MIME,
        media_label="image",
    )
    return {
        "type": "image_url",
        "image_url": {"url": url, "detail": norm_detail},
    }


def build_video_url_block(
    source: str | Path | bytes | bytearray | memoryview,
    *,
    mime_type: str | None = None,
) -> dict[str, Any]:
    """Build an OpenRouter/OpenAI-compatible ``video_url`` multimodal content block."""
    url = _encode_media_to_url(
        source,
        mime_type=mime_type,
        allowed_mimes=ALLOWED_VIDEO_MIME_TYPES,
        ext_to_mime=_EXT_TO_VIDEO_MIME,
        media_label="video",
    )
    return {
        "type": "video_url",
        "video_url": {"url": url},
    }


def build_input_audio_block(
    data: str | Path | bytes | bytearray | memoryview,
    *,
    audio_format: str = "wav",
) -> dict[str, Any]:
    """Build an OpenRouter/OpenAI-compatible ``input_audio`` multimodal content block."""
    raw_fmt = str(audio_format or "").strip().lower().lstrip(".")
    resolved_fmt = _AUDIO_FORMAT_ALIASES.get(raw_fmt, raw_fmt)

    if isinstance(data, Path):
        if not resolved_fmt and data.suffix:
            ext = data.suffix.lower().lstrip(".")
            resolved_fmt = _AUDIO_FORMAT_ALIASES.get(ext, ext)
        b64_data = base64.b64encode(data.read_bytes()).decode("ascii")
    elif isinstance(data, (bytes, bytearray, memoryview)):
        b64_data = base64.b64encode(bytes(data)).decode("ascii")
    elif isinstance(data, str):
        stripped = data.strip()
        if not stripped:
            raise ValueError("audio data must be non-empty")
        if stripped.startswith("data:"):
            header, sep, payload = stripped.partition(",")
            if not sep or ";base64" not in header.lower():
                raise ValueError("audio data URI must be base64-encoded")
            uri_mime = _normalize_mime(header[5:].split(";", 1)[0]) or ""
            if uri_mime.startswith("audio/"):
                sub = uri_mime[6:]
                resolved_fmt = _AUDIO_FORMAT_ALIASES.get(sub, sub)
            b64_data = payload.strip()
        else:
            b64_data = stripped
    else:
        raise TypeError(f"Unsupported audio data type: {type(data).__name__}")

    if resolved_fmt not in ALLOWED_AUDIO_FORMATS:
        raise ValueError(
            f"Unsupported audio format: {resolved_fmt!r} (allowed: {sorted(ALLOWED_AUDIO_FORMATS)})"
        )
    return {
        "type": "input_audio",
        "input_audio": {"data": b64_data, "format": resolved_fmt},
    }


def build_multimodal_message(
    role: str,
    text: str | None = None,
    *,
    images: Sequence[Any] = (),
    videos: Sequence[Any] = (),
    audios: Sequence[Any] = (),
) -> dict[str, Any]:
    """Build a chat message with text + validated multimodal content blocks."""
    parts: list[dict[str, Any]] = []
    if text is not None:
        parts.append({"type": "text", "text": str(text)})
    for img in images:
        if isinstance(img, Mapping) and img.get("type") == "image_url":
            parts.append(dict(img))
        else:
            parts.append(build_image_url_block(img))
    for vid in videos:
        if isinstance(vid, Mapping) and vid.get("type") == "video_url":
            parts.append(dict(vid))
        else:
            parts.append(build_video_url_block(vid))
    for aud in audios:
        if isinstance(aud, Mapping) and aud.get("type") == "input_audio":
            parts.append(dict(aud))
        else:
            parts.append(build_input_audio_block(aud))
    return {"role": str(role), "content": parts}


def _read_key_file(path_value: str | Path | None) -> str | None:
    if not path_value:
        return None
    try:
        p = Path(str(path_value)).expanduser()
        if not p.is_file():
            return None
        raw = p.read_text(encoding="utf-8").strip()
        return raw or None
    except OSError:
        return None


def _read_hkcu_env_var(name: str) -> str | None:
    if os.name != "nt":
        return None
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as reg_key:
            value, _reg_type = winreg.QueryValueEx(reg_key, name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    except OSError:
        return None
    return None


def resolve_openrouter_key(
    secrets_path: Path | str | None = None,
    *,
    local_config_path: Path | str | None = DEFAULT_LOCAL_CONFIG_REL_PATH,
    allow_registry_fallback: bool = True,
) -> str | None:
    """Resolve OpenRouter API key (jev_adapter parity) without logging or printing it.

    Order:
      1. ``OPENROUTER_API_KEY`` env
      2. ``OPENROUTER_API_KEY_FILE`` env
      3. ``.ops/fractalpus.local.json`` (``openrouter_key_file`` / ``openrouter_api_key``)
      4. ``~/.fractalpus/secrets.json`` (``openrouter_api_key`` / ``openrouter_key_file``)
      5. Windows ``HKCU\\Environment`` registry fallback (``OPENROUTER_API_KEY`` / ``OPENROUTER_API_KEY_FILE``)
    """
    env_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if env_key:
        return env_key

    env_key_file = os.environ.get("OPENROUTER_API_KEY_FILE", "").strip()
    if env_key_file:
        from_env_file = _read_key_file(env_key_file)
        if from_env_file:
            return from_env_file

    if local_config_path is not None:
        local_cfg = Path(local_config_path)
        if local_cfg.is_file():
            try:
                cfg_data = json.loads(local_cfg.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                cfg_data = None
            if isinstance(cfg_data, dict):
                from_local_file = _read_key_file(cfg_data.get("openrouter_key_file"))
                if from_local_file:
                    return from_local_file
                raw_local = cfg_data.get("openrouter_api_key")
                if isinstance(raw_local, str) and raw_local.strip():
                    return raw_local.strip()

    target = Path(secrets_path) if secrets_path is not None else DEFAULT_SECRETS_PATH
    if target.is_file():
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = None
        if isinstance(data, dict):
            raw = data.get("openrouter_api_key")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
            from_secret_file = _read_key_file(data.get("openrouter_key_file"))
            if from_secret_file:
                return from_secret_file

    if allow_registry_fallback:
        reg_key = _read_hkcu_env_var("OPENROUTER_API_KEY")
        if reg_key:
            return reg_key
        reg_file = _read_hkcu_env_var("OPENROUTER_API_KEY_FILE")
        if reg_file:
            from_reg_file = _read_key_file(reg_file)
            if from_reg_file:
                return from_reg_file

    return None


def save_openrouter_key(api_key: str, secrets_path: Path | str | None = None) -> Path:
    """Persist OpenRouter API key to ~/.fractalpus/secrets.json (0o600 on POSIX)."""
    cleaned = api_key.strip()
    if not cleaned:
        raise ValueError("API key must be a non-empty string")
    target = Path(secrets_path) if secrets_path is not None else DEFAULT_SECRETS_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, Any] = {}
    if target.is_file():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, json.JSONDecodeError):
            existing = {}
    existing["openrouter_api_key"] = cleaned
    payload = json.dumps(existing, indent=2, sort_keys=True) + "\n"
    target.write_text(payload, encoding="utf-8")
    if os.name == "posix":
        os.chmod(target, 0o600)
    return target


@dataclass(frozen=True, slots=True)
class IntelResult:
    """Structured result from an embedded OpenRouter System-2 call."""

    ok: bool
    text: str = ""
    parsed_json: Any = None
    model: str = OPENROUTER_DEEPSEEK_V41_1214_MODEL
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    cache_hit: bool = False
    coalesced: bool = False
    latency_ms: float = 0.0
    fallback_used: bool = False
    error: str | None = None
    error_category: str | None = None
    status_code: int | None = None
    retry_after_s: float | None = None
    affects_quality_score: bool = False
    tool_trace: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "text": self.text,
            "parsed_json": self.parsed_json,
            "model": self.model,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "estimated_cost_usd": self.estimated_cost_usd,
            "cache_hit": self.cache_hit,
            "coalesced": self.coalesced,
            "latency_ms": round(self.latency_ms, 3),
            "fallback_used": self.fallback_used,
            "error": self.error,
            "error_category": self.error_category,
            "status_code": self.status_code,
            "retry_after_s": self.retry_after_s,
            "affects_quality_score": self.affects_quality_score,
            "tool_trace": list(self.tool_trace),
        }


_EPHEMERAL_CACHE_KEYS = frozenset({
    "timestamp",
    "created_at",
    "updated_at",
    "request_id",
    "trace_id",
    "nonce",
    "api_key",
    "authorization",
    "headers",
    "x-request-id",
})


def _hash_media_str(value: str) -> str:
    return f"sha256:{hashlib.sha256(value.encode('utf-8')).hexdigest()}"


def _canonicalize_cache_value(value: Any) -> Any:
    """Normalize nested request payloads for deterministic, secret-free SHA-256 hashing."""
    if isinstance(value, str):
        return redact_egress_text(value)
    if isinstance(value, Mapping):
        block_type = value.get("type")
        if block_type in {"image_url", "video_url"}:
            inner = value.get(block_type)
            if isinstance(inner, Mapping):
                canon_inner: dict[str, Any] = {}
                for k in sorted(inner.keys(), key=lambda x: str(x)):
                    k_str = str(k)
                    v = inner[k]
                    if v is None:
                        continue
                    if k_str == "url" and isinstance(v, str):
                        canon_inner[k_str] = _hash_media_str(v)
                    else:
                        canon_inner[k_str] = _canonicalize_cache_value(v)
                return {"type": block_type, block_type: canon_inner}
        if block_type == "input_audio":
            inner = value.get("input_audio")
            if isinstance(inner, Mapping):
                canon_inner = {}
                for k in sorted(inner.keys(), key=lambda x: str(x)):
                    k_str = str(k)
                    v = inner[k]
                    if v is None:
                        continue
                    if k_str == "data" and isinstance(v, str):
                        canon_inner[k_str] = _hash_media_str(v)
                    else:
                        canon_inner[k_str] = _canonicalize_cache_value(v)
                return {"type": "input_audio", "input_audio": canon_inner}
        cleaned: dict[str, Any] = {}
        for k in sorted(value.keys(), key=lambda x: str(x)):
            k_str = str(k)
            if k_str.strip().lower() in _EPHEMERAL_CACHE_KEYS:
                continue
            v = value[k]
            if v is None:
                continue
            cleaned[k_str] = _canonicalize_cache_value(v)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_canonicalize_cache_value(item) for item in value]
    return value


def compute_cache_key(payload: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-256 key over canonical normalized request inputs.

    Excludes ephemeral timestamps/request IDs and redacts secrets (Bucket-A hygiene).
    """
    normalized = _canonicalize_cache_value(payload)
    canonical = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _compute_cache_entry_digest(
    *,
    cache_key: str,
    model: str,
    response_text: str,
    input_tokens: int,
    output_tokens: int,
) -> str:
    """Compute a deterministic SHA-256 integrity digest over canonical cache entry fields."""
    canonical = json.dumps(
        {
            "cache_key": cache_key,
            "model": model,
            "response_text": response_text,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _atomic_replace_with_retry(
    src: Path,
    dst: Path,
    *,
    max_attempts: int = 20,
    base_delay_s: float = 0.005,
) -> None:
    """Atomically replace ``dst`` with ``src``, retrying transient Windows sharing violations."""
    last_exc: OSError | None = None
    for attempt in range(max_attempts):
        try:
            os.replace(str(src), str(dst))
            return
        except (PermissionError, OSError) as exc:
            winerr = getattr(exc, "winerror", None)
            if isinstance(exc, PermissionError) or winerr in (5, 32, 33):
                last_exc = exc
                time.sleep(min(0.1, base_delay_s * (attempt + 1)))
                continue
            raise
    if last_exc is not None:
        raise last_exc


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    """Write JSON atomically via same-directory temp file + Windows-safe os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(data, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.stem[:12]}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(encoded)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        _atomic_replace_with_retry(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _read_json_with_retry(
    path: Path,
    *,
    max_attempts: int = 5,
    base_delay_s: float = 0.005,
) -> dict[str, Any] | None:
    """Read a JSON cache file safely, retrying transient Windows sharing locks."""
    if not path.is_file():
        return None
    for attempt in range(max_attempts):
        try:
            raw = path.read_text(encoding="utf-8")
            decoded = json.loads(raw)
            return decoded if isinstance(decoded, dict) else None
        except FileNotFoundError:
            return None
        except (PermissionError, OSError) as exc:
            winerr = getattr(exc, "winerror", None)
            if isinstance(exc, PermissionError) or winerr in (5, 32, 33):
                time.sleep(base_delay_s * (attempt + 1))
                continue
            return None
        except (json.JSONDecodeError, ValueError):
            return None
    return None


class _InFlightCall:
    __slots__ = ("error", "event", "result", "waiters")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Any = None
        self.error: BaseException | None = None
        self.waiters: int = 0


class SingleflightGroup:
    """Thread-safe in-process singleflight coalescer.

    When N threads concurrently invoke ``do(key, fn)`` for the same key, only
    one leader executes ``fn()`` while all waiters block on its event and
    receive the leader's result (or exception) without deadlocking or stranding.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inflight: dict[str, _InFlightCall] = {}

    def do(self, key: str, fn: Callable[[], Any]) -> tuple[Any, bool]:
        """Execute ``fn`` as leader or coalesce onto an active leader for ``key``.

        Returns ``(result, coalesced)`` where ``coalesced`` is ``False`` for the
        leader and ``True`` for coalesced waiters.
        """
        with self._lock:
            existing = self._inflight.get(key)
            if existing is not None:
                existing.waiters += 1
                is_leader = False
                call = existing
            else:
                call = _InFlightCall()
                self._inflight[key] = call
                is_leader = True

        if not is_leader:
            call.event.wait()
            if call.error is not None:
                raise call.error
            return call.result, True

        try:
            res = fn()
            call.result = res
            return res, False
        except BaseException as exc:
            call.error = exc
            raise
        finally:
            with self._lock:
                self._inflight.pop(key, None)
            call.event.set()


_SHARED_SINGLEFLIGHT_LOCK = threading.Lock()
_SHARED_SINGLEFLIGHT_GROUPS: dict[str, SingleflightGroup] = {}


def _get_shared_singleflight(namespace: str) -> SingleflightGroup:
    with _SHARED_SINGLEFLIGHT_LOCK:
        grp = _SHARED_SINGLEFLIGHT_GROUPS.get(namespace)
        if grp is None:
            grp = SingleflightGroup()
            _SHARED_SINGLEFLIGHT_GROUPS[namespace] = grp
        return grp


class IntelCache:
    """SHA-256 content-addressed atomic disk + SQLite cache for embedded LLM responses."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
        self._use_sqlite = self._db_path.suffix.lower() in {".sqlite", ".sqlite3", ".db"}
        if self._use_sqlite:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            self._disk_dir = self._db_path.parent / f"{self._db_path.stem}_sha256"
            self._disk_dir.mkdir(parents=True, exist_ok=True)
            self._init_db()
        else:
            self._disk_dir = self._db_path
            self._disk_dir.mkdir(parents=True, exist_ok=True)
        self._locks_dir = self._disk_dir / ".locks"
        self._locks_dir.mkdir(parents=True, exist_ok=True)
        self._io_lock = threading.RLock()

    @property
    def disk_dir(self) -> Path:
        return self._disk_dir

    def _entry_path(self, cache_key: str) -> Path:
        return self._disk_dir / f"{cache_key}.json"

    def _lock_path(self, cache_key: str) -> Path:
        return self._locks_dir / f"{cache_key}.lock"

    def try_acquire_lock(self, cache_key: str, *, stale_after_s: float = 60.0) -> Path | None:
        """Atomically acquire a cross-process lock file for ``cache_key`` (O_CREAT|O_EXCL)."""
        lock_file = self._lock_path(cache_key)
        self._locks_dir.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    meta = json.dumps({"pid": os.getpid(), "ts": time.time()}).encode("utf-8")
                    os.write(fd, meta)
                finally:
                    os.close(fd)
                return lock_file
            except FileExistsError:
                try:
                    age_s = time.time() - lock_file.stat().st_mtime
                    if age_s > max(5.0, float(stale_after_s)):
                        lock_file.unlink(missing_ok=True)
                        continue
                except OSError:
                    continue
                return None
            except OSError:
                return None
        return None

    def release_lock(self, lock_file: Path | None) -> None:
        """Release a previously acquired cross-process lock file."""
        if lock_file is None:
            return
        try:
            lock_file.unlink(missing_ok=True)
        except OSError:
            pass

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=10000;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS intel_cache (
                    cache_key TEXT PRIMARY KEY,
                    model TEXT NOT NULL,
                    response_text TEXT NOT NULL,
                    input_tokens INTEGER NOT NULL,
                    output_tokens INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    hit_count INTEGER NOT NULL DEFAULT 0
                )
                """
            )

    @staticmethod
    def make_key(payload: Mapping[str, Any]) -> str:
        return compute_cache_key(payload)

    def get(self, cache_key: str) -> dict[str, Any] | None:
        # 1. Fast atomic SHA-256 disk entry read with fail-closed integrity verification
        entry_path = self._entry_path(cache_key)
        disk_entry_present = False
        disk_entry: dict[str, Any] | None = None
        with self._io_lock:
            if entry_path.is_file():
                disk_entry_present = True
                disk_entry = _read_json_with_retry(entry_path)

        if disk_entry_present:
            valid_entry: dict[str, Any] | None = None
            if (
                isinstance(disk_entry, dict)
                and disk_entry.get("cache_key") == cache_key
                and isinstance(disk_entry.get("response_text"), str)
            ):
                stored_digest = disk_entry.get("integrity_sha256")
                if isinstance(stored_digest, str) and stored_digest:
                    try:
                        model_val = str(disk_entry.get("model") or "")
                        response_text_val = disk_entry["response_text"]
                        input_tokens_val = int(disk_entry.get("input_tokens") or 0)
                        output_tokens_val = int(disk_entry.get("output_tokens") or 0)
                        expected_digest = _compute_cache_entry_digest(
                            cache_key=cache_key,
                            model=model_val,
                            response_text=response_text_val,
                            input_tokens=input_tokens_val,
                            output_tokens=output_tokens_val,
                        )
                        if hmac.compare_digest(stored_digest, expected_digest):
                            valid_entry = {
                                "model": model_val,
                                "response_text": response_text_val,
                                "input_tokens": input_tokens_val,
                                "output_tokens": output_tokens_val,
                            }
                    except (TypeError, ValueError):
                        valid_entry = None

            if valid_entry is not None:
                if self._use_sqlite:
                    try:
                        with self._connect() as conn:
                            conn.execute(
                                "UPDATE intel_cache SET hit_count = hit_count + 1 WHERE cache_key = ?",
                                (cache_key,),
                            )
                    except sqlite3.Error:
                        pass
                return valid_entry

            # Fail closed on corrupted or tampered disk entry
            with self._io_lock:
                try:
                    entry_path.unlink(missing_ok=True)
                except OSError:
                    pass
            if self._use_sqlite:
                try:
                    with self._connect() as conn:
                        conn.execute(
                            "DELETE FROM intel_cache WHERE cache_key = ?",
                            (cache_key,),
                        )
                except sqlite3.Error:
                    pass
            return None

        # 2. Fallback to SQLite index if present
        if not self._use_sqlite:
            return None
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT model, response_text, input_tokens, output_tokens FROM intel_cache WHERE cache_key = ?",
                    (cache_key,),
                ).fetchone()
                if row is None:
                    return None
                conn.execute(
                    "UPDATE intel_cache SET hit_count = hit_count + 1 WHERE cache_key = ?",
                    (cache_key,),
                )
                return {
                    "model": str(row["model"]),
                    "response_text": str(row["response_text"]),
                    "input_tokens": int(row["input_tokens"]),
                    "output_tokens": int(row["output_tokens"]),
                }
        except sqlite3.Error:
            return None

    def put(
        self,
        cache_key: str,
        *,
        model: str,
        response_text: str,
        input_tokens: int,
        output_tokens: int,
    ) -> None:
        safe_text = redact_egress_text(response_text)
        model_str = str(model)
        in_tok = int(input_tokens)
        out_tok = int(output_tokens)
        entry_payload = {
            "cache_key": cache_key,
            "model": model_str,
            "response_text": safe_text,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "integrity_sha256": _compute_cache_entry_digest(
                cache_key=cache_key,
                model=model_str,
                response_text=safe_text,
                input_tokens=in_tok,
                output_tokens=out_tok,
            ),
            "created_at": time.time(),
        }
        with self._io_lock:
            _atomic_write_json(self._entry_path(cache_key), entry_payload)

        if not self._use_sqlite:
            return
        for attempt in range(4):
            try:
                with self._connect() as conn:
                    conn.execute(
                        """
                        INSERT INTO intel_cache (
                            cache_key, model, response_text, input_tokens, output_tokens, created_at, hit_count
                        ) VALUES (?, ?, ?, ?, ?, ?, 0)
                        ON CONFLICT(cache_key) DO UPDATE SET
                            model = excluded.model,
                            response_text = excluded.response_text,
                            input_tokens = excluded.input_tokens,
                            output_tokens = excluded.output_tokens,
                            created_at = excluded.created_at
                        """,
                        (cache_key, model, safe_text, int(input_tokens), int(output_tokens), time.time()),
                    )
                return
            except sqlite3.OperationalError:
                if attempt < 3:
                    time.sleep(0.01 * (attempt + 1))
                    continue
                return

    def stats(self) -> dict[str, Any]:
        disk_entries = sum(1 for p in self._disk_dir.glob("*.json") if p.is_file())
        if not self._use_sqlite:
            return {
                "db_path": str(self._db_path),
                "disk_dir": str(self._disk_dir),
                "entries": disk_entries,
                "disk_entries": disk_entries,
                "total_hits": 0,
            }
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS entries, COALESCE(SUM(hit_count), 0) AS total_hits FROM intel_cache"
            ).fetchone()
        return {
            "db_path": str(self._db_path),
            "disk_dir": str(self._disk_dir),
            "entries": max(disk_entries, int(row["entries"]) if row is not None else 0),
            "disk_entries": disk_entries,
            "total_hits": int(row["total_hits"]) if row is not None else 0,
        }


def _strip_json_fences(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return stripped


def normalize_daily_budget_usd(value: float | str | None) -> float | None:
    """Normalize a daily spend budget ceiling using provider_router SSOT semantics."""
    return normalize_budget_policy(value)["daily_budget_usd"]


def _parse_json_response(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        cleaned = _strip_json_fences(text)
        return json.loads(cleaned)


class OpenRouterClient:
    """Pure-stdlib OpenRouter client for embedded DeepSeek V4.1-1214 System-2 calls."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        secrets_path: Path | str | None = None,
        local_config_path: Path | str | None = DEFAULT_LOCAL_CONFIG_REL_PATH,
        allow_registry_fallback: bool = True,
        endpoint: str = OPENROUTER_ENDPOINT,
        default_model: str = OPENROUTER_DEEPSEEK_V41_1214_MODEL,
        fast_model: str = OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
        batch_model: str = OPENROUTER_DEEPSEEK_V41_1214_BATCH_MODEL,
        tee_model: str = OPENROUTER_DEEPSEEK_V41_1214_TEE_MODEL,
        fallback_alias: str = OPENROUTER_DEEPSEEK_V41_1214_ALIAS,
        cache_path: Path | str | None = DEFAULT_CACHE_REL_PATH,
        cache_enabled: bool = True,
        redact_egress: bool = True,
        fail_open: bool = True,
        timeout_seconds: float = 30.0,
        budget_ledger: BudgetLedger | None = None,
        budget_scope: str = DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
        agent_id: str = "embedded_intel",
        daily_budget_usd: float | str | None = None,
        auto_provider_routing: bool | None = None,
        circuit_registry: CircuitRegistry | None = None,
        circuit_name: str = "openrouter",
        max_retries: int = 2,
        retry_backoff_s: float = 0.25,
        telemetry_callback: Callable[[str, dict[str, Any]], None] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        singleflight_enabled: bool = True,
        provider_health: ProviderHealthTracker | None = None,
        shared_lease_dir: Path | str | None = None,
        backoff_manager: Any | None = None,
    ) -> None:
        self._explicit_api_key = api_key
        self._secrets_path = secrets_path
        self._local_config_path = local_config_path
        self._allow_registry_fallback = bool(allow_registry_fallback)
        self.endpoint = endpoint
        self.default_model = default_model
        self.fast_model = fast_model
        self.batch_model = batch_model
        self.tee_model = tee_model
        self.fallback_alias = fallback_alias
        self.cache_enabled = bool(cache_enabled)
        self.redact_egress = bool(redact_egress)
        self.fail_open = bool(fail_open)
        self.timeout_seconds = float(timeout_seconds)
        self.budget_ledger = budget_ledger
        self.budget_scope = budget_scope
        self.agent_id = agent_id
        self.daily_budget_usd: float | None = normalize_daily_budget_usd(daily_budget_usd)
        self._auto_provider_routing_explicit: bool = auto_provider_routing is not None
        self.auto_provider_routing: bool = (
            bool(auto_provider_routing) if auto_provider_routing is not None else True
        )
        self._circuit_registry: CircuitRegistry = (
            circuit_registry if circuit_registry is not None else CircuitRegistry()
        )
        self.circuit_name = str(circuit_name or "openrouter")
        self._circuit_breaker = self._circuit_registry.get(
            self.circuit_name,
            CircuitConfig.for_provider(),
        )
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_s = max(0.0, float(retry_backoff_s))
        self._telemetry_callback = telemetry_callback
        self._sleep_fn: Callable[[float], None] = sleep_fn
        self.singleflight_enabled = bool(singleflight_enabled)
        self._external_provider_health = provider_health is not None
        self.provider_health: ProviderHealthTracker = (
            provider_health if provider_health is not None else ProviderHealthTracker()
        )
        self.shared_lease_dir: Path | str | None = shared_lease_dir
        self._shared_backoff: Any | None = backoff_manager
        self._accounting_lock = threading.Lock()
        self._reserved_usd: float = 0.0
        self.total_input_tokens: int = 0
        self.total_output_tokens: int = 0
        self.total_spent_usd: float = 0.0
        self.total_requests: int = 0
        self.cache_hits: int = 0
        self.singleflight_coalesced: int = 0
        self._cache: IntelCache | None = (
            IntelCache(cache_path) if (self.cache_enabled and cache_path is not None) else None
        )
        if self._cache is not None:
            self._singleflight = _get_shared_singleflight(str(self._cache.disk_dir.resolve()))
        else:
            self._singleflight = SingleflightGroup()

    def provider_health_snapshot(self, provider: str | None = None) -> dict[str, Any]:
        """Return SS-10 isolated provider health / 402 / 429 telemetry snapshot."""
        return self.provider_health.snapshot(provider)

    def _get_shared_backoff(self) -> Any | None:
        if self._shared_backoff is not None:
            return self._shared_backoff
        if self.shared_lease_dir is None and not os.environ.get(
            "FRACTALPUS_MACHINE_LEASE_DIR", ""
        ).strip():
            return None
        try:
            from fractalpus.scale_ops.provider_backoff import ProviderBackoffManager

            return ProviderBackoffManager(
                lease_dir=self.shared_lease_dir,
                sync_shared=True,
            )
        except (ImportError, OSError, sqlite3.Error):
            return None

    def _get_api_key(self) -> str | None:
        if self._explicit_api_key is not None:
            cleaned = self._explicit_api_key.strip()
            return cleaned or None
        return resolve_openrouter_key(
            self._secrets_path,
            local_config_path=self._local_config_path,
            allow_registry_fallback=self._allow_registry_fallback,
        )

    def has_api_key(self) -> bool:
        return self._get_api_key() is not None

    def cache_stats(self) -> dict[str, Any]:
        if self._cache is None:
            return {"enabled": False, "entries": 0, "total_hits": 0}
        return {"enabled": True, **self._cache.stats()}

    def usage_summary(self) -> dict[str, Any]:
        """Return a thread-safe snapshot of cumulative client usage and budget mode."""
        with self._accounting_lock:
            return {
                "daily_budget_usd": self.daily_budget_usd,
                "uncapped": self.daily_budget_usd is None,
                "budget_mode": "unlimited" if self.daily_budget_usd is None else "capped",
                "total_input_tokens": self.total_input_tokens,
                "total_output_tokens": self.total_output_tokens,
                "total_spent_usd": self.total_spent_usd,
                "total_requests": self.total_requests,
                "cache_hits": self.cache_hits,
                "singleflight_coalesced": self.singleflight_coalesced,
            }

    def _resolve_model(self, *, model: str | None, fast: bool, batch: bool) -> str:
        if model:
            return model
        if fast:
            return self.fast_model
        if batch:
            return self.batch_model
        return self.default_model

    def _post_chat_completions(
        self,
        payload: Mapping[str, Any],
        *,
        api_key: str,
    ) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib_request.Request(
            self.endpoint,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {api_key}",
                "HTTP-Referer": OPENROUTER_REFERER,
                "X-Title": OPENROUTER_TITLE,
                "Content-Type": "application/json",
            },
        )
        with urllib_request.urlopen(req, timeout=self.timeout_seconds) as resp:
            raw = resp.read().decode("utf-8")
        decoded = json.loads(raw)
        if not isinstance(decoded, dict):
            raise ValueError("OpenRouter response was not a JSON object")  # noqa: TRY004
        return decoded

    def _estimate_preflight_usd(self, messages: Sequence[Mapping[str, Any]], model: str) -> float:
        approx_chars = sum(len(str(m.get("content", ""))) for m in messages)
        est_in = max(1, approx_chars // 4)
        est_out = 256
        est = estimate_openrouter_cost_usd(est_in, est_out, model=model, cache_hit=False)
        return float(est or 0.0)

    def _reserve_budget(
        self,
        est_usd: float,
        *,
        daily_budget_override: float | None = None,
        use_override: bool = False,
    ) -> tuple[float, str | None]:
        """Atomically reserve against daily_budget_usd (if numeric) and budget_ledger."""
        daily_limit = daily_budget_override if use_override else self.daily_budget_usd
        reserved_daily = 0.0
        if daily_limit is not None:
            with self._accounting_lock:
                spent = self.total_spent_usd
                reserved = self._reserved_usd
                if spent + reserved + est_usd > daily_limit:
                    raise InsufficientBudgetError(
                        f"daily_budget_exceeded: spent={spent:.6f} "
                        f"reserved={reserved:.6f} "
                        f"est={est_usd:.6f} limit={daily_limit:.6f}"
                    )
                self._reserved_usd += est_usd
                reserved_daily = est_usd

        reservation_id: str | None = None
        if self.budget_ledger is not None:
            try:
                handle = self.budget_ledger.reserve(
                    self.agent_id,
                    self.budget_scope,
                    est_usd,
                    lease_ttl_s=max(30.0, self.timeout_seconds + 15.0),
                )
                reservation_id = handle.reservation_id
            except BaseException:
                if reserved_daily > 0.0:
                    with self._accounting_lock:
                        self._reserved_usd = max(0.0, self._reserved_usd - reserved_daily)
                raise

        return reserved_daily, reservation_id

    def _rollback_budget(
        self,
        reserved_daily: float,
        reservation_id: str | None,
        *,
        reason: str = "http_error",
    ) -> None:
        """Release a daily budget reservation and rollback any ledger lease."""
        if reserved_daily > 0.0:
            with self._accounting_lock:
                self._reserved_usd = max(0.0, self._reserved_usd - reserved_daily)
        if self.budget_ledger is not None and reservation_id is not None:
            try:
                self.budget_ledger.rollback(reservation_id, reason=reason)
            except Exception:  # noqa: BLE001, S110
                pass

    def _settle_budget(
        self,
        reserved_daily: float,
        reservation_id: str | None,
        *,
        actual_usd: float,
        input_tokens: int,
        output_tokens: int,
    ) -> None:
        """Settle a completed call into cumulative client accounting and budget_ledger."""
        with self._accounting_lock:
            if reserved_daily > 0.0:
                self._reserved_usd = max(0.0, self._reserved_usd - reserved_daily)
            self.total_requests += 1
            self.total_input_tokens += int(input_tokens)
            self.total_output_tokens += int(output_tokens)
            self.total_spent_usd += float(actual_usd)
        if self.budget_ledger is not None and reservation_id is not None:
            self.budget_ledger.commit(reservation_id, float(actual_usd))

    def _make_squad_budget_hook(
        self,
        *,
        daily_budget_override: float | None = None,
        use_override: bool = False,
    ) -> Any:
        """Create a shared accounting/budget bridge for HyperSquadRunner."""
        client = self

        class _SquadBudgetHook:
            def reserve(self, est_usd: float) -> tuple[float, str | None]:
                return client._reserve_budget(
                    est_usd,
                    daily_budget_override=daily_budget_override,
                    use_override=use_override,
                )

            def rollback(
                self,
                token: tuple[float, str | None],
                *,
                reason: str = "transport_error",
            ) -> None:
                reserved_daily, reservation_id = token
                client._rollback_budget(reserved_daily, reservation_id, reason=reason)

            def settle(
                self,
                token: tuple[float, str | None],
                *,
                actual_usd: float,
                input_tokens: int,
                output_tokens: int,
            ) -> None:
                reserved_daily, reservation_id = token
                client._settle_budget(
                    reserved_daily,
                    reservation_id,
                    actual_usd=actual_usd,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                )

        return _SquadBudgetHook()

    def _emit_telemetry(self, event: str, fields: Mapping[str, Any]) -> None:
        """Emit structured LLM telemetry with zero key-prefix disclosure."""
        payload = {"event": event, **dict(fields)}
        _LOGGER.debug("%s %s", event, json.dumps(payload, sort_keys=True, default=str))
        if self._telemetry_callback is not None:
            try:
                self._telemetry_callback(event, payload)
            except Exception:  # noqa: BLE001, S110
                pass

    def _execute_completion(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        model: str,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        seed: int | None = None,
        response_format: Mapping[str, Any] | None = None,
        tools: Sequence[Mapping[str, Any]] | None = None,
        provider: Mapping[str, Any] | None = None,
        reasoning: Mapping[str, Any] | None = None,
        use_cache: bool | None = None,
    ) -> tuple[IntelResult, dict[str, Any] | None]:
        t0 = time.perf_counter()
        outbound_messages = _redact_messages(messages) if self.redact_egress else [dict(m) for m in messages]
        payload: dict[str, Any] = {
            "model": model,
            "messages": outbound_messages,
            "temperature": temperature,
        }
        if max_tokens is not None:
            payload["max_tokens"] = int(max_tokens)
        if seed is not None:
            payload["seed"] = int(seed)
        if response_format is not None:
            payload["response_format"] = dict(response_format)
        if tools is not None:
            payload["tools"] = [dict(t) for t in tools]
        if provider is None and self.auto_provider_routing:
            provider = select_provider_route(
                daily_budget_usd=self.daily_budget_usd,
                auto_provider_routing=True,
                require_parameters=bool(tools or response_format or reasoning),
                health_tracker=self.provider_health if self._external_provider_health else None,
            )["provider"]
        if provider is not None:
            payload["provider"] = dict(provider)
        if reasoning is not None:
            payload["reasoning"] = dict(reasoning)

        cache_active = self.cache_enabled if use_cache is None else bool(use_cache)
        cache_key: str | None = compute_cache_key(payload) if not tools else None
        if cache_active and self._cache is not None and cache_key is not None:
            cached = self._cache.get(cache_key)
            if cached is not None:
                with self._accounting_lock:
                    self.total_requests += 1
                    self.cache_hits += 1
                latency_ms = (time.perf_counter() - t0) * 1000.0
                return (
                    IntelResult(
                        ok=True,
                        text=cached["response_text"],
                        model=cached["model"],
                        input_tokens=cached["input_tokens"],
                        output_tokens=cached["output_tokens"],
                        estimated_cost_usd=0.0,
                        cache_hit=True,
                        latency_ms=latency_ms,
                    ),
                    None,
                )

        if self.singleflight_enabled and cache_key is not None:
            sf_key = f"{self.endpoint}|{cache_key}"

            def _run_leader() -> tuple[IntelResult, dict[str, Any] | None]:
                return self._execute_with_cross_process_lock(
                    payload=payload,
                    outbound_messages=outbound_messages,
                    model=model,
                    cache_active=cache_active,
                    cache_key=cache_key,
                    t0=t0,
                )

            (leader_res, leader_raw), coalesced = self._singleflight.do(sf_key, _run_leader)
            if coalesced:
                with self._accounting_lock:
                    self.total_requests += 1
                    self.singleflight_coalesced += 1
                    if leader_res.ok:
                        self.cache_hits += 1
                latency_ms = (time.perf_counter() - t0) * 1000.0
                return (
                    IntelResult(
                        ok=leader_res.ok,
                        text=leader_res.text,
                        parsed_json=leader_res.parsed_json,
                        model=leader_res.model,
                        input_tokens=leader_res.input_tokens,
                        output_tokens=leader_res.output_tokens,
                        estimated_cost_usd=0.0,
                        cache_hit=leader_res.ok,
                        coalesced=True,
                        latency_ms=latency_ms,
                        fallback_used=leader_res.fallback_used,
                        error=leader_res.error,
                        error_category=leader_res.error_category,
                        status_code=leader_res.status_code,
                        retry_after_s=leader_res.retry_after_s,
                        affects_quality_score=leader_res.affects_quality_score,
                        tool_trace=leader_res.tool_trace,
                    ),
                    leader_raw,
                )
            return leader_res, leader_raw

        return self._execute_upstream_completion(
            payload=payload,
            outbound_messages=outbound_messages,
            model=model,
            cache_active=cache_active,
            cache_key=cache_key,
            t0=t0,
        )

    def _execute_with_cross_process_lock(
        self,
        *,
        payload: dict[str, Any],
        outbound_messages: Sequence[Mapping[str, Any]],
        model: str,
        cache_active: bool,
        cache_key: str,
        t0: float,
    ) -> tuple[IntelResult, dict[str, Any] | None]:
        """Coordinate singleflight across OS processes via atomic lock files on cache_dir."""
        if not (cache_active and self._cache is not None):
            return self._execute_upstream_completion(
                payload=payload,
                outbound_messages=outbound_messages,
                model=model,
                cache_active=cache_active,
                cache_key=cache_key,
                t0=t0,
            )

        stale_after_s = max(30.0, self.timeout_seconds + 15.0)
        wait_deadline = time.monotonic() + min(self.timeout_seconds, 30.0)
        lock_file: Path | None = None

        while True:
            cached = self._cache.get(cache_key)
            if cached is not None:
                with self._accounting_lock:
                    self.total_requests += 1
                    self.cache_hits += 1
                latency_ms = (time.perf_counter() - t0) * 1000.0
                return (
                    IntelResult(
                        ok=True,
                        text=cached["response_text"],
                        model=cached["model"],
                        input_tokens=cached["input_tokens"],
                        output_tokens=cached["output_tokens"],
                        estimated_cost_usd=0.0,
                        cache_hit=True,
                        coalesced=True,
                        latency_ms=latency_ms,
                    ),
                    None,
                )

            lock_file = self._cache.try_acquire_lock(cache_key, stale_after_s=stale_after_s)
            if lock_file is not None:
                break
            if time.monotonic() >= wait_deadline:
                break
            time.sleep(0.025)

        try:
            # Re-check cache after acquiring lock in case previous process just populated it.
            cached_after = self._cache.get(cache_key)
            if cached_after is not None:
                with self._accounting_lock:
                    self.total_requests += 1
                    self.cache_hits += 1
                latency_ms = (time.perf_counter() - t0) * 1000.0
                return (
                    IntelResult(
                        ok=True,
                        text=cached_after["response_text"],
                        model=cached_after["model"],
                        input_tokens=cached_after["input_tokens"],
                        output_tokens=cached_after["output_tokens"],
                        estimated_cost_usd=0.0,
                        cache_hit=True,
                        coalesced=True,
                        latency_ms=latency_ms,
                    ),
                    None,
                )
            return self._execute_upstream_completion(
                payload=payload,
                outbound_messages=outbound_messages,
                model=model,
                cache_active=cache_active,
                cache_key=cache_key,
                t0=t0,
            )
        finally:
            self._cache.release_lock(lock_file)

    def _execute_upstream_completion(
        self,
        *,
        payload: dict[str, Any],
        outbound_messages: Sequence[Mapping[str, Any]],
        model: str,
        cache_active: bool,
        cache_key: str | None,
        t0: float,
    ) -> tuple[IntelResult, dict[str, Any] | None]:
        api_key = self._get_api_key()
        if not api_key:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            if self.fail_open:
                return (
                    IntelResult(
                        ok=False,
                        model=model,
                        latency_ms=latency_ms,
                        fallback_used=True,
                        error="openrouter_key_missing",
                        error_category="transport_auth",
                    ),
                    None,
                )
            raise RuntimeError("openrouter_key_missing")

        fp = key_fingerprint(api_key)
        provider_key = str(self.circuit_name or "openrouter")
        raw_resp: dict[str, Any] | None = None
        reserved_daily = 0.0
        reservation_id: str | None = None

        for attempt in range(self.max_retries + 1):
            shared_backoff = self._get_shared_backoff()
            if shared_backoff is not None:
                shared_wait = 0.0
                shared_until_utc: str | None = None
                try:
                    shared_wait = max(0.0, float(shared_backoff.next_delay_seconds(provider_key)))
                    if shared_wait > 0.0:
                        shared_until_utc = shared_backoff.get_retry_after_until_utc(provider_key)
                except (ImportError, OSError, sqlite3.Error):
                    shared_wait = 0.0
                    shared_until_utc = None
                if shared_wait > 0.0:
                    self._emit_telemetry(
                        "llm_shared_cooldown",
                        {
                            "model": model,
                            "key_fingerprint": fp,
                            "attempt": attempt,
                            "provider": provider_key,
                            "error_category": TRANSPORT_429,
                            "status_code": 429,
                            "retry_after_s": shared_wait,
                            "retry_after_until_utc": shared_until_utc,
                            "affects_quality_score": False,
                        },
                    )
                    latency_ms = (time.perf_counter() - t0) * 1000.0
                    if self.fail_open:
                        return (
                            IntelResult(
                                ok=False,
                                model=model,
                                latency_ms=latency_ms,
                                fallback_used=True,
                                error=f"openrouter_shared_cooldown_429: retry_after={shared_wait:.2f}s",
                                error_category=TRANSPORT_429,
                                status_code=429,
                                retry_after_s=shared_wait,
                                affects_quality_score=False,
                            ),
                            None,
                        )
                    raise RuntimeError(
                        f"openrouter_shared_cooldown_429: retry_after={shared_wait:.2f}s"
                    )

            try:
                permit = self._circuit_breaker.acquire(key=fp)
            except CircuitOpenError as exc:
                self._emit_telemetry(
                    "llm_circuit_open",
                    {
                        "model": model,
                        "key_fingerprint": fp,
                        "attempt": attempt,
                        "state": exc.state.value,
                        "retry_after_s": exc.retry_after_s,
                        "permanently_failed": exc.permanently_failed,
                        "reason": exc.reason,
                    },
                )
                latency_ms = (time.perf_counter() - t0) * 1000.0
                if self.fail_open:
                    return (
                        IntelResult(
                            ok=False,
                            model=model,
                            latency_ms=latency_ms,
                            fallback_used=True,
                            error=f"llm_circuit_open: {exc}",
                            error_category=TRANSPORT_402 if exc.permanently_failed else TRANSPORT_429,
                            retry_after_s=exc.retry_after_s or None,
                            affects_quality_score=False,
                        ),
                        None,
                    )
                raise

            reserved_daily = 0.0
            reservation_id = None
            if self.daily_budget_usd is not None or self.budget_ledger is not None:
                est_usd = self._estimate_preflight_usd(outbound_messages, model)
                try:
                    reserved_daily, reservation_id = self._reserve_budget(est_usd)
                except InsufficientBudgetError as exc:
                    self._circuit_breaker.release_without_outcome(permit)
                    err_text = str(exc)
                    if not err_text.startswith("daily_budget_exceeded:"):
                        err_text = f"budget_exceeded: {err_text}"
                    self._emit_telemetry(
                        "llm_error",
                        {
                            "model": model,
                            "key_fingerprint": fp,
                            "attempt": attempt,
                            "error_category": "budget_exceeded",
                            "affects_quality_score": False,
                            "error": redact_egress_text(err_text),
                        },
                    )
                    latency_ms = (time.perf_counter() - t0) * 1000.0
                    if self.fail_open:
                        return (
                            IntelResult(
                                ok=False,
                                model=model,
                                latency_ms=latency_ms,
                                fallback_used=True,
                                error=err_text,
                                error_category="budget_exceeded",
                                affects_quality_score=False,
                            ),
                            None,
                        )
                    raise

            try:
                raw_resp = self._post_chat_completions(payload, api_key=api_key)
                self._circuit_breaker.record_success(key=fp, permit=permit)
                self.provider_health.record_success(provider_key)
                if shared_backoff is not None:
                    try:
                        shared_backoff.record_success(provider_key)
                    except (ImportError, OSError, sqlite3.Error):
                        pass
                break
            except (urllib_error.URLError, urllib_error.HTTPError, TimeoutError, ValueError, OSError) as exc:
                self._rollback_budget(reserved_daily, reservation_id, reason="http_error")
                reserved_daily = 0.0
                reservation_id = None
                error_class = classify_error(exc)
                transport = classify_transport_outcome(exc)
                retry_after_s = transport.retry_after_s if transport.retry_after_s is not None else _extract_retry_after(exc)
                status_code = transport.status_code if transport.status_code is not None else _extract_status_code(exc)
                redacted_err = redact_egress_text(str(exc))

                if transport.category == TRANSPORT_402:
                    # HTTP 402: Fail-fast credit/billing isolation — zero retries, zero SS-10 quality penalty.
                    self.provider_health.record_transport_402(provider_key, reason=transport.reason)
                    self._circuit_breaker.record_failure(
                        ErrorClass.PERMANENT,
                        key=fp,
                        permit=permit,
                    )
                    self._emit_telemetry(
                        "llm_error",
                        {
                            "model": model,
                            "key_fingerprint": fp,
                            "attempt": attempt,
                            "error_class": ErrorClass.PERMANENT.value,
                            "error_category": TRANSPORT_402,
                            "transport_status": "credit_exhausted",
                            "billing_402": True,
                            "status_code": status_code or 402,
                            "retry_after_s": None,
                            "affects_quality_score": False,
                            "error": redacted_err,
                        },
                    )
                    latency_ms = (time.perf_counter() - t0) * 1000.0
                    if self.fail_open:
                        return (
                            IntelResult(
                                ok=False,
                                model=model,
                                latency_ms=latency_ms,
                                fallback_used=True,
                                error=f"openrouter_credit_exhausted_402: {exc}",
                                error_category=TRANSPORT_402,
                                status_code=status_code or 402,
                                retry_after_s=None,
                                affects_quality_score=False,
                            ),
                            None,
                        )
                    raise

                if transport.category == TRANSPORT_429:
                    # HTTP 429: AIMD + Retry-After bounded backoff — zero SS-10 quality penalty.
                    rl_snap = self.provider_health.record_transport_429(
                        provider_key,
                        retry_after_s=retry_after_s,
                    )
                    effective_delay_s = (
                        float(retry_after_s)
                        if (retry_after_s is not None and retry_after_s > 0.0)
                        else self.retry_backoff_s * (2**attempt)
                    )
                    retry_after_until_utc: str | None = None
                    if shared_backoff is not None:
                        try:
                            shared_backoff.record_rate_limit(
                                provider_key,
                                retry_after=effective_delay_s,
                            )
                            retry_after_until_utc = shared_backoff.get_retry_after_until_utc(
                                provider_key
                            )
                        except (ImportError, OSError, sqlite3.Error):
                            retry_after_until_utc = None
                    is_retryable = attempt < self.max_retries
                    if is_retryable:
                        self._circuit_breaker.release_without_outcome(permit)
                        delay_s = effective_delay_s
                        self._emit_telemetry(
                            "llm_retry",
                            {
                                "model": model,
                                "key_fingerprint": fp,
                                "attempt": attempt + 1,
                                "max_retries": self.max_retries,
                                "error_class": ErrorClass.RATE_LIMIT.value,
                                "error_category": TRANSPORT_429,
                                "status_code": status_code or 429,
                                "retry_after_s": retry_after_s,
                                "retry_after_until_utc": retry_after_until_utc,
                                "delay_s": delay_s,
                                "aimd_factor": rl_snap.get("aimd_factor"),
                                "affects_quality_score": False,
                                "error": redacted_err,
                            },
                        )
                        if delay_s > 0.0:
                            self._sleep_fn(delay_s)
                        continue

                    self._circuit_breaker.record_failure(
                        ErrorClass.RATE_LIMIT,
                        key=fp,
                        retry_after_s=retry_after_s,
                        permit=permit,
                    )
                    self._emit_telemetry(
                        "llm_error",
                        {
                            "model": model,
                            "key_fingerprint": fp,
                            "attempt": attempt,
                            "error_class": ErrorClass.RATE_LIMIT.value,
                            "error_category": TRANSPORT_429,
                            "status_code": status_code or 429,
                            "retry_after_s": retry_after_s,
                            "retry_after_until_utc": retry_after_until_utc,
                            "aimd_factor": rl_snap.get("aimd_factor"),
                            "affects_quality_score": False,
                            "error": redacted_err,
                        },
                    )
                    latency_ms = (time.perf_counter() - t0) * 1000.0
                    if self.fail_open:
                        return (
                            IntelResult(
                                ok=False,
                                model=model,
                                latency_ms=latency_ms,
                                fallback_used=True,
                                error=f"openrouter_rate_limited_429: {exc}",
                                error_category=TRANSPORT_429,
                                status_code=status_code or 429,
                                retry_after_s=retry_after_s,
                                affects_quality_score=False,
                            ),
                            None,
                        )
                    raise

                self._circuit_breaker.record_failure(
                    error_class,
                    key=fp,
                    retry_after_s=retry_after_s,
                    permit=permit,
                )
                is_retryable = (
                    error_class in (ErrorClass.TRANSIENT, ErrorClass.RATE_LIMIT)
                    and attempt < self.max_retries
                )
                if is_retryable:
                    delay_s = (
                        float(retry_after_s)
                        if (retry_after_s is not None and retry_after_s > 0.0)
                        else self.retry_backoff_s * (2**attempt)
                    )
                    self._emit_telemetry(
                        "llm_retry",
                        {
                            "model": model,
                            "key_fingerprint": fp,
                            "attempt": attempt + 1,
                            "max_retries": self.max_retries,
                            "error_class": error_class.value,
                            "error_category": transport.category,
                            "status_code": status_code,
                            "retry_after_s": retry_after_s,
                            "delay_s": delay_s,
                            "affects_quality_score": False,
                            "error": redacted_err,
                        },
                    )
                    if delay_s > 0.0:
                        self._sleep_fn(delay_s)
                    continue

                self._emit_telemetry(
                    "llm_error",
                    {
                        "model": model,
                        "key_fingerprint": fp,
                        "attempt": attempt,
                        "error_class": error_class.value,
                        "error_category": transport.category,
                        "status_code": status_code,
                        "retry_after_s": retry_after_s,
                        "affects_quality_score": False,
                        "error": redacted_err,
                    },
                )
                latency_ms = (time.perf_counter() - t0) * 1000.0
                if self.fail_open:
                    return (
                        IntelResult(
                            ok=False,
                            model=model,
                            latency_ms=latency_ms,
                            fallback_used=True,
                            error=f"openrouter_request_failed: {exc}",
                            error_category=transport.category,
                            status_code=status_code,
                            retry_after_s=retry_after_s,
                            affects_quality_score=False,
                        ),
                        None,
                    )
                raise
            except BaseException:
                self._rollback_budget(reserved_daily, reservation_id, reason="unexpected_error")
                self._circuit_breaker.release_without_outcome(permit)
                raise

        if raw_resp is None:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            return (
                IntelResult(
                    ok=False,
                    model=model,
                    latency_ms=latency_ms,
                    fallback_used=True,
                    error="openrouter_request_failed: empty_response",
                    error_category="transport_transient",
                    affects_quality_score=False,
                ),
                None,
            )

        choices = raw_resp.get("choices") or []
        first_msg = choices[0].get("message", {}) if choices and isinstance(choices[0], dict) else {}
        raw_content = first_msg.get("content")
        text = (raw_content if isinstance(raw_content, str) else "").strip()
        usage = raw_resp.get("usage") if isinstance(raw_resp.get("usage"), dict) else {}
        in_tok = int(usage.get("prompt_tokens") or 0)
        out_tok = int(usage.get("completion_tokens") or 0)
        actual_usd = float(
            estimate_openrouter_cost_usd(in_tok, out_tok, model=model, cache_hit=False) or 0.0
        )

        self._settle_budget(
            reserved_daily,
            reservation_id,
            actual_usd=actual_usd,
            input_tokens=in_tok,
            output_tokens=out_tok,
        )

        actual_model = str(raw_resp.get("model") or "").strip()
        req_base = str(model or "").strip().lower().split(":", 1)[0]
        actual_base = actual_model.lower().split(":", 1)[0]
        if (
            cache_active
            and cache_key is not None
            and self._cache is not None
            and text
            and actual_model
            and actual_base == req_base
        ):
            self._cache.put(
                cache_key,
                model=actual_model,
                response_text=text,
                input_tokens=in_tok,
                output_tokens=out_tok,
            )

        latency_ms = (time.perf_counter() - t0) * 1000.0
        return (
            IntelResult(
                ok=True,
                text=text,
                model=actual_model,
                input_tokens=in_tok,
                output_tokens=out_tok,
                estimated_cost_usd=actual_usd,
                cache_hit=False,
                latency_ms=latency_ms,
            ),
            raw_resp,
        )

    def ask_text(
        self,
        prompt: str,
        *,
        system: str | None = None,
        model: str | None = None,
        fast: bool = False,
        batch: bool = False,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        seed: int | None = None,
        reasoning: Mapping[str, Any] | None = None,
        use_cache: bool | None = None,
    ) -> IntelResult:
        """Send a single-turn prompt and return plain text."""
        resolved_model = self._resolve_model(model=model, fast=fast, batch=batch)
        messages: list[dict[str, Any]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        res, _ = self._execute_completion(
            messages,
            model=resolved_model,
            temperature=temperature,
            max_tokens=max_tokens,
            seed=seed,
            provider=None,
            reasoning=reasoning,
            use_cache=use_cache,
        )
        return res

    def ask_json(
        self,
        prompt: str,
        *,
        system: str | None = None,
        model: str | None = None,
        fast: bool = False,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        seed: int | None = None,
        reasoning: Mapping[str, Any] | None = None,
        use_cache: bool | None = None,
    ) -> IntelResult:
        """Send a single-turn prompt requesting strict JSON output."""
        resolved_model = self._resolve_model(model=model, fast=fast, batch=False)
        messages: list[dict[str, Any]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        res, _ = self._execute_completion(
            messages,
            model=resolved_model,
            temperature=temperature,
            max_tokens=max_tokens,
            seed=seed,
            response_format={"type": "json_object"},
            provider=None,
            reasoning=reasoning,
            use_cache=use_cache,
        )
        if not res.ok:
            return res
        try:
            parsed = _parse_json_response(res.text)
        except json.JSONDecodeError as exc:
            provider_key = str(self.circuit_name or "openrouter")
            self.provider_health.record_quality_failure(provider_key)
            self._emit_telemetry(
                "llm_quality_error",
                {
                    "model": res.model or resolved_model,
                    "error_category": QUALITY_FAILURE,
                    "affects_quality_score": True,
                    "error": redact_egress_text(str(exc)),
                },
            )
            if self.fail_open:
                return IntelResult(
                    ok=False,
                    text=res.text,
                    model=res.model,
                    input_tokens=res.input_tokens,
                    output_tokens=res.output_tokens,
                    estimated_cost_usd=res.estimated_cost_usd,
                    cache_hit=res.cache_hit,
                    coalesced=res.coalesced,
                    latency_ms=res.latency_ms,
                    fallback_used=True,
                    error=f"invalid_json_response: {exc}",
                    error_category=QUALITY_FAILURE,
                    status_code=200,
                    affects_quality_score=True,
                )
            raise
        return IntelResult(
            ok=True,
            text=res.text,
            parsed_json=parsed,
            model=res.model,
            input_tokens=res.input_tokens,
            output_tokens=res.output_tokens,
            estimated_cost_usd=res.estimated_cost_usd,
            cache_hit=res.cache_hit,
            coalesced=res.coalesced,
            latency_ms=res.latency_ms,
        )

    def run_micro_agent(
        self,
        prompt: str,
        tools: Mapping[str, Callable[..., Any]],
        *,
        tool_schemas: Sequence[Mapping[str, Any]] | None = None,
        system: str | None = None,
        model: str | None = None,
        fast: bool = False,
        max_steps: int = 6,
    ) -> IntelResult:
        """Run a bounded read-only tool-calling micro-agent over caller-provided S0 callables."""
        resolved_model = self._resolve_model(model=model, fast=fast, batch=False)
        if tool_schemas is None:
            schemas: list[dict[str, Any]] = [
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": (fn.__doc__ or f"Read-only S0 tool {name}").strip(),
                        "parameters": {"type": "object", "properties": {}, "additionalProperties": True},
                    },
                }
                for name, fn in tools.items()
            ]
        else:
            schemas = [dict(s) for s in tool_schemas]

        messages: list[dict[str, Any]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        total_in = 0
        total_out = 0
        total_cost = 0.0
        total_latency = 0.0
        trace: list[dict[str, Any]] = []

        for step in range(max(1, int(max_steps))):
            res, raw_resp = self._execute_completion(
                messages,
                model=resolved_model,
                temperature=0.0,
                tools=schemas,
                provider=None,
                use_cache=False,
            )
            total_in += res.input_tokens
            total_out += res.output_tokens
            total_cost += res.estimated_cost_usd
            total_latency += res.latency_ms
            if not res.ok:
                return IntelResult(
                    ok=False,
                    text=res.text,
                    model=res.model,
                    input_tokens=total_in,
                    output_tokens=total_out,
                    estimated_cost_usd=round(total_cost, 10),
                    latency_ms=total_latency,
                    fallback_used=res.fallback_used,
                    error=res.error,
                    tool_trace=tuple(trace),
                )

            choices = (raw_resp or {}).get("choices") or []
            assistant_msg = choices[0].get("message", {}) if choices and isinstance(choices[0], dict) else {}
            tool_calls = assistant_msg.get("tool_calls") or []
            if not tool_calls:
                return IntelResult(
                    ok=True,
                    text=res.text,
                    model=res.model,
                    input_tokens=total_in,
                    output_tokens=total_out,
                    estimated_cost_usd=round(total_cost, 10),
                    latency_ms=total_latency,
                    tool_trace=tuple(trace),
                )

            messages.append(
                {
                    "role": "assistant",
                    "content": assistant_msg.get("content") or "",
                    "tool_calls": tool_calls,
                }
            )
            for tc in tool_calls:
                tc_id = str(tc.get("id") or f"call_{step}")
                fn_block = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                fn_name = str(fn_block.get("name") or "")
                raw_args = fn_block.get("arguments") or "{}"
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except (json.JSONDecodeError, TypeError):
                    parsed_args = {}
                target_fn = tools.get(fn_name)
                if target_fn is None:
                    tool_output: Any = {"error": f"unknown_tool:{fn_name}"}
                else:
                    try:
                        tool_output = target_fn(**parsed_args) if isinstance(parsed_args, dict) else target_fn(parsed_args)
                    except Exception as exc:  # noqa: BLE001
                        tool_output = {"error": f"tool_exception:{exc}"}
                serialized = (
                    tool_output
                    if isinstance(tool_output, str)
                    else json.dumps(tool_output, sort_keys=True, default=str)
                )
                trace.append({"step": step, "tool": fn_name, "args": parsed_args, "output": serialized})
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "name": fn_name,
                        "content": serialized,
                    }
                )

        return IntelResult(
            ok=False,
            model=resolved_model,
            input_tokens=total_in,
            output_tokens=total_out,
            estimated_cost_usd=round(total_cost, 10),
            latency_ms=total_latency,
            fallback_used=True,
            error="micro_agent_max_steps_exceeded",
            tool_trace=tuple(trace),
        )

    def create_hyper_squad_runner(self, **kwargs: Any) -> Any:
        """Instantiate a HyperSquadRunner wired to this client's configuration."""
        from fractalpus.sovereign.hyper_squad_runner import HyperSquadRunner

        use_budget_override = "daily_budget_usd" in kwargs
        budget_override = (
            normalize_daily_budget_usd(kwargs["daily_budget_usd"])
            if use_budget_override
            else None
        )
        default_auto_routing = (
            self.auto_provider_routing if self._auto_provider_routing_explicit else True
        )
        defaults: dict[str, Any] = {
            "api_key": self._get_api_key(),
            "endpoint": self.endpoint,
            "model": self.default_model,
            "daily_budget_usd": self.daily_budget_usd,
            "auto_provider_routing": default_auto_routing,
            "redact_egress": self.redact_egress,
            "timeout_seconds": self.timeout_seconds,
            "budget_hook": self._make_squad_budget_hook(
                daily_budget_override=budget_override,
                use_override=use_budget_override,
            ),
        }
        defaults.update(kwargs)
        return HyperSquadRunner(**defaults)

    def run_hyper_squad(self, tasks: Sequence[Any], **kwargs: Any) -> Any:
        """Run a HyperSquad sweep using a runner wired to this client's configuration."""
        init_keys = {
            "api_key",
            "endpoint",
            "model",
            "daily_budget_usd",
            "auto_provider_routing",
            "redact_egress",
            "timeout_seconds",
            "max_retries",
            "jev_aggregator_fn",
            "budget_hook",
        }
        init_kwargs: dict[str, Any] = {}
        run_kwargs: dict[str, Any] = {}
        for key, value in kwargs.items():
            if key in init_keys:
                init_kwargs[key] = value
            else:
                run_kwargs[key] = value
        runner = self.create_hyper_squad_runner(**init_kwargs)
        result = runner.run(tasks, **run_kwargs)
        return result


def openrouter_pricing_info() -> dict[str, Any]:
    """Return SSOT OpenRouter DeepSeek V4.1-1214 model & pricing metadata."""
    return {
        "provider": "openrouter",
        "endpoint": OPENROUTER_ENDPOINT,
        "default_model": OPENROUTER_DEEPSEEK_V41_1214_MODEL,
        "fast_model": OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
        "fast_provider_sort": "price",
        "batch_model": OPENROUTER_DEEPSEEK_V41_1214_BATCH_MODEL,
        "tee_model": OPENROUTER_DEEPSEEK_V41_1214_TEE_MODEL,
        "fallback_alias": OPENROUTER_DEEPSEEK_V41_1214_ALIAS,
        "context_window_tokens": OPENROUTER_DEEPSEEK_V41_1214_CONTEXT_WINDOW,
        "input_usd_per_1m": OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M,
        "output_usd_per_1m": OPENROUTER_DEEPSEEK_V41_1214_OUTPUT_USD_PER_1M,
        "batch_input_usd_per_1m": OPENROUTER_DEEPSEEK_V41_1214_BATCH_INPUT_USD_PER_1M,
        "batch_output_usd_per_1m": OPENROUTER_DEEPSEEK_V41_1214_BATCH_OUTPUT_USD_PER_1M,
    }
