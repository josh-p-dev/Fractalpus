"""Core types, privacy rails, path scrubbing, and result envelopes for multimodal QA."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
from typing import Any, Literal

QADecision = Literal["act", "escalate", "hold"]
QAStatus = Literal["PASS", "FAIL", "ESCALATE", "HOLD"]

ALLOWED_PROVENANCES: tuple[str, ...] = (
    "repo_static_asset",
    "synthetic_render",
    "local_ephemeral_only",
)
HOSTED_JEV_ALLOWED_PROVENANCES: frozenset[str] = frozenset(
    {"repo_static_asset", "synthetic_render"}
)
LEDGER_PROVENANCES: frozenset[str] = frozenset(
    {"live_execution", "dry_run", "synthetic_test"}
)

_FORBIDDEN_CAPTURE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\.gh-capture\."),
    re.compile(r"(?i)(?:^|[\\/])\.ops[\\/]+captures(?:[\\/]|$)"),
    re.compile(r"(?i)gh-capture"),
    re.compile(r"(?i)gh_capture"),
    re.compile(r"(?i)desktop_1"),
    re.compile(r"(?i)full_monitor"),
    re.compile(r"(?i)full_screen"),
)

_WIN_USER_PATH_RE = re.compile(r"(?i)([A-Za-z]:[\\/]+Users[\\/]+)([^\\/\s\"'&,;\])]+)")
_POSIX_USER_PATH_RE = re.compile(r"(/(?:home|Users)/)([^/\\\s\"'&,;\])]+)")


def validate_capture_provenance(provenance: str) -> str:
    """Validate capture provenance against ``ALLOWED_PROVENANCES``.

    Raises ``ValueError`` if ``provenance`` is empty, not a ``str``, or disallowed.
    """
    if not isinstance(provenance, str) or not provenance.strip():
        raise ValueError(f"Invalid capture provenance: {provenance!r} (must be non-empty string)")
    normalized = provenance.strip()
    if normalized not in ALLOWED_PROVENANCES:
        raise ValueError(
            f"Disallowed capture provenance: {normalized!r} "
            f"(allowed: {', '.join(ALLOWED_PROVENANCES)})"
        )
    return normalized


def assert_privacy_safe_path(path: str | Path) -> None:
    """Enforce the Hard Privacy Rail against forbidden real desktop capture paths.

    Raises ``ValueError`` if ``path`` (or its resolved symlink target) matches any
    forbidden capture pattern.
    """
    raw = str(path)
    candidates: list[str] = [raw, raw.replace("\\", "/")]
    try:
        resolved = str(Path(path).expanduser().resolve(strict=False))
        candidates.extend((resolved, resolved.replace("\\", "/")))
    except (OSError, ValueError, RuntimeError):
        pass
    for candidate in candidates:
        for pattern in _FORBIDDEN_CAPTURE_PATTERNS:
            if pattern.search(candidate):
                raise ValueError(
                    "Privacy rail blocked forbidden desktop capture path pattern "
                    f"({pattern.pattern!r})"
                )


def _known_home_prefixes() -> list[str]:
    prefixes: list[str] = []
    for env_name in ("USERPROFILE", "HOME"):
        val = (os.environ.get(env_name) or "").strip()
        if val and len(val) > 3:
            prefixes.append(val)
    try:
        home_str = str(Path.home()).strip()
        if home_str and len(home_str) > 3:
            prefixes.append(home_str)
    except Exception:
        pass
    deduped: list[str] = []
    seen: set[str] = set()
    for p in prefixes:
        for variant in (p, p.replace("\\", "/"), p.replace("/", "\\")):
            if variant and variant not in seen and len(variant) > 3:
                seen.add(variant)
                deduped.append(variant)
    deduped.sort(key=len, reverse=True)
    return deduped


def scrub_local_path(value: str) -> str:
    """Scrub Windows, Unix, and macOS user home paths and usernames from a string."""
    if not isinstance(value, str) or not value:
        return value
    out = value
    for prefix in _known_home_prefixes():
        if prefix in out:
            out = out.replace(prefix, "<USER_HOME>")
        elif prefix.lower() in out.lower():
            out = re.sub(re.escape(prefix), "<USER_HOME>", out, flags=re.IGNORECASE)
    out = _WIN_USER_PATH_RE.sub(r"\1<user>", out)
    out = _POSIX_USER_PATH_RE.sub(r"\1<user>", out)
    return out


def scrub_value(value: Any) -> Any:
    """Recursively scrub local user paths from strings inside dicts, lists, and tuples."""
    if isinstance(value, str):
        return scrub_local_path(value)
    if isinstance(value, dict):
        return {
            (scrub_local_path(k) if isinstance(k, str) else k): scrub_value(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [scrub_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(scrub_value(item) for item in value)
    return value


@dataclass(frozen=True)
class VisualQAResult:
    """Structured result envelope for deterministic + optional hosted-Jev visual QA."""

    status: QAStatus
    decision: QADecision
    asset_type: str
    provenance: str
    checks: dict[str, Any]
    contrast_ratio: float | None
    dimensions: tuple[int, int] | None
    jev_used: bool
    jev_provenance: str
    jev_confidence: float | None
    issues: tuple[str, ...] | list[str]
    summary: str
    latency_ms: float
    asset_ref: str = ""
    jev_model: str | None = None
    jev_call_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a privacy-scrubbed JSON-compatible dictionary."""
        return scrub_value(
            {
                "status": self.status,
                "decision": self.decision,
                "asset_type": self.asset_type,
                "provenance": self.provenance,
                "checks": dict(self.checks),
                "contrast_ratio": self.contrast_ratio,
                "dimensions": list(self.dimensions) if self.dimensions is not None else None,
                "jev_used": bool(self.jev_used),
                "jev_provenance": self.jev_provenance,
                "jev_confidence": self.jev_confidence,
                "issues": list(self.issues),
                "summary": self.summary,
                "latency_ms": float(self.latency_ms),
                "asset_ref": self.asset_ref,
                "jev_model": self.jev_model,
                "jev_call_id": self.jev_call_id,
            }
        )


@dataclass(frozen=True)
class AudioQAResult:
    """Structured result envelope for deterministic audio QA."""

    status: QAStatus
    decision: QADecision
    format: str
    duration_s: float | None
    peak_dbfs: float | None
    clipped_sample_ratio: float | None
    silence_gaps: tuple[dict[str, float | str], ...] | list[dict[str, float | str]]
    integrated_lufs: float | None
    backend: str
    blood_verified: bool
    issues: tuple[str, ...] | list[str]
    summary: str
    latency_ms: float
    sample_rate: int | None = None
    channels: int | None = None
    checks: dict[str, Any] = field(default_factory=dict)
    asset_ref: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a privacy-scrubbed JSON-compatible dictionary."""
        return scrub_value(
            {
                "status": self.status,
                "decision": self.decision,
                "format": self.format,
                "duration_s": self.duration_s,
                "peak_dbfs": self.peak_dbfs,
                "clipped_sample_ratio": self.clipped_sample_ratio,
                "silence_gaps": [dict(gap) for gap in self.silence_gaps],
                "integrated_lufs": self.integrated_lufs,
                "backend": self.backend,
                "blood_verified": bool(self.blood_verified),
                "issues": list(self.issues),
                "summary": self.summary,
                "latency_ms": float(self.latency_ms),
                "sample_rate": self.sample_rate,
                "channels": self.channels,
                "checks": dict(self.checks),
                "asset_ref": self.asset_ref,
            }
        )


@dataclass(frozen=True)
class MultimodalQAReceipt:
    """Combined multimodal QA receipt with capability events and provenance."""

    status: QAStatus
    decision: QADecision
    execution_id: str
    provenance: str
    visual: VisualQAResult | None
    audio: AudioQAResult | None
    capability_events: tuple[dict[str, Any], ...] | list[dict[str, Any]]
    summary: str
    timestamp_utc: str
    schema_version: str = "1.0"

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a privacy-scrubbed JSON-compatible dictionary."""
        return scrub_value(
            {
                "status": self.status,
                "decision": self.decision,
                "execution_id": self.execution_id,
                "provenance": self.provenance,
                "visual": self.visual.to_dict() if self.visual is not None else None,
                "audio": self.audio.to_dict() if self.audio is not None else None,
                "capability_events": [dict(ev) for ev in self.capability_events],
                "summary": self.summary,
                "timestamp_utc": self.timestamp_utc,
                "schema_version": self.schema_version,
            }
        )


__all__ = [
    "ALLOWED_PROVENANCES",
    "AudioQAResult",
    "HOSTED_JEV_ALLOWED_PROVENANCES",
    "LEDGER_PROVENANCES",
    "MultimodalQAReceipt",
    "QADecision",
    "QAStatus",
    "VisualQAResult",
    "assert_privacy_safe_path",
    "scrub_local_path",
    "scrub_value",
    "validate_capture_provenance",
]
