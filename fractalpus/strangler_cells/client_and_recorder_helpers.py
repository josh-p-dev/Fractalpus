"""Extracted pure/stateless helpers for ``openrouter_client`` and ``recorder``.

Pure Python 3.10+ stdlib module with zero ``fractalpus.*`` imports to prevent
circular dependencies across strangler boundaries.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# OpenRouter client helpers
# ---------------------------------------------------------------------------


def key_fingerprint(api_key: str | None) -> str:
    """Return an opaque SHA-256 fingerprint for telemetry (zero key-prefix logging)."""
    if not api_key:
        return "none"
    digest = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    return f"sha256:{digest[:12]}"


OPENROUTER_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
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
    for pattern, replacement in OPENROUTER_SECRET_PATTERNS:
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


# ---------------------------------------------------------------------------
# SmartScripts recorder helpers
# ---------------------------------------------------------------------------


def _is_deferred_write_error(exc: BaseException) -> bool:
    """Return True for non-fatal permission errors (e.g. Windows EPERM/EACCES)."""
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError):
        if exc.errno in {errno.EPERM, errno.EACCES}:
            return True
        if getattr(exc, "winerror", None) == 5:
            return True
    return False


RECORDER_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "REDACTED"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{16,}"), "REDACTED"),
    (re.compile(r"\bghp_[A-Za-z0-9]{16,}"), "REDACTED"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}"), "REDACTED"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}"), "REDACTED"),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1REDACTED"),
    (re.compile(r"(?i)\b(AWS_SECRET(?:_ACCESS_KEY)?\s*[=:]\s*)[^\s'\"]+"), r"\1REDACTED"),
    (re.compile(r"(?i)\b([A-Z0-9_]*(?:_TOKEN|_KEY|_SECRET)\s*=\s*)[^\s'\"]+"), r"\1REDACTED"),
    (re.compile(r"(?i)\b(password\s*[=:]\s*)[^\s'\"]+"), r"\1REDACTED"),
    # Bucket-A privacy: redact machine-local home directory usernames (Windows/macOS/Linux)
    (re.compile(r"(?i)([A-Za-z]:\\Users\\)[^\\/'\"\s]+"), r"\1<LOCAL_USER>"),
    (re.compile(r"(?i)([A-Za-z]:/Users/)[^\\/'\"\s]+"), r"\1<LOCAL_USER>"),
    (re.compile(r"(/Users/)[^/'\"\s]+"), r"\1<LOCAL_USER>"),
    (re.compile(r"(/home/)[^/'\"\s]+"), r"\1<LOCAL_USER>"),
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:^|_)(?:token|key|secret|password|passwd|auth|authorization|api_key|apikey|access_key|aws_secret)$"
)


def _redact_text(text: str) -> str:
    if not text:
        return text
    result = text
    for pat, repl in RECORDER_SECRET_PATTERNS:
        result = pat.sub(repl, result)
    return result


def _redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return _redact_text(obj)
    if isinstance(obj, dict):
        redacted: dict[Any, Any] = {}
        for k, v in obj.items():
            if isinstance(k, str) and _SENSITIVE_KEY_RE.search(k) and isinstance(v, str) and v:
                redacted[k] = "REDACTED"
            else:
                redacted[k] = _redact_obj(v)
        return redacted
    if isinstance(obj, list):
        return [_redact_obj(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_redact_obj(item) for item in obj)
    return obj


def _redact_sensitive_values(obj: Any) -> Any:
    if isinstance(obj, str):
        return "REDACTED" if obj else ""
    if isinstance(obj, dict):
        return {k: _redact_sensitive_values(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_sensitive_values(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_redact_sensitive_values(item) for item in obj)
    return obj


def _normalize_roi_norm_milli(
    roi: Sequence[int] | None,
) -> tuple[int, int, int, int] | None:
    if roi is None:
        return None
    if isinstance(roi, (str, bytes, bytearray, Mapping)) or not isinstance(roi, Sequence):
        raise ValueError("roi_norm_milli must be a sequence of exactly 4 ints")  # noqa: TRY004
    if len(roi) != 4:
        raise ValueError(f"roi_norm_milli must have length 4, got {len(roi)}")
    coords: list[int] = []
    for idx, coord in enumerate(roi):
        if type(coord) is not int:
            raise ValueError(
                f"roi_norm_milli[{idx}] must be an exact int (non-bool), got {coord!r}"
            )
        if not (0 <= coord <= 1000):
            raise ValueError(
                f"roi_norm_milli[{idx}] must be in [0, 1000], got {coord}"
            )
        coords.append(coord)
    return (coords[0], coords[1], coords[2], coords[3])


_HOLLOWING_SHORTCUT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("blender_headless_python", re.compile(r"(?i)\bblender\b.*\s(?:--background|-b)\b.*\s(?:--python|-P)\b")),
    ("reaper_renderproject", re.compile(r"(?i)\breaper\b.*\s-renderproject\b")),
    ("fluidsynth_cli", re.compile(r"(?i)\bfluidsynth\b")),
    ("cdp_runtime_evaluate", re.compile(r"(?i)\bRuntime\.evaluate\b")),
    ("wm_settext_bypass", re.compile(r"(?i)\bWM_SETTEXT\b")),
)


def _iter_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        items: list[str] = []
        for k, v in value.items():
            if isinstance(k, str):
                items.append(k)
            items.extend(_iter_strings(v))
        return items
    if isinstance(value, (list, tuple)):
        items = []
        for entry in value:
            items.extend(_iter_strings(entry))
        return items
    return []


def detect_hollowing_shortcut(
    action: str,
    params: Mapping[str, Any] | None = None,
) -> str | None:
    """Return the matched Canon Law 1 hollowing shortcut label, or ``None``."""
    candidates = [str(action)]
    if params is not None:
        candidates.extend(_iter_strings(params))
    for text in candidates:
        for label, pattern in _HOLLOWING_SHORTCUT_PATTERNS:
            if pattern.search(text):
                return label
    return None


def assert_hardware_input_write(
    action: str,
    params: Mapping[str, Any] | None = None,
) -> None:
    """Fail closed if a Ghost Hands action attempts a Canon Law 1 hollowing bypass."""
    matched = detect_hollowing_shortcut(action, params)
    if matched is not None:
        raise ValueError(
            f"Canon Law 1 violation: hollowing shortcut {matched!r} rejected for "
            f"action {action!r}; Ghost Hands writes must use genuine OS hardware input"
        )


def _validate_non_empty_action(action: str) -> str:
    if not isinstance(action, str) or not action.strip():
        raise ValueError("action must be a non-empty string")
    return action.strip()


def _validate_exact_int(value: Any, name: str, *, min_value: int | None = None) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be an exact int (non-bool), got {value!r}")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    return value


def _validate_finite_non_negative_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a non-bool finite number >= 0, got {value!r}")  # noqa: TRY004
    number = float(value)
    if not math.isfinite(number) or number < 0.0:
        raise ValueError(f"{name} must be a finite number >= 0, got {value!r}")
    return number


def _validate_unit_interval_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(  # noqa: TRY004
            f"{name} must be a non-bool int or float in [0.0, 1.0], got {value!r}"
        )
    number = float(value)
    if not math.isfinite(number) or not (0.0 <= number <= 1.0):
        raise ValueError(f"{name} must be finite and in [0.0, 1.0], got {value!r}")
    return number
