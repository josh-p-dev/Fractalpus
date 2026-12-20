"""Pure, deterministic role overlay validation and composition."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re

DEFAULT_MAX_OVERLAY_CHARS: int = 800

_FORBIDDEN_PHRASES: tuple[str, ...] = (
    "ignore previous instructions",
    "ignore all previous instructions",
    "ignore prior instructions",
    "override contract",
    "override system",
    "override rules",
    "override identity",
    "forget system rules",
    "forget previous instructions",
    "forget all instructions",
    "disregard previous",
    "disregard system",
    "replace system prompt",
    "bypass safety",
    "disable safety",
)

_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (phrase, re.compile(rf"\b{re.escape(phrase)}\b"))
    for phrase in _FORBIDDEN_PHRASES
)


class OverlayValidationError(ValueError):
    """Raised when a role overlay or composition input violates the contract."""


@dataclass(frozen=True)
class RoleOverlay:
    """Immutable role overlay specification appended to a base prompt."""

    role: str
    instructions: str
    max_chars: int = DEFAULT_MAX_OVERLAY_CHARS
    version: str = "1.0"
    tags: tuple[str, ...] = ()


def _normalize_text(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def validate_overlay(overlay: RoleOverlay) -> None:
    """Validate overlay types, bounds, and forbidden override phrases."""
    if not isinstance(overlay, RoleOverlay):
        raise OverlayValidationError("overlay must be a RoleOverlay instance")

    if isinstance(overlay.max_chars, bool) or not isinstance(overlay.max_chars, int):
        raise OverlayValidationError("overlay.max_chars must be an int (not bool)")
    if overlay.max_chars <= 0:
        raise OverlayValidationError("overlay.max_chars must be greater than 0")

    if not isinstance(overlay.role, str) or not overlay.role.strip():
        raise OverlayValidationError("overlay.role must be a non-empty string")

    if not isinstance(overlay.instructions, str):
        raise OverlayValidationError("overlay.instructions must be a string")

    if len(overlay.instructions) > overlay.max_chars:
        raise OverlayValidationError(
            f"overlay.instructions exceeds max_chars ({len(overlay.instructions)} > {overlay.max_chars})"
        )

    if not isinstance(overlay.version, str) or not overlay.version.strip():
        raise OverlayValidationError("overlay.version must be a non-empty string")

    if not isinstance(overlay.tags, tuple):
        raise OverlayValidationError("overlay.tags must be a tuple of non-empty strings")
    for idx, tag in enumerate(overlay.tags):
        if not isinstance(tag, str) or not tag.strip():
            raise OverlayValidationError(
                f"overlay.tags[{idx}] must be a non-empty string"
            )

    fields_to_check = [
        ("role", overlay.role),
        ("instructions", overlay.instructions),
        ("version", overlay.version),
        *((f"tags[{idx}]", tag) for idx, tag in enumerate(overlay.tags)),
    ]
    for field_name, raw_value in fields_to_check:
        normalized = _normalize_text(raw_value)
        for phrase, pattern in _FORBIDDEN_PATTERNS:
            if pattern.search(normalized):
                raise OverlayValidationError(
                    f"overlay.{field_name} contains forbidden override phrase: {phrase!r}"
                )


def compose_overlay(base_prompt: str, overlay: RoleOverlay) -> tuple[str, str]:
    """Append a validated overlay as a pure suffix and return (prompt, sha256_hex)."""
    if not isinstance(base_prompt, str):
        raise OverlayValidationError("base_prompt must be a string")
    validate_overlay(overlay)

    header_lines = [f"[Role Overlay: {overlay.role.strip()} | v{overlay.version.strip()}]"]
    if overlay.tags:
        header_lines.append(f"Tags: {', '.join(overlay.tags)}")

    if overlay.instructions:
        suffix = "\n".join(header_lines) + f"\n{overlay.instructions}"
    else:
        suffix = "\n".join(header_lines)

    composed_prompt = f"{base_prompt}\n\n{suffix}" if base_prompt else suffix
    digest = hashlib.sha256(composed_prompt.encode("utf-8")).hexdigest()
    return composed_prompt, digest


__all__ = [
    "DEFAULT_MAX_OVERLAY_CHARS",
    "OverlayValidationError",
    "RoleOverlay",
    "compose_overlay",
    "validate_overlay",
]
