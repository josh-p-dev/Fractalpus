"""Canonical secret detection, privacy guards, and public-text redaction.

Single source of truth for all secret and local-path patterns used across
``fractalpus.stigmergic_board``, ``fractalpus.pheromones``, and
``fractalpus.blackboard_g1``.
"""

from __future__ import annotations

from collections.abc import Sequence
import re

__all__ = [
    "DRIVE_LOCAL_PATH_RE",
    "LeakageError",
    "POSIX_HOME_PATH_RE",
    "PrivacyViolationError",
    "SECRET_PATTERNS",
    "WINDOWS_USER_PATH_RE",
    "sanitize_public_text",
    "validate_no_secrets",
]

# Local user/drive path redaction patterns
WINDOWS_USER_PATH_RE = re.compile(
    r"[A-Za-z]:(?:\\{1,2}|/)Users(?:\\{1,2}|/)([A-Za-z0-9._<>-]+)"
)
POSIX_HOME_PATH_RE = re.compile(r"/(?:Users|home)/([A-Za-z0-9._<>-]+)")
DRIVE_LOCAL_PATH_RE = re.compile(r"[A-Za-z]:(?:\\{1,2}|/)[^\s\"'`<>|]+")

# Canonical secret / raw-image detection registry
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]{12,}=*", re.IGNORECASE)),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("gitlab_pat", re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}\b")),
    ("api_key_sk", re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9\-_]{16,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b")),
    ("hf_token", re.compile(r"\bhf_[A-Za-z0-9]{16,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,}\b")),
    (
        "private_key_pem",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:.*?-----END [A-Z0-9 ]*PRIVATE KEY-----|.*)"
            r"|-----END [A-Z0-9 ]*PRIVATE KEY-----",
            re.DOTALL,
        ),
    ),
    ("data_uri_image", re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]{32,}")),
    ("raw_png_base64", re.compile(r"\biVBORw0KGgo[A-Za-z0-9+/=]{40,}")),
    ("raw_jpeg_base64", re.compile(r"/9j/4AAQSkZJRg[A-Za-z0-9+/=]{40,}")),
)


class LeakageError(ValueError):
    """Raised when public text contains local paths, secrets, or private terms."""


class PrivacyViolationError(ValueError):
    """Raised when a pheromone payload contains secrets or raw image data."""


def validate_no_secrets(*values: str | None) -> None:
    """Reject raw secrets, bearer tokens, or raw base64 images before persisting."""
    for value in values:
        if not value:
            continue
        text = str(value)
        for label, pattern in SECRET_PATTERNS:
            if pattern.search(text):
                raise PrivacyViolationError(
                    f"Refusing to persist pheromone containing sensitive payload ({label})."
                )


def sanitize_public_text(
    text: str,
    *,
    strict: bool = False,
    private_terms: Sequence[str] = (),
) -> str:
    """Strip or reject local user paths, drive paths, secrets, and private terms."""
    if not isinstance(text, str):
        raise TypeError(f"text must be str, got {type(text).__name__}")

    def _handle(reason: str, current: str, pattern: re.Pattern[str], repl: str) -> str:
        if pattern.search(current):
            if strict:
                raise LeakageError(f"Leakage detected: {reason}")
            return pattern.sub(repl, current)
        return current

    out = text
    out = _handle("windows_user_path", out, WINDOWS_USER_PATH_RE, "<USER_HOME>")
    out = _handle("posix_home_path", out, POSIX_HOME_PATH_RE, "/<USER_HOME>")
    out = _handle("drive_local_path", out, DRIVE_LOCAL_PATH_RE, "<LOCAL_PATH>")
    for label, pattern in SECRET_PATTERNS:
        out = _handle(label, out, pattern, "<REDACTED_SECRET>")

    for term in private_terms:
        if term and term in out:
            if strict:
                raise LeakageError("Leakage detected: private_term")
            out = out.replace(term, "<REDACTED_TERM>")
    return out
