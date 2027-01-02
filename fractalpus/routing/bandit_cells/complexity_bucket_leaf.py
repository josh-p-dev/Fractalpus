"""Zero-cycle leaf helper for normalizing complexity/gear labels."""

from __future__ import annotations

_COMPLEXITY_MAP: dict[str, str] = {
    "eco": "low",
    "low": "low",
    "cruise": "medium",
    "medium": "medium",
    "med": "medium",
    "high": "high",
    "overdrive": "critical",
    "critical": "critical",
}


def normalize_complexity_bucket(value: str | None) -> str:
    """Normalize a complexity/gear label to ``low|medium|high|critical``."""
    if value is None:
        return "medium"
    norm = str(value).strip().lower()
    return _COMPLEXITY_MAP.get(norm, "medium")


__all__ = ["_COMPLEXITY_MAP", "normalize_complexity_bucket"]
