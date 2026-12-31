"""Core types, exceptions, guards, and helpers for multimodal S2 providers.

Pure Python 3.10+ stdlib and wheel-safe when ``scripts/`` is absent.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import mimetypes
import os
import re
import signal
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

Modality = Literal["text", "image", "audio", "video"]

SUPPORTED_MODALITIES: frozenset[Modality] = frozenset({"text", "image", "audio", "video"})

EXTENSION_MODALITY_MAP: dict[str, Modality] = {
    ".mp4": "video",
    ".webm": "video",
    ".wav": "audio",
    ".mp3": "audio",
    ".m4a": "audio",
    ".ogg": "audio",
    ".flac": "audio",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".webp": "image",
}

_EXTENSION_MIME_MAP: dict[str, str] = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

_FALLBACK_UNIVERSAL_BANNED_SUBSTRINGS: tuple[str, ...] = (
    "flash_lite",
    "flash-lite",
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
    "hydrogen",
)

try:
    from fractalpus._paths import load_plugin_script

    _LOADED_BANNED = load_plugin_script("config_loader").CANONICAL_UNIVERSAL_BANNED_SUBSTRINGS
except (ImportError, AttributeError):
    CANONICAL_UNIVERSAL_BANNED_SUBSTRINGS: tuple[str, ...] = _FALLBACK_UNIVERSAL_BANNED_SUBSTRINGS
else:
    CANONICAL_UNIVERSAL_BANNED_SUBSTRINGS = tuple(_LOADED_BANNED)

_FALLBACK_FORBIDDEN_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "secrets.json",
    "id_rsa",
    "founder_horcrux",
    "*.pem",
    "*.key",
    "keystore",
    "*.p12",
    "*.pfx",
    "credentials.json",
    ".ssh/",
)

try:
    from fractalpus.intel.openrouter_client import (
        redact_egress_text as _base_redact_egress_text,
    )
except ImportError:
    def _base_redact_egress_text(text: str) -> str:  # type: ignore[misc]
        return text

_DATA_URI_BASE64_RE = re.compile(
    r"data:(?:image|audio|video)/[a-zA-Z0-9.+_-]+;base64,[A-Za-z0-9+/=\s]+",
    re.IGNORECASE,
)
_LONG_BASE64_RE = re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{128,}={0,2}(?![A-Za-z0-9+/=])")
_HASH_CHUNK_SIZE = 65536


class S2ProviderError(RuntimeError):
    """Base error for multimodal S2 provider failures."""


class S2PolicyViolationError(S2ProviderError):
    """Raised when a request violates banned-model or forbidden-path policies."""


class S2CapabilityMismatchError(S2ProviderError):
    """Raised when a provider lacks the modalities required by a request."""


class S2ProviderUnavailableError(S2ProviderError):
    """Raised when a requested or capable provider is not available."""


def redact_egress_text(text: str) -> str:
    """Redact secrets, base64 media data URIs, and long raw base64 blobs."""
    if not text:
        return ""
    cleaned = _base_redact_egress_text(str(text))
    cleaned = _DATA_URI_BASE64_RE.sub("[REDACTED_MEDIA_DATA_URI]", cleaned)
    cleaned = _LONG_BASE64_RE.sub("[REDACTED_BASE64_BLOB]", cleaned)
    return cleaned


def _compute_file_digest_and_size(path: Path) -> tuple[int, str]:
    hasher = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_HASH_CHUNK_SIZE)
            if not chunk:
                break
            size += len(chunk)
            hasher.update(chunk)
    return size, hasher.hexdigest()


@dataclass(frozen=True)
class MultimodalMediaAttachment:
    """Metadata reference to a local media attachment (never stores raw bytes)."""

    path: Path
    modality: Modality | None = None
    mime_type: str = ""
    label: str = ""
    size_bytes: int | None = None
    sha256: str | None = None

    def __post_init__(self) -> None:
        coerced_path = self.path if isinstance(self.path, Path) else Path(str(self.path))
        object.__setattr__(self, "path", coerced_path)

        ext = coerced_path.suffix.lower()
        modality = self.modality
        if modality is None:
            modality = EXTENSION_MODALITY_MAP.get(ext)
            if modality is None:
                raise ValueError(
                    f"Unsupported or unknown media extension {ext!r} for {coerced_path.name!r}"
                )
        elif modality not in SUPPORTED_MODALITIES:
            raise ValueError(f"Unsupported modality: {modality!r}")
        object.__setattr__(self, "modality", modality)

        mime = self.mime_type
        if not mime:
            mime = _EXTENSION_MIME_MAP.get(ext) or mimetypes.guess_type(str(coerced_path))[0] or ""
        object.__setattr__(self, "mime_type", mime)

        size_bytes = self.size_bytes
        sha256 = self.sha256
        if (size_bytes is None or sha256 is None) and coerced_path.is_file():
            try:
                computed_size, computed_sha = _compute_file_digest_and_size(coerced_path)
                if size_bytes is None:
                    size_bytes = computed_size
                if sha256 is None:
                    sha256 = computed_sha
            except OSError:
                pass
        object.__setattr__(self, "size_bytes", size_bytes)
        object.__setattr__(self, "sha256", sha256)

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "modality": self.modality,
            "mime_type": self.mime_type,
            "label": self.label,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }


@dataclass
class MultimodalS2Request:
    """Request envelope for multimodal S2 provider dispatch."""

    prompt: str
    attachments: tuple[MultimodalMediaAttachment, ...] = ()
    output_schema: dict[str, Any] | None = None
    preferred_provider: str | None = None
    model: str | None = None
    timeout_s: float = 120.0
    require_modalities: tuple[Modality, ...] = ()
    repo_root: Path | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def required_modalities(self) -> frozenset[Modality]:
        """Return union of explicit required modalities and attachment modalities."""
        mods: set[Modality] = set(self.require_modalities)
        for att in self.attachments:
            if att.modality is not None:
                mods.add(att.modality)
        if not mods:
            return frozenset({"text"})
        return frozenset(mods)


@dataclass
class MultimodalS2Response:
    """Response envelope with redacted text/errors and deterministic receipt hash."""

    payload: dict[str, Any] | None
    raw_text: str
    provider_id: str
    model: str
    latency_ms: float
    cost_usd: float
    marginal_subscription: bool
    ephemeral_cid: str | None = None
    archived: bool = False
    receipt_sha256: str = ""
    status: str = "ok"
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.raw_text = redact_egress_text(self.raw_text)
        if self.error is not None:
            self.error = redact_egress_text(self.error)
        if not self.receipt_sha256:
            attachment_sha256s = self.metadata.get("attachment_sha256s", [])
            if isinstance(attachment_sha256s, (list, tuple)):
                att_list = [str(x) for x in attachment_sha256s]
            else:
                att_list = [str(attachment_sha256s)]
            canonical_content = (
                json.dumps(self.payload, sort_keys=True, separators=(",", ":"), default=str)
                if self.payload is not None
                else self.raw_text
            )
            digest_input = {
                "provider_id": self.provider_id,
                "model": self.model,
                "status": self.status,
                "content": canonical_content,
                "attachment_sha256s": att_list,
            }
            encoded = json.dumps(digest_input, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
            self.receipt_sha256 = hashlib.sha256(encoded).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "payload": self.payload,
            "raw_text": self.raw_text,
            "provider_id": self.provider_id,
            "model": self.model,
            "latency_ms": float(self.latency_ms),
            "cost_usd": float(self.cost_usd),
            "marginal_subscription": bool(self.marginal_subscription),
            "ephemeral_cid": self.ephemeral_cid,
            "archived": bool(self.archived),
            "receipt_sha256": self.receipt_sha256,
            "status": self.status,
            "error": self.error,
            "metadata": dict(self.metadata),
        }


def is_model_banned_safe(model: str | None, *, cwd: Path | str | None = None) -> bool:
    """Return True if *model* matches universal or configured banned substrings."""
    if not model:
        return False
    try:
        from fractalpus._paths import load_plugin_script

        _is_model_banned = load_plugin_script("config_loader").is_model_banned
    except (ImportError, AttributeError):
        _is_model_banned = None

    if _is_model_banned is not None:
        try:
            verdict = _is_model_banned(model, cwd=cwd)
            if isinstance(verdict, tuple):
                if bool(verdict[0]):
                    return True
            elif bool(verdict):
                return True
        except (OSError, RuntimeError, TypeError, ValueError):
            pass

    lowered = model.strip().lower()
    for token in CANONICAL_UNIVERSAL_BANNED_SUBSTRINGS:
        if token and token.lower() in lowered:
            return True

    env_raw = os.environ.get("FRACTALPUS_BANNED_MODELS", "")
    if env_raw:
        for item in env_raw.split(","):
            tok = item.strip().lower()
            if tok and tok in lowered:
                return True
    return False


def resolve_forbidden_patterns_safe(*, cwd: Path | str | None = None) -> tuple[str, ...]:
    """Return forbidden path patterns, falling back cleanly when ``scripts/`` is absent."""
    try:
        from fractalpus._paths import load_plugin_script

        _resolve_forbidden_patterns = load_plugin_script("config_loader").resolve_forbidden_patterns
    except (ImportError, AttributeError):
        return _FALLBACK_FORBIDDEN_PATTERNS

    try:
        patterns = _resolve_forbidden_patterns(cwd=cwd)
        if patterns:
            return tuple(p.pattern if isinstance(p, re.Pattern) else str(p) for p in patterns)
    except (OSError, RuntimeError, TypeError, ValueError):
        pass
    return _FALLBACK_FORBIDDEN_PATTERNS


def _matches_forbidden_pattern(text: str, pattern: str) -> bool:
    if not text or not pattern:
        return False
    norm_text = text.replace("\\", "/").lower()
    norm_pat = pattern.replace("\\", "/").lower()

    if any(ch in norm_pat for ch in ("*", "?", "[")):
        if fnmatch.fnmatch(norm_text, norm_pat):
            return True
        basename = norm_text.rsplit("/", 1)[-1]
        if fnmatch.fnmatch(basename, norm_pat):
            return True
        # Also match glob tokens embedded in prompts or paths.
        for segment in re.split(r"[\s\"'`,;:()\[\]{}]+", norm_text):
            if not segment:
                continue
            seg_base = segment.rsplit("/", 1)[-1]
            if fnmatch.fnmatch(segment, norm_pat) or fnmatch.fnmatch(seg_base, norm_pat):
                return True
        return False

    return norm_pat in norm_text


def enforce_pre_dispatch_guards(
    request: MultimodalS2Request,
    *,
    provider_id: str,
    model: str | None,
    supported_modalities: frozenset[Modality],
    cwd: Path | str | None = None,
) -> None:
    """Enforce banned-model, forbidden-path, and modality capability guards."""
    effective_cwd = cwd if cwd is not None else request.repo_root

    # 1. Banned-Model Guard
    for candidate in (request.model, model):
        if candidate and is_model_banned_safe(candidate, cwd=effective_cwd):
            raise S2PolicyViolationError(
                redact_egress_text(
                    f"Banned model rejected for provider {provider_id!r}: {candidate!r}"
                )
            )

    # 2. Forbidden-Path & Bucket-A Privacy Guard
    patterns = resolve_forbidden_patterns_safe(cwd=effective_cwd)
    for pattern in patterns:
        if _matches_forbidden_pattern(request.prompt, pattern):
            raise S2PolicyViolationError(
                redact_egress_text(
                    f"Prompt matches forbidden path pattern {pattern!r} for provider {provider_id!r}"
                )
            )
    for att in request.attachments:
        raw_path = str(att.path)
        try:
            resolved_path = str(att.path.resolve())
        except OSError:
            resolved_path = raw_path
        for candidate_path in (raw_path, resolved_path):
            for pattern in patterns:
                if _matches_forbidden_pattern(candidate_path, pattern):
                    raise S2PolicyViolationError(
                        redact_egress_text(
                            f"Attachment path matches forbidden pattern {pattern!r} "
                            f"for provider {provider_id!r}"
                        )
                    )

    # 3. Capability / Modality Guard
    required = request.required_modalities()
    missing = sorted(required - supported_modalities)
    if missing:
        raise S2CapabilityMismatchError(
            f"Provider {provider_id!r} missing required modalities: {', '.join(missing)}"
        )


class MultimodalS2Provider(ABC):
    """Abstract base class for multimodal S2 providers."""

    provider_id: str = ""
    supported_modalities: frozenset[Modality] = frozenset({"text"})
    marginal_subscription: bool = False
    priority: int = 50

    @abstractmethod
    def is_available(self, cwd: Path | str | None = None) -> bool:
        """Return True if this provider is usable in the current environment."""

    @abstractmethod
    def invoke(self, request: MultimodalS2Request) -> MultimodalS2Response:
        """Invoke the provider with *request* and return a redacted response."""


def windows_silent_subprocess_kwargs() -> dict[str, Any]:
    """Return subprocess kwargs that suppress console windows on Windows."""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def isolated_subprocess_popen_kwargs() -> dict[str, Any]:
    """Return cross-platform Popen kwargs isolating the child process group/window."""
    if os.name == "nt":
        return windows_silent_subprocess_kwargs()
    return {"start_new_session": True}


def kill_process_tree(proc: subprocess.Popen[Any]) -> None:
    """Terminate a subprocess and its descendants cross-platform."""
    pid = getattr(proc, "pid", None)
    if pid is None:
        return
    if os.name == "nt":
        killed = False
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            killed = True
        except (OSError, subprocess.SubprocessError):
            pass
        if not killed:
            try:
                proc.kill()
            except OSError:
                pass
    else:
        killed_pg = False
        try:
            pgid = os.getpgid(pid)
            if pgid != os.getpgrp():
                os.killpg(pgid, getattr(signal, "SIGKILL", 9))
                killed_pg = True
        except (OSError, ProcessLookupError):
            pass
        if not killed_pg:
            try:
                proc.kill()
            except OSError:
                pass
    try:
        proc.wait(timeout=2.0)
    except (OSError, subprocess.TimeoutExpired):
        pass
