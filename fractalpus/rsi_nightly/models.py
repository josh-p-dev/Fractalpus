"""Data models and redaction helpers for the Autonomous Nightly RSI Loop."""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

PROPOSAL_SCHEMA_VERSION = "RsiNightlyProposalV1"
PILLAR_CLASSES: tuple[str, ...] = (
    "program_gate",
    "intelligence_pack",
    "regression_test",
)
VALID_SEVERITIES: tuple[str, ...] = ("low", "medium", "high", "critical")
SEVERITY_WEIGHTS: dict[str, int] = {
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}

_TOKEN_RE = re.compile(
    r"(?:gh[pous]_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{8,}|sk-[A-Za-z0-9_-]{8,}|Bearer\s+[A-Za-z0-9._-]+)",
    re.IGNORECASE,
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(token|api_key|apikey|secret|password|passwd|access_key)\s*([=:])\s*([^\s,;\"']+)"
)
_WIN_HOME_RE = re.compile(r"[A-Za-z]:[\\/]Users[\\/][^\\/\s]+", re.IGNORECASE)
_POSIX_HOME_RE = re.compile(r"/(?:home|Users)/[^/\s]+")


def utc_now_iso(now: datetime | None = None) -> str:
    """Return UTC timestamp formatted as ISO-8601 with ``Z`` suffix."""
    dt = now if now is not None else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_iso_utc(raw: str) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def sanitize_text(text: str, *, max_len: int = 500) -> str:
    """Redact common secrets and home paths from logs, summaries, and PR text."""
    cleaned = str(text or "")
    cleaned = _TOKEN_RE.sub("[REDACTED_TOKEN]", cleaned)
    cleaned = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", cleaned)
    cleaned = _WIN_HOME_RE.sub("<HOME>", cleaned)
    cleaned = _POSIX_HOME_RE.sub("<HOME>", cleaned)
    if max_len > 0 and len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def slugify_key(value: str, *, max_len: int = 40) -> str:
    """Convert a family key into a safe lowercase identifier slug."""
    slug = re.sub(r"[^a-z0-9]+", "_", str(value or "").lower()).strip("_")
    if not slug:
        slug = "friction_family"
    if len(slug) > max_len:
        digest = hashlib.sha256(slug.encode("utf-8")).hexdigest()[:6]
        slug = f"{slug[: max(1, max_len - 7)].rstrip('_')}_{digest}"
    return slug


@dataclass(frozen=True)
class FrictionSignal:
    """Normalized friction signal observed from day-shift telemetry."""

    source: str
    mast_tag: str
    family_hint: str
    receipt_path: str
    summary: str
    timestamp: str
    severity: str = "medium"
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        sev = str(self.severity or "medium").lower().strip()
        if sev not in VALID_SEVERITIES:
            sev = "medium"
        object.__setattr__(self, "severity", sev)
        object.__setattr__(self, "source", str(self.source or "unknown").strip())
        object.__setattr__(self, "mast_tag", str(self.mast_tag or "MAST-VERIFY").strip())
        object.__setattr__(self, "family_hint", str(self.family_hint or "").strip())
        object.__setattr__(self, "receipt_path", str(self.receipt_path or "").replace("\\", "/"))
        object.__setattr__(self, "summary", sanitize_text(self.summary, max_len=400))
        object.__setattr__(self, "timestamp", str(self.timestamp or utc_now_iso()).strip())

    def fingerprint(self) -> str:
        """Deterministic SHA-256 prefix uniquely identifying this signal."""
        raw = "|".join(
            (
                self.source,
                self.mast_tag,
                self.family_hint,
                self.receipt_path,
                self.summary[:160],
            )
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FrictionSignal:
        return cls(
            source=str(data.get("source", "unknown")),
            mast_tag=str(data.get("mast_tag", "MAST-VERIFY")),
            family_hint=str(data.get("family_hint", "")),
            receipt_path=str(data.get("receipt_path", "")),
            summary=str(data.get("summary", "")),
            timestamp=str(data.get("timestamp", utc_now_iso())),
            severity=str(data.get("severity", "medium")),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass
class RsiNightlyProposalV1:
    """Versioned nightly RSI proposal packet with Reason+Expiry and dedup identity."""

    schema_version: str = PROPOSAL_SCHEMA_VERSION
    proposal_id: str = ""
    family_key: str = ""
    title: str = ""
    pillar_class: str = "regression_test"
    reason: str = ""
    expiry_iso: str = ""
    roi_score: float = 0.0
    signal_count: int = 0
    receipt_refs: list[str] = field(default_factory=list)
    before_after_check: dict[str, Any] = field(default_factory=dict)
    target_paths: list[str] = field(default_factory=list)
    synthesized_patch_spec: dict[str, Any] = field(default_factory=dict)
    dedup_fingerprint: str = ""
    status: str = "proposed"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RsiNightlyProposalV1:
        return cls(
            schema_version=str(data.get("schema_version", PROPOSAL_SCHEMA_VERSION)),
            proposal_id=str(data.get("proposal_id", "")),
            family_key=str(data.get("family_key", "")),
            title=str(data.get("title", "")),
            pillar_class=str(data.get("pillar_class", "regression_test")),
            reason=str(data.get("reason", "")),
            expiry_iso=str(data.get("expiry_iso", "")),
            roi_score=float(data.get("roi_score", 0.0)),
            signal_count=int(data.get("signal_count", 0)),
            receipt_refs=list(data.get("receipt_refs") or []),
            before_after_check=dict(data.get("before_after_check") or {}),
            target_paths=list(data.get("target_paths") or []),
            synthesized_patch_spec=dict(data.get("synthesized_patch_spec") or {}),
            dedup_fingerprint=str(data.get("dedup_fingerprint", "")),
            status=str(data.get("status", "proposed")),
        )


@dataclass
class NightlyRsiRunResult:
    """Summary receipt produced by one dry-run or live nightly RSI pass."""

    mode: str
    harvested_count: int
    clustered_families: int
    deduplicated_count: int
    proposals: list[RsiNightlyProposalV1]
    live_executions: list[dict[str, Any]]
    roi_ledger_path: str
    safety_blocks: list[dict[str, Any]]
    receipts: list[dict[str, Any]]
    ok: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "mode": self.mode,
            "harvested_count": self.harvested_count,
            "clustered_families": self.clustered_families,
            "deduplicated_count": self.deduplicated_count,
            "proposals": [p.to_dict() for p in self.proposals],
            "live_executions": list(self.live_executions),
            "roi_ledger_path": self.roi_ledger_path,
            "safety_blocks": list(self.safety_blocks),
            "receipts": list(self.receipts),
        }
