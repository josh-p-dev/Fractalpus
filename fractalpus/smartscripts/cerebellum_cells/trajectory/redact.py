"""Layer 1 redaction, sanitization, and atomic JSON persistence helpers."""

from __future__ import annotations

import copy
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

from .constants import (
    _DATA_IMAGE_RE,
    _LINUX_HOME_PATH_RE,
    _MAC_USER_PATH_RE,
    _SECRET_PATTERNS,
    _SENSITIVE_KEY_NAMES,
    _TEMPLATE_TOKEN_RE,
    _WIN_USER_PATH_RE,
)


def _contains_host_user_path(text: str) -> bool:
    return bool(
        _WIN_USER_PATH_RE.search(text)
        or _MAC_USER_PATH_RE.search(text)
        or _LINUX_HOME_PATH_RE.search(text)
    )


def _redact_sibling_offsets(offsets: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for entry in offsets:
        item = copy.deepcopy(dict(entry))
        item.pop("dhash", None)
        cleaned.append(item)
    return cleaned


def _redact_string(text: str) -> str:
    out = _WIN_USER_PATH_RE.sub("<USER_HOME>", text)
    out = _MAC_USER_PATH_RE.sub("<USER_HOME>", out)
    out = _LINUX_HOME_PATH_RE.sub("<USER_HOME>", out)
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def _is_sensitive_key(key: str) -> bool:
    norm = key.strip().lower().replace("-", "_")
    return norm in _SENSITIVE_KEY_NAMES


def _redact_value(value: Any, *, redact_all_strings: bool = False) -> Any:
    if isinstance(value, str):
        if redact_all_strings:
            return "<REDACTED>" if value else ""
        return _redact_string(value)
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if isinstance(v, str) and _is_sensitive_key(key_str) and v and not _TEMPLATE_TOKEN_RE.fullmatch(v):
                result[key_str] = "<REDACTED>"
            else:
                result[key_str] = _redact_value(
                    v,
                    redact_all_strings=redact_all_strings or _is_sensitive_key(key_str),
                )
        return result
    if isinstance(value, list):
        return [_redact_value(item, redact_all_strings=redact_all_strings) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item, redact_all_strings=redact_all_strings) for item in value)
    return copy.deepcopy(value)


def _atomic_write_json(target: Path, payload: Mapping[str, Any]) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def _sanitize_observed_state(observed: Mapping[str, Any]) -> dict[str, Any]:
    sanitized: dict[str, Any] = {}
    for raw_k, raw_v in observed.items():
        key = str(raw_k)
        if key.lower() in {
            "image",
            "image_bytes",
            "screenshot",
            "screenshot_bytes",
            "raw_bytes",
            "frame_bytes",
            "frame_rgb",
            "data_uri",
        }:
            continue
        if isinstance(raw_v, (bytes, bytearray)):
            continue
        if isinstance(raw_v, str) and _DATA_IMAGE_RE.search(raw_v):
            continue
        sanitized[key] = _redact_value(raw_v)
    return sanitized


__all__ = [
    "_contains_host_user_path",
    "_is_sensitive_key",
    "_redact_sibling_offsets",
    "_redact_string",
    "_redact_value",
    "_sanitize_observed_state",
    "_atomic_write_json",
]
